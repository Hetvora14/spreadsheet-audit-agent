"""Run state, action set, transition rules, and verdict policy for the
table-walk orchestrator.

The agent walks the workbook table by table: full sheet inventory (nothing
pre-filtered), per table a FORMULA-FREE view, label/value-driven hypotheses
tested through the deterministic calculator (which computes AND compares),
formulas unlocked per table only after at least one compared calculation,
a written note (memory) per table, honest reasoned skips, and a final
verdict computed deterministically from the recorded disposals — never set
by the model.

Pure state logic: no I/O, no LLM, no workbook access. The executor
(orchestrator.py) is the only writer; the model only ever sees snapshots.
Python 3.9-compatible.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any, Optional

# The closed action set. Nothing else exists for the agent.
ACTION_LIST_SHEETS = "list_sheets"
ACTION_OPEN_TABLE = "open_table"
ACTION_PROFILE_TABLE = "profile_table"
ACTION_FIND_CELLS = "find_cells"
ACTION_CONSUMERS_OF = "consumers_of"
ACTION_DESCRIBE_TABLE = "describe_table"
ACTION_CALCULATE = "calculate"
ACTION_INSPECT_FORMULAS = "inspect_formulas"
ACTION_NOTE_TABLE = "note_table"
ACTION_RECORD_FINDING = "record_finding"
# Withdraw a previously recorded finding believed wrong. Soft/append-only:
# the finding is never deleted, only flagged retracted (+ reason + evidence),
# so table_status()/compute_verdict()/compute_integrity() stop counting it
# while the history stays visible. Corroborated via the same primitives
# record_finding's own creation-time gates use.
ACTION_RETRACT_FINDING = "retract_finding"
ACTION_TRACE_IMPACT = "trace_impact"
ACTION_CLOSE_TABLE = "close_table"
ACTION_RECORD_ABSTENTION = "record_abstention"
ACTION_REQUEST_USER = "request_user_disambiguation"
ACTION_FINALIZE = "finalize_report"
# Independent-review-only: reopen an already-closed table. The tool schema is
# always sent to the model, but the action is allowed only in the cross phase
# of a request["review_pass"] run; elsewhere it is rejected. Bounded to one
# reopen per sheet.
ACTION_REOPEN_TABLE = "reopen_table"
# Name a cell as one of the workbook's final results. The model supplies the
# interpretation; the deterministic backward slice
# (dependency_graph.backward_slice) decides which other cells could
# mechanically affect it. Available both while a table is open and
# cross-phase.
ACTION_DESIGNATE_RESULT = "designate_result"

# The agent's declared model of one table: archetype, purpose, inputs/
# outputs, the derivation `flow`, and a partition into regions each carrying
# a disposition (verify/sample/exempt). close_table grades it against the
# formula graph. Not a barrier action.
ACTION_PLAN_TABLE = "plan_table"

ALL_ACTIONS = (
    ACTION_LIST_SHEETS,
    ACTION_OPEN_TABLE,
    ACTION_PROFILE_TABLE,
    ACTION_FIND_CELLS,
    ACTION_CONSUMERS_OF,
    ACTION_DESCRIBE_TABLE,
    ACTION_CALCULATE,
    ACTION_INSPECT_FORMULAS,
    ACTION_NOTE_TABLE,
    ACTION_RECORD_FINDING,
    ACTION_RETRACT_FINDING,
    ACTION_TRACE_IMPACT,
    ACTION_CLOSE_TABLE,
    ACTION_RECORD_ABSTENTION,
    ACTION_REQUEST_USER,
    ACTION_FINALIZE,
    ACTION_REOPEN_TABLE,
    ACTION_DESIGNATE_RESULT,
    ACTION_PLAN_TABLE,
)

# Statuses of one run.
STATUS_INIT = "init"
STATUS_INVENTORY = "inventory"
STATUS_TABLE_OPEN = "table_open"
STATUS_AWAITING_USER = "awaiting_user"
STATUS_FINALIZED = "finalized"

STATUS_SEVERITY = {"correct": 0, "unverifiable": 1, "suspicious": 2, "incorrect": 3}

# `_reject()` codes that represent a CORROBORATION-GATE rejection — the
# model self-reported something and the tool checked it against evidence
# already on record and found it unsupported — as opposed to a plain
# argument-shape/mechanical error. Scored by `overclaim_rejection_rate()`.
CORROBORATION_GATE_CODES = frozenset({
    "trace_impact_required",
    "trace_impact_unklar",
    "trace_impact_contradicts_scope",
    "trace_impact_target_not_designated_result",
    "calculate_required_for_finding",
    "calculate_attempt_required_for_abstention",
    "abstention_external_claim_unverified",
    "abstention_unverified_no_landed_test",
    "circular_reference_claim_unverified",
    "finding_based_on_unrelated_hypothesis",
    "note_claim_unverified",
    "note_claim_unverified_row",
    "note_reference_claim_unverified",
    "plan_exemption_unverified",
    "prior_disposal_conflict_unaddressed",
    "self_provable_contradiction_undisposed",
    "structural_anomaly_undisposed",
    "retraction_unverified",
})


def _normalize_cell(address: str) -> str:
    """Bare, uppercased cell address, stripped of any 'Sheet!' qualifier."""
    return address.strip().rpartition("!")[2].upper()


def _normalize_qualified_cell(address: str, default_sheet: "Optional[str]" = None) -> str:
    """Sheet-qualified uppercased cell address ('SHEET!CELL'). A bare cell
    with no '!' falls back to `default_sheet` when given, or is returned
    upper-cased as-is otherwise."""
    text = str(address).strip()
    sheet_part, sep, cell_part = text.rpartition("!")
    if not sep:
        if default_sheet:
            sheet_part, cell_part = default_sheet, text
        else:
            return text.upper()
    return "%s!%s" % (sheet_part.strip().strip("'\"").upper(),
                      cell_part.strip().upper())


def _target_match_map(record: "dict[str, Any]") -> "dict[str, bool]":
    """One entry per compare-target eligible to verify/condemn this table —
    exploratory calls, diverged INPUT cells, and cross_block comparisons are
    excluded, since none are evidence for or against the sheet. True if any
    hypothesis on that target ever matched."""
    targets: dict[str, bool] = {}
    diverged: "set[str]" = set()
    for disposal in record.get("disposals", []):
        if disposal.get("exploratory"):
            continue
        if disposal.get("target_is_input") and not disposal["matched"]:
            continue
        if disposal.get("cross_block"):
            continue
        target = disposal["target_cell"]
        matched = bool(disposal["matched"])
        if not matched:
            diverged.add(target)
        # A hypothesis that restates the target's own formula matches by
        # construction and is not evidence either way, but must never ERASE
        # a genuine prior divergence on the same target.
        if (matched and target in diverged
                and disposal.get("hypothesis_reproduces_target_formula")):
            targets.setdefault(target, False)
            continue
        targets[target] = targets.get(target, False) or matched
    return targets


def unresolved_targets(record: "dict[str, Any]") -> "set[str]":
    """Compare-targets with no matched disposal. Backs a close_table gate
    requiring each one resolved or formally recorded (record_finding /
    record_abstention citing the cell)."""
    return {target for target, matched in _target_match_map(record).items()
           if not matched}


def _cross_target_match_map(cross_checks: "list") -> "dict[str, bool]":
    """Same exclusions and self-confirmation rule as _target_match_map, over
    the flat cross_checks list (the cross-sheet phase has no per-table
    record to nest them in)."""
    targets: dict[str, bool] = {}
    diverged: "set[str]" = set()
    for disposal in cross_checks:
        if disposal.get("exploratory"):
            continue
        if disposal.get("target_is_input") and not disposal["matched"]:
            continue
        if disposal.get("cross_block"):
            continue
        target = disposal["target_cell"]
        matched = bool(disposal["matched"])
        if not matched:
            diverged.add(target)
        if (matched and target in diverged
                and disposal.get("hypothesis_reproduces_target_formula")):
            targets.setdefault(target, False)
            continue
        targets[target] = targets.get(target, False) or matched
    return targets


def unresolved_cross_targets(cross_checks: "list",
                             cited: "Optional[set]" = None) -> "set[str]":
    """Cross-sheet compare-targets with no matched disposal — the cross-phase
    counterpart of unresolved_targets(), backing a gate on ACTION_FINALIZE.

    `cited` (optional): sheet-qualified addresses the caller considers
    corroborated-abstained. A cited target is excluded from the returned
    set, not silently treated as resolved."""
    unresolved = {target for target, matched
                 in _cross_target_match_map(cross_checks).items()
                 if not matched}
    if cited:
        unresolved = {t for t in unresolved
                     if _normalize_qualified_cell(t) not in cited}
    return unresolved


def table_status(record: "dict[str, Any]",
                  cited: "Optional[set]" = None) -> str:
    """Deterministic status of ONE table from its recorded disposals.

    - 'issue'    — a calculation-scope finding, or a compare-target with only
                   diverged disposals not covered by `cited`. File-level
                   defects (scope 'blatt') never touch the verdict.
    - 'verified' — every compare-target has at least one matched disposal.
    - 'partial'  — honestly incomplete coverage: an unchecked variant block,
                   formula cells with no compared calculation, or every
                   diverged non-input target covered by a corroborated
                   record_abstention citing it.
    - 'noted'    — no compared calculations and no formulas (text sheets,
                   annexes).

    `cited` (optional): addresses the caller considers corroborated-
    abstained for this table. A diverged, non-input target in `cited` can
    push the status to 'partial', never to 'verified'.
    """
    cited = cited or set()
    if any(finding.get("scope", "kalkulation") == "kalkulation"
           and not finding.get("retracted")
           for finding in record.get("findings", [])):
        return "issue"
    targets = _target_match_map(record)
    unresolved = {t for t, matched in targets.items() if not matched}
    truly_unresolved = {t for t in unresolved
                        if _normalize_cell(t) not in cited}
    if truly_unresolved:
        return "issue"
    abstained = unresolved  # non-empty here only if fully covered by `cited`
    blocks = record.get("blocks") or []
    if blocks:
        checked = set(d.get("target_block") for d in record.get("disposals", [])
                      if not d.get("exploratory") and d.get("target_block"))
        if set(blocks) - checked:
            return "partial"
    if not targets:
        manifest = record.get("manifest") or {}
        if manifest.get("formulas"):
            return "partial"
        return "noted"
    if abstained:
        return "partial"
    return "verified"


# Combined character budget for carried_forward_briefing() below.
_MAX_BRIEFING_CHARS = 12000


def _briefing_summary(sheet: str, record: "dict[str, Any]") -> str:
    """A short, deterministic one-line status for carried_forward_briefing()
    below, replacing a closed table's full free-text notes in a fresh batch
    conversation's cold-start message."""
    status = table_status(record)
    findings = record.get("findings") or []
    parts = ["Status: %s" % status]
    if findings:
        parts.append("%d Befund(e)" % len(findings))
    if record.get("residue_reason"):
        parts.append("Restanteil-Begründung: %s" % record["residue_reason"])
    open_contradictions = []
    for entry in (record.get("plan") or {}).get("expected_flow", []):
        target = str(entry.get("target") or "")
        if not target:
            continue
        named = any(target in str(c) for finding in findings
                    for c in (finding.get("cells") or []))
        if not named:
            open_contradictions.append(target)
    if open_contradictions:
        parts.append(
            "OFFENER Widerspruch Beschriftung/Formel bei %s (noch nicht als "
            "Befund oder Enthaltung erledigt)"
            % ", ".join(sorted(set(open_contradictions))[:6]))
    return "; ".join(parts)


