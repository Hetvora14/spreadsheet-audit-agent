"""Condensed 1-2 page executive-summary report, built on top of an
already-built `report` dict (structured_agent.report.ReportBuilder.build()).
Report-only: never recomputes a verdict, never gates anything, and the
headline tick/cross is driven by the deterministic `computed_verdict`, never
`agent_verdict`. The header-metadata scan (municipality/period) is
best-effort/display-only and never feeds an audit decision."""
from __future__ import annotations

import datetime
import html as _html
import re
from typing import Any, Optional

from structured_agent.report import _german_number

_MUNICIPALITY_HINTS = ("gemeinde", "kommune", "stadt", "ort")
_PERIOD_HINTS = ("kalk_beginn", "kalk_ende", "kalkulationszeitraum", "zeitraum")

_VERDICT_SYMBOL = {
    "correct": "tick",
    "incorrect": "cross",
    "suspicious": "cross",
    "unverifiable": "warn",
}
_VERDICT_LABEL_DE = {
    "correct": "KORREKT",
    "incorrect": "FEHLERHAFT",
    "suspicious": "AUFFÄLLIG",
    "unverifiable": "NICHT ABSCHLIESSEND PRÜFBAR",
}


def _canon(cell: str, default_sheet: "Optional[str]" = None) -> str:
    """Canonical SHEET!CELL key, matching across this codebase's three
    formats for the same cell (quoted, bare qualified, bare same-sheet)."""
    text = str(cell).strip()
    if "!" in text:
        sheet_part, _, cell_part = text.rpartition("!")
        return "%s!%s" % (sheet_part.strip().strip("'"), cell_part.strip().upper())
    if default_sheet:
        return "%s!%s" % (default_sheet, text.upper())
    return text.upper()


_FLAG_VALUES = {"ja", "nein", "true", "false", "wahr", "falsch", "x"}

# A numbered line ("1. Ansatzfähige Kosten...") is a cost line, not a
# metadata header, even if it contains a hint substring.
_ENUMERATED_LINE_RE = re.compile(r"^\d+[.)]\s")
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
_HAS_LETTER_RE = re.compile(r"[^\W\d_]", re.UNICODE)


def _first_label_hint(tools, hints, require_year=False) -> "Optional[dict]":
    """First row, across every sheet, whose label contains one of `hints`
    and whose own row has a real value next to it — best-effort, None if
    nothing qualifies. Skips a value that's a visibility flag, an
    Excel-error cell, or (for the non-year case) has no letter at all, and
    skips a period candidate with no plausible year in it."""
    for sheet in tools.sheet_names():
        try:
            view = tools._view(sheet)
        except Exception:
            continue
        if not view:
            continue
        for row in view.get("rows") or []:
            label = (row.get("label") or "").strip()
            if not label:
                continue
            if _ENUMERATED_LINE_RE.match(label):
                continue
            low = label.lower()
            if not any(h in low for h in hints):
                continue
            low_normalized = " ".join(low.split())
            for cell in row.get("cells") or []:
                value = cell.get("value")
                if value in (None, ""):
                    continue
                if cell.get("type") == "error":
                    continue
                value_text = str(value).strip()
                if " ".join(value_text.lower().split()) == low_normalized:
                    continue  # the label cell itself, not a value next to it
                if value_text.lower() in _FLAG_VALUES:
                    continue
                if require_year and not _YEAR_RE.search(value_text):
                    continue
                if not require_year and not _HAS_LETTER_RE.search(value_text):
                    continue
                return {"sheet": sheet, "label": label, "value": value}
    return None


def _agent_header_hint(report: dict, field: str) -> "Optional[dict]":
    """Agent-supplied override for municipality/period, from
    report_summary.header — preferred over the deterministic
    _first_label_hint scan whenever present, since that scan can only
    match shape, never meaning."""
    header = (report.get("report_summary") or {}).get("header") or {}
    entry = header.get(field)
    if not isinstance(entry, dict) or not entry.get("value"):
        return None
    source_cell = entry.get("source_cell") or ""
    sheet = source_cell.split("!", 1)[0] if "!" in source_cell else source_cell
    return {"sheet": sheet, "label": entry.get("source_label"),
            "value": entry.get("value"), "agent_supplied": True}


def _header_metadata(report: dict, tools) -> dict:
    return {
        "workbook_file": report.get("workbook_file"),
        "municipality": (_agent_header_hint(report, "municipality")
                         or _first_label_hint(tools, _MUNICIPALITY_HINTS)),
        "period": (_agent_header_hint(report, "period")
                  or _first_label_hint(tools, _PERIOD_HINTS, require_year=True)),
        "run_date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "actions_taken": report.get("actions_taken"),
        "usage": report.get("usage"),
    }


def _sheet_of(cell: "Optional[str]") -> "Optional[str]":
    """Best-effort sheet name out of a "Sheet!Cell" key, or None."""
    if not cell:
        return None
    text = str(cell).strip()
    if "!" not in text:
        return None
    sheet, _, _ = text.rpartition("!")
    return sheet.strip().strip("'") or None


