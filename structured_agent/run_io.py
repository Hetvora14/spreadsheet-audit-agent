"""Run-artifact I/O: the single writer for a run's on-disk record
(save_run_record), its supporting doc builders, and the run-directory
naming scheme (run_dir_for)."""
from __future__ import annotations

import contextlib
import json
import os
import re
import signal

from structured_agent.run_state import table_status
from structured_agent.report import _human_time, format_report
from structured_agent.executive_summary import build_summary, render_summary_html


def _human_duration(seconds):
    """'MM:SS' for a duration in seconds, or None."""
    if seconds is None:
        return None
    minutes, secs = divmod(int(round(seconds)), 60)
    return "%02d:%02d" % (minutes, secs)


def _hypothesis_loops(disposals):
    """Every target cell with more than one non-exploratory calculate()
    attempt, as the attempt-by-attempt sequence rather than a single
    final row."""
    by_target = {}
    for disposal in disposals:
        if disposal.get("exploratory"):
            continue
        target = disposal["target_cell"]
        by_target.setdefault(target, []).append(disposal)
    loops = []
    for target, attempts in by_target.items():
        if len(attempts) <= 1:
            continue
        loops.append({
            "target_cell": target,
            "attempts": [{"check": d.get("check"),
                         "expression": d["expression"],
                         "matched": d["matched"],
                         "difference": d["difference"]} for d in attempts],
            "resolved": any(d["matched"] for d in attempts),
        })
    return loops


def _sheet_log_entries(state):
    entries = []
    for name in state.sheet_names:
        record = state.tables.get(name)
        if not record:
            entries.append({"sheet": name, "visited": False})
            continue
        opened_at = record.get("opened_at")
        closed_at = record.get("closed_at")
        duration_seconds = (closed_at - opened_at) if opened_at and closed_at else None
        action_count = sum(1 for entry in state.action_log
                           if entry.get("sheet") == name)
        entries.append({
            "sheet": name,
            "visited": bool(record["opened"] or record["notes"]),
            "visits": record.get("visits", 0),
            "opened_at": opened_at,
            "opened_at_human": _human_time(opened_at),
            "closed_at": closed_at,
            "closed_at_human": _human_time(closed_at),
            "duration_seconds": duration_seconds,
            "duration_human": _human_duration(duration_seconds),
            "action_count": action_count,
            "status": table_status(record, state.cited_cells_for_sheet(name)),
            "hypothesis_loops": _hypothesis_loops(record.get("disposals", [])),
        })
    return entries


def _build_workflow_log_doc(orchestrator, policy):
    state = orchestrator.state
    round_reasoning = {entry["round"]: entry.get("reasoning")
                       for entry in orchestrator.trajectory}
    round_usage = {i + 1: usage
                   for i, usage in enumerate(getattr(policy, "round_usage", []))}
    # attribute each action to the round it ran in
    actions = []
    round_num = 0
    action_index_in_round = 0
    actions_per_round = [len(entry["actions"]) for entry in orchestrator.trajectory]
    for index, entry in enumerate(state.action_log):
        while (round_num < len(actions_per_round)
               and action_index_in_round >= actions_per_round[round_num]):
            round_num += 1
            action_index_in_round = 0
        action_index_in_round += 1
        this_round = round_num + 1
        actions.append({
            "index": index + 1,
            "round": this_round,
            "timestamp": entry.get("timestamp"),
            "timestamp_human": _human_time(entry.get("timestamp")),
            "duration_seconds": entry.get("duration"),
            "action": entry.get("action"),
            "sheet": entry.get("sheet"),
            "args": entry.get("args"),
            "accepted": entry.get("accepted"),
            "error": entry.get("error"),
            "hypothesis_number": entry.get("hypothesis_number"),
            "reasoning": round_reasoning.get(this_round) or "",
        })
    return {
        "workbook_file": orchestrator.tools.file_name,
        "started_at": orchestrator.run_started_at,
        "started_at_human": _human_time(orchestrator.run_started_at),
        "duration_seconds": orchestrator.run_duration_seconds,
        "duration_human": _human_duration(orchestrator.run_duration_seconds),
        "total_actions": state.actions_taken,
        "usage": getattr(policy, "usage", None),
        "round_usage": round_usage,
        # rounds cut off mid-completion by max_tokens (see llm_client.was_truncated)
        "truncated_rounds": getattr(policy, "truncated_rounds", 0),
        # rounds silently retried for the malformed-tool-call-name transport bug
        "malformed_toolcall_retries": getattr(
            policy, "malformed_toolcall_retries", 0),
        "sheets": _sheet_log_entries(state),
        "actions": actions,
    }


def _build_trajectory_doc(orchestrator, policy, workbook_arg, note):
    return {
        "request": {
            "workbook_file": os.path.basename(workbook_arg),
            "note": note,
        },
        "trajectory": orchestrator.trajectory,
        "outbound_payloads": getattr(policy, "outbound_payloads", []),
    }


