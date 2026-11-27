"""Deterministic dependency tracing over a workbook's formulas.

Whether a broken cell reaches a calculated result is not a judgment call —
a formula either refers to a cell or it does not — so this module answers
it mechanically instead of leaving it to the model.

Safety property: Excel has constructs whose references cannot be resolved
statically (INDIRECT/OFFSET build refs at runtime; external workbooks are
not present). Every such cell is a HOLE — it might reference anything, so
an edge may be missing from the graph. That asymmetry is the whole design:
a path that IS found is proof of impact, holes or not; no path found is
proof of no impact only if the graph has no relevant holes. Otherwise the
honest answer is "indeterminate", naming the holes — absence of a path is
never silently reported as absence of impact.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from structured_agent import sheet_json

# Refs these build at runtime cannot be resolved from the file alone.
_DYNAMIC_FUNCS = ("INDIRECT", "INDIREKT", "OFFSET", "BEREICH.VERSCHIEBEN",
                  "VERSCHIEBUNG")
# Expanding one reference beyond this is treated as a hole rather than
# silently truncated (a truncated range would fabricate a "no path").
_MAX_REF_CELLS = 40000

_SHEET_PART = r"(?:(?:'(?P<qsheet>[^'!]{1,60})'|(?P<sheet>[A-Za-zÄÖÜäöüß_][\w.ÄÖÜäöüß]{0,40}))!)?"
_RANGE_RE = re.compile(
    _SHEET_PART + r"\$?(?P<c1>[A-Z]{1,3})\$?(?P<r1>[1-9][0-9]{0,6})"
    r":\$?(?P<c2>[A-Z]{1,3})\$?(?P<r2>[1-9][0-9]{0,6})")
_WHOLE_COL_RE = re.compile(
    _SHEET_PART + r"\$?(?P<c1>[A-Z]{1,3})\$?:\$?(?P<c2>[A-Z]{1,3})\$?(?![0-9])")
_WHOLE_ROW_RE = re.compile(
    _SHEET_PART + r"\$?(?P<r1>[1-9][0-9]{0,6})\$?:\$?(?P<r2>[1-9][0-9]{0,6})\$?(?![A-Z0-9])")
_CELL_RE = re.compile(
    _SHEET_PART + r"\$?(?P<col>[A-Z]{1,3})\$?(?P<row>[1-9][0-9]{0,6})\b")
_EXTERNAL_RE = re.compile(r"\[[^\]]+\]")


def _col_index(letters: str) -> int:
    value = 0
    for char in letters:
        value = value * 26 + (ord(char) - 64)
    return value


def _col_letters(index: int) -> str:
    out = ""
    while index > 0:
        index, rest = divmod(index - 1, 26)
        out = chr(65 + rest) + out
    return out


def key(sheet: str, address: str) -> str:
    return "%s!%s" % (sheet, address.upper().replace("$", ""))


class DependencyGraph:
    """`dependents`: which cells read a given cell (reverse direction,
    trace() walks it). `refs`: what a formula cell itself reads (forward
    direction, backward_slice() walks it). `holes`: cells whose references
    could not be fully resolved."""

    def __init__(self) -> None:
        self.dependents: "dict[str, set]" = {}
        self.refs: "dict[str, set]" = {}
        self.holes: "dict[str, str]" = {}
        self.hole_formulas: "dict[str, str]" = {}
        self.formula_cells = 0

    def add_edge(self, source: str, dependent: str) -> None:
        self.dependents.setdefault(source, set()).add(dependent)

    # ------------------------------------------------------------- tracing

    def trace(self, source: str, targets: "list[str]",
              max_nodes: int = 200000) -> "dict[str, Any]":
        """BFS forward from `source` (dependents, then their dependents)
        looking for any of `targets`."""
        wanted = set(targets)
        if source in wanted:
            return {"reaches": True, "path": [source], "target": source,
                    "visited": 1}
        seen = {source}
        queue = [(source, [source])]
        while queue:
            if len(seen) > max_nodes:
                return {"reaches": None, "reason": "graph_too_large",
                        "visited": len(seen)}
            current, path = queue.pop(0)
            for nxt in sorted(self.dependents.get(current, ())):
                if nxt in wanted:
                    return {"reaches": True, "path": path + [nxt],
                            "target": nxt, "visited": len(seen)}
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append((nxt, path + [nxt]))
        # a hole is only relevant if it could itself reach a target
        relevant = {}
        for hole, reason in self.holes.items():
            if hole in wanted:
                relevant[hole] = reason
                continue
            downstream = self._reaches_any(hole, wanted, max_nodes)
            if downstream is not False:      # True or None (undecidable)
                relevant[hole] = reason
        if relevant:
            return {"reaches": None, "reason": "incomplete_graph",
                    "visited": len(seen),
                    "relevant_holes": dict(list(relevant.items())[:20]),
                    "relevant_hole_count": len(relevant)}
        return {"reaches": False, "visited": len(seen),
                "holes_total": len(self.holes),
                "holes_relevant": 0}

    def backward_slice(self, roots: "list[str]",
                       max_nodes: int = 200000) -> "dict[str, Any]":
        """BFS backward over `refs`: every cell that could affect `roots`.
        Stops at non-formula leaves. `holes` reached along the way are
        reported but don't block expansion."""
        queue = list(dict.fromkeys(roots))    # dedupe, order-preserving
        seen = set(queue)
        slice_holes = {}
        edges: "dict[str, list]" = {}
        depth = {root: 0 for root in queue}
        while queue:
            if len(seen) > max_nodes:
                return {"ok": False, "reason": "graph_too_large",
                        "visited": len(seen)}
            current = queue.pop(0)
            if current in self.holes:
                slice_holes[current] = self.holes[current]
            for ref in sorted(self.refs.get(current, ())):
                edges.setdefault(current, []).append(ref)
                if ref not in seen:
                    seen.add(ref)
                    depth[ref] = depth.get(current, 0) + 1
                    queue.append(ref)
        return {"ok": True, "cells": sorted(seen), "holes": slice_holes,
                "cell_count": len(seen), "edges": edges, "depth": depth}

    def holes_touching_sheet(self, sheet: str) -> "dict[str, str]":
        """Holes anywhere in the graph whose raw formula text plausibly
        names `sheet` — a plausibility signal, not proof."""
        bare = sheet.upper()
        needles = ["'%s'!" % bare]
        if re.fullmatch(r"[A-Za-zÄÖÜäöüß_][\w.ÄÖÜäöüß]{0,40}", sheet):
            needles.append("%s!" % bare)
        hits = {}
        for cell, formula in self.hole_formulas.items():
            upper = formula.upper()
            if any(needle in upper for needle in needles):
                hits[cell] = self.holes[cell]
        return hits

    def _reaches_any(self, start: str, wanted: "set", max_nodes: int):
        """True / False / None (undecidable) — plain reachability."""
        seen = {start}
        queue = [start]
        while queue:
            if len(seen) > max_nodes:
                return None
            for nxt in self.dependents.get(queue.pop(0), ()):
                if nxt in wanted:
                    return True
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        return False


