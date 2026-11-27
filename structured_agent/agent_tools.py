"""Typed deterministic tools for the table-walk orchestrator. The agent understands and hypothesizes; these tools perceive and calculate."""
from __future__ import annotations

import ast
import os
import re
from typing import Any, Optional

from structured_agent import dependency_graph, error_types, sheet_json

TOLERANCE = 0.1                  # absolute match tolerance: |difference| <= 0.10
MAX_OPEN_ROWS = 120              # rows returned per open_table/inspect call
MAX_FORMULA_CELLS = 80          # Maximum formulas returned per inspection.
MAX_RECORDED_INPUTS = 40
MAX_BLANK_REFS = 400             # Maximum blank references returned per sheet.

# Appended to errors caused by missing or malformed required arguments.
_ARGUMENT_SHAPE_RETRY_HINT = (
    " Das ist ein reiner Formatfehler des Aufrufs (fehlendes oder "
    "ungültiges Pflichtfeld) — kein inhaltliches Problem.")
MAX_FIND_CELLS = 200             # matches returned per find_cells call
MAX_CONSUMER_EXAMPLES = 10       # example refs shown per consuming sheet
_PROFILE_HINT_THRESHOLD = 15     # signature_group_count above which
                                  # profile_table nudges toward describe_table
                                  # (tunable UX knob, not a gate)

# Shared validation message for invalid `rows` windows.
_ROWS_LOOKS_LIKE_CELLS_RE = re.compile(
    r"\s*[A-Za-z]{1,3}\d+(?:\s*[,:]\s*[A-Za-z]{1,3}\d+)*\s*")


def _INVALID_ROWS_MESSAGE(rows):
    base = "rows z.B. als '1:60' oder '10,12,20:30' angeben."
    if _ROWS_LOOKS_LIKE_CELLS_RE.fullmatch(str(rows)):
        base += (" Sieht nach Spalten-Zellbezügen aus (z.B. 'C67') — rows "
                  "braucht reine Zeilennummern, keine Zellen mit "
                  "Spaltenbuchstaben.")
    return base

# Explains how a rejected structural-column check can be recorded as abstention.
_STRUCTURAL_ABSTENTION_HINT = (
    " Dieser (abgelehnte) calculate()-Versuch zählt bereits als Test "
    "dieser Zelle — Du kannst sie direkt per record_abstention (mit "
    "Begründung) als strukturell/unprüfbar festhalten, ohne erneut hier "
    "anzusetzen.")

# The calculator language: plain arithmetic + these functions. German and
# English Excel names are aliases of the same deterministic implementation.
_FUNC_ALIASES = {
    "SUM": "SUM", "SUMME": "SUM",
    "AVERAGE": "AVG", "MITTELWERT": "AVG",
    "MIN": "MIN", "MAX": "MAX",
    "ROUND": "ROUND", "RUNDEN": "ROUND",
    "ABS": "ABS",
    # The TRUNCATION family. Excel distinguishes these and so must we: the
    # workbooks CUT OFF at 2 decimals (TRUNC(x,2) -> 2,37) where the agent
    "TRUNC": "TRUNC", "KÜRZEN": "TRUNC",
    "ROUNDDOWN": "TRUNC", "ABRUNDEN": "TRUNC",
    "ROUNDUP": "ROUNDUP", "AUFRUNDEN": "ROUNDUP",
    "INT": "INT", "GANZZAHL": "INT",
    # SUBTOTAL is the characteristic aggregation of large municipal sheets and
    # it is NOT a synonym for SUM. Two exclusions, both mandatory:
    "SUBTOTAL": "SUBTOTAL", "TEILERGEBNIS": "SUBTOTAL",
    # Conditional aggregation (SUMIF/SUMIFS).
    "SUMIF": "SUMIF", "SUMMEWENN": "SUMIF",
    "SUMIFS": "SUMIFS", "SUMMEWENNS": "SUMIFS",
    # Conditional logic. IF/WENN branches LAZILY (the untaken branch is never
    # evaluated, matching Excel's own short-circuit behaviour — see
    "IF": "IF", "WENN": "IF",
    "AND": "AND", "UND": "AND",
    "OR": "OR", "ODER": "OR",
    "NOT": "NOT", "NICHT": "NOT",
}
# The two synthetic wrapper names _transliterate() emits for cell/range
# references — never real Excel functions, so kept out of _FUNC_ALIASES and
_CELL_WRAPPER = "CELL"
_RANGE_WRAPPER = "RANGE"
# Cell references, optionally sheet-qualified: E9 / Anla!L34 / 'GBK_1+2'!E46
# ('quotes' required for sheet names with spaces or special characters).
_SHEET_PART = r"(?:(?:'(?P<qsheet>[^'!]{1,60})'|(?P<sheet>[A-Za-zÄÖÜäöüß_][\w.ÄÖÜäöüß]{0,40}))!)?"
_CELL_RE = re.compile(_SHEET_PART + r"\$?(?P<col>[A-Z]{1,3})\$?(?P<row>[1-9][0-9]{0,6})\b")
# A range's second bound MAY repeat the same sheet qualifier the model just
# wrote on the first bound (e.g. 'GBK 2026'!D54:'GBK 2026'!D63) — the natural
_RANGE_SECOND_QUALIFIER = r"(?:(?:'(?P=qsheet)'|(?P=sheet))!)?"
_RANGE_RE = re.compile(
    "^" + _SHEET_PART
    + r"\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6}):" + _RANGE_SECOND_QUALIFIER
    + r"\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6})$")
# Same body as _RANGE_RE, without the ^/$ anchors — used by _transliterate()
# to find a range starting AT a given scan position, not to fullmatch a
_RANGE_RE_SCAN = re.compile(
    _SHEET_PART
    + r"\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6}):" + _RANGE_SECOND_QUALIFIER
    + r"\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6})")

# Excel's postfix `%` operator — a numeric literal immediately followed by %.
_PERCENT_LITERAL_RE = re.compile(r"(\d+(?:\.\d+)?)%")


class _CalcError(Exception):
    """Carries a typed calculator error to the public result."""
    def __init__(self, payload: dict):
        super().__init__(payload.get("error", "calc_error"))
        self.payload = payload


# A WHOLE-COLUMN reference: E:E, $E:$E, 'GBK 1'!E:E. Deliberately requires the
# two column letters to be followed by no digit, so a normal range (E9:E18)
_WHOLE_COL_RE = re.compile(
    _SHEET_PART + r"\$?(?P<c1>[A-Z]{1,3})\$?:\$?(?P<c2>[A-Z]{1,3})\$?(?![0-9])")

# A formula is a PURE external-workbook reference when, once the leading
# "=" and any leading unary sign are stripped, the ENTIRE remainder is
_EXTERNAL_LINK_ONLY_RE = re.compile(
    r"^[+\-]?\s*"
    r"(?:'[^']*\[[^\]]+\][^']*'|\[[^\]]+\][\w.]*)"
    r"!\$?[A-Za-z]{1,3}\$?[1-9][0-9]{0,6}"
    r"(?::\$?[A-Za-z]{1,3}\$?[1-9][0-9]{0,6})?"
    r"\s*$"
)


# Marks a _resolve_sheet problem string as "target sheet not yet closed"
# rather than a genuine unresolvable reference, so callers can branch on it.
_CROSS_SHEET_PENDING = "\x00cross_sheet_pending\x00"


def _strip_pending_marker(problem: Optional[str]) -> Optional[str]:
    """The human-readable half of a `_resolve_sheet` problem string."""
    if isinstance(problem, str) and problem.startswith(_CROSS_SHEET_PENDING):
        return problem[len(_CROSS_SHEET_PENDING):]
    return problem


def _is_cross_sheet_pending(problem: Optional[str]) -> bool:
    return isinstance(problem, str) and problem.startswith(_CROSS_SHEET_PENDING)


def _is_pure_external_link(formula: str) -> bool:
    """True when `formula` is entirely a single external-workbook cell/range reference, with nothing else combined with it."""
    text = formula[1:] if formula.startswith("=") else formula
    return bool(_EXTERNAL_LINK_ONLY_RE.match(text.strip()))


# Self-confirmation detection: a hypothesis that is textually the target
# cell's own formula cannot test anything — a cell always equals itself.
_FUNC_NAME_RE = re.compile(
    r"\b(" + "|".join(sorted(_FUNC_ALIASES, key=len, reverse=True)) + r")\(")


def _normalize_formula_text(text: Any) -> str:
    """Normalize formulas so equivalent Excel expressions can be compared."""
    body = str(text or "").strip()
    if body.startswith("="):
        body = body[1:]
    body = (body.replace(" ", "").replace("\n", "").replace("\t", "")
            .replace(";", ",").replace("'", "").upper())
    return _FUNC_NAME_RE.sub(lambda m: _FUNC_ALIASES[m.group(1)] + "(", body)


# Column-signature outlier detection — see
# TableWalkTools._column_signature_profile for the full rationale.
_SIGNATURE_REF_RE = re.compile(r"\b([A-Z]{1,3})(?:\[[-+]?\d+\]|:[A-Z]{1,3})")
_AGGREGATE_RE = re.compile(
    r"\b(SUM|SUMME|SUMIF|SUMIFS|SUMMEWENN|SUMMEWENNS|AVERAGE|MITTELWERT"
    r"|SUBTOTAL|TEILERGEBNIS|COUNT|ANZAHL)\b", re.IGNORECASE)
_COLUMN_MAJORITY_MIN = 3         # same "repeats at least 3x" bar sheet_json's
                                 # own row-block detection already uses

# The sheet-wide anomaly sweep — see TableWalkTools.anomaly_sweep,
# isolated_typed_cells and aggregate_range_gaps below.
_LOCAL_BAND_MAX_GAP = 2          # rows: largest blank gap still treated as
                                 # "inside the same calculation block"
_ISOLATED_TYPED_MAX_RUN = 1      # a typed cell must be alone between two
                                 # formulas to count as isolated
_RANGE_LOOKBACK = 2              # rows above a range's start to inspect for a
                                 # cell it began one row too late to include

# An aggregate CALL (`SUM(`), as opposed to _AGGREGATE_RE above which matches
# the bare function name inside an R1C1 signature body. Kept separate because
_AGGREGATE_CALL_RE = re.compile(
    r"\b(SUM|SUMME|AVERAGE|MITTELWERT|SUBTOTAL|TEILERGEBNIS)\s*\(",
    re.IGNORECASE)
# A range whose two bounds are the SAME column (`B11:B20`), matched with a
# backreference so `B11:C20` simply fails to match rather than being silently
_SAME_COLUMN_RANGE_RE = re.compile(r"\b([A-Z]{1,3})(\d+)\s*:\s*\1(\d+)\b",
                                   re.IGNORECASE)


def _cell_sort_key(address: Any) -> tuple:
    """Sort an A1 address the way a reader reads a sheet: by column letters (length first, so Z precedes AA), then by row number."""
    match = re.match(r"([A-Za-z]+)(\d+)$", str(address).rpartition("!")[2])
    if not match:
        return (1, str(address), 0)
    column = match.group(1).upper()
    return (0, (len(column), column), int(match.group(2)))


def _signature_body(signature: Any) -> str:
    """The right-hand side of a signature_groups signature (`P==J:J-O:O`
    -> `J:J-O:O`); the whole string when it carries no `==` marker."""
    text = str(signature or "")
    return text.split("==", 1)[1] if "==" in text else text


def _signature_ref_columns(signature: Any) -> frozenset:
    """The set of column letters a signature references."""
    return frozenset(_SIGNATURE_REF_RE.findall(_signature_body(signature)))


_SIGNATURE_OFFSET_RE = re.compile(r"\[([-+]?\d+)\]")


def _signature_reaches_outside(signature: Any, own_row: int,
                               band_low: int, band_high: int) -> bool:
    """Check whether a relative formula reaches outside its local row band."""
    body = _signature_body(signature)
    for match in _SIGNATURE_OFFSET_RE.finditer(body):
        target_row = own_row + int(match.group(1))
        if target_row < band_low or target_row > band_high:
            return True
    return False


# SUMIF/SUMIFS criteria: an optional leading comparison operator (">100",
# "<=5", "<>") followed by the operand; a bare value with no operator is a
_CRITERIA_OP_RE = re.compile(r"^(<=|>=|<>|<|>|=)(.*)$")


