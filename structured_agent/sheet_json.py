"""sheet_json.py — standalone structured-JSON view of an Excel workbook.

The perception tool for the NEW structured agent: instead of a flat
``coord=value`` string, the agent consumes ONE SHEET AT A TIME as structured
JSON — sheet name, rows with labels, cells with coordinate/value/type/header/
number format, the FORMULA string, and every cross-sheet dependency resolved
(source sheet, cell, value, and the source row's label when available).

Self-contained on purpose: imports only openpyxl + stdlib, no code from the
removed v1 agent. Python 3.9 compatible.

Public API
----------
load_workbook_data(path)          -> internal workbook dict (one openpyxl read)
workbook_manifest(data)           -> [{sheet, visible, dims, counts, ...}]
sheet_to_json(data, name, rows=)  -> the structured sheet view (JSON-safe dict)

CLI
---
python3 sheet_json.py <workbook>                    # REAL DATA of all sheets
python3 sheet_json.py <workbook> <sheet>            # one sheet as JSON
python3 sheet_json.py <workbook> <sheet> --rows 11:40
python3 sheet_json.py <workbook> --manifest         # summary map only
python3 sheet_json.py <workbook> --all -o <dir>     # every sheet to <dir>/

Schema of one sheet (all keys always present, values may be null):
{
  "sheet": "ANLA", "visible": true, "dims": "A1:AS60",
  "counts": {"populated": 352, "formulas": 208, "numbers": 289,
             "text": 60, "errors": 0},
  "merged_ranges": ["A1:C1", ...],
  "defined_names": [           # names USED in this sheet's formulas, resolved
    {"name": "GrdGeb", "scope": null, "target": "'Allgem+Kontrolle'!$E$11",
     "sheet": "Allgem+Kontrolle", "cell": "E11", "value": "ja",
     "label": "Grundgebühr"},  # external names get external_workbook: true,
    ...],                      # constants get just value, rest unresolved: true
  "rows": [
    {"row": 11, "label": "Leitungsnetz",
     "cells": [
       {"cell": "E11", "column": "E", "row": 11, "header": "AfA-Satz",
        "value": 0.025, "type": "number", "number_format": "0.0%",
        "formula": "=1/D11", "computed": true,
        "defined_names_used": [], "cross_sheet_refs": []},
       ...]},
    ...],
  "returned_rows": "1:60", "window": false, "truncated_note": null
}

cross_sheet_refs entries (only refs to OTHER sheets of THIS workbook, plus
references into external workbooks, which cannot be resolved here):
  single cell : {"sheet": "Anla", "cell": "AQ27", "value": 12345.6,
                 "label": "Kalkulatorische Zinsen"}
  range       : {"sheet": "Anla", "range": "F11:F16", "n_cells": 6,
                 "values": [...]}            (values only for small ranges,
                 otherwise {"numeric_sum": ..., "n_numeric": ...})
  external    : {"external_workbook": true, "sheet": "[27]Steinig aktiviert",
                 "cell": "A1"}               (value/label unresolvable)
"""
import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile
import warnings
from bisect import bisect_left
from collections import OrderedDict

import openpyxl
from openpyxl.utils import column_index_from_string, get_column_letter

try:  # array formulas arrive as objects, not strings
    from openpyxl.worksheet.formula import ArrayFormula
except ImportError:  # very old openpyxl
    ArrayFormula = None

MAX_LABEL_LEN = 80          # labels/headers are truncated, never dropped
RANGE_VALUES_LIMIT = 10     # cross-sheet ranges up to this size list all values
_ERROR_RE = re.compile(r"^#(REF!|DIV/0!|VALUE!|NAME\?|N/A|NUM!|NULL!|GETTING_DATA)")

# Sheet!A1, 'nur Wasser'!J21, 'nur Wasser'!A1:B5, [27]Blatt!A1 (external)
_XREF_RE = re.compile(
    r"(?:'(?P<q>[^'!]+)'"                                  # 'quoted name'
    r"|(?P<x>\[\d+\][A-Za-z0-9_.ÄÖÜäöüß]+)"  # [1]External
    r"|(?P<u>[A-Za-zÄÖÜäöüß_][\w.ÄÖÜäöüß]*))"  # Blatt1
    r"!\$?(?P<c1>[A-Z]{1,3})\$?(?P<r1>\d+)"
    r"(?::\$?(?P<c2>[A-Z]{1,3})\$?(?P<r2>\d+))?")

# A formula that references another workbook FILE anywhere in its own text
# — whether the entire formula is nothing but that reference, or the
# reference is one operand combined with local arithmetic. Both shapes are
# equally unprovable from calculate(): the external operand's true value
# can only come from the cell's own cached result, so substituting it back
# in would be circular. Duplicated here (not imported) since this module
# stays openpyxl + stdlib only — keep in sync with
# `dependency_graph._EXTERNAL_RE`/`agent_tools._is_pure_external_link`.
_HAS_EXTERNAL_REF_RE = re.compile(r"\[[^\]]+\]")


def _has_external_ref(formula):
    """True when `formula`'s own text references another workbook file
    anywhere, pure link or mixed with local arithmetic."""
    return bool(formula and _HAS_EXTERNAL_REF_RE.search(formula))


# ---------------------------------------------------------------------------
# loading
# ---------------------------------------------------------------------------
_SOFFICE_CANDIDATES = (
    "soffice",
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    "/usr/bin/soffice",
    "/usr/local/bin/soffice",
)


