"""Report-building layer for the table-walk orchestrator: everything that
turns a finished/in-progress RunState into the human- and machine-facing
report lives here, separate from the executor (orchestrator.Orchestrator)
that drives the walk itself.

ReportBuilder holds exactly the handful of values a report needs
(tools, state, policy, and the verdict-related fields Orchestrator.run()
computes at the end) — nothing here talks to the LLM or mutates state.
`format_report(report)` renders an already-built report dict to the
German-language plain-text report; it takes a plain dict so it composes
with a saved/reloaded report.json as easily as a live run's own report().
"""
from __future__ import annotations

import json
import re

from structured_agent import error_types
from structured_agent.run_state import (
    STATUS_SEVERITY, table_status, unresolved_targets, unresolved_cross_targets,
    _normalize_cell, _normalize_qualified_cell)
from structured_agent.agent_tools import _CELL_RE

# See ReportBuilder.build()'s residue_count_claim_mismatch for what this
# catches: the model's own prose sometimes quotes the tool's own field name
# and a now-stale number, copied forward rather than re-read.
_RESIDUE_COUNT_CLAIM_RE = re.compile(
    r"residue_on_slice_count[:\s]+(\d+)", re.IGNORECASE)

_CAPTION_STOPWORDS = frozenset((
    "der", "die", "das", "den", "dem", "des", "ein", "eine", "einen",
    "und", "oder", "für", "von", "im", "in", "mit", "ohne", "zu",
    "pro", "am", "an", "auf", "aus", "bei",
))

# Which record_finding rejections mean "the claim itself was never
# disputed, only reachability to the final result couldn't be proven" — a
# strict subset of CORROBORATION_GATE_CODES, narrowed to the trace_impact
# family. This gate is correct and untouched; what's downstream is
# _anomaly_dispositions' own pass below.
_REACHABILITY_BLOCK_CODES = frozenset({
    "trace_impact_required",
    "trace_impact_unklar",
    "trace_impact_contradicts_scope",
    "trace_impact_target_not_designated_result",
})


def label_caption_mismatch(caption, label, label_parts=None):
    """Does a self-authored caption share any vocabulary at all with the
    cell's own structural row label? Advisory only, never a gate. Pure
    word-overlap, no vocabulary table — deliberately topic-neutral, per
    this project's charter against hardcoded per-topic vocabulary. Matching
    is substring-based (>=4 chars on the shorter side), not exact-token
    equality, since German freely compounds nouns and an exact-token check
    would false-positive on a legitimate paraphrase.

    Returns True only when both strings tokenize to at least one word each
    and no caption token shares a substring with any label token; an
    empty/missing label or caption is silent.

    `label_parts` (optional): the row's other text cells, checked in
    addition to `label` — needed since `label` alone is only the row's
    leftmost text cell, which for an outline-numbered row can be a bare
    enumerator with the real descriptive text one column over."""
    def tokens(text):
        words = re.findall(r"[a-zA-ZäöüßÄÖÜ]+", str(text or "").lower())
        return [w for w in words if w not in _CAPTION_STOPWORDS and len(w) > 1]
    caption_tokens = tokens(caption)
    label_tokens = tokens(label)
    for part in (label_parts or []):
        label_tokens += tokens(part)
    if not caption_tokens or not label_tokens:
        return False
    for ct in caption_tokens:
        for lt in label_tokens:
            shorter, longer = (ct, lt) if len(ct) <= len(lt) else (lt, ct)
            if len(shorter) >= 4 and shorter in longer:
                return False
    return True


def _flagged_input_cells(state):
    """Every cell cited in an active (non-retracted) finding or abstention
    anywhere in the run, canonical 'SHEET!CELL' form — the population
    `_input_taint_note` below checks a table_report entry's real formula
    inputs against."""
    out = set()
    for table in state.tables.values():
        sheet = table.get("sheet")
        for finding in table.get("findings", []):
            if finding.get("retracted"):
                continue
            for cell in finding.get("cells") or []:
                out.add(_normalize_qualified_cell(cell, sheet))
    for finding in state.cross_findings:
        if finding.get("retracted"):
            continue
        for cell in finding.get("cells") or []:
            out.add(_normalize_qualified_cell(cell))
    for entry in state.abstentions:
        sheet = entry.get("sheet")
        for cell in entry.get("cells") or []:
            out.add(_normalize_qualified_cell(cell, sheet))
    return out


def _input_taint_note(tools, sheet, address, flagged_cells, depth=1):
    """Does this cell's own formula read — directly, one hop — a cell
    already cited in an active finding/abstention elsewhere in the run?
    Deliberately one hop, not a full dependency-graph walk (same bounded,
    local, text-only discipline as `agent_tools.TableWalkTools._taint_
    chain`); `depth` lets a caller extend it without a second mechanism.
    Advisory only — never changes `matched`/any verdict. Returns the
    flagged cell's canonical key, or None."""
    if depth <= 0 or not tools:
        return None
    formula = tools._formula_of(sheet, address)
    if not formula:
        return None
    for match in _CELL_RE.finditer(formula):
        ref_sheet = (match.group("qsheet") or match.group("sheet") or sheet)
        ref_sheet = ref_sheet.strip().strip("'") if ref_sheet else sheet
        ref_address = "%s%s" % (match.group("col"), match.group("row"))
        ref_key = _normalize_qualified_cell(ref_address, ref_sheet)
        if ref_key in flagged_cells:
            return ref_key
        nested = _input_taint_note(tools, ref_sheet, ref_address,
                                   flagged_cells, depth - 1)
        if nested:
            return nested
    return None


def _apply_input_taint(report_summary, tools, flagged_cells):
    """Mutates a copy of `report_summary`, attaching
    `depends_on_flagged_input`/`flagged_input_cell` to every `headline`
    entry whose own real formula reads an already-flagged cell. Applies to
    `headline` only — `close_table`'s `table_report` applies this same
    check itself, see `_table_report_entries`."""
    if not report_summary or not flagged_cells:
        return report_summary
    out = dict(report_summary)
    headline = []
    for entry in out.get("headline") or []:
        entry = dict(entry)
        for fact in entry.get("cells") or []:
            hit = _input_taint_note(tools, fact.get("sheet"), fact.get("cell"),
                                    flagged_cells)
            if hit:
                entry["depends_on_flagged_input"] = True
                entry["flagged_input_cell"] = hit
                break
        headline.append(entry)
    if headline:
        out["headline"] = headline
    return out


def _canon_cell(cell, default_sheet=None):
    """'Sheet!CELL' canonical key with the sheet name's case preserved —
    only the cell address is upper-cased. Deliberately not
    `_normalize_qualified_cell` (which upper-cases the sheet too): sheet
    names here are real, case-sensitive identifiers, and comparing against
    `state.sheet_names`/`state.tables` keys needs the original case."""
    text = str(cell).strip()
    sheet_part, sep, cell_part = text.rpartition("!")
    if not sep:
        if default_sheet:
            return "%s!%s" % (default_sheet, text.upper())
        return text.upper()
    return "%s!%s" % (sheet_part.strip().strip("'\""), cell_part.strip().upper())


def _sheet_families(state, sheet_groups):
    """Group every real sheet into families for the Wichtige-Prüfungen
    section — one table per family, not one per literal sheet, since
    sheets are commonly split into near-duplicate year/variant sets (e.g.
    kk_1/kk_2/kk_3) that read far better combined.

    Seeded from the agent's own accepted `report_summary.sheet_groups`
    (ACTION_FINALIZE validates every named sheet is real). Grouping is
    deliberately agent-judged, not clustered by name/structure — naming
    patterns don't reliably mean "same thing repeated." Any sheet the
    agent never mentions becomes its own singleton family."""
    families = []
    covered = set()
    for group in (sheet_groups or []):
        sheets = [s for s in (group.get("sheets") or []) if s not in covered]
        if not sheets:
            continue
        families.append({"label": group.get("label") or "/".join(sheets),
                         "sheets": sheets})
        covered.update(sheets)
    for name in state.sheet_names:
        if name not in covered:
            families.append({"label": name, "sheets": [name]})
            covered.add(name)
    return families


def _family_on_slice(tools, state, sheets):
    """Does any cell on one of `sheets` sit on the backward slice from
    state.designated_results? Reuses the same `slice_from()` primitive
    `_result_verdict`/`_role_coverage` already call."""
    if not state.designated_results:
        return False
    slice_result = tools.slice_from(state.designated_results)
    if not slice_result.get("ok"):
        return False
    sheet_set = set(sheets)
    for key in slice_result["cells"]:
        if _canon_cell(key).split("!", 1)[0] in sheet_set:
            return True
    for cell in state.designated_results:
        if _canon_cell(cell).split("!", 1)[0] in sheet_set:
            return True
    return False


def _family_has_kalkulation_finding(state, sheets):
    """Does any sheet in `sheets` carry an active (non-retracted)
    scope='kalkulation' finding, as opposed to scope='blatt' file damage."""
    sheet_set = set(sheets)
    for name, table in state.tables.items():
        if name not in sheet_set:
            continue
        for finding in table.get("findings") or []:
            if (finding.get("scope", "kalkulation") == "kalkulation"
                    and not finding.get("retracted")):
                return True
    for finding in state.cross_findings:
        if (finding.get("retracted")
                or finding.get("scope", "kalkulation") != "kalkulation"):
            continue
        for cell in finding.get("cells") or []:
            if _canon_cell(cell).split("!", 1)[0] in sheet_set:
                return True
    return False


def _family_relevance(state, tools, sheets, headline, table_report_entries):
    """The deterministic floor for whether a sheet family deserves a full
    Wichtige-Prüfungen table or a one-line mention — computed, never
    trusted from an agent self-report. "full" when the family sits on the
    backward slice to a designated result, carries an active
    scope='kalkulation' finding, or the agent already featured one of its
    sheets in `headline` or a `table_report` entry; "scaffolding"
    otherwise."""
    if _family_on_slice(tools, state, sheets):
        return "full"
    if _family_has_kalkulation_finding(state, sheets):
        return "full"
    sheet_set = set(sheets)
    for entry in (headline or []):
        for fact in entry.get("cells") or []:
            if fact.get("sheet") in sheet_set:
                return "full"
    for entry in (table_report_entries or []):
        for cell in entry.get("cells") or []:
            if _canon_cell(cell or "").split("!", 1)[0] in sheet_set:
                return "full"
    return "scaffolding"


def _sheet_family_summary(state, tools, report_summary, table_report_entries):
    """One entry per sheet family ({label, sheets, relevance}), the single
    structure executive_summary.py groups the Wichtige-Prüfungen section
    by."""
    report_summary = report_summary or {}
    families = _sheet_families(state, report_summary.get("sheet_groups"))
    headline = report_summary.get("headline") or []
    for family in families:
        family["relevance"] = _family_relevance(
            state, tools, family["sheets"], headline, table_report_entries)
    return families


def _broken_cell_entry(sheet, run):
    """One de-duplicated broken-cells entry from a contiguous run of
    (row, address, description) tuples sharing one (sheet, column) — see
    `_broken_cell_entries`."""
    _, address, _ = run[0]
    cells = ["%s!%s" % (sheet, r[1]) for r in run]
    cause = next((r[2] for r in run if r[2]), None)
    if not cause:
        cause = ("Formel verweist auf eine gelöschte oder ungültige Zelle "
                 "(Excel-Fehlerwert).")
    return {"sheet": sheet, "cell": "%s!%s" % (sheet, address),
           "cells": cells, "count": len(cells), "cause": cause[:400]}


def _broken_cell_entries(state, tools):
    """The 'Auffällige/beschädigte Zellen' section: cells whose own value
    is a literal Excel error — file damage, the same axis
    `state.compute_integrity()` keeps separate from the calculation
    verdict. Deliberately not the broader `anomaly_dispositions` signal
    set, which is calculation-level suspicion about a formula that still
    computes a value.

    Only cells that actually matter get named: either the agent already
    filed a `scope='blatt'` finding about it, or it reaches the backward
    slice to a designated result. Pure scaffolding-sheet damage is dropped
    entirely.

    De-duplicated by root cause, never listed cell-by-cell — real corpus
    volumes run 100-450+ error cells per workbook, almost always one
    broken reference repeated down a whole range."""
    integrity = state.compute_integrity()
    documented = {}
    for item in integrity.get("reported_defects") or []:
        sheet = item.get("sheet")
        for cell in item.get("cells") or []:
            documented[_canon_cell(cell, sheet)] = item.get("description")

    # table_report entries whose cited cells are majority literal-error-
    # valued route here too, regardless of the agent's own status label —
    # `_table_report_entries` excludes these same entries so a cell never
    # appears in both sections.
    for name, record in state.tables.items():
        for entry in record.get("table_report") or []:
            cells = entry.get("cells") or []
            if not _is_majority_error_cells(cells, tools):
                continue
            for cell in cells:
                documented.setdefault(_canon_cell(cell, name), entry.get("note"))

    slice_keys = set()
    if state.designated_results:
        slice_result = tools.slice_from(state.designated_results)
        if slice_result.get("ok"):
            slice_keys = {_canon_cell(c) for c in slice_result["cells"]}
            slice_keys |= {_canon_cell(c) for c in state.designated_results}

    candidates = []  # [(sheet, bare_address, description_or_None)]
    seen = set(documented)
    for key, description in documented.items():
        sheet, _sep, address = key.rpartition("!")
        candidates.append((sheet, address, description))
    for name, record in state.tables.items():
        if not record.get("opened"):
            continue
        for address in tools._error_cells_of(name):
            key = _canon_cell(address, name)
            if key in seen:
                continue
            if slice_keys and key not in slice_keys:
                continue  # off the path to the result — pure noise
            seen.add(key)
            candidates.append((name, address, None))

    def _col_row(addr):
        match = re.match(r"([A-Z]+)([0-9]+)$", addr.upper())
        return (match.group(1), int(match.group(2))) if match else (addr, 0)

    by_sheet_col = {}
    for sheet, addr, desc in candidates:
        col, row = _col_row(addr)
        by_sheet_col.setdefault((sheet, col), []).append((row, addr, desc))

    entries = []
    for (sheet, _col), rows in by_sheet_col.items():
        rows.sort(key=lambda r: r[0])
        run = [rows[0]]
        for prev, cur in zip(rows, rows[1:]):
            if cur[0] - prev[0] <= 2:
                run.append(cur)
            else:
                entries.append(_broken_cell_entry(sheet, run))
                run = [cur]
        entries.append(_broken_cell_entry(sheet, run))
    entries.sort(key=lambda e: (e["sheet"], e["cell"]))
    return entries