def _wichtige_pruefungen_groups(summary: dict, sheet_families: "list") -> "list":
    """Every row comes from `summary["table_report_entries"]` — the agent's
    comprehensive per-table account written at close_table time — grouped
    by sheet family, one row per unique text within a family (merged
    across cells). Returns `(label, entries, relevance)` per family, even
    one with zero rows (rendered as a one-liner)."""
    all_sheet_names = [s for family in (sheet_families or [])
                       for s in family.get("sheets") or []]
    raw: "list[dict]" = []
    for entry in summary.get("table_report_entries") or []:
        cells = entry.get("cells") or []
        primary_cell = cells[0] if cells else None
        sheet = entry.get("sheet") or _sheet_of(primary_cell)
        status = "tick" if entry.get("status") == "correct" else "cross"
        text = _strip_cell_refs(
            _one_line(_delintify(entry.get("note"))), all_sheet_names)
        if not text:
            continue
        if entry.get("depends_on_flagged_input"):
            text += (" Achtung: hängt von einer bereits an anderer Stelle "
                    "gemeldeten Abweichung ab.")
            status = "warn" if status == "tick" else status
        raw.append({"sheet": sheet, "cells": cells, "text": text,
                    "status": status, "reported": entry.get("reported"),
                    "computed": entry.get("computed"),
                    "difference": entry.get("difference"),
                    "per_cell": entry.get("per_cell") or [],
                    "unverified_cells": entry.get("unverified_cells") or []})

    # Merge rows sharing the same text within a sheet into one row citing
    # every cell.
    merged: "dict" = {}
    order: "list" = []
    for r in raw:
        key = (r["sheet"], r["text"])
        if key not in merged:
            merged[key] = {"text": r["text"], "status": r["status"], "cells": [],
                          "reported": r["reported"], "computed": r["computed"],
                          "difference": r["difference"], "per_cell": [],
                          "unverified_cells": []}
            order.append(key)
        merged[key]["cells"].extend(r["cells"])
        merged[key]["per_cell"].extend(r["per_cell"])
        merged[key]["unverified_cells"].extend(r["unverified_cells"])

    sheet_to_family: "dict[str, str]" = {}
    for family in sheet_families or []:
        for s in family.get("sheets") or []:
            sheet_to_family[s] = family["label"]

    by_family: "dict[str, list]" = {}
    for key in order:
        sheet = key[0]
        label = sheet_to_family.get(sheet, sheet or "Übergreifend")
        by_family.setdefault(label, []).append(merged[key])

    result = []
    labeled = set()
    for family in sheet_families or []:
        label = family["label"]
        labeled.add(label)
        result.append((label, by_family.get(label) or [],
                       family.get("relevance") or "full"))
    # A cell with no sheet has no family — surfaced under its own bucket.
    for label, entries in sorted(by_family.items()):
        if label not in labeled:
            result.append((label, entries, "full"))
    return result


def _headline_results(report: dict) -> "Optional[list]":
    """Final-result rendering: prefers the agent's own headline captions,
    falls back to plain designated_results facts for any uncaptioned cell.
    None when nothing was ever designated."""
    curated = report.get("report_summary") or {}
    out = []
    covered = set()
    for entry in curated.get("headline") or []:
        mismatched_cells = set(entry.get("label_caption_mismatch") or [])
        tainted = bool(entry.get("depends_on_flagged_input"))
        for fact in entry.get("cells") or []:
            qualified = "%s!%s" % (fact["sheet"], fact["cell"])
            covered.add(_canon(qualified))
            status = "cross" if fact.get("type") == "error" else "tick"
            note = entry.get("note") or ""
            if tainted:
                status = "warn" if status == "tick" else status
                note = (note + " Achtung: hängt von einer bereits an anderer "
                        "Stelle gemeldeten Abweichung ab — siehe Wichtige "
                        "Prüfungen unten.").strip()
            out.append({
                "cell": qualified,
                "sheet": fact["sheet"], "label": fact.get("label"),
                "value": fact.get("value"),
                "reason": entry.get("caption"),
                "status": status,
                "check": note,
                "label_caption_mismatch": qualified in mismatched_cells,
            })
    for entry in report.get("designated_results") or []:
        key = _canon(entry.get("cell") or "")
        if key in covered:
            continue
        out.append({
            "cell": entry.get("cell"), "sheet": entry.get("sheet"),
            "label": entry.get("label"), "value": entry.get("value"),
            "reason": entry.get("reason"),
            "status": "cross" if entry.get("type") == "error" else "tick",
            "check": None,
            "label_caption_mismatch": bool(entry.get("label_caption_mismatch")),
        })
    return out or None


def _file_integrity_line(report: dict) -> str:
    integrity = report.get("file_integrity") or {}
    if integrity.get("status") != "damaged":
        return "Keine Fehlerzellen in der Datei gefunden."
    return ("%d Fehlerzelle(n) in %d Blatt/Blättern (dokumentiert, "
           "beeinflusst die Kalkulation laut Prüfung nicht — Details im "
           "vollständigen Bericht)."
           % (integrity.get("error_cells_total") or 0,
              len(integrity.get("error_cells_by_sheet") or {})))


def _verdict_block(verdict_key: "Optional[str]") -> dict:
    return {"computed": verdict_key,
           "computed_label": _VERDICT_LABEL_DE.get(verdict_key, verdict_key),
           "symbol": _VERDICT_SYMBOL.get(verdict_key, "warn")}


def _completeness_notice(report: dict) -> "Optional[dict]":
    """Was this audit actually finished, or cut off? None when the run
    finished normally."""
    if not report.get("forced_finalization"):
        return None
    pending = [t["sheet"] for t in report.get("tables", [])
              if t.get("outcome") == "pending"]
    reasons = [b.get("message") or b.get("kind")
              for b in (report.get("blocking_issues") or [])]
    return {"pending_sheets": pending, "reasons": reasons}