def _ensure_xlsx(path):
    """openpyxl cannot read legacy .xls; convert via LibreOffice if present."""
    low = path.lower()
    if low.endswith(".xlsx") or low.endswith(".xlsm"):
        return path
    if not low.endswith(".xls"):
        raise ValueError("unsupported file type: %s (need .xlsx/.xlsm/.xls)" % path)
    outdir = os.path.join(tempfile.gettempdir(), "structured_agent_xlsx")
    os.makedirs(outdir, exist_ok=True)
    out = os.path.join(outdir, os.path.splitext(os.path.basename(path))[0] + ".xlsx")
    if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(path):
        return out
    exe = None
    for cand in _SOFFICE_CANDIDATES:
        found = shutil.which(cand) if os.sep not in cand else (cand if os.path.exists(cand) else None)
        if found:
            exe = found
            break
    if exe is None:
        raise ValueError(
            "%s is a legacy .xls file and LibreOffice (soffice) was not found — "
            "convert it to .xlsx first, or install LibreOffice." % path)
    try:
        subprocess.run([exe, "--headless", "--convert-to", "xlsx", "--outdir", outdir, path],
                       check=True, capture_output=True, timeout=180)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
        raise ValueError("LibreOffice conversion of %s failed: %s" % (path, e))
    if not os.path.exists(out):
        raise ValueError("LibreOffice conversion of %s produced no output" % path)
    return out


def _formula_text(raw):
    """The formula string of a formula-load cell value, else None."""
    if isinstance(raw, str) and raw.startswith("="):
        return raw
    if ArrayFormula is not None and isinstance(raw, ArrayFormula):
        t = raw.text
        return t if isinstance(t, str) else None
    return None


def _classify(value):
    """(type, json-safe value) for a CACHED value. None -> ('empty', None)."""
    if value is None:
        return "empty", None
    if isinstance(value, bool):
        return "bool", value
    if isinstance(value, (int, float)):
        return "number", value
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return "date", value.isoformat()
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return "empty", None
        if _ERROR_RE.match(s):
            return "error", s
        return "text", value
    return "text", str(value)


def load_workbook_data(path):
    """Read a workbook once into a plain dict (values + formulas + formats).

    Returns {"path", "workbook", "sheets": {name: {"visible", "dims", "merged",
    "cells": {(row, col): {"value", "type", "formula", "number_format"}}}}}.
    Cells are populated iff they hold a non-empty value OR a formula.
    """
    xlsx = _ensure_xlsx(path)
    with warnings.catch_warnings():
        # openpyxl warns about print areas set to defined names — irrelevant here
        warnings.simplefilter("ignore", UserWarning)
        wb_f = openpyxl.load_workbook(xlsx, data_only=False)
        wb_v = openpyxl.load_workbook(xlsx, data_only=True)
    data = {"path": path, "workbook": os.path.basename(path), "sheets": OrderedDict(),
            "defined_names": _collect_defined_names(wb_f)}
    for ws in wb_f.worksheets:
        wsv = wb_v[ws.title]
        cells = {}
        for row in ws.iter_rows():
            for c in row:
                if c.value is None:
                    continue
                formula = _formula_text(c.value)
                cached = wsv.cell(row=c.row, column=c.column).value
                ctype, val = _classify(cached if formula is not None else c.value)
                if formula is None and ctype == "empty":
                    continue
                nf = c.number_format
                cells[(c.row, c.column)] = {
                    "value": val,
                    "type": ctype,
                    "formula": formula,
                    "number_format": nf if nf and nf != "General" else None,
                }
        # Row visibility is captured here because this is the only place with
        # a live worksheet. Not cosmetic: SUBTOTAL excludes filter-hidden
        # rows (both the 1-11 and 101-111 code families), so recomputing a
        # subtotal without knowing which rows are hidden diverges from Excel
        # by exactly those rows. Outline-grouping-hidden rows carry the same
        # `hidden` flag, since SUBTOTAL doesn't distinguish the cause either.
        data["sheets"][ws.title] = {
            "visible": ws.sheet_state == "visible",
            "dims": ws.calculate_dimension(),
            "merged": sorted(str(r) for r in ws.merged_cells.ranges),
            "hidden_rows": sorted(r for r, dim in ws.row_dimensions.items()
                                  if dim.hidden),
            "auto_filter": (str(ws.auto_filter.ref)
                            if ws.auto_filter is not None and ws.auto_filter.ref
                            else None),
            "cells": cells,
        }
    wb_f.close()
    wb_v.close()
    return data


# ---------------------------------------------------------------------------
# defined names (workbook parameters: GrdGeb, kalk_zins, Kommune, ...)
# ---------------------------------------------------------------------------
_BUILTIN_NAME_RE = re.compile(r"^_xlnm[._]", re.IGNORECASE)
_STRING_LIT_RE = re.compile(r'"[^"]*"')


def _collect_defined_names(wb_f):
    """[{'name', 'scope' (None = workbook-global, else the sheet name),
    'target' (the refers-to string)}] — Excel builtins (_xlnm.Print_Area
    etc.) skipped, nothing resolved yet."""
    out = []

    def add(name, dn, scope):
        if dn is None or dn.value is None or _BUILTIN_NAME_RE.match(name or ""):
            return
        out.append({"name": name, "scope": scope, "target": str(dn.value)})

    for name, dn in wb_f.defined_names.items():
        add(name, dn, None)
    for ws in wb_f.worksheets:
        try:
            items = list(ws.defined_names.items())
        except AttributeError:  # openpyxl < 3.1 has no per-sheet names
            items = []
        for name, dn in items:
            add(name, dn, ws.title)
    return out


