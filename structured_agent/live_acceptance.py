"""Reproducible live acceptance run for the table-walk orchestrator.

Opt-in release/behavior-change gate, not routine CI: offline suites prove
only the deterministic half, so model-behavior changes are accepted here,
by walking the private canonical acceptance fixture through the real Mistral
policy and checking: overall verdict `correct` with full coverage and at
least one verified table; zero identifier leakage across outbound
payloads.

The canonical fixture is intentionally excluded from the public repository.
This harness is retained because the batch coordinator imports leak_audit;
it is not a runnable public acceptance test without private fixtures.

Run:  python -m structured_agent.live_acceptance [--model M]
Exit: 0 = accepted, 1 = one or more criteria failed, 2 = run crashed.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys

if __package__ in (None, ""):  # direct script execution
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from structured_agent import llm_client
from structured_agent.orchestrator import MistralPolicy, Orchestrator
from structured_agent.report import format_report
from structured_agent.run_io import run_dir_for, save_run_record, save_on_interrupt
from structured_agent.transport_anonymizer import build_for_workbook

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CANONICAL_WORKBOOK = os.path.join(
    ROOT, "Test files", "private_acceptance_fixture.xlsx")
CANONICAL_SHEET = "GBK_1+2"
CANONICAL_NOTE = (
    "Bitte belege im Bericht auch die Herkunft der endgültigen ansatzfähigen "
    "Kosten (Provenienz-Abfrage aus dem Evidenz-Graphen).")


def leak_audit(anonymizer, outbound_payloads):
    """Every real identifier form that appears in any outbound payload, via
    Anonymizer.leaked_forms() (the same letter-boundary-guarded match
    redact() itself uses, not a naive substring test)."""
    outbound = json.dumps(outbound_payloads, ensure_ascii=False, default=str)
    leaks = anonymizer.leaked_forms(outbound)
    if "workbook:" in outbound:
        leaks.append("workbook: (slug-bearing internal ID prefix)")
    return leaks


def evaluate(report, orchestrator, leaks, graph_expected):
    """The acceptance criteria as data: [(criterion, passed, detail), ...]."""
    tables = report.get("tables") or []
    table_outcomes = {table["sheet"]: table["outcome"] for table in tables}
    verified_tables = [table["sheet"] for table in tables
                       if table.get("status") == "verified"]
    criteria = [
        ("verdict_correct_full_table_walk",
         report.get("overall_verdict") == "correct"
         and not report.get("forced_finalization")
         and all(outcome != "pending" for outcome in table_outcomes.values())
         and bool(verified_tables),
         {"verdict": report.get("overall_verdict"),
          "forced_finalization": report.get("forced_finalization"),
          "table_outcomes": table_outcomes,
          "verified_tables": verified_tables}),
        ("zero_identifier_leakage", not leaks, {"leaks": leaks}),
    ]
    if graph_expected:
        criteria.append((
            "graph_criteria_unavailable_for_table_walk", False,
            {"message": "The current table-walk report has no stored-finding "
                        "contract yet; run without --require-graph for this "
                        "acceptance layer."},
        ))
    else:
        criteria.append((
            "graph_criteria_not_part_of_table_walk_acceptance", True,
            {"hint": "stored graph findings are outside the current "
                     "table-walk acceptance report contract"},
        ))
    return criteria


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Run and evaluate the canonical table-walk live acceptance.")
    parser.add_argument("--model", default="mistral-medium-2604")
    parser.add_argument("--reasoning-effort", default="none")
    # A full table walk needs an outcome for every sheet plus tested
    # hypotheses; measured comparable walks: 105-119 actions.
    parser.add_argument("--max-actions", type=int, default=220)
    parser.add_argument("--no-ontology-roles", action="store_true",
                        help="Opt out of the semantic-role reference "
                             "(ON by default).")
    parser.add_argument("--require-graph", action="store_true",
                        help="Reject immediately; graph finding storage is "
                             "not part of the current table-walk report "
                             "contract")
    parser.add_argument("--only-sheet", action="append", metavar="SHEET",
                        help="SMOKE RUN: narrow the walk to this sheet "
                             "(repeatable). Records accepted=false, since a "
                             "partial walk is never a workbook acceptance.")
    parser.add_argument("--workbook", default=None, metavar="PATH",
                        help="Audit a different workbook than the canonical "
                             "one. Records accepted=false: the acceptance "
                             "criteria are calibrated against the canonical "
                             "workbook's known content.")
    parser.add_argument("--no-plan-driven-coverage", action="store_true",
                        help="Opt out of plan-driven coverage (ON by "
                             "default): the agent declares a model of each "
                             "table with plan_table and close_table grades "
                             "it against the formula graph. Also "
                             "force-disables materiality_hint, which "
                             "depends on this flag.")
    parser.add_argument("--no-dynamic-reasoning-effort", action="store_true",
                        help="Opt out of per-round reasoning_effort (ON by "
                             "default) — see "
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
                        help="Opt out of plan replay (ON by default). "
                             "Mostly a no-op here: this entrypoint's single "
                             "continuing conversation already has the "
                             "table's plan in its own transcript.")
    parser.add_argument("--no-anomaly-sweep-gate", action="store_true",
                        help="Opt out of the structural_anomaly_undisposed "
                             "gate. The sheet-wide anomaly sweep still runs "
                             "and reports every hit; only the close_table "
                             "block on its high-confidence hits is "
                             "disabled.")
    parser.add_argument("--no-designate-result-confirm", action="store_true",
                        help="Opt out of the two-phase designate_result "
                             "confirm (ON by default): the first call on a "
                             "new cell is provisional, a second call naming "
                             "it again commits it.")
    parser.add_argument("--unprovable-material-hint", action="store_true",
                        help="Opt IN to the unprovable-but-material "
                             "advisory (off by default, not yet reviewed "
                             "for a default-on flip): flags a purely "
                             "hand-typed, never-described reading unit, or "
                             "a role='rate' unit with no stated percentage, "
                             "both in the sheet's top-quartile magnitude "
                             "cells. Requires --no-plan-driven-coverage not "
                             "be set.")
    parser.add_argument("--no-progress", action="store_true",
                        help="Silence the per-action progress lines.")
    parser.add_argument("--out-dir",
                        help="Override the acceptance record directory")
    args = parser.parse_args(argv)

    # plan_driven_coverage is the one real dependency: materiality_hint
    # hard-requires it at Orchestrator construction, so a bare
    # --no-plan-driven-coverage force-disables materiality_hint too.
    plan_driven_coverage = not args.no_plan_driven_coverage
    materiality_hint = (not args.no_materiality_hint) and plan_driven_coverage
    if not materiality_hint and not args.no_materiality_hint:
        print("[live acceptance] --no-plan-driven-coverage: materiality_hint "
              "ist damit ebenfalls aus (es liest plan_table's "
              "Dispositionen).")
    plan_replay_briefing = ((not args.no_plan_replay_briefing)
                            and plan_driven_coverage)
    if not plan_replay_briefing and not args.no_plan_replay_briefing:
        print("[live acceptance] --no-plan-driven-coverage: "
              "plan_replay_briefing ist damit ebenfalls aus (es liest "
              "plan_table's Deklaration).")
    designate_result_confirm = not args.no_designate_result_confirm
    # The sweep always runs and reports; this only controls whether its
    # high-confidence hits block close_table.
    anomaly_sweep_gate = not args.no_anomaly_sweep_gate
    # Same dependency shape as materiality_hint, but off unless explicitly
    # requested.
    unprovable_material_hint = (args.unprovable_material_hint
                                and plan_driven_coverage)
    if args.unprovable_material_hint and not unprovable_material_hint:
        print("[live acceptance] --no-plan-driven-coverage: "
              "unprovable_material_hint bleibt damit aus (es liest "
              "plan_table's Dispositionen).")

    llm_client.load_env()
    graph_expected = False
    if args.require_graph:
        print("REJECTED: --require-graph is not supported by the current "
              "table-walk acceptance report contract.")
        return 1

    stamp = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H-%M-%SZ")
    # One artifact location for every kind of run: acceptance runs land in
    # runs/<local_model|api_model>/ alongside audits, suffixed so they are
    # identifiable at a glance.
    out_dir = args.out_dir or run_dir_for(
        args.workbook or CANONICAL_WORKBOOK, suffix="acceptance", stamp=stamp)
    os.makedirs(out_dir, exist_ok=True)

    workbook = args.workbook or CANONICAL_WORKBOOK
    anonymizer = build_for_workbook(workbook)
    policy = MistralPolicy(model=args.model, anonymizer=anonymizer,
                           reasoning_effort=args.reasoning_effort,
                           use_ontology_roles=not args.no_ontology_roles,
                           plan_driven_coverage=plan_driven_coverage,
                           materiality_hint=materiality_hint,
                           unprovable_material_hint=unprovable_material_hint,
                           designate_result_confirm=designate_result_confirm)
    request = {"workbook": workbook, "note": CANONICAL_NOTE}
    if plan_driven_coverage:
        request["plan_driven_coverage"] = True
    if not args.no_dynamic_reasoning_effort:
        request["dynamic_reasoning_effort"] = True
    if materiality_hint:
        request["materiality_hint"] = True
    if unprovable_material_hint:
        request["unprovable_material_hint"] = True
    if plan_replay_briefing:
        request["plan_replay_briefing"] = True
    if designate_result_confirm:
        request["designate_result_confirm"] = True
    request["anomaly_sweep_gate"] = bool(anomaly_sweep_gate)
    if args.workbook:
        print("[SMOKE RUN - non-canonical workbook %s; the acceptance "
              "criteria are calibrated for the canonical file, so this "
              "records accepted=false]" % os.path.basename(workbook))
    if args.only_sheet:
        request["only_sheets"] = list(args.only_sheet)
        print("[SMOKE RUN — walk narrowed to %s; this is a plumbing check, "
              "NOT an acceptance]" % ", ".join(args.only_sheet))
    # progress=True: without per-action printing, a live run goes silent
    # for its whole duration with no way to tell a working run from a hung
    # one.
    orchestrator = Orchestrator(request, policy,
                                max_actions=args.max_actions,
                                progress=not args.no_progress)
    print("[live acceptance: %s on %s — anonymizer ON, %d identifiers, "
          "ontology-roles %s]"
          % (args.model, CANONICAL_SHEET, len(anonymizer.mapping),
             "OFF" if args.no_ontology_roles else "ON"))

    # Persist the partial trajectory before re-raising — the whole point of
    # a live run — rather than leaving an empty, undiagnosable record.
    try:
        with save_on_interrupt(out_dir, orchestrator, policy, workbook,
                               CANONICAL_NOTE, model=args.model):
            report = orchestrator.run()
    except Exception as exc:
        save_run_record(out_dir, orchestrator, policy, None,
                        CANONICAL_WORKBOOK, CANONICAL_NOTE, partial=True,
                        extra_summary={"accepted": False, "crashed": True,
                                       "error": repr(exc),
                                       "timestamp_utc": stamp,
                                       "model": args.model,
                                       "rounds_completed": len(orchestrator.trajectory)})
        print("CRASHED after %d rounds — partial record: %s"
              % (len(orchestrator.trajectory), out_dir))
        raise

    leaks = leak_audit(anonymizer, policy.outbound_payloads)
    criteria = evaluate(report, orchestrator, leaks, graph_expected)
    if args.only_sheet:
        # A narrowed walk can satisfy coverage trivially; never call that an
        # acceptance.
        criteria.append((
            "not_an_acceptance_scoped_smoke_run", False,
            {"scoped_to": list(args.only_sheet),
             "message": "Coverage was narrowed, so the verdict describes "
                        "these sheets only. Re-run unscoped to accept."},
        ))
    if args.workbook:
        # These criteria encode facts about the canonical workbook only.
        criteria.append((
            "not_an_acceptance_non_canonical_workbook", False,
            {"workbook": os.path.basename(args.workbook),
             "message": "Acceptance criteria are calibrated against the "
                        "canonical workbook. Re-run without --workbook to "
                        "accept."},
        ))
    accepted = all(passed for _, passed, _ in criteria)

    summary = {
        "accepted": accepted,
        "run_kind": "acceptance",
        "timestamp_utc": stamp,
        "model": args.model,
        "sheet": CANONICAL_SHEET,
        "scoped_to": list(args.only_sheet or []) or None,
        "workbook": os.path.basename(args.workbook or CANONICAL_WORKBOOK),
        "plan_driven_coverage": plan_driven_coverage,
        "materiality_hint": materiality_hint,
        "unprovable_material_hint": unprovable_material_hint,
        "plan_replay_briefing": plan_replay_briefing,
        "designate_result_confirm": designate_result_confirm,
        "anomaly_sweep_gate": anomaly_sweep_gate,
        "dynamic_reasoning_effort": not bool(args.no_dynamic_reasoning_effort),
        "ontology_roles": not bool(args.no_ontology_roles),
        "graph_criteria_active": graph_expected,
        "criteria": [{"criterion": name, "passed": passed, "detail": detail}
                     for name, passed, detail in criteria],
    }
    save_run_record(out_dir, orchestrator, policy, report,
                    CANONICAL_WORKBOOK, CANONICAL_NOTE,
                    extra_summary=summary)

    print()
    print(format_report(report))
    print()
    for name, passed, _ in criteria:
        print("%s  %s" % ("PASS" if passed else "FAIL", name))
    print("\n%s — acceptance record: %s"
          % ("ACCEPTED" if accepted else "REJECTED", out_dir))
    return 0 if accepted else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:  # a crashed run is a rejection with exit 2
        print("CRASHED: %r" % exc)
        raise SystemExit(2)