def build_summary(report: dict, tools) -> dict:
    """Pure-ish function over an already-built report dict; never mutates
    report or touches RunState directly. Two verdicts kept separate:
    `result_verdict` (is the specific designated number verified) is the
    headline; `workbook_verdict` (the deterministic floor over the whole
    workbook) is always shown too, never hidden but never allowed to make a
    verified published figure read as suspect over an unrelated
    side-calculation."""
    header = _header_metadata(report, tools)
    workbook_verdict = _verdict_block(report.get("computed_verdict"))
    workbook_verdict["agent_verdict"] = report.get("agent_verdict")
    workbook_verdict["agent_verdict_label"] = _VERDICT_LABEL_DE.get(
        report.get("agent_verdict"), report.get("agent_verdict"))
    workbook_verdict["agent_verdict_reason"] = _strip_cell_refs(
        report.get("agent_verdict_reason"),
        [t.get("sheet") for t in report.get("tables") or []])

    result_verdict_raw = report.get("result_verdict")
    result_verdict = (_verdict_block(result_verdict_raw["verdict"])
                      if result_verdict_raw else None)
    if result_verdict is not None:
        result_verdict["blockers"] = result_verdict_raw.get("blockers") or []
        # Explains a blocker-free `unverifiable`: a result-path cell whose
        # only "check" restated its own formula.
        result_verdict["self_confirmed_cells"] = (
            result_verdict_raw.get("self_confirmed_cells") or [])
        result_verdict["self_confirmed_count"] = (
            result_verdict_raw.get("self_confirmed_count") or 0)

    return {
        "header": header,
        "verdict": workbook_verdict,
        "result_verdict": result_verdict,
        "headline_results": _headline_results(report),
        "file_integrity_line": _file_integrity_line(report),
        "actions_taken": report.get("actions_taken"),
        "usage": report.get("usage"),
        "completeness": _completeness_notice(report),
        "table_report_entries": report.get("table_report_entries") or [],
        "sheet_families": report.get("sheet_families") or [],
        "broken_cells": report.get("broken_cells") or [],
        "calculation_chain": _calculation_chain_rows(report),
    }


def _calculation_chain_rows(report: dict) -> "list":
    """The whole-workbook narrative from report_summary.calculation_chain.
    Same cell-ref stripping as table_report notes."""
    summary = report.get("report_summary") or {}
    chain = summary.get("calculation_chain") or []
    if not chain:
        return []
    all_sheet_names = [t.get("sheet") for t in report.get("tables") or []]
    rows = []
    for step in chain:
        text = _strip_cell_refs(_one_line(_delintify(step.get("explanation"))),
                                all_sheet_names)
        if not text:
            continue
        rows.append({"from_cell": step.get("from_cell"),
                    "to_cell": step.get("to_cell"), "text": text})
    return rows


_SYMBOL_GLYPH = {"tick": "✓", "cross": "✗", "warn": "⚠", "info": "ℹ"}
_SYMBOL_LABEL = {"tick": "korrekt", "cross": "abweichend", "warn": "unklar",
                 "info": "abweichende Eingabe, keine Auswirkung auf das Urteil"}
_SYMBOL_CLASS = {"tick": "ok", "cross": "bad", "warn": "warn", "info": "info"}


def _esc(value: Any) -> str:
    if value is None:
        return "–"
    return _html.escape(str(value))


# This codebase's own tool/parameter identifiers, for when the agent's own
# free-text reasoning (a record_finding/record_abstention `reason`) quotes
# one verbatim. Purely a presentation substitution for this one
# non-technical document — never used to include/exclude/classify anything.
# Ordered so a longer, more specific phrase matches before a shorter one it
# contains (e.g. "scope='kalkulation'" before a bare "scope").
_INTERNAL_TERM_GLOSSARY = (
    ("trace_impact", "eine Prüfung der Auswirkung auf das Endergebnis"),
    ("scope='kalkulation'", "als Fehler in der gesamten Berechnung"),
    ("scope=\"kalkulation\"", "als Fehler in der gesamten Berechnung"),
    ("scope='blatt'", "als auf dieses Blatt beschränkt"),
    ("scope=\"blatt\"", "als auf dieses Blatt beschränkt"),
    ("record_finding", "eine förmliche Fehlermeldung"),
    ("record_abstention", "eine Enthaltung mit Begründung"),
    ("close_table", "das Blatt abschließen"),
    ("plan_table", "die Prüfplanung"),
    ("designate_result", "als Endergebnis festlegen"),
    ("calculate()", "eine Nachrechnung"),
    ("target_role", "die Einordnung der Zielzelle"),
    ("self_provable", "innerhalb der Datei nachweisbar"),
)


def _delintify(text: "Optional[str]") -> "Optional[str]":
    """Replace this codebase's own internal identifiers with plain German
    wherever the agent's own free text happens to quote them verbatim.
    Case-insensitive, since the model's own text capitalizes these
    inconsistently mid-sentence."""
    if not text:
        return text
    out = text
    for term, plain in _INTERNAL_TERM_GLOSSARY:
        out = re.sub(re.escape(term), plain, out, flags=re.IGNORECASE)
    return out