def _resolve_defined_name(data, indexes, entry):
    """Resolve one defined name deterministically. Internal single cell ->
    {sheet, cell, value, label}; internal range -> values/numeric_sum;
    external workbook -> flagged; constants -> value; anything else keeps the
    raw target and is marked unresolved (nothing is hidden either way)."""
    resolved = {"name": entry["name"], "scope": entry["scope"],
                "target": entry["target"]}
    t = entry["target"].strip()
    if t.startswith("="):
        t = t[1:].strip()
    m = re.fullmatch(r'"([^"]*)"', t)
    if m:                                   # ="nein"
        resolved["value"] = m.group(1)
        return resolved
    try:                                    # =0.05
        resolved["value"] = float(t) if "." in t else int(t)
        return resolved
    except ValueError:
        pass
    if "[" in t:                            # [3]KK_KL_99!$I$11 — another file
        resolved["external_workbook"] = True
        return resolved
    ref = t.replace("$", "")
    m = re.fullmatch(r"(?:'([^']+)'|([^'!,]+))!(.+)", ref)
    if not m:
        resolved["unresolved"] = True
        return resolved
    sheet_name = _lookup_sheet(data, m.group(1) or m.group(2))
    area = m.group(3)
    if sheet_name is None:
        resolved["unresolved"] = True
        return resolved
    m1 = re.fullmatch(r"([A-Z]{1,3})(\d+)", area)
    if m1:
        resolved.update(_resolve_single(data, indexes, sheet_name,
                                        m1.group(1), int(m1.group(2))))
        return resolved
    m2 = re.fullmatch(r"([A-Z]{1,3})(\d+):([A-Z]{1,3})(\d+)", area)
    if m2:
        resolved.update(_resolve_range(data, sheet_name,
                                       m2.group(1), int(m2.group(2)),
                                       m2.group(3), int(m2.group(4))))
        return resolved
    resolved["sheet"] = sheet_name          # e.g. whole-column B:F, multi-area
    resolved["range"] = area
    resolved["unresolved"] = True
    return resolved


def _name_tables(data):
    """Compiled usage matcher over the workbook's defined names (cached on
    `data`). Longest-first alternation, case-insensitive (Excel semantics)."""
    cached = data.get("_name_tables")
    if cached is not None:
        return cached
    by_lower = {}
    for e in data.get("defined_names", []):
        slot = by_lower.setdefault(e["name"].lower(), {"global": None, "by_sheet": {}})
        if e["scope"] is None:
            slot["global"] = e
        else:
            slot["by_sheet"][e["scope"]] = e
    regex = None
    if by_lower:
        alts = sorted((re.escape(n) for n in by_lower), key=len, reverse=True)
        # not part of a longer word/ref: no preceding !/'/[ (sheet or external
        # refs), no following ( (function call) or ! (sheet name)
        regex = re.compile(r"(?<![\w!'\[])(%s)(?![\w(!])" % "|".join(alts),
                           re.IGNORECASE | re.UNICODE)
    tables = {"regex": regex, "by_lower": by_lower}
    data["_name_tables"] = tables
    return tables


def _names_in_formula(formula, tables, sheet_name):
    """Canonical defined names a formula actually uses. String literals are
    blanked first, so ="GrdGeb" never counts as a use of the name GrdGeb."""
    if tables["regex"] is None:
        return []
    found = []
    for m in tables["regex"].finditer(_STRING_LIT_RE.sub('""', formula)):
        slot = tables["by_lower"].get(m.group(1).lower())
        if slot is None:
            continue
        entry = slot["by_sheet"].get(sheet_name) or slot["global"]
        if entry is not None and entry["name"] not in found:
            found.append(entry["name"])
    return found


# ---------------------------------------------------------------------------
# labels & headers (pure structure — nearest text, no vocabulary)
# ---------------------------------------------------------------------------
def _truncate(s):
    s = " ".join(str(s).split())
    return s[:MAX_LABEL_LEN] if len(s) > MAX_LABEL_LEN else s


def _text_index(sheet):
    """{'rows': {row: sorted [cols with text]}, 'cols': {col: sorted [rows with text]}}"""
    rows, cols = {}, {}
    for (r, c), cell in sheet["cells"].items():
        if cell["type"] == "text":
            rows.setdefault(r, []).append(c)
            cols.setdefault(c, []).append(r)
    for v in rows.values():
        v.sort()
    for v in cols.values():
        v.sort()
    return {"rows": rows, "cols": cols}


def _row_label(sheet, idx, row):
    """The row's label: its leftmost text cell (labels precede the values
    they name)."""
    cols = idx["rows"].get(row)
    if not cols:
        return None
    return _truncate(sheet["cells"][(row, cols[0])]["value"])


def _row_label_parts(sheet, idx, row):
    """All of the row's text cells, in column order — e.g. ["IV.",
    "Kalkulatorischer Zins"] when the leftmost text cell is a bare outline
    enumerator and the real descriptive label sits further right. Makes no
    selection of "the" title (a semantic judgment left to the agent) —
    just exposes every text cell, the same way row['cells'] exposes every
    cell without picking a "main" one."""
    cols = idx["rows"].get(row)
    if not cols:
        return []
    return [_truncate(sheet["cells"][(row, c)]["value"]) for c in cols]


def _nearest_left_text(sheet, idx, row, col):
    """Nearest text cell LEFT of (row, col) — per-cell label on a source sheet."""
    cols = idx["rows"].get(row)
    if not cols:
        return None
    i = bisect_left(cols, col)
    if i == 0:
        return None
    return _truncate(sheet["cells"][(row, cols[i - 1])]["value"])


def _header_above(sheet, idx, row, col):
    """Nearest text cell ABOVE (row, col) in the same column — the column header."""
    rows = idx["cols"].get(col)
    if not rows:
        return None
    i = bisect_left(rows, row)
    if i == 0:
        return None
    return _truncate(sheet["cells"][(rows[i - 1], col)]["value"])