def _is_majority_error_cells(cells, tools):
    """Do at least half of `cells` hold a literal Excel error value?
    Shared by `_broken_cell_entries` and `_table_report_entries` — one
    boundary, checked once, so a cell can never end up in both sections."""
    if not cells:
        return False
    hits = 0
    for cell in cells:
        sheet, _sep, address = str(cell).rpartition("!")
        if address.upper() in tools._error_cells_of(sheet):
            hits += 1
    return hits * 2 >= len(cells)


def _table_report_entries(state, tools, flagged_cells):
    """The sole source of Wichtige-Prüfungen content — see `close_table`'s
    `table_report` argument (orchestrator.py's ACTION_CLOSE_TABLE handler):
    the agent writes its own comprehensive, per-table account, and every
    entry carries the real reported/computed/difference numbers from
    whichever disposal/finding backed it — the agent supplies
    cells/status/note, the tool looks up the numbers.

    Majority-error-cell entries are excluded here (see
    `_is_majority_error_cells`) and picked up by `_broken_cell_entries`
    instead. Input-taint propagation applies directly here (see
    `_input_taint_note`), the same false-clear fix `_apply_input_taint`
    makes for `headline`.

    `per_cell`/`unverified_cells` pass through unchanged from
    `Orchestrator._grade_table_report_entries`."""
    entries = []
    for name, record in state.tables.items():
        for entry in record.get("table_report") or []:
            cells = entry.get("cells") or []
            if _is_majority_error_cells(cells, tools):
                continue
            item = {
                "sheet": name, "cells": cells,
                "status": entry.get("status"), "note": entry.get("note"),
                "reported": entry.get("reported"),
                "computed": entry.get("computed"),
                "difference": entry.get("difference"),
                "per_cell": entry.get("per_cell") or [],
                "unverified_cells": entry.get("unverified_cells") or [],
            }
            if item["status"] == "correct" and flagged_cells:
                for cell in cells:
                    sheet, _sep, address = str(cell).rpartition("!")
                    hit = _input_taint_note(tools, sheet.strip("'"), address,
                                            flagged_cells)
                    if hit:
                        item["depends_on_flagged_input"] = True
                        item["flagged_input_cell"] = hit
                        break
            entries.append(item)
    return entries


def _plan_summary(plan):
    """The agent's declared model of a table, compacted for the report.

    Region cell ADDRESSES are dropped (a region can hold thousands, and the
    extent the agent actually wrote is the readable form anyway); everything
    a human needs to judge the interpretation is kept."""
    if not plan or not (plan.get("regions") or []):
        return None
    return {
        "archetype": plan.get("archetype"),
        "purpose": plan.get("purpose"),
        "inputs": plan.get("inputs"),
        "outputs": plan.get("outputs"),
        "flow": plan.get("flow"),
        # What the labels demanded, kept next to what the formulas do. Only
        # lines that HELD are summarized here — a contradicted line gets
        # its own, more prominent section (anomaly_dispositions).
        "expected_flow_consistent": plan.get("expected_flow_consistent"),
        "expected_flow_contradicted_count": len(
            plan.get("expected_flow") or []) or None,
        # cell_count is the gated formula cells the region governs;
        # extent_cells is the raw geometric size of the range the agent
        # wrote, kept separate so a huge range can't read as fully checked.
        "regions": [{"cells": region.get("cells"),
                     "label": region.get("label"),
                     "disposition": region.get("disposition"),
                     "reason": region.get("reason"),
                     "cell_count": len(region.get("addresses") or []),
                     "extent_cells": region.get("extent_cells")}
                    for region in plan["regions"]],
    }


def _human_time(epoch):
    """Local-time 'YYYY-MM-DD HH:MM:SS.mmm' for a time.time() float, or None.
    Kept ALONGSIDE the raw epoch float (never a replacement) — the epoch stays
    the diffable/sortable value, this is purely for a human scanning the log."""
    if epoch is None:
        return None
    import datetime
    return datetime.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