_SENTENCE_END_RE = re.compile(r"^(.{15,%d}?[.!?])(\s|$)" % 160)


def _one_line(text: "Optional[str]", max_len: int = 160) -> "Optional[str]":
    """Collapses a multi-sentence, report.txt-length paragraph down to one
    short line for this document. Cuts at the first sentence boundary when
    that already fits; otherwise a hard character cap with an ellipsis. The
    full text stays in report.txt — this file only ever summarizes."""
    if not text:
        return text
    collapsed = " ".join(text.split())
    match = _SENTENCE_END_RE.match(collapsed)
    if match:
        return match.group(1)
    if len(collapsed) > max_len:
        return collapsed[:max_len].rstrip() + "…"
    return collapsed


# An Excel function call, e.g. "SUMME(E11:E23)".
_EXCEL_FUNC_CALL_RE = re.compile(
    r"\b(?:SUMME|SUM|MITTELWERT|AVERAGE|WENN|IF|RUNDEN|ROUND|MIN|MAX|"
    r"TEILERGEBNIS|SUBTOTAL|TRUNC|ROUNDUP|ROUNDDOWN)\([^()]*\)",
    re.IGNORECASE)
# A formula fragment led by "=" (prose never starts a clause with a bare "=").
_FORMULA_EQ_RE = re.compile(
    r"=\s*[+\-]?\s*\$?[A-Z]{1,3}\$?\d{1,6}(?::\$?[A-Z]{1,3}\$?\d{1,6})?"
    r"(?:\s*[+\-*/]\s*\$?[A-Z]{1,3}\$?\d{1,6}(?::\$?[A-Z]{1,3}\$?\d{1,6})?)*")
# A bare arithmetic chain ("D44+D55"), no leading "=". Requires at least one
# operator so an isolated cell-shaped token (a real domain unit) never
# matches alone.
_CELL_CHAIN_RE = re.compile(
    r"\$?[A-Z]{1,3}\$?\d{1,6}(?::\$?[A-Z]{1,3}\$?\d{1,6})?"
    r"(?:\s*[+\-*/]\s*\$?[A-Z]{1,3}\$?\d{1,6}(?::\$?[A-Z]{1,3}\$?\d{1,6})?)+")
# The one recurring bare-subject shape observed live ("H53 referenziert...").
_CELL_SUBJECT_RE = re.compile(
    r"^\$?[A-Z]{1,3}\$?\d{1,6}(?=\s+(?:referenziert|verwendet|verweist|"
    r"ist\b|enthält))")


def _strip_cell_refs(text: "Optional[str]", sheet_names) -> "Optional[str]":
    """Mechanical backstop for close_table's own "no cell address in the
    sentence" prompt guidance, which prompt compliance alone doesn't
    reliably enforce. Strips a qualified sheet!cell reference, an Excel
    function call, a formula fragment, a bare cell-arithmetic chain, and
    the one recurring bare-subject shape, then tidies leftover punctuation.
    Can leave a grammatically rough sentence — still better than a cell
    reference in it."""
    if not text:
        return text
    out = text
    for name in sorted(set(sheet_names or []), key=len, reverse=True):
        esc = re.escape(name)
        out = re.sub(
            r"(?:'%s'|%s)!\$?[A-Z]{1,3}\$?\d{1,6}(?::\$?[A-Z]{1,3}\$?\d{1,6})?"
            % (esc, esc), "", out)
    out = _EXCEL_FUNC_CALL_RE.sub("", out)
    out = _FORMULA_EQ_RE.sub("", out)
    out = _CELL_CHAIN_RE.sub("", out)
    out = _CELL_SUBJECT_RE.sub("", out)
    out = re.sub(r"\(\s*[,;]?\s*\)", "", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\s+([,.;:)])", r"\1", out)
    out = re.sub(r"([(])\s+", r"\1", out)
    return out.strip() or None


def _fmt_num(value: Any) -> str:
    if value is None:
        return "–"
    if isinstance(value, (int, float)):
        return _german_number(value)
    return _esc(value)


def _symbol_span(status: str) -> str:
    glyph = _SYMBOL_GLYPH.get(status, _SYMBOL_GLYPH["warn"])
    cls = _SYMBOL_CLASS.get(status, "warn")
    label = _SYMBOL_LABEL.get(status, status)
    return '<span class="sym %s" title="%s">%s</span>' % (cls, _esc(label), glyph)