# ---------------------------------------------------------------------------
# cross-sheet dependency resolution
# ---------------------------------------------------------------------------
def _lookup_sheet(data, name):
    """Resolve a referenced sheet name to the real key. Sheet names can carry
    trailing spaces (for example, 'VER ') — exact match first, then a
    whitespace-normalized fallback. Returns None when unknown."""
    if name in data["sheets"]:
        return name
    stripped = name.strip()
    for sn in data["sheets"]:
        if sn.strip() == stripped:
            return sn
    return None


def _resolve_single(data, indexes, sheet_name, col_letter, row_num):
    sheet = data["sheets"][sheet_name]
    col = column_index_from_string(col_letter)
    cell = sheet["cells"].get((row_num, col))
    idx = indexes.setdefault(sheet_name, _text_index(sheet))
    label = _nearest_left_text(sheet, idx, row_num, col)
    if label is None:
        label = _header_above(sheet, idx, row_num, col)
    return {
        "sheet": sheet_name,
        "cell": "%s%d" % (col_letter, row_num),
        "value": cell["value"] if cell else None,
        "label": label,
    }


def _resolve_range(data, sheet_name, c1, r1, c2, r2):
    sheet = data["sheets"][sheet_name]
    col_a, col_b = column_index_from_string(c1), column_index_from_string(c2)
    lo_c, hi_c = min(col_a, col_b), max(col_a, col_b)
    lo_r, hi_r = min(r1, r2), max(r1, r2)
    n = (hi_c - lo_c + 1) * (hi_r - lo_r + 1)
    ref = {"sheet": sheet_name,
           "range": "%s%d:%s%d" % (get_column_letter(lo_c), lo_r, get_column_letter(hi_c), hi_r),
           "n_cells": n}
    values = []
    numeric_sum, n_numeric = 0.0, 0
    for r in range(lo_r, hi_r + 1):
        for c in range(lo_c, hi_c + 1):
            cell = sheet["cells"].get((r, c))
            v = cell["value"] if cell else None
            values.append(v)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                numeric_sum += v
                n_numeric += 1
    if n <= RANGE_VALUES_LIMIT:
        ref["values"] = values
    else:
        ref["numeric_sum"] = round(numeric_sum, 6)
        ref["n_numeric"] = n_numeric
    return ref


def _cross_refs(data, indexes, own_sheet, formula):
    """Every reference in `formula` that leaves `own_sheet`, resolved."""
    refs, seen = [], set()
    for m in _XREF_RE.finditer(formula):
        target = m.group("q") or m.group("x") or m.group("u") or ""
        if not target.strip():
            continue
        external = target.startswith("[")
        if not external:
            target = _lookup_sheet(data, target)
            if target is None or target == own_sheet:
                continue
        key = (target, m.group("c1"), m.group("r1"), m.group("c2"), m.group("r2"))
        if key in seen:
            continue
        seen.add(key)
        if external:
            ref = {"external_workbook": True, "sheet": target,
                   "cell": "%s%s" % (m.group("c1"), m.group("r1"))}
            if m.group("c2"):
                ref["cell"] = "%s%s:%s%s" % (m.group("c1"), m.group("r1"),
                                             m.group("c2"), m.group("r2"))
            refs.append(ref)
        elif m.group("c2"):
            refs.append(_resolve_range(data, target,
                                       m.group("c1"), int(m.group("r1")),
                                       m.group("c2"), int(m.group("r2"))))
        else:
            refs.append(_resolve_single(data, indexes, target,
                                        m.group("c1"), int(m.group("r1"))))
    return refs


# ---------------------------------------------------------------------------
# the two public views
# ---------------------------------------------------------------------------
def _sheet_counts(sheet):
    counts = {"populated": 0, "formulas": 0, "numbers": 0, "text": 0, "errors": 0}
    for cell in sheet["cells"].values():
        counts["populated"] += 1
        if cell["formula"] is not None:
            counts["formulas"] += 1
        if cell["type"] == "number":
            counts["numbers"] += 1
        elif cell["type"] == "text":
            counts["text"] += 1
        elif cell["type"] == "error":
            counts["errors"] += 1
    return counts


# =SameCol{row-1} plus/minus a numeric literal — a self-referential,
# single-column, no-other-input formula shape. Deliberately narrow: this
# catches auto-incrementing counter/index columns (e.g. a "Zeilenindex"
# used to drive INDEX/MATCH lookups elsewhere) WITHOUT any vocabulary or
# header-text matching — only formula shape and the resulting value
# sequence. A broader "referenced only as a lookup argument, never summed"
# detector is a documented follow-up, not implemented here.
_SAME_COL_STEP_RE = re.compile(
    r"^\$?(?P<col>[A-Z]{1,3})\$?(?P<row>\d+)\s*(?P<op>[+-])\s*"
    r"(?P<amount>\d+(?:[.,]\d+)?)$")


_R1C1_CELL_RE = re.compile(
    r"(?P<sheet>(?:'[^'!]{1,60}'|[A-Za-z_][\w.]{0,40})!)?"
    r"(?P<abscol>\$)?(?P<col>[A-Z]{1,3})(?P<absrow>\$)?(?P<row>[1-9][0-9]{0,6})\b")


