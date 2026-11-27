"""Phase 5 step 1 (mechanical): cluster the corpus's 2,211 sheets into
structural archetypes so the classification pass covers EVERY distinct table
shape, not just the Water-shaped ones. Archetype key = normalized sheet name
(strip years/numbers/whitespace) combined with a coarse structure bucket
(has row_blocks? how many signature groups?). Reports, per archetype: sheet
count, topic spread, and a representative (workbook, sheet) to classify.
"""
import json
import os
import re
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
CENSUS = os.path.join(HERE, "census.jsonl")


def topic_of(w):
    w = w.lower()
    if "bestattung" in w:
        return "Bestattung"
    if "abwasser" in w or "sw_nw" in w or "gbnk" in w:
        return "Abwasser"
    if "kita" in w:
        return "KiTa"
    if "unterkunft" in w or "obdach" in w:
        return "Unterkunft"
    if "wasser" in w or w.startswith("wv") or "wv_" in w:
        return "Wasser"
    return "GBK/other"


def norm_sheet(name):
    n = name.lower().strip()
    n = re.sub(r"20\d\d([-_/]20?\d\d)?", "", n)   # years
    n = re.sub(r"[\d]+", "", n)                    # remaining digits
    n = re.sub(r"['\"\s_\-.()]+", "", n)           # punctuation/space
    return n or "(empty)"


def struct_bucket(sheet):
    rb = sheet.get("row_block_count", 0)
    sg = sheet.get("signature_group_count", 0)
    if rb >= 1:
        return "variant-blocks"
    if sg >= 20:
        return "many-sig(20+)"
    if sg >= 5:
        return "some-sig(5-19)"
    if sg >= 1:
        return "few-sig(1-4)"
    return "no-formula"


def main():
    rows = [json.loads(l) for l in open(CENSUS, encoding="utf-8")]
    arch = defaultdict(lambda: {"count": 0, "topics": set(), "examples": [], "rowsum": 0})
    for r in rows:
        t = topic_of(r["workbook"])
        for s in r.get("sheets", []):
            key = (norm_sheet(s["sheet"]), struct_bucket(s))
            a = arch[key]
            a["count"] += 1
            a["topics"].add(t)
            a["rowsum"] += s.get("row_count", 0)
            if len(a["examples"]) < 4:
                a["examples"].append((t, r["workbook"], s["sheet"],
                                      s.get("row_count", 0), s.get("signature_group_count", 0),
                                      s.get("row_block_count", 0)))
    # rank by count; show the meaningful ones
    ranked = sorted(arch.items(), key=lambda x: -x[1]["count"])
    print("=== archetypes (normalized sheet name × structure bucket), count>=3 ===")
    print("%-26s %-15s %4s %-3s  representative" % ("sheetname", "bucket", "n", "top"))
    print("-" * 100)
    shown = 0
    for (name, bucket), a in ranked:
        if a["count"] < 3:
            continue
        ex = a["examples"][0]
        print("%-26s %-15s %4d %-3d  [%s] %s :: %s (r=%d sg=%d rb=%d)" % (
            name[:26], bucket, a["count"], len(a["topics"]),
            ex[0][:4], ex[1][:24], ex[2][:16], ex[3], ex[4], ex[5]))
        shown += 1
    print("\n(%d archetypes with count>=3; %d total distinct keys)" % (shown, len(arch)))

    # Also: which archetypes are topic-DIVERSE (>=3 topics) — the priority set
    print("\n=== priority: archetypes spanning >=3 topics (must classify each) ===")
    for (name, bucket), a in ranked:
        if len(a["topics"]) >= 3 and a["count"] >= 3:
            print("  %-24s %-15s n=%-3d topics=%s" % (
                name[:24], bucket, a["count"], ",".join(sorted(a["topics"]))))


if __name__ == "__main__":
    main()