def _apply_implicit_intersection(text: str, row: str):
    """Excel implicit intersection: a whole-column reference used where one value is expected resolves to the cell in the formula's own row."""
    out: "list[str]" = []
    rewrites: "list[str]" = []
    depth = 0
    index = 0
    while index < len(text):
        char = text[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if depth == 0:
            match = _WHOLE_COL_RE.match(text, index)
            # a whole-column ref is only THIS if both letters agree (E:E)
            if match and match.group("c1") == match.group("c2"):
                sheet_name = match.group("qsheet") or match.group("sheet")
                prefix = ""
                if sheet_name:
                    prefix = ("'%s'!" % sheet_name if match.group("qsheet")
                              else "%s!" % sheet_name)
                cell = "%s%s%s" % (prefix, match.group("c1"), row)
                out.append(cell)
                rewrites.append("%s -> %s" % (match.group(0), cell))
                index = match.end()
                continue
        out.append(char)
        index += 1
    return "".join(out), rewrites


# A quoted span of EITHER kind: 'sheet name' or "text literal". Excel uses
# single quotes for sheet-name quoting and double quotes for string
_QUOTED_SPAN_RE = re.compile(r"('[^']*'|\"[^\"]*\")")


def _strip_outside_quotes(text: str) -> str:
    """Remove blanks and uppercase outside quoted spans only, so quoted sheet names and text literals survive intact."""
    parts = _QUOTED_SPAN_RE.split(str(text))
    for index in range(0, len(parts), 2):      # even segments = outside any quotes
        parts[index] = parts[index].replace(" ", "").upper()
    return "".join(parts)


def _transliterate(text: str) -> str:
    """Rewrite Excel-ish `text` into a syntactically valid Python expression string, so it can be handed to ast.parse(mode="eval") and walked."""
    out: "list[str]" = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == '"':
            end = text.find('"', index + 1)
            if end == -1:
                raise _CalcError({
                    "ok": False, "error": "invalid_expression",
                    "message": "Unbeendetes Text-Literal (schließendes \" fehlt)."})
            out.append(text[index:end + 1])
            index = end + 1
            continue
        match = _RANGE_RE_SCAN.match(text, index)
        if match:
            out.append("%s(%r)" % (_RANGE_WRAPPER, match.group(0)))
            index = match.end()
            continue
        match = _CELL_RE.match(text, index)
        if match:
            out.append("%s(%r)" % (_CELL_WRAPPER, match.group(0)))
            index = match.end()
            continue
        match = _PERCENT_LITERAL_RE.match(text, index)
        if match:
            out.append("(%s/100)" % match.group(1))
            index = match.end()
            continue
        two = text[index:index + 2]
        if two == "<>":
            out.append("!=")
            index += 2
            continue
        if two in ("<=", ">="):
            out.append(two)
            index += 2
            continue
        if char == "=":
            out.append("==")
            index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _excel_round(value: float, digits: float) -> float:
    """Excel ROUND: half away from zero (Python's round() is banker's)."""
    import math
    factor = 10.0 ** int(digits)
    scaled = value * factor
    return (math.floor(scaled + 0.5) if scaled >= 0
            else math.ceil(scaled - 0.5)) / factor


def _excel_trunc(value: float, digits: float) -> float:
    """Excel TRUNC/ROUNDDOWN: cut off toward ZERO (not floor)."""
    import math
    factor = 10.0 ** int(digits)
    scaled = value * factor
    # binary dust: 2.37*100 == 236.99999999999997 would truncate to 2.36
    if abs(scaled - round(scaled)) < 1e-9:
        scaled = round(scaled)
    return (math.floor(scaled) if scaled >= 0 else math.ceil(scaled)) / factor


def _excel_roundup(value: float, digits: float) -> float:
    """Excel ROUNDUP: always away from zero."""
    import math
    factor = 10.0 ** int(digits)
    scaled = value * factor
    # guard binary-representation dust: 2.37*100 = 236.99999999999997 must
    # not round up to 237 by artefact alone
    if abs(scaled - round(scaled)) < 1e-9:
        scaled = round(scaled)
    return (math.ceil(scaled) if scaled >= 0 else math.floor(scaled)) / factor


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# Excel's own fixed, built-in error tokens — not topic/domain vocabulary,
# just the literal syntax Excel writes into a cell whose formula failed.
_EXCEL_ERROR_LITERALS = {
    "#REF!", "#VALUE!", "#DIV/0!", "#NAME?", "#N/A", "#NULL!", "#NUM!",
}


def _is_known_error_literal(value: Any) -> bool:
    return isinstance(value, str) and value.strip().upper() in _EXCEL_ERROR_LITERALS


def _describe_cell(value: Any) -> str:
    if value is None:
        return "leer"
    if _is_number(value):
        return "Zahl"
    return "'%s'" % str(value)[:40]


class TableWalkTools:
    """Deterministic tool layer for ONE workbook walk. Loads perception
    lazily, caches per-sheet views, exposes typed results only."""

    def __init__(self, request: dict[str, Any]) -> None:
        self.request = request
        self._data: Optional[dict[str, Any]] = None
        self._views: dict[str, dict[str, Any]] = {}
        self._values: dict[str, dict[str, Any]] = {}   # sheet -> {addr: value}
        self._formulas: dict[str, dict[str, str]] = {}  # sheet -> {addr: formula}
        self._group_indexes: dict[str, dict[str, str]] = {}  # sheet -> {addr: signature_id}
        self._error_cells: dict[str, set] = {}  # sheet -> {addr with an error VALUE}
        self._cross_ref_cells: dict[str, set] = {}  # sheet -> {addr with a genuine same-workbook cross-sheet ref}
        self._blank_refs: dict[str, dict] = {}  # sheet -> {"14": ["D","H"], ...} — see _sheet_blank_referenced_cells
        self._anomaly_sweeps: dict[str, list] = {}  # sheet -> anomaly_sweep() result
        self._load_error: Optional[str] = None
        self._graph = None      # built lazily on first trace_impact

    @property
    def file_name(self) -> str:
        return os.path.basename(str(self.request.get("workbook") or ""))

    def describe_request(self) -> dict[str, Any]:
        """The grounded task as shown to the model (no local path)."""
        return {
            "workbook_file": self.file_name,
            "note": self.request.get("note"),
            "perception_format": self.request.get("perception_format", "json"),
        }

    # ------------------------------------------------------------ perception

    def _load(self) -> Optional[dict[str, Any]]:
        if self._data is None and self._load_error is None:
            try:
                self._data = sheet_json.load_workbook_data(self.request["workbook"])
            except Exception as exc:
                self._load_error = str(exc)[:200]
        return self._data

    def _view(self, sheet: str) -> Optional[dict[str, Any]]:
        if sheet not in self._views:
            data = self._load()
            if data is None:
                return None
            try:
                self._views[sheet] = sheet_json.sheet_to_json(data, sheet)
            except Exception:
                return None
        return self._views[sheet]

    def _sheet_values(self, sheet: str) -> dict[str, Any]:
        if sheet not in self._values:
            view = self._view(sheet)
            values = {}
            for row in (view or {}).get("rows", []):
                for cell in row["cells"]:
                    values[cell["cell"]] = cell.get("value")
            self._values[sheet] = values
        return self._values[sheet]

    def _sheet_formulas(self, sheet: str) -> "dict[str, str]":
        """address -> formula text, for the cells that have one."""
        if sheet not in self._formulas:
            view = self._view(sheet)
            formulas = {}
            for row in (view or {}).get("rows", []):
                for cell in row["cells"]:
                    if cell.get("formula"):
                        formulas[cell["cell"]] = cell["formula"]
            self._formulas[sheet] = formulas
        return self._formulas[sheet]

    def _sheet_blank_referenced_cells(self, sheet: str) -> "dict[str, list]":
        """Cells with no value and no formula (never entered `rows` at all, since sheet_json's own loader skips them) that a real formula
        elsewhere on this sheet still references."""
        if sheet not in self._blank_refs:
            data = self._load()
            if data is None:
                self._blank_refs[sheet] = {}
                return self._blank_refs[sheet]
            view = self._view(sheet)
            names = ({item["name"]: item
                      for item in (view or {}).get("defined_names") or []})
            populated = set(self._sheet_values(sheet))
            prefix = "%s!" % sheet
            blanks_by_row: "dict[int, set]" = {}
            for address, formula in self._sheet_formulas(sheet).items():
                addr_match = re.match(r"([A-Za-z]+)([0-9]+)$", address)
                if not addr_match:
                    continue
                refs, _problem = dependency_graph._refs_of(
                    formula, sheet, int(addr_match.group(2)),
                    addr_match.group(1), names, bare_only=True)
                for ref in refs:
                    if not ref.startswith(prefix):
                        continue  # a different sheet's own perception concern
                    dep_addr = ref[len(prefix):]
                    if dep_addr in populated:
                        continue  # already visible today, nothing to add
                    match = re.match(r"([A-Za-z]+)([0-9]+)$", dep_addr)
                    if not match:
                        continue
                    row_num = int(match.group(2))
                    blanks_by_row.setdefault(row_num, set()).add(match.group(1))
            from openpyxl.utils import column_index_from_string
            self._blank_refs[sheet] = {
                str(row_num): sorted(cols, key=column_index_from_string)
                for row_num, cols in sorted(blanks_by_row.items())}
        return self._blank_refs[sheet]

    def _hidden_rows(self, sheet: str) -> "set":
        """Rows Excel's SUBTOTAL skips (filter- or outline-hidden)."""
        view = self._view(sheet)
        return set((view or {}).get("hidden_rows") or [])

    def _unresolved_names(self, sheet: str) -> "list[str]":
        """Defined names on `sheet` already known to resolve to nothing (#REF!)."""
        view = self._view(sheet)
        return [n["name"] for n in (view or {}).get("defined_names") or []
               if n.get("unresolved") and n.get("name")]

    def _taint_chain(self, sheet: str, address: str, depth: int = 3,
                     _seen: "Optional[set]" = None) -> Optional[str]:
        """Does this cell's formula, or (up to `depth` levels back) the formula of any cell it references, name a defined name already known unresolved?"""
        if depth <= 0:
            return None
        seen = _seen if _seen is not None else set()
        cache_key = (sheet, address)
        if cache_key in seen:
            return None
        seen.add(cache_key)
        formula = self._sheet_formulas(sheet).get(address)
        if not formula:
            return None
        for name in self._unresolved_names(sheet):
            if re.search(r"(?<![\w.])%s(?![\w.(])" % re.escape(name), formula):
                return name
        for match in _CELL_RE.finditer(formula):
            if match.group("qsheet") or match.group("sheet"):
                continue          # bounded to same-sheet refs, matches scope
            nested = "%s%s" % (match.group("col"), match.group("row"))
            hit = self._taint_chain(sheet, nested, depth - 1, seen)
            if hit:
                return hit
        return None

    def _block_of(self, sheet: str, address: str) -> Optional[str]:
        """Which parallel variant block (row- or column-) a cell belongs to, or None when the sheet has no repeating block structure."""
        view = self._view(sheet)
        if not view:
            return None
        match = re.match(r"([A-Za-z]+)(\d+)$", address)
        if not match:
            return None
        col_letters, row = match.group(1), int(match.group(2))
        for block in (view.get("row_blocks") or []):
            if block["first_row"] <= row <= block["last_row"]:
                return block["block"]
        from openpyxl.utils import column_index_from_string
        col_index = column_index_from_string(col_letters.upper())
        for block in (view.get("column_blocks") or []):
            first = column_index_from_string(block["first_column"])
            last = column_index_from_string(block["last_column"])
            if first <= col_index <= last:
                return block["block"]
        return None

    def blocks_of(self, sheet: str) -> "list":
        """The parallel variant blocks of a sheet on EITHER axis ([] when it
        has none)."""
        view = self._view(sheet)
        return (list((view or {}).get("row_blocks") or [])
                + list((view or {}).get("column_blocks") or []))

    def _group_index(self, sheet: str) -> "dict[str, str]":
        """address -> signature_id, built once per sheet from the cached view's `signature_groups` (see sheet_json._formula_signature_groups)."""
        if sheet not in self._group_indexes:
            index: "dict[str, str]" = {}
            view = self._view(sheet)
            for group in (view or {}).get("signature_groups") or []:
                for address in group.get("cells") or []:
                    index[address] = group["signature_id"]
            self._group_indexes[sheet] = index
        return self._group_indexes[sheet]

    def _group_of(self, sheet: str, address: str) -> Optional[str]:
        """Which FORMULA-SIGNATURE GROUP (role) a cell belongs to, or None
        when the cell has no formula (an input has no role to check)."""
        return self._group_index(sheet).get(address)

    def groups_of(self, sheet: str) -> "list":
        """The sheet's formula-signature groups ([] when it has none), full internal shape including `cells` membership."""
        view = self._view(sheet)
        return list((view or {}).get("signature_groups") or [])

    def classify_correction_shape(self, sheet: str, address: str,
                                  corrected_expression: str
                                  ) -> Optional[dict]:
        """Given a cell's real (wrong) formula and the agent's own claimed corrected expression, derive the error TYPE mechanically by diffing
        their reference sets — never trusting an unverified model self-report label."""
        real_formula = self._formula_of(sheet, address)
        if not real_formula:
            return None          # no-formula case: out of scope, honestly
        match = re.match(r"([A-Za-z]+)(\d+)$", address)
        if not match:
            return None
        col, row = match.group(1), int(match.group(2))
        names = {item["name"]: item for item in
                (self._view(sheet) or {}).get("defined_names") or []}
        real_body = real_formula[1:] if real_formula.startswith("=") else real_formula
        corrected_body = (corrected_expression[1:]
                          if corrected_expression.startswith("=")
                          else corrected_expression)
        real_refs, real_problem = dependency_graph._refs_of(
            real_body, sheet, row, col, names)
        corrected_refs, corr_problem = dependency_graph._refs_of(
            corrected_body, sheet, row, col, names)
        if real_problem or corr_problem or not real_refs or not corrected_refs:
            return None          # absence of proof is not proof of absence

        # Step 1: double_count is a text-level repeat, invisible to the
        # set-based comparison below by construction.
        def _address_counts(text):
            counts = {}
            for tok in re.findall(r"\$?[A-Za-z]{1,3}\$?\d{1,6}", text.upper()):
                counts[tok] = counts.get(tok, 0) + 1
            return counts
        real_counts = _address_counts(real_body)
        corrected_counts = _address_counts(corrected_body)
        for tok, count in real_counts.items():
            # A token missing from `corrected` entirely (count 0) is not a
            # repeat — that's a removed/replaced reference instead.
            if tok in corrected_counts and count > corrected_counts[tok]:
                return {"error_type": "double_count", "repeated": tok,
                       "real_formula": real_formula,
                       "corrected_expression": corrected_expression}

        if real_refs == corrected_refs:
            if (_normalize_formula_text(real_body)
                    == _normalize_formula_text(corrected_body)):
                return None       # no actual difference — nothing to classify
            return {"error_type": "sign_operator_flip",
                   "real_formula": real_formula,
                   "corrected_expression": corrected_expression}

        missing = corrected_refs - real_refs   # correct has, real lacks
        extra = real_refs - corrected_refs     # real has, correct lacks

        def _same_col_row(cell):
            _, _, addr = cell.rpartition("!")
            m = re.match(r"([A-Za-z]+)(\d+)$", addr)
            return (m.group(1), int(m.group(2))) if m else (None, None)

        def _is_range_boundary_extension(one_missing):
            m_col, m_row = _same_col_row(one_missing)
            if m_col is None:
                return False
            same_col_rows = [r for c, r in
                             (_same_col_row(ref) for ref in real_refs)
                             if c == m_col]
            if not same_col_rows:
                return False
            return m_row in (min(same_col_rows) - 1, max(same_col_rows) + 1)

        if missing and not extra:
            if len(missing) == 1 and _is_range_boundary_extension(
                    next(iter(missing))):
                error_type = "off_by_one_range"
            else:
                error_type = "omitted_term"
            return {"error_type": error_type, "missing": sorted(missing),
                   "real_formula": real_formula,
                   "corrected_expression": corrected_expression}

        if extra and not missing:
            # No clean type for an unrelated extraneous term (the
            # literal-repeat case is already handled in step 1).
            return None

        if len(missing) == 1 and len(extra) == 1:
            miss_col, miss_row = _same_col_row(next(iter(missing)))
            extra_col, extra_row = _same_col_row(next(iter(extra)))
            if (miss_col and miss_col == extra_col
                    and abs(miss_row - extra_row) == 1):
                error_type = "fill_down_drift"
            else:
                error_type = "wrong_reference"
            return {"error_type": error_type,
                   "real_formula": real_formula,
                   "corrected_expression": corrected_expression}

        return None     # multiple refs differ on both sides — ambiguous

    def _column_signature_profile(self, sheet: str,
                                  address: str) -> Optional[dict]:
        """Is this cell's formula role the odd one out in its own column? Reuses `signature_groups` (already computed for every sheet view)."""
        view = self._view(sheet)
        if not view:
            return None
        match = re.match(r"([A-Za-z]+)(\d+)$", address)
        if not match:
            return None
        column = match.group(1).upper()
        row = int(match.group(2))
        index = self._group_index(sheet)
        own_id = index.get(address)
        if own_id is None:
            return None               # no formula: nothing to compare
        by_id = {group["signature_id"]: group
                 for group in self.groups_of(sheet)}
        own = by_id.get(own_id)
        if own is None:
            return None
        band = self._local_band_rows(sheet, column, row)

        def _sibling_reach(self=self, index=index, by_id=by_id,
                           column=column, band=band, address=address,
                           own_sig=own.get("signature")):
            """Does this cell's own reach go outside the local band, and how many other structurally-unique rows in that band do too?"""
            if len(band) < _COLUMN_MAJORITY_MIN:
                return False, 0
            band_low, band_high = min(band), max(band)
            own_reach = _signature_reaches_outside(
                own_sig, row, band_low, band_high)
            if not own_reach:
                return False, 0
            band_sig_tally: "dict[str, int]" = {}
            band_rows_by_sig: "dict[str, list]" = {}
            for band_row in band:
                band_addr = "%s%d" % (column, band_row)
                band_id = index.get(band_addr)
                band_group = by_id.get(band_id) if band_id else None
                if band_group is None:
                    continue
                sig = str(band_group.get("signature") or "")
                band_sig_tally[sig] = band_sig_tally.get(sig, 0) + 1
                band_rows_by_sig.setdefault(sig, []).append(band_row)
            sibling_count = 0
            for sig, count in band_sig_tally.items():
                if count != 1:
                    continue          # not itself a band-local singleton
                sib_row = band_rows_by_sig[sig][0]
                sib_addr = "%s%d" % (column, sib_row)
                if sib_addr == address:
                    continue          # that's the cell itself, not a sibling
                if _signature_reaches_outside(sig, sib_row, band_low,
                                              band_high):
                    sibling_count += 1
            return True, sibling_count
        own_refs = _signature_ref_columns(own.get("signature"))
        if not own_refs:
            # A formula that references no cell at all is a PARAMETER written
            # as an expression (e.g. `=(1/20)`, a depreciation rate) — it has
            # no structural peers to compare against.
            return None
        tally: "dict[frozenset, int]" = {}
        peers = 0
        for peer_address, peer_id in index.items():
            peer_match = re.match(r"([A-Za-z]+)(\d+)$", peer_address)
            if not peer_match or peer_match.group(1).upper() != column:
                continue
            peer_group = by_id.get(peer_id)
            if peer_group is None:
                continue
            peers += 1
            refs = _signature_ref_columns(peer_group.get("signature"))
            tally[refs] = tally.get(refs, 0) + 1
        if not tally:
            return None
        if _AGGREGATE_RE.search(_signature_body(own.get("signature"))):
            return None               # a totals row is a legitimate singleton
        majority, majority_count = max(tally.items(), key=lambda kv: kv[1])
        base = {
            "own_signature": own.get("signature"),
            "column_formula_cells": peers,
            "column": column,
        }
        # Tier 1 — different inputs: this cell reads a different set of
        # columns than its peers (the omission/extra-term family).
        if (majority_count >= _COLUMN_MAJORITY_MIN and own_refs != majority
                and tally.get(own_refs, 0) == 1):
            out_of_band, sibling_count = _sibling_reach()
            base.update({
                "strength": "different_inputs",
                "missing_terms": sorted(majority - own_refs),
                "extra_terms": sorted(own_refs - majority),
                "majority_count": majority_count,
                "out_of_band_reference": out_of_band,
                "sibling_outlier_count": sibling_count,
            })
            return base
        # Tier 2 — same inputs, different operation: tier 1 compares which
        # columns a formula reads, so it is blind to a sign/operator defect.
        sig_tally: "dict[str, int]" = {}
        for peer_address, peer_id in index.items():
            peer_match = re.match(r"([A-Za-z]+)(\d+)$", peer_address)
            if not peer_match or peer_match.group(1).upper() != column:
                continue
            peer_group = by_id.get(peer_id)
            if peer_group is None:
                continue
            sig = str(peer_group.get("signature") or "")
            sig_tally[sig] = sig_tally.get(sig, 0) + 1
        if not sig_tally:
            return None
        own_sig = str(own.get("signature") or "")
        sig_majority, sig_count = max(sig_tally.items(), key=lambda kv: kv[1])
        if (sig_count >= _COLUMN_MAJORITY_MIN and own_sig != sig_majority
                and sig_tally.get(own_sig, 0) == 1
                and _signature_ref_columns(sig_majority) == own_refs):
            base.update({
                "strength": "same_inputs_different_operation",
                "missing_terms": [],
                "extra_terms": [],
                "majority_signature": sig_majority,
                "majority_count": sig_count,
            })
            return base
        # Tier 3 — the local band: tiers 1 and 2 both take their majority
        # over the whole column, which can be too coarse for a large sheet;
        # this compares only against the cell's own contiguous row band.
        if len(band) - 1 < _COLUMN_MAJORITY_MIN:
            return None
        band_tally: "dict[str, int]" = {}
        for band_row in band:
            band_id = index.get("%s%d" % (column, band_row))
            band_group = by_id.get(band_id)
            if band_group is None:
                continue
            sig = str(band_group.get("signature") or "")
            band_tally[sig] = band_tally.get(sig, 0) + 1
        if not band_tally:
            return None
        band_majority, band_count = max(band_tally.items(),
                                        key=lambda kv: kv[1])
        if (band_count >= _COLUMN_MAJORITY_MIN and own_sig != band_majority
                and band_tally.get(own_sig, 0) == 1):
            out_of_band, sibling_count = _sibling_reach()
            base.update({
                "strength": "local_band_outlier",
                "missing_terms": [],
                "extra_terms": [],
                "majority_signature": band_majority,
                "majority_count": band_count,
                "band_rows": len(band),
                "out_of_band_reference": out_of_band,
                "sibling_outlier_count": sibling_count,
            })
            return base
        return None

    def _range_self_containment_evidence(self, sheet: str,
                                         address: str) -> Optional[dict]:
        """Is a `SUM(range)/N` formula a legitimate double-count correction — the range sweeps both individual line items AND one or more of
        their own subtotal rows, so /N exactly undoes the resulting double-count — rather than a genuine defect?"""
        real_formula = self._formula_of(sheet, address)
        if not real_formula:
            return None
        body = real_formula[1:] if real_formula.startswith("=") else real_formula
        match = re.match(
            r"^\s*(?:SUM|SUMME)\(\s*\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6})"
            r"\s*:\s*\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6})\s*\)"
            r"\s*/\s*([0-9]+(?:\.[0-9]+)?)\s*$",
            body, re.IGNORECASE)
        if not match:
            return None
        col1, row1, col2, row2, divisor_text = match.groups()
        col1, col2 = col1.upper(), col2.upper()
        if col1 != col2:
            return None                  # only a single-column vertical range
        divisor = float(divisor_text)
        if divisor <= 0:
            return None
        row_lo, row_hi = int(row1), int(row2)
        if row_lo >= row_hi:
            return None
        formulas = self._sheet_formulas(sheet)
        values = self._sheet_values(sheet)
        sub_re = re.compile(
            r"^\s*(?:SUM|SUMME)\(\s*\$?%s\$?([1-9][0-9]{0,6})"
            r"\s*:\s*\$?%s\$?([1-9][0-9]{0,6})\s*\)\s*$" % (col1, col1),
            re.IGNORECASE)
        subtotal_cells = []
        for row in range(row_lo, row_hi + 1):
            member_addr = "%s%d" % (col1, row)
            member_formula = formulas.get(member_addr)
            if not member_formula:
                continue
            member_body = (member_formula[1:]
                           if member_formula.startswith("=") else member_formula)
            sub_match = sub_re.match(member_body)
            if not sub_match:
                continue
            sub_lo, sub_hi = int(sub_match.group(1)), int(sub_match.group(2))
            if not (row_lo <= sub_lo and sub_hi <= row_hi and sub_lo <= sub_hi):
                continue                 # not fully nested inside the outer range
            member_value = values.get(member_addr)
            if not _is_number(member_value):
                return None              # absence of proof is not proof of absence
            subtotal_cells.append({"cell": "%s!%s" % (sheet, member_addr),
                                   "range": "%s%d:%s%d" % (col1, sub_lo, col1, sub_hi),
                                   "value": float(member_value)})
        if not subtotal_cells:
            return None
        subtotal_sum = sum(item["value"] for item in subtotal_cells)
        target_value = values.get(address)
        if not _is_number(target_value):
            return None
        if abs(subtotal_sum - float(target_value)) > TOLERANCE:
            return None                  # doesn't structurally check out -- stay silent
        raw_range_sum = sum(
            float(v) for a, v in
            ((r, values.get("%s%d" % (col1, r))) for r in range(row_lo, row_hi + 1))
            if _is_number(v))
        return {
            "range": "%s%d:%s%d" % (col1, row_lo, col1, row_hi),
            "divisor": divisor,
            "subtotal_cells": subtotal_cells,
            "subtotal_sum": subtotal_sum,
            "raw_range_sum": raw_range_sum,
            "target_value": float(target_value),
        }

    def _local_band_rows(self, sheet: str, column: str,
                         row: int) -> "list":
        """The maximal CONTIGUOUS run of formula rows in `column` that contains `row` -- the peer set tier 3 above compares against."""
        index = self._group_index(sheet)
        rows = sorted({int(m.group(2))
                       for address in index
                       for m in [re.match(r"([A-Za-z]+)(\d+)$", address)]
                       if m and m.group(1).upper() == column})
        if row not in rows:
            return []
        position = rows.index(row)
        low = high = position
        while low > 0 and rows[low] - rows[low - 1] <= _LOCAL_BAND_MAX_GAP:
            low -= 1
        while (high < len(rows) - 1
               and rows[high + 1] - rows[high] <= _LOCAL_BAND_MAX_GAP):
            high += 1
        return rows[low:high + 1]

    def isolated_typed_cells(self, sheet: str) -> "list":
        """Every hand-typed number sitting alone in a column of formulas — the frozen/overwritten-value shape, found without needing the model
        to describe the unit first."""
        view = self._view(sheet)
        if not view:
            return []
        columns: "dict[str, list]" = {}
        for row in view.get("rows", []):
            for cell in row.get("cells", []):
                address = cell.get("cell") or ""
                match = re.match(r"([A-Za-z]+)(\d+)$", address)
                if not match:
                    continue
                value = cell.get("value")
                numeric = (isinstance(value, (int, float))
                           and not isinstance(value, bool))
                has_formula = bool(cell.get("formula"))
                if not (numeric or has_formula):
                    continue
                columns.setdefault(match.group(1).upper(), []).append(
                    (int(match.group(2)), has_formula, address, value))
        hits = []
        for entries in columns.values():
            entries.sort()
            count = len(entries)
            start = 0
            while start < count:
                if entries[start][1]:
                    start += 1
                    continue
                end = start
                while end < count and not entries[end][1]:
                    end += 1
                # bracketed by a formula on both sides, and a short run
                if (start > 0 and end < count
                        and end - start <= _ISOLATED_TYPED_MAX_RUN):
                    for (_, _, address, value) in entries[start:end]:
                        hits.append({
                            "cell": address,
                            "above": entries[start - 1][2],
                            "below": entries[end][2],
                            "value": value,
                        })
                start = end
        return sorted(hits, key=lambda h: _cell_sort_key(h["cell"]))

    def aggregate_range_gaps(self, sheet: str) -> "list":
        """Every same-column aggregate whose range skips a populated cell of that same column — the off-by-one-range / omitted-term shape."""
        values = self._sheet_values(sheet)
        formulas = self._sheet_formulas(sheet)
        hits = []
        for address, formula in formulas.items():
            text = str(formula or "")
            if not _AGGREGATE_CALL_RE.search(text):
                continue
            match = re.match(r"([A-Za-z]+)(\d+)$", address)
            if not match:
                continue
            own_column, own_row = match.group(1).upper(), int(match.group(2))
            for span in _SAME_COLUMN_RANGE_RE.finditer(text):
                column = span.group(1).upper()
                if column != own_column:
                    continue          # a cross-column range has no "own" block
                low, high = int(span.group(2)), int(span.group(3))
                skipped = []
                if own_row > high:
                    for row in range(high + 1, own_row):
                        candidate = "%s%d" % (column, row)
                        value = values.get(candidate)
                        if (isinstance(value, (int, float))
                                and not isinstance(value, bool)):
                            skipped.append(candidate)
                for row in range(low - 1, max(low - 1 - _RANGE_LOOKBACK, 0), -1):
                    candidate = "%s%d" % (column, row)
                    value = values.get(candidate)
                    if (isinstance(value, (int, float))
                            and not isinstance(value, bool)):
                        skipped.append(candidate)
                    else:
                        break         # stop at the block's own boundary
                if not skipped:
                    continue
                # A skipped cell that is itself an aggregate is the benign
                # double-count-avoidance shape — separate signal, no gate.
                subtotal_only = all(
                    _AGGREGATE_CALL_RE.search(str(formulas.get(c) or ""))
                    for c in skipped)
                hits.append({
                    "cell": address,
                    "formula": text,
                    "range": "%s%d:%s%d" % (column, low, column, high),
                    "skipped": sorted(skipped, key=_cell_sort_key),
                    "kind": ("aggregate_range_gap_subtotal" if subtotal_only
                             else "aggregate_range_gap"),
                })
        return sorted(hits, key=lambda h: _cell_sort_key(h["cell"]))

    def anomaly_sweep(self, sheet: str) -> "list":
        """Run every structural detector over every cell of `sheet`, not only the cells the model happened to calculate()."""
        if sheet in self._anomaly_sweeps:
            return self._anomaly_sweeps[sheet]
        found: "dict[str, dict]" = {}

        def record(address, signal_name, detail):
            entry = found.setdefault(address, {
                "cell": address, "signals": [], "detail": {}})
            if signal_name not in entry["signals"]:
                entry["signals"].append(signal_name)
            if detail:
                entry["detail"].setdefault(signal_name, detail)

        for address in sorted(self.gated_formula_cells(sheet),
                              key=_cell_sort_key):
            profile = self._column_signature_profile(sheet, address)
            if not profile:
                continue
            strength = profile.get("strength")
            record(address,
                   ("local_band_outlier" if strength == "local_band_outlier"
                    else "structural_outlier"),
                   profile)
        for hit in self.isolated_typed_cells(sheet):
            record(hit["cell"], "isolated_typed_cell", hit)
        for hit in self.aggregate_range_gaps(sheet):
            record(hit["cell"], hit["kind"], hit)

        # Materiality escalation: a structural_outlier on a high-magnitude
        # cell is escalated to a hard gate tier; the rest stay report-only.
        magnitudes = self.formula_cell_magnitudes(sheet)
        threshold = None
        if len(magnitudes) >= 8:
            ordered = sorted(magnitudes.values())
            candidate = ordered[int(len(ordered) * 0.75)]
            if candidate > 0:
                threshold = candidate
        out = []
        for address in sorted(found, key=_cell_sort_key):
            entry = found[address]
            tiers = {error_types.gate_tier(s) for s in entry["signals"]}
            material = (threshold is not None
                        and magnitudes.get(address, 0.0) >= threshold)
            if (material and "structural_outlier" in entry["signals"]
                    and (entry["detail"].get("structural_outlier") or {}
                         ).get("strength") == "different_inputs"):
                tiers.add("high")
                entry["material"] = True
            entry["gate_tier"] = "high" if "high" in tiers else "report_only"
            out.append(entry)
        self._anomaly_sweeps[sheet] = out
        return out

    def _label_cluster_of(self, sheet: str, address: str) -> Optional[str]:
        """The label-cluster key for `address` (normalized row label), or None when the cell's group is unflagged."""
        group_id = self._group_of(sheet, address)
        if group_id is None:
            return None
        group = next((g for g in self.groups_of(sheet)
                     if g["signature_id"] == group_id), None)
        if not group or not group.get("has_literal_constant"):
            return None
        row_match = re.match(r"[A-Z]+([0-9]+)$", address)
        if not row_match:
            return None
        row = int(row_match.group(1))
        view = self._view(sheet)
        label = next((r.get("label") for r in (view or {}).get("rows", [])
                     if r.get("row") == row), None)
        return sheet_json._normalize_label(label)

    def _error_cells_of(self, sheet: str) -> "set":
        """Addresses whose own cached value is an error (#REF!, #DIV/0! ...), built once per sheet from the cached view and memoised."""
        if sheet not in self._error_cells:
            addresses: "set" = set()
            view = self._view(sheet)
            for row in (view or {}).get("rows", []):
                for cell in row["cells"]:
                    if cell.get("type") == "error":
                        addresses.add(cell["cell"])
            self._error_cells[sheet] = addresses
        return self._error_cells[sheet]

    def _cross_ref_cells_of(self, sheet: str) -> "set":
        """Addresses whose formula genuinely references another sheet of this workbook — built once per sheet, memoised."""
        if sheet not in self._cross_ref_cells:
            addresses: "set" = set()
            view = self._view(sheet)
            for row in (view or {}).get("rows", []):
                for cell in row["cells"]:
                    refs = cell.get("cross_sheet_refs") or []
                    if any(not ref.get("external_workbook") for ref in refs):
                        addresses.add(cell["cell"])
            self._cross_ref_cells[sheet] = addresses
        return self._cross_ref_cells[sheet]

    def gated_formula_cells(self, sheet: str) -> "set":
        """Return formula cells that coverage gates may require the agent to check."""
        errors = self._error_cells_of(sheet)
        return {address for address in self._group_index(sheet)
                if address not in errors}

    def formula_cell_magnitudes(self, sheet: str) -> "dict":
        """address -> abs(numeric value), for every gated_formula_cells(sheet) address whose current value is a plain number (bool excluded)."""
        values = self._sheet_values(sheet)
        out = {}
        for address in self.gated_formula_cells(sheet):
            v = values.get(address)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                out[address] = abs(float(v))
        return out

    def uncovered_formula_cells(self, sheet: str, checked_cells) -> "list":
        """The gated formula cells with no landed calculate() disposal yet, sorted."""
        checked = set(checked_cells)
        return sorted(address for address in self.gated_formula_cells(sheet)
                      if address not in checked)

    def _row_label_of(self, sheet: str, address: str) -> Optional[str]:
        """The row LABEL of the row `address` sits on, or None. Backs
        consumers_of's `consumer_label` — see there for why it matters."""
        match = re.match(r"[A-Za-z]+([0-9]+)$", address)
        if not match:
            return None
        wanted = int(match.group(1))
        view = self._view(sheet)
        for row in (view or {}).get("rows", []):
            if row.get("row") == wanted:
                label = row.get("label")
                return str(label)[:120] if label else None
        return None

    def _formula_of(self, sheet: str, address: str) -> Optional[str]:
        """The cell's real FORMULA TEXT (e.g. '=TRUNC(F23/F24,2)'), or None
        when it holds no formula at all (an input has nothing to derive)."""
        view = self._view(sheet)
        for row in (view or {}).get("rows", []):
            for cell in row["cells"]:
                if cell["cell"] == address:
                    return cell.get("formula")
        return None

    def _has_formula(self, sheet: str, address: str) -> bool:
        """Does this cell DERIVE its value, or is it a given input?"""
        return self._formula_of(sheet, address) is not None

    def _column_role(self, sheet: str, address: str) -> Optional[str]:
        """column_roles tag (e.g. "sequence_index") for one cell address's column on `sheet`, or None if untagged."""
        view = self._view(sheet)
        if not view:
            return None
        col = re.match(r"[A-Za-z]+", address)
        if not col:
            return None
        return (view.get("column_roles") or {}).get(col.group(0).upper())

    def sheet_names(self) -> "list[str]":
        data = self._load()
        if data is None:
            return []
        names = [entry["sheet"] for entry in sheet_json.workbook_manifest(data)]
        return self._restrict(names)

    def _restrict(self, names: "list[str]") -> "list[str]":
        """Smoke/debug only: narrow the inventory to request['only_sheets']. Absent the key (the normal audit path) the full inventory is returned."""
        only = self.request.get("only_sheets")
        if not only:
            return names
        wanted = set(only)
        return [name for name in names if name in wanted]

    def visited_sheet_views(self) -> "dict[str, dict[str, Any]]":
        """The full, un-paginated sheet_to_json() view for every sheet that was actually opened this run (for saving to disk for manual review)."""
        return dict(self._views)

    # -------------------------------------------------------------- actions

    def list_sheets(self) -> dict[str, Any]:
        data = self._load()
        if data is None:
            return {"ok": False, "error": "workbook_unreadable",
                    "message": self._load_error}
        sheets = []
        # A narrowed walk must never hide a sheet's existence — doing so
        # would make every cross-sheet reference look dangling.
        in_scope = set(self.sheet_names())
        for entry in sheet_json.workbook_manifest(data):
            counts = entry["counts"]
            sheets.append({
                "sheet": entry["sheet"],
                "visible": entry["visible"],
                "dims": entry["dims"],
                "populated": counts["populated"],
                "numbers": counts["numbers"],
                "formulas": counts["formulas"],
                "text": counts["text"],
                "errors": counts["errors"],
                "cross_sheet_refs": entry["has_cross_sheet_refs"],
                "in_scope": entry["sheet"] in in_scope,
            })
        return {"ok": True, "workbook_file": self.file_name,
                "sheets": sheets, "total": len(sheets)}

    def open_table(self, sheet: str, rows: Any = None) -> dict[str, Any]:
        """Formula-free view of one sheet: rows with label + cell values,
        column headers. No formulas, no hints — hypotheses come from here."""
        view = self._view(sheet)
        if view is None:
            return {"ok": False, "error": "unknown_sheet",
                    "available": self.sheet_names()}
        all_rows = view["rows"]
        selected = all_rows
        if rows:
            try:
                wanted = set(sheet_json._parse_rows(rows) or [])
                selected = [row for row in all_rows if row["row"] in wanted]
            except (TypeError, ValueError):
                return {"ok": False, "error": "invalid_rows_window",
                        "message": _INVALID_ROWS_MESSAGE(rows)}
        truncated = len(selected) > MAX_OPEN_ROWS
        selected = selected[:MAX_OPEN_ROWS]
        headers: dict[str, Any] = {}
        out_rows = []
        for row in selected:
            values = {}
            for cell in row["cells"]:
                if cell.get("value") is not None:
                    values[cell["column"]] = cell["value"]
                if cell.get("header") and cell["column"] not in headers:
                    headers[cell["column"]] = cell["header"]
            out_rows.append({"row": row["row"], "label": row.get("label"),
                             "values": values})
        # error-valued cells of the WHOLE sheet (raw file content, not a
        # detector): surfaced explicitly so they cannot be overlooked —
        error_cells = [
            {"cell": cell["cell"], "value": str(cell.get("value"))[:20]}
            for row in all_rows for cell in row["cells"]
            if cell.get("type") == "error"
        ]
        result = {
            "ok": True,
            "sheet": sheet,
            "dims": view["dims"],
            "counts": view["counts"],
            "headers": headers,
            # Resolved workbook parameters used by this sheet's formulas.
            "defined_names": view.get("defined_names") or [],
            # The reverse of defined_names above: names defined elsewhere
            # whose target resolves into this sheet.
            "targeted_by": view.get("targeted_by") or [],
            # Columns tagged structural (index/counter). Previously the model
            # only learned this by tripping an error inside calculate.
            "column_roles": view.get("column_roles") or {},
            # Rows Excel's SUBTOTAL skips. Their data IS in `rows` below —
            # hidden does not mean absent — but any subtotal over them will
            "hidden_rows": (view.get("hidden_rows") or [])[:80],
            "hidden_row_count": len(view.get("hidden_rows") or []),
            "auto_filter": view.get("auto_filter"),
            "rows": out_rows,
            "returned_rows": len(out_rows),
            "total_rows": len(all_rows),
            "truncated": truncated,
            "error_cells": error_cells[:40],
            "error_cell_count": len(error_cells),
            "hint": ("Weitere Zeilen über rows='61:120' anfordern."
                     if truncated or rows else None),
        }
        # Parallel variant blocks, when this sheet repeats the same
        # calculation for several assumptions. EVERY block is a real
        result["row_blocks"] = view.get("row_blocks") or []
        result["column_blocks"] = view.get("column_blocks") or []
        # Cells with NO value and NO formula — they never appear in `rows`
        # above at all — that a REAL formula elsewhere on THIS sheet actually
        blank_refs_full = self._sheet_blank_referenced_cells(sheet)
        blank_ref_total = sum(len(cols) for cols in blank_refs_full.values())
        blank_refs_truncated = blank_ref_total > MAX_BLANK_REFS
        if blank_refs_truncated:
            blank_refs_view: dict[str, list] = {}
            remaining = MAX_BLANK_REFS
            for row_key, cols in blank_refs_full.items():  # already row-ascending
                if remaining <= 0:
                    break
                take = cols[:remaining]
                if take:
                    blank_refs_view[row_key] = take
                remaining -= len(take)
        else:
            blank_refs_view = blank_refs_full
        result["blank_referenced_cells"] = blank_refs_view
        result["blank_referenced_cell_count"] = blank_ref_total
        result["blank_referenced_truncated"] = blank_refs_truncated
        if blank_refs_truncated:
            blank_ref_shown = sum(len(cols) for cols in blank_refs_view.values())
            result["blank_referenced_hint"] = (
                "%d von %d referenzierten leeren Zellen gezeigt — vermutlich "
                "eine SUMME/SUMMEWENN über einen grossen, dünn besetzten "
                "Bereich. Die gezeigte Auswahl reicht meist als Beleg, dass "
                "solche Eingaben existieren; für eine konkrete fehlende "
                "Zelle ausserhalb der Auswahl notfalls gezielt nachfragen."
                % (blank_ref_shown, blank_ref_total))
        return result

    def profile_table(self, sheet: str) -> dict[str, Any]:
        """Column-by-column profile of one sheet, read straight from the cached view."""
        view = self._view(sheet)
        if view is None:
            return {"ok": False, "error": "unknown_sheet",
                    "available": self.sheet_names()}
        columns: "dict[str, dict[str, Any]]" = {}
        for row in view["rows"]:
            for cell in row["cells"]:
                col = cell["column"]
                entry = columns.setdefault(col, {
                    "column": col, "header": None, "populated": 0,
                    "formulas": 0, "numbers": 0, "text": 0, "errors": 0,
                    "sample_value": None,
                })
                header = cell.get("header")
                if header and entry["header"] is None:
                    entry["header"] = header
                value = cell.get("value")
                has_formula = bool(cell.get("formula"))
                if value is None and not has_formula:
                    continue
                entry["populated"] += 1
                if has_formula:
                    entry["formulas"] += 1
                if cell.get("type") == "error":
                    entry["errors"] += 1
                elif _is_number(value):
                    entry["numbers"] += 1
                    if entry["sample_value"] is None:
                        entry["sample_value"] = value
                elif value is not None:
                    entry["text"] += 1
                    if entry["sample_value"] is None:
                        entry["sample_value"] = value
        columns_out = [columns[c] for c in
                      sorted(columns, key=lambda c: (len(c), c))]
        error_cells = [
            {"cell": cell["cell"], "value": str(cell.get("value"))[:20]}
            for row in view["rows"] for cell in row["cells"]
            if cell.get("type") == "error"
        ]
        groups = view.get("signature_groups") or []
        result = {
            "ok": True,
            "sheet": sheet,
            "dims": view["dims"],
            "counts": view["counts"],
            "columns": columns_out,
            "defined_names": view.get("defined_names") or [],
            "targeted_by": view.get("targeted_by") or [],
            "column_roles": view.get("column_roles") or {},
            "hidden_row_count": len(view.get("hidden_rows") or []),
            "auto_filter": view.get("auto_filter"),
            "error_cells": error_cells[:40],
            "error_cell_count": len(error_cells),
            "total_rows": len(view["rows"]),
        }
        result["row_blocks"] = view.get("row_blocks") or []
        result["column_blocks"] = view.get("column_blocks") or []
        # has_literal_constant/label_clusters are surfaced here, at
        # profile_table time, so the agent sees them before planning checks.
        signature_groups = [
            {"signature_id": g["signature_id"], "signature": g["signature"][:200],
             "cell_count": g["cell_count"], "sample_cell": g["sample_cell"],
             **({"has_literal_constant": True,
                 "label_cluster_count": g.get("label_cluster_count"),
                 "label_clusters": [
                     {"label": c["label"], "cell_count": c["cell_count"]}
                     for c in (g.get("label_clusters") or [])]}
                if g.get("has_literal_constant") else {})}
            for g in groups[:60]
        ]
        multi_cluster_flagged = [
            g for g in groups
            if g.get("has_literal_constant") and (g.get("label_cluster_count") or 0) >= 2]
        cluster_hint = None
        if multi_cluster_flagged:
            cluster_hint = (
                "%d Formel-Rolle(n) enthalten eine feste Zahl (z.B. einen "
                "Satz/Faktor) UND decken mehrere unterschiedlich "
                "beschriftete Zeilen-Kategorien ab (z.B. %s) — ein "
                "geprüftes Beispiel aus EINER Kategorie beweist nichts "
                "für die anderen; beim Stichproben-Plan (sample) je "
                "Kategorie mindestens ein Beispiel einplanen."
                % (len(multi_cluster_flagged),
                   ", ".join(g["signature_id"] for g in multi_cluster_flagged[:5])))
        # Formel-Rollen: every formula cell grouped by its row-relative shape.
        result["signature_groups"] = signature_groups
        result["signature_group_count"] = len(groups)
        # Nudge toward describe_table before effort is sunk into the table:
        # a high group count is a sign coverage will need labeling, not just
        # per-cell checks.
        if len(groups) > _PROFILE_HINT_THRESHOLD:
            result["hint"] = (
                "%d Formel-Rollen (signature_groups) — bei so vielen "
                "lohnt sich describe_table für Rollen, die Du nicht "
                "einzeln per calculate prüfst." % len(groups))
        if cluster_hint:
            # Never silently drop the group-count hint above — append it.
            result["hint"] = (result["hint"] + " " + cluster_hint
                              if result.get("hint") else cluster_hint)
        return result

    def find_cells(self, sheet: Optional[str] = None, formula_pattern: Any = None,
                   value: Any = None, tolerance: Any = None,
                   value_min: Any = None, value_max: Any = None,
                   column: Any = None, label_pattern: Any = None,
                   header_pattern: Any = None, has_formula: Any = None,
                   type: Any = None, row_min: Any = None, row_max: Any = None,
                   terminal_only: Any = None) -> dict[str, Any]:
        """Predicate search over cells — a real search tool, not just a formula-shape check. All predicates are optional and AND-combined."""
        sheets = [sheet] if sheet else self.sheet_names()
        if sheet and self._view(sheet) is None:
            return {"ok": False, "error": "unknown_sheet",
                    "available": self.sheet_names()}
        if not any([formula_pattern, value is not None, column,
                    label_pattern, header_pattern, has_formula is not None,
                    type, row_min is not None, row_max is not None,
                    value_min is not None, value_max is not None,
                    terminal_only]):
            return {"ok": False, "error": "missing_predicate",
                    "message": ("mindestens eines von formula_pattern, "
                                "label_pattern, header_pattern, value, "
                                "value_min/value_max, has_formula, type, "
                                "column, row_min/row_max, terminal_only "
                                "angeben.")}
        f_pattern = l_pattern = h_pattern = None
        for name, raw in (("formula_pattern", formula_pattern),
                          ("label_pattern", label_pattern),
                          ("header_pattern", header_pattern)):
            if not raw:
                continue
            try:
                compiled = re.compile(str(raw), re.IGNORECASE)
            except re.error as exc:
                return {"ok": False, "error": "invalid_pattern",
                        "field": name, "message": str(exc)[:120]}
            if name == "formula_pattern":
                f_pattern = compiled
            elif name == "label_pattern":
                l_pattern = compiled
            else:
                h_pattern = compiled
        wanted_col = str(column).upper() if column else None
        wanted_type = str(type).lower() if type else None
        tol = float(tolerance) if tolerance is not None else TOLERANCE
        graph = None
        if terminal_only:
            if self._graph is None:
                data = self._load()
                if data is not None:
                    self._graph = dependency_graph.build(data)
            graph = self._graph
        matches = []
        for sname in sheets:
            view = self._view(sname)
            if view is None:
                continue
            for row in view["rows"]:
                if row_min is not None and row["row"] < int(row_min):
                    continue
                if row_max is not None and row["row"] > int(row_max):
                    continue
                label = row.get("label")
                label_parts = row.get("label_parts") or []
                if l_pattern and not (
                        (label and l_pattern.search(label))
                        or any(l_pattern.search(p) for p in label_parts)):
                    continue
                for cell in row["cells"]:
                    if wanted_col and cell["column"] != wanted_col:
                        continue
                    if f_pattern and not (cell.get("formula")
                                        and f_pattern.search(cell["formula"])):
                        continue
                    if h_pattern and not (cell.get("header")
                                        and h_pattern.search(cell["header"])):
                        continue
                    if wanted_type and cell.get("type") != wanted_type:
                        continue
                    if has_formula is not None:
                        if bool(has_formula) != (cell.get("formula") is not None):
                            continue
                    cval = cell.get("value")
                    if value is not None:
                        if _is_number(cval) and _is_number(value):
                            if abs(float(cval) - float(value)) > tol:
                                continue
                        elif cval != value:
                            continue
                    if value_min is not None:
                        if not _is_number(cval) or float(cval) < float(value_min):
                            continue
                    if value_max is not None:
                        if not _is_number(cval) or float(cval) > float(value_max):
                            continue
                    if terminal_only:
                        ck = dependency_graph.key(sname, cell["cell"])
                        if graph is not None and graph.dependents.get(ck):
                            continue
                    matches.append({
                        "sheet": sname, "cell": cell["cell"], "label": label,
                        "label_parts": label_parts, "header": cell.get("header"),
                        "value": cval, "formula": cell.get("formula"),
                        "cross_sheet_refs": cell.get("cross_sheet_refs") or []})
        truncated = len(matches) > MAX_FIND_CELLS
        return {"ok": True, "sheet": sheet, "sheets_searched": sheets,
                "matches": matches[:MAX_FIND_CELLS],
                "returned": min(len(matches), MAX_FIND_CELLS),
                "total": len(matches), "truncated": truncated,
                "hint": ("Treffer eingrenzen (weiteres Kriterium angeben) "
                         "oder gezielt weiterprüfen." if truncated else None)}

    @staticmethod
    def _value_matches(cell_value: Any, wanted: Any) -> bool:
        if _is_number(cell_value) and _is_number(wanted):
            return abs(float(cell_value) - float(wanted)) < 1e-9
        return cell_value == wanted

    def _ensure_graph(self) -> "Optional[dependency_graph.DependencyGraph]":
        """Build-once accessor for the shared dependency graph."""
        if self._graph is None:
            data = self._load()
            if data is None:
                return None
            self._graph = dependency_graph.build(data)
        return self._graph

    def consumers_of(self, sheet: str) -> dict[str, Any]:
        """Return other sheets that consume formulas from `sheet`."""
        data = self._load()
        if data is None:
            return {"ok": False, "error": "workbook_unreadable",
                    "message": self._load_error}
        if sheet not in self.sheet_names():
            return {"ok": False, "error": "unknown_sheet",
                    "available": self.sheet_names()}
        if self._graph is None:
            self._graph = dependency_graph.build(data)
        graph = self._graph
        prefix = "%s!" % sheet
        by_consumer: "dict[str, dict[str, Any]]" = {}
        for source, dependents in graph.dependents.items():
            if not source.startswith(prefix):
                continue
            source_cell = source[len(prefix):]
            for dependent in dependents:
                dep_sheet, _, dep_cell = dependent.rpartition("!")
                if dep_sheet == sheet:
                    continue         # same-sheet reference: not a CONSUMER
                entry = by_consumer.setdefault(dep_sheet, {
                    "sheet": dep_sheet, "ref_count": 0, "examples": [],
                })
                entry["ref_count"] += 1
                if len(entry["examples"]) < MAX_CONSUMER_EXAMPLES:
                    # The consumer's own row label — how the rest of the
                    # workbook names this value is a strong identity signal.
                    entry["examples"].append({
                        "from": dependent,
                        "reads": "%s!%s" % (sheet, source_cell),
                        "consumer_label": self._row_label_of(dep_sheet, dep_cell),
                    })
        consumers = sorted(by_consumer.values(),
                           key=lambda entry: -entry["ref_count"])
        result = {"ok": True, "sheet": sheet, "consumers": consumers,
                  "consumer_count": len(consumers),
                  "formula_cells_scanned": graph.formula_cells}
        # consumer_count is built purely from resolved formula edges — a
        # formula elsewhere that couldn't be resolved never became an edge,
        # so it's surfaced separately below as a caveat, not silently missed.
        hole_hits = graph.holes_touching_sheet(sheet)
        if hole_hits:
            result["holes_relevant"] = hole_hits
            result["holes_relevant_count"] = len(hole_hits)
        return result

    def holes_touching_sheet(self, sheet: str) -> dict[str, str]:
        """See dependency_graph.DependencyGraph.holes_touching_sheet — bounded, text-only plausibility, never proof."""
        data = self._load()
        if data is None or sheet not in self.sheet_names():
            return {}
        if self._graph is None:
            self._graph = dependency_graph.build(data)
        return self._graph.holes_touching_sheet(sheet)

    def slice_from(self, cells: Any, sheet: Optional[str] = None) -> dict[str, Any]:
        """Backward slice of designated final-result cell(s): every cell that could mechanically affect them, via the shared dependency graph."""
        data = self._load()
        if data is None:
            return {"ok": False, "error": "workbook_unreadable",
                    "message": self._load_error}
        if isinstance(cells, str):
            cells = [cells]
        if not cells:
            return {"ok": False, "error": "missing_cells",
                    "message": "cells angeben: welche Zelle(n) sind das "
                               "ENDERGEBNIS (z.B. der Gebührensatz)?"}
        if self._graph is None:
            self._graph = dependency_graph.build(data)
        graph = self._graph
        roots = []
        for item in cells:
            text = str(item).strip()
            match = _CELL_RE.fullmatch(_strip_outside_quotes(text))
            if match is None:
                return {"ok": False, "error": "invalid_cell", "cell": text[:40],
                        "message": "Zelladresse erwartet, z.B. E47 oder "
                                   "'GBK 2026'!D82"}
            named = match.group("qsheet") or match.group("sheet")
            target_sheet, problem = self._resolve_sheet(named, sheet, True)
            if problem:
                return {"ok": False, "error": "unresolvable_sheet",
                        "message": _strip_pending_marker(problem)}
            roots.append(dependency_graph.key(
                target_sheet, "%s%s" % (match.group("col"), match.group("row"))))
        outcome = graph.backward_slice(roots)
        if not outcome.get("ok"):
            return {"ok": False, "error": outcome.get("reason"),
                    "visited": outcome.get("visited")}
        return {"ok": True, "roots": roots, "cells": outcome["cells"],
                "cell_count": outcome["cell_count"], "holes": outcome["holes"],
                "formula_cells_scanned": graph.formula_cells}

    def slice_groups_of(self, sheet: str, slice_cells: Any) -> "list[str]":
        """Which of `sheet`'s formula-signature groups (see sheet_json._formula_signature_groups / _group_of) intersect the given slice cells."""
        prefix = "%s!" % sheet
        group_ids = set()
        for key_str in (slice_cells or []):
            if not key_str.startswith(prefix):
                continue
            address = key_str[len(prefix):]
            group_id = self._group_of(sheet, address)
            if group_id:
                group_ids.add(group_id)
        return sorted(group_ids, key=lambda g: int(g[1:]))

    def slice_ungated_cells_of(self, sheet: str, slice_cells: Any) -> "list[str]":
        """Cells of `sheet` that lie on a backward slice (slice_from's `cells`) but carry no formula-signature group — i.e. no formula at all."""
        prefix = "%s!" % sheet
        cells = []
        for key_str in (slice_cells or []):
            if not key_str.startswith(prefix):
                continue
            address = key_str[len(prefix):]
            if self._group_of(sheet, address) is None:
                cells.append(address)
        return sorted(cells)

    # ------------------------------------------------- plan_table machinery
    #

    _COLUMN_TOKEN_RE = re.compile(r"^(?:(?P<sheet>[^!]+)!)?(?P<col>[A-Z]{1,3})$")
    _CELL_TOKEN_RE = re.compile(
        r"^(?:(?P<sheet>[^!]+)!)?(?P<col>[A-Z]{1,3})(?P<row>[1-9][0-9]{0,6})$")
    # A trailing human-readable gloss in parens, e.g. "O (AHK 2025 = AHK
    # 2024)" or "E5:E25 (AHK Anfangswerte aus externer Datei)" -- the exact
    _GLOSS_RE = re.compile(r"\s*\([^()]*\)\s*$")

    def _strip_gloss(self, text: str) -> str:
        return self._GLOSS_RE.sub("", text).strip()

    def _sheet_max_row(self, sheet: str) -> int:
        view = self._view(sheet)
        rows = (view or {}).get("rows") or []
        return max((row["row"] for row in rows), default=0)

    def expand_cell_spec(self, sheet: str, spec: Any) -> "tuple":
        """A region extent as the agent wrote it -> a concrete address set. Accepts what a human would write about a table: a range,
        a list of columns, or a single cell."""
        from openpyxl.utils import column_index_from_string, get_column_letter
        if self._view(sheet) is None:
            return None, "unbekanntes Blatt: %s" % sheet
        items: "list" = []
        if isinstance(spec, str):
            items = [part for part in spec.split(",") if part.strip()]
        elif isinstance(spec, (list, tuple)):
            for entry in spec:
                items.extend(part for part in str(entry).split(",") if part.strip())
        else:
            return None, "cells angeben (z.B. 'A6:AH118' oder ['H','L','M'])."
        if not items:
            return None, "cells ist leer."
        max_row = self._sheet_max_row(sheet)
        addresses: "set" = set()
        for raw in items:
            text = self._strip_gloss(str(raw).strip()).replace("$", "").upper()
            if not text:
                continue
            start, sep, end = text.partition(":")
            try:
                if sep:
                    s_cell = self._CELL_TOKEN_RE.match(start)
                    e_cell = self._CELL_TOKEN_RE.match(end)
                    s_col = self._COLUMN_TOKEN_RE.match(start)
                    e_col = self._COLUMN_TOKEN_RE.match(end)
                    if s_cell and e_cell:
                        c1 = column_index_from_string(s_cell.group("col"))
                        c2 = column_index_from_string(e_cell.group("col"))
                        r1, r2 = int(s_cell.group("row")), int(e_cell.group("row"))
                    elif s_col and e_col:
                        c1 = column_index_from_string(s_col.group("col"))
                        c2 = column_index_from_string(e_col.group("col"))
                        r1, r2 = 1, max_row
                    else:
                        return None, ("Bereich nicht lesbar: %s (erwartet "
                                      "'A6:AH118' oder 'AI:AK')" % text[:40])
                    if c1 > c2:
                        c1, c2 = c2, c1
                    if r1 > r2:
                        r1, r2 = r2, r1
                    for row in range(r1, r2 + 1):
                        for col in range(c1, c2 + 1):
                            addresses.add("%s%d" % (get_column_letter(col), row))
                elif self._CELL_TOKEN_RE.match(text):
                    addresses.add(text)
                elif self._COLUMN_TOKEN_RE.match(text):
                    col = self._COLUMN_TOKEN_RE.match(text).group("col")
                    for row in range(1, max_row + 1):
                        addresses.add("%s%d" % (col, row))
                else:
                    return None, ("Zell-/Bereichsangabe nicht lesbar: %s"
                                  % text[:40])
            except ValueError as exc:
                return None, "%s: %s" % (text[:40], str(exc)[:60])
        return addresses, None

    def _flow_token(self, sheet: str, key_str: str, column_level: bool) -> str:
        """A dependency-graph key -> the token vocabulary `flow` is written
        in, so declared and actual sources are compared like for like."""
        other, _, address = key_str.rpartition("!")
        if column_level:
            match = re.match(r"[A-Z]+", address)
            address = match.group(0) if match else address
        return address if other == sheet else "%s!%s" % (other, address)

    # A source token that is neither a cell nor a column, split on arithmetic
    # (the agent writes a derivation the way it reads it, e.g. "F+G -> H").
    _FLOW_ARITH_SPLIT_RE = re.compile(r"[+\-*/]")

    def _flow_source_token(self, sheet: str, raw: Any) -> "tuple":
        """One declared `flow` source -> the same vocabulary `_flow_token` emits, or (None, problem)."""
        text = self._strip_gloss(str(raw).strip()).replace("$", "")
        if not text:
            return None, None
        # A same-column range ('C8:C56') collapses to its single column, the
        # same vocabulary a register's own inputs/outputs/regions already use.
        if ":" in text and "!" not in text:
            start, _, end = text.partition(":")
            start_m = (self._CELL_TOKEN_RE.match(start)
                       or self._CELL_TOKEN_RE.match(start.upper()))
            end_m = (self._CELL_TOKEN_RE.match(end)
                     or self._CELL_TOKEN_RE.match(end.upper()))
            if start_m and end_m:
                start_col = start_m.group("col").upper()
                end_col = end_m.group("col").upper()
                if start_col == end_col:
                    return start_col, None
                return None, ("Bereich mit mehreren Spalten wird als "
                              "flow-Quelle nicht unterstützt: %s (einzelne "
                              "Spalten einzeln angeben, z.B. 'C,D')"
                              % text[:40])
        # RAW first, so a mixed-case sheet name survives verbatim; only fall
        # back to the upper-cased form for a lowercase-written ADDRESS
        match = (self._CELL_TOKEN_RE.match(text)
                 or self._COLUMN_TOKEN_RE.match(text)
                 or self._CELL_TOKEN_RE.match(text.upper())
                 or self._COLUMN_TOKEN_RE.match(text.upper()))
        if match is None:
            return None, "nicht lesbar: %s" % text[:40]
        sheet_part = match.group("sheet")
        address = match.group("col").upper() + (match.groupdict().get("row") or "")
        if not sheet_part:
            return address, None
        bare = sheet_part.strip()
        if len(bare) >= 2 and bare[0] == "'" and bare[-1] == "'":
            bare = bare[1:-1]
        resolved, problem = self._resolve_sheet(bare, sheet, allow_cross=True)
        if problem:
            return None, problem
        return self._flow_token(sheet, "%s!%s" % (resolved, address), False), None

    def verify_flow(self, sheet: str, flow: Any) -> dict[str, Any]:
        """Grade the agent's own statement of how the calculation works. `flow` is a list of 'SOURCES -> TARGET' claims (e.g. 'F,G -> H'),
        compared against the real dependency graph."""
        data = self._load()
        if data is None:
            return {"ok": False, "error": "workbook_unreadable",
                    "message": self._load_error}
        if self._view(sheet) is None:
            return {"ok": False, "error": "unknown_sheet",
                    "available": self.sheet_names()}
        if isinstance(flow, str):
            flow = [flow]
        if not flow:
            return {"ok": False, "error": "missing_flow",
                    "message": ("flow angeben: wie leitet sich diese Tabelle "
                                "her, z.B. ['F,G -> H', 'H,K -> L'].")}
        if self._graph is None:
            self._graph = dependency_graph.build(data)
        graph = self._graph
        prefix = "%s!" % sheet
        formula_cells = sorted(self._group_index(sheet))
        problems = []
        checked = []
        for raw in flow:
            text = str(raw).strip()
            if "->" not in text:
                return {"ok": False, "error": "invalid_flow_line",
                        "line": text[:60],
                        "message": ("Jede flow-Zeile hat die Form "
                                    "'QUELLEN -> ZIEL', z.B. 'F,G -> H'."
                                    + _ARGUMENT_SHAPE_RETRY_HINT)}
            left, _, right = text.partition("->")
            target = self._strip_gloss(right.strip()).replace("$", "").upper()
            # Every declared source goes through _flow_source_token, which
            # normalises it into the SAME vocabulary _flow_token emits below
            declared = set()
            source_problems = []
            for part in left.split(","):
                if not part.strip():
                    continue
                token, problem = self._flow_source_token(sheet, part)
                if token:
                    declared.add(token)
                    continue
                pieces = [p for p in self._FLOW_ARITH_SPLIT_RE.split(part)
                          if p.strip()]
                if len(pieces) > 1:
                    for piece in pieces:
                        sub_token, sub_problem = self._flow_source_token(
                            sheet, piece)
                        if sub_token:
                            declared.add(sub_token)
                        elif sub_problem:
                            source_problems.append(sub_problem)
                elif problem:
                    source_problems.append(problem)
            if not target or not declared:
                return {"ok": False, "error": "invalid_flow_line",
                        "line": text[:60],
                        "detail": source_problems[:4] or None,
                        "message": ("Quellen und Ziel dürfen nicht leer sein "
                                    "('F,G -> H')." + _ARGUMENT_SHAPE_RETRY_HINT)}
            # A range target ('H6:H118') is accepted and treated as the set
            # of formula cells inside it.
            range_cells = None
            if ":" in target:
                expanded, problem = self.expand_cell_spec(sheet, target)
                if problem:
                    return {"ok": False, "error": "invalid_flow_target",
                            "line": text[:60],
                            "message": ("Ziel nicht lesbar: %s" % problem
                                        + _ARGUMENT_SHAPE_RETRY_HINT)}
                range_cells = sorted(expanded & set(formula_cells))
                if not range_cells:
                    problems.append({
                        "line": text[:80], "kind": "target_has_no_formulas",
                        "detail": ("%s enthält keine Formelzelle — dort wird "
                                   "nichts hergeleitet." % target)})
                    continue
            # Two independent questions, kept separate: whether the target
            # resolves to real cells, and whether it has a formula at all.
            if range_cells is not None:
                targets = range_cells
            elif self._CELL_TOKEN_RE.match(target):
                # A named cell must actually HAVE a formula — otherwise its
                # refs are legitimately empty and every declared source would
                targets = [target] if target in formula_cells else []
            elif self._COLUMN_TOKEN_RE.match(target):
                targets = []
                for address in formula_cells:
                    match = re.match(r"[A-Z]+", address)
                    if match and match.group(0) == target:
                        targets.append(address)
            else:
                return {"ok": False, "error": "invalid_flow_target",
                        "line": text[:60],
                        "message": ("Ziel muss eine Spalte ('H'), eine Zelle "
                                    "('D70') oder ein Bereich ('H6:H118') "
                                    "sein, nicht '%s'." % target[:20]
                                    + _ARGUMENT_SHAPE_RETRY_HINT)}
            column_level = not any(self._CELL_TOKEN_RE.match(token)
                                   for token in declared)
            cell_level = not column_level
            if not targets:
                problems.append({
                    "line": text[:80], "kind": "target_has_no_formulas",
                    "detail": ("%s enthält keine Formelzelle — dort wird "
                               "nichts hergeleitet." % target)})
                continue
            actual: "set" = set()
            example_for: "dict[str, str]" = {}
            for address in targets:
                for ref in graph.refs.get(prefix + address, ()):  # same+cross
                    token = self._flow_token(sheet, ref, column_level)
                    actual.add(token)
                    example_for.setdefault(token, address)
            # Subset semantics, not set equality: reading more sources than
            # declared is fine, only a declared-but-unread source is flagged.
            spurious = sorted(declared - actual)
            missing = sorted(actual - declared)
            if spurious:
                problems.append({
                    "line": text[:80], "raw": text, "kind": "flow_mismatch",
                    "target": target,
                    "not_declared": missing[:8],
                    "declared_but_unread": spurious[:8],
                    "examples": {token: "%s = %s" % (
                        example_for[token],
                        (self._formula_of(sheet, example_for[token]) or "")[:60])
                        for token in missing[:3]},
                })
            else:
                checked.append({"line": text[:80], "raw": text, "target": target,
                                "sources": sorted(actual),
                                "also_reads": missing[:8],
                                "formula_cells": len(targets)})
        return {"ok": not problems, "sheet": sheet,
                "verified": checked, "problems": problems}

    # The roles a unit of a table can play. Closed and small, exactly like
    # `archetype` (which is likewise a closed enum of structural forms graded
    READING_ROLES = ("input", "component", "total", "rate", "result",
                     "control")
    # Roles whose label asserts the value is DERIVED. A unit declared one of
    # these that holds a typed constant is the "computed by hand, typed in"
    _DERIVED_ROLES = ("component", "total", "rate", "result")

    def reading_units(self, sheet: str, archetype: Any = None
                      ) -> "list[dict[str, Any]]":
        """The sheet's own semantic units — what a person reading it would call the things it contains."""
        view = self._view(sheet)
        if view is None:
            return []
        rows = sorted(view.get("rows") or [], key=lambda r: r.get("row") or 0)

        def _build(column_shaped: bool) -> "dict[str, dict[str, Any]]":
            units: "dict[str, dict[str, Any]]" = {}
            last_row: "dict[str, int]" = {}
            cluster_index: "dict[str, int]" = {}
            for row in rows:
                row_num = row.get("row")
                row_label = row.get("label")
                for cell in row.get("cells") or []:
                    value = cell.get("value")
                    if value is None or isinstance(value, str):
                        continue
                    if column_shaped:
                        col = cell.get("column") or ""
                        if not col:
                            continue
                        caption = cell.get("header")
                        prev = last_row.get(col)
                        if prev is None or (row_num is not None
                                             and row_num - prev > 1):
                            cluster_index[col] = cluster_index.get(col, -1) + 1
                        if row_num is not None:
                            last_row[col] = row_num
                        key = "%s#%d" % (col, cluster_index[col])
                    else:
                        key = str(row.get("row"))
                        caption = row_label
                    if not key or not caption:
                        continue
                    unit = units.setdefault(key, {
                        "unit": key, "kind": "column" if column_shaped else "row",
                        "caption": str(caption), "cells": [],
                        "has_formula": False, "all_typed": True})
                    unit["cells"].append(cell["cell"])
                    if cell.get("formula"):
                        unit["has_formula"] = True
                        unit["all_typed"] = False
            return units

        # Both axes always, merged — no collision (bare digit keys for rows
        # vs. "COL#index" keys for columns).
        merged: "dict[str, dict[str, Any]]" = {}
        merged.update(_build(False))
        merged.update(_build(True))
        return sorted(merged.values(), key=lambda u: u["unit"])

    def _component_equal_to_total(self, sheet: str, total_addresses: Any,
                                  of_spec: Any) -> "Optional[dict]":
        """Does the declared total read exactly what one of its declared components reads? (See the call site in verify_reading.)"""
        data = self._load()
        if data is None:
            return None
        if self._graph is None:
            self._graph = dependency_graph.build(data)
        graph = self._graph
        total_refs: "set" = set()
        for address in sorted(total_addresses):
            total_refs |= set(graph.refs.get("%s!%s" % (sheet, address)) or ())
        if not total_refs:
            return None
        components, problem = self.expand_cell_spec(sheet, of_spec)
        if problem or not components:
            return None
        for component in sorted(components):
            if component in {str(a) for a in total_addresses}:
                continue
            refs = set(graph.refs.get("%s!%s" % (sheet, component)) or ())
            if refs and refs == total_refs:
                return {"component": component, "refs": sorted(total_refs)}
        return None

    # General accounting vocabulary, not topic vocabulary — AHK/AfA/RBW
    # already exist as core.ttl classes.
    _AFA_TERMS_RE = re.compile(r"\b(afa|abschreibung)\b", re.IGNORECASE)
    _RBW_TERMS_RE = re.compile(r"\b(rbw|restbuchwert|buchwert)\b",
                              re.IGNORECASE)

    def afa_basis_conflicts(self, sheet: str, described: Any
                            ) -> "list[dict[str, Any]]":
        """Self-provable AfA-basis cross-check: does a unit the agent has itself described as depreciation read the same reference as a unit
        it separately described as Restbuchwert (RBW)? An AfA computation basing itself on RBW instead of AHK is a real, checkable defect."""
        rbw_cells: "set" = set()
        for entry in described.values():
            if self._RBW_TERMS_RE.search(str(entry.get("says") or "")):
                rbw_cells.update("%s!%s" % (sheet, c)
                                 for c in (entry.get("cells") or []))
        if not rbw_cells:
            return []
        data = self._load()
        if data is None:
            return []
        if self._graph is None:
            self._graph = dependency_graph.build(data)
        graph = self._graph
        conflicts = []
        for unit_id, entry in described.items():
            # Only defer to an earlier flag that would make this entry's own
            # AfA-vs-RBW question moot.
            if entry.get("kind_of_problem") not in (
                    None, "declared_input_is_derived"):
                continue
            # "input" is excluded deliberately — a real AfA amount is often
            # tagged input when it's a given rate, not a derived total.
            if entry.get("role") in ("rate", "total", "control"):
                continue
            if not self._AFA_TERMS_RE.search(str(entry.get("says") or "")):
                continue
            afa_cells = [c for c in (entry.get("cells") or [])
                        if ("%s!%s" % (sheet, c)) not in rbw_cells]
            if not afa_cells:
                continue
            refs: "set" = set()
            for address in afa_cells:
                refs |= set(graph.refs.get("%s!%s" % (sheet, address)) or ())
            shared = sorted(refs & rbw_cells)
            if not shared:
                continue
            rbw_unit = next(
                (u for u, e in described.items()
                 if self._RBW_TERMS_RE.search(str(e.get("says") or ""))
                 and any(("%s!%s" % (sheet, c)) in shared
                         for c in (e.get("cells") or []))), None)
            conflicts.append({"unit": unit_id, "rbw_unit": rbw_unit,
                              "shared_reference": shared})
        return conflicts

    # A label-stated percentage is the one class of "what should this be"
    # ground truth the sheet gives for free, in text, next to the formula.
    _LABEL_PERCENT_RE = re.compile(r"(\d{1,3}(?:[.,]\d+)?)\s*%")
    # Real (non-signature) formula text still has actual addresses, unlike
    # sheet_json.py's _has_literal_constant (which only sees the R1C1 shape).
    _SHEET_QUALIFIED_REF_RE = re.compile(
        r"(?:'[^']+'|[A-Za-z_][\w ]{0,60})!\$?[A-Z]{1,3}\$?\d+")
    _BARE_CELL_REF_RE = re.compile(r"\$?[A-Z]{1,3}\$?\d+")
    _RAW_LITERAL_NUMBER_RE = re.compile(
        r"(?<![A-Za-z0-9_.])\d+\.?\d*(?![A-Za-z0-9_.])")

    def literal_rate_conflicts(self, sheet: str, described: Any = None,
                               archetype: Any = None
                               ) -> "list[dict[str, Any]]":
        """Self-provable label-vs-formula-literal check: does a unit's own label state an explicit percentage that its own formula's literal
        constant disagrees with?"""
        described = dict(described or {})
        conflicts = []
        for unit in self.reading_units(sheet, archetype):
            entry = described.get(unit["unit"]) or {}
            # Same deferral list as afa_basis_conflicts: only skip when a
            # prior flag makes this entry's own label-vs-formula question moot.
            prior_kind = entry.get("kind_of_problem")
            if prior_kind not in (None, "declared_input_is_derived"):
                continue
            label = str(entry.get("real_caption") or unit["caption"] or "")
            pct_match = self._LABEL_PERCENT_RE.search(label)
            if not pct_match:
                continue
            try:
                stated = float(pct_match.group(1).replace(",", ".")) / 100.0
            except ValueError:
                continue
            if not (0 < stated <= 1):
                continue
            found_literals: "list[float]" = []
            formula_seen = False
            for address in unit["cells"]:
                formula = self._formula_of(sheet, address)
                if not formula:
                    continue
                formula_seen = True
                text = self._SHEET_QUALIFIED_REF_RE.sub(" ", formula)
                text = self._BARE_CELL_REF_RE.sub(" ", text)
                for m in self._RAW_LITERAL_NUMBER_RE.finditer(text):
                    try:
                        found_literals.append(float(m.group(0)))
                    except ValueError:
                        continue
            if not formula_seen:
                continue
            # No literal in the formula at all is not evidence of a conflict
            # — it means the rate lives in a referenced cell, not inline.
            if not found_literals:
                continue
            if any(abs(lit - stated) <= 0.0015 for lit in found_literals):
                continue
            conflicts.append({
                "unit": unit["unit"], "stated_percent": pct_match.group(0),
                "stated_fraction": stated,
                "formula_literals": sorted(set(found_literals)),
                # The unit's real full cell list, not the possibly-narrower
                # `entry.get("cells")` the model itself supplied.
                "cells": unit["cells"], "kind": unit["kind"],
                "real_caption": label})
        return conflicts

    def verify_reading(self, sheet: str, reading: Any,
                       archetype: Any = None) -> dict[str, Any]:
        """Grade the agent's label-based description of a table."""
        if self._view(sheet) is None:
            return {"ok": False, "error": "unknown_sheet",
                    "available": self.sheet_names()}
        if isinstance(reading, dict):
            reading = [reading]
        if not reading:
            return {"ok": False, "error": "missing_reading",
                    "message": ("reading angeben: je Einheit "
                                "{cells, says, role}." + _ARGUMENT_SHAPE_RETRY_HINT)}
        units = {u["unit"]: u for u in self.reading_units(sheet, archetype)}
        # A cell belongs to both its row-unit and its column-unit (reading_
        # units merges both axes) — keep every membership, not just one.
        by_cell: "dict[str, list[dict]]" = {}
        for unit in units.values():
            for address in unit["cells"]:
                by_cell.setdefault(address, []).append(unit)
        accepted, contradictions, rejected = [], [], []
        for raw in reading:
            if not isinstance(raw, dict):
                rejected.append({"entry": str(raw)[:60],
                                 "reason": "not_an_object"})
                continue
            spec = str(raw.get("cells") or "").strip()
            says = str(raw.get("says") or "").strip()
            role = str(raw.get("role") or "").strip().lower()
            of_spec = str(raw.get("of") or "").strip()
            if not spec or not says or role not in self.READING_ROLES:
                rejected.append({
                    "entry": (spec or str(raw))[:60],
                    "reason": "invalid_entry",
                    "detail": ("cells, says und role sind Pflicht; role muss "
                               "eines von %s sein." % ", ".join(self.READING_ROLES)
                               + _ARGUMENT_SHAPE_RETRY_HINT)})
                continue
            addresses, problem = self.expand_cell_spec(sheet, spec)
            if problem or not addresses:
                rejected.append({"entry": spec[:60], "reason": "unreadable_cells",
                                 "detail": problem})
                continue
            candidates: "list[dict]" = []
            for a in sorted(addresses):
                candidates.extend(by_cell.get(a, []))
            if not candidates:
                rejected.append({
                    "entry": spec[:60], "reason": "no_semantic_unit",
                    "detail": ("Dort steht keine beschriftete Zelle mit Wert "
                               "— es gibt nichts zu beschreiben.")})
                continue
            # Pick which axis (row-unit or column-unit) this declaration is
            # really about. Three signals, in priority order:
            said = says.casefold()
            def _quotes(u: dict) -> bool:
                cap = str(u["caption"]).casefold()
                return len(said) >= 4 and (said in cap or cap in said)
            quoted_candidates = [u for u in candidates if _quotes(u)]
            by_kind: "dict[str, set]" = {}
            for c in candidates:
                by_kind.setdefault(c["kind"], set()).add(c["unit"])
            # "Consistent" is really "fewest distinct units touched", not
            # "exactly one" -- a span can legitimately cross an internal
            kind_counts = {k: len(ids) for k, ids in by_kind.items()}
            ordered_kinds = sorted(kind_counts, key=lambda k: kind_counts[k])
            if quoted_candidates:
                unit = next(
                    (u for k in ordered_kinds for u in quoted_candidates
                     if u["kind"] == k),
                    quoted_candidates[0])
            elif ordered_kinds and kind_counts[ordered_kinds[0]] < (
                    kind_counts[ordered_kinds[1]] if len(ordered_kinds) > 1
                    else float("inf")):
                only_kind = ordered_kinds[0]
                unit = next(u for u in candidates if u["kind"] == only_kind)
            elif ordered_kinds:
                # Genuine tie (both axes touch the same number of distinct
                # units -- typically a single-cell spec, trivially "1 unit"
                preferred_kind = ("column" if str(archetype or "")
                                  in ("register", "allocation_matrix") else "row")
                unit = next((u for u in candidates if u["kind"] == preferred_kind),
                           candidates[0])
            else:
                unit = candidates[0]
            # QUOTE THE SHEET: the caption the agent wrote must actually occur
            # in the unit's own caption (or the reverse -- a shortened quote is
            real = str(unit["caption"]).casefold()
            quoted = len(said) >= 4 and (said in real or real in said)
            entry = {"unit": unit["unit"], "kind": unit["kind"],
                     "cells": sorted(addresses), "says": says[:120],
                     "role": role, "real_caption": unit["caption"][:120]}
            # Persist the declared components spec unconditionally for a
            # `total` entry, so a later re-grading call can reuse it.
            if role == "total" and of_spec:
                entry["of"] = of_spec[:200]
            if not quoted:
                entry["kind_of_problem"] = "says_not_in_label"
                entry["detail"] = (
                    "Deine Beschreibung steht so nicht in der Tabelle. Die "
                    "Einheit heißt dort '%s'. Beschreibe sie in den Worten "
                    "des Blatts — oder Du hast die falsche Einheit erwischt."
                    % unit["caption"][:80])
                contradictions.append(entry)
                continue
            if role == "input" and unit["has_formula"]:
                entry["kind_of_problem"] = "declared_input_is_derived"
                entry["detail"] = ("Als Eingabe beschrieben, hat aber eine "
                                   "eigene Formel — sie wird hergeleitet.")
                contradictions.append(entry)
                continue
            if role in self._DERIVED_ROLES and unit["all_typed"]:
                entry["kind_of_problem"] = "derived_but_typed"
                entry["detail"] = (
                    "Die Beschriftung sagt, dieser Wert wird BERECHNET "
                    "('%s'), aber es steht keine Formel dahinter — die Zahlen "
                    "sind eingetippt. Entweder ist es doch eine Eingabe, oder "
                    "hier wurde von Hand gerechnet: dann rechne die Werte per "
                    "calculate nach und halte eine Abweichung als Befund fest."
                    % unit["caption"][:60])
                contradictions.append(entry)
                continue
            # A total that reads exactly what one of its own declared
            # components reads cannot be the sum of them all.
            if role == "total" and of_spec:
                same_as = self._component_equal_to_total(sheet, addresses,
                                                         of_spec)
                if same_as:
                    entry["kind_of_problem"] = "total_equals_component"
                    entry["self_provable"] = True
                    entry["same_reference_as"] = same_as["component"]
                    entry["shared_reference"] = same_as["refs"]
                    entry["detail"] = (
                        "Diese Zelle ist als SUMME von %s beschrieben, liest "
                        "aber genau dasselbe wie ihr eigener Bestandteil %s "
                        "(%s). Eine Summe kann nicht identisch mit einem "
                        "einzelnen ihrer Bestandteile sein — die übrigen "
                        "fehlen dann. Das ist AUF DIESEM BLATT nachweisbar: "
                        "es hängt nicht davon ab, was in einem anderen Blatt "
                        "steht, und eine Enthaltung mit Verweis auf ein nicht "
                        "erreichbares Blatt löst es nicht auf."
                        % (of_spec[:40], same_as["component"],
                           ", ".join(same_as["refs"])[:60]))
                    contradictions.append(entry)
                    continue
            accepted.append(entry)
        described = {e["unit"] for e in accepted} | {
            e["unit"] for e in contradictions}
        return {"ok": True, "sheet": sheet,
                "accepted": accepted, "contradictions": contradictions,
                "rejected": rejected,
                "coverage": {
                    "described": len(described), "units_total": len(units),
                    "unit_kind": "column" if str(archetype or "") in
                                 ("register", "allocation_matrix") else "row",
                    "undescribed": [u["unit"] for u in units.values()
                                    if u["unit"] not in described][:20]}}

    def verify_expected_flow(self, sheet: str, expected_flow: Any
                             ) -> dict[str, Any]:
        """Grade what the labels demand — the normative twin of verify_flow."""
        graded = self.verify_flow(sheet, expected_flow)
        if graded.get("error"):
            return graded

        def enrich(target: Any) -> dict[str, Any]:
            facts = self.cell_facts(str(target), sheet)
            if not facts.get("ok"):
                return {}
            return {"label": facts.get("label"),
                    "label_parts": facts.get("label_parts") or [],
                    "target_formula": facts.get("formula"),
                    "target_value": facts.get("value")}

        contradictions = []
        for problem in graded.get("problems", []):
            entry = {"line": problem.get("line"), "raw": problem.get("raw"),
                     "target": problem.get("target"),
                     "expected_sources": problem.get("declared_but_unread"),
                     "actually_reads": problem.get("not_declared"),
                     "examples": problem.get("examples")}
            if problem.get("kind") == "target_has_no_formulas":
                # Interesting here in a way it never is for `flow`: the
                # labels say this cell is derived, yet it holds no formula.
                entry["kind"] = "expected_derivation_missing"
                entry["detail"] = problem.get("detail")
            else:
                entry["kind"] = "expected_flow_contradicted"
            entry.update(enrich(problem.get("target")))
            contradictions.append(entry)
        return {"ok": True, "sheet": sheet,
                "consistent": graded.get("verified", []),
                "contradictions": contradictions}

    def bulk_impact(self, cells: Any, result_cells: Any,
                    sheet: Optional[str] = None) -> dict[str, Any]:
        """`trace_impact` for many cells at once — 'of these 200 cells, which reach the result?', the one question that lets the agent decide
        what to sample instead of walking every cell individually."""
        outcome = self.slice_from(result_cells, sheet)
        if not outcome.get("ok"):
            return outcome
        target_sheet = sheet
        addresses, problem = self.expand_cell_spec(target_sheet, cells) \
            if target_sheet else (None, "sheet angeben.")
        if problem:
            return {"ok": False, "error": "invalid_cells", "message": problem}
        on_slice = {k[len(target_sheet) + 1:] for k in outcome["cells"]
                    if k.startswith("%s!" % target_sheet)}
        # A hole ANYWHERE on the slice, or one whose text plausibly names this
        # sheet, means "no path found" is not proof for this sheet.
        holes = bool(outcome.get("holes")) or bool(
            self.holes_touching_sheet(target_sheet))
        # Intentionally NOT gated_formula_cells() here — a cell flagged
        # error-valued still needs an impact verdict of its own.
        formula_cells = set(self._group_index(target_sheet))
        verdicts = {}
        for address in sorted(addresses & formula_cells):
            if address in on_slice:
                verdicts[address] = "ja"
            else:
                verdicts[address] = "unklar" if holes else "nein"
        counts = {"ja": 0, "nein": 0, "unklar": 0}
        for value in verdicts.values():
            counts[value] += 1
        return {"ok": True, "sheet": target_sheet, "impact": verdicts,
                "counts": counts, "result_cells": outcome["roots"],
                "holes_qualify_answer": holes,
                "message": ("%d von %d Formelzellen erreichen das benannte "
                            "Ergebnis%s." % (
                                counts["ja"], len(verdicts),
                                " (Rest 'unklar': unauflösbare Formeln könnten "
                                "einen Weg verbergen)" if holes else ""))}

    _ARCHETYPES = ("register", "rollforward", "derivation_chain",
                   "allocation_matrix", "summary_link")

    def archetype_support(self, sheet: str, archetype: str) -> dict[str, Any]:
        """Is the agent's declared calculation MORPHOLOGY consistent with the sheet's structure? One cheap, computable predicate per archetype."""
        archetype = str(archetype or "").strip().lower()
        if archetype not in self._ARCHETYPES:
            return {"ok": False, "error": "unknown_archetype",
                    "available": list(self._ARCHETYPES)}
        view = self._view(sheet)
        if view is None:
            return {"ok": False, "error": "unknown_sheet",
                    "available": self.sheet_names()}
        groups = self.groups_of(sheet)
        formula_cells = self._group_index(sheet)
        blocks = self.blocks_of(sheet)
        cross = self._cross_ref_cells_of(sheet)
        total = len(formula_cells) or 1
        data = self._load()
        if self._graph is None and data is not None:
            self._graph = dependency_graph.build(data)
        prefix = "%s!" % sheet
        block_crossing = 0
        if self._graph is not None:
            for address in formula_cells:
                own = self._block_of(sheet, address)
                if own is None:
                    continue
                for ref in self._graph.refs.get(prefix + address, ()):
                    if not ref.startswith(prefix):
                        continue
                    other = self._block_of(sheet, ref[len(prefix):])
                    if other is not None and other != own:
                        block_crossing += 1
                        break
        rows_per_group = (total / len(groups)) if groups else 0
        # BIAS: "not clearly CONTRADICTED", never "positively classified".
        # These predicates exist to catch confident nonsense (a rollforward
        supported, detail = True, ""
        if archetype == "rollforward":
            # Zero detected blocks is unknown, not disproof — a sheet with
            # no row_blocks detected still may genuinely be a rollforward.
            supported = (not blocks) or block_crossing > 0
            detail = ("Fortschreibung erwartet, dass sich Perioden aufeinander "
                      "beziehen (Anfang_t = Schluss_t-1); gefunden: %d Blöcke, "
                      "%d block-übergreifende Formelzellen%s."
                      % (len(blocks), block_crossing,
                         " (ohne erkannte Blöcke ist das kein Gegenbeweis)"
                         if not blocks else ""))
        elif archetype == "register":
            supported = rows_per_group >= 1.5
            detail = ("Ein Register wiederholt Rollen über viele Zeilen; "
                      "gefunden: %d Formelzellen auf %d Rollen (%.1f je "
                      "Rolle)." % (total, len(groups), rows_per_group))
        elif archetype == "derivation_chain":
            supported = not (total > 200 and rows_per_group >= 10)
            detail = ("Eine Herleitungskette hat viele verschiedene Schritte "
                      "statt einer über hunderte Zeilen wiederholten Rolle; "
                      "gefunden: %d Formelzellen auf %d Rollen (%.1f je "
                      "Rolle)." % (total, len(groups), rows_per_group))
        elif archetype == "allocation_matrix":
            supported = len(groups) >= 2
            detail = ("Eine Verteilungsmatrix summiert über beide Achsen und "
                      "braucht dafür mehr als eine Formel-Rolle; gefunden: "
                      "%d Rollen, %d Blöcke." % (len(groups), len(blocks)))
        else:                                        # summary_link
            # Counts EXTERNAL-workbook links too, unlike _cross_ref_cells_of
            # (which excludes them because they need no allow_cross to
            linked = set(cross)
            for row in (view.get("rows") or []):
                for cell in row["cells"]:
                    if cell.get("formula") and (cell.get("cross_sheet_refs") or []):
                        linked.add(cell["cell"])
            supported = total > 0 and (len(linked) / total) >= 0.2
            detail = ("Ein Übersichts-/Verknüpfungsblatt liest überwiegend "
                      "andere Blätter/Dateien; gefunden: %d von %d "
                      "Formelzellen mit Querbezug (%.0f%%)."
                      % (len(linked), total, 100.0 * len(linked) / total))
        return {"ok": True, "sheet": sheet, "archetype": archetype,
                "supported": supported, "detail": detail}

    def describe_table(self, sheet: str, parts: Any) -> dict[str, Any]:
        """Attach semantic names to formula-signature groups without recalculating them."""
        view = self._view(sheet)
        if view is None:
            return {"ok": False, "error": "unknown_sheet",
                    "available": self.sheet_names()}
        groups = {g["signature_id"]: g for g in (view.get("signature_groups") or [])}
        if not groups:
            return {"ok": False, "error": "no_formulas",
                    "message": "Dieses Blatt hat keine Formelzellen zu beschreiben."}
        if not parts:
            return {"ok": False, "error": "missing_parts",
                    "message": ("mindestens einen Teil angeben: group_ids "
                                "(aus profile_table) + label.")}
        described = []
        for part in parts:
            if not isinstance(part, dict):
                return {"ok": False, "error": "invalid_part",
                        "message": "jeder Teil ist ein Objekt mit group_ids und label."}
            label = str(part.get("label") or "").strip()
            if not label:
                return {"ok": False, "error": "missing_label", "part": part}
            group_ids = part.get("group_ids") or []
            resolved = []
            for group_id in group_ids:
                group_id = str(group_id)
                if group_id not in groups:
                    return {"ok": False, "error": "unknown_group_id",
                            "group_id": group_id,
                            "available": sorted(groups, key=lambda g: int(g[1:]))}
                resolved.append(group_id)
            if not resolved:
                return {"ok": False, "error": "missing_group_ids", "label": label}
            described.append({"label": label[:400], "group_ids": resolved})
        return {"ok": True, "sheet": sheet, "described": described,
                "signature_group_count": len(groups)}

    # ------------------------------------------------------------ calculator

    def _resolve_sheet(self, name: Any, default_sheet: Optional[str],
                       allow_cross: bool) -> "tuple[Optional[str], Optional[str]]":
        """(resolved sheet, problem). Handles quoted names, trailing spaces, case differences, and an unquoted multi-word sheet name whose
        internal spaces were stripped before reaching here."""
        if name is None:
            if default_sheet is not None:
                return default_sheet, None
            return None, ("Blattangabe fehlt — in der Querbezugs-Phase jede "
                          "Zelle qualifizieren, z.B. 'Anla'!L34.")
        wanted = str(name)
        candidates = self.sheet_names()
        resolved = None
        if wanted in candidates:
            resolved = wanted
        else:
            matches = [c for c in candidates
                       if c.strip().casefold() == wanted.strip().casefold()]
            if len(matches) == 1:
                resolved = matches[0]
        if resolved is None:
            # `_strip_outside_quotes` (used upstream by cell_facts/
            # trace_impact/calculate) strips spaces from an unquoted
            # multi-word sheet name before it ever reaches here — this
            # fallback compares candidates the same way, space-stripped.
            stripped_wanted = wanted.replace(" ", "").casefold()
            space_matches = [c for c in candidates
                             if c.replace(" ", "").casefold() == stripped_wanted]
            if len(space_matches) == 1:
                resolved = space_matches[0]
        if resolved is None:
            return None, "unbekanntes Blatt '%s'" % wanted[:40]
        if not allow_cross and default_sheet is not None and resolved != default_sheet:
            # A cross-reference into a sheet that is ALREADY CLOSED is fully
            # checkable immediately — it does not have to wait for the
            # cross-sheet phase.
            if resolved in getattr(self, "_closed_sheets", ()):
                return resolved, None
            # Same "name the remedy, don't just reject" shape as
            # structural_column_target/note_claim_unverified.
            return None, (_CROSS_SHEET_PENDING +
                          "Querbezug auf '%s' — Querbezüge auf ein noch "
                          "nicht abgeschlossenes Blatt sind erst in der "
                          "Querbezugs-Phase nach Abschluss aller Tabellen "
                          "prüfbar (auf ein bereits GESCHLOSSENES Blatt "
                          "wäre die Prüfung sofort möglich). Eine Notiz "
                          "allein genügt NICHT, um dies in den Prüf-Gates "
                          "(z.B. sample_not_representative) als abgedeckt "
                          "zu zählen — rufe stattdessen record_abstention "
                          "mit dieser Zelle (oder ihrer Formel-Rolle per "
                          "group_ids) auf, nachdem calculate() versucht "
                          "wurde; das zählt als Abdeckung und wird in der "
                          "Querbezugs-Phase regulär nachgeholt."
                          % resolved)
        return resolved, None

    def _range_values(self, match: "re.Match", default_sheet: Optional[str],
                      allow_cross: bool, inputs: "list[str]",
                      problems: "list[dict]",
                      structural_refs: "Optional[list[str]]" = None,
                      subtotal: bool = False,
                      excluded_out: "Optional[list[str]]" = None) -> "list[float]":
        """Numeric values of one range; non-numeric/blank members are skipped (Excel aggregate semantics)."""
        from openpyxl.utils import column_index_from_string, get_column_letter
        sheet, problem = self._resolve_sheet(
            match.group("qsheet") or match.group("sheet"),
            default_sheet, allow_cross)
        if problem:
            # Carry the cross-sheet-pending fact as a flag and store only
            # clean text, so nothing can leak the internal marker.
            problems.append({
                "cell": match.group(0)[:40],
                "problem": _strip_pending_marker(problem),
                "cross_sheet_pending": _is_cross_sheet_pending(problem)})
            return []
        c1 = column_index_from_string(match.group(3))
        c2 = column_index_from_string(match.group(5))
        r1, r2 = int(match.group(4)), int(match.group(6))
        if c1 > c2 or r1 > r2:
            raise ValueError("Bereich rückwärts: %s" % match.group(0)[:40])
        values = []
        sheet_values = self._sheet_values(sheet)
        hidden = self._hidden_rows(sheet) if subtotal else set()
        formulas = self._sheet_formulas(sheet) if subtotal else {}
        for row in range(r1, r2 + 1):
            if subtotal and row in hidden:
                if excluded_out is not None:
                    excluded_out.append("Zeile %d (ausgeblendet)" % row)
                continue
            for col in range(c1, c2 + 1):
                address = "%s%d" % (get_column_letter(col), row)
                if subtotal and "SUBTOTAL" in (formulas.get(address) or "").upper():
                    if excluded_out is not None:
                        excluded_out.append("%s (SUBTOTAL)" % address)
                    continue
                if structural_refs is not None and self._column_role(sheet, address):
                    structural_refs.append("%s!%s" % (sheet, address))
                    continue
                value = sheet_values.get(address)
                # Deterministic value-propagation — see RunState.corrected_values.
                qualified = "%s!%s" % (sheet, address)
                correction = getattr(self, "_corrected_values", None)
                correction = correction.get(qualified) if correction else None
                if correction is not None and _is_number(correction.get("value")):
                    self._corrected_used.append({
                        "cell": qualified,
                        "original": value,
                        "corrected": correction["value"],
                        "reason": correction.get("reason"),
                    })
                    value = correction["value"]
                if _is_number(value):
                    values.append(float(value))
                    inputs.append(qualified)
        return values

    def _range_cells(self, match: "re.Match", default_sheet: Optional[str],
                     allow_cross: bool) -> "tuple[Optional[list], Optional[str]]":
        """Every cell of one range, in row-major order, raw — no numeric filtering, blanks stay None. Used by SUMIF/SUMIFS to align a
        criteria range against a sum range cell-by-cell."""
        from openpyxl.utils import column_index_from_string, get_column_letter
        sheet, problem = self._resolve_sheet(
            match.group("qsheet") or match.group("sheet"), default_sheet, allow_cross)
        if problem:
            return None, _strip_pending_marker(problem)
        c1 = column_index_from_string(match.group(3))
        c2 = column_index_from_string(match.group(5))
        r1, r2 = int(match.group(4)), int(match.group(6))
        if c1 > c2 or r1 > r2:
            raise ValueError("Bereich rückwärts: %s" % match.group(0)[:40])
        sheet_values = self._sheet_values(sheet)
        cells = []
        for row in range(r1, r2 + 1):
            for col in range(c1, c2 + 1):
                address = "%s%d" % (get_column_letter(col), row)
                value = sheet_values.get(address)
                # Same correction-substitution as _range_values above, for
                # SUMIF/SUMIFS' own range walk.
                qualified = "%s!%s" % (sheet, address)
                correction = getattr(self, "_corrected_values", None)
                correction = correction.get(qualified) if correction else None
                if correction is not None and _is_number(correction.get("value")):
                    self._corrected_used.append({
                        "cell": qualified,
                        "original": value,
                        "corrected": correction["value"],
                        "reason": correction.get("reason"),
                    })
                    value = correction["value"]
                cells.append({"sheet": sheet, "address": address,
                             "value": value})
        return cells, None

    def _matches_criteria(self, value: Any, criteria: Any) -> bool:
        """SUMIF/SUMIFS criteria matching. Reuses `_eval_compare`'s exact equality semantics (numeric tolerance, case-insensitive text)."""
        op, operand = "=", criteria
        if isinstance(criteria, str):
            match = _CRITERIA_OP_RE.match(criteria.strip())
            if match:
                op, operand = match.group(1), match.group(2).strip()
        if isinstance(operand, str):
            try:
                operand = float(operand)
            except ValueError:
                pass
        left, right = value, operand
        if left is None and right is None:
            left = right = 0.0
        elif left is None:
            left = "" if isinstance(right, str) else 0.0
        elif right is None:
            right = "" if isinstance(left, str) else 0.0
        if op in ("=", "<>"):
            if _is_number(left) and _is_number(right):
                equal = abs(float(left) - float(right)) <= TOLERANCE
            else:
                equal = str(left).strip().casefold() == str(right).strip().casefold()
            return equal if op == "=" else not equal
        if not (_is_number(left) and _is_number(right)):
            return False
        left_n, right_n = float(left), float(right)
        if op == "<":
            return left_n < right_n
        if op == ">":
            return left_n > right_n
        if op == "<=":
            return left_n <= right_n
        return left_n >= right_n

    # --------------------------------------------------- lazy AST evaluator
    #

    def _call_name(self, node: "ast.Call") -> Optional[str]:
        return node.func.id if isinstance(node.func, ast.Name) else None

    def _call_str_arg(self, node: "ast.Call") -> str:
        """Return the string argument of a synthetic cell or range call."""
        if node.args and isinstance(node.args[0], ast.Constant) and isinstance(
                node.args[0].value, str):
            return node.args[0].value
        raise _CalcError({"ok": False, "error": "invalid_expression",
                          "message": "Interner Fehler beim Verarbeiten eines Zellbezugs."})

    def _describe_node(self, node: "ast.AST", default_sheet: Optional[str],
                       allow_cross: bool) -> str:
        """Human-readable label for an error message: the sheet-qualified cell address when the node is one, else the raw expression text."""
        if isinstance(node, ast.Call) and self._call_name(node) == _CELL_WRAPPER:
            address_text = self._call_str_arg(node)
            match = _CELL_RE.fullmatch(address_text)
            if match is not None:
                sheet, problem = self._resolve_sheet(
                    match.group("qsheet") or match.group("sheet"),
                    default_sheet, allow_cross)
                if not problem:
                    return "%s!%s%s" % (sheet, match.group("col"), match.group("row"))
            return address_text
        if isinstance(node, ast.Call) and self._call_name(node) == _RANGE_WRAPPER:
            return self._call_str_arg(node)
        try:
            return ast.unparse(node)[:60]
        except Exception:
            return "<Ausdruck>"

    def _resolve_cell_raw(self, address_text: str, default_sheet: Optional[str],
                          allow_cross: bool, inputs: "list[str]") -> Any:
        """Sheet-resolve + structural-column check + raw value lookup for one cell reference (address_text is exactly what _transliterate()
        emitted as the CELL(...) wrapper's string argument)."""
        match = _CELL_RE.fullmatch(address_text)
        if match is None:
            raise _CalcError({"ok": False, "error": "invalid_expression",
                              "message": ("Interner Fehler bei Zellbezug '%s'."
                                          % address_text[:40])})
        sheet, problem = self._resolve_sheet(
            match.group("qsheet") or match.group("sheet"), default_sheet, allow_cross)
        if problem:
            # A reference into a not-yet-closed sheet gets its own code and
            # wording — it's a timing problem, not a numeric one.
            if _is_cross_sheet_pending(problem):
                raise _CalcError({
                    "ok": False,
                    "error": "cross_sheet_not_yet_available",
                    "cells": [{"cell": address_text[:40],
                               "problem": _strip_pending_marker(problem)}],
                    "message": (
                        "Nicht Deine Hypothese ist das Problem, sondern der "
                        "Zeitpunkt: Der Querbezug zeigt auf ein Blatt, das "
                        "noch nicht abgeschlossen ist. Deine Hypothese kann "
                        "völlig richtig sein — formuliere sie NICHT um. "
                        "Halte sie per record_abstention mit dieser Zelle "
                        "fest (das zählt als Abdeckung) und prüfe exakt "
                        "diese Hypothese in der Querbezugs-Phase erneut, "
                        "sobald alle Blätter abgeschlossen sind.")})
            raise _CalcError({"ok": False, "error": "cells_not_numeric",
                              "cells": [{"cell": address_text[:40],
                                         "problem": _strip_pending_marker(problem)}],
                              "message": "Bezüge nicht auflösbar — Hypothese prüfen."})
        address = "%s%s" % (match.group("col"), match.group("row"))
        role = self._column_role(sheet, address)
        if role:
            raise _CalcError({"ok": False, "error": "structural_column_input",
                              "cells": ["%s!%s" % (sheet, address)],
                              "message": ("Diese Zelle(n) sind strukturell "
                                          "(Index/Zähler/Schlüssel), kein "
                                          "Geschäftswert — als Rechen-Eingabe "
                                          "nicht sinnvoll. Andere Spalte "
                                          "derselben Zeile prüfen.")})
        value = self._sheet_values(sheet).get(address)
        if isinstance(value, bool):
            value = None      # Excel boolean cells: out of scope, treat as blank
        qualified = "%s!%s" % (sheet, address)
        # Deterministic value-propagation (see RunState.corrected_values):
        # once a cell is proven wrong with a server-computed correction,
        # a later expression reading it as an input gets that value instead.
        correction = getattr(self, "_corrected_values", None)
        correction = correction.get(qualified) if correction else None
        if correction is not None and _is_number(correction.get("value")):
            self._corrected_used.append({
                "cell": qualified,
                "original": value,
                "corrected": correction["value"],
                "reason": correction.get("reason"),
            })
            value = correction["value"]
        inputs.append(qualified)
        return value

    def _require_number(self, value: Any, node: "ast.AST", default_sheet: Optional[str],
                        allow_cross: bool) -> float:
        """Require a numeric value for arithmetic and aggregate operations."""
        if not _is_number(value):
            label = self._describe_node(node, default_sheet, allow_cross)
            # A genuinely blank operand gets its own actionable message,
            # naming the remedy instead of just rejecting the call.
            if value is None:
                raise _CalcError({
                    "ok": False, "error": "cells_not_numeric",
                    "cells": [{"cell": label, "problem": "leer"}],
                    "message": (
                        "%s ist LEER und kann arithmetisch nicht verwendet "
                        "werden. Wiederhole NICHT denselben Ausdruck — "
                        "ersetze diesen Bezug durch das Literal 0, wenn die "
                        "leere Zelle fachlich 0 bedeutet (z.B. '0+L14' statt "
                        "'H14+L14'), oder prüfe eine andere Hypothese."
                        % label)})
            # A cell that already displays one of Excel's own error tokens
            # is a third distinct case from "blank" above — the cell is
            # known-broken, not a symptom of the model's own hypothesis.
            if _is_known_error_literal(value):
                raise _CalcError({
                    "ok": False, "error": "cells_not_numeric",
                    "cells": [{"cell": label, "problem": str(value)}],
                    "message": (
                        "%s zeigt bereits den Excel-Fehler %s — das ist "
                        "eine BEKANNTE kaputte Zelle, kein Rechenfehler "
                        "Deiner Hypothese. Eine andere Formel oder ein "
                        "anderer Ausdruck macht diese Zelle nicht "
                        "rechenbar. Nicht weiter mit neuen Ausdrücken "
                        "versuchen, die über diese Zelle rechnen — "
                        "dokumentiere sie (und alle davon abhängigen "
                        "Zellen zusammen, Regel 2) EINMAL mit "
                        "record_finding und prüfe stattdessen eine andere "
                        "Zelle." % (label, str(value)))})
            raise _CalcError({"ok": False, "error": "cells_not_numeric",
                              "cells": [{"cell": label,
                                         "problem": _describe_cell(value)}],
                              "message": ("Diese Zellen sind nicht numerisch "
                                          "oder unbekannt — Hypothese prüfen.")})
        return float(value)

    def _truthy(self, value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if _is_number(value):
            return value != 0
        if isinstance(value, str):
            return value.strip().casefold() not in ("", "falsch", "false", "0")
        return False

    def _eval(self, node: "ast.AST", default_sheet: Optional[str], allow_cross: bool,
             inputs: "list[str]", subtotal_excluded: "list[str]") -> Any:
        """Evaluate one AST node to a raw Python value (float or str) — the single recursive core of the calculator engine."""
        if isinstance(node, ast.Expression):
            return self._eval(node.body, default_sheet, allow_cross, inputs, subtotal_excluded)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool):
                raise _CalcError({"ok": False, "error": "invalid_expression",
                                  "message": "Nicht unterstütztes Literal im Ausdruck."})
            if isinstance(node.value, (int, float)):
                return float(node.value)
            if isinstance(node.value, str):
                return node.value
            raise _CalcError({"ok": False, "error": "invalid_expression",
                              "message": "Nicht unterstütztes Literal im Ausdruck."})
        if isinstance(node, ast.UnaryOp):
            operand = self._require_number(
                self._eval(node.operand, default_sheet, allow_cross, inputs,
                          subtotal_excluded), node.operand, default_sheet, allow_cross)
            if isinstance(node.op, ast.USub):
                return -operand
            if isinstance(node.op, ast.UAdd):
                return operand
            raise _CalcError({"ok": False, "error": "invalid_expression",
                              "message": "Nicht unterstützter unärer Operator."})
        if isinstance(node, ast.BinOp):
            left = self._require_number(
                self._eval(node.left, default_sheet, allow_cross, inputs,
                          subtotal_excluded), node.left, default_sheet, allow_cross)
            right = self._require_number(
                self._eval(node.right, default_sheet, allow_cross, inputs,
                          subtotal_excluded), node.right, default_sheet, allow_cross)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right     # ZeroDivisionError bubbles to calculate()
            raise _CalcError({"ok": False, "error": "invalid_expression",
                              "message": "Nicht unterstützter Operator."})
        if isinstance(node, ast.Compare):
            return self._eval_compare(node, default_sheet, allow_cross, inputs,
                                      subtotal_excluded)
        if isinstance(node, ast.Call):
            return self._eval_call(node, default_sheet, allow_cross, inputs,
                                   subtotal_excluded)
        raise _CalcError({"ok": False, "error": "invalid_expression",
                          "message": ("Erlaubt: Zahlen, Zelladressen, Text in "
                                      "Anführungszeichen, + - * / (), Vergleiche "
                                      "(=, <>, <, >, <=, >=), SUMME/SUM, "
                                      "MITTELWERT/AVERAGE, MIN, MAX, RUNDEN/"
                                      "ROUND, ABS, WENN/IF, UND/AND, ODER/OR, "
                                      "NICHT/NOT, SUBTOTAL/TEILERGEBNIS, "
                                      "SUMMEWENN/SUMIF, "
                                      "SUMMEWENNS/SUMIFS.")})

    def _eval_compare(self, node: "ast.Compare", default_sheet: Optional[str],
                      allow_cross: bool, inputs: "list[str]",
                      subtotal_excluded: "list[str]") -> bool:
        if len(node.ops) != 1 or len(node.comparators) != 1:
            raise _CalcError({"ok": False, "error": "invalid_expression",
                              "message": ("Nur einfache Vergleiche (a=b) werden "
                                          "unterstützt, keine verketteten "
                                          "(a=b=c).")})
        left = self._eval(node.left, default_sheet, allow_cross, inputs, subtotal_excluded)
        right = self._eval(node.comparators[0], default_sheet, allow_cross, inputs,
                           subtotal_excluded)
        # A blank cell inside a comparison reads as Excel would: 0 against a
        # number, "" against text — the same blank used arithmetically is
        # still a hard error (see _require_number).
        if left is None and right is None:
            left = right = 0.0
        elif left is None:
            left = "" if isinstance(right, str) else 0.0
        elif right is None:
            right = "" if isinstance(left, str) else 0.0
        op = node.ops[0]
        if isinstance(op, (ast.Eq, ast.NotEq)):
            if _is_number(left) and _is_number(right):
                equal = abs(float(left) - float(right)) <= TOLERANCE
            else:
                # Excel's own = / <> are case-insensitive on text.
                equal = str(left).strip().casefold() == str(right).strip().casefold()
            return equal if isinstance(op, ast.Eq) else not equal
        if isinstance(op, (ast.Lt, ast.Gt, ast.LtE, ast.GtE)):
            if not (_is_number(left) and _is_number(right)):
                raise _CalcError({"ok": False, "error": "invalid_comparison",
                                  "message": ("<, >, <=, >= sind nur für Zahlen "
                                              "unterstützt, nicht für Text. Für "
                                              "Text nur = oder <> verwenden.")})
            left_n, right_n = float(left), float(right)
            if isinstance(op, ast.Lt):
                return left_n < right_n
            if isinstance(op, ast.Gt):
                return left_n > right_n
            if isinstance(op, ast.LtE):
                return left_n <= right_n
            return left_n >= right_n
        raise _CalcError({"ok": False, "error": "invalid_comparison",
                          "message": "Nicht unterstützter Vergleichsoperator."})

    def _eval_call(self, node: "ast.Call", default_sheet: Optional[str],
                   allow_cross: bool, inputs: "list[str]",
                   subtotal_excluded: "list[str]") -> Any:
        name = self._call_name(node)
        if name is None:
            raise _CalcError({"ok": False, "error": "invalid_expression",
                              "message": "Nicht unterstützter Funktionsaufruf."})
        if name == _CELL_WRAPPER:
            return self._resolve_cell_raw(self._call_str_arg(node), default_sheet,
                                          allow_cross, inputs)
        if name == _RANGE_WRAPPER:
            # Reached only when a range appears somewhere OTHER than a direct
            # aggregate-function argument (comparison operand, IF branch/
            raise _CalcError({"ok": False, "error": "range_outside_function",
                              "message": ("Bereiche (E9:E18) nur innerhalb von "
                                          "SUMME/MITTELWERT/MIN/MAX/SUBTOTAL "
                                          "verwenden.")})
        canonical = _FUNC_ALIASES.get(name)
        if canonical is None:
            raise _CalcError({"ok": False, "error": "unknown_function",
                              "function": name, "allowed": sorted(set(_FUNC_ALIASES))})
        if canonical == "IF":
            if len(node.args) != 3:
                raise _CalcError({"ok": False, "error": "invalid_expression",
                                  "message": ("WENN/IF erwartet genau 3 "
                                              "Argumente: Bedingung, Dann-Wert, "
                                              "Sonst-Wert.")})
            condition = self._truthy(self._eval(
                node.args[0], default_sheet, allow_cross, inputs, subtotal_excluded))
            branch = node.args[1] if condition else node.args[2]
            # Lazy: the untaken branch's subtree is never visited or
            # validated, matching Excel's own IF short-circuit.
            return self._eval(branch, default_sheet, allow_cross, inputs, subtotal_excluded)
        if canonical in ("AND", "OR"):
            if not node.args:
                raise _CalcError({"ok": False, "error": "empty_function", "function": name})
            # Eager, unlike IF: real Excel computes every argument of
            # AND()/OR() regardless of the outcome.
            values = [self._truthy(self._eval(arg, default_sheet, allow_cross,
                                              inputs, subtotal_excluded))
                     for arg in node.args]
            return all(values) if canonical == "AND" else any(values)
        if canonical == "NOT":
            if len(node.args) != 1:
                raise _CalcError({"ok": False, "error": "invalid_expression",
                                  "message": "NICHT/NOT erwartet genau 1 Argument."})
            return not self._truthy(self._eval(
                node.args[0], default_sheet, allow_cross, inputs, subtotal_excluded))
        if canonical in ("SUMIF", "SUMIFS"):
            return self._eval_conditional_aggregate(
                canonical, node.args, default_sheet, allow_cross, inputs,
                subtotal_excluded)
        return self._eval_aggregate(canonical, node.args, default_sheet, allow_cross,
                                    inputs, subtotal_excluded)

    def _range_arg_match(self, node: "ast.AST") -> "re.Match":
        """A SUMIF/SUMIFS range argument must be a genuine RANGE(...) — unlike a plain aggregate's arguments, a bare cell or scalar here is rejected."""
        if not (isinstance(node, ast.Call) and self._call_name(node) == _RANGE_WRAPPER):
            raise _CalcError({"ok": False, "error": "invalid_expression",
                              "message": ("SUMIF/SUMIFS erwarten hier einen "
                                          "Zellbereich (z.B. E9:E18), keinen "
                                          "einzelnen Wert.")})
        match = _RANGE_RE.match(self._call_str_arg(node))
        if match is None:
            raise _CalcError({"ok": False, "error": "invalid_expression",
                              "message": "Ungültiger Bereich in SUMIF/SUMIFS."})
        return match

    def _eval_conditional_aggregate(self, canonical: str, arg_nodes: "list[ast.AST]",
                                    default_sheet: Optional[str], allow_cross: bool,
                                    inputs: "list[str]",
                                    subtotal_excluded: "list[str]") -> float:
        """SUMIF/SUMIFS — Excel's conditional-range aggregation. Argument shape genuinely differs from every other aggregate here (multiple
        criteria range/value pairs plus a sum range), so it gets its own dedicated parser rather than reusing _eval_aggregate."""
        if canonical == "SUMIF":
            if len(arg_nodes) not in (2, 3):
                raise _CalcError({"ok": False, "error": "invalid_expression",
                                  "message": ("SUMIF/SUMMEWENN erwartet 2 oder "
                                              "3 Argumente: Bereich; Kriterium; "
                                              "[Summenbereich].")})
            sum_range_node = arg_nodes[2] if len(arg_nodes) == 3 else arg_nodes[0]
            criteria_pairs = [(arg_nodes[0], arg_nodes[1])]
        else:
            if len(arg_nodes) < 3 or len(arg_nodes) % 2 == 0:
                raise _CalcError({"ok": False, "error": "invalid_expression",
                                  "message": ("SUMIFS/SUMMEWENNS erwartet "
                                              "Summenbereich, dann Kriterien-"
                                              "bereich/Kriterium-Paare.")})
            sum_range_node = arg_nodes[0]
            criteria_pairs = list(zip(arg_nodes[1::2], arg_nodes[2::2]))

        criteria_ranges = []
        for range_node, criteria_node in criteria_pairs:
            match = self._range_arg_match(range_node)
            cells, problem = self._range_cells(match, default_sheet, allow_cross)
            if problem:
                raise _CalcError({"ok": False, "error": "invalid_expression",
                                  "message": problem})
            criteria_ranges.append(cells)
        sum_match = self._range_arg_match(sum_range_node)
        sum_cells, problem = self._range_cells(sum_match, default_sheet, allow_cross)
        if problem:
            raise _CalcError({"ok": False, "error": "invalid_expression",
                              "message": problem})

        length = len(sum_cells)
        for cells in criteria_ranges:
            if len(cells) != length:
                raise _CalcError({"ok": False, "error": "range_shape_mismatch",
                                  "message": ("SUMIF/SUMIFS: Kriterienbereich(e) "
                                              "und Summenbereich müssen gleich "
                                              "groß sein.")})

        # Criteria values are themselves evaluated (a cell ref, a literal
        # number, or a literal string like ">100") via the ordinary evaluator.
        criteria_values = [self._eval(criteria_node, default_sheet, allow_cross,
                                      inputs, subtotal_excluded)
                          for _range_node, criteria_node in criteria_pairs]

        total = 0.0
        for i in range(length):
            if not all(self._matches_criteria(cells[i]["value"], value)
                      for cells, value in zip(criteria_ranges, criteria_values)):
                continue
            sum_cell = sum_cells[i]
            if self._column_role(sum_cell["sheet"], sum_cell["address"]):
                raise _CalcError({"ok": False, "error": "structural_column_input",
                                  "cells": ["%s!%s" % (sum_cell["sheet"],
                                                       sum_cell["address"])],
                                  "message": ("Diese Zelle(n) sind strukturell "
                                              "(Index/Zähler/Schlüssel), kein "
                                              "Geschäftswert — als Rechen-"
                                              "Eingabe nicht sinnvoll.")})
            value = sum_cell["value"]
            if _is_number(value):
                total += float(value)
                inputs.append("%s!%s" % (sum_cell["sheet"], sum_cell["address"]))
                for cells in criteria_ranges:
                    inputs.append("%s!%s" % (cells[i]["sheet"], cells[i]["address"]))
        return total

    def _eval_aggregate(self, name: str, arg_nodes: "list[ast.AST]",
                        default_sheet: Optional[str], allow_cross: bool,
                        inputs: "list[str]", subtotal_excluded: "list[str]") -> float:
        """SUM/AVG/MIN/MAX/ROUND/TRUNC/ROUNDUP/INT/ABS/SUBTOTAL, fed by AST argument nodes rather than a raw text split."""
        args = list(arg_nodes)
        subtotal_code = None
        if name == "SUBTOTAL":
            if not args:
                raise _CalcError({"ok": False, "error": "empty_function",
                                  "function": "SUBTOTAL"})
            code_node = args[0]
            if not (isinstance(code_node, ast.Constant)
                    and isinstance(code_node.value, (int, float))
                    and not isinstance(code_node.value, bool)):
                raise _CalcError({"ok": False, "error": "subtotal_code_missing",
                                  "message": ("SUBTOTAL erwartet als erstes "
                                              "Argument eine Funktionsnummer, "
                                              "z.B. SUBTOTAL(9;Q8:Q67).")})
            subtotal_code = int(code_node.value) % 100
            if subtotal_code not in (1, 4, 5, 9):
                raise _CalcError({"ok": False, "error": "subtotal_code_unsupported",
                                  "code": int(code_node.value),
                                  "message": ("Nur SUBTOTAL-Codes 1 (Mittelwert), "
                                              "4 (Max), 5 (Min) und 9 (Summe) "
                                              "werden nachgerechnet.")})
            args = args[1:]
        if not args:
            raise _CalcError({"ok": False, "error": "empty_function", "function": name})
        values: "list[float]" = []
        for arg in args:
            if isinstance(arg, ast.Call) and self._call_name(arg) == _RANGE_WRAPPER:
                range_text = self._call_str_arg(arg)
                match = _RANGE_RE.match(range_text)
                problems: "list[dict]" = []
                structural_refs: "list[str]" = []
                try:
                    range_values = self._range_values(
                        match, default_sheet, allow_cross, inputs, problems,
                        structural_refs, subtotal=(name == "SUBTOTAL"),
                        excluded_out=subtotal_excluded)
                except ValueError as exc:
                    raise _CalcError({"ok": False, "error": "invalid_expression",
                                      "detail": str(exc)[:120]})
                if structural_refs:
                    raise _CalcError({"ok": False, "error": "structural_column_input",
                                      "cells": structural_refs,
                                      "message": ("Diese Zelle(n) sind "
                                                  "strukturell (Index/Zähler/"
                                                  "Schlüssel), kein "
                                                  "Geschäftswert — als Rechen-"
                                                  "Eingabe nicht sinnvoll. "
                                                  "Andere Spalte derselben "
                                                  "Zeile prüfen.")})
                if problems:
                    # Same split as _resolve_cell_raw above: a range reaching
                    # into a not-yet-closed sheet is a timing problem, not a
                    # numeric one.
                    pending = [p for p in problems
                               if p.get("cross_sheet_pending")]
                    if pending and len(pending) == len(problems):
                        raise _CalcError({
                            "ok": False,
                            "error": "cross_sheet_not_yet_available",
                            "cells": problems,
                            "message": (
                                "Nicht Deine Hypothese ist das Problem, "
                                "sondern der Zeitpunkt: Der Bereich greift "
                                "auf ein noch nicht abgeschlossenes Blatt "
                                "zu. Formuliere die Hypothese NICHT um — "
                                "halte sie per record_abstention fest und "
                                "prüfe genau sie in der Querbezugs-Phase "
                                "erneut.")})
                    raise _CalcError({"ok": False, "error": "cells_not_numeric",
                                      "cells": problems,
                                      "message": ("Bezüge nicht auflösbar — "
                                                  "Hypothese prüfen.")})
                values.extend(range_values)
            elif (name in ("SUM", "AVG", "MIN", "MAX")
                  and isinstance(arg, ast.Call)
                  and self._call_name(arg) == _CELL_WRAPPER):
                # A scalar cell reference given to one of these four
                # aggregate functions gets the same lenient Excel semantics
                # as a range member: silently skipped if non-numeric.
                raw = self._resolve_cell_raw(self._call_str_arg(arg),
                                             default_sheet, allow_cross, inputs)
                if _is_number(raw):
                    values.append(float(raw))
            else:
                values.append(self._require_number(
                    self._eval(arg, default_sheet, allow_cross, inputs,
                              subtotal_excluded), arg, default_sheet, allow_cross))
        if name == "SUBTOTAL":
            if subtotal_code == 1 and not values:
                raise _CalcError({"ok": False, "error": "empty_aggregate",
                                  "message": "Keine numerischen Werte im Bereich."})
            return {9: lambda v: sum(v),
                   1: lambda v: sum(v) / len(v),
                   4: lambda v: max(v) if v else 0.0,
                   5: lambda v: min(v) if v else 0.0}[subtotal_code](values)
        if name == "SUM":
            return sum(values)
        if name == "AVG":
            if not values:
                raise _CalcError({"ok": False, "error": "empty_aggregate",
                                  "message": "Keine numerischen Werte im Bereich."})
            return sum(values) / len(values)
        if name == "MIN":
            return min(values)
        if name == "MAX":
            return max(values)
        if name == "ABS":
            return abs(values[0])
        if name == "INT":
            import math
            return float(math.floor(values[0]))
        if name in ("TRUNC", "ROUNDUP"):
            digits = values[1] if len(values) > 1 else 0.0
            return (_excel_trunc(values[0], digits) if name == "TRUNC"
                   else _excel_roundup(values[0], digits))
        digits = values[1] if len(values) > 1 else 0.0        # ROUND
        return _excel_round(values[0], digits)

    def calculate(self, sheet: Optional[str], expression: Any,
                  compare_to: Any = None, check: Any = None,
                  target_role: Any = None,
                  allow_cross: bool = False,
                  closed_sheets: "Optional[set]" = None,
                  corrected_values: "Optional[dict]" = None) -> dict[str, Any]:
        """Evaluate one model-supplied expression against cached workbook values."""
        # Fresh per call, matching the lazy-cache-on-self pattern already
        # used throughout this class.
        self._closed_sheets = frozenset(closed_sheets or ())
        # Deterministic value-propagation — see RunState.corrected_values.
        self._corrected_values = corrected_values or {}
        self._corrected_used: "list[dict]" = []
        if not expression or not isinstance(expression, str):
            return {"ok": False, "error": "missing_expression"}
        check_name = str(check).strip() if check else ""
        if compare_to is not None and not check_name:
            return {"ok": False, "error": "missing_check_name",
                    "message": ("Jede verglichene Berechnung braucht check: "
                                "WAS wird geprüft, in Fachsprache — z.B. "
                                "'Gesamtkosten = Summe der Kostenblöcke'.")}
        role_report = str(target_role).strip() if target_role else ""
        # A live run sent target_role="rate" repeatedly, always rejected:
        # the model reused `reading.role` vocabulary here by mistake. Map
        # those roles onto the one valid business-value value instead of
        # rejecting every occurrence.
        _READING_ROLE_ALIASES = {
            "input": "business_value", "component": "business_value",
            "total": "business_value", "rate": "business_value",
            "result": "business_value", "control": "business_value",
        }
        role_report = _READING_ROLE_ALIASES.get(role_report, role_report)
        if compare_to is not None and role_report not in ("business_value", "structural"):
            return {"ok": False, "error": "missing_target_role",
                    "message": ("Jede verglichene Berechnung braucht "
                                "target_role: ist die Zielzelle ein "
                                "Geschäftswert oder strukturell (Index/"
                                "Zähler/Schlüssel)? Nur genau zwei Werte "
                                "sind gültig: \"business_value\" oder "
                                "\"structural\" (Du hast %r geschickt — "
                                "das ist plan_table/reading.role-"
                                "Vokabular, nicht dieser Parameter)."
                                % (target_role,))}
        text = _strip_outside_quotes(expression.strip()).replace(";", ",")
        if text.startswith("="):
            text = text[1:]
        shown = expression.strip()[:120]
        # Defined-name resolution: the model often copies a real formula
        # verbatim, including a workbook-level defined name — substitute
        # its resolved numeric value so the expression stays parseable.
        if sheet is not None:
            view = self._view(sheet)
            for entry in (view or {}).get("defined_names") or []:
                if entry.get("unresolved") or not _is_number(entry.get("value")):
                    continue
                name_re = re.compile(r"\b%s\b" % re.escape(entry["name"]),
                                     re.IGNORECASE)
                text = name_re.sub(repr(float(entry["value"])), text)
        # Whole-column refs resolve against the ROW OF THE TARGET CELL, which
        # is the row the reproduced formula lives in.
        implicit_rewrites: "list[str]" = []
        if _WHOLE_COL_RE.search(text):
            row_context = None
            if compare_to is not None:
                probe = _CELL_RE.fullmatch(
                    _strip_outside_quotes(str(compare_to).strip()))
                if probe is not None:
                    row_context = probe.group("row")
            if row_context is None:
                return {"ok": False, "error": "implicit_intersection_needs_target",
                        "expression": shown,
                        "message": ("Ganzspalten-Bezüge (E:E) lösen sich über "
                                    "die ZEILE der Zielzelle auf. Ohne "
                                    "compare_to fehlt diese Zeile — Ziel "
                                    "angeben oder Zellbezug ausschreiben.")}
            text, implicit_rewrites = _apply_implicit_intersection(
                text, row_context)
            if _WHOLE_COL_RE.search(text):
                return {"ok": False, "error": "whole_column_unsupported",
                        "expression": shown,
                        "message": ("Dieser Ganzspalten-Bezug ist hier nicht "
                                    "unterstützt: innerhalb einer Funktion "
                                    "(SUMME(E:E)) meint er die GANZE Spalte, "
                                    "und mehrspaltige Formen (E:F) sind "
                                    "mehrdeutig. Konkreten Bereich angeben, "
                                    "z.B. SUMME(E9:E18). Das ist eine Grenze "
                                    "des Rechners, KEIN Defekt der Tabelle.")}
        inputs: "list[str]" = []
        subtotal_excluded: "list[str]" = []
        try:
            tree = ast.parse(_transliterate(text), mode="eval")
            computed = self._eval(tree, sheet, allow_cross, inputs, subtotal_excluded)
        except _CalcError as exc:
            payload = dict(exc.payload)
            payload.setdefault("expression", shown)
            return payload
        except ZeroDivisionError:
            return {"ok": False, "error": "division_by_zero",
                    "expression": shown}
        except (SyntaxError, TypeError, ValueError) as exc:
            # Deliberately not special-cased for external-reference tokens —
            # considered and reverted, since the underlying parse failure
            # needs the same generic remedy either way.
            return {"ok": False, "error": "invalid_expression",
                    "expression": shown, "detail": str(exc)[:120],
                    "message": ("Erlaubt: Zahlen, Zelladressen, Text in "
                                "Anführungszeichen, + - * / (), Vergleiche "
                                "(=, <>, <, >, <=, >=), SUMME/SUM, "
                                "MITTELWERT/AVERAGE, MIN, MAX, RUNDEN/ROUND, "
                                "ABS, WENN/IF, UND/AND, ODER/OR, NICHT/NOT, "
                                "SUBTOTAL/TEILERGEBNIS, SUMMEWENN/SUMIF, "
                                "SUMMEWENNS/SUMIFS.")}
        if computed is None:
            # A third position of the same blank-cell family: a bare cell
            # reference used as the WHOLE expression bypasses
            # _require_number entirely and lands here instead.
            touched = list(dict.fromkeys(inputs))
            blank = touched[0] if len(touched) == 1 else None
            return {
                "ok": False, "error": "invalid_expression", "expression": shown,
                "cells": ([{"cell": blank, "problem": "leer"}] if blank else []),
                "message": (
                    "%s LEER — der Ausdruck ergibt damit gar keinen Wert. "
                    "Wiederhole NICHT denselben Ausdruck. Eine leere Zelle hat "
                    "keine Formel, wird also von der Abdeckungsprüfung nie "
                    "verlangt und muss nicht geprüft werden. Brauchst Du sie "
                    "als EINGABE einer anderen Hypothese, schreibe dort das "
                    "Literal 0 statt des Bezugs."
                    % ("%s ist" % blank if blank
                       else "Die verwendete(n) Zelle(n) sind"))}
        if isinstance(computed, bool) or not isinstance(computed, (int, float, str)):
            # A bare comparison/AND/OR/NOT at the TOP level evaluates to a
            # bool, not a number or text — nothing meaningful to compare
            return {"ok": False, "error": "invalid_expression", "expression": shown,
                    "message": ("Der Ausdruck ergibt keinen Zahl- oder "
                                "Text-Wert — Hypothese prüfen.")}
        if isinstance(computed, int):
            computed = float(computed)   # one numeric type downstream

        unique_inputs = list(dict.fromkeys(inputs))
        # Never-silent, informational only — mirrors implicit_intersection/
        # subtotal_excluded: does not change `matched`, only surfaces the fact.
        tainted_inputs = []
        for reference in unique_inputs:
            ref_sheet, _, ref_address = reference.rpartition("!")
            blocking = self._taint_chain(ref_sheet or sheet, ref_address)
            if blocking:
                tainted_inputs.append({"cell": reference,
                                       "depends_on_unresolved_name": blocking})
        result = {
            "ok": True,
            "sheet": sheet,
            "expression": shown,
            "check": check_name[:160] or None,
            "inputs": unique_inputs[:MAX_RECORDED_INPUTS],
            "input_count": len(unique_inputs),
            "computed": computed,
            "exploratory": compare_to is None,
            "tolerance": TOLERANCE,
        }
        if implicit_rewrites:
            # never a silent reinterpretation: the agent sees the substitution
            result["implicit_intersection"] = implicit_rewrites
            result["implicit_intersection_note"] = (
                "Ganzspalten-Bezüge wurden nach Excel-Regel auf die Zeile der "
                "Zielzelle aufgelöst. Das ist gültiges Excel — allein diese "
                "Schreibweise ist KEIN Defekt.")
        if subtotal_excluded:
            # Same discipline as implicit_intersection: an exclusion the agent
            # cannot see is an exclusion it cannot reason about.
            result["subtotal_excluded"] = subtotal_excluded[:40]
            result["subtotal_excluded_count"] = len(subtotal_excluded)
            result["subtotal_note"] = (
                "SUBTOTAL überspringt ausgeblendete Zeilen und Zellen, die "
                "selbst SUBTOTAL enthalten — genau wie Excel. Die "
                "übersprungenen Positionen stehen oben. Das ist gültiges "
                "Excel-Verhalten, KEIN Defekt der Tabelle.")
        if self._corrected_used:
            # Never-silent, additive — mirrors tainted_inputs' own placement.
            # Unlike tainted_inputs, this substitutes a real value, so a
            # downstream reader needs to know it happened.
            result["corrected_inputs_used"] = list(self._corrected_used)
            result["corrected_inputs_note"] = (
                "Diese Eingabe(n) wurden NICHT mit dem in der Datei "
                "gespeicherten Wert gerechnet, sondern mit dem bereits "
                "nachgewiesenen KORRIGIERTEN Wert aus einem früheren Befund "
                "(record_finding/impact_values) — die Datei selbst enthält "
                "an dieser Stelle nachweislich einen falschen Wert. Weicht "
                "das Ergebnis oben von der Zielzelle ab, pflanzt sich der "
                "Fehler hierher fort; ein Treffer beweist NUR, dass diese "
                "Zelle den Fehler korrekt NICHT übernimmt.")
        if tainted_inputs:
            result["tainted_inputs"] = tainted_inputs
            result["tainted_inputs_note"] = (
                "Diese Eingabe(n) hängen (direkt oder über ihre eigene "
                "Formel) von einem bereits als nicht auflösbar bekannten "
                "definierten Namen ab — ihr aktueller Wert kann ein "
                "stillschweigender Ersatzwert sein (z.B. IFERROR(...;0)), "
                "keine echte Zahl. Das Ergebnis oben reproduziert die "
                "Tabelle korrekt (matched bleibt unverändert), sagt aber "
                "NICHTS darüber aus, ob dieser Ersatzwert fachlich "
                "vertretbar ist — das ist Deine Einschätzung, nicht die "
                "des Rechners.")
        if compare_to is None:
            result["note"] = ("Nur Berechnung, kein Vergleich — wird NICHT "
                              "als Prüfergebnis gewertet.")
            return result
        target_text = _strip_outside_quotes(str(compare_to).strip())
        target_match = _CELL_RE.fullmatch(target_text)
        if target_match is None:
            return {"ok": False, "error": "invalid_target",
                    "cell": str(compare_to)[:40],
                    "message": ("compare_to als Zelladresse angeben — in der "
                                "Querbezugs-Phase qualifiziert, z.B. "
                                "'GBK_1+2'!E46.")}
        target_sheet, problem = self._resolve_sheet(
            target_match.group("qsheet") or target_match.group("sheet"),
            sheet, allow_cross)
        if problem:
            return {"ok": False, "error": "invalid_target",
                    "cell": str(compare_to)[:40],
                    "message": _strip_pending_marker(problem)}
        target_address = "%s%s" % (target_match.group("col"),
                                   target_match.group("row"))
        target_key = "%s!%s" % (target_sheet, target_address)
        if target_key in unique_inputs:
            # A plain "correct the expression" reads as universally
            # actionable, but for a pure external-workbook link there is no
            # expression to correct — name record_abstention instead.
            target_formula = self._formula_of(target_sheet, target_address)
            if target_formula and dependency_graph._EXTERNAL_RE.search(
                    target_formula):
                return {"ok": False, "error": "target_in_expression",
                        "cell": target_key,
                        "message": (
                            "Die Zielzelle darf nicht Teil ihrer eigenen "
                            "Herleitung sein — 'X-Y = X' ist nie eine "
                            "sinnvolle Hypothese, auch nicht als Ersatz für "
                            "eine echte Prüfung. %s verweist auf eine "
                            "externe Arbeitsmappe und kann nicht "
                            "nachgebaut werden — das ist kein Grund für "
                            "einen Selbstvergleich, sondern für "
                            "record_abstention mit dieser Zelle (ein "
                            "Berechnungsversuch — auch dieser hier — zählt "
                            "bereits als Nachweis dafür)." % target_key)}
            return {"ok": False, "error": "target_in_expression",
                    "cell": target_key,
                    "message": ("Die Zielzelle darf nicht Teil ihrer eigenen "
                                "Herleitung sein — 'X-Y = X' ist nie eine "
                                "sinnvolle Hypothese. Ausdruck oder Ziel "
                                "korrigieren.")}
        # One-hop circularity: the check directly above only catches the
        # target's own address appearing literally in the expression — this
        # also catches testing it via a different cell whose real formula
        # reads the target right back.
        target_key_normalized = dependency_graph.key(target_sheet, target_address)
        for ref in unique_inputs:
            ref_sheet, ref_sep, ref_address = ref.rpartition("!")
            if not ref_sep:
                continue
            ref_formula = self._formula_of(ref_sheet, ref_address)
            if not ref_formula:
                continue
            # Quoted unconditionally (not "%s!%s") — _SHEET_PART's bare-
            # identifier branch rejects spaces/special characters, which a
            # real sheet name may contain.
            ref_cell_match = _CELL_RE.fullmatch("'%s'!%s" % (ref_sheet, ref_address))
            if ref_cell_match is None:
                continue
            ref_names = {item["name"]: item for item in
                        (self._view(ref_sheet) or {}).get("defined_names") or []}
            ref_refs, ref_problem = dependency_graph._refs_of(
                ref_formula, ref_sheet, int(ref_cell_match.group("row")),
                ref_cell_match.group("col"), ref_names)
            if ref_problem is None and target_key_normalized in ref_refs:
                return {"ok": False, "error": "target_in_expression_indirect",
                        "cell": target_key, "via": ref,
                        "message": (
                            "Die Zielzelle darf nicht Teil ihrer eigenen "
                            "Herleitung sein — auch nicht INDIREKT: Dein "
                            "Ausdruck liest %s, aber die ECHTE Formel von "
                            "%s ('%s') liest ihrerseits die Zielzelle %s "
                            "zurück. Das ist ein Ringschluss ('X über eine "
                            "Zelle prüfen, die von X abhängt') und kein "
                            "gültiger Test, selbst wenn er rechnerisch "
                            "aufgeht. Prüfe stattdessen die ECHTE Herleitung "
                            "der Zielzelle direkt (%s)." % (
                                ref, ref, ref_formula[:80], target_key,
                                target_key))}
        detected_role = self._column_role(target_sheet, target_address)
        if detected_role:
            disagreement = role_report == "business_value"
            return {"ok": False, "error": "structural_column_target",
                    "cell": target_key, "role": detected_role,
                    # loggable evidence when the model's own self-report
                    # ("business_value") disagreed with the independent
                    "self_report_disagreed": disagreement,
                    "message": ("Diese Spalte ist strukturell (z.B. ein "
                                "fortlaufender Index/Zähler), kein "
                                "Geschäftswert — als Vergleichsziel nicht "
                                "sinnvoll. Suche die tatsächliche Kennzahl "
                                "in einer anderen Spalte derselben Zeile."
                                + _STRUCTURAL_ABSTENTION_HINT)}
        if role_report == "structural":
            # the agent's OWN admission that this isn't a business quantity
            # — proceeding would be self-contradictory; the deterministic
            return {"ok": False, "error": "structural_column_target",
                    "cell": target_key, "role": "structural (self-reported)",
                    "message": ("Du hast diese Zelle selbst als strukturell "
                                "eingestuft (kein Geschäftswert) — dann ist "
                                "sie kein sinnvolles Vergleichsziel. Suche "
                                "die tatsächliche Kennzahl in einer anderen "
                                "Spalte derselben Zeile. FALLS diese Zelle "
                                "tatsächlich ein prüfbarer Geschäftswert ist "
                                "(z.B. eine Kontrollsumme, die eine echte "
                                "Bilanzidentität abbildet — 'diese "
                                "Komponenten sollten sich zu X aufsummieren' "
                                "— und keine reine Index-/Zählerspalte), "
                                "ist target_role='business_value' der "
                                "richtige Selbstbericht dafür."
                                + _STRUCTURAL_ABSTENTION_HINT)}
        target_value = self._sheet_values(target_sheet).get(target_address)
        target_is_text = isinstance(target_value, str)
        target_is_number = _is_number(target_value)
        if not target_is_number and not target_is_text:
            # A genuinely blank target (no cached value AND no formula) is a
            # DIFFERENT situation from the general target_not_numeric case
            if target_value is None and self._formula_of(
                    target_sheet, target_address) is None:
                return {"ok": False, "error": "target_blank_no_formula",
                        "cell": target_key,
                        "message": (
                            "Diese Zelle ist leer UND hat keine Formel — es "
                            "gibt nichts, womit man sie vergleichen könnte. "
                            "Sie zählt NICHT zu den Formelzellen, die eine "
                            "Prüfung verlangen (nur Zellen MIT Formel "
                            "werden gezählt). Versuche NICHT erneut, diese "
                            "Zelle als Vergleichsziel zu prüfen — falls du "
                            "sie als EINGABE in einer anderen Formel "
                            "brauchst, verwende dort einfach den Literalwert "
                            "0.")}
            return {"ok": False, "error": "target_not_numeric",
                    "cell": target_key,
                    "problem": _describe_cell(target_value)}
        computed_is_text = isinstance(computed, str)
        if computed_is_text != target_is_text:
            # The expression resolved to a NUMBER but the target holds TEXT,
            # or vice versa — distinct from a real divergence (the shapes
            if target_is_text and _is_known_error_literal(target_value):
                # The target itself already displays a known Excel error —
                # the SAME live-observed waste _require_number's own error-
                return {"ok": False, "error": "type_mismatch",
                        "cell": target_key,
                        "computed_type": "Zahl", "target_type": "Text",
                        "message": (
                            "Die Zielzelle %s zeigt bereits den Excel-Fehler "
                            "%s — das ist eine BEKANNTE kaputte Zelle, kein "
                            "Zeichen für eine falsche Hypothese. Keine neue "
                            "Formel wird sie vergleichbar machen. Nicht "
                            "erneut mit anderen Ausdrücken versuchen — "
                            "dokumentiere sie (und alle davon abhängigen "
                            "Zellen zusammen, Regel 2) EINMAL mit "
                            "record_finding und prüfe stattdessen eine "
                            "andere Zelle." % (target_key, str(target_value)))}
            return {"ok": False, "error": "type_mismatch",
                    "cell": target_key,
                    "computed_type": "Text" if computed_is_text else "Zahl",
                    "target_type": "Text" if target_is_text else "Zahl",
                    "message": ("Berechnetes Ergebnis (%s) und Zielzelle (%s) "
                                "haben unterschiedlichen Typ — Hypothese "
                                "prüfen." % (
                                    "Text" if computed_is_text else "Zahl",
                                    "Text" if target_is_text else "Zahl"))}
        if target_is_text:
            # Text outcome (e.g. a selection formula's literal branch, "-" /
            # "Fehler"): case-insensitive equality, same as Excel's own =/<>
            difference = None
            matched = (str(computed).strip().casefold()
                      == str(target_value).strip().casefold())
        else:
            difference = computed - float(target_value)
            matched = abs(difference) <= TOLERANCE
        # Is the TARGET derived, or a given input? An input cell has no
        # derivation to reproduce, which makes the two outcomes asymmetric:
        target_is_input = not self._has_formula(target_sheet, target_address)
        # Formula-shape awareness: calculate() only ever checked whether the
        # model's expression produces the right number, never whether it
        # actually resembles the target's real derivation.
        target_formula = self._formula_of(target_sheet, target_address)
        target_is_external_link = bool(
            target_formula and _is_pure_external_link(target_formula))
        formula_shape_caveat = False
        formula_shape_note = None
        formula_shape_partial_match = False
        formula_shape_partial_note = None
        divergence_unrelated = False
        divergence_unrelated_note = None
        # Self-confirmation (see _normalize_formula_text): does this
        # "hypothesis" simply restate the target's own formula? A cell
        # always equals its own formula, so this proves nothing.
        reproduces_formula = False
        if target_formula and not target_is_external_link:
            model_text = _normalize_formula_text(text)
            real_body = (target_formula[1:] if target_formula.startswith("=")
                         else target_formula)
            if _normalize_formula_text(real_body) == model_text:
                reproduces_formula = True
            else:
                try:
                    resolved, _ = _apply_implicit_intersection(
                        real_body, target_match.group("row"))
                except Exception:
                    resolved = None
                if resolved and _normalize_formula_text(resolved) == model_text:
                    reproduces_formula = True
        reproduces_formula_note = None
        if reproduces_formula and matched:
            reproduces_formula_note = (
                "ACHTUNG — dieser Treffer ist KEIN Nachweis: Dein Ausdruck "
                "ist Zeichen für Zeichen die EIGENE Formel der Zielzelle. "
                "Eine Zelle stimmt IMMER mit ihrer eigenen Formel überein, "
                "unabhängig davon, ob diese Formel fachlich richtig ist — "
                "die Übereinstimmung war also von vornherein garantiert und "
                "sagt über die Richtigkeit NICHTS aus. Bestätigt ist damit "
                "nur, dass der gespeicherte Wert zur Formel passt (kein "
                "eingefrorener Altwert). Für einen echten Nachweis leite die "
                "erwartete Rechnung aus dem ZEILENLABEL her (Regel 1) und "
                "prüfe DIESE — weicht sie ab, ist die Frage, ob Dein "
                "Verständnis oder die Formel falsch ist, und "
                "target_formula_column_outlier hilft Dir dabei.")
        elif reproduces_formula and not matched:
            reproduces_formula_note = (
                "Der Ausdruck ist die eigene Formel der Zielzelle und "
                "trifft den gespeicherten Wert TROTZDEM nicht — die Datei "
                "enthält an dieser Stelle offenbar einen nicht "
                "nachgerechneten oder eingefrorenen Wert. Das ist ein "
                "Datei-Mangel, der per record_finding(scope='blatt') "
                "festgehalten werden sollte.")
        # Column-signature outlier: the deliberate mirror of the
        # `target_is_input` asymmetry below — that rule says a divergence
        # against an input disproves only the hypothesis; this says a
        # divergence against a formula cell that is a lone outlier among
        # its column siblings is evidence about the formula.
        column_outlier = None
        if target_formula and not target_is_external_link:
            column_outlier = self._column_signature_profile(
                target_sheet, target_address)
        # Range self-containment: does the target's own real formula match
        # `SUM(range)/N` where `range` contains one of its own subtotal
        # rows — a legitimate double-count correction, not a defect?
        range_containment = None
        if target_formula and not target_is_external_link:
            range_containment = self._range_self_containment_evidence(
                target_sheet, target_address)
        if target_formula and not target_is_external_link:
            target_names = {
                item["name"]: item for item in
                (self._view(target_sheet) or {}).get("defined_names") or []}
            real_refs, real_problem = dependency_graph._refs_of(
                target_formula, target_sheet,
                int(target_match.group("row")), target_match.group("col"),
                target_names)
            model_refs, model_problem = dependency_graph._refs_of(
                text, target_sheet,
                int(target_match.group("row")), target_match.group("col"),
                target_names)
            if (matched and real_problem is None and model_problem is None
                    and real_refs and model_refs
                    and not (real_refs & model_refs)):
                formula_shape_caveat = True
                formula_shape_note = (
                    "Der Ausdruck trifft die Zielzelle rechnerisch "
                    "(Differenz innerhalb der Toleranz), verweist aber auf "
                    "KEINE einzige Zelle, die auch die tatsächliche Formel "
                    "der Zielzelle referenziert — ein Zufallstreffer ist "
                    "möglich. matched bleibt unverändert (die "
                    "Übereinstimmung ist real), das hier ist ein Hinweis, "
                    "keine Widerlegung. Prüfe target_formula und "
                    "bestätige, dass Dein Ausdruck sie wirklich abbildet, "
                    "bevor Du dies als sichere Bestätigung wertest.")
            elif (matched and real_problem is None and model_problem is None
                    and real_refs and model_refs
                    and real_refs != model_refs):
                # A weaker sibling of the caveat above: the two reference
                # sets overlap but aren't equal.
                formula_shape_partial_match = True
                formula_shape_partial_note = (
                    "Der Ausdruck trifft die Zielzelle rechnerisch, "
                    "referenziert aber einen ANDEREN Zellbereich als die "
                    "tatsächliche Formel (teilweise überlappend, nicht "
                    "identisch) — z.B. eine Teilmenge eines SUMME-"
                    "Bereichs, die hier zufällig dieselbe Summe ergibt, "
                    "weil die fehlenden Zellen leer sind. matched bleibt "
                    "unverändert; prüfe target_formula und bestätige den "
                    "vollen Bereich, bevor Du dies als vollständig "
                    "abgesicherte Bestätigung wertest.")
            elif (not matched and real_problem is None and model_problem is None
                    and real_refs and model_refs
                    and not (real_refs & model_refs)):
                # Divergence-side mirror: the two caveats above only ever
                # fire on matched=True — the identical ref-overlap check
                # applies just as well to a divergence.
                divergence_unrelated = True
                divergence_unrelated_note = (
                    "Diese Abweichung beweist NICHTS über die Zielzelle: "
                    "Dein Ausdruck verweist auf KEINE einzige Zelle, die "
                    "auch die tatsächliche Formel der Zielzelle (%s) "
                    "referenziert — Du hast eine andere, unabhängige "
                    "Hypothese getestet, nicht die echte Formel. "
                    "target_formula zeigt Dir die echte Formel; prüfe DIESE "
                    "(oder ihre Herleitung aus dem Zeilenlabel), bevor Du "
                    "einen record_finding(scope='kalkulation') auf dieser "
                    "Zelle festhältst — sonst beschreibst Du versehentlich "
                    "Deine eigene, bereits widerlegte Hypothese als "
                    "Formel-Fehler." % target_formula)
        # PARALLEL BLOCKS: a sheet may repeat the same calculation for several
        # mutually exclusive variants (Leonberg `Tabelle1 (2)`: the same fee
        target_block = self._block_of(target_sheet, target_address)
        target_group_id = self._group_of(target_sheet, target_address)
        input_blocks = set()
        for reference in unique_inputs:
            ref_sheet, _, ref_address = reference.rpartition("!")
            block = self._block_of(ref_sheet or target_sheet, ref_address)
            if block is not None:
                input_blocks.add(block)
        cross_block = bool(
            target_block is not None and input_blocks
            and input_blocks != {target_block})
        result.update({
            # Qualify whenever the target is genuinely off the default
            # sheet, not only when allow_cross is set.
            "target_cell": (target_key if (allow_cross or target_sheet != sheet)
                            else target_address),
            "target_value": target_value if target_is_text else float(target_value),
            "difference": difference,
            "matched": matched,
            "target_is_input": target_is_input,
            "target_is_external_link": target_is_external_link,
            "cross_block": cross_block,
            "target_block": target_block,
            "target_group_id": target_group_id,
            "target_role": role_report or None,
        })
        if formula_shape_caveat:
            result["formula_shape_caveat"] = True
            result["formula_shape_note"] = formula_shape_note
        if formula_shape_partial_match:
            result["formula_shape_partial_match"] = True
            result["formula_shape_partial_note"] = formula_shape_partial_note
        if divergence_unrelated:
            result["divergence_unrelated_to_target_formula"] = True
            result["divergence_unrelated_note"] = divergence_unrelated_note
        if reproduces_formula:
            result["hypothesis_reproduces_target_formula"] = True
            result["hypothesis_reproduces_target_formula_note"] = (
                reproduces_formula_note)
        if range_containment:
            result["range_self_containment_evidence"] = True
            result["range_self_containment_detail"] = range_containment
            subtotal_desc = "; ".join(
                "%s (%s) = %s" % (item["cell"], item["range"], item["value"])
                for item in range_containment["subtotal_cells"])
            result["range_self_containment_note"] = (
                "STRUKTURELLER GEGENBEWEIS gegen 'Teilung durch %s ist "
                "unbegründet': Der Bereich %s enthält SELBST bereits "
                "Teilsummen-Zeilen, die einen TEIL dieses Bereichs "
                "erneut aufsummieren: %s. Die Summe NUR dieser "
                "Teilsummen-Zeilen (%s) entspricht exakt dem gespeicherten "
                "Wert der Zielzelle (%s) — die rohe Summe des GESAMTEN "
                "Bereichs (%s) zählt jede Einzelposition zweimal (einmal "
                "direkt, einmal über ihre eigene Teilsumme), und die "
                "Teilung durch %s korrigiert genau das. Das ist eine "
                "fachlich korrekte DOPPELZÄHLUNGS-Korrektur, kein Fehler. "
                "Bevor Du record_finding auf dieser Zelle aufrufst: prüfe, "
                "ob DEIN Korrekturvorschlag versehentlich diese Doppelzählung "
                "wieder einführt (die rohe Summe ohne Teilung wäre die "
                "SCHLECHTERE Zahl, nicht die bessere)."
                % (range_containment["divisor"], range_containment["range"],
                   subtotal_desc, range_containment["subtotal_sum"],
                   range_containment["target_value"],
                   range_containment["raw_range_sum"],
                   range_containment["divisor"]))
        if column_outlier:
            result["target_formula_column_outlier"] = True
            result["target_formula_column_outlier_detail"] = column_outlier
            result["target_formula_column_outlier_strength"] = (
                column_outlier.get("strength"))
            if column_outlier.get("strength") == "different_inputs":
                missing = column_outlier["missing_terms"]
                extra = column_outlier["extra_terms"]
                parts = []
                if missing:
                    parts.append("es FEHLEN die Bezüge auf Spalte(n) %s"
                                 % ", ".join(missing))
                if extra:
                    parts.append("es kommen zusätzlich Spalte(n) %s vor"
                                 % ", ".join(extra))
                detail = (" und ".join(parts) if parts
                          else "das Bezugsmuster weicht ab")
            else:
                detail = ("sie verwendet DIESELBEN Eingabespalten, "
                          "verknüpft sie aber anders als das Mehrheitsmuster "
                          "'%s' (z.B. anderes Vorzeichen oder anderer "
                          "Rechenoperator)"
                          % column_outlier.get("majority_signature", "?"))
            sibling_count = column_outlier.get("sibling_outlier_count", 0)
            if column_outlier.get("out_of_band_reference") and sibling_count:
                # A sibling group: this row is not the ONLY structurally-
                # unique row in its local neighbourhood reaching for a term
                confidence = (
                    "ACHTUNG — WAHRSCHEINLICH KEIN FEHLER: Diese Zelle ist "
                    "nicht die einzige in ihrer Nachbarschaft, die für ein "
                    "zusätzliches Element weit außerhalb der lokalen Zeilen "
                    "greift — %d weitere Zeile(n) in derselben Spalte/"
                    "Nachbarschaft tun das ebenfalls. Das deutet auf einen "
                    "gemeinsamen strukturellen Grund hin (z.B. koppelt jede "
                    "dieser Zeilen an einen eigenen Detailblock an anderer "
                    "Stelle im Blatt), nicht auf einen Formelfehler in "
                    "GENAU dieser einen Zelle. Bevor Du record_finding "
                    "aufrufst: prüfe, ob das entfernte Element selbst ein "
                    "Aggregat/eine Teilsumme eines separaten Blocks ist — "
                    "wenn ja, ist die Formel vermutlich korrekt und Deine "
                    "Hypothese sollte das fehlende Element übernehmen, "
                    "nicht die Zelle als fehlerhaft melden."
                    % sibling_count)
            else:
                confidence = (
                    "Das ist ein deterministischer Befund über die FORMEL, "
                    "nicht über Deine Hypothese: Wenn Deine aus dem Label "
                    "hergeleitete Rechnung dem Mehrheitsmuster entspricht "
                    "und nur diese eine Zelle abweicht, spricht das dafür, "
                    "dass die FORMEL den Fehler enthält — dann ist "
                    "record_finding richtig, nicht eine an die Formel "
                    "angepasste Hypothese. Prüfe zur Bestätigung eine "
                    "Nachbarzeile desselben Musters."
                )
            result["target_formula_column_outlier_note"] = (
                "STRUKTURBRUCH: Die Formel der Zielzelle (%s) ist in ihrer "
                "eigenen Spalte %s ein EINZELFALL — %d der %d Formelzellen "
                "dieser Spalte folgen einem anderen, einheitlichen Muster, "
                "und %s. %s"
                % (column_outlier["own_signature"],
                   column_outlier["column"],
                   column_outlier["majority_count"],
                   column_outlier["column_formula_cells"], detail,
                   confidence))
        # target_formula: always useful at the exact moment a hypothesis
        # just failed (so the model has the real formula in hand without
        if target_formula and (not matched or formula_shape_caveat
                               or formula_shape_partial_match
                               or column_outlier):
            result["target_formula"] = target_formula
        if cross_block:
            result["note"] = (
                "ACHTUNG: Zielzelle und Eingaben liegen in VERSCHIEDENEN "
                "Varianten-Blöcken dieses Blattes (Block %s vs. %s). Die "
                "Blöcke rechnen dieselbe Sache für sich ausschließende "
                "Annahmen (z.B. verschiedene Prozentsätze) — ein Vergleich "
                "über Blockgrenzen sagt über KEINEN der beiden etwas aus und "
                "zählt daher nicht als Prüfergebnis. Wiederhole die Hypothese "
                "INNERHALB eines Blocks: die entsprechende Zelle des Blocks, "
                "in dem Deine Eingaben liegen."
                % (target_block, sorted(input_blocks)))
        if target_is_input and not matched:
            result["note"] = (
                "Diese Zielzelle enthält KEINE Formel — sie ist eine Eingabe "
                "(fester Parameter, erfasster Wert). Eine Eingabe hat keine "
                "Herleitung, die sich nachrechnen ließe: Die Abweichung "
                "widerlegt Deine Hypothese, nicht die Tabelle, und zählt "
                "daher NICHT als Befund. Prüfe stattdessen eine Zelle, die "
                "aus dieser BERECHNET wird — oder halte die Eingabe, falls "
                "sie fachlich unplausibel ist, per record_finding fest.")
        return result

    # -------------------------------------------------------------- formulas

    def inspect_formulas(self, sheet: str, rows: Any = None) -> dict[str, Any]:
        """The implementation view: formulas of one sheet (windowed)."""
        view = self._view(sheet)
        if view is None:
            return {"ok": False, "error": "unknown_sheet",
                    "available": self.sheet_names()}
        wanted = None
        if rows:
            try:
                wanted = set(sheet_json._parse_rows(rows) or [])
            except (TypeError, ValueError):
                return {"ok": False, "error": "invalid_rows_window",
                        "message": _INVALID_ROWS_MESSAGE(rows)}
        formulas = []
        for row in view["rows"]:
            if wanted is not None and row["row"] not in wanted:
                continue
            for cell in row["cells"]:
                if cell.get("formula"):
                    # sheet_json already resolved every cross-sheet reference
                    # to its own value+label; echoing that here (instead of
                    formulas.append({"cell": cell["cell"],
                                     "label": row.get("label"),
                                     "formula": cell["formula"],
                                     "cross_sheet_refs": cell.get(
                                         "cross_sheet_refs") or []})
        truncated = len(formulas) > MAX_FORMULA_CELLS
        return {"ok": True, "sheet": sheet,
                "formulas": formulas[:MAX_FORMULA_CELLS],
                "returned": min(len(formulas), MAX_FORMULA_CELLS),
                "total": len(formulas), "truncated": truncated,
                "hint": ("Weitere über rows='61:120' anfordern."
                         if truncated else None)}

    def cell_facts(self, address: str,
                   default_sheet: Optional[str] = None) -> dict[str, Any]:
        """Ground truth for one cell address, independent of any claim made about it — the same per-cell view inspect_formulas/find_cells use."""
        match = _CELL_RE.fullmatch(_strip_outside_quotes(str(address).strip()))
        if match is None:
            return {"ok": False, "error": "invalid_cell_address",
                    "cell": str(address)[:40]}
        sheet, problem = self._resolve_sheet(
            match.group("qsheet") or match.group("sheet"), default_sheet, True)
        if problem:
            return {"ok": False, "error": "unresolvable_sheet",
                    "message": _strip_pending_marker(problem)}
        view = self._view(sheet)
        if view is None:
            return {"ok": False, "error": "unknown_sheet",
                    "available": self.sheet_names()}
        cell_addr = "%s%s" % (match.group("col"), match.group("row"))
        for row in view["rows"]:
            for cell in row["cells"]:
                if cell["cell"] == cell_addr:
                    return {"ok": True, "sheet": sheet, "cell": cell_addr,
                            "value": cell.get("value"), "type": cell.get("type"),
                            "formula": cell.get("formula"),
                            "label": row.get("label"),
                            "label_parts": row.get("label_parts") or []}
        # No entry at all in the per-row view: genuinely blank/unpopulated,
        # not a loader gap (sheet_json only omits truly empty cells).
        return {"ok": True, "sheet": sheet, "cell": cell_addr,
                "value": None, "type": "blank", "formula": None, "label": None,
                "label_parts": []}

    # ---------------------------------------------------- dependency evidence

    def trace_impact(self, cell: str, result_cells: Any,
                     sheet: Optional[str] = None) -> dict[str, Any]:
        """Does `cell` actually feed any of `result_cells`? Answered by walking the formula graph — never by judgment."""
        data = self._load()
        if data is None:
            return {"ok": False, "error": "workbook_unreadable",
                    "message": self._load_error}
        if isinstance(result_cells, str):
            result_cells = [result_cells]
        if not result_cells:
            return {"ok": False, "error": "missing_result_cells",
                    "message": ("result_cells angeben: welche Zellen sind die "
                                "ERGEBNISSE, auf die es ankommt (z.B. der "
                                "Gebührensatz)? Ohne Ziel keine Aussage."
                                + _ARGUMENT_SHAPE_RETRY_HINT)}
        if self._graph is None:
            self._graph = dependency_graph.build(data)
        graph = self._graph

        def resolve(address: str):
            text = str(address).strip()
            match = _CELL_RE.fullmatch(_strip_outside_quotes(text))
            if match is None:
                return None, "Zelladresse erwartet, z.B. E47 oder 'GBK 2026'!D82"
            named = match.group("qsheet") or match.group("sheet")
            target_sheet, problem = self._resolve_sheet(named, sheet, True)
            if problem:
                return None, _strip_pending_marker(problem)
            return dependency_graph.key(
                target_sheet, "%s%s" % (match.group("col"), match.group("row"))), None

        source, problem = resolve(cell)
        if problem:
            return {"ok": False, "error": "invalid_cell",
                    "message": problem + _ARGUMENT_SHAPE_RETRY_HINT}
        targets = []
        for item in result_cells:
            resolved, problem = resolve(item)
            if problem:
                return {"ok": False, "error": "invalid_result_cell",
                        "cell": str(item)[:40],
                        "message": problem + _ARGUMENT_SHAPE_RETRY_HINT}
            targets.append(resolved)

        outcome = graph.trace(source, targets)
        result = {"ok": True, "cell": source, "result_cells": targets,
                  "formula_cells_scanned": graph.formula_cells}
        if outcome["reaches"] is True:
            result.update({
                "impact": "ja",
                "path": outcome["path"],
                "reached": outcome["target"],
                "message": ("Der Wert fließt nachweislich in %s ein "
                            "(Weg: %s). Ein Defekt hier betrifft die "
                            "KALKULATION." % (outcome["target"],
                                              " -> ".join(outcome["path"]))),
            })
        elif outcome["reaches"] is False:
            result.update({
                "impact": "nein",
                "message": ("Kein Pfad von dieser Zelle zu den genannten "
                            "Ergebnissen — und der Formelgraph ist an den "
                            "relevanten Stellen vollständig. Ein Defekt hier "
                            "ist Dateischaden (scope='blatt'), kein "
                            "Kalkulationsfehler."),
            })
        else:
            result.update({
                "impact": "unklar",
                "reason": outcome.get("reason"),
                "unresolved": outcome.get("relevant_holes") or {},
                "unresolved_count": outcome.get("relevant_hole_count"),
                "message": ("Kein Pfad GEFUNDEN, aber der Graph ist "
                            "unvollständig (%s nicht auflösbare Formeln, die "
                            "selbst in ein Ergebnis führen) — 'kein Pfad' ist "
                            "hier KEIN Beweis. Nicht als harmlos einstufen: "
                            "record_abstention mit Begründung."
                            % outcome.get("relevant_hole_count")),
            })
        return result

    def is_self_referential(self, address: str,
                            sheet: Optional[str] = None) -> dict[str, Any]:
        """Does `address`'s own formula reference its own cell? A purely mechanical, topic-neutral fact — used to corroborate a record_finding
        claim of a circular reference, rather than trusting the self-report."""
        data = self._load()
        if data is None:
            return {"ok": False, "error": "workbook_unreadable",
                    "message": self._load_error}
        match = _CELL_RE.fullmatch(_strip_outside_quotes(str(address).strip()))
        if match is None:
            return {"ok": False, "error": "invalid_cell_address",
                    "cell": str(address)[:40]}
        target_sheet, problem = self._resolve_sheet(
            match.group("qsheet") or match.group("sheet"), sheet, True)
        if problem:
            return {"ok": False, "error": "unresolvable_sheet",
                    "message": _strip_pending_marker(problem)}
        if self._graph is None:
            self._graph = dependency_graph.build(data)
        key = dependency_graph.key(
            target_sheet, "%s%s" % (match.group("col"), match.group("row")))
        return {"ok": True, "cell": key,
                "self_referential": key in self._graph.refs.get(key, ())}