_CSS = """
:root {
  --bg: #f6f4ef;
  --surface: #ffffff;
  --ink: #1e2530;
  --ink-muted: #5b6472;
  --accent: #2d4a63;
  --line: #ddd7c8;
  --ok: #1f7a52;      --ok-bg: #e7f2ec;
  --bad: #a23b2e;     --bad-bg: #f8ece9;
  --warn: #93650f;    --warn-bg: #f8efdc;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #14181f; --surface: #1b212b; --ink: #e8e6df; --ink-muted: #9aa3ac;
    --accent: #8db2d1; --line: #2c3441;
    --ok: #6fcf9c;  --ok-bg: #16291f;
    --bad: #e6897a; --bad-bg: #2e1a17;
    --warn: #e0b464; --warn-bg: #2e2410;
  }
}
:root[data-theme="dark"] {
  --bg: #14181f; --surface: #1b212b; --ink: #e8e6df; --ink-muted: #9aa3ac;
  --accent: #8db2d1; --line: #2c3441;
  --ok: #6fcf9c;  --ok-bg: #16291f;
  --bad: #e6897a; --bad-bg: #2e1a17;
  --warn: #e0b464; --warn-bg: #2e2410;
}
:root[data-theme="light"] {
  --bg: #f6f4ef; --surface: #ffffff; --ink: #1e2530; --ink-muted: #5b6472;
  --accent: #2d4a63; --line: #ddd7c8;
  --ok: #1f7a52;  --ok-bg: #e7f2ec;
  --bad: #a23b2e; --bad-bg: #f8ece9;
  --warn: #93650f; --warn-bg: #f8efdc;
}
* { box-sizing: border-box; }
body {
  background: var(--bg); color: var(--ink);
  font-family: Georgia, "Iowan Old Style", "Palatino Linotype", "Book Antiqua", serif;
  max-width: 860px; margin: 2.5rem auto; padding: 0 1.75rem 3rem; line-height: 1.5;
}
.masthead { border-bottom: 2px solid var(--ink); padding-bottom: 0.9rem; margin-bottom: 1.4rem; }
h1 { font-size: 1.55rem; font-weight: 700; margin: 0 0 0.2rem; text-wrap: balance;
     letter-spacing: 0.01em; }
.sub { color: var(--ink-muted); font-size: 0.85rem;
       font-family: -apple-system, "Segoe UI", Arial, sans-serif; }
h2 { font-size: 1.05rem; font-weight: 700; margin: 1.6rem 0 0.6rem; color: var(--accent); }
.header-facts { display: flex; flex-wrap: wrap; gap: 1.6rem 2.2rem; margin-top: 1rem;
                font-family: -apple-system, "Segoe UI", Arial, sans-serif; }
.header-facts div { min-width: 150px; }
.header-facts .label { color: var(--ink-muted); font-size: 0.68rem; text-transform: uppercase;
                        letter-spacing: 0.07em; margin-bottom: 0.15rem; }
.header-facts > div > div:last-child { font-size: 0.95rem; }
.verdict-banner {
  display: flex; align-items: center; gap: 1rem; padding: 1rem 1.2rem;
  background: var(--surface); border: 1px solid var(--line); border-left: 5px solid var(--accent);
  margin-bottom: 1.4rem;
}
.verdict-banner.ok  { border-left-color: var(--ok); }
.verdict-banner.bad { border-left-color: var(--bad); }
.verdict-banner.warn{ border-left-color: var(--warn); }
.verdict-banner .sym { font-size: 2.1rem; line-height: 1; font-family: -apple-system, sans-serif; }
.verdict-banner .text { font-size: 1.15rem; font-weight: 700; letter-spacing: 0.01em; }
.verdict-banner .agent-note { font-size: 0.82rem; color: var(--ink-muted); font-weight: 400;
                               margin-top: 0.2rem;
                               font-family: -apple-system, "Segoe UI", Arial, sans-serif; }
.sym { display: inline-block; font-weight: 700; font-family: -apple-system, sans-serif; }
.sym.ok { color: var(--ok); }
.sym.bad { color: var(--bad); }
.sym.warn { color: var(--warn); }
.sym.info { color: var(--ink-muted); }
.verdict-secondary { display: flex; align-items: center; gap: 0.6rem; padding: 0.5rem 1.2rem;
                      font-size: 0.85rem; color: var(--ink-muted); margin: -0.6rem 0 1.4rem;
                      font-family: -apple-system, "Segoe UI", Arial, sans-serif; }
.verdict-secondary .sym { font-size: 1.1rem; }
.incomplete-banner {
  background: var(--warn-bg); border: 1px solid var(--warn); border-radius: 4px;
  padding: 0.7rem 1rem; margin-bottom: 1.2rem; font-size: 0.85rem; color: var(--ink);
  font-family: -apple-system, "Segoe UI", Arial, sans-serif;
}
.incomplete-banner strong { color: var(--warn); }
.contradiction-banner {
  background: var(--warn-bg); border: 1px solid var(--warn); border-radius: 4px;
  padding: 0.7rem 1rem; margin-bottom: 1.2rem; font-size: 0.85rem; color: var(--ink);
  font-family: -apple-system, "Segoe UI", Arial, sans-serif;
}
.contradiction-banner strong { color: var(--warn); }
.contradiction-banner ul { margin: 0.4rem 0 0; padding-left: 1.2rem; }
.contradiction-banner li { margin-bottom: 0.35rem; }
.contradiction-banner .cell { font-weight: 600; }
.review-banner {
  background: var(--surface); border: 1px solid var(--line); border-left: 5px solid var(--accent);
  border-radius: 4px; padding: 0.7rem 1rem; margin-bottom: 1.2rem; font-size: 0.85rem;
  color: var(--ink); font-family: -apple-system, "Segoe UI", Arial, sans-serif;
}
.review-banner strong { color: var(--accent); }
.review-banner ul { margin: 0.4rem 0 0; padding-left: 1.2rem; }
.review-banner li { margin-bottom: 0.35rem; }
.review-banner .cell { font-weight: 600; }
.headline-results .item {
  background: var(--surface); border: 1px solid var(--line); border-radius: 4px;
  padding: 0.7rem 1rem; margin-bottom: 0.55rem;
  display: flex; justify-content: space-between; align-items: baseline; gap: 1.2rem;
}
.headline-results .item .desc { font-size: 0.82rem; color: var(--ink-muted);
                                 font-family: -apple-system, "Segoe UI", Arial, sans-serif; }
.headline-results .item .value { font-size: 1.3rem; font-weight: 700; white-space: nowrap;
                                  font-variant-numeric: tabular-nums; }
.desc { font-size: 0.82rem; color: var(--ink-muted);
        font-family: -apple-system, "Segoe UI", Arial, sans-serif; }
.mismatch-caveat { color: var(--warn); margin-top: 0.15rem; }
.table-wrap { overflow-x: auto; }
table.checks {
  width: 100%; border-collapse: collapse; font-size: 0.83rem; margin-bottom: 0.6rem;
  font-family: -apple-system, "Segoe UI", Arial, sans-serif;
}
table.checks th {
  text-align: left; border-bottom: 2px solid var(--ink); padding: 0.45rem 0.55rem;
  font-size: 0.68rem; text-transform: uppercase; letter-spacing: 0.06em; color: var(--ink-muted);
}
table.checks td { border-bottom: 1px solid var(--line); padding: 0.45rem 0.55rem; vertical-align: top; }
table.checks tr:last-child td { border-bottom: 1px solid var(--ink); }
table.checks td.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
table.checks td.status { text-align: center; width: 2rem; }
h3 { font-size: 0.9rem; font-weight: 700; margin: 1.1rem 0 0.4rem; color: var(--ink); }
.ref { font-size: 0.72rem; color: var(--ink-muted); margin-top: 0.15rem;
       font-family: -apple-system, "Segoe UI", Arial, sans-serif; }
ul.per-cell { font-size: 0.72rem; color: var(--ink-muted); margin: 0.3rem 0 0;
              padding-left: 1.1rem; font-variant-numeric: tabular-nums;
              font-family: -apple-system, "Segoe UI", Arial, sans-serif; }
ul.per-cell li { margin: 0.05rem 0; }
.footer { font-size: 0.78rem; color: var(--ink-muted); margin-top: 1.8rem;
          border-top: 1px solid var(--line); padding-top: 0.8rem;
          font-family: -apple-system, "Segoe UI", Arial, sans-serif; }
.omitted-note { font-size: 0.82rem; color: var(--ink-muted); margin: 0.3rem 0 1rem;
                font-family: -apple-system, "Segoe UI", Arial, sans-serif; }
@media print {
  :root { --bg: #ffffff; --surface: #ffffff; --ink: #1a1a1a; --ink-muted: #444; }
  body { margin: 0.5rem auto; }
  .verdict-banner, .headline-results .item, .incomplete-banner,
  .contradiction-banner, .review-banner {
    -webkit-print-color-adjust: exact; print-color-adjust: exact; }
}
"""