def _r1c1(formula, row):
    """A formula rewritten with ROW references relative to its own row, so the
    SAME computation written in two places collapses to one string:

        D60: '=+D56/$D$24'  (row 60) -> '=+D[-4]/$D$24'
        D79: '=+D75/$D$24'  (row 79) -> '=+D[-4]/$D$24'

    Absolute rows ($D$24) stay absolute — they are usually a shared anchor
    (a common denominator), not part of the repeating shape."""
    def repl(match):
        if match.group("absrow"):
            return match.group(0)               # $-anchored: keep as-is
        offset = int(match.group("row")) - row
        return "%s%s%s[%+d]" % (match.group("sheet") or "",
                                match.group("abscol") or "",
                                match.group("col"), offset)
    return _R1C1_CELL_RE.sub(repl, formula or "")


# Does a formula-signature GROUP's shared shape embed a bare numeric
# constant (a hardcoded rate/factor, e.g. "H=RC[-1]*0.05") rather than
# deriving purely from other cells? Computed on the signature string —
# every genuine cell reference in it is either "COL[+n]" (relative offset)
# or a $-anchored absolute ref; stripping both leaves only bare numbers
# actually typed into the formula, no semantic judgment about correctness.
_BRACKET_OFFSET_RE = re.compile(r"[A-Z]{1,3}\[[+-]?\d+\]")
_ABS_REF_RE = re.compile(
    r"(?:(?:'[^'!]{1,60}'|[A-Za-z_][\w.]{0,40})!)?\$?[A-Z]{1,3}\$\d+")
_LITERAL_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_.])\d+\.?\d*(?![A-Za-z0-9_])")


def _has_literal_constant(signature):
    """True if `signature` contains a bare numeric literal once every cell
    reference is stripped out. Only marks a group as "worth a closer
    semantic look," never a correctness judgment."""
    text = signature.split("=", 1)[1] if "=" in signature else signature
    text = _BRACKET_OFFSET_RE.sub(" ", text)
    text = _ABS_REF_RE.sub(" ", text)
    return bool(_LITERAL_NUMBER_RE.search(text))