class ReportBuilder:
    """Builds the report dict (`build()`) and holds the per-sheet coverage/
    review helpers report() and the independent review pass both need.
    Constructed fresh each time a report (or review priority list) is
    needed — cheap, holds no state of its own beyond what's passed in."""

    def __init__(self, tools, state, policy=None, agent_verdict=None,
                agent_verdict_reason=None, assessment_note=None,
                computed_verdict=None, forced=False,
                report_summary=None, output_acknowledgment=None,
                highlighted_checks_acknowledgment=None,
                header_acknowledgment=None):
        self.tools = tools
        self.state = state
        self.policy = policy
        self.agent_verdict = agent_verdict
        self.agent_verdict_reason = agent_verdict_reason
        self.assessment_note = assessment_note
        self.computed_verdict = computed_verdict
        self.forced = forced
        self.report_summary = report_summary
        self.output_acknowledgment = output_acknowledgment
        self.highlighted_checks_acknowledgment = highlighted_checks_acknowledgment
        self.header_acknowledgment = header_acknowledgment

    def _block_coverage(self, sheet, record):
        """How many of a sheet's parallel variant blocks were actually
        checked. Coverage measured per sheet alone can hide a sheet with
        several mutually-exclusive fee variants that got one cell checked
        in one variant and still reported `verified`; reporting the blocks
        turns that under-coverage into a number."""
        blocks = self.tools.blocks_of(sheet)
        if not blocks:
            return None
        checked = set()
        for disposal in record.get("disposals", []):
            if disposal.get("exploratory"):
                continue
            block = disposal.get("target_block")
            if block is not None:
                checked.add(block)
        return {
            "blocks": len(blocks),
            "checked": sorted(checked),
            "unchecked": sorted(b["block"] for b in blocks
                                if b["block"] not in checked),
        }

    def _role_coverage(self, sheet, record, annotate_slice=False):
        """How many of a sheet's formula-signature groups (roles) have been
        accounted for — either by a describe_table label or by a
        `calculate` disposal landing on a member cell. Finer-grained than
        `_block_coverage`: a sheet with many scattered roles not caught by
        block detection could pass block coverage while most roles were
        never looked at.

        Informational only — residue here does not feed table_status/
        compute_verdict, stays advisory to the model, so it cannot become a
        gamed metric. Residue entries are tagged `depends_on_unresolved_
        name` when their formula shape references a defined name this
        sheet already knows is unresolved — a mechanical fact, not a
        semantic "is this in scope" judgment.

        `annotate_slice=True` (report() only) additionally tags each
        residue entry `on_slice` (does it provably sit on the backward
        slice from the designated result), and adds a sheet-level
        `consumer_count` so a reader can tell a genuine dead-end sheet
        apart from one that just ran out of budget."""
        groups = self.tools.groups_of(sheet)
        if not groups:
            return None
        described = set()
        for part in record.get("parts") or []:
            described.update(part.get("group_ids") or [])
        checked = set()
        for disposal in record.get("disposals", []):
            if disposal.get("exploratory"):
                continue
            group_id = disposal.get("target_group_id")
            if group_id:
                checked.add(group_id)
        # Cross-sheet-phase calculate() hits land in state.cross_checks, a
        # flat workbook-wide list, never in this sheet's own
        # record["disposals"] — filter down to disposals whose target
        # actually belongs to this sheet.
        for disposal in self.state.cross_checks:
            if disposal.get("exploratory"):
                continue
            group_id = disposal.get("target_group_id")
            if not group_id:
                continue
            target_sheet, _, _ = (disposal.get("target_cell") or "").partition("!")
            if target_sheet == sheet:
                checked.add(group_id)
        accounted = described | checked
        residue = [g for g in groups if g["signature_id"] not in accounted]
        # CHECKED-only residue — ignores `described` entirely, unlike
        # `residue` above: a group can be 100% labeled via describe_table
        # while almost none of it has a real landed calculate() disposal.
        checked_residue = [g for g in groups if g["signature_id"] not in checked]
        view = self.tools._view(sheet) or {}
        unresolved_names = [n["name"] for n in view.get("defined_names") or []
                            if n.get("unresolved") and n.get("name")]

        def _blocked_by(signature):
            return [name for name in unresolved_names if name in signature]

        # Computed over the FULL residue list, not the capped display slice
        # below — a sheet with >20 residue groups must not under-report how
        # many are provably unverifiable just because most aren't shown.
        blocked_count = sum(1 for g in residue if _blocked_by(g["signature"]))
        required_group_ids = None
        slice_holes = {}
        if annotate_slice and self.state.designated_results:
            slice_result = self.tools.slice_from(self.state.designated_results)
            if slice_result.get("ok"):
                sheet_cells = [key for key in slice_result["cells"]
                              if key.startswith("%s!" % sheet)]
                required_group_ids = set(
                    self.tools.slice_groups_of(sheet, sheet_cells))
                # Holes backward_slice() already found on the proven slice
                # — no fresh graph walk. Narrowed to this sheet's relevance
                # below via holes_touching_sheet.
                slice_holes = slice_result.get("holes") or {}
        residue_out = []
        for g in residue[:20]:
            entry = {"signature_id": g["signature_id"],
                     "signature": g["signature"][:200],
                     "cell_count": g["cell_count"],
                     "sample_cell": g["sample_cell"]}
            blocking = _blocked_by(g["signature"])
            if blocking:
                entry["depends_on_unresolved_name"] = blocking[0]
            if required_group_ids is not None:
                entry["on_slice"] = g["signature_id"] in required_group_ids
            residue_out.append(entry)
        result = {
            "groups_total": len(groups),
            "described": sorted(described, key=lambda g: int(g[1:])),
            "checked": sorted(checked, key=lambda g: int(g[1:])),
            "residue_count": len(residue),
            "residue_blocked_count": blocked_count,
            "residue": residue_out,
            "checked_residue_count": len(checked_residue),
            "checked_residue_sample": (checked_residue[0]["sample_cell"]
                                       if checked_residue else None),
        }
        if annotate_slice:
            if required_group_ids is not None:
                result["residue_on_slice_count"] = sum(
                    1 for g in residue if g["signature_id"] in required_group_ids)
            consumer_info = self.tools.consumers_of(sheet)
            result["consumer_count"] = consumer_info.get("consumer_count")
            # Hole-relevance caveats — additive, never change what
            # consumer_count itself means: consumers_of() has no notion of
            # "slice", so any hole whose formula text plausibly names this
            # sheet caveats the raw "nobody reads this sheet" claim.
            if consumer_info.get("holes_relevant"):
                result["consumer_count_hole_caveat"] = True
                result["consumer_count_hole_examples"] = dict(
                    list(consumer_info["holes_relevant"].items())[:5])
            # A narrower claim: is this sheet's off-slice residue
            # (the exemption itself) suspect — only if a hole already
            # proven to sit ON the backward slice also textually plausibly
            # names this sheet.
            if slice_holes:
                sheet_hole_hits = self.tools.holes_touching_sheet(sheet)
                relevant_slice_holes = {c: r for c, r in slice_holes.items()
                                        if c in sheet_hole_hits}
                if relevant_slice_holes:
                    result["off_slice_hole_caveat"] = True
                    result["off_slice_hole_examples"] = dict(
                        list(relevant_slice_holes.items())[:5])
        return result

    def _ungated_slice_cells(self):
        """Report-only counterpart to _unresolved_slice_groups(): cells on
        the backward slice from the designated result that carry no formula
        at all, so they're structurally invisible to the formula-group AND
        gate. Deliberately never a gate itself."""
        state = self.state
        if not state.designated_results:
            return []
        slice_result = self.tools.slice_from(state.designated_results)
        if not slice_result.get("ok"):
            return []
        by_sheet: "dict[str, list]" = {}
        for key_str in slice_result["cells"]:
            sheet, sep, _cell = key_str.rpartition("!")
            if sep:
                by_sheet.setdefault(sheet, []).append(key_str)
        out = []
        for sheet in state.sheet_names:
            cells = by_sheet.get(sheet)
            if not cells:
                continue
            ungated = self.tools.slice_ungated_cells_of(sheet, cells)
            if ungated:
                out.append({"sheet": sheet, "cells": ungated,
                           "cell_count": len(ungated)})
        return out

    def _designated_result_summary(self):
        """The model's own declared final-result cell(s), resolved to their
        current value/formula/label via cell_facts, plus the model's own
        stated reason for designating each. The reason lives only in
        state.action_log (the raw args of the accepted designate_result
        call), since RunState.designated_results is just the de-duplicated
        cell list with no reason attached."""
        reasons: "dict[str, str]" = {}
        alternatives: "dict[str, list]" = {}
        for entry in self.state.action_log:
            if entry.get("action") != "designate_result" or not entry.get("accepted"):
                continue
            args = entry.get("args") or {}
            reason = args.get("reason")
            alts = args.get("alternatives_considered")
            for cell in args.get("cells") or []:
                if reason:
                    reasons[cell] = reason
                # The comparative act the confirming call is required to
                # perform — kept so the report can show the candidates the
                # agent actually weighed, not just its final pick.
                if alts:
                    alternatives[cell] = alts
        out = []
        for cell in self.state.designated_results:
            facts = self.tools.cell_facts(cell)
            entry = dict(facts)
            entry["cell"] = cell
            entry["reason"] = reasons.get(cell)
            entry["alternatives_considered"] = alternatives.get(cell)
            entry["label_caption_mismatch"] = label_caption_mismatch(
                entry["reason"], entry.get("label"), entry.get("label_parts"))
            out.append(entry)
        return out

    def _result_verdict(self):
        """Slice-scoped counterpart to state.compute_verdict() — report-only,
        additive, never changes or weakens the existing workbook-wide
        floor. compute_verdict() is deliberately conservative: any
        unresolved cross-sheet target drags the WHOLE workbook to
        'suspicious', regardless of whether that cell bears on what's
        actually published.

        Deliberately does not change compute_verdict() itself, since the
        slice is model-declared — blindly trusting "off-slice = doesn't
        matter" workbook-wide would risk the false-clear failure mode this
        project treats as the one real failure. This answers a narrower
        question alongside the existing floor: "is the specific number(s)
        the model declared as final actually verified." Reuses the same
        evidence functions compute_verdict() uses, a slice-membership
        filter over the same set. None when the model never designated a
        result."""
        state = self.state
        if not state.designated_results:
            return None
        slice_result = self.tools.slice_from(state.designated_results)
        if not slice_result.get("ok"):
            return None

        def canon(cell, default_sheet=None):
            text = str(cell).strip()
            if "!" in text:
                sheet_part, _, cell_part = text.rpartition("!")
                return "%s!%s" % (sheet_part.strip().strip("'"), cell_part.strip().upper())
            if default_sheet:
                return "%s!%s" % (default_sheet, text.upper())
            return text.upper()

        slice_keys = {canon(c) for c in slice_result["cells"]}
        slice_keys |= {canon(c) for c in state.designated_results}

        blockers = []  # [{cell, reason}], reason in finding|unresolved_target
        for name, record in state.tables.items():
            cited = state.cited_cells_for_sheet(name)
            for finding in record.get("findings", []):
                if (finding.get("scope", "kalkulation") != "kalkulation"
                        or finding.get("retracted")):
                    continue
                for cell in finding.get("cells") or []:
                    key = canon(cell, name)
                    if key in slice_keys:
                        blockers.append({"cell": key, "reason": "finding"})
            for target in unresolved_targets(record):
                key = canon(target, name)
                if key in slice_keys and _normalize_cell(target) not in cited:
                    blockers.append({"cell": key, "reason": "unresolved_target"})
        for finding in state.cross_findings:
            if (finding.get("scope", "kalkulation") != "kalkulation"
                    or finding.get("retracted")):
                continue
            for cell in finding.get("cells") or []:
                key = canon(cell)
                if key in slice_keys:
                    blockers.append({"cell": key, "reason": "finding"})
        for target in unresolved_cross_targets(state.cross_checks):
            key = canon(target)
            if key in slice_keys:
                blockers.append({"cell": key, "reason": "unresolved_target"})

        if blockers:
            return {"verdict": "suspicious", "blockers": blockers}
        # An abstention whose cited cell was later matched anyway is
        # resolved, not open — only a citation with no matching disposal
        # anywhere reduces confidence to 'unverifiable'.
        matched_keys = set()
        for name, record in state.tables.items():
            for disposal in record.get("disposals", []):
                if disposal.get("matched"):
                    matched_keys.add(canon(disposal["target_cell"], name))
        for disposal in state.cross_checks:
            if disposal.get("matched"):
                matched_keys.add(canon(disposal["target_cell"]))
        abstained_on_slice = [
            a for a in state.abstentions
            for cell in (a.get("cells") or [])
            if canon(cell, a.get("sheet")) in slice_keys
            and canon(cell, a.get("sheet")) not in matched_keys]
        if abstained_on_slice:
            return {"verdict": "unverifiable", "blockers": []}
        # A cell whose only matched evidence restated its own formula was
        # never actually tested. Workbook-wide that is merely reported (see
        # _self_confirmed_summary); on the declared result path it must not
        # read as `correct`, since that's precisely where a false clear
        # does damage. Deliberately `unverifiable`, not `suspicious`, and
        # never a gate — honest abstention is a success in this project, a
        # false clear is the one real failure.
        self_confirmed_on_slice = sorted(self._self_confirmed_only_keys(canon)
                                         & slice_keys)
        if self_confirmed_on_slice:
            # Additive corroboration signal — narrows, never eliminates,
            # the self-confirmation blind spot. Verdict stays `unverifiable`
            # regardless (a matching total doesn't rule out compensating
            # errors among sibling components).
            corroboration = self._self_confirmed_total_corroboration(canon)
            corroborated = {k: v for k, v in corroboration.items()
                            if k in self_confirmed_on_slice}
            result = {"verdict": "unverifiable", "blockers": [],
                      "self_confirmed_cells": self_confirmed_on_slice[:20],
                      "self_confirmed_count": len(self_confirmed_on_slice)}
            if corroborated:
                result["self_confirmed_corroborated_by_total"] = corroborated
                result["self_confirmed_corroboration_caveat"] = (
                    "Eine übereinstimmende Summe bestätigt NICHT, dass "
                    "dieser einzelne Bestandteil korrekt ist — "
                    "gegenläufige Fehler in Geschwisterzeilen wären dadurch "
                    "nicht ausgeschlossen.")
            return result
        return {"verdict": "correct", "blockers": []}

    def _self_confirmed_only_keys(self, canon):
        """Canonical keys of every target whose only matched evidence
        reproduced the target's own formula. A target that also has a
        genuinely independent match is not included. Shared by
        `_result_verdict` and `_self_confirmed_summary` so the slice rule
        and the workbook-wide rollup can never disagree."""
        independent, self_only = set(), set()
        def account(disposal, default_sheet=None):
            if disposal.get("exploratory") or not disposal.get("matched"):
                return
            key = canon(disposal["target_cell"], default_sheet)
            if disposal.get("hypothesis_reproduces_target_formula"):
                self_only.add(key)
            else:
                independent.add(key)
        for name, record in self.state.tables.items():
            for disposal in record.get("disposals", []):
                account(disposal, name)
        for disposal in self.state.cross_checks:
            account(disposal)
        return self_only - independent

    def _self_confirmed_total_corroboration(self, canon):
        """Additive, report-only: a self-confirmed-only component cannot be
        independently tested on its own, but if its declared total
        (`role=total`/`of=`) has a real, non-tautological matched disposal,
        that is at least some additional evidence.

        Deliberately weak: a matching total does not rule out compensating
        errors among sibling components. Never upgrades a verdict —
        `_result_verdict` keeps returning `unverifiable` regardless; this
        only attaches an explicitly-caveated field for extra context.

        Returns {component_key: total_key} for every component this run can
        corroborate this way; empty dict if nothing corroborates.
        """
        # 1. Build total_key -> {component_key, ...} from every table's own
        #    accumulated plan["reading"] declarations.
        total_components: "dict[str, set]" = {}
        for name, record in self.state.tables.items():
            plan = record.get("plan") or {}
            for entry in (plan.get("reading") or {}).values():
                if entry.get("role") != "total" or not entry.get("of"):
                    continue
                components, problem = self.tools.expand_cell_spec(
                    name, entry["of"])
                if problem or not components:
                    continue
                component_keys = {canon(c, name) for c in components}
                for total_cell in entry.get("cells") or []:
                    total_components.setdefault(
                        canon(total_cell, name), set()).update(component_keys)
        if not total_components:
            return {}
        # 2. A total's own cell needs a real, non-tautological MATCHED
        #    disposal somewhere (same "matched and not
        #    hypothesis_reproduces_target_formula" bar _self_confirmed_
        #    only_keys itself uses for the INDEPENDENT set).
        corroborated_totals: "set" = set()
        def check(disposal, default_sheet=None):
            if disposal.get("exploratory") or not disposal.get("matched"):
                return
            if disposal.get("hypothesis_reproduces_target_formula"):
                return
            key = canon(disposal["target_cell"], default_sheet)
            if key in total_components:
                corroborated_totals.add(key)
        for name, record in self.state.tables.items():
            for disposal in record.get("disposals", []):
                check(disposal, name)
        for disposal in self.state.cross_checks:
            check(disposal)
        # 3. Invert to component -> total for every corroborated total.
        result: "dict[str, str]" = {}
        for total_key in corroborated_totals:
            for component_key in total_components[total_key]:
                result.setdefault(component_key, total_key)
        return result

    def _reading_debug_summary(self, sheet, plan):
        """The agent's full semantic `reading` of one table, for developer
        debugging only — never rendered by `format_report()` or
        `executive_summary.py`, and never folded into `_plan_summary()`
        (which feeds `Orchestrator._plan_replay_briefing` back into the
        model's own conversation). Shows every unit the agent described
        (correct and contradicted) side by side with the table's real
        caption, so a human can eyeball `says` against `real_caption` for
        hallucination, plus a `coverage` count recomputed fresh against the
        sheet's current unit set."""
        if not plan or not plan.get("reading"):
            return None
        units = {u["unit"]: u for u in
                self.tools.reading_units(sheet, plan.get("archetype"))}
        described = {str(k): v for k, v in plan["reading"].items()}
        entries = []
        for unit_id, entry in sorted(described.items()):
            entries.append({
                "unit": entry.get("unit"), "kind": entry.get("kind"),
                "cells": entry.get("cells"), "says": entry.get("says"),
                "role": entry.get("role"),
                "real_caption": entry.get("real_caption"),
                "kind_of_problem": entry.get("kind_of_problem"),
                "self_provable": entry.get("self_provable"),
            })
        undescribed = sorted(set(units) - set(described))
        return {
            "entries": entries,
            "coverage": {"described": len(described),
                         "units_total": len(units),
                         "undescribed": undescribed},
        }

    def _anomaly_dispositions(self):
        """Every cell the deterministic layer flagged as anomalous, paired
        with the agent's own account of it, or explicitly marked as never
        explained.

        The general mechanism this project needs, as opposed to a detector
        per defect class: it does not care why a cell was flagged, only
        that something flagged it, so any future signal registers here for
        free by setting its own field on the disposal. Report-only, never
        a gate.

        The agent's account is resolved from records it already produces —
        a `record_finding` citing the cell, a `record_abstention` citing
        it, or a `note_table` sentence naming its address. `undisposed` is
        the honest fourth outcome: the tool flagged something and the
        audit never said anything back."""
        state = self.state
        flagged: "dict[str, dict]" = {}

        def flag(disposal, sheet):
            cell = str(disposal.get("target_cell") or "")
            if not cell:
                return
            bare = cell.split("!", 1)[-1]
            key = cell if "!" in cell else ("%s!%s" % (sheet, cell))
            reasons = flagged.setdefault(
                key, {"cell": key, "sheet": sheet, "bare": bare,
                      "reasons": [], "check": disposal.get("check"),
                      "target_formula": disposal.get("target_formula")})["reasons"]
            if (disposal.get("target_formula_column_outlier")
                    and "structural_outlier" not in reasons):
                reasons.append("structural_outlier")

        for name, record in state.tables.items():
            for disposal in record.get("disposals", []):
                if disposal.get("exploratory"):
                    continue
                flag(disposal, name)
        for disposal in state.cross_checks:
            if disposal.get("exploratory"):
                continue
            flag(disposal, str(disposal.get("target_cell") or "").split("!")[0])

        def canon(cell, default_sheet=None):
            text = str(cell).strip()
            if "!" in text:
                sheet_part, _, cell_part = text.rpartition("!")
                return "%s!%s" % (sheet_part.strip().strip("'"),
                                  cell_part.strip().upper())
            if default_sheet:
                return "%s!%s" % (default_sheet, text.upper())
            return text.upper()

        # `reading` contradictions: a plan-level fact with no disposal
        # behind it, so it needs its own pass — everything after (account
        # resolution, undisposed outcome, rendering) is shared unchanged.
        # `derived_but_typed` matters most: it's the only signal here that
        # can see a block computed by hand and typed in, since every other
        # signal is built on formulas.
        for name, record in state.tables.items():
            for entry in ((record.get("plan") or {}).get("reading")
                          or {}).values():
                problem = entry.get("kind_of_problem")
                if not problem:
                    continue
                for address in (entry.get("cells") or [])[:4]:
                    key = canon(address, name)
                    slot = flagged.setdefault(
                        key, {"cell": key, "sheet": name,
                              "bare": str(address).split("!")[-1],
                              "reasons": [], "check": entry.get("says"),
                              "target_formula": None})
                    if problem not in slot["reasons"]:
                        slot["reasons"].append(problem)
                    slot.setdefault("label", entry.get("real_caption"))
                    slot.setdefault("declared_role", entry.get("role"))
                    if entry.get("self_provable"):
                        slot["self_provable"] = True
                    # The contradiction's own human-readable explanation,
                    # not just the bare `kind_of_problem` category tag.
                    slot.setdefault("detail", entry.get("detail"))

        for name, record in state.tables.items():
            for entry in (record.get("plan") or {}).get("expected_flow", []):
                target = entry.get("target")
                if not target:
                    continue
                key = canon(target, name)
                slot = flagged.setdefault(
                    key, {"cell": key, "sheet": name,
                          "bare": str(target).split("!")[-1],
                          "reasons": [], "check": entry.get("line"),
                          "target_formula": entry.get("target_formula")})
                kind = entry.get("kind") or "expected_flow_contradicted"
                if kind not in slot["reasons"]:
                    slot["reasons"].append(kind)
                slot.setdefault("expected_sources", entry.get("expected_sources"))
                slot.setdefault("actually_reads", entry.get("actually_reads"))
                slot.setdefault("label", entry.get("label"))
                if not slot.get("target_formula"):
                    slot["target_formula"] = entry.get("target_formula")

        # The sheet-wide sweep: its own pass, since a sweep hit has no
        # disposal behind it. `flag()` above only sees cells the model
        # chose to calculate(); this pass sees every cell on the sheet, so
        # a defect on a formula cell a run never touches isn't invisible to
        # the report too.
        for name, record in state.tables.items():
            if not record.get("opened"):
                continue          # never visited: nothing to attribute
            for hit in self.tools.anomaly_sweep(name):
                key = canon(hit["cell"], name)
                slot = flagged.setdefault(
                    key, {"cell": key, "sheet": name,
                          "bare": str(hit["cell"]).split("!")[-1],
                          "reasons": [], "check": None,
                          "target_formula": None})
                for signal_name in hit.get("signals") or []:
                    if signal_name not in slot["reasons"]:
                        slot["reasons"].append(signal_name)
                if hit.get("gate_tier") == "high":
                    slot["gate_tier"] = "high"
                    # Deliberately NOT marked `self_provable`: that flag
                    # means the tool has PROVEN a contradiction and routes
                    # an entry into executive_summary.py's contradiction
                    # banner. A sweep hit is a suspicion, not a proof.
                if not slot.get("target_formula"):
                    slot["target_formula"] = self.tools._formula_of(
                        name, hit["cell"])
                if not slot.get("detail"):
                    explanations = [error_types.explanation_de(s)
                                    for s in (hit.get("signals") or [])]
                    explanations = [e for e in explanations if e]
                    if explanations:
                        slot["detail"] = " ".join(explanations)

        # Self-confirmation is the second flag class: a target whose only
        # evidence restated its own formula was never really tested.
        # Scoped to the backward slice from the designated result, not
        # every such target — a real run leaves hundreds, which would bury
        # the handful of actionable structural outliers this section exists
        # to surface (the workbook-wide count is already reported by
        # `self_confirmed_checks`).
        slice_keys = set()
        if state.designated_results:
            slice_result = self.tools.slice_from(state.designated_results)
            if slice_result.get("ok"):
                slice_keys = {canon(c) for c in slice_result["cells"]}
                slice_keys |= {canon(c) for c in state.designated_results}
        for key in self._self_confirmed_only_keys(canon):
            if slice_keys and key not in slice_keys:
                continue
            entry = flagged.get(key)
            if entry is None:
                sheet = key.split("!", 1)[0]
                entry = flagged.setdefault(
                    key, {"cell": key, "sheet": sheet,
                          "bare": key.split("!", 1)[-1],
                          "reasons": [], "check": None,
                          "target_formula": None})
            if "only_self_confirmed" not in entry["reasons"]:
                entry["reasons"].append("only_self_confirmed")

        # Reachability-blocked finding attempts (see
        # _REACHABILITY_BLOCK_CODES above): the agent's own attempt to file
        # record_finding is itself the evidence worth surfacing here, not a
        # sweep hit. Nothing qualifies unless the agent affirmatively tried
        # to claim a defect and was blocked purely on reachability.
        for log_entry in state.action_log:
            if (log_entry.get("action") != "record_finding"
                    or log_entry.get("accepted")
                    or log_entry.get("error") not in _REACHABILITY_BLOCK_CODES):
                continue
            largs = log_entry.get("args") or {}
            lsheet = log_entry.get("sheet")
            for c in (largs.get("cells") or []):
                key = canon(c, lsheet)
                slot = flagged.setdefault(
                    key, {"cell": key, "sheet": lsheet or key.split("!")[0],
                          "bare": key.split("!")[-1], "reasons": [],
                          "check": None, "target_formula": None})
                if "reachability_unresolved" not in slot["reasons"]:
                    slot["reasons"].append("reachability_unresolved")
                slot.setdefault("attempted_finding_description",
                                 largs.get("description"))

        out = []
        for key, entry in flagged.items():
            if not entry["reasons"]:
                continue
            bare, sheet = entry["bare"].upper(), entry["sheet"]
            account, account_text = "undisposed", None
            for name, record in state.tables.items():
                for finding in record.get("findings", []):
                    if finding.get("retracted"):
                        continue
                    if any(canon(c, name) == key for c in
                           (finding.get("cells") or [])):
                        account, account_text = "finding", finding.get("description")
            for finding in state.cross_findings:
                if finding.get("retracted"):
                    continue
                if any(canon(c) == key for c in (finding.get("cells") or [])):
                    account, account_text = "finding", finding.get("description")
            # An abstention does NOT settle a self-provable contradiction:
            # "I could not determine this" can be true and still beside the
            # point when the contradiction is between two cells of this
            # very sheet. Deliberately narrow — only kinds the tool itself
            # proved self-contained, never abstentions in general.
            if account == "undisposed" and not entry.get("self_provable"):
                for abstention in state.abstentions:
                    if any(canon(c, abstention.get("sheet")) == key
                           for c in (abstention.get("cells") or [])):
                        account = "abstention"
                        account_text = abstention.get("reason")
                        break
            elif account == "undisposed":
                for abstention in state.abstentions:
                    if any(canon(c, abstention.get("sheet")) == key
                           for c in (abstention.get("cells") or [])):
                        account_text = (
                            "Enthaltung zählt hier NICHT als Einordnung "
                            "(auf diesem Blatt nachweisbar): %s"
                            % (abstention.get("reason") or "")[:200])
                        break
            if account == "undisposed":
                for note in (state.tables.get(sheet) or {}).get("notes", []):
                    text = note if isinstance(note, str) else str(
                        (note or {}).get("text") or note)
                    if re.search(r"\b%s\b" % re.escape(bare), text or ""):
                        account = "note"
                        account_text = next(
                            (s.strip() for s in re.split(r"(?<=[.!?])\s+", text)
                             if re.search(r"\b%s\b" % re.escape(bare), s)), None)
                        break
            item = {
                "cell": key,
                "reasons": entry["reasons"],
                "check": entry.get("check"),
                "target_formula": entry.get("target_formula"),
                "account": account,
                "account_text": (account_text or "")[:400] or None,
            }
            # Restricted to account in (abstention, undisposed) only — not
            # "note" or "finding": a rejected attempt later superseded by a
            # note confirming the cell fine is a resolved cell, not an open
            # one, and surfacing it here would misleadingly read as
            # "confirmed correct" inside a possible-defect list.
            item["reachability_unresolved"] = (
                "reachability_unresolved" in entry["reasons"]
                and account in ("abstention", "undisposed"))
            if item["reachability_unresolved"]:
                item["reachability_note"] = (
                    account_text or entry.get("attempted_finding_description"))
            # The per-entry field whitelist — a field missing here is simply
            # dropped, so any new signal field must be registered in
            # error_types.py beside the signal that populates it.
            for extra in error_types.ANOMALY_ENTRY_EXTRA_FIELDS:
                if entry.get(extra):
                    item[extra] = entry[extra]
            out.append(item)
        # A structural outlier is deterministic evidence that a specific
        # formula deviates from its own peers, so it leads; within each
        # class the never-explained ones come first. "Only self-confirmed"
        # is a coverage gap rather than a positive anomaly, so it sorts
        # after. Derived from error_types.py so a new signal never has to
        # be registered here by hand.
        strong = error_types.strong_signals()
        order = {"undisposed": 0, "note": 1, "abstention": 2, "finding": 3}
        out.sort(key=lambda e: (
            0 if any(r in e["reasons"] for r in strong) else 1,
            order.get(e["account"], 9), e["cell"]))
        return out

    def _self_confirmed_summary(self):
        """Workbook-wide honest-coverage rollup, report-only, never a gate.
        Coverage is a result to report in this project, and a run whose
        checks largely restated the formulas they were meant to test has
        not covered what a raw match count implies."""
        def canon(cell, default_sheet=None):
            text = str(cell).strip()
            if "!" in text:
                sheet_part, _, cell_part = text.rpartition("!")
                return "%s!%s" % (sheet_part.strip().strip("'"),
                                  cell_part.strip().upper())
            if default_sheet:
                return "%s!%s" % (default_sheet, text.upper())
            return text.upper()
        total = self_confirmed = 0
        after_formula_seen = before_formula_seen = timing_unavailable = 0
        for name, record in self.state.tables.items():
            for disposal in record.get("disposals", []):
                if disposal.get("exploratory") or not disposal.get("matched"):
                    continue
                total += 1
                if disposal.get("hypothesis_reproduces_target_formula"):
                    self_confirmed += 1
                    if disposal.get("target_formula_seen_before") is None:
                        timing_unavailable += 1
                    elif disposal["target_formula_seen_before"]:
                        after_formula_seen += 1
                    else:
                        before_formula_seen += 1
        for disposal in self.state.cross_checks:
            if disposal.get("exploratory") or not disposal.get("matched"):
                continue
            total += 1
            if disposal.get("hypothesis_reproduces_target_formula"):
                self_confirmed += 1
                if disposal.get("target_formula_seen_before") is None:
                    timing_unavailable += 1
                elif disposal["target_formula_seen_before"]:
                    after_formula_seen += 1
                else:
                    before_formula_seen += 1
        keys = sorted(self._self_confirmed_only_keys(canon))
        if not self_confirmed and not keys:
            return None
        return {
            "matched_checks": total,
            "self_confirmed_checks": self_confirmed,
            "self_confirmed_after_formula_seen": after_formula_seen,
            "self_confirmed_before_formula_seen": before_formula_seen,
            "self_confirmed_timing_unavailable": timing_unavailable,
            "self_confirmed_after_formula_seen_rate": (
                after_formula_seen / total) if total else None,
            "self_confirmed_before_formula_seen_rate": (
                before_formula_seen / total) if total else None,
            # None (not 0.0) when nothing matched at all, so a reader never
            # mistakes "no data" for "zero rate".
            "rate": (self_confirmed / total) if total else None,
            "targets_without_independent_check": len(keys),
            "cells": keys[:40],
            "omitted_count": max(0, len(keys) - 40),
        }

    def _divergence_summary(self):
        """The "wrong-hypothesis rate": of every non-exploratory
        `calculate()` disposal that actually landed this run, what share
        diverged rather than matched. Not a judgment about whether a
        divergence is a genuine defect or a disproven hypothesis (that's
        `target_is_input`'s job elsewhere) — just the raw rate."""
        total = diverged = 0
        for _name, record in self.state.tables.items():
            for disposal in record.get("disposals", []):
                if disposal.get("exploratory"):
                    continue
                if disposal.get("matched") is None:
                    continue
                total += 1
                if not disposal.get("matched"):
                    diverged += 1
        for disposal in self.state.cross_checks:
            if disposal.get("exploratory"):
                continue
            if disposal.get("matched") is None:
                continue
            total += 1
            if not disposal.get("matched"):
                diverged += 1
        if not total:
            return None
        return {
            "landed_checks": total,
            "diverged_checks": diverged,
            "rate": diverged / total,
        }

    def _formula_cell_verification_summary(self):
        """Of every real formula cell on a sheet (`gated_formula_cells`,
        the same denominator plan_driven_coverage's own C1-C5 gates use),
        what share had at least one non-exploratory `calculate()` disposal
        land on it (matched or diverged both count). Must live here, not on
        RunState, since `gated_formula_cells` needs `self.tools`.
        Intersecting both sides against the same real address set keeps the
        rate bounded to [0, 1] by construction — a raw disposal count
        against a bare structural count could otherwise exceed 100% when a
        legitimately-checked plain-value cell inflates the numerator."""
        per_sheet: "dict[str, dict[str, Any]]" = {}
        total_formulas = 0
        total_checked = 0
        for name, record in self.state.tables.items():
            gated = self.tools.gated_formula_cells(name)
            if not gated:
                continue
            checked_cells = set()
            for disposal in record.get("disposals", []):
                if disposal.get("exploratory"):
                    continue
                cell = disposal.get("target_cell")
                if cell:
                    checked_cells.add(_normalize_cell(cell))
            checked = len(checked_cells & gated)
            formulas = len(gated)
            per_sheet[name] = {
                "formulas": formulas, "checked": checked,
                "rate": (checked / formulas) if formulas else 0.0,
            }
            total_formulas += formulas
            total_checked += checked
        return {
            "total_formula_cells": total_formulas,
            "total_checked": total_checked,
            "rate": (total_checked / total_formulas) if total_formulas else 0.0,
            "by_sheet": per_sheet,
        }

    @staticmethod
    def _error_type_coverage(dispositions):
        """One row per error type in `error_types.ERROR_TYPES`: how many
        cells were flagged for it this run, how many of those the agent
        accounted for, and — the part that matters most — whether any
        deterministic detector for that type exists at all.

        This exists because "the audit found nothing of kind X" is two very
        different statements depending on whether a tool was ever capable of
        finding kind X, and until now the report gave a reader no way to tell
        them apart. Two of the eleven types (a stale figure, a unit mismatch)
        have NO deterministic detector in this codebase and are findable only
        by the model reading the labels; saying so plainly is more useful
        than an unvalidated detector would have been.

        Report-only, never a gate, never touches a verdict."""
        flagged_by_type = {}
        disposed_by_type = {}
        for entry in dispositions or []:
            accounted = entry.get("account") not in (None, "undisposed")
            seen = set()
            for signal_name in entry.get("reasons") or []:
                for type_id in error_types.error_types_of(signal_name):
                    if type_id in seen:
                        continue      # one cell counts once per type
                    seen.add(type_id)
                    flagged_by_type[type_id] = flagged_by_type.get(type_id, 0) + 1
                    if accounted:
                        disposed_by_type[type_id] = disposed_by_type.get(
                            type_id, 0) + 1
        rows = []
        for row in error_types.error_type_rows():
            flagged = flagged_by_type.get(row["id"], 0)
            rows.append({
                "id": row["id"],
                "label_de": row["label_de"],
                "bucket_label_de": row["bucket_label_de"],
                "explanation_de": row["explanation_de"],
                "deterministic": row["deterministic"],
                "detectors": list(row["signals"]),
                "flagged": flagged,
                "disposed": disposed_by_type.get(row["id"], 0),
            })
        return rows

    @staticmethod
    def _anomaly_disposition_rate(dispositions):
        """A rollup of the already-built `anomaly_dispositions` list: of
        every deterministically-flagged cell, what share the agent
        actually accounted for versus left hanging."""
        if not dispositions:
            return None
        disposed = sum(1 for d in dispositions if d.get("account") != "undisposed")
        total = len(dispositions)
        return {
            "total_flagged": total,
            "disposed": disposed,
            "rate": disposed / total,
        }

    def _slice_hole_caveats(self):
        """Report-only, workbook-wide rollup: every hole backward_slice()
        found on the proven backward slice from the model's designated
        result(s) — the same data close_table's exemption already
        implicitly relies on. Deliberately never a gate."""
        state = self.state
        if not state.designated_results:
            return {}
        slice_result = self.tools.slice_from(state.designated_results)
        if not slice_result.get("ok"):
            return {}
        return slice_result.get("holes") or {}

    def _review_priority(self):
        """Which closed/noted sheets were probably rushed — three
        independent, deterministic proxies the independent review pass
        uses to decide where to look first. Returns {"note_thinness": [...],
        "coverage_thinness": [...], "scope_reachability_caveats": [...]},
        separately sorted, not one merged score, since they name
        genuinely different failures.

        `note_thinness`: how much was written in a sheet's closing note
        against how structurally complex the sheet is (its formula-
        signature-group count), sorted thinnest-relative-to-complexity
        first.

        `coverage_thinness`: how much of a sheet's residue was ever
        genuinely calculate()-checked, and how much of that residue sits
        on the path to the designated result. Only includes sheets with
        some thinness — a fully-checked sheet has nothing to flag.

        `scope_reachability_caveats`: every already-recorded
        scope='kalkulation' finding whose cited cell doesn't verifiably
        reach a real designated result (see
        `_with_designated_result_caveats`)."""
        note_thinness = []
        coverage_thinness = []
        scope_reachability_caveats = []
        for name in self.state.sheet_names:
            record = self.state.tables.get(name)
            if not record:
                continue
            for finding in self._with_designated_result_caveats(
                    record.get("findings") or []):
                if (finding.get("designated_result_reachability_caveat")
                        and not finding.get("retracted")):
                    scope_reachability_caveats.append({
                        "sheet": name,
                        "description": finding["description"][:200]})
        for finding in self._with_designated_result_caveats(
                self.state.cross_findings):
            if (finding.get("designated_result_reachability_caveat")
                    and not finding.get("retracted")):
                scope_reachability_caveats.append({
                    "sheet": None,
                    "description": finding["description"][:200]})
        designated = bool(self.state.designated_results)
        for name in self.state.sheet_names:
            record = self.state.tables.get(name)
            if not record or self.state.outcome_for(name) is None:
                continue
            role_coverage = self._role_coverage(name, record,
                                                annotate_slice=designated)
            groups_total = (role_coverage or {}).get("groups_total") or 0
            if not groups_total:
                continue
            note_chars = sum(len(n) for n in record.get("notes") or [])
            note_thinness.append({
                "sheet": name,
                "note_chars": note_chars,
                "groups_total": groups_total,
                "chars_per_group": round(note_chars / groups_total, 2),
            })
            checked_residue = (role_coverage or {}).get(
                "checked_residue_count") or 0
            checked_ratio = round(1 - (checked_residue / groups_total), 3)
            on_slice_residue = (role_coverage or {}).get(
                "residue_on_slice_count") or 0
            if checked_ratio < 1.0 or on_slice_residue:
                entry = {"sheet": name, "groups_total": groups_total,
                         "checked_ratio": checked_ratio}
                if on_slice_residue:
                    entry["residue_on_slice_count"] = on_slice_residue
                coverage_thinness.append(entry)
        note_thinness.sort(key=lambda entry: entry["chars_per_group"])
        coverage_thinness.sort(key=lambda entry: (
            -(entry.get("residue_on_slice_count") or 0),
            entry["checked_ratio"]))
        return {"note_thinness": note_thinness,
                "coverage_thinness": coverage_thinness,
                "scope_reachability_caveats": scope_reachability_caveats}

    def _input_divergence_summary(self):
        """Workbook-wide accounting of every compare-target that is an input
        (no formula) and had at least one diverged hypothesis against it.
        Restricted to `target_is_input` (a formula target self-correcting
        toward its real formula is auditing working, not laundering) and
        to non-cross_block, non-exploratory disposals. Report-only,
        additive, never a gate — the existing principle (an input
        divergence disproves the hypothesis, not the sheet) is correct and
        unchanged; what was missing was visibility.

        Two distinct false-clear channels:
        - unresolved: the target never matched any hypothesis. Rolled up
          here so it can't be buried in per-sheet narrative.
        - superseded: the target later matched a different hypothesis.
          Since it's an input there's no "right formula" to converge
          toward, so a later match doesn't retroactively prove the earlier
          divergence harmless — attached to the matched entry in
          `_checked_items` as `diverged_input_note`.
        """
        def qualify(sheet, cell):
            return cell if "!" in cell else "%s!%s" % (sheet, cell)
        per_target = {}
        sources = [(name, record.get("disposals", []))
                  for name, record in self.state.tables.items()]
        sources.append((None, self.state.cross_checks))
        for sheet, disposals in sources:
            for d in disposals:
                if (d.get("exploratory") or d.get("cross_block")
                        or not d.get("target_is_input")):
                    continue
                key = (qualify(sheet, d["target_cell"]) if sheet
                      else d["target_cell"])
                entry = per_target.setdefault(key, {"diverged": [], "matched": None})
                if d.get("matched"):
                    entry["matched"] = d
                else:
                    entry["diverged"].append(d)
        unresolved = []
        superseded = {}
        for key, entry in per_target.items():
            if not entry["diverged"]:
                continue
            last = entry["diverged"][-1]
            if entry["matched"] is None:
                unresolved.append({
                    "target_cell": key,
                    "check": last.get("check"),
                    "computed": last.get("computed"),
                    "reported": last.get("target_value"),
                    "difference": last.get("difference"),
                    "hypotheses_tried": len(entry["diverged"]),
                })
            else:
                superseded[key] = {
                    "diverged_check": last.get("check"),
                    "diverged_computed": last.get("computed"),
                    "diverged_reported": last.get("target_value"),
                    "diverged_difference": last.get("difference"),
                }
        return unresolved, superseded

    def _checked_items(self, disposals, default_sheet=None, superseded_input=None):
        """One line per compare-target, in the agent's own words (the
        `check` name it stated when testing): korrekt when any eligible
        hypothesis matched, abweichend when none ever did.
        `hypotheses_tried` counts every non-exploratory calculate() attempt
        against that target.

        "Eligible" excludes cross_block disposals — a cross-block
        comparison relates two mutually exclusive variants and is evidence
        about neither, the same rule run_state.unresolved_targets() uses
        when deciding the verdict.

        `default_sheet`/`superseded_input`: see `_input_divergence_summary`
        — when a matched entry's target is an input that also diverged
        elsewhere in the run, attach `diverged_input_note` rather than let
        the match read as a clean, uncontested confirmation."""
        items = {}
        for disposal in disposals:
            if disposal.get("exploratory"):
                continue
            target = disposal["target_cell"]
            entry = items.get(target)
            if entry is None:
                entry = items[target] = {
                    "target_cell": target,
                    "check": disposal.get("check"),
                    "matched": False,
                    "computed": disposal["computed"],
                    "reported": disposal["target_value"],
                    "difference": disposal["difference"],
                    "expression": disposal["expression"],
                    "hypotheses_tried": 0,
                    "target_is_input": disposal.get("target_is_input", False),
                    # Provenance, not gate: True if any hypothesis on this
                    # target was tested after the model had already looked
                    # at this table's formulas.
                    "after_formulas": False,
                    "cross_block_matched": False,
                    # Formula-shape awareness — the matched-branch below
                    # refreshes these to whichever disposal currently wins.
                    "target_formula": disposal.get("target_formula"),
                    "target_is_external_link": disposal.get(
                        "target_is_external_link", False),
                    "formula_shape_caveat": disposal.get(
                        "formula_shape_caveat", False),
                    "formula_shape_note": disposal.get("formula_shape_note"),
                    "formula_shape_partial_match": disposal.get(
                        "formula_shape_partial_match", False),
                    "formula_shape_partial_note": disposal.get(
                        "formula_shape_partial_note"),
                    "implicit_intersection": disposal.get("implicit_intersection"),
                    "implicit_intersection_note": disposal.get(
                        "implicit_intersection_note"),
                    "subtotal_excluded": disposal.get("subtotal_excluded"),
                    "subtotal_excluded_count": disposal.get(
                        "subtotal_excluded_count"),
                    "subtotal_note": disposal.get("subtotal_note"),
                    "tainted_inputs": disposal.get("tainted_inputs"),
                    "tainted_inputs_note": disposal.get("tainted_inputs_note"),
                    "corrected_inputs_used": disposal.get("corrected_inputs_used"),
                    # This "check" restated the target's own formula and so
                    # proved nothing / this cell's formula is a lone
                    # structural outlier in its column. Never a gate.
                    "hypothesis_reproduces_target_formula": disposal.get(
                        "hypothesis_reproduces_target_formula", False),
                    "target_formula_column_outlier": disposal.get(
                        "target_formula_column_outlier", False),
                    "target_formula_column_outlier_note": disposal.get(
                        "target_formula_column_outlier_note"),
                    "diverged_input_note": None,
                    "_matched_expressions": set(),
                }
            if disposal.get("after_formulas"):
                entry["after_formulas"] = True
            entry["hypotheses_tried"] += 1
            if disposal.get("cross_block"):
                if disposal["matched"]:
                    # A coincidental numeric match across block boundaries
                    # that does NOT settle the target, unlike an ordinary
                    # divergence.
                    entry["cross_block_matched"] = True
                continue
            # The latest matching disposal wins, not just the first — a
            # later, better-informed recheck must be able to overwrite the
            # displayed evidence. `entry["matched"]` still only ever goes
            # False->True and stays True, so this only changes which
            # matching disposal's evidence is shown.
            if disposal["matched"]:
                entry["_matched_expressions"].add(disposal["expression"])
                entry.update({
                    "check": disposal.get("check") or entry["check"],
                    "matched": True,
                    "computed": disposal["computed"],
                    "reported": disposal["target_value"],
                    "difference": disposal["difference"],
                    "expression": disposal["expression"],
                    "target_formula": disposal.get("target_formula"),
                    "target_is_external_link": disposal.get(
                        "target_is_external_link", False),
                    "formula_shape_caveat": disposal.get(
                        "formula_shape_caveat", False),
                    "formula_shape_note": disposal.get("formula_shape_note"),
                    "formula_shape_partial_match": disposal.get(
                        "formula_shape_partial_match", False),
                    "formula_shape_partial_note": disposal.get(
                        "formula_shape_partial_note"),
                    "implicit_intersection": disposal.get("implicit_intersection"),
                    "implicit_intersection_note": disposal.get(
                        "implicit_intersection_note"),
                    "subtotal_excluded": disposal.get("subtotal_excluded"),
                    "subtotal_excluded_count": disposal.get(
                        "subtotal_excluded_count"),
                    "subtotal_note": disposal.get("subtotal_note"),
                    "tainted_inputs": disposal.get("tainted_inputs"),
                    "tainted_inputs_note": disposal.get("tainted_inputs_note"),
                    "corrected_inputs_used": disposal.get("corrected_inputs_used"),
                    "hypothesis_reproduces_target_formula": disposal.get(
                        "hypothesis_reproduces_target_formula", False),
                    "target_formula_column_outlier": disposal.get(
                        "target_formula_column_outlier", False),
                    "target_formula_column_outlier_note": disposal.get(
                        "target_formula_column_outlier_note"),
                })
        out = []
        for entry in items.values():
            entry["matched_expression_count"] = len(
                entry.pop("_matched_expressions"))
            if entry["matched"] and entry.get("target_is_input") and superseded_input:
                key = (entry["target_cell"] if "!" in entry["target_cell"]
                      else "%s!%s" % (default_sheet or "", entry["target_cell"]))
                sup = superseded_input.get(key)
                if sup:
                    entry["diverged_input_note"] = (
                        "Diese Zielzelle ist eine EINGABE (keine Formel) und "
                        "hatte an anderer Stelle in diesem Lauf eine "
                        "ABWEICHENDE Hypothese: \"%s\" ergab %s statt %s "
                        "(Differenz %s). Die aktuelle Bestätigung testet "
                        "eine ANDERE Beziehung — sie widerlegt die frühere "
                        "Abweichung NICHT, beide Ergebnisse können "
                        "gleichzeitig zutreffen." % (
                            sup.get("diverged_check") or "?",
                            _german_number(sup.get("diverged_computed")),
                            _german_number(sup.get("diverged_reported")),
                            _german_number(sup.get("diverged_difference"))))
            out.append(entry)
        return out

    def _with_designated_result_caveats(self, findings):
        """Retrospective, additive-only re-check: a `scope='kalkulation'`
        finding can be corroborated by a `trace_impact` call whose
        model-chosen `result_cells` target later turns out to have zero
        effect on the workbook's real final result — the corroboration
        gate only validates that the claimed scope matches the
        reachability answer for whatever cell the model itself picked,
        never that the picked cell is itself meaningful. `record_finding`'s
        own gate re-verifies this going forward once `designated_results`
        exists at call time, but cannot retroactively fix a finding
        recorded earlier in the walk, before `designate_result` is even
        callable. This is the catch-up check for that case: once
        designated_results is non-empty, re-run the same authoritative
        check against every already-recorded finding. Never blocks — a
        report-only caveat for a human reader to weigh."""
        if not self.state.designated_results:
            return findings
        out = []
        for finding in findings:
            finding = dict(finding)
            if finding.get("scope") == "kalkulation":
                # Quoted sheet name, always — trace_impact's `cell` argument
                # goes through real Excel-style address parsing, which
                # requires quotes for a sheet name containing a space and
                # accepts them harmlessly otherwise.
                targets = [
                    "'%s'!%s" % (fact["sheet"], fact["cell"])
                    for fact in (finding.get("cited_cell_facts") or [])
                    if fact.get("ok")]
                confirmed = False
                checked_any = False
                for target in targets:
                    result = self.tools.trace_impact(
                        cell=target, result_cells=self.state.designated_results)
                    if not result.get("ok"):
                        continue
                    checked_any = True
                    if result.get("impact") == "ja":
                        confirmed = True
                        break
                if checked_any and not confirmed:
                    finding["designated_result_reachability_caveat"] = True
                    finding["designated_result_reachability_note"] = (
                        "Keine der zitierten Zellen erreicht nachweislich "
                        "einen der benannten Endergebnisse (%s) — die "
                        "ursprüngliche scope='kalkulation'-Einstufung "
                        "stützte sich auf eine ANDERE Zielzelle, deren "
                        "eigene Relevanz für das Endergebnis nicht "
                        "bestätigt ist. Nicht automatisch falsch, aber "
                        "manuell gegenprüfen."
                        % ", ".join(self.state.designated_results))
            out.append(finding)
        return out

    def build(self):
        state = self.state
        # Computed once, up front, so both the per-table loop below and the
        # top-level cross_checks section see the same workbook-wide picture.
        unresolved_input_divergences, superseded_input_divergences = (
            self._input_divergence_summary())
        # Computed once so anomaly_dispositions/anomaly_disposition_rate
        # below see the identical list rather than recomputing it twice.
        anomaly_dispositions = self._anomaly_dispositions()
        # Computed once so report_summary/sheet_families below share the
        # identical taint-adjusted dict.
        tainted_report_summary = _apply_input_taint(
            self.report_summary, self.tools, _flagged_input_cells(state))
        # The sole source of Wichtige-Prüfungen content — see
        # `_table_report_entries`. Computed once for the same reason above.
        table_report_entries = _table_report_entries(
            state, self.tools, _flagged_input_cells(state))
        tables = []
        for name in state.sheet_names:
            record = state.tables.get(name)
            if not record:
                continue
            roles = self._role_coverage(name, record, annotate_slice=True)
            residue_reason = record.get("residue_reason")
            # The model's own residue_reason prose sometimes literally
            # echoes the tool's own field name with a now-stale number,
            # copied forward across batches rather than re-read. Flags a
            # mismatch, never trusts or silently corrects the prose.
            residue_count_claim_mismatch = None
            if residue_reason:
                claim_match = _RESIDUE_COUNT_CLAIM_RE.search(residue_reason)
                if claim_match:
                    claimed = int(claim_match.group(1))
                    actual = roles.get("residue_on_slice_count") or 0
                    if claimed != actual:
                        residue_count_claim_mismatch = {
                            "claimed": claimed, "actual": actual}
            tables.append({
                "sheet": name,
                "outcome": state.outcome_for(name) or "pending",
                "status": table_status(record, state.cited_cells_for_sheet(name)),
                "opened": record["opened"],
                "formulas_seen": record["formulas_seen"],
                "manifest": record["manifest"],
                "checked_items": self._checked_items(
                    record["disposals"], default_sheet=name,
                    superseded_input=superseded_input_divergences),
                "notes": list(record["notes"]),
                "findings": self._with_designated_result_caveats(
                    record["findings"]),
                "parts": list(record.get("parts") or []),
                "disposals": list(record["disposals"]),
                "block_coverage": self._block_coverage(name, record),
                "role_coverage": roles,
                # The model's own explicit justification for closing a
                # sheet with >50% residue — None when residue never crossed
                # that threshold.
                "residue_reason": residue_reason,
                "residue_count_claim_mismatch": residue_count_claim_mismatch,
                # The agent's declared model of this sheet: archetype,
                # purpose, the derivation it inferred, and how it split the
                # sheet up. Every structural claim was checked against the
                # formula graph before close_table succeeded.
                "plan": _plan_summary(record.get("plan")),
                # A waived gate must never be invisible: which cells were
                # exempted from checking, on what evidence.
                "plan_exempt": record.get("plan_exempt"),
                # Developer debugging only — deliberately separate from
                # `plan` above (see _reading_debug_summary).
                "reading_debug": self._reading_debug_summary(
                    name, record.get("plan")),
            })
        return {
            "workbook_file": self.tools.file_name,
            "note": state.request.get("note"),
            # Present only on deliberately narrowed smoke runs.
            "scoped_to": list(state.request.get("only_sheets") or []) or None,
            # Two axes, deliberately separate: the calculation verdict
            # answers "is the arithmetic right", file_integrity answers
            # "is the file damaged". A workbook can be correct and damaged.
            "overall_verdict": state.overall_verdict,
            "file_integrity": state.compute_integrity(),
            "impact_traces": list(self.state.impact_traces),
            # Report-only, never a gate: cells on the path to the
            # designated result that have no formula at all, and are
            # therefore invisible to the formula-signature-group AND gate.
            "ungated_slice_cells": self._ungated_slice_cells(),
            # Report-only, never a gate: holes on the proven backward slice.
            "slice_hole_caveats": self._slice_hole_caveats(),
            # Report-only, never a gate: every input-cell compare-target
            # with a diverged hypothesis that never later matched anywhere,
            # rolled up workbook-wide so it cannot be buried in per-sheet
            # prose.
            "unresolved_input_divergences": unresolved_input_divergences,
            # Report-only, never a gate: how much of this run's
            # "verification" restated the formula under test.
            "self_confirmed_checks": self._self_confirmed_summary(),
            # Report-only, never a gate: every deterministically-flagged
            # cell paired with the agent's own account of it, or marked
            # `undisposed`.
            "anomaly_dispositions": anomaly_dispositions,
            "anomaly_disposition_rate": self._anomaly_disposition_rate(
                anomaly_dispositions),
            # Per-error-type coverage, report-only: honest about which
            # error types have no deterministic detector at all, so a
            # reader never infers "silent" to mean "absent."
            "error_type_coverage": self._error_type_coverage(
                anomaly_dispositions),
            "divergence_rate": self._divergence_summary(),
            # The model's own declared final-result cell(s), resolved.
            "designated_results": self._designated_result_summary(),
            # A cell named by one designate_result call but never confirmed
            # by a second — surfaced here too, not just in the live
            # finalize_report response.
            "pending_designated_results": [
                {"cell": q, "reason": v.get("reason"), "label": v.get("label")}
                for q, v in (self.state.pending_designated_results or {}).items()],
            # Report-only, additive, never replaces overall_verdict/
            # computed_verdict.
            "result_verdict": self._result_verdict(),
            "tables": tables,
            "cross_checks": self._checked_items(
                state.cross_checks, superseded_input=superseded_input_divergences),
            "cross_findings": self._with_designated_result_caveats(
                state.cross_findings),
            "abstentions": list(state.abstentions),
            "blocking_issues": list(state.blocking_issues),
            "pending_question": state.pending_question,
            "assessment_note": self.assessment_note,
            "agent_verdict": self.agent_verdict,
            "agent_verdict_reason": self.agent_verdict_reason,
            "computed_verdict": self.computed_verdict,
            # Headline diagnostic metric: what share of calculate()
            # rejections repeat the identical error on the identical
            # target cell within this run.
            "repeat_failure_rate": state.repeat_failure_rate(),
            # See each RunState method's own docstring for what it
            # measures. All pure functions of already-stored fields; none
            # is a gate or changes any verdict.
            "overclaim_rejection_rate": state.overclaim_rejection_rate(),
            "formula_cell_verification_rate": self._formula_cell_verification_summary(),
            "sheet_completion_rate": state.sheet_completion_rate(),
            "wasted_action_rate": state.wasted_action_rate(),
            "actions_per_unit": state.actions_per_unit(),
            # Input-taint propagation into headline verdicts — see
            # `_apply_input_taint`. Additive only.
            "report_summary": tainted_report_summary,
            # The sole source of Wichtige-Prüfungen content: every entry
            # the agent wrote via close_table's table_report.
            "table_report_entries": table_report_entries,
            # One entry per sheet family — see `_sheet_family_summary`.
            "sheet_families": _sheet_family_summary(
                state, self.tools, tainted_report_summary,
                table_report_entries),
            # File-damage cells worth a reader's attention — see
            # `_broken_cell_entries`.
            "broken_cells": _broken_cell_entries(state, self.tools),
            "output_acknowledgment": self.output_acknowledgment,
            "highlighted_checks_acknowledgment": self.highlighted_checks_acknowledgment,
            "header_acknowledgment": self.header_acknowledgment,
            "actions_taken": state.actions_taken,
            "forced_finalization": self.forced,
            "usage": getattr(self.policy, "usage", None) or None,
            "action_log": [dict(entry, timestamp_human=_human_time(entry.get("timestamp")))
                          for entry in state.action_log],
        }


