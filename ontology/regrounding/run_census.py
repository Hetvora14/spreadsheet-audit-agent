"""Phase 1 (raw vocabulary census) driver — the pass session 235ca05a never
actually completed: it ran a narrower rollforward-signal check instead, and
that one crashed the process at 12GB+ RAM because 91 workbooks were parsed
by openpyxl one after another inside a single long-running process with
nothing released between files.

Fix here: each workbook is parsed in its OWN subprocess (census_worker.py),
so its memory is fully reclaimed by the OS when that subprocess exits,
regardless of Python/openpyxl's own GC behavior. Results are appended to
census.jsonl one line at a time as each workbook finishes, so (a) memory
in THIS process never grows with corpus size, and (b) a crash or Ctrl-C
partway through loses nothing already written — rerunning skips workbooks
whose name is already a key in census.jsonl.

Run: python3 ontology/regrounding/run_census.py
"""
import glob
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TEST_FILES = os.path.join(ROOT, "Test files")
OUT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "census.jsonl")
WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "census_worker.py")
PER_FILE_TIMEOUT = 300


def already_done():
    done = set()
    if os.path.exists(OUT_PATH):
        with open(OUT_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    done.add(json.loads(line)["workbook"])
                except (json.JSONDecodeError, KeyError):
                    continue
    return done


def main():
    files = sorted(glob.glob(os.path.join(TEST_FILES, "*.xls*")))
    files = [f for f in files if not os.path.basename(f).startswith("~$")]
    done = already_done()
    todo = [f for f in files if os.path.basename(f) not in done]
    print("Corpus: %d workbooks total, %d already done, %d to process"
          % (len(files), len(done), len(todo)), flush=True)

    with open(OUT_PATH, "a", encoding="utf-8") as out:
        for i, path in enumerate(todo, 1):
            name = os.path.basename(path)
            t0 = time.time()
            try:
                proc = subprocess.run(
                    [sys.executable, WORKER, path],
                    capture_output=True, text=True, timeout=PER_FILE_TIMEOUT)
                line = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else None
                if line is None:
                    result = {"workbook": name, "error": "no output; stderr: %s" % proc.stderr[-500:]}
                else:
                    result = json.loads(line)
            except subprocess.TimeoutExpired:
                result = {"workbook": name, "error": "timeout after %ds" % PER_FILE_TIMEOUT}
            except Exception as exc:  # noqa: BLE001
                result = {"workbook": name, "error": repr(exc)}
            out.write(json.dumps(result, ensure_ascii=False) + "\n")
            out.flush()
            dt = time.time() - t0
            status = "error: %s" % result["error"] if result.get("error") else \
                "%d sheets" % result.get("sheet_count", 0)
            print("[%d/%d] %s (%.1fs) — %s" % (i, len(todo), name, dt, status), flush=True)

    print("Done. Output: %s" % OUT_PATH)


if __name__ == "__main__":
    main()