def _pick_best_striped_signature(signatures, min_gap):
    """Among candidate {signature: [sorted int positions]}, the best real
    parallel-block family, or None. Two filters keep this from firing on
    ordinary spreadsheet texture: `min_gap` (a filled-down column isn't a
    real variant) and even spacing (real blocks repeat at a near-constant
    pitch). Among qualifying candidates, prefers more repeats, then the
    richer signature."""
    best = None
    for signature, occurrences in signatures.items():
        if len(occurrences) < 3:
            continue
        gaps = [b - a for a, b in zip(occurrences, occurrences[1:])]
        if min(gaps) < min_gap:
            continue
        if max(gaps) - min(gaps) > max(2, min(gaps) // 4):
            continue                   # too irregular to be parallel blocks
        score = (len(occurrences), signature.count("="))
        if best is None or score > best[0]:
            best = (score, occurrences)
    return best


def _align_block_start(headings, anchors, stride):
    """Where a block series actually starts. An anchor sits somewhere inside
    its block, so tiling from it would straddle the real boundary. Prefers
    a heading position that itself repeats at the block stride (a
    vocabulary-free section boundary); falls back to the first anchor when
    nothing qualifies."""
    aligned = [p for p in headings
              if any(p < anchor and anchor - p < stride for anchor in anchors)]
    phase = [p for p in aligned
            if all((other - p) % stride == 0 or other == p
                   for other in aligned if abs(other - p) >= stride)]
    first = min(phase) if phase else anchors[0]
    while first + stride <= anchors[0]:
        first += stride                # keep the first block aligned to anchor 1
    return first


def _detect_row_blocks(sheet):
    """Split a sheet into PARALLEL BLOCKS — the same calculation repeated for
    several mutually exclusive variants (e.g. a fee redone at several
    percentages). Purely structural detection, no vocabulary: a row's
    signature is its R1C1-relative formulas, so a signature occurring >=3
    times at a consistent stride gives candidate block anchors. Blocks
    matter because comparing a value across them is a category error, and
    each is real audit work a single check cannot cover.

    Block IDs are "r1", "r2", ... (namespaced against `_detect_column_
    blocks`'s "c1", "c2", ...). Returns [] when the sheet has no repeating
    structure (the common case).
    """
    MIN_STRIDE = 5
    signatures = {}
    for row_number, cells in _iter_rows_with_formulas(sheet):
        parts = []
        for column, cell in sorted(cells.items()):
            formula = cell.get("formula")
            if formula:
                parts.append("%s=%s" % (column, _r1c1(formula, row_number)))
        if len(parts) >= 1:
            signatures.setdefault("|".join(parts), []).append(row_number)

    best = _pick_best_striped_signature(signatures, MIN_STRIDE)
    if best is None:
        return []
    anchors = best[1]
    gaps = [b - a for a, b in zip(anchors, anchors[1:])]

    populated = _populated_rows(sheet)
    if not populated:
        return []
    stride = min(gaps)

    # Where does a block start? Prefer heading rows — a row whose only
    # populated cell is text with no formula. Vocabulary-free; falls back
    # to the anchor when a sheet has no such headings.
    headings = []
    for row, cells in _iter_rows_with_formulas(sheet):
        populated_cells = [cell for cell in cells.values()
                           if cell.get("value") is not None or cell.get("formula")]
        if len(populated_cells) != 1:
            continue
        only = populated_cells[0]
        if only.get("formula") or not isinstance(only.get("value"), str):
            continue
        headings.append(row)
    first_row = _align_block_start(headings, anchors, stride)

    blocks = []
    for index, anchor in enumerate(anchors):
        start = first_row + index * stride
        end = min(start + stride - 1, populated[-1])
        blocks.append({"block": "r%d" % (index + 1), "first_row": start,
                       "last_row": end, "anchor_row": anchor})
    return blocks


def _c1r1(formula, col):
    """A formula rewritten with COLUMN references relative to its own
    column — the column-axis mirror of `_r1c1` above. Absolute columns
    ($D24) stay absolute — usually a shared anchor column (e.g. a fixed
    rate column), not part of the repeating shape."""
    def repl(match):
        if match.group("abscol"):
            return match.group(0)               # $-anchored: keep as-is
        offset = column_index_from_string(match.group("col")) - col
        return "%s[%+d]%s%s" % (match.group("sheet") or "", offset,
                                match.group("absrow") or "",
                                match.group("row"))
    return _R1C1_CELL_RE.sub(repl, formula or "")


def _iter_cols_with_formulas(sheet):
    """[(col_index, {row_number: cell})] — the column-axis mirror of
    `_iter_rows_with_formulas` (same "every populated cell, not just
    formulas" scope despite the name, kept for symmetry with its row
    counterpart)."""
    grouped = {}
    for (row, col), cell in sheet["cells"].items():
        grouped.setdefault(col, {})[row] = cell
    return sorted(grouped.items())


def _populated_cols(sheet):
    return sorted({col for _, col in sheet["cells"]})


def _detect_column_blocks(sheet):
    """Split a sheet into PARALLEL BLOCKS that repeat across columns instead
    of rows — e.g. the same AfA/RBW calculation redone in columns H/I/J for
    three years. The column-axis mirror of `_detect_row_blocks`. A column's
    signature is its formulas rewritten via `_c1r1` relative to that
    column.

    Deliberately no minimum-gap floor between occurrences (unlike the row
    detector's MIN_STRIDE=5): real column-variants plausibly sit at stride
    1 (adjacent year columns). `MIN_SIGNATURE_ROWS` instead requires a
    candidate column's signature to span several formula rows, which is
    what keeps a thin coincidental match or a horizontal fill-across
    accumulator from registering as a spurious block family.

    Block IDs are "c1", "c2", ... (namespaced against `_detect_row_blocks`'s
    "r1", "r2", ...). Returns [] when the sheet has no repeating column
    structure.
    """
    MIN_SIGNATURE_ROWS = 5
    signatures = {}
    for col_index, cells in _iter_cols_with_formulas(sheet):
        parts = []
        for row, cell in sorted(cells.items()):
            formula = cell.get("formula")
            if formula:
                parts.append("%d=%s" % (row, _c1r1(formula, col_index)))
        if len(parts) >= MIN_SIGNATURE_ROWS:
            signatures.setdefault("|".join(parts), []).append(col_index)

    best = _pick_best_striped_signature(signatures, 1)
    if best is None:
        return []
    anchors = best[1]
    gaps = [b - a for a, b in zip(anchors, anchors[1:])]

    populated = _populated_cols(sheet)
    if not populated:
        return []
    stride = min(gaps)

    # Where does a block start? Prefer heading columns — a column whose
    # only populated cell is text with no formula. Falls back to the
    # anchor when a sheet has no such heading columns.
    headings = []
    for col_index, cells in _iter_cols_with_formulas(sheet):
        populated_cells = [cell for cell in cells.values()
                           if cell.get("value") is not None or cell.get("formula")]
        if len(populated_cells) != 1:
            continue
        only = populated_cells[0]
        if only.get("formula") or not isinstance(only.get("value"), str):
            continue
        headings.append(col_index)
    first_col = _align_block_start(headings, anchors, stride)

    blocks = []
    for index, anchor in enumerate(anchors):
        start = first_col + index * stride
        end = min(start + stride - 1, populated[-1])
        blocks.append({
            "block": "c%d" % (index + 1),
            "first_column": get_column_letter(start),
            "last_column": get_column_letter(end),
            "anchor_column": get_column_letter(anchor),
        })
    return blocks


def _normalize_label(label):
    """Coarse normalization for row-label clustering: lowercase, collapsed
    whitespace, digits/punctuation stripped."""
    if not isinstance(label, str):
        return None
    text = re.sub(r"[0-9]+", " ", label.lower())
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    text = " ".join(text.split())
    return text or None


def _label_clusters(sheet, idx, addresses):
    """Partition `addresses` (cells of one flagged signature group) by their
    own row's label, normalized. Exact match after normalization, never a
    semantic judgment — a signal, not a verdict. Returns
    {normalized_label_or_None: [addresses]}, sorted by descending
    membership."""
    clusters = {}
    for address in addresses:
        row = int(re.match(r"[A-Z]+([0-9]+)$", address).group(1))
        label = _normalize_label(_row_label(sheet, idx, row))
        clusters.setdefault(label, []).append(address)
    return dict(sorted(clusters.items(),
                       key=lambda kv: (-len(kv[1]), kv[0] or "")))


def _formula_signature_groups(sheet, idx=None):
    """Group every formula cell of the sheet by its R1C1-relative signature,
    with none of `_detect_row_blocks`'s repeat-count/stride filters — a
    finer-grained fact underneath it, including singleton groups, so
    describe_table/residue can name what has been accounted for and what
    has not. Returns groups sorted by descending cell count, each carrying
    its full cell-address membership; callers forwarding this to the model
    should send a compact summary, not `cells`."""
    groups = {}
    for row_number, cells in _iter_rows_with_formulas(sheet):
        for column, cell in sorted(cells.items()):
            formula = cell.get("formula")
            if not formula:
                continue
            key = "%s=%s" % (column, _r1c1(formula, row_number))
            groups.setdefault(key, []).append("%s%d" % (column, row_number))
    ordered = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    out = []
    for index, (signature, addresses) in enumerate(ordered, start=1):
        flagged = _has_literal_constant(signature)
        entry = {
            "signature_id": "g%d" % index,
            "signature": signature,
            "cell_count": len(addresses),
            "sample_cell": addresses[0],
            "cells": addresses,
            "has_literal_constant": flagged,
        }
        # Label clustering is computed only for flagged groups so total
        # cost stays bounded by flagged-group count, not sheet width. `idx`
        # is optional for backward compatibility with older callers.
        if flagged and idx is not None:
            clusters = _label_clusters(sheet, idx, addresses)
            entry["label_clusters"] = [
                {"label": label, "cell_count": len(cells), "sample_cell": cells[0]}
                for label, cells in clusters.items()]
            entry["label_cluster_count"] = len(clusters)
        out.append(entry)
    return out


def _populated_rows(sheet):
    return sorted({row for row, _ in sheet["cells"]})


def _iter_rows_with_formulas(sheet):
    """[(row_number, {column_letter: cell})] — cells are keyed (row, col)."""
    grouped = {}
    for (row, col), cell in sheet["cells"].items():
        grouped.setdefault(row, {})[get_column_letter(col)] = cell
    return sorted(grouped.items())


def _classify_column_roles(sheet):
    """{column_letter: "sequence_index"} for columns that are purely a
    self-referential incrementing/decrementing counter within their own
    column — every formula cell references only another cell of the same
    column plus/minus a numeric constant, and the arithmetic actually
    holds cell by cell along the formula's own reference chain. Also tags
    legitimate axis columns (a year column) with the same shape, which is
    fine for this detector's actual use — refusing a monetary compare_to
    target. Absence of a tag is not a claim the column IS business data,
    only that no evidence was found either way — conservative by design, a
    false positive would wrongly block a legitimate hypothesis."""
    by_col = {}
    for (r, c), cell in sheet["cells"].items():
        by_col.setdefault(c, {})[r] = cell
    roles = {}
    for c, rows in by_col.items():
        formula_rows = [r for r, cell in rows.items() if cell["formula"]]
        if len(formula_rows) < 3:      # too little evidence either way
            continue
        col_letter = get_column_letter(c)
        shape_matches = True
        arithmetic_holds = True
        for r in formula_rows:
            cell = rows[r]
            formula = cell["formula"]
            if not (isinstance(formula, str) and formula.startswith("=")):
                shape_matches = False
                break
            m = _SAME_COL_STEP_RE.match(formula[1:].strip())
            if not m or m.group("col").upper() != col_letter:
                shape_matches = False
                break
            ref_row = int(m.group("row"))
            ref_cell = rows.get(ref_row)
            own_value, ref_value = cell["value"], (ref_cell or {}).get("value")
            if (isinstance(own_value, (int, float)) and not isinstance(own_value, bool)
                    and isinstance(ref_value, (int, float)) and not isinstance(ref_value, bool)):
                amount = float(m.group("amount").replace(",", "."))
                expected = ref_value + amount if m.group("op") == "+" else ref_value - amount
                if round(own_value - expected, 6) != 0:
                    arithmetic_holds = False
        if not shape_matches or not arithmetic_holds:
            continue
        roles[col_letter] = "sequence_index"
    return roles


def workbook_manifest(data):
    """The agent's map of the workbook: one entry per sheet, no cell data."""
    out = []
    for name, sheet in data["sheets"].items():
        counts = _sheet_counts(sheet)
        has_xrefs = any(
            cell["formula"] is not None and "!" in cell["formula"]
            for cell in sheet["cells"].values())
        out.append({
            "sheet": name,
            "visible": sheet["visible"],
            "dims": sheet["dims"],
            "counts": counts,
            "has_cross_sheet_refs": has_xrefs,
            "hidden_row_count": len(sheet.get("hidden_rows") or []),
            "auto_filter": sheet.get("auto_filter"),
        })
    return out


def _parse_rows(spec):
    """'11:40' | '11' | '11:16,21:25' -> sorted list of row numbers, or None."""
    if spec is None:
        return None
    rows = set()
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            a, b = part.split(":", 1)
            rows.update(range(int(a), int(b) + 1))
        else:
            rows.add(int(part))
    return sorted(rows) if rows else None


def sheet_to_json(data, sheet_name, rows=None):
    """The structured view of ONE sheet (JSON-safe dict). `rows` optionally
    windows the output ('11:40'); counts always describe the WHOLE sheet."""
    if sheet_name not in data["sheets"]:
        raise KeyError("no sheet named %r — available: %s"
                       % (sheet_name, list(data["sheets"])))
    sheet = data["sheets"][sheet_name]
    indexes = {sheet_name: _text_index(sheet)}
    idx = indexes[sheet_name]
    tables = _name_tables(data)
    wanted = _parse_rows(rows)

    # defined-name usage is a WHOLE-sheet property (like counts), computed
    # before any row windowing
    names_by_coord, used_names = {}, []
    for (r, c), cell in sheet["cells"].items():
        if cell["formula"] is None:
            continue
        names = _names_in_formula(cell["formula"], tables, sheet_name)
        if names:
            names_by_coord[(r, c)] = names
            for n in names:
                if n not in used_names:
                    used_names.append(n)

    by_row = {}
    for (r, c) in sheet["cells"]:
        by_row.setdefault(r, []).append(c)
    all_rows = sorted(by_row)
    if wanted is not None:
        wanted_set = set(wanted)
        out_rows = [r for r in all_rows if r in wanted_set]
    else:
        out_rows = all_rows

    rows_json = []
    for r in out_rows:
        cells_json = []
        for c in sorted(by_row[r]):
            cell = sheet["cells"][(r, c)]
            col_letter = get_column_letter(c)
            entry = {
                "cell": "%s%d" % (col_letter, r),
                "column": col_letter,
                "row": r,
                "header": _header_above(sheet, idx, r, c),
                "value": cell["value"],
                "type": cell["type"],
                "number_format": cell["number_format"],
                "formula": cell["formula"],
                "computed": cell["formula"] is not None,
                "defined_names_used": names_by_coord.get((r, c), []),
                "cross_sheet_refs": (
                    _cross_refs(data, indexes, sheet_name, cell["formula"])
                    if cell["formula"] is not None and "!" in cell["formula"] else []),
            }
            # Surfaced only when true (lean-payload convention): this
            # cell's formula references another workbook file, so it can
            # never be independently recomputed from inside this workbook.
            if _has_external_ref(cell["formula"]):
                entry["external_ref"] = True
            cells_json.append(entry)
        label_parts = _row_label_parts(sheet, idx, r)
        row_entry = {"row": r, "label": _row_label(sheet, idx, r),
                    "cells": cells_json}
        # Lean-payload convention: only carried when it says more than the
        # single `label` already does.
        if len(label_parts) > 1:
            row_entry["label_parts"] = label_parts
        rows_json.append(row_entry)

    name_entries = []
    for n in used_names:
        slot = tables["by_lower"][n.lower()]
        entry = slot["by_sheet"].get(sheet_name) or slot["global"]
        name_entries.append(_resolve_defined_name(data, indexes, entry))

    # targeted_by: the reverse view of defined_names — names whose resolved
    # target points into THIS sheet, regardless of which sheet's formulas
    # use the name. defined_names answers "what named values do my
    # formulas reference"; targeted_by answers "what named ranges point at
    # me," which a model opening the target sheet directly cannot get from
    # defined_names alone.
    targeted_by = []
    seen_targeted = set()
    for entry in data.get("defined_names", []):
        resolved = _resolve_defined_name(data, indexes, entry)
        if resolved.get("sheet") != sheet_name:
            continue
        key = (resolved["name"], resolved["scope"])
        if key in seen_targeted:
            continue
        seen_targeted.add(key)
        targeted_by.append(resolved)

    returned = ("%d:%d" % (out_rows[0], out_rows[-1])) if out_rows else ""
    return {
        "sheet": sheet_name,
        "visible": sheet["visible"],
        "dims": sheet["dims"],
        "counts": _sheet_counts(sheet),
        "merged_ranges": sheet["merged"],
        # Rows Excel's SUBTOTAL will skip. Not decoration — see load_workbook_data.
        "hidden_rows": sheet.get("hidden_rows") or [],
        "auto_filter": sheet.get("auto_filter"),
        "defined_names": name_entries,
        "targeted_by": targeted_by,
        "column_roles": _classify_column_roles(sheet),
        "row_blocks": _detect_row_blocks(sheet),
        "column_blocks": _detect_column_blocks(sheet),
        "signature_groups": _formula_signature_groups(sheet, idx),
        "rows": rows_json,
        "returned_rows": returned,
        "window": wanted is not None,
        "truncated_note": (
            "window: %d of %d populated rows returned" % (len(out_rows), len(all_rows))
            if wanted is not None else None),
    }


def workbook_to_json(data):
    """The REAL DATA of the whole workbook: every sheet's structured view,
    sheet by sheet (the same objects sheet_to_json returns), plus the
    workbook-wide defined-names table (names actually used in formulas,
    resolved; `defined_names_total` counts ALL names incl. unused legacy)."""
    sheets = [sheet_to_json(data, name) for name in data["sheets"]]
    seen, names = set(), []
    for view in sheets:
        for entry in view["defined_names"]:
            key = (entry["name"], entry["scope"])
            if key not in seen:
                seen.add(key)
                names.append(entry)
    return {
        "workbook": data["workbook"],
        "defined_names": names,
        "defined_names_total": len(data.get("defined_names", [])),
        "sheets": sheets,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("workbook", help="path to .xlsx/.xlsm/.xls")
    ap.add_argument("sheet", nargs="?",
                    help="sheet name (omit to dump every sheet's data)")
    ap.add_argument("--rows", help="row window, e.g. 11:40 or 11:16,21:25")
    ap.add_argument("--manifest", action="store_true",
                    help="print only the per-sheet summary map, no cell data")
    ap.add_argument("--all", action="store_true", help="dump every sheet to files")
    ap.add_argument("-o", "--outdir", help="output directory for --all")
    args = ap.parse_args(argv)

    data = load_workbook_data(args.workbook)
    if args.all:
        outdir = args.outdir or "."
        os.makedirs(outdir, exist_ok=True)
        manifest = workbook_manifest(data)
        mpath = os.path.join(outdir, "manifest.json")
        with open(mpath, "w") as fh:
            json.dump(manifest, fh, indent=2, ensure_ascii=False)
        print("wrote %s" % mpath)
        for entry in manifest:
            name = entry["sheet"]
            safe = re.sub(r"[^\w.-]+", "_", name)
            spath = os.path.join(outdir, "sheet_%s.json" % safe)
            with open(spath, "w") as fh:
                json.dump(sheet_to_json(data, name), fh, indent=2, ensure_ascii=False)
            print("wrote %s (%d populated cells)" % (spath, entry["counts"]["populated"]))
        return
    if args.sheet:
        print(json.dumps(sheet_to_json(data, args.sheet, rows=args.rows),
                         indent=2, ensure_ascii=False))
    elif args.manifest:
        print(json.dumps(workbook_manifest(data), indent=2, ensure_ascii=False))
    else:
        print(json.dumps(workbook_to_json(data), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