# Rendered report language is German (the audience is a Bürgermeister/
# Kämmerer); the typed report values stay English — machine-readable contract.
GERMAN_STATUS = {
    "correct": "KORREKT",
    "incorrect": "FEHLERHAFT",
    "suspicious": "AUFFÄLLIG",
    "unverifiable": "NICHT ÜBERPRÜFBAR",
}
GERMAN_TABLE_STATUS = {
    "verified": "GEPRÜFT — BESTÄTIGT",
    "partial": "TEILWEISE GEPRÜFT",
    "issue": "GEPRÜFT — ABWEICHUNG",
    "noted": "NOTIERT",
}



def _german_number(value):
    """1.234.567,8901 — German decimal comma and thousands points. A text
    result (a selection formula's own literal branch) passes through
    quoted, unchanged."""
    if value is None:
        return "n. v."
    if isinstance(value, str):
        return "\"%s\"" % value
    text = "{:,.4f}".format(value)
    return text.replace(",", "\x00").replace(".", ",").replace("\x00", ".")


def _check_mark(item):
    """How one compare-target reads in the report. A divergence against an
    INPUT cell stays fully visible but is named for what it is — a discarded
    hypothesis, not a defect of the sheet (see run_state.table_status)."""
    if item["matched"]:
        return "KORREKT"
    if item.get("target_is_input"):
        return ("HYPOTHESE VERWORFEN (Zielzelle ist eine Eingabe ohne "
                "Formel — kein Befund)")
    if item.get("cross_block_matched"):
        # Otherwise a bare "ABWEICHEND" would hide that a numeric match WAS
        # found — just one that doesn't count.
        return ("ABWEICHEND (ein blockübergreifender Versuch traf zufällig "
                "— zählt NICHT als Prüfung, da er Zellen eines ANDEREN "
                "Varianten-Blocks verwendet)")
    return "ABWEICHEND"


