"""Multi-pass ("batched") audit coordinator, for a workbook bigger than one
LLM context window: splits the walk across several fresh conversations
(each a `MistralPolicy` with an empty context), all sharing one persistent
`RunState` checkpointed to disk between batches. Each batch is scoped via
`request["batch_scope"]` to a slice of still-unvisited sheets; once every
sheet is closed, the cross-sheet phase runs in its own fresh, empty-scope
tail batch(es) until `finalize_report` succeeds. This is the one
workbook-audit entrypoint — nothing here changes what any single
conversation may conclude, only how many conversations one audit spans.
Every batch, including a single-batch-sized workbook, always gets its own
fresh-context conversation for the cross-phase tail — a real safety margin
against Mistral's context-window ceiling, not a removable optimization.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

if __package__ in (None, ""):  # direct script execution
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from structured_agent import llm_client, sheet_json
from structured_agent.live_acceptance import leak_audit
from structured_agent.orchestrator import MistralPolicy, Orchestrator
from structured_agent.report import format_report
from structured_agent.executive_summary import build_summary, render_summary_html
from structured_agent.run_io import run_dir_for, save_run_record, save_on_interrupt
from structured_agent.run_state import (
    STATUS_AWAITING_USER, STATUS_FINALIZED, state_from_dict, state_to_dict)
from structured_agent.transport_anonymizer import build_for_workbook

# First-cut batching weights — a calibration starting point, not a tuned
# constant; formulas are weighted far above plain populated cells since
# open_table/profile_table dumps dominate token cost.
_FORMULA_WEIGHT = 12
_POPULATED_WEIGHT = 1
_DEFAULT_BATCH_WEIGHT_CAP = 40000   # ~ the measured per-4-sheet crash load,
                                    # halved for headroom; tune live
_DEFAULT_MAX_SHEETS_PER_BATCH = 12  # the largest corpus size known to
                                    # complete single-pass today


def sheet_weight(counts):
    """Context-cost proxy for one sheet from its manifest `counts`, mostly
    driven by the one-time open_table/profile_table dump."""
    return (counts.get("formulas", 0) * _FORMULA_WEIGHT
            + counts.get("populated", 0) * _POPULATED_WEIGHT)


def next_batch(remaining, weights, weight_cap=_DEFAULT_BATCH_WEIGHT_CAP,
               max_sheets=_DEFAULT_MAX_SHEETS_PER_BATCH, cycle_groups=None):
    """The next slice of `remaining` sheets to audit as one batch. Greedy:
    accumulate in order until the next sheet would exceed `weight_cap` or
    `max_sheets`; a single sheet heavier than the cap still gets its own
    solo batch. `remaining == []` -> `[]` (the cross-phase tail batch).

    `cycle_groups`: sets of sheets that reference each other and must
    never be split across batches — once any member is in the batch, the
    rest join it even past the cap."""
    groups = []
    for group in (cycle_groups or []):
        if len(group) > 1:
            groups.append(set(group))

    def group_of(sheet):
        for group in groups:
            if sheet in group:
                return group
        return None

    batch = []
    total = 0
    for sheet in remaining:
        if sheet in batch:
            continue
        w = weights.get(sheet, 0)
        if batch and (total + w > weight_cap or len(batch) >= max_sheets):
            # Only stop if we are not mid-way through an unsplittable group.
            partner = group_of(sheet)
            if not (partner and partner & set(batch)):
                break
        batch.append(sheet)
        total += w
    return batch


def plan_all_batches(sheet_order, weights, weight_cap=_DEFAULT_BATCH_WEIGHT_CAP,
                     max_sheets=_DEFAULT_MAX_SHEETS_PER_BATCH,
                     cycle_groups=None):
    """Partition every sheet into batches (used for the `--plan-only`
    dry-run preview). Every sheet appears exactly once, in original order."""
    batches = []
    remaining = list(sheet_order)
    while remaining:
        batch = next_batch(remaining, weights, weight_cap, max_sheets,
                           cycle_groups)
        batches.append(batch)
        taken = set(batch)
        remaining = [s for s in remaining if s not in taken]
    return batches


def _persist_state(run_dir, state):
    """Atomic checkpoint: temp file + os.replace, so a crash mid-write never
    corrupts the one file a resume depends on."""
    os.makedirs(run_dir, exist_ok=True)
    path = os.path.join(run_dir, "state.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        json.dump(state_to_dict(state), handle, ensure_ascii=False, indent=2,
                  default=str)
    os.replace(tmp, path)


def _load_state(run_dir):
    path = os.path.join(run_dir, "state.json")
    if not os.path.exists(path):
        return None
    with open(path) as handle:
        return state_from_dict(json.load(handle))


def _next_batch_index(run_dir):
    """The batch_%03d index to resume writing at — one past the highest
    batch_NNN directory already on disk, or 0 for a fresh run_dir. Without
    this, a resume would silently overwrite existing batch directories one
    for one, corrupting the saved trajectory history."""
    if not os.path.isdir(run_dir):
        return 0
    existing = []
    for name in os.listdir(run_dir):
        if name.startswith("batch_") and os.path.isdir(
                os.path.join(run_dir, name)):
            suffix = name[len("batch_"):]
            if suffix.isdigit():
                existing.append(int(suffix))
    return (max(existing) + 1) if existing else 0


def run_batched(workbook, run_dir, model="mistral-medium-2604",
                reasoning_effort="none", note=None, max_actions=2500,
                weight_cap=_DEFAULT_BATCH_WEIGHT_CAP,
                max_sheets=_DEFAULT_MAX_SHEETS_PER_BATCH, progress=True,
                quiet=True, use_ontology_roles=True, review_enabled=False,
                review_max_actions=60, context_token_budget=220000,
                plan_driven_coverage=True, dynamic_reasoning_effort=True,
                materiality_hint=True, unprovable_material_hint=False,
                plan_replay_briefing=True,
                designate_result_confirm=True, anomaly_sweep_gate=True,
                temperature=0.0):
    """Audit `workbook` across as many fresh-context batches as it takes,
    persisting the shared RunState to `run_dir` after each. Resumable: if
    `run_dir/state.json` already exists, picks up where it left off.
    Returns (final_report, coordinator_summary_dict).

    plan_driven_coverage/materiality_hint/designate_result_confirm are
    default on; materiality_hint hard-requires plan_driven_coverage at
    construction, so main()'s CLI layer force-disables it with a notice
    when the latter is off. review_enabled is default off (opt in with
    --review) since it launches a second full conversation per run,
    doubling cost/time — once coverage completes and finalize_report hands
    off to review, the next batch launched is a fresh review_pass=True
    conversation instead of another content slice.

    temperature defaults to 0.0 (deterministic); a non-zero value is the
    only lever that can break a genuine greedy-decoding infinite loop
    (a fresh conversation regenerating an identical stuck sentence every
    round)."""
    llm_client.load_env()
    data = sheet_json.load_workbook_data(workbook)
    manifest = sheet_json.workbook_manifest(data)
    sheet_order = [entry["sheet"] for entry in manifest]
    weights = {entry["sheet"]: sheet_weight(entry["counts"])
               for entry in manifest}
    cycle_groups = []

    # One shared anonymizer across every batch — same real<->token mapping,
    # and one combined leak audit over all batches' payloads.
    anonymizer = build_for_workbook(workbook)

    state = _load_state(run_dir)   # None on a fresh run, a RunState on resume
    base_request = {"workbook": workbook, "note": note}
    if plan_driven_coverage:
        base_request["plan_driven_coverage"] = True
    if dynamic_reasoning_effort:
        base_request["dynamic_reasoning_effort"] = True
    if materiality_hint:
        base_request["materiality_hint"] = True
    if unprovable_material_hint:
        base_request["unprovable_material_hint"] = True
    if plan_replay_briefing:
        base_request["plan_replay_briefing"] = True
    if designate_result_confirm:
        base_request["designate_result_confirm"] = True
    # The sheet-wide structural sweep always runs and reports; this flag
    # controls only whether its high-confidence hits block close_table.
    base_request["anomaly_sweep_gate"] = bool(anomaly_sweep_gate)

    batches = []          # per-batch bookkeeping for the coordinator summary
    all_outbound = []     # concatenated redacted payloads, for one leak audit
    total_usage = {}
    batch_index = _next_batch_index(run_dir)
    report = None
    review_budget_added = False

    while state is None or state.status not in (STATUS_FINALIZED, STATUS_AWAITING_USER):
        is_review_batch = bool(state is not None and state.review_status == "pending")

        if is_review_batch:
            # The cross-phase batch's own finalize_report call just handed
            # off to independent review (ACTION_FINALIZE sets
            # review_status="pending"). Launch it as a FRESH conversation
            # sharing the same state, same as any other batch here — just
            # with the review prompt, its own budget top-up (once), and an
            # unrestricted batch_scope (coverage is already complete; any
            # sheet may need reopen_table, not just this batch's slice).
            if not review_budget_added:
                state.max_actions += review_max_actions
                review_budget_added = True
            this_batch = None
            request = dict(base_request, review_enabled=True,
                           review_pass=True, batch_scope=None)
            policy = MistralPolicy(model=model, anonymizer=anonymizer,
                                   reasoning_effort=reasoning_effort,
                                   plan_driven_coverage=plan_driven_coverage,
                                   use_review_prompt=True,
                                   temperature=temperature)
            label = "review pass"
        else:
            if state is None:
                remaining = list(sheet_order)
            else:
                remaining = [s for s in sheet_order if state.outcome_for(s) is None]
            this_batch = next_batch(remaining, weights, weight_cap,
                                    max_sheets, cycle_groups)

            # Pre-flight budget guard: don't launch a batch that can't make
            # progress because the whole-run action budget is spent.
            if state is not None and state.actions_taken >= state.max_actions:
                print("[coordinator] action budget (%d) exhausted with %d "
                      "sheets still unvisited — stopping."
                      % (state.max_actions, len(remaining)))
                break

            request = dict(base_request, batch_scope=this_batch,
                           review_enabled=review_enabled)
            policy = MistralPolicy(model=model, anonymizer=anonymizer,
                                   reasoning_effort=reasoning_effort,
                                   use_ontology_roles=use_ontology_roles,
                                   plan_driven_coverage=plan_driven_coverage,
                                   materiality_hint=materiality_hint,
                                   unprovable_material_hint=unprovable_material_hint,
                                   designate_result_confirm=designate_result_confirm,
                                   temperature=temperature)
            label = ("cross-phase" if not this_batch
                     else "%d sheets" % len(this_batch))

        # Every batch, including the very first, always passes its own
        # this_batch as batch_scope — skipping the fresh-context reset
        # before cross-phase for a "single-batch-sized" workbook was tried
        # and reverted after it crashed a real run on Mistral's own
        # context-window ceiling.
        orchestrator = Orchestrator(request, policy, max_actions=max_actions,
                                    state=state, progress=progress, quiet=quiet,
                                    context_token_budget=context_token_budget)
        print("[coordinator] batch %d (%s): %s"
              % (batch_index, label, this_batch or "(finalizing)"))

        batch_dir = os.path.join(run_dir, "batch_%03d" % batch_index)
        try:
            with save_on_interrupt(
                    batch_dir, orchestrator, policy, workbook, note,
                    model=model,
                    on_save=lambda: _persist_state(run_dir, orchestrator.state)):
                report = orchestrator.run(batch_scope=this_batch)
        except Exception as exc:
            _persist_state(run_dir, orchestrator.state)
            save_run_record(batch_dir, orchestrator, policy, None, workbook,
                            note, partial=True,
                            extra_summary={"crashed": True, "error": repr(exc),
                                          "batch_index": batch_index})
            print("[coordinator] batch %d CRASHED — state persisted, "
                  "re-run to resume: %s" % (batch_index, run_dir))
            raise

        state = orchestrator.state
        _persist_state(run_dir, state)
        finalized = state.status in (STATUS_FINALIZED, STATUS_AWAITING_USER)
        save_run_record(batch_dir, orchestrator, policy, report, workbook, note,
                        partial=not finalized,
                        extra_summary={"batch_index": batch_index,
                                      "batch_scope": this_batch,
                                      "review_batch": is_review_batch,
                                      "pause_reason": orchestrator.pause_reason})
        all_outbound.extend(policy.outbound_payloads)
        for key, value in (policy.usage or {}).items():
            total_usage[key] = total_usage.get(key, 0) + value
        batches.append({"index": batch_index, "batch_scope": this_batch,
                       "actions_after": state.actions_taken,
                       "status": state.status, "review_batch": is_review_batch,
                       "pause_reason": orchestrator.pause_reason})
        batch_index += 1

        # Safety: an empty/unscoped batch that neither finalized nor made
        # progress — don't spin forever. A handoff to review
        # (review_status == "pending") is genuine progress, caught by the
        # is_review_batch branch next iteration, not a stall.
        if not this_batch and not finalized and state.review_status != "pending":
            print("[coordinator] %s made no finalizing progress — "
                  "stopping to avoid an infinite loop."
                  % ("review pass" if is_review_batch else "cross-phase batch"))
            break

    leaks = leak_audit(anonymizer, all_outbound)
    coordinator_summary = {
        "workbook_file": os.path.basename(workbook),
        "batches": batches,
        "batch_count": len(batches),
        "final_status": state.status if state else None,
        "unvisited_at_end": state.unvisited() if state else None,
        "overall_verdict": report["overall_verdict"] if report else None,
        "total_actions": state.actions_taken if state else 0,
        "total_usage": total_usage,
        "identifier_leaks": leaks,
    }
    # Top-level merged artifacts from the finalizing batch's own report.
    if report is not None:
        with open(os.path.join(run_dir, "report.txt"), "w") as handle:
            handle.write(format_report(report))
        with open(os.path.join(run_dir, "report.json"), "w") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2, default=str)
        # Mirror summary.html to the run root too, not just batch_NNN/.
        # Same try/except discipline as run_io.py's own write: a bug here
        # must never cost report.txt/report.json, already written above.
        try:
            summary_html = render_summary_html(
                build_summary(report, orchestrator.tools))
            with open(os.path.join(run_dir, "summary.html"), "w") as handle:
                handle.write(summary_html)
        except Exception as exc:
            print("WARNING: top-level executive summary generation failed "
                 "(non-fatal, report.txt/report.json are unaffected): %r" % exc)
    with open(os.path.join(run_dir, "coordinator_summary.json"), "w") as handle:
        json.dump(coordinator_summary, handle, ensure_ascii=False, indent=2,
                  default=str)
    return report, coordinator_summary


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Audit a large workbook across multiple context-window-"
                    "bounded batches, sharing one persistent RunState.")
    parser.add_argument("workbook", help="Path to the workbook (.xlsx/.xls)")
    parser.add_argument("--run-dir", help="Checkpoint/artifact folder "
                        "(auto-derived under runs/ if omitted). An existing "
                        "one with state.json is RESUMED.")
    parser.add_argument("--model", default="mistral-medium-2604")
    parser.add_argument("--reasoning-effort", default="none")
    parser.add_argument("--temperature", type=float, default=0.0,
                        help="Sampling temperature (default 0.0 = "
                             "deterministic/greedy). A non-zero value is "
                             "the only lever that can break a genuine "
                             "greedy-decoding infinite loop.")
    parser.add_argument("--note", help="Free-text note passed to every batch")
    parser.add_argument("--max-actions", type=int, default=2500,
                        help="Whole-run cumulative action budget across all "
                             "batches (not per batch).")
    parser.add_argument("--weight-cap", type=int, default=_DEFAULT_BATCH_WEIGHT_CAP)
    parser.add_argument("--max-sheets-per-batch", type=int,
                        default=_DEFAULT_MAX_SHEETS_PER_BATCH)
    parser.add_argument("--plan-only", action="store_true",
                        help="Print the batch plan and exit — no LLM calls")
    parser.add_argument("--no-ontology-roles", action="store_true",
                        help="Opt out of the semantic-role reference "
                             "(ON by default).")
    parser.add_argument("--review", action="store_true",
                        help="Opt in to the independent review pass: once "
                             "coverage is complete, runs one more "
                             "fresh-context batch that critiques the "
                             "walk's own conclusions before finalize_report "
                             "succeeds. Off by default (doubles cost/time "
                             "per run).")
    parser.add_argument("--review-max-actions", type=int, default=60,
                        help="Extra action budget granted to the review "
                             "pass on top of --max-actions.")
    parser.add_argument("--no-plan-driven-coverage", action="store_true",
                        help="Opt out of plan-driven coverage (ON by "
                             "default): the agent declares a model of each "
                             "table (plan_table) and close_table grades "
                             "that declaration against the formula graph, "
                             "instead of dictating that every cell be "
                             "checked. Also force-disables materiality_"
                             "hint, which hard-requires this flag.")
    parser.add_argument("--no-dynamic-reasoning-effort", action="store_true",
                        help="Opt out of per-round reasoning_effort (ON by "
                             "default): picks reasoning_effort per round "
                             "instead of a fixed --reasoning-effort for the "
                             "whole run — see "
                             "Orchestrator._round_reasoning_effort for the "
                             "heuristic.")
    parser.add_argument("--no-materiality-hint", action="store_true",
                        help="Opt out of the materiality hint (ON by "
                             "default): advisory nudge on plan_table when a "
                             "'sample'-disposition region's cells sit in "
                             "the top quartile of the sheet's own "
                             "formula-cell magnitudes. Requires "
                             "--no-plan-driven-coverage not be set.")
    parser.add_argument("--no-plan-replay-briefing", action="store_true",
                        help="Opt out of plan replay (ON by default): a "
                             "fresh batch conversation resuming a table "
                             "that already has a declared plan_table is "
                             "told that plan directly instead of having to "
                             "re-derive it. Requires "
                             "--no-plan-driven-coverage not be set.")
    parser.add_argument("--no-anomaly-sweep-gate", action="store_true",
                        help="Opt out of the structural_anomaly_undisposed "
                             "gate. The sheet-wide anomaly sweep still runs "
                             "and reports every hit; only the close_table "
                             "block on its high-confidence hits is "
                             "disabled.")
    parser.add_argument("--no-designate-result-confirm", action="store_true",
                        help="Opt out of the two-phase designate_result "
                             "confirm (ON by default): the first call on a "
                             "new cell is provisional, a second call "
                             "naming it again commits it.")
    parser.add_argument("--unprovable-material-hint", action="store_true",
                        help="Opt IN to the unprovable-but-material "
                             "advisory (off by default, not yet reviewed "
                             "for a default-on flip): flags a purely "
                             "hand-typed, never-described reading unit, or "
                             "a role='rate' unit with no stated percentage, "
                             "both in the sheet's top-quartile magnitude "
                             "cells. Requires --no-plan-driven-coverage not "
                             "be set.")
    parser.add_argument("--context-token-budget", type=int, default=220000,
                        help="Safety margin under Mistral's 262,144-token "
                             "window. When the latest round's real "
                             "prompt_tokens crosses this, the batch pauses "
                             "cleanly and the coordinator picks the "
                             "unfinished work back up in a fresh "
                             "conversation.")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    # plan_driven_coverage is the one real dependency: materiality_hint
    # hard-requires it at Orchestrator construction, so a bare
    # --no-plan-driven-coverage force-disables materiality_hint too.
    plan_driven_coverage = not args.no_plan_driven_coverage
    materiality_hint = (not args.no_materiality_hint) and plan_driven_coverage
    if not materiality_hint and not args.no_materiality_hint:
        print("[coordinator] --no-plan-driven-coverage: materiality_hint "
              "ist damit ebenfalls aus (es liest plan_table's "
              "Dispositionen).")
    plan_replay_briefing = ((not args.no_plan_replay_briefing)
                            and plan_driven_coverage)
    if not plan_replay_briefing and not args.no_plan_replay_briefing:
        print("[coordinator] --no-plan-driven-coverage: plan_replay_briefing "
              "ist damit ebenfalls aus (es liest plan_table's Deklaration).")
    # Same dependency shape as materiality_hint, but off unless explicitly
    # requested.
    unprovable_material_hint = (args.unprovable_material_hint
                                and plan_driven_coverage)
    if args.unprovable_material_hint and not unprovable_material_hint:
        print("[coordinator] --no-plan-driven-coverage: "
              "unprovable_material_hint bleibt damit aus (es liest "
              "plan_table's Dispositionen).")

    if args.plan_only:
        data = sheet_json.load_workbook_data(args.workbook)
        manifest = sheet_json.workbook_manifest(data)
        order = [e["sheet"] for e in manifest]
        weights = {e["sheet"]: sheet_weight(e["counts"])
                   for e in manifest}
        cycle_groups = []
        plan = plan_all_batches(order, weights, args.weight_cap,
                               args.max_sheets_per_batch, cycle_groups)
        print("[plan] %d sheets -> %d batches (weight_cap=%d, max_sheets=%d)"
              % (len(order), len(plan), args.weight_cap, args.max_sheets_per_batch))
        for i, batch in enumerate(plan):
            total = sum(weights[s] for s in batch)
            print("  batch %d: weight=%d, %d sheets: %s" % (i, total, len(batch), batch))
        print("  + 1 cross-phase tail batch")
        return 0

    run_dir = args.run_dir or run_dir_for(args.workbook, suffix="batched")
    report, summary = run_batched(
        args.workbook, run_dir, model=args.model,
        reasoning_effort=args.reasoning_effort, note=args.note,
        max_actions=args.max_actions, weight_cap=args.weight_cap,
        max_sheets=args.max_sheets_per_batch, quiet=args.quiet,
        use_ontology_roles=not args.no_ontology_roles,
        review_enabled=args.review,
        review_max_actions=args.review_max_actions,
        plan_driven_coverage=plan_driven_coverage,
        context_token_budget=args.context_token_budget,
        dynamic_reasoning_effort=not args.no_dynamic_reasoning_effort,
        materiality_hint=materiality_hint,
        unprovable_material_hint=unprovable_material_hint,
        plan_replay_briefing=plan_replay_briefing,
        designate_result_confirm=not args.no_designate_result_confirm,
        anomaly_sweep_gate=not args.no_anomaly_sweep_gate,
        temperature=args.temperature)
    print("[coordinator artifacts: %s]" % run_dir)
    print()
    print("Batches: %d | total actions: %d | final status: %s | unvisited: %s"
          % (summary["batch_count"], summary["total_actions"],
             summary["final_status"], summary["unvisited_at_end"]))
    if summary["identifier_leaks"]:
        print("!! IDENTIFIER LEAKS: %s" % summary["identifier_leaks"])
    print()
    if report is not None:
        print(format_report(report))
    return 0 if report and report.get("overall_verdict") else 1


if __name__ == "__main__":
    raise SystemExit(main())