def _build_summary_doc(orchestrator, report, policy=None):
    state = orchestrator.state
    sheets_visited = [t["sheet"] for t in report["tables"] if t["outcome"] != "pending"]
    sheets_with_issues = [t["sheet"] for t in report["tables"] if t["status"] == "issue"]
    doc = {
        "workbook_file": orchestrator.tools.file_name,
        "started_at_human": _human_time(orchestrator.run_started_at),
        "duration_human": _human_duration(orchestrator.run_duration_seconds),
        "overall_verdict": report["overall_verdict"],
        "sheets_visited": sheets_visited,
        "sheets_with_issues": sheets_with_issues,
        "total_actions": state.actions_taken,
        "usage": report["usage"],
    }
    if policy is not None:
        doc["truncated_rounds"] = getattr(policy, "truncated_rounds", 0)
        doc["malformed_toolcall_retries"] = getattr(
            policy, "malformed_toolcall_retries", 0)
    return doc


def _write_json(path, doc):
    with open(path, "w") as handle:
        json.dump(doc, handle, ensure_ascii=False, indent=2, default=str)


_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_filename(name):
    """Filesystem-safe stem: sheet names like 'KLR ' (trailing space) or
    'GBK_1+2' (plus sign) need this before becoming a file path component."""
    safe = _SAFE_FILENAME_RE.sub("_", name.strip())
    return safe or "sheet"


def _backend_subdir(backend):
    """Which runs/ subfolder a backend's artifacts belong in."""
    return "local_model" if backend == "local_vllm" else "api_model"


def run_dir_for(workbook_file, suffix=None, stamp=None, backend=None):
    """The canonical run-folder path:
    runs/<local_model|api_model>/<workbook>__<UTC stamp>[__<suffix>]."""
    import datetime
    stamp = stamp or datetime.datetime.utcnow().strftime("%Y-%m-%dT%H-%M-%SZ")
    stem = _safe_filename(os.path.splitext(os.path.basename(workbook_file))[0])
    name = "%s__%s" % (stem, stamp)
    if suffix:
        name += "__%s" % suffix
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "runs",
                        _backend_subdir(backend), name)


def save_run_record(run_dir, orchestrator, policy, report, workbook_arg, note,
                    extra_summary=None, partial=False):
    """The single writer for a run's artifacts. `extra_summary` merges
    caller-specific facts into summary.json; `partial=True` writes whatever
    exists so far, for a crashed or interrupted run."""
    os.makedirs(run_dir, exist_ok=True)
    sheets_dir = os.path.join(run_dir, "sheets")
    os.makedirs(sheets_dir, exist_ok=True)
    for sheet, view in orchestrator.tools.visited_sheet_views().items():
        stem = _safe_filename(sheet)
        _write_json(os.path.join(sheets_dir, "%s.json" % stem), view)
    _write_json(os.path.join(run_dir, "trajectory.json"),
               _build_trajectory_doc(orchestrator, policy, workbook_arg, note))
    _write_json(os.path.join(run_dir, "log.json"),
               _build_workflow_log_doc(orchestrator, policy))
    if report is not None:
        _write_json(os.path.join(run_dir, "report.json"), report)
        with open(os.path.join(run_dir, "report.txt"), "w") as handle:
            handle.write(format_report(report))
        # condensed HTML summary; best-effort so a failure here never costs
        # the report.txt/report.json record already written above
        try:
            summary_html = render_summary_html(
                build_summary(report, orchestrator.tools))
            with open(os.path.join(run_dir, "summary.html"), "w") as handle:
                handle.write(summary_html)
        except Exception as exc:
            print("WARNING: executive summary generation failed (non-fatal, "
                 "report.txt/report.json are unaffected): %r" % exc)
        summary = _build_summary_doc(orchestrator, report, policy)
    else:
        summary = {"workbook_file": orchestrator.tools.file_name,
                   "total_actions": orchestrator.state.actions_taken,
                   "truncated_rounds": getattr(policy, "truncated_rounds", 0),
                   "malformed_toolcall_retries": getattr(
                       policy, "malformed_toolcall_retries", 0)}
    summary["partial"] = bool(partial)
    if extra_summary:
        summary.update(extra_summary)
    _write_json(os.path.join(run_dir, "summary.json"), summary)
    return run_dir


@contextlib.contextmanager
def save_on_interrupt(run_dir, orchestrator, policy, workbook, note,
                      model=None, on_save=None):
    """Install SIGINT/SIGTERM handlers for the `with` block that save the
    run's current partial record before the process exits, then restore the
    previous handlers. `on_save`, if given, runs first with no arguments
    (used to also checkpoint state.json so a later run can resume)."""
    handling = {"active": False}

    def handler(signum, frame):
        if handling["active"]:
            return
        handling["active"] = True
        # os._exit() skips the shutdown that normally flushes stdout
        print("\n[INTERRUPTED signal=%s — saving partial record before exit]"
              % signum, flush=True)
        try:
            if on_save is not None:
                on_save()
            save_run_record(
                run_dir, orchestrator, policy, None, workbook, note,
                partial=True,
                extra_summary={"accepted": False, "interrupted": True,
                               "signal": signum, "model": model,
                               "rounds_completed": len(orchestrator.trajectory)})
            print("INTERRUPTED — partial record saved: %s" % run_dir,
                  flush=True)
        except Exception as exc:
            print("INTERRUPTED — save FAILED: %r" % exc, flush=True)
        os._exit(130)

    previous_int = signal.signal(signal.SIGINT, handler)
    previous_term = signal.signal(signal.SIGTERM, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)
