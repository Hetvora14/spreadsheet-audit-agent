"""Reproduce the competency-question results for the twelve submitted runs.

This analysis grades every saved table-plan declaration in the supplied ZIP
archives. Repeated declarations across runs remain separate observations. A
second summary collapses identical workbook/sheet/archetype combinations.

The workbook files themselves are not needed: formulas and cached values are
rebuilt from the worksheet views saved in each archive.

Example::

    python ontology_eval/competency_questions.py \
        structured_agent/runs/api_model \
        --output ontology_eval/competency_question_results.json
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import zipfile
from pathlib import Path
from typing import Any

import openpyxl
from collections import Counter, defaultdict

TOLERANCE = 0.1

_SHEET_PART = r"(?:(?:'(?P<qsheet>[^'!]{1,60})'|(?P<sheet>[A-Za-zÄÖÜäöüß_][\w.ÄÖÜäöüß]{0,40}))!)?"

_CELL_RE = re.compile(
    _SHEET_PART + r"\$?(?P<col>[A-Z]{1,3})\$?(?P<row>[1-9][0-9]{0,6})\b")

_RANGE_RE = re.compile(
    _SHEET_PART + r"\$?(?P<c1>[A-Z]{1,3})\$?(?P<r1>[1-9][0-9]{0,6})"
    r":\$?(?P<c2>[A-Z]{1,3})\$?(?P<r2>[1-9][0-9]{0,6})")

_AGG_FUNC_RE = re.compile(r"\b(SUM|SUMME|SUBTOTAL|TEILERGEBNIS)\s*\(", re.I)

_EXTERNAL_RE = re.compile(r"\[[^\]]+\]")

def col_to_idx(letters):
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - 64)
    return n

def idx_to_col(n):
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s

def strip_row_offsets(formula, own_row):
    def repl(m):
        row = int(m.group("row"))
        col = m.group("col")
        sheet = m.group("qsheet") or m.group("sheet") or ""
        offset = row - own_row
        return "%s%s[%+d]" % (sheet, col, offset)
    return _CELL_RE.sub(repl, formula)

def check_register(cells):
    by_col = defaultdict(list)
    for (r, c), cell in cells.items():
        if cell["formula"]:
            by_col[c].append((r, cell["formula"]))
    col_scores = []
    for c, entries in by_col.items():
        if len(entries) < 3:
            continue
        shapes = Counter(strip_row_offsets(f, r) for r, f in entries)
        modal_count = shapes.most_common(1)[0][1]
        col_scores.append(modal_count / len(entries))
    if not col_scores:
        return None, "no formula-bearing column with >=3 formula cells"
    avg = sum(col_scores) / len(col_scores)
    return avg >= 0.6, "avg modal-shape coverage across %d columns = %.2f" % (len(col_scores), avg)

def check_rollforward(cells, sheet_name):
    """Revised after manually inspecting a real failing case
    (Kalkulation_Wasser_Renquishausen_2026, kk_2!D12 = kk_1!G12): this
    project's workbooks carry a rollforward's opening balance forward two
    different structural ways depending on layout -- same-sheet, one
    column left (a year-as-column register, e.g. Anla's AHK_2025 =
    AHK_2024 + Zugang - Abgang) OR cross-sheet, same row, any column (a
    year-as-SHEET layout, e.g. kk_2 reading kk_1 at the same row for its
    opening balance). Both are "this period reads last period's own
    value" in the sense core.ttl's Rollforward comment states; neither
    alone is the right single signature to test for. A formula cell
    counts as carrying-forward evidence if EITHER pattern appears among
    its own references."""
    total = 0
    carried = 0
    for (r, c), cell in cells.items():
        f = cell["formula"]
        if not f:
            continue
        total += 1
        if _EXTERNAL_RE.search(f):
            continue  # an external-workbook link is never same-workbook carry-forward evidence
        found = False
        for m in _CELL_RE.finditer(f):
            ref_row = int(m.group("row"))
            ref_col = col_to_idx(m.group("col"))
            ref_sheet = m.group("qsheet") or m.group("sheet")
            if ref_sheet and ref_sheet != sheet_name and ref_row == r:
                found = True
                break
            if not ref_sheet and ref_row == r and ref_col == c - 1:
                found = True
                break
        if found:
            carried += 1
    if total == 0:
        return None, "no formula cells"
    frac = carried / total
    return frac >= 0.15, "%d/%d formula cells carry a same-row prior-period value forward, same-sheet-left-column or cross-sheet (%.2f)" % (carried, total, frac)

def recompute_range(sheet_v_getter, sheet_name, c1, r1, c2, r2, own_sheet):
    total = 0.0
    any_numeric = False
    lo_c, hi_c = sorted((col_to_idx(c1), col_to_idx(c2)))
    lo_r, hi_r = sorted((r1, r2))
    for rr in range(lo_r, hi_r + 1):
        for cc in range(lo_c, hi_c + 1):
            val = sheet_v_getter(sheet_name or own_sheet, rr, cc)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                total += val
                any_numeric = True
    return total if any_numeric else None

def check_derivation_and_allocation(cells, wb_v, sheet_name, want):
    """Widened after manually inspecting a private workbook's
    combined summary sheet: its row-direction conservation is NOT a same-sheet
    SUM(range) at all -- it is a plain cross-sheet addition combining two
    source sheets' own subtotals for the same category, e.g.
    G19 = GBK_1!E19 + GBK_2!E19. That is a genuine conservation identity
    (the combined figure equals the sum of its sources) even though it
    never calls SUM(). A plain addition/subtraction chain of >=2 direct
    cell references is therefore now also recomputed and classified by
    whether its referenced cells share the same row (row-direction
    evidence) or the same column of the same sheet (column-direction
    evidence), alongside the original SUM()-range path."""
    def sheet_v_getter(sname, r, c):
        if sname not in wb_v.sheetnames:
            return None
        return wb_v[sname].cell(row=r, column=c).value

    subtotal_ok = False
    division_ok = False
    row_dir_ok = False
    col_dir_ok = False
    details = []
    for (r, c), cell in cells.items():
        f = cell["formula"]
        if not f:
            continue
        cached = cell["value"]
        if not isinstance(cached, (int, float)) or isinstance(cached, bool):
            continue
        if _AGG_FUNC_RE.search(f):
            m = _RANGE_RE.search(f)
            if m:
                c1, r1c, c2, r2c = m.group("c1"), int(m.group("r1")), m.group("c2"), int(m.group("r2"))
                sname = m.group("qsheet") or m.group("sheet")
                recomputed = recompute_range(sheet_v_getter, sname, c1, r1c, c2, r2c, sheet_name)
                if recomputed is not None and abs(recomputed - cached) <= TOLERANCE:
                    subtotal_ok = True
                    if r1c == r2c:
                        row_dir_ok = True
                        details.append("row-sum(range) %s%d matches (%.2f)" % (idx_to_col(c), r, cached))
                    elif c1 == c2:
                        col_dir_ok = True
                        details.append("col-sum(range) %s%d matches (%.2f)" % (idx_to_col(c), r, cached))
        elif "/" in f:
            refs = [(int(m.group("row")), col_to_idx(m.group("col")), m.group("qsheet") or m.group("sheet"))
                    for m in _CELL_RE.finditer(f)]
            if len(refs) == 2:
                (r1, c1_, s1), (r2, c2_, s2) = refs
                v1 = sheet_v_getter(s1 or sheet_name, r1, c1_)
                v2 = sheet_v_getter(s2 or sheet_name, r2, c2_)
                if isinstance(v1, (int, float)) and isinstance(v2, (int, float)) and v2 not in (0, None):
                    recomputed = v1 / v2
                    if abs(recomputed - cached) <= TOLERANCE:
                        division_ok = True
                        details.append("division %s%d matches (%.4f)" % (idx_to_col(c), r, cached))
        elif ("+" in f or "-" in f[1:]) and not _AGG_FUNC_RE.search(f):
            refs = [(int(m.group("row")), col_to_idx(m.group("col")), m.group("qsheet") or m.group("sheet"))
                    for m in _CELL_RE.finditer(f)]
            if len(refs) >= 2:
                vals = [sheet_v_getter(s or sheet_name, rr, cc) for rr, cc, s in refs]
                if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
                    recomputed = sum(vals) if "-" not in f else None
                    # only trust a pure-addition recompute here; a mix of
                    # +/- cannot be safely summed without sign-matching the
                    # formula text, which this coarse proxy does not parse
                    if recomputed is not None and abs(recomputed - cached) <= TOLERANCE:
                        subtotal_ok = True
                        rows_involved = {rr for rr, _, _ in refs}
                        same_sheet_refs = [(rr, cc) for rr, cc, s in refs if not s or s == sheet_name]
                        cols_involved = {cc for _, cc in same_sheet_refs}
                        if len(rows_involved) == 1:
                            row_dir_ok = True
                            details.append("row-sum(plain-add, cross-ref) %s%d matches (%.2f)" % (idx_to_col(c), r, cached))
                        elif len(same_sheet_refs) == len(refs) and len(cols_involved) == 1:
                            col_dir_ok = True
                            details.append("col-sum(plain-add) %s%d matches (%.2f)" % (idx_to_col(c), r, cached))
    if want == "derivation":
        if subtotal_ok is False and division_ok is False:
            return None, "no independently-recomputable subtotal or division formula found"
        return (subtotal_ok and division_ok), "subtotal_ok=%s division_ok=%s; %s" % (subtotal_ok, division_ok, "; ".join(details[:3]))
    else:
        if not row_dir_ok and not col_dir_ok:
            return None, "no independently-recomputable row-direction or column-direction aggregate found"
        return (row_dir_ok and col_dir_ok), "row_dir_ok=%s col_dir_ok=%s; %s" % (row_dir_ok, col_dir_ok, "; ".join(details[:3]))

def check_summary_link(cells, wb_v, sheet_name):
    def sheet_v_getter(sname, r, c):
        if sname not in wb_v.sheetnames:
            return None
        return wb_v[sname].cell(row=r, column=c).value

    total = 0
    matched = 0
    cell_pattern = re.compile(r"^=\s*'?[^'!]{1,60}'?!\$?[A-Z]{1,3}\$?[0-9]{1,7}\s*$")
    for (r, c), cell in cells.items():
        f = cell["formula"]
        if not f:
            continue
        if _EXTERNAL_RE.search(f):
            continue  # external-workbook link, not a same-workbook cross-sheet reference
        m = _CELL_RE.search(f)
        if not m:
            continue
        src_sheet = m.group("qsheet") or m.group("sheet")
        if not src_sheet or src_sheet == sheet_name:
            continue
        stripped = f.strip()
        if not cell_pattern.match(stripped):
            continue
        total += 1
        src_row, src_col = int(m.group("row")), col_to_idx(m.group("col"))
        src_val = sheet_v_getter(src_sheet, src_row, src_col)
        own_val = cell["value"]
        if isinstance(src_val, (int, float)) and isinstance(own_val, (int, float)):
            if abs(src_val - own_val) <= TOLERANCE:
                matched += 1
        elif isinstance(src_val, str) and isinstance(own_val, str):
            if src_val.strip().lower() == own_val.strip().lower():
                matched += 1
        elif src_val == own_val:
            matched += 1
    if total == 0:
        return None, "no bare cross-sheet reference cells found in this table"
    frac = matched / total
    return frac >= 0.8, "%d/%d cross-sheet links match their source (%.2f)" % (matched, total, frac)


STATUS_NAMES = {True: "pass", False: "fail", None: "not_gradable"}


def _json_from_zip(archive: zipfile.ZipFile, name: str) -> Any:
    with archive.open(name) as f:
        return json.load(f)


def _report_name(names: list[str]) -> str | None:
    reports = [n for n in names if n.endswith("/report.json") and "/batch_" not in n]
    return sorted(reports, key=lambda n: (n.count("/"), n))[0] if reports else None


def _workbook_identity(report: dict[str, Any], state: dict[str, Any], archive_name: str) -> str:
    raw = report.get("workbook_file") or state.get("request", {}).get("workbook")
    if raw:
        return Path(str(raw).replace("\\", "/")).name.casefold()
    return archive_name.casefold()


def _plans_from_report(report: dict[str, Any]) -> list[tuple[str, str]]:
    tables = report.get("tables") or []
    if isinstance(tables, dict):
        tables = [{"sheet": sheet, **entry} for sheet, entry in tables.items()]
    plans = []
    for table in tables:
        plan = table.get("plan") or {}
        archetype = plan.get("archetype")
        sheet = table.get("sheet") or table.get("name")
        if sheet and archetype:
            plans.append((str(sheet), str(archetype)))
    return plans


def _read_archive(path: Path) -> tuple[str, list[dict[str, Any]]]:
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        state_name = next((n for n in names if n.endswith("/state.json")), None)
        state: dict[str, Any] = {}
        plans: list[tuple[str, str]] = []
        if state_name:
            raw_state = _json_from_zip(archive, state_name)
            state = raw_state.get("state", raw_state)
            for sheet, record in (state.get("tables") or {}).items():
                plan = record.get("plan") or {}
                if plan.get("archetype"):
                    plans.append((str(sheet), str(plan["archetype"])))

        report_name = _report_name(names)
        report: dict[str, Any] = _json_from_zip(archive, report_name) if report_name else {}
        if not plans:
            plans = _plans_from_report(report)

        views: collections.defaultdict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        for name in names:
            if "/sheets/" not in name or not name.endswith(".json"):
                continue
            view = _json_from_zip(archive, name)
            if view.get("sheet"):
                views[str(view["sheet"])].append(view)

        # When a sheet was returned in several windows, use the saved view
        # carrying the most cells, matching the original archive analysis.
        snapshots = {
            sheet: max(candidates, key=lambda view: sum(
                len(row.get("cells", [])) for row in view.get("rows", [])
            ))
            for sheet, candidates in views.items()
        }

        identity = _workbook_identity(report, state, path.name)
        entries = []
        for sheet, archetype in plans:
            entries.append({
                "archive": path.name,
                "workbook": identity,
                "sheet": sheet,
                "archetype": archetype,
                "snapshot": snapshots.get(sheet),
                "snapshots": snapshots,
            })
        return identity, entries


def _cell_address(address: str) -> tuple[int, int] | None:
    match = re.fullmatch(r"\$?([A-Z]{1,3})\$?([1-9][0-9]*)", address.upper())
    if not match:
        return None
    return int(match.group(2)), col_to_idx(match.group(1))


def _build_snapshot_workbook(snapshots: dict[str, dict[str, Any]]) -> tuple[Any, dict[str, dict]]:
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    formula_cells: dict[str, dict] = {}
    for sheet_name, snapshot in snapshots.items():
        # Excel sheet names cannot exceed 31 characters; preserve the saved
        # name unless the archive contains a longer display name.
        ws = workbook.create_sheet(str(sheet_name)[:31])
        cells: dict[tuple[int, int], dict[str, Any]] = {}
        for row in snapshot.get("rows", []):
            for cell in row.get("cells", []):
                address = _cell_address(str(cell.get("cell", "")))
                if not address:
                    continue
                r, c = address
                ws.cell(row=r, column=c).value = cell.get("value")
                formula = cell.get("formula")
                if formula:
                    cells[(r, c)] = {"formula": formula, "value": cell.get("value")}
        formula_cells[str(sheet_name)] = cells
    return workbook, formula_cells


def _grade(entry: dict[str, Any]) -> tuple[bool | None, str]:
    snapshot = entry["snapshot"]
    if not snapshot:
        return None, "no saved worksheet view"
    observed_formulas = sum(
        bool(cell.get("formula"))
        for row in snapshot.get("rows", [])
        for cell in row.get("cells", [])
    )
    expected_formulas = (snapshot.get("counts") or {}).get("formulas")
    if expected_formulas is not None and observed_formulas != expected_formulas:
        return None, "saved worksheet view does not contain all formula cells"

    workbook, formula_cells = _build_snapshot_workbook(entry["snapshots"])
    cells = formula_cells.get(entry["sheet"], {})
    archetype = entry["archetype"]
    if archetype == "register":
        return check_register(cells)
    if archetype == "rollforward":
        return check_rollforward(cells, entry["sheet"])
    if archetype == "derivation_chain":
        return check_derivation_and_allocation(cells, workbook, entry["sheet"], "derivation")
    if archetype == "allocation_matrix":
        return check_derivation_and_allocation(cells, workbook, entry["sheet"], "allocation")
    if archetype == "summary_link":
        return check_summary_link(cells, workbook, entry["sheet"])
    return None, "unknown table archetype"


def analyze(archive_dir: Path) -> dict[str, Any]:
    archives = sorted(archive_dir.glob("*.zip"))
    declarations: list[dict[str, Any]] = []
    archive_counts = []
    for path in archives:
        _, entries = _read_archive(path)
        archive_counts.append({"archive": path.name, "declarations": len(entries)})
        for entry in entries:
            result, reason = _grade(entry)
            declarations.append({
                key: entry[key]
                for key in ("archive", "workbook", "sheet", "archetype")
            } | {"result": result, "status": STATUS_NAMES[result], "reason": reason})

    repeated_counts: collections.Counter[str] = collections.Counter(
        row["status"] for row in declarations
    )
    # Count each workbook/sheet/archetype once. If repeated runs for that
    # same case disagree, retain the first observation and report the conflict
    # instead of silently hiding it.
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []
    for row in declarations:
        key = (row["workbook"], row["sheet"], row["archetype"])
        if key not in unique:
            unique[key] = row
        elif unique[key]["status"] != row["status"]:
            conflicts.append({
                "workbook": key[0], "sheet": key[1], "archetype": key[2],
                "first": unique[key]["status"], "repeat": row["status"],
                "archive": row["archive"],
            })
    unique_counts: collections.Counter[str] = collections.Counter(
        row["status"] for row in unique.values()
    )
    by_archetype: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    for row in declarations:
        by_archetype[row["archetype"]][row["status"]] += 1

    return {
        "archive_count": len(archives),
        "declaration_count": len(declarations),
        "repeated_declaration_counts": dict(repeated_counts),
        "unique_workbook_sheet_archetype_count": len(unique),
        "unique_case_counts_first_observation": dict(unique_counts),
        "repeated_results_by_archetype": {
            archetype: dict(counts) for archetype, counts in sorted(by_archetype.items())
        },
        "unique_case_conflicts": conflicts,
        "archive_declaration_counts": archive_counts,
        "declarations": declarations,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive_dir", type=Path, help="Directory containing the submitted run ZIP archives")
    parser.add_argument("--output", type=Path, help="Optional path for a detailed JSON result file")
    args = parser.parse_args()
    result = analyze(args.archive_dir)
    print(json.dumps({key: value for key, value in result.items() if key != "declarations"},
                     indent=2, ensure_ascii=False))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Detailed results written to {args.output}")


if __name__ == "__main__":
    main()