def render_summary_html(summary: dict) -> str:
    """Self-contained HTML (inline CSS, no external assets, no JS) —
    German text throughout, matching format_report()'s language. Print-
    friendly (one @media print block); intended to be opened in a browser
    and printed to PDF directly."""
    header = summary["header"]
    verdict = summary["verdict"]
    result_verdict = summary.get("result_verdict")

    facts = ['<div><div class="label">Arbeitsmappe</div>%s</div>'
            % _esc(header.get("workbook_file"))]
    muni = header.get("municipality")
    if muni:
        muni_label = ("Gemeinde" if muni.get("agent_supplied")
                      else "Gemeinde (automatisch erkannt)")
        facts.append('<div><div class="label">%s</div>%s</div>'
                     % (_esc(muni_label), _esc(muni.get("value"))))
    period = header.get("period")
    if period:
        period_label = ("Kalkulationszeitraum" if period.get("agent_supplied")
                        else "Kalkulationszeitraum (automatisch erkannt)")
        facts.append('<div><div class="label">%s</div>%s</div>'
                     % (_esc(period_label), _esc(period.get("value"))))
    facts.append('<div><div class="label">Bericht erstellt</div>%s</div>'
                % _esc(header.get("run_date")))

    incomplete_html = ""
    completeness = summary.get("completeness")
    if completeness:
        pending = completeness.get("pending_sheets") or []
        pending_text = (
            ("Nicht abgeschlossen: %s." % ", ".join(_esc(s) for s in pending))
            if pending else "")
        reasons_text = "; ".join(_esc(r) for r in (completeness.get("reasons") or []))
        incomplete_html = (
            '<div class="incomplete-banner">'
            '<strong>⚠ Prüfung nicht vollständig abgeschlossen</strong> — '
            'das Aktionsbudget wurde erreicht, bevor jedes Blatt geprüft '
            'werden konnte. %s%s Alle Aussagen unten gelten nur für die '
            'tatsächlich geprüften Blätter — kein abschließendes Urteil zur '
            'gesamten Arbeitsmappe.</div>'
            % (pending_text, (" (%s)" % reasons_text) if reasons_text else ""))

    # Two verdicts, deliberately shown separately — see build_summary().
    primary = result_verdict or verdict
    primary_caption = ("Verifikation des ausgewiesenen Ergebnisses"
                       if result_verdict else "Gesamturteil zur Kalkulation")
    banner = (
        '<div class="verdict-banner %s">'
        '<div class="sym">%s</div>'
        '<div><div class="text">%s</div><div class="agent-note">%s</div>'
        % (_SYMBOL_CLASS.get(primary["symbol"], "warn"),
           _SYMBOL_GLYPH.get(primary["symbol"], _SYMBOL_GLYPH["warn"]),
           _esc(primary.get("computed_label")), _esc(primary_caption)))
    # Surface the agent's own self-assessment whenever it diverges from the
    # primary verdict, or says "incorrect".
    agent_verdict = verdict.get("agent_verdict")
    if agent_verdict and (agent_verdict != primary["computed"]
                          or agent_verdict == "incorrect"):
        reason = verdict.get("agent_verdict_reason")
        banner += ('<div class="agent-note">Einschätzung des Agenten: %s%s</div>'
                  % (_esc(verdict.get("agent_verdict_label")),
                     ("<br>Begründung: %s" % _esc(reason)) if reason else ""))
    banner += "</div></div>"

    secondary_html = ""
    if result_verdict and result_verdict["computed"] != verdict["computed"]:
        blockers = result_verdict.get("blockers") or []
        _REASON_DE = {"finding": "Befund", "unresolved_target": "ungeklärte Prüfung"}
        blocker_text = ""
        if blockers:
            parts = ["%s (%s)" % (_esc(b["cell"]), _esc(_REASON_DE.get(b["reason"], b["reason"])))
                    for b in blockers[:5]]
            more = len(blockers) - 5
            if more > 0:
                parts.append("+%d weitere" % more)
            blocker_text = (" Betroffene Zellen: %s." % ", ".join(parts))
        self_cells = result_verdict.get("self_confirmed_cells") or []
        if not blockers and self_cells:
            shown = ", ".join(_esc(c) for c in self_cells[:5])
            more = result_verdict.get("self_confirmed_count", 0) - 5
            if more > 0:
                shown += ", +%d weitere" % more
            blocker_text = (
                " Nicht wirklich geprüft: bei %d Zelle(n) auf dem Rechenweg "
                "zum Ergebnis wurde nur die eigene Formel der Zelle "
                "nachgerechnet (%s) — das bestätigt die Formel nicht."
                % (result_verdict.get("self_confirmed_count", 0), shown))
        secondary_html = (
            '<div class="verdict-secondary">%s<div>Gesamturteil Arbeitsmappe '
            '(inkl. Nebenrechnungen, die nicht ins ausgewiesene Ergebnis '
            'einfließen): <strong>%s</strong>.%s — siehe Tabelle unten und '
            'vollständiger Bericht.</div></div>'
            % (_symbol_span(verdict["symbol"]), _esc(verdict.get("computed_label")),
               blocker_text))

    headline_html = ""
    if summary["headline_results"] is not None:
        items = []
        for r in summary["headline_results"]:
            caption = r.get("reason") or ""
            note = r.get("check") or ""
            if caption and note and note != caption:
                desc = "%s — %s" % (caption, note)
            else:
                desc = caption or note
            mismatch_note = (
                '<div class="desc mismatch-caveat">&#8505; Bezeichnung teilt '
                'kein Wort mit der echten Zeilen-Beschriftung dieser Zelle'
                '%s — noch einmal prüfen.</div>'
                % ((' ("%s")' % _esc(r["label"])) if r.get("label") else "")
                if r.get("label_caption_mismatch") else "")
            items.append(
                '<div class="item">'
                '<div><div class="value">%s</div><div class="desc">%s (%s)</div>%s</div>'
                '<div>%s</div></div>'
                % (_fmt_num(r.get("value")), _esc(desc), _esc(r.get("cell")),
                   mismatch_note, _symbol_span(r.get("status"))))
        headline_html = (
            '<h2>Endergebnis der Kalkulation</h2><div class="headline-results">%s</div>'
            % "".join(items))
    else:
        headline_html = (
            '<h2>Endergebnis der Kalkulation</h2>'
            '<p class="omitted-note">Der Agent hat kein Endergebnis als solches '
            'benannt (designate_result nicht aufgerufen) — siehe vollständiger '
            'Bericht für die Einzelprüfungen.</p>')

    # Whole-workbook narrative, absent entirely when the agent never wrote
    # one.
    chain_rows = summary.get("calculation_chain") or []
    chain_html = ""
    if chain_rows:
        items = "".join(
            '<div class="item"><p>%s</p>'
            '<div class="ref">%s → %s</div></div>'
            % (_esc(row["text"]), _esc(row["from_cell"] or ""),
               _esc(row["to_cell"] or ""))
            for row in chain_rows)
        chain_html = ("<h2>Zusammenhang der Auffälligkeiten</h2>"
                     '<div class="items">%s</div>' % items)

    # Per-sheet-family Wichtige-Prüfungen tables. Every family renders
    # something: a full table, or a one-liner below the relevance floor.
    sheet_sections = []
    for label, entries, relevance in _wichtige_pruefungen_groups(
            summary, summary.get("sheet_families") or []):
        if not entries:
            note = ("Reines Hilfsblatt ohne eigene, für das Ergebnis "
                    "relevante Berechnung." if relevance == "scaffolding"
                    else "Geprüft, keine dokumentierten Einzelprüfungen.")
            sheet_sections.append(
                '<h3>%s</h3><p class="omitted-note">%s</p>'
                % (_esc(label or "Übergreifend"), _esc(note)))
            continue
        rows = []
        for e in entries:
            ref = ('<div class="ref">Referenz: %s</div>'
                  % _esc(", ".join(e.get("cells") or []))
                  if e.get("cells") else "")
            # Collapse to a single-number display only when every verified
            # cell's own formatted numbers agree; render a per-cell list
            # otherwise.
            per_cell = e.get("per_cell") or []
            distinct = {(_fmt_num(pc.get("reported")),
                        _fmt_num(pc.get("computed")),
                        _fmt_num(pc.get("difference")))
                       for pc in per_cell}
            unverified = e.get("unverified_cells") or []
            if len(distinct) <= 1:
                reported, computed, difference = (
                    (per_cell[0].get("reported"), per_cell[0].get("computed"),
                     per_cell[0].get("difference")) if per_cell
                    else (e.get("reported"), e.get("computed"),
                         e.get("difference")))
                extra = ""
                if unverified:
                    extra = ('<div class="ref">Nicht einzeln geprüft: %s</div>'
                            % _esc(", ".join(unverified)))
                rows.append(
                    "<tr><td>%s%s%s</td><td class='num'>%s</td>"
                    "<td class='num'>%s</td><td class='num'>%s</td>"
                    "<td class='status'>%s</td></tr>"
                    % (_esc(e["text"]), ref, extra,
                       _fmt_num(reported), _fmt_num(computed),
                       _fmt_num(difference), _symbol_span(e["status"])))
            else:
                detail_items = "".join(
                    "<li>%s: %s / %s / %s</li>"
                    % (_esc(pc.get("cell")), _fmt_num(pc.get("reported")),
                       _fmt_num(pc.get("computed")),
                       _fmt_num(pc.get("difference")))
                    for pc in per_cell)
                extra = ('<div class="ref">Nicht einzeln geprüft: %s</div>'
                        % _esc(", ".join(unverified))) if unverified else ""
                rows.append(
                    "<tr><td>%s%s%s<ul class=\"per-cell\">%s</ul></td>"
                    "<td class='num' colspan='3'>siehe Details je Zelle</td>"
                    "<td class='status'>%s</td></tr>"
                    % (_esc(e["text"]), ref, extra, detail_items,
                       _symbol_span(e["status"])))
        sheet_sections.append(
            '<h3>%s</h3><div class="table-wrap"><table class="checks">'
            '<thead><tr><th>Prüfung</th><th>Berichtet</th><th>Nachgerechnet</th>'
            '<th>Differenz</th><th>Status</th></tr></thead>'
            '<tbody>%s</tbody></table></div>'
            % (_esc(label or "Übergreifend"), "".join(rows)))
    wichtige_html = "<h2>Wichtige Prüfungen</h2>" + (
        "".join(sheet_sections) if sheet_sections else
        '<p class="omitted-note">Keine Auffälligkeiten oder Prüfungen zu zeigen.</p>')

    # Broken/damaged cells — a dedicated section, deliberately separate
    # from Wichtige Prüfungen: this is file damage (a literal Excel error
    # value), never a calculation-level judgment. Empty when nothing
    # relevant was found (the common case).
    broken_html = ""
    broken = summary.get("broken_cells") or []
    if broken:
        broken_rows = []
        for e in broken:
            count_note = (" (betrifft %d Zellen)" % e["count"]
                         if e.get("count", 1) > 1 else "")
            broken_rows.append(
                "<tr><td>%s</td><td>%s%s<div class='ref'>Referenz: %s</div>"
                "</td></tr>"
                % (_esc(e.get("sheet")), _esc(e.get("cause")), count_note,
                   _esc(", ".join(e.get("cells") or []))))
        broken_html = (
            '<h2>Auffällige/beschädigte Zellen</h2>'
            '<p class="omitted-note">Fehlerzellen, die für das Ergebnis '
            'relevant sind oder bereits dokumentiert wurden — Details im '
            'vollständigen Bericht.</p>'
            '<div class="table-wrap"><table class="checks">'
            '<thead><tr><th>Blatt</th><th>Befund</th></tr></thead>'
            '<tbody>%s</tbody></table></div>' % "".join(broken_rows))

    # Hinweise: coverage caveats, file integrity, and the token/action
    # footer are provenance, not the finding, so they render last.
    usage = summary.get("usage") or {}
    tokens_note = ""
    if usage.get("prompt_tokens"):
        total_tokens = usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
        tokens_note = " &middot; %s Tokens" % _fmt_num(total_tokens)
    footer = (
        '<div class="footer">%d Aktionen ausgeführt%s. Vollständiger Bericht: '
        'report.txt (jede Einzelprüfung, Formeln, Enthaltungen).</div>'
        % (summary.get("actions_taken") or 0, tokens_note))
    hinweise_html = (
        '<h2>Hinweise</h2><p>%s</p>%s'
        % (_esc(summary["file_integrity_line"]), footer))

    return """<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<title>Prüfbericht (Kurzfassung) — %s</title>
<style>%s</style></head>
<body>
<h1>Prüfbericht Gebührenkalkulation — Kurzfassung</h1>
<div class="sub">Zusammenfassung des vollständigen Prüfberichts — kein Ersatz dafür,
siehe report.txt für jede Einzelprüfung.</div>
<div class="header-facts">%s</div>
%s
%s
%s
%s
%s
%s
%s
</body></html>""" % (
        _esc(header.get("workbook_file")), _CSS, "".join(facts),
        banner + incomplete_html, secondary_html,
        headline_html, chain_html, wichtige_html, broken_html, hinweise_html)