@dataclass
class RunState:
    """The authoritative, inspectable state of one walk run."""

    request: dict[str, Any]
    status: str = STATUS_INIT
    sheet_names: list = field(default_factory=list)     # full inventory, in file order
    # sheet -> error-cell count, from the inventory (opened or not).
    inventory_errors: dict = field(default_factory=dict)
    open_table: Optional[str] = None
    # sheet -> {"opened": bool, "closed": bool, "disposals": [...],
    #           "notes": [...], "formulas_seen": bool, "manifest": {...}}
    tables: dict = field(default_factory=dict)
    cross_checks: list = field(default_factory=list)    # cross-sheet disposals
    cross_findings: list = field(default_factory=list)  # findings of the cross phase
    # Logged on every trace_impact call; read by record_finding's scope gate.
    impact_traces: list = field(default_factory=list)   # [{cell, result_cells, impact, ...}]
    abstentions: list = field(default_factory=list)     # [{reason}]
    # Every qualified "Sheet!Cell" named as compare_to in a calculate() call,
    # regardless of outcome — proves an attempt was made, the bar
    # record_abstention's corroboration gate needs.
    attempted_calculate_targets: list = field(default_factory=list)
    # {"Sheet!Cell": {"error_code": count}} — calculate() REJECTIONS, so a
    # repeat of the same failure on the same cell is distinguishable from a
    # new attempt.
    calculate_rejection_history: dict = field(default_factory=dict)
    # Deterministic value-propagation: "Sheet!Cell" -> {"value", "reason",
    # "from_finding"}, from record_finding's impact_values mechanism (the
    # corrected figure is computed server-side, never model-supplied).
    # calculate() substitutes it for a raw known-wrong stored value when the
    # cell is read as an input, surfaced as `corrected_inputs_used`.
    # Retracting the originating finding removes its entries too.
    corrected_values: dict = field(default_factory=dict)
    # Sibling of calculate_rejection_history, one level more precise: leaf is
    # {"expression": count} — distinguishes the identical expression
    # resubmitted verbatim from a genuinely evolving hypothesis.
    calculate_rejection_expressions: dict = field(default_factory=dict)
    # Sibling for the case calculate_rejection_history doesn't cover: a
    # genuine numeric divergence (no error code). Keyed by (qualified
    # target, exact expression).
    calculate_divergence_history: dict = field(default_factory=dict)
    # Same repeat-rejection discipline, for table_already_closed rejections
    # (open_table/note_table, both barrier actions).
    table_closed_rejection_history: dict = field(default_factory=dict)
    # Same discipline for record_abstention's own
    # calculate_attempt_required_for_abstention rejection.
    abstention_rejection_history: dict = field(default_factory=dict)
    # Same discipline for close_table's own
    # unresolved_target_needs_resolution rejection.
    close_table_unresolved_rejection_history: dict = field(default_factory=dict)
    blocking_issues: list = field(default_factory=list)  # [{kind, message}]
    pending_question: Optional[dict[str, Any]] = None
    overall_verdict: Optional[str] = None
    report_ready: bool = False
    # Independent-review handoff: None (not requested) -> "pending" (walk
    # finished, review pass hasn't run) -> "done" (review complete).
    review_status: Optional[str] = None
    # sheet -> the reason it was reopened; presence means the sheet has
    # already used its one allowed reopen.
    reopened_sheets: dict = field(default_factory=dict)
    # Cells named as a workbook final result, "Sheet!Cell" keys, unioned
    # across calls. Anchors dependency_graph.backward_slice() for the
    # unresolved_slice_groups() gate at finalize_report.
    designated_results: list = field(default_factory=list)
    # Two-phase designate_result (opt-in): "Sheet!Cell" -> {"reason",
    # "label"} for a cell named once but not yet confirmed by a second call.
    # Deliberately not in designated_results above.
    pending_designated_results: dict = field(default_factory=dict)
    # Monotonic id source for record_finding entries, so retract_finding can
    # name one unambiguously. Findings predating this field have no "id".
    next_finding_id: int = 1
    actions_taken: int = 0
    max_actions: int = 220      # inventory + ~6-10 actions per table + the
                                # cross phase (~15-25 actions) + slack
    action_log: list = field(default_factory=list)

    # -------------------------------------------------------------- tables

    def table(self, sheet: str) -> dict:
        return self.tables.setdefault(sheet, {
            "opened": False, "closed": False, "disposals": [],
            "notes": [], "findings": [], "formulas_seen": False,
            # Exact formula text already returned to the agent. Kept separate
            # from formulas_seen, which only records whether the agent has
            # inspected any formula on this sheet.
            "formula_cells_seen": [],
            "manifest": None, "parts": [],
            # The agent's declared model of this table (ACTION_PLAN_TABLE):
            # {"archetype", "purpose", "inputs", "outputs", "flow",
            #  "regions": [...]}. Latest region declaration covering a cell
            # wins (plan_regions_effective below).
            "plan": None,
            "opened_at": None, "closed_at": None, "visits": 0,
        })

    # ------------------------------------------------ declared table models

    @staticmethod
    def plan_regions_effective(record) -> dict:
        """address -> the region that currently governs it: regions
        accumulate in call order, so the latest declaration wins. Overlap
        WITHIN one plan_table call is rejected separately (region_overlap);
        this is only overlap ACROSS calls."""
        plan = (record or {}).get("plan") or {}
        governing = {}
        for region in plan.get("regions") or []:
            for address in region.get("addresses") or []:
                governing[address] = region
        return governing

    @staticmethod
    def plan_cells_by_disposition(record) -> dict:
        """disposition -> the addresses it currently governs (post
        supersession)."""
        buckets = {"verify": set(), "sample": set(), "exempt": set()}
        for address, region in RunState.plan_regions_effective(record).items():
            bucket = buckets.get(region.get("disposition"))
            if bucket is not None:
                bucket.add(address)
        return buckets

    def outcome_for(self, sheet: str) -> Optional[str]:
        """closed | noted | None — the walk-coverage outcome of one sheet."""
        record = self.tables.get(sheet)
        if not record:
            return None
        if record["closed"]:
            return "closed"
        if record["notes"] and not record["opened"]:
            return "noted"          # reasoned skip from the inventory
        return None

    def unvisited(self) -> list:
        return [name for name in self.sheet_names if self.outcome_for(name) is None]

    def coverage_complete(self) -> bool:
        """Finalize gate: every sheet of the inventory has an outcome —
        closed after auditing, or noted with a reason."""
        return bool(self.sheet_names) and not self.unvisited()

    # ----------------------------------------------------------- transitions

    def allowed_actions(self) -> list:
        """The transition table. The executor rejects anything else."""
        if self.status == STATUS_INIT:
            return [ACTION_LIST_SHEETS]
        if self.status == STATUS_INVENTORY:
            actions = [
                # Read-only fact queries, usable before a table is opened.
                ACTION_PROFILE_TABLE,
                ACTION_FIND_CELLS,
                ACTION_CONSUMERS_OF,
                ACTION_OPEN_TABLE,
                ACTION_NOTE_TABLE,          # reasoned skip of an unopened sheet
                ACTION_RECORD_ABSTENTION,
                ACTION_REQUEST_USER,
                ACTION_FINALIZE,
            ]
            if self.coverage_complete():
                # Cross phase: every sheet has an outcome — cross-sheet
                # hypotheses and findings become available; describe_table/
                # designate_result join too.
                actions = [ACTION_CALCULATE, ACTION_INSPECT_FORMULAS,
                           ACTION_RECORD_FINDING, ACTION_RETRACT_FINDING,
                           ACTION_TRACE_IMPACT,
                           ACTION_DESCRIBE_TABLE, ACTION_DESIGNATE_RESULT] + actions
                if self.request.get("review_pass"):
                    actions = [ACTION_REOPEN_TABLE] + actions
            return actions
        if self.status == STATUS_TABLE_OPEN:
            actions = [ACTION_OPEN_TABLE, ACTION_PROFILE_TABLE, ACTION_FIND_CELLS,
                    ACTION_CONSUMERS_OF, ACTION_DESCRIBE_TABLE,
                    ACTION_INSPECT_FORMULAS,
                    ACTION_CALCULATE, ACTION_NOTE_TABLE, ACTION_RECORD_FINDING,
                    ACTION_RETRACT_FINDING,
                    ACTION_TRACE_IMPACT, ACTION_CLOSE_TABLE,
                    ACTION_RECORD_ABSTENTION, ACTION_REQUEST_USER]
            if self.request.get("plan_driven_coverage"):
                actions = [ACTION_PLAN_TABLE, ACTION_DESIGNATE_RESULT] + actions
                # ACTION_CALCULATE is withheld until a plan_table call has
                # saved any content. record_finding/record_abstention stay
                # ungated.
                if not (self.tables.get(self.open_table) or {}).get("plan"):
                    actions = [a for a in actions if a != ACTION_CALCULATE]
            return actions
        return []  # awaiting_user / finalized are terminal

    def budget_exhausted(self) -> bool:
        return self.actions_taken >= self.max_actions

    # -------------------------------------------------------------- verdict

    def find_finding(self, finding_id: int):
        """Locate a previously recorded finding by its `id` across every
        table's `findings` and `cross_findings`. Returns
        `(sheet_or_None, finding_dict)`, or None. Returns the live dict, not
        a copy."""
        for sheet, record in self.tables.items():
            for finding in record.get("findings", []):
                if finding.get("id") == finding_id:
                    return sheet, finding
        for finding in self.cross_findings:
            if finding.get("id") == finding_id:
                return None, finding
        return None

    def cited_cells_for_sheet(self, sheet: str) -> "set":
        """Cell addresses on `sheet` covered by a corroborated
        record_abstention OR a record_finding citing them directly. Feeds
        `table_status()`'s `cited` param."""
        record = self.tables.get(sheet) or {}
        cited = {_normalize_cell(cell) for finding in record.get("findings", [])
                 for cell in (finding.get("cells") or [])}
        cited |= {_normalize_cell(cell)
                 for abstention in self.abstentions
                 if abstention.get("sheet") == sheet
                 for cell in (abstention.get("cells") or [])}
        return cited

    def cited_cross_cells(self) -> "set":
        """Sheet-qualified addresses covered by a record_finding or a
        corroborated record_abstention anywhere in the cross-phase. Feeds
        `unresolved_cross_targets()`'s `cited` param."""
        cited = {_normalize_qualified_cell(cell)
                for finding in self.cross_findings
                for cell in (finding.get("cells") or [])}
        cited |= {_normalize_qualified_cell(cell, abstention.get("sheet"))
                 for abstention in self.abstentions
                 for cell in (abstention.get("cells") or [])}
        return cited

    def compute_verdict(self) -> str:
        """Deterministic verdict policy. The model can never set this.

        - any table with an unresolved diverged target -> suspicious
        - any cross-sheet target with only diverged disposals, or any
          calculation-scope cross finding -> suspicious
        - else: every opened table verified, full coverage, no abstention,
          no blocking issue, no open question -> correct
        - else -> unverifiable (coverage/abstentions are reported honestly)
        """
        sheet_status = {name: table_status(record, self.cited_cells_for_sheet(name))
                        for name, record in self.tables.items()}
        if "issue" in sheet_status.values():
            return "suspicious"
        if unresolved_cross_targets(self.cross_checks, self.cited_cross_cells()):
            return "suspicious"
        if any(finding.get("scope", "kalkulation") == "kalkulation"
               and not finding.get("retracted")
               for finding in self.cross_findings):
            return "suspicious"
        opened = [name for name, record in self.tables.items() if record["opened"]]
        walked = [name for name in self.sheet_names if name in self.tables]
        clean = (
            self.coverage_complete()
            and opened
            and all(sheet_status[name] != "issue" for name in walked)
            and any(sheet_status[name] == "verified" for name in opened)
            and all(sheet_status[name] != "partial" for name in walked)
            and not self.abstentions
            and not self.blocking_issues
            and self.pending_question is None
        )
        return "correct" if clean else "unverifiable"

    def compute_integrity(self) -> "dict[str, Any]":
        """The file-integrity axis — deliberately separate from the
        calculation verdict, and like it never set by the model.

        Two independent signals, because each covers the other's blind spot:
        - `error_cells_by_sheet` — counted from the inventory, so it covers
          sheets never opened;
        - `reported_defects` — what the agent actually wrote down.
        `undocumented_damage` is the gap between them: a coverage fact to
        report, not a verdict.
        """
        error_cells = {name: count
                       for name, count in self.inventory_errors.items() if count}
        reported: list = []
        for name in self.sheet_names:
            record = self.tables.get(name) or {}
            for finding in record.get("findings", []):
                if finding.get("scope") == "blatt" and not finding.get("retracted"):
                    reported.append({"sheet": name,
                                     "description": finding.get("description"),
                                     "cells": finding.get("cells") or []})
        for finding in self.cross_findings:
            if finding.get("scope") == "blatt" and not finding.get("retracted"):
                reported.append({"sheet": None,
                                 "description": finding.get("description"),
                                 "cells": finding.get("cells") or []})
        documented = set(item["sheet"] for item in reported if item["sheet"])
        return {
            "status": "damaged" if (error_cells or reported) else "intact",
            "error_cells_by_sheet": error_cells,
            "error_cells_total": sum(error_cells.values()),
            "reported_defects": reported,
            "undocumented_damage": sorted(
                name for name in error_cells if name not in documented),
        }

    def repeat_failure_rate(self) -> "dict[str, Any]":
        """The headline diagnostic metric: what share of `calculate()`
        rejections are a repeat of the exact same error code on the exact
        same target cell within this run. Pure function of
        `calculate_rejection_history`; a "repeat" is any occurrence beyond
        the first for a given (target, error_code) pair. Scoped to
        REJECTIONS only, not DIVERGENCES (calculate_divergence_history).

        Also splits genuine repeats (the identical expression resubmitted)
        from evolving-hypothesis repeats (a different expression, same
        target/code), via `calculate_rejection_expressions`. The split
        fields are only added when that field has data for at least one
        repeat."""
        by_code: "dict[str, dict[str, int]]" = {}
        genuine_by_code: "dict[str, int]" = {}
        evolving_by_code: "dict[str, int]" = {}
        variants_known = False
        for target, per_cell in self.calculate_rejection_history.items():
            variants_for_target = self.calculate_rejection_expressions.get(target, {})
            for code, count in per_cell.items():
                bucket = by_code.setdefault(code, {"total": 0, "repeats": 0})
                bucket["total"] += count
                repeats = max(0, count - 1)
                bucket["repeats"] += repeats
                if repeats:
                    distinct = variants_for_target.get(code)
                    if distinct:
                        variants_known = True
                        distinct_count = len(distinct)
                        genuine = max(0, count - distinct_count)
                        evolving = max(0, distinct_count - 1)
                        genuine_by_code[code] = genuine_by_code.get(code, 0) + genuine
                        evolving_by_code[code] = evolving_by_code.get(code, 0) + evolving
        by_code_rates = {}
        for code, v in by_code.items():
            entry = {"total": v["total"], "repeats": v["repeats"],
                     "rate": (v["repeats"] / v["total"]) if v["total"] else 0.0}
            if code in genuine_by_code or code in evolving_by_code:
                entry["genuine_repeats"] = genuine_by_code.get(code, 0)
                entry["evolving_hypothesis_repeats"] = evolving_by_code.get(code, 0)
            by_code_rates[code] = entry
        total = sum(v["total"] for v in by_code.values())
        repeats = sum(v["repeats"] for v in by_code.values())
        result = {
            "total_rejections": total,
            "repeat_rejections": repeats,
            "rate": (repeats / total) if total else 0.0,
            "by_error_code": by_code_rates,
        }
        if variants_known:
            genuine_total = sum(genuine_by_code.values())
            evolving_total = sum(evolving_by_code.values())
            result["genuine_repeats"] = genuine_total
            result["evolving_hypothesis_repeats"] = evolving_total
            result["genuine_repeat_rate"] = (
                (genuine_total / repeats) if repeats else 0.0)
        return result

    def overclaim_rejection_rate(self) -> "dict[str, Any]":
        """Of every action attempted this run, what share were rejected
        specifically by a corroboration gate (see `CORROBORATION_GATE_
        CODES`). Pure function of `action_log`."""
        total = len(self.action_log)
        by_code: "dict[str, int]" = {}
        for entry in self.action_log:
            if entry.get("accepted"):
                continue
            code = entry.get("error")
            if code in CORROBORATION_GATE_CODES:
                by_code[code] = by_code.get(code, 0) + 1
        gate_rejections = sum(by_code.values())
        return {
            "total_actions": total,
            "gate_rejections": gate_rejections,
            "rate": (gate_rejections / total) if total else 0.0,
            "by_code": by_code,
        }

    def sheet_completion_rate(self) -> "dict[str, Any]":
        """Of every sheet in the inventory, what share reached a real walk
        outcome ('closed' or 'noted')."""
        total = len(self.sheet_names)
        completed = [s for s in self.sheet_names if self.outcome_for(s)]
        return {
            "total_sheets": total,
            "completed_sheets": len(completed),
            "rate": (len(completed) / total) if total else 0.0,
            "unvisited": sorted(set(self.sheet_names) - set(completed)),
        }

    def wasted_action_rate(self) -> "dict[str, Any]":
        """Of every action attempted this run, what share were rejected
        outright — broader than `overclaim_rejection_rate`, which scores
        only the corroboration-gate subset."""
        total = len(self.action_log)
        by_action: "dict[str, int]" = {}
        rejected = 0
        for entry in self.action_log:
            if entry.get("accepted"):
                continue
            rejected += 1
            name = entry.get("action") or "?"
            by_action[name] = by_action.get(name, 0) + 1
        return {
            "total_actions": total,
            "rejected_actions": rejected,
            "rate": (rejected / total) if total else 0.0,
            "by_action": by_action,
        }

    def actions_per_unit(self) -> "dict[str, Any]":
        """A coarse efficiency ratio: actions per closed table and per
        non-retracted finding. None for either ratio when the denominator
        is zero."""
        closed_tables = sum(1 for r in self.tables.values() if r.get("closed"))
        findings = 0
        for record in self.tables.values():
            findings += sum(1 for f in record.get("findings") or []
                            if not f.get("retracted"))
        findings += sum(1 for f in self.cross_findings if not f.get("retracted"))
        return {
            "actions_taken": self.actions_taken,
            "closed_tables": closed_tables,
            "findings": findings,
            "actions_per_closed_table": (
                (self.actions_taken / closed_tables) if closed_tables else None),
            "actions_per_finding": (
                (self.actions_taken / findings) if findings else None),
        }

    # ------------------------------------------------------------- snapshot

    def snapshot(self) -> dict[str, Any]:
        """The state view sent to the model each round, without the local path."""
        request = dict(self.request)
        request.pop("workbook", None)
        batch_scope = self.request.get("batch_scope")
        tables = {}
        for name in self.sheet_names:
            record = self.tables.get(name)
            if not record:
                tables[name] = "pending"
                continue
            if record["closed"]:
                tables[name] = "closed:%s" % table_status(record)
            elif record["opened"]:
                tables[name] = "open"
            elif record["notes"]:
                tables[name] = "noted"
            else:
                tables[name] = "pending"
        return {
            "request": request,
            "status": self.status,
            "open_table": self.open_table,
            "tables": tables,
            "cross_phase": self.status == STATUS_INVENTORY and self.coverage_complete(),
            "cross_checks": {
                item["target_cell"]: ("matched" if item["matched"] else "diverged")
                for item in self.cross_checks if not item.get("exploratory")
            },
            "unvisited": self.unvisited(),
            # In a batched run only these sheets may be newly opened this
            # pass. None on an ordinary single-pass run.
            "batch_scope": list(batch_scope) if batch_scope is not None else None,
            "review_status": self.review_status,
            "reopened_sheets": dict(self.reopened_sheets),
            "designated_results": list(self.designated_results),
            # Additive nudge, never a gate: designated_results is resent
            # bare every round, so this note steers the model toward
            # `retract_result` only on real new evidence rather than
            # re-litigating already-settled cells.
            "designated_results_note": (
                "Diese Zellen sind bereits ENDGUELTIG bestaetigte "
                "Endergebnisse -- kein erneuter designate_result-Aufruf "
                "noetig, solange sich nichts geaendert hat. Nur bei "
                "echter NEUER Evidenz, dass eine davon FALSCH ist: "
                "designate_result(cells=[...], retract=true, "
                "superseded_by='<andere bereits bestaetigte Zelle>')."
                if self.designated_results else None
            ),
            "pending_designated_results": dict(self.pending_designated_results),
            "abstentions": list(self.abstentions),
            "blocking_issues": list(self.blocking_issues),
            "pending_question": self.pending_question,
            "actions_taken": self.actions_taken,
            "actions_remaining": max(0, self.max_actions - self.actions_taken),
            "allowed_actions": self.allowed_actions(),
        }

    def carried_forward_briefing(self) -> "dict[str, Any]":
        """One-time catch-up briefing for a fresh conversation's first
        message: the durable per-table record of every sheet with a coverage
        outcome, plus cross-phase findings, plus a light-weight summary of
        the OPEN table's own already-matched cells. Exists for a batched
        run's fresh conversation resuming a walk an earlier conversation
        left partway. Called once per conversation, before the first
        message is built.

        Bounded by _MAX_BRIEFING_CHARS. Notes are summarized, not sent
        verbatim (_briefing_summary); findings are sent in full. Cross-phase
        findings first, then per-sheet entries in sheet_names order. Each
        pool guarantees at least one entry even over budget. Truncation is
        always reported, never silent."""
        budget = _MAX_BRIEFING_CHARS
        used = 0

        cross_findings = []
        cross_omitted = 0
        for finding in self.cross_findings:
            size = len(finding.get("description") or "")
            if cross_findings and used + size > budget:
                cross_omitted += 1
                continue
            cross_findings.append(finding)
            used += size

        closed_tables = []
        omitted_sheets = []
        for name in self.sheet_names:
            if self.outcome_for(name) is None:
                continue
            record = self.tables.get(name) or {}
            findings = list(record.get("findings") or [])
            if not record.get("notes") and not findings:
                continue
            summary = _briefing_summary(name, record)
            size = (len(name) + len(summary)
                    + sum(len(f.get("description") or "") for f in findings))
            if closed_tables and used + size > budget:
                omitted_sheets.append(name)
                continue
            closed_tables.append({"sheet": name, "summary": summary,
                                  "findings": findings})
            used += size

        # The open table's own already-matched cells and open findings, so a
        # fresh batch resuming mid-sheet doesn't re-verify or re-file the
        # same things from scratch.
        open_table_briefing = None
        if self.open_table and self.outcome_for(self.open_table) is None:
            record = self.tables.get(self.open_table) or {}
            disposals = record.get("disposals") or []
            matched_cells = sorted({
                d["target_cell"] for d in disposals
                if d.get("matched") and not d.get("exploratory")})
            diverged_targets = {
                d["target_cell"] for d in disposals
                if not d.get("matched") and not d.get("exploratory")}
            diverged_open = sorted(diverged_targets - set(matched_cells))
            open_findings = [
                {"cells": f.get("cells"), "description": f.get("description")}
                for f in (record.get("findings") or [])
                if not f.get("retracted")]
            if matched_cells or diverged_open or open_findings:
                cells_text = ",".join(matched_cells)
                findings_text = "".join(
                    str(f.get("description") or "") for f in open_findings)
                size = (len(self.open_table) + len(cells_text)
                        + len(findings_text) + 40)
                if used + size <= budget or not (closed_tables or cross_findings):
                    open_table_briefing = {
                        "sheet": self.open_table,
                        "already_matched_cells": matched_cells,
                        "still_open_divergence_count": len(diverged_open),
                        "open_findings": open_findings,
                    }
                    used += size

        return {
            "closed_tables": closed_tables,
            "cross_findings": cross_findings,
            "open_table": open_table_briefing,
            "truncated": bool(omitted_sheets or cross_omitted),
            "omitted_sheets": omitted_sheets,
            "cross_findings_omitted": cross_omitted,
        }


# Serialization — checkpoint a RunState between batches of a multi-pass run.
# Module-level functions, not methods, so RunState stays free of I/O.

_STATE_SCHEMA_VERSION = 1


def state_to_dict(state: "RunState") -> "dict[str, Any]":
    """A JSON-safe dict wrapping the full RunState."""
    return {"schema_version": _STATE_SCHEMA_VERSION,
            "state": dataclasses.asdict(state)}


def state_from_dict(payload: "dict[str, Any]") -> "RunState":
    """Reconstruct a RunState from state_to_dict()'s output. Unknown keys are
    dropped and missing known keys fall back to their dataclass defaults, so
    a checkpoint written by an older or newer field set still loads."""
    data = payload["state"]
    known = {f.name for f in dataclasses.fields(RunState)}
    return RunState(**{k: v for k, v in data.items() if k in known})