def format_report(report):
    """Human-readable audit verdict (German) from the typed report."""
    status_de = lambda status: GERMAN_STATUS.get(
        status or "unverifiable", (status or "").upper())
    lines = [
        "Arbeitsmappe: %s" % report["workbook_file"],
        "URTEIL ZUR KALKULATION: %s%s" % (
            status_de(report["overall_verdict"]),
            "  (erzwungener Abschluss)" if report["forced_finalization"] else ""),
    ]
    integrity = report.get("file_integrity") or {}
    if integrity:
        if integrity["status"] == "damaged":
            lines.append(
                "ZUSTAND DER DATEI: MÄNGEL — %d Fehlerzelle(n) in %d Blatt/"
                "Blättern. Die Kalkulation ist davon unberührt (siehe oben); "
                "die Datei sollte dennoch bereinigt werden."
                % (integrity["error_cells_total"],
                   len(integrity["error_cells_by_sheet"])))
            for sheet, count in sorted(integrity["error_cells_by_sheet"].items()):
                lines.append("    %-24s %d Fehlerzelle(n)" % (sheet, count))
            if integrity["undocumented_damage"]:
                lines.append(
                    "    NICHT DOKUMENTIERT (Fehlerzellen ohne Befund): %s"
                    % ", ".join(integrity["undocumented_damage"]))
        else:
            lines.append("ZUSTAND DER DATEI: unauffällig (keine Fehlerzellen)")
    # Both decisions, always shown side by side, not just when they
    # diverge. "Urteil des Agenten" is the model's own self-report;
    # "Mindesturteil" is RunState.compute_verdict(), derived purely from
    # recorded disposals/findings and never set by the model.
    if report.get("agent_verdict"):
        lines.append("Urteil des Agenten (Selbsteinschätzung): %s — %s" % (
            status_de(report["agent_verdict"]),
            report.get("agent_verdict_reason") or ""))
    if report.get("computed_verdict"):
        agreement = ""
        # Compares severity explicitly rather than assuming any mismatch
        # means the agent was the milder one — the agent may voluntarily
        # go stricter than the floor (GOAL_PROMPT rule 6 allows it).
        if report.get("agent_verdict") and report["agent_verdict"] in STATUS_SEVERITY:
            agent_sev = STATUS_SEVERITY[report["agent_verdict"]]
            floor_sev = STATUS_SEVERITY[report["computed_verdict"]]
            if report["computed_verdict"] == report["agent_verdict"]:
                agreement = "  (stimmt mit dem Agenten-Urteil überein)"
            elif agent_sev > floor_sev:
                agreement = ("  (Agenten-Urteil ist strenger als die "
                            "Untergrenze — zulässig, nichts wurde "
                            "überstimmt)")
            else:
                agreement = "  (das mildere Agenten-Urteil wurde überstimmt)"
        lines.append(
            "Deterministisch berechnetes Mindesturteil (aus Befunden/"
            "Enthaltungen, nicht vom Agenten gesetzt): %s%s"
            % (status_de(report["computed_verdict"]), agreement))
    # Headline diagnostic metric: what share of calculate() rejections
    # repeated the identical error on the identical cell within this run.
    rfr = report.get("repeat_failure_rate") or {}
    if rfr.get("total_rejections"):
        lines.append(
            "Wiederholungsrate gescheiterter Prüfungen (gleicher Fehler, "
            "gleiche Zelle, im selben Lauf): %.0f%% (%d von %d "
            "Ablehnungen)" % (rfr["rate"] * 100, rfr["repeat_rejections"],
                              rfr["total_rejections"]))
        worst = sorted(rfr.get("by_error_code", {}).items(),
                       key=lambda kv: -kv[1]["repeats"])[:3]
        if worst:
            lines.append("  Größte Anteile: " + "; ".join(
                "%s %.0f%% (%d/%d)" % (code, v["rate"] * 100,
                                       v["repeats"], v["total"])
                for code, v in worst))
        # Only present when the underlying per-expression bookkeeping
        # exists, so an older saved report never shows a misleading 0%.
        if "genuine_repeats" in rfr:
            lines.append(
                "  Davon exakt identischer Ausdruck wiederholt (echte "
                "Verschwendung): %d von %d (%.0f%%) — restliche %d waren "
                "abweichende, sich annähernde Hypothesen auf derselben "
                "Zelle."
                % (rfr["genuine_repeats"], rfr["repeat_rejections"],
                   rfr["genuine_repeat_rate"] * 100,
                   rfr["evolving_hypothesis_repeats"]))
    # Print only when the underlying counts are nonzero, never a
    # misleading 0% on an older report.json that predates the field.
    scr = report.get("self_confirmed_checks") or {}
    if scr.get("matched_checks"):
        lines.append(
            "Selbstbestätigungsrate (Zelle nur gegen ihre eigene Formel "
            "geprüft): %.0f%% (%d von %d Treffern)"
            % (scr["rate"] * 100, scr["self_confirmed_checks"],
               scr["matched_checks"]))
        if "self_confirmed_after_formula_seen" in scr:
            lines.append(
                "  Davon nach vorheriger Formelansicht: %d; davor: %d; "
                "zeitlich nicht erfasst: %d."
                % (scr["self_confirmed_after_formula_seen"],
                   scr["self_confirmed_before_formula_seen"],
                   scr["self_confirmed_timing_unavailable"]))
    dvr = report.get("divergence_rate") or {}
    if dvr.get("landed_checks"):
        lines.append(
            "Abweichungsrate (echte Prüfungen, die nicht zutrafen): %.0f%% "
            "(%d von %d)" % (dvr["rate"] * 100, dvr["diverged_checks"],
                             dvr["landed_checks"]))
    adr = report.get("anomaly_disposition_rate") or {}
    if adr.get("total_flagged"):
        lines.append(
            "Einordnungsrate auffälliger Zellen (Befund/Enthaltung/Notiz "
            "statt unbeantwortet): %.0f%% (%d von %d)"
            % (adr["rate"] * 100, adr["disposed"], adr["total_flagged"]))
    ocr = report.get("overclaim_rejection_rate") or {}
    if ocr.get("total_actions"):
        lines.append(
            "Überzogene-Selbstauskunft-Rate (Aktionen, die eine "
            "Plausibilitätsprüfung nicht bestanden haben): %.0f%% (%d von "
            "%d Aktionen)" % (ocr["rate"] * 100, ocr["gate_rejections"],
                              ocr["total_actions"]))
    fcvr = report.get("formula_cell_verification_rate") or {}
    if fcvr.get("total_formula_cells"):
        lines.append(
            "Formelzellen-Prüfquote (mindestens einmal geprüft, nicht "
            "zwingend zutreffend): %.0f%% (%d von %d)"
            % (fcvr["rate"] * 100, fcvr["total_checked"],
               fcvr["total_formula_cells"]))
    scomp = report.get("sheet_completion_rate") or {}
    if scomp.get("total_sheets"):
        lines.append(
            "Blattabschlussquote (Blatt/Ergebnis erreicht statt offen "
            "geblieben): %.0f%% (%d von %d Blättern)"
            % (scomp["rate"] * 100, scomp["completed_sheets"],
               scomp["total_sheets"]))
    war = report.get("wasted_action_rate") or {}
    if war.get("total_actions"):
        lines.append(
            "Anteil abgelehnter Aktionen (jede Art von Ablehnung): %.0f%% "
            "(%d von %d Aktionen)" % (war["rate"] * 100,
                                      war["rejected_actions"],
                                      war["total_actions"]))
    apu = report.get("actions_per_unit") or {}
    if apu.get("actions_per_closed_table") or apu.get("actions_per_finding"):
        parts = []
        if apu.get("actions_per_closed_table"):
            parts.append("%.1f je abgeschlossenem Blatt"
                         % apu["actions_per_closed_table"])
        if apu.get("actions_per_finding"):
            parts.append("%.1f je Befund" % apu["actions_per_finding"])
        lines.append("Aktionen im Verhältnis zum Ergebnis: " + "; ".join(parts))
    # The agent's own narrative synthesis, framed explicitly as its own
    # account, checked against (not a substitute for) the deterministic
    # facts above and the per-table detail below.
    residue_reasons = [(t["sheet"], t["residue_reason"]) for t in report["tables"]
                       if t.get("residue_reason")]
    if (report.get("assessment_note") or residue_reasons
            or report.get("output_acknowledgment")
            or report.get("highlighted_checks_acknowledgment")
            or report.get("header_acknowledgment")):
        lines += ["", "ZUSAMMENFASSUNG DES AGENTEN (Einschätzung — geprüft "
                      "gegen die Fakten oben und den Tabellen-Durchgang "
                      "unten, kein Ersatz dafür):"]
        if report.get("assessment_note"):
            lines.append("    %s" % report["assessment_note"])
        if report.get("output_acknowledgment"):
            lines.append("")
            lines.append("    Begründung für nicht in headline/notices "
                         "aufgenommene, selbst deklarierte Blatt-Ergebnisse:")
            lines.append("      %s" % report["output_acknowledgment"])
        if report.get("highlighted_checks_acknowledgment"):
            lines.append("")
            lines.append("    Begründung für spürbar geprüfte, aber nicht "
                         "im Kurzbericht (headline/notices/"
                         "highlighted_checks) vertretene Blätter:")
            lines.append("      %s" % report["highlighted_checks_acknowledgment"])
        if report.get("header_acknowledgment"):
            lines.append("")
            lines.append("    Begründung für fehlenden report_summary.header "
                         "(Gemeinde/Zeitraum nicht angegeben):")
            lines.append("      %s" % report["header_acknowledgment"])
        if residue_reasons:
            lines.append("")
            lines.append("    Blätter mit über 50% unbeschriebenen "
                         "Formel-Rollen, mit eigener Begründung des Agenten:")
            for sheet, reason in residue_reasons:
                lines.append("      - %-24s %s" % (sheet, reason))
    # A deterministic fact (word-overlap between the agent's own caption
    # and the cell's real row label), advisory only but must not stay
    # invisible — the one place a reader sees every flagged case at a
    # glance, independent of which entry point produced it.
    label_mismatches = [
        d for d in (report.get("designated_results") or [])
        if d.get("label_caption_mismatch")]
    for entry in (report.get("report_summary") or {}).get("headline") or []:
        for cell in (entry.get("label_caption_mismatch") or []):
            label_mismatches.append({"cell": cell, "reason": entry.get("caption"),
                                     "label": None})
    for entry in (report.get("report_summary") or {}).get("highlighted_checks") or []:
        if entry.get("label_caption_mismatch"):
            label_mismatches.append({"cell": entry.get("cell"),
                                     "reason": entry.get("why"), "label": None})
    if label_mismatches:
        lines += ["", "BEZEICHNUNG WEICHT VON TABELLEN-BESCHRIFTUNG AB "
                      "(die eigene Begründung teilt kein Wort mit der "
                      "echten Zeilen-Beschriftung der Zelle — kein Fehler "
                      "an sich, aber ein Hinweis, die Zelle noch einmal zu "
                      "prüfen):"]
        for entry in label_mismatches:
            label_part = ((" | echte Beschriftung: %r" % entry["label"])
                          if entry.get("label") else "")
            lines.append(
                "      - %-24s Begründung: %s%s"
                % (entry.get("cell"), entry.get("reason") or "?", label_part))
    # A target_is_input divergence correctly never forces the verdict, but
    # must not sit unremarked in one sheet's "kein Befund" line either —
    # the only place a reader sees the full list at a glance.
    unresolved_inputs = report.get("unresolved_input_divergences") or []
    if unresolved_inputs:
        lines += ["", "EINGABEN MIT UNGEKLÄRTER ABWEICHUNG (nie bestätigte "
                      "Hypothese gegen eine Eingabezelle — beweist nicht "
                      "automatisch einen Fehler, verdient aber einen "
                      "zweiten Blick):"]
        for entry in unresolved_inputs:
            lines.append(
                "      - %-24s %s | berichtet %s | nachgerechnet %s | "
                "Differenz %s | %d Hypothese(n) versucht" % (
                    entry["target_cell"], entry.get("check") or "?",
                    _german_number(entry.get("reported")),
                    _german_number(entry.get("computed")),
                    _german_number(entry.get("difference")),
                    entry.get("hypotheses_tried") or 0))
    self_conf = report.get("self_confirmed_checks")
    if self_conf and self_conf.get("self_confirmed_checks"):
        share = (100.0 * self_conf["self_confirmed_checks"]
                 / max(1, self_conf["matched_checks"]))
        lines += ["", "PRÜFTIEFE — SELBSTBESTÄTIGENDE PRÜFUNGEN:",
                  "      %d von %d bestätigten Prüfungen (%.0f %%) haben die "
                  "EIGENE Formel der Zielzelle nachgerechnet."
                  % (self_conf["self_confirmed_checks"],
                     self_conf["matched_checks"], share),
                  "      Eine Zelle stimmt immer mit ihrer eigenen Formel "
                  "überein — solche Prüfungen belegen nur, dass der "
                  "gespeicherte Wert zur Formel passt,",
                  "      NICHT dass die Formel fachlich richtig ist."]
        if "self_confirmed_after_formula_seen" in self_conf:
            lines.append(
                "      Davon erfolgten %d nach vorheriger Formelansicht, "
                "%d davor; bei %d ist der Zeitpunkt nicht gespeichert."
                % (self_conf["self_confirmed_after_formula_seen"],
                   self_conf["self_confirmed_before_formula_seen"],
                   self_conf["self_confirmed_timing_unavailable"]))
        if self_conf.get("targets_without_independent_check"):
            lines.append(
                "      %d Zielzelle(n) haben AUSSCHLIESSLICH solche "
                "Prüfungen und wurden damit nicht wirklich verifiziert:"
                % self_conf["targets_without_independent_check"])
            for cell in self_conf.get("cells") or []:
                lines.append("      - %s" % cell)
            if self_conf.get("omitted_count"):
                lines.append("      ... und %d weitere"
                             % self_conf["omitted_count"])
    # A flag alone is not an audit result: what a reader needs is what the
    # agent concluded about each flagged cell, and which cells it never
    # addressed at all.
    anomalies = report.get("anomaly_dispositions") or []
    if anomalies:
        # Derived from error_types.py, not hand-maintained, so a new
        # detector can never be missing from this table.
        _REASON_DE = error_types.reason_labels()
        _ACCOUNT_DE = {
            "finding": "als Befund festgehalten",
            "abstention": "Enthaltung mit Begründung",
            "note": "in der Blatt-Notiz eingeordnet",
            "undisposed": "NICHT EINGEORDNET",
        }
        # Two genuinely different things, counted separately: a structural
        # outlier is a positive anomaly needing an explanation; an
        # only-self-confirmed cell is a coverage gap needing an actual
        # check.
        _CONTRA = error_types.contradiction_signals()
        outliers = [a for a in anomalies if "structural_outlier" in a["reasons"]]
        contradicted = [a for a in anomalies
                        if any(r in a["reasons"] for r in _CONTRA)
                        and "structural_outlier" not in a["reasons"]]
        gaps = [a for a in anomalies
                if "structural_outlier" not in a["reasons"]
                and not any(r in a["reasons"] for r in _CONTRA)]
        lines += ["", "AUFFÄLLIGKEITEN UND IHRE EINORDNUNG DURCH DEN AGENTEN:"]
        if contradicted:
            lines.append(
                "      %d Zelle(n), bei denen die BESCHRIFTUNG etwas anderes "
                "verlangt als die Formel tut — davon %d vom Agenten nicht "
                "eingeordnet. Die Erwartung stammt aus der Beschriftung des "
                "Blatts selbst, der Widerspruch aus dem Formelgraph."
                % (len(contradicted),
                   sum(1 for a in contradicted if a["account"] == "undisposed")))
        if outliers:
            lines.append(
                "      %d Zelle(n) mit STRUKTURBRUCH (Formel weicht vom "
                "Muster ihrer eigenen Spalte ab) — davon %d vom Agenten "
                "nicht eingeordnet. Jede unerklärte Zelle hier ist ein "
                "offener Verdachtsfall, kein unauffälliger Normalfall."
                % (len(outliers),
                   sum(1 for a in outliers if a["account"] == "undisposed")))
        if gaps:
            lines.append(
                "      %d Zelle(n) auf dem Rechenweg zum Ergebnis wurden nur "
                "gegen die eigene Formel geprüft — davon %d ohne weitere "
                "Einordnung. Das ist eine PRÜFLÜCKE (die Zelle wurde nicht "
                "wirklich geprüft), kein Fehlerverdacht."
                % (len(gaps),
                   sum(1 for a in gaps if a["account"] == "undisposed")))
        for entry in anomalies[:30]:
            lines.append("      - %-22s %s -> %s" % (
                entry["cell"],
                ", ".join(_REASON_DE.get(r, r) for r in entry["reasons"]),
                _ACCOUNT_DE.get(entry["account"], entry["account"])))
            if entry.get("label"):
                lines.append("          Beschriftung: %s%s"
                             % (str(entry["label"])[:90],
                                ("   (vom Agenten als '%s' beschrieben)"
                                 % entry["declared_role"])
                                if entry.get("declared_role") else ""))
            if entry.get("expected_sources"):
                lines.append(
                    "          laut Beschriftung erwartet aus: %s | "
                    "liest tatsächlich: %s"
                    % (", ".join(str(s) for s in entry["expected_sources"])[:60],
                       ", ".join(str(s) for s in
                                 (entry.get("actually_reads") or ["—"]))[:60]))
            if entry.get("target_formula"):
                lines.append("          echte Formel: %s"
                             % entry["target_formula"][:90])
            if entry.get("self_provable"):
                lines.append("          AUF DIESEM BLATT NACHWEISBAR — eine "
                             "Enthaltung wegen eines nicht erreichbaren "
                             "Blatts löst das nicht auf.")
            if entry.get("detail"):
                lines.append("          Widerspruch: %s"
                             % str(entry["detail"])[:240])
            if entry.get("account_text"):
                lines.append("          Einordnung: %s"
                             % entry["account_text"][:240])
        if len(anomalies) > 30:
            lines.append("      ... und %d weitere" % (len(anomalies) - 30))

    # Always rendered, including when nothing was flagged: distinguishing
    # "no defect of this kind was found" from "nothing here could ever have
    # found one" matters most on a clean run.
    coverage_rows = report.get("error_type_coverage") or []
    if coverage_rows:
        lines += ["", "FEHLERTYP-ABDECKUNG (was diese Prüfung überhaupt "
                      "finden KANN):"]
        current_bucket = None
        for row in coverage_rows:
            if row["bucket_label_de"] != current_bucket:
                current_bucket = row["bucket_label_de"]
                lines.append("   %s:" % current_bucket)
            if not row["deterministic"]:
                status = ("KEIN maschineller Test — nur das Urteil des "
                          "Agenten aus den Beschriftungen")
            elif row["flagged"]:
                status = ("%d auffällige Zelle(n), davon %d eingeordnet"
                          % (row["flagged"], row["disposed"]))
            else:
                status = "maschinell geprüft, nichts aufgefallen"
            lines.append("      - %-30s %s" % (row["label_de"], status))
        semantic_only = [r for r in coverage_rows if not r["deterministic"]]
        if semantic_only:
            lines.append(
                "      Hinweis: für %s gibt es in dieser Prüfung KEINEN "
                "strukturellen Test. Dass dort nichts steht, heißt daher "
                "nicht, dass dort nichts ist — es heißt, dass nur die "
                "Beschriftungen darauf hindeuten könnten."
                % " und ".join("'%s'" % r["label_de"] for r in semantic_only))

    lines += ["", "Tabellen-Durchgang:"]
    for table in report["tables"]:
        heading = GERMAN_TABLE_STATUS.get(table["status"], table["status"])
        if table["outcome"] == "pending":
            heading = "OFFEN (kein Ausgang)"
        coverage = table.get("block_coverage")
        if coverage and coverage["unchecked"]:
            heading += ("   [NUR %d VON %d VARIANTEN-BLÖCKEN GEPRÜFT — "
                        "ungeprüft: %s]"
                        % (len(coverage["checked"]), coverage["blocks"],
                           ", ".join(str(b) for b in coverage["unchecked"])))
        elif table["status"] == "partial":
            # 'partial' has two causes; name this one so the reader can
            # tell a variant-block gap from a wholly unchecked sheet.
            formulas = (table.get("manifest") or {}).get("formulas")
            heading += ("   [KEINE EINZIGE BERECHNUNG GEPRÜFT — %s Formelzellen]"
                        % formulas)
        lines.append("%-24s %s" % (table["sheet"], heading))
        for item in table.get("checked_items", []):
            name = item["check"] or "Wert"
            markers = "  [nach Formelsicht]" if item.get("after_formulas") else ""
            if item.get("formula_shape_caveat"):
                markers += "  [Formelabweichung trotz Treffer]"
            if item.get("formula_shape_partial_match"):
                markers += "  [Teilweise abweichender Bereich]"
            if item.get("implicit_intersection"):
                markers += "  [Implizite Schnittmenge]"
            if item.get("subtotal_excluded_count"):
                markers += ("  [TEILERGEBNIS ausgeschlossen: %d Zeile(n)]"
                           % item["subtotal_excluded_count"])
            if item.get("tainted_inputs"):
                markers += "  [Verdächtige Eingabe]"
            if item.get("corrected_inputs_used"):
                # Unlike tainted_inputs, this one DOES change the
                # arithmetic above — computed used the corrected figure(s),
                # not the file's raw value(s).
                markers += "  [Mit korrigiertem Eingabewert gerechnet]"
            # The most important marker in this list — it says this row's
            # checkmark is not a verification at all.
            if item.get("hypothesis_reproduces_target_formula"):
                markers += "  [KEIN NACHWEIS: Formel gegen sich selbst geprüft]"
            if item.get("target_formula_column_outlier"):
                markers += "  [Strukturbruch: Formel ist Einzelfall in ihrer Spalte]"
            if item.get("matched_expression_count", 0) > 1:
                markers += ("  [%d unterschiedliche Ausdrücke bestätigt]"
                           % item["matched_expression_count"])
            if item.get("diverged_input_note"):
                markers += "  [Eingabe mit früherer Abweichung]"
            lines.append("    %s (%s): %s%s" % (
                name, item["target_cell"], _check_mark(item), markers))
            detail = (
                "        berichtet %s | nachgerechnet %s | Differenz %s | "
                "Rechenweg: %s" % (
                    _german_number(item["reported"]),
                    _german_number(item["computed"]),
                    _german_number(item["difference"]),
                    item["expression"][:80]))
            if item.get("target_formula"):
                detail += " | echte Formel: %s" % item["target_formula"][:80]
            lines.append(detail)
            if item.get("formula_shape_caveat") and item.get("formula_shape_note"):
                lines.append("        Hinweis: %s" % item["formula_shape_note"])
            if (item.get("formula_shape_partial_match")
                    and item.get("formula_shape_partial_note")):
                lines.append("        Hinweis: %s"
                            % item["formula_shape_partial_note"])
            if item.get("implicit_intersection") and item.get(
                    "implicit_intersection_note"):
                lines.append("        Hinweis: %s"
                            % item["implicit_intersection_note"])
            if item.get("subtotal_excluded"):
                lines.append(
                    "        Ausgeschlossen (TEILERGEBNIS-Regel): %s"
                    % ", ".join(item["subtotal_excluded"][:10]))
            if item.get("tainted_inputs"):
                for tainted in item["tainted_inputs"][:5]:
                    lines.append(
                        "        Hinweis: Eingabe %s hängt von nicht "
                        "auflösbarem Namen '%s' ab — Wert kann ein "
                        "stiller Ersatzwert sein."
                        % (tainted["cell"], tainted["depends_on_unresolved_name"]))
            if item.get("corrected_inputs_used"):
                for corr in item["corrected_inputs_used"][:5]:
                    lines.append(
                        "        Hinweis: Eingabe %s wurde mit dem "
                        "nachgewiesenen korrigierten Wert %s statt dem "
                        "gespeicherten %s gerechnet (%s)."
                        % (corr["cell"], _german_number(corr["corrected"]),
                           _german_number(corr["original"]),
                           (corr.get("reason") or "")[:80]))
            if item.get("diverged_input_note"):
                lines.append("        Hinweis: %s" % item["diverged_input_note"])
        for finding in table.get("findings", []):
            marker = ("FEHLERHAFT" if finding.get("scope", "kalkulation")
                      == "kalkulation" else "MANGEL (Datei — im Abschnitt "
                      "'Zustand der Datei' berichtet)")
            if finding.get("retracted"):
                # Never erased — the model's own correction is itself
                # useful evidence (see retract_finding's own corroboration
                # discipline in orchestrator.py) — but visibly marked so a
                # reader doesn't count it as an open defect.
                marker = "ZURÜCKGENOMMEN (ehemals %s)" % marker
            lines.append("    %s: %s%s" % (
                marker, finding["description"],
                ("  [%s]" % ", ".join(finding["cells"])) if finding["cells"] else ""))
            if finding.get("retracted"):
                lines.append("        Rücknahmegrund: %s"
                            % finding.get("retracted_reason"))
                evidence = finding.get("retraction_evidence") or {}
                if evidence.get("kind") == "circular_claim_disproven":
                    lines.append(
                        "        Beleg: %s referenziert sich nachweislich "
                        "NICHT selbst." % evidence.get("cell"))
                elif evidence.get("kind") == "recheck_matched":
                    lines.append(
                        "        Beleg: erneute Prüfung von %s (%s) traf "
                        "jetzt." % (evidence.get("cell"), evidence.get("check")))
            if finding.get("designated_result_reachability_caveat"):
                lines.append("        Achtung: %s"
                            % finding["designated_result_reachability_note"])
            for impact in finding.get("impact_values") or []:
                # The corrected figure is computed server-side by
                # record_finding itself — never a model-supplied number,
                # never fed back into matched/compute_verdict().
                lines.append(
                    "        Auswirkung: %s (%s) -- aktuell (falsch): %s, "
                    "korrigiert (aus %s): %s%s"
                    % (impact.get("label") or "Wert", impact["cell"],
                       _german_number(impact.get("current_value")),
                       impact["corrected_expression"],
                       _german_number(impact.get("corrected_value")),
                       # Mechanically derived by diffing the real vs.
                       # corrected formula, never a model self-report.
                       (" [Fehlerart: %s]" % impact["error_type_label"]
                        if impact.get("error_type_label") else "")))
            if finding.get("impact_undeterminable_reason"):
                # The mandatory-impact_values gate's escape valve — an
                # honest "cannot be determined" instead of a computed
                # figure, rendered right where that line would otherwise
                # appear.
                lines.append(
                    "        Auswirkung nicht quantifizierbar: %s"
                    % finding["impact_undeterminable_reason"])
        for note in table["notes"]:
            lines.append("    Notiz: %s" % note)
        roles = table.get("role_coverage")
        if roles and roles["residue_count"]:
            # Informational only — does not affect table["status"] above.
            accounted = roles["groups_total"] - roles["residue_count"]
            blocked = roles.get("residue_blocked_count") or 0
            suffix = ""
            if blocked:
                # A mechanical fact: these residue roles reference a
                # defined name already known #REF!, so no amount of further
                # checking resolves them.
                suffix = (" (davon %d abhängig von einem nicht auflösbaren "
                         "definierten Namen — unabhängig von weiterer "
                         "Prüfung nicht auflösbar)" % blocked)
            lines.append(
                "    Formel-Rollen: %d von %d Signaturgruppen zugeordnet "
                "(beschrieben oder geprüft) — %d unbeschrieben%s."
                % (accounted, roles["groups_total"], roles["residue_count"], suffix))
            # Which of that residue actually matters, so a reader isn't
            # left guessing whether thin coverage means "ran out of
            # budget" or "nothing ever required this."
            on_slice = roles.get("residue_on_slice_count")
            if on_slice is not None:
                if on_slice:
                    lines.append(
                        "        davon %d auf dem Pfad zum benannten "
                        "Endergebnis (zählen für das Abgleich-Gate)."
                        % on_slice)
                elif roles.get("consumer_count") == 0:
                    # consumer_count is only as trustworthy as the resolved
                    # formula graph it's built from — qualify it when an
                    # unresolved formula elsewhere textually names this
                    # sheet.
                    if roles.get("consumer_count_hole_caveat"):
                        lines.append(
                            "        keine geprüften Verweise gefunden — "
                            "ABER der Formelgraph enthält an anderer "
                            "Stelle nicht auflösbare Formeln, deren Text "
                            "auf dieses Blatt hindeutet (consumer_count 0 "
                            "ist HIER kein Beweis, nur der beste "
                            "verfügbare Befund; Beispiele: %s)."
                            % ", ".join(sorted(
                                roles["consumer_count_hole_examples"])[:3]))
                    else:
                        lines.append(
                            "        keine davon auf dem Pfad zum "
                            "Endergebnis — dieses Blatt wird von keinem "
                            "anderen Blatt gelesen (consumer_count 0).")
                else:
                    lines.append(
                        "        keine davon auf dem Pfad zum benannten "
                        "Endergebnis (nicht vom Abgleich-Gate verlangt).")
                if roles.get("off_slice_hole_caveat"):
                    # A narrower claim: a hole already proven to sit ON the
                    # backward slice also textually names this sheet — the
                    # slice may extend further into it than currently
                    # provable.
                    lines.append(
                        "        Achtung: ein Loch AUF dem nachgewiesenen "
                        "Pfad zum Endergebnis nennt textlich dieses Blatt "
                        "— die Ausnahme für die übrigen Formel-Rollen "
                        "dieses Blatts ist entsprechend unsicher "
                        "(Beispiele: %s)."
                        % ", ".join(sorted(
                            roles["off_slice_hole_examples"])[:3]))
        plan = table.get("plan")
        if plan:
            # The agent's own account of what this table is. Every
            # structural claim below survived the C1-C5 gate; whether the
            # interpretation is sensible is what no gate can judge, so it's
            # printed for a human instead.
            lines.append("    MODELL DES AGENTEN%s"
                         % (" (%s)" % plan["archetype"] if plan.get("archetype")
                            else ""))
            if plan.get("purpose"):
                lines.append("        Zweck: %s" % plan["purpose"])
            if plan.get("flow"):
                lines.append("        Herleitung (gegen den Formelgraphen "
                             "geprüft): %s" % "; ".join(plan["flow"][:6]))
            if plan.get("expected_flow_consistent"):
                lines.append(
                    "        Aus den Beschriftungen erwartet und bestätigt: %s"
                    % "; ".join(plan["expected_flow_consistent"][:6]))
            if plan.get("expected_flow_contradicted_count"):
                lines.append(
                    "        %d Erwartung(en) aus den Beschriftungen wurden "
                    "vom Formelgraphen WIDERLEGT — siehe Abschnitt "
                    "'Auffälligkeiten'."
                    % plan["expected_flow_contradicted_count"])
            for region in plan.get("regions") or []:
                lines.append("        [%s] %s (%s, %d Formelzelle(n)): %s"
                             % (region.get("disposition"),
                                region.get("label"), region.get("cells"),
                                region.get("cell_count") or 0,
                                region.get("reason")))
        exempt = table.get("plan_exempt")
        if exempt:
            lines.append("    PRÜFUNG ENTFALLEN für %d Zelle(n) — Beleg: %s%s"
                         % (len(exempt.get("cells") or []),
                            "; ".join(exempt.get("basis") or []) or "—",
                            (" [VORLÄUFIG: nur damit belegt, dass kein "
                             "anderes Blatt dieses liest — bei Abschluss "
                             "gegen das benannte Endergebnis erneut geprüft]"
                             if exempt.get("provisional") else "")))
        if table.get("residue_reason"):
            # The model's own explicit justification for closing a sheet
            # with over half its formula roles unaccounted for.
            lines.append("    Begründung für offene Formel-Rollen: %s"
                        % table["residue_reason"])
            mismatch = table.get("residue_count_claim_mismatch")
            if mismatch:
                lines.append(
                    "        Achtung: die Begründung nennt "
                    "residue_on_slice_count %d, der tatsächliche "
                    "berechnete Wert ist %d — die Zahl in der Begründung "
                    "ist veraltet oder falsch übernommen, nicht "
                    "maßgeblich (siehe oben)."
                    % (mismatch["claimed"], mismatch["actual"]))
    ungated = report.get("ungated_slice_cells")
    if ungated:
        lines.append("")
        lines.append(
            "FORMELLOSE ZELLEN AUF DEM PFAD ZUM ENDERGEBNIS (haben keine "
            "Formel, daher vom Abgleich-Gate nicht erfassbar — meist "
            "normale Eingaben, aber auch der blinde Fleck für eine mit "
            "einem Festwert überschriebene Formel):")
        for entry in ungated:
            lines.append("    %-24s %s" % (entry["sheet"],
                                            ", ".join(entry["cells"])))
    if report.get("cross_checks") or report.get("cross_findings"):
        lines.append("")
        lines.append("Querbezugs-Prüfungen (über Blattgrenzen):")
        for item in report.get("cross_checks", []):
            marker = "  [Eingabe mit früherer Abweichung]" if item.get(
                "diverged_input_note") else ""
            lines.append("    %s (%s): %s%s" % (
                item["check"] or "Wert", item["target_cell"],
                _check_mark(item), marker))
            lines.append(
                "        berichtet %s | nachgerechnet %s | Differenz %s | "
                "Rechenweg: %s" % (
                    _german_number(item["reported"]),
                    _german_number(item["computed"]),
                    _german_number(item["difference"]),
                    item["expression"][:80]))
            if item.get("diverged_input_note"):
                lines.append("        Hinweis: %s" % item["diverged_input_note"])
        for finding in report.get("cross_findings", []):
            marker = ("FEHLERHAFT" if finding.get("scope", "kalkulation")
                      == "kalkulation" else "MANGEL (Datei — im Abschnitt "
                      "'Zustand der Datei' berichtet)")
            if finding.get("retracted"):
                marker = "ZURÜCKGENOMMEN (ehemals %s)" % marker
            lines.append("    %s: %s%s" % (
                marker, finding["description"],
                ("  [%s]" % ", ".join(finding["cells"])) if finding["cells"] else ""))
            if finding.get("retracted"):
                lines.append("        Rücknahmegrund: %s"
                            % finding.get("retracted_reason"))
                evidence = finding.get("retraction_evidence") or {}
                if evidence.get("kind") == "circular_claim_disproven":
                    lines.append(
                        "        Beleg: %s referenziert sich nachweislich "
                        "NICHT selbst." % evidence.get("cell"))
                elif evidence.get("kind") == "recheck_matched":
                    lines.append(
                        "        Beleg: erneute Prüfung von %s (%s) traf "
                        "jetzt." % (evidence.get("cell"), evidence.get("check")))
            if finding.get("designated_result_reachability_caveat"):
                lines.append("        Achtung: %s"
                            % finding["designated_result_reachability_note"])
            for impact in finding.get("impact_values") or []:
                lines.append(
                    "        Auswirkung: %s (%s) -- aktuell (falsch): %s, "
                    "korrigiert (aus %s): %s%s"
                    % (impact.get("label") or "Wert", impact["cell"],
                       _german_number(impact.get("current_value")),
                       impact["corrected_expression"],
                       _german_number(impact.get("corrected_value")),
                       (" [Fehlerart: %s]" % impact["error_type_label"]
                        if impact.get("error_type_label") else "")))
            if finding.get("impact_undeterminable_reason"):
                lines.append(
                    "        Auswirkung nicht quantifizierbar: %s"
                    % finding["impact_undeterminable_reason"])
    if report["abstentions"]:
        lines.append("")
        lines.append("Enthaltungen:")
        for item in report["abstentions"]:
            # As legible as a finding (sheet + cell list), not a raw JSON
            # dump.
            if isinstance(item, dict) and "reason" in item:
                prefix = ("%s: " % item["sheet"]) if item.get("sheet") else ""
                suffix = ("  [%s]" % ", ".join(item["cells"])
                         if item.get("cells") else "")
                lines.append("  - %s%s%s" % (prefix, item["reason"], suffix))
            else:
                lines.append("  - %s" % (json.dumps(item, ensure_ascii=False)
                                         if isinstance(item, dict) else item))
    if report["blocking_issues"]:
        lines.append("")
        lines.append("Blockierende Punkte:")
        for item in report["blocking_issues"]:
            lines.append("  - %s" % (json.dumps(item, ensure_ascii=False)
                                     if isinstance(item, dict) else item))
    if report["pending_question"]:
        lines.append("")
        lines.append("OFFENE FRAGE AN DEN NUTZER: %s" % report["pending_question"]["question"])
        for option in report["pending_question"].get("options") or []:
            lines.append("  * %s" % option)
    if report["usage"]:
        lines.append("")
        lines.append("LLM-Verbrauch: %s" % json.dumps(report["usage"]))
    lines.append("")
    lines.append("Ausgeführte Aktionen: %s" % report["actions_taken"])
    return "\n".join(lines)