def _refs_of(formula: str, sheet: str, row: int, col: str,
             names: "dict[str, dict]", bare_only: bool = False):
    """Every cell key a formula reads, plus a reason string if some part of
    it could not be resolved. `bare_only`: drop addresses reached only via
    a multi-cell range expansion, not a bare single-cell mention."""
    text = formula[1:] if formula.startswith("=") else formula
    # strip external-workbook references ([1]GBK_1!E4) — not a local edge
    text = re.sub(_EXTERNAL_RE.pattern + r"[^\s+\-*/(),;:]*", " ", text)
    upper = text.upper()
    for func in _DYNAMIC_FUNCS:
        if re.search(r"\b%s\s*\(" % func, upper):
            return set(), "dynamic reference (%s)" % func

    refs: "set" = set()
    range_derived: "set" = set()   # addresses reached via a multi-cell block
    explicit_bare: "set" = set()   # addresses ALSO reached via a bare/
                                    # single-cell/implicit-intersection path
    consumed = text
    problem: "Optional[str]" = None

    def resolve_sheet(match) -> str:
        return match.group("qsheet") or match.group("sheet") or sheet

    def add_block(target_sheet, c1, r1, c2, r2):
        left, right = sorted((_col_index(c1), _col_index(c2)))
        top, bottom = sorted((int(r1), int(r2)))
        if (right - left + 1) * (bottom - top + 1) > _MAX_REF_CELLS:
            return False
        for col in range(left, right + 1):
            letters = _col_letters(col)
            for rownum in range(top, bottom + 1):
                addr = key(target_sheet, "%s%d" % (letters, rownum))
                refs.add(addr)
                range_derived.add(addr)
        return True

    for name, entry in names.items():
        if not re.search(r"(?<![\w.])%s(?![\w.(])" % re.escape(name), text):
            continue
        target_sheet = entry.get("sheet") or sheet
        area = entry.get("range") or ""
        block = _RANGE_RE.fullmatch(area)
        whole_col = _WHOLE_COL_RE.fullmatch(area)
        whole_row = _WHOLE_ROW_RE.fullmatch(area)
        if entry.get("cell"):                     # name of a SINGLE cell
            addr = key(target_sheet, entry["cell"])
            refs.add(addr)
            explicit_bare.add(addr)
        elif block:
            if not add_block(target_sheet, block.group("c1"), block.group("r1"),
                             block.group("c2"), block.group("r2")):
                return set(), "defined name '%s' too large to expand" % name
        elif whole_col and whole_col.group("c1") == whole_col.group("c2"):
            addr = key(target_sheet, "%s%d" % (whole_col.group("c1"), row))
            refs.add(addr)
            explicit_bare.add(addr)
        elif whole_row and whole_row.group("r1") == whole_row.group("r2"):
            addr = key(target_sheet, "%s%s" % (col, whole_row.group("r1")))
            refs.add(addr)
            explicit_bare.add(addr)
        elif entry.get("value") is not None and not entry.get("unresolved"):
            pass                      # a constant name contributes no edge
        else:
            problem = "unresolved defined name '%s'" % name
        consumed = re.sub(r"(?<![\w.])%s(?![\w.(])" % re.escape(name), " ", consumed)

    for match in _RANGE_RE.finditer(consumed):
        if not add_block(resolve_sheet(match), match.group("c1"),
                         match.group("r1"), match.group("c2"), match.group("r2")):
            return set(), "range too large to expand"
    consumed = _RANGE_RE.sub(" ", consumed)

    for match in _WHOLE_COL_RE.finditer(consumed):
        if match.group("c1") != match.group("c2"):
            return set(), "multi-column whole reference"
        addr = key(resolve_sheet(match), "%s%d" % (match.group("c1"), row))
        refs.add(addr)
        explicit_bare.add(addr)
    consumed = _WHOLE_COL_RE.sub(" ", consumed)

    for match in _WHOLE_ROW_RE.finditer(consumed):
        if match.group("r1") != match.group("r2"):
            return set(), "multi-row whole reference"
        addr = key(resolve_sheet(match), "%s%s" % (col, match.group("r1")))
        refs.add(addr)
        explicit_bare.add(addr)
    consumed = _WHOLE_ROW_RE.sub(" ", consumed)

    for match in _CELL_RE.finditer(consumed):
        addr = key(resolve_sheet(match),
                   "%s%s" % (match.group("col"), match.group("row")))
        refs.add(addr)
        explicit_bare.add(addr)
    if bare_only:
        refs = refs - (range_derived - explicit_bare)
    return refs, problem


def build(data: "dict[str, Any]", sheets: "Optional[list]" = None) -> DependencyGraph:
    """Build the reverse dependency graph for a loaded workbook."""
    graph = DependencyGraph()
    names_by_sheet: "dict[str, dict]" = {}
    for entry in sheet_json.workbook_manifest(data):
        name = entry["sheet"]
        if sheets is not None and name not in sheets:
            continue
        view = sheet_json.sheet_to_json(data, name)
        names = {item["name"]: item for item in (view.get("defined_names") or [])}
        names_by_sheet[name] = names
        for row in view["rows"]:
            for cell in row.get("cells") or []:
                formula = cell.get("formula")
                if not formula:
                    continue
                graph.formula_cells += 1
                here = key(name, cell["cell"])
                refs, problem = _refs_of(formula, name, int(cell["row"]),
                                         cell["column"], names)
                if problem:
                    graph.holes[here] = problem
                    graph.hole_formulas[here] = formula
                filtered = {ref for ref in refs if ref != here}
                graph.refs[here] = filtered
                for ref in filtered:
                    graph.add_edge(ref, here)
    return graph
