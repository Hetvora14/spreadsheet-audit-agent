"""The table-walk orchestrator (owner-approved workflow)."""
from __future__ import annotations

import json
import os
import re
import sys
import time

if __package__ in (None, ""):  # direct script execution
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from structured_agent import dependency_graph, error_types, llm_client
from structured_agent.agent_prompts import (
    GOAL_PROMPT, REVIEW_PROMPT, SEMANTIC_ROLES_BLOCK, TABLE_ROLES_BLOCK,
    MATERIALITY_HINT_BLOCK, UNPROVABLE_MATERIAL_HINT_BLOCK,
    DESIGNATE_RESULT_CONFIRM_BLOCK, ERROR_TYPES_BLOCK)
from structured_agent.agent_tools import (
    TOLERANCE, TableWalkTools, _ARGUMENT_SHAPE_RETRY_HINT)
from structured_agent.report import ReportBuilder, _plan_summary, label_caption_mismatch
from structured_agent.run_state import (
    _MAX_BRIEFING_CHARS,
    _normalize_cell,
    _normalize_qualified_cell,
    ACTION_CALCULATE,
    ACTION_CLOSE_TABLE,
    ACTION_CONSUMERS_OF,
    ACTION_DESCRIBE_TABLE,
    ACTION_DESIGNATE_RESULT,
    ACTION_FINALIZE,
    ACTION_FIND_CELLS,
    STATUS_SEVERITY,
    ACTION_INSPECT_FORMULAS,
    ACTION_LIST_SHEETS,
    ACTION_NOTE_TABLE,
    ACTION_PLAN_TABLE,
    ACTION_OPEN_TABLE,
    ACTION_PROFILE_TABLE,
    ACTION_RECORD_ABSTENTION,
    ACTION_RECORD_FINDING,
    ACTION_RETRACT_FINDING,
    ACTION_REOPEN_TABLE,
    ACTION_REQUEST_USER,
    ACTION_TRACE_IMPACT,
    ALL_ACTIONS,
    RunState,
    STATUS_AWAITING_USER,
    STATUS_FINALIZED,
    STATUS_INVENTORY,
    STATUS_TABLE_OPEN,
    table_status,
    unresolved_cross_targets,
    unresolved_targets,
)

_MAX_NOTE_CHARS = 2000

_MAX_PLAN_REGIONS_REPLAYED = 25

_BARRIER_ACTIONS = frozenset({
    ACTION_LIST_SHEETS,
    ACTION_OPEN_TABLE,
    ACTION_CLOSE_TABLE,
    ACTION_REOPEN_TABLE,
    ACTION_NOTE_TABLE,
    ACTION_DESIGNATE_RESULT,
    ACTION_FINALIZE,
    ACTION_REQUEST_USER,
})

_NOTE_ROW_CLAIM_RE = re.compile(
    r"bestätigt\s+für\s+Zeilen?\s+([\d]+(?:\s*(?:,|und|oder)\s*[\d]+)*)",
    re.IGNORECASE)
_TARGET_ROW_RE = re.compile(r"(\d+)$")

_NOTE_REFERENCE_CLAIM_RE = re.compile(
    r"\b([A-Za-z]{1,3}\d{1,6})\s+referenziert\s+([^.\n]+)", re.IGNORECASE)

_CIRCULAR_CLAIM_RE = re.compile(
    r"zirkul[aä]r|circular|verweist\s+auf\s+sich\s+selbst|"
    r"referenziert\s+sich\s+selbst|self[- ]referen",
    re.IGNORECASE)


_EXTERNAL_CLAIM_RE = re.compile(r"extern", re.IGNORECASE)

_SIG_OFFSET_TERM_RE = re.compile(r"([A-Za-z]{1,3})\[([-+]?\d+)\]")

_ABSTENTION_LANDING_EXEMPT_CODES = frozenset({
    "structural_column_target",
    "cross_sheet_not_yet_available",
})

_EROSION_MIN_CELLS = 5        # below this absolute count, always allowed
_EROSION_MIN_FRACTION = 0.30  # below this fraction of current exempt, always allowed

# Model-facing action schemas.
ACTION_SCHEMAS = [
    {"type": "function", "function": {
        "name": ACTION_LIST_SHEETS,
        "description": ("Vollständiges Blatt-Inventar der Arbeitsmappe "
                        "(inkl. versteckter Blätter, nichts vorgefiltert): "
                        "Name, Größe, Zahlen-/Formel-/Fehlerzellen. DU "
                        "entscheidest, was relevant ist."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    }},
    {"type": "function", "function": {
        "name": ACTION_OPEN_TABLE,
        "description": (
            "EINE Tabelle öffnen: strukturierte, FORMELFREIE Ansicht (Zeilen "
            "mit Label und Werten, Spaltenüberschriften). Bewusst ohne "
            "Formeln: Deine Hypothesen entstehen aus Labels und Werten. "
            "Weist zusätzlich die FEHLERZELLEN des Blatts aus (#REF!, "
            "#DIV/0! …) — bewerte, ob sie die Rechenlogik betreffen "
            "(dann record_finding). Auch zum Nachfordern weiterer Zeilen "
            "der offenen Tabelle (rows='61:120')."),
        "parameters": {"type": "object", "properties": {
            "sheet": {"type": "string"},
            "rows": {"type": "string",
                     "description": "optionales Zeilenfenster, z.B. '1:60'"},
        }, "required": ["sheet"]},
    }},
    {"type": "function", "function": {
        "name": ACTION_PROFILE_TABLE,
        "description": (
            "SPALTENPROFIL einer Tabelle statt Zeile für Zeile blättern: je "
            "Spalte Anzahl befüllter/Formel-/Zahlen-/Text-/Fehlerzellen, "
            "Überschrift, ein Beispielwert — plus aufgelöste definierte "
            "Namen, Spaltenrollen, Varianten-Blöcke, ausgeblendete Zeilen "
            "und Fehlerzellen der ganzen Tabelle. Zusätzlich signature_groups: "
            "ALLE Formelzellen gruppiert nach ihrer zeilen-relativen Form "
            "(dieselbe Rechnung, nur die Zeile verschoben) — auf großen "
            "Tabellen sind tausende Formeln oft nur eine Handvoll solcher "
            "Rollen (group_id, Beispielzelle, Anzahl). Nutze dies zur "
            "ORIENTIERUNG, VOR oder statt mehrfachem open_table mit "
            "Zeilenfenstern — besonders bei großen Tabellen (hunderte/"
            "tausende Zeilen), wo Blättern die Struktur nicht erkennen "
            "lässt."),
        "parameters": {"type": "object", "properties": {
            "sheet": {"type": "string",
                      "description": "nur nötig, wenn keine Tabelle offen ist"},
        }, "required": []},
    }},
    {"type": "function", "function": {
        "name": ACTION_CALCULATE,
        "description": (
            "Der deterministische Rechner — prüft EINE Hypothese: "
            "Rechenausdruck über Zellen der OFFENEN Tabelle, das Werkzeug "
            "rechnet UND vergleicht (Differenz, bestätigt/abweichend). "
            "Erlaubt: Zahlen, Zelladressen, Text in Anführungszeichen, "
            "+ - * / (), Vergleiche (=, <>, <, >, <=, >=), sowie SUMME/SUM, "
            "MITTELWERT/AVERAGE, MIN, MAX, RUNDEN/ROUND, ABS, TRUNC/"
            "ROUNDDOWN, ROUNDUP, INT, SUBTOTAL/TEILERGEBNIS, SUMMEWENN/"
            "SUMIF, SUMMEWENNS/SUMIFS, WENN/IF, UND/AND, ODER/OR, NICHT/NOT "
            "über Zellen und Bereiche. SUMMEWENN(Bereich;Kriterium;"
            "[Summenbereich]) summiert ohne dritten Parameter den Bereich "
            "selbst; SUMMEWENNS(Summenbereich;Kriterienbereich1;"
            "Kriterium1;...) hat den Summenbereich ZUERST — umgekehrte "
            "Reihenfolge zu SUMMEWENN. Kriterium: ein Wert (=Gleichheit) "
            "oder ein Vergleich in Anführungszeichen ('>0', '<=5', '<>'). "
            "WENN verzweigt wie Excel: nur der gewählte Zweig wird "
            "ausgewertet, Zellen im anderen Zweig müssen nicht sinnvoll "
            "sein. UND/ODER werten dagegen IMMER alle Argumente aus (kein "
            "Kurzschluss, wie Excel). Textvergleiche (=, <>) sind wie in "
            "Excel GROSS-/Kleinschreibung egal; <, >, <=, >= nur für "
            "Zahlen. Beispiele: 'SUMME(E9:E18)', "
            "'RUNDEN(MITTELWERT(B9:F9);0)', "
            "'WENN(R8=\"VIII\";RUNDEN(O8;0);\"-\")'. "
            "compare_to = Zielzelle laut Deiner Hypothese. check = WAS "
            "geprüft wird, in Fachsprache für den Bericht, z.B. "
            "'Restbuchwert 31.12. = AHK - kumulierte AfA' — Pflicht bei "
            "compare_to. target_role = GESCHÄFTSWERT (Kosten, Gebühr, "
            "Menge mit Bedeutung) oder STRUKTURELL (Index, Zähler, "
            "Schlüssel ohne fachliche Bedeutung)? Ebenfalls Pflicht bei "
            "compare_to. Ohne compare_to nur exploratives Rechnen (zählt "
            "NICHT als Prüfung). QUERBEZUGS-PHASE (alle Blätter "
            "abgeschlossen): Bezüge über Blattgrenzen erlaubt und PFLICHT-"
            "qualifiziert, Blattname in einfachen Anführungszeichen: "
            "'Anla'!L34+'Anla'!L22, compare_to='GBK_1+2'!E46. "
            "Zusätzliche Ergebnis-Hinweise, rein informativ (ändern matched "
            "NICHT): tainted_inputs — eine genutzte Zelle hängt von einem "
            "bereits unauflösbaren definierten Namen ab; der aktuelle Wert "
            "kann ein stiller Ersatzwert sein (z.B. IFERROR(...;0)) statt "
            "einer echten Zahl — ein KORREKT damit ist etwas ANDERES als "
            "ein KORREKT ohne, benenne das explizit statt es wie einen "
            "gewöhnlichen Treffer zu behandeln. formula_shape_caveat bei "
            "einem Treffer — Dein Ausdruck stimmt rechnerisch, referenziert "
            "aber KEINE Zelle der echten Formel: ein Zufallstreffer ist "
            "möglich. formula_shape_partial_match — schwächere Variante: "
            "Dein Ausdruck referenziert einen nur TEILWEISE überlappenden "
            "Bereich als die echte Formel (z.B. eine Teilmenge eines "
            "SUMME-Bereichs, zufällig gleich weil die fehlenden Zellen "
            "leer sind). target_formula (bei Abweichung immer vorhanden, "
            "bei Treffer nur zusammen mit einem der beiden Caveats) zeigt "
            "die echte Formel der Zielzelle — nutze sie SOFORT für die "
            "nächste Hypothese, statt eine frühere inspect_formulas-"
            "Ansicht aus dem Gedächtnis zu rekonstruieren."),
        "parameters": {"type": "object", "properties": {
            "expression": {"type": "string"},
            "check": {"type": "string",
                      "description": "Kurzname der geprüften Größe/Beziehung"},
            "compare_to": {"type": "string"},
            "target_role": {"type": "string",
                            "enum": ["business_value", "structural"],
                            "description": ("Pflicht bei compare_to: ist die "
                                             "Zielzelle ein Geschäftswert "
                                             "oder strukturell (Index/"
                                             "Zähler/Schlüssel)?")},
        }, "required": ["expression"]},
    }},
    {"type": "function", "function": {
        "name": ACTION_INSPECT_FORMULAS,
        "description": (
            "Formelansicht der OFFENEN Tabelle. Zur Diagnose einer "
            "Abweichung (Hypothese falsch oder Blatt fehlerhaft?) und zur "
            "Bestätigung vor close_table — aber auch VOR der ersten "
            "Hypothese zulässig, wenn die Formel selbst die Spezifikation "
            "ist (z.B. eine mehrstufige Auswahlregel in einer großen "
            "Tabelle). Jede spätere calculate-Prüfung merkt sich "
            "automatisch, ob sie vor oder nach diesem Blick erfolgte "
            "(erscheint im Bericht als after_formulas) — das macht die "
            "Herkunft jeder Hypothese nachvollziehbar, statt den Zugriff zu "
            "rationieren. Eine Formel ist trotzdem nie selbst ein Beweis — "
            "bestätigen kann nur der Rechner."),
        "parameters": {"type": "object", "properties": {
            "rows": {"type": "string",
                     "description": "optionales Zeilenfenster, z.B. '40:60'"},
            "sheet": {"type": "string",
                      "description": ("nur in der Querbezugs-Phase: welches "
                                      "Blatt")},
        }, "required": []},
    }},
    {"type": "function", "function": {
        "name": ACTION_FIND_CELLS,
        "description": (
            "Gezielte Suche über Zellen — standardmäßig die offene Tabelle, "
            "ODER per sheet= EIN anderes Blatt, ODER mit all_sheets=true "
            "(oder wenn gerade keine Tabelle offen ist, z.B. in der "
            "Querbezugs-Phase) DIE GANZE ARBEITSMAPPE. Mindestens eines der "
            "Kriterien angeben, beliebig kombinierbar (UND-verknüpft): "
            "formula_pattern (regulärer Ausdruck über die Formel), "
            "label_pattern (regulärer Ausdruck über die Zeilen-Beschriftung "
            "— 'wo im Blatt/in der Mappe steht X'), value[+tolerance] "
            "(Zahlenwert mit Toleranz, Standard wie beim Rechner — 'wo "
            "kommt dieser Wert noch vor', z.B. um die echte Quellzelle "
            "eines Querbezugs zu finden statt sie zu erraten), "
            "value_min/value_max (Größenordnung), header_pattern "
            "(Spaltenüberschrift), has_formula (true/false — reine "
            "Zahlenwerte von Formelzellen trennen), type "
            "(number/text/error), column, row_min/row_max, terminal_only "
            "(true — nur Zellen, die NICHTS sonst liest; der stärkste "
            "Hinweis auf das echte Endergebnis eines Blatts). Ersetzt das "
            "Blättern durch hunderte Zeilen ODER mehrere Blätter."),
        "parameters": {"type": "object", "properties": {
            "sheet": {"type": "string",
                      "description": "optional: EIN bestimmtes Blatt statt der offenen Tabelle"},
            "all_sheets": {"type": "boolean",
                           "description": ("true: die GANZE Arbeitsmappe "
                                           "durchsuchen, auch wenn eine "
                                           "Tabelle offen ist")},
            "formula_pattern": {"type": "string",
                                "description": "regulärer Ausdruck über die Formel"},
            "label_pattern": {"type": "string",
                              "description": ("regulärer Ausdruck über die "
                                              "Zeilen-Beschriftung (label "
                                              "oder label_parts)")},
            "header_pattern": {"type": "string",
                               "description": "regulärer Ausdruck über die Spaltenüberschrift"},
            "value": {"description": "gesuchter Zellwert (Zahl oder Text)"},
            "tolerance": {"type": "number",
                          "description": "nur mit value: Toleranz für Zahlenvergleich (Standard: Geld-Toleranz)"},
            "value_min": {"type": "number", "description": "untere Grenze für den Zellwert"},
            "value_max": {"type": "number", "description": "obere Grenze für den Zellwert"},
            "has_formula": {"type": "boolean",
                            "description": "true: nur Formelzellen; false: nur reine Werte"},
            "type": {"type": "string", "enum": ["number", "text", "error"]},
            "column": {"type": "string",
                       "description": "Spaltenbuchstabe, z.B. 'Q'"},
            "row_min": {"type": "integer"},
            "row_max": {"type": "integer"},
            "terminal_only": {"type": "boolean",
                              "description": ("true: nur Zellen, die von "
                                              "KEINER anderen Zelle/keinem "
                                              "anderen Blatt gelesen werden")},
        }, "required": []},
    }},
    {"type": "function", "function": {
        "name": ACTION_CONSUMERS_OF,
        "description": (
            "Welche ANDEREN Blätter lesen Zellen dieser Tabelle — "
            "deterministisch aus dem Formelgraphen, nicht durch Blättern zu "
            "erraten. Zeigt je verweisendem Blatt die Anzahl Bezüge und "
            "Beispiele (welche Zelle dort liest welche Zelle hier). Nütze "
            "dies, um die tatsächliche Reichweite einer Tabelle zu sehen — "
            "z.B. ob eine SUMME-Zeile hier von einer anderen Tabelle nur "
            "TEILWEISE übernommen wird — bevor Du sie schließt oder eine "
            "Querbezugs-Hypothese formulierst."),
        "parameters": {"type": "object", "properties": {
            "sheet": {"type": "string",
                      "description": "nur nötig, wenn keine Tabelle offen ist"},
        }, "required": []},
    }},
    {"type": "function", "function": {
        "name": ACTION_DESCRIBE_TABLE,
        "description": (
            "FORMEL-ROLLEN der OFFENEN Tabelle mit einem Fachlabel versehen "
            "— ein Dokumentationswerkzeug, KEINE Prüfung (ersetzt calculate "
            "nicht). profile_table zeigt signature_groups: Gruppen von "
            "Formelzellen mit identischer, nur zeilen-verschobener Form "
            "(group_id, Beispielzelle, Anzahl). Gib je Teil label (was diese "
            "Rolle fachlich ist) und group_ids (welche Gruppen dazugehören) "
            "an. Nützlich bei sehr großen Tabellen, um festzuhalten, was Du "
            "gesehen und eingeordnet hast, auch ohne jede Gruppe einzeln "
            "nachzurechnen — unbeschriebene Gruppen erscheinen im Bericht "
            "als offene Rollen (residue), rein zur Transparenz, ohne das "
            "Kalkulationsurteil zu verändern. In der Querbezugs-Phase auch "
            "für ein bereits GESCHLOSSENES Blatt nutzbar (sheet angeben) — "
            "um eine Formel-Rolle nachzutragen, die erst im Zusammenhang "
            "mit dem Endergebnis wichtig wurde, ohne das Blatt erneut "
            "öffnen zu müssen."),
        "parameters": {"type": "object", "properties": {
            "sheet": {"type": "string",
                      "description": "nur nötig, wenn keine Tabelle offen "
                                     "ist (Querbezugs-Phase)"},
            "parts": {
                "type": "array",
                "items": {"type": "object", "properties": {
                    "label": {"type": "string"},
                    "group_ids": {"type": "array", "items": {"type": "string"}},
                }, "required": ["label", "group_ids"]},
            },
        }, "required": ["parts"]},
    }},
    {"type": "function", "function": {
        "name": ACTION_PLAN_TABLE,
        "description": (
            "DEIN MODELL DIESER TABELLE — was sie IST, bevor Du einzelne "
            "Zellen prüfst. Du erarbeitest es selbst aus Labels, Werten und "
            "Formeln; der Formelgraph prüft es beim Schließen nach. Gib an: "
            "archetype (register = eine Zeile je Objekt, gleiche Rechnung je "
            "Zeile | rollforward = Fortschreibung über Perioden, Anfang_t = "
            "Schluss_t-1 | derivation_chain = Schritte, die auf ein Ergebnis "
            "zulaufen | allocation_matrix = Verteilung einer Summe über beide "
            "Achsen | summary_link = liest überwiegend andere Blätter); "
            "purpose (ein Satz: was rechnet dieses Blatt, was gibt es "
            "weiter); inputs (Zellen/Spalten, die Du für VORGEGEBEN hältst); "
            "outputs (was dieses Blatt liefert); flow (wie sich die Tabelle "
            "herleitet, z.B. ['F,G -> H','H,K -> L'] spaltenweise oder "
            "['D64,D68 -> D70'] zellweise); expected_flow (dieselbe Form, "
            "aber aus den BESCHRIFTUNGEN gelesen statt aus den Formeln — ein "
            "Widerspruch dazu ist ein Befund über das Blatt, kein Fehler "
            "Deiner Angabe); regions (Aufteilung des Blatts "
            "nach AUSDEHNUNG — 'A6:AH118', 'AI:AK', 'H' — je mit label, "
            "reason und disposition: verify = jede Zelle prüfen | sample = "
            "wiederkehrendes Muster, Vertreter genügen | exempt = gehört "
            "nicht zur Herleitung des Ergebnisses). Mehrere Aufrufe "
            "ergänzen sich; bei gleicher Zelle gilt die ZULETZT genannte "
            "Region, eine abgelehnte Region also einfach neu deklarieren."),
        "parameters": {"type": "object", "properties": {
            "sheet": {"type": "string",
                      "description": "nur nötig, wenn keine Tabelle offen ist"},
            "archetype": {"type": "string",
                          "enum": ["register", "rollforward",
                                   "derivation_chain", "allocation_matrix",
                                   "summary_link"]},
            "purpose": {"type": "string"},
            "inputs": {"type": "array", "items": {"type": "string"}},
            "outputs": {"type": "array", "items": {"type": "string"}},
            "flow": {"type": "array", "items": {"type": "string"},
                     "description": "'QUELLEN -> ZIEL' je Eintrag"},
            "expected_flow": {
                "type": "array", "items": {"type": "string"},
                "description": ("Was die BESCHRIFTUNGEN verlangen — gleiche "
                                "Form 'QUELLEN -> ZIEL' wie flow, aber aus "
                                "den Labels gelesen, NICHT aus den Formeln. "
                                "Eine Zeile, der der Formelgraph "
                                "widerspricht, ist kein Fehler Deiner "
                                "Angabe, sondern ein BEFUND über das Blatt "
                                "(und muss per record_finding / "
                                "record_abstention / note_table erledigt "
                                "werden).")},
            "reading": {
                "type": "array",
                "description": ("WAS DIE TABELLE SAGT, in ihren eigenen "
                                "Worten. Je Einheit ein Eintrag: bei "
                                "register/allocation_matrix je SPALTE, sonst "
                                "je ZEILE. says muss die Beschriftung aus dem "
                                "Blatt ZITIEREN (nicht umschreiben)."),
                "items": {"type": "object", "properties": {
                    "cells": {"type": "string",
                              "description": "eine Zelle/Spalte der Einheit"},
                    "says": {"type": "string",
                             "description": ("wie das Blatt selbst diese "
                                             "Einheit beschriftet")},
                    "role": {"type": "string",
                             "enum": ["input", "component", "total", "rate",
                                      "result", "control"]},
                    "of": {"type": "string",
                           "description": ("nur bei role=total: die "
                                           "Bestandteile, z.B. 'E11,E12'")},
                }, "required": ["cells", "says", "role"]},
            },
            "regions": {
                "type": "array",
                "items": {"type": "object", "properties": {
                    "cells": {"type": "string",
                              "description": "Bereich/Spalte(n), z.B. "
                                             "'A6:AH118' oder 'AI:AK'"},
                    "label": {"type": "string"},
                    "disposition": {"type": "string",
                                    "enum": ["verify", "sample", "exempt"]},
                    "reason": {"type": "string"},
                }, "required": ["cells", "label", "disposition", "reason"]},
            },
        }, "required": ["regions"]},
    }},
    {"type": "function", "function": {
        "name": ACTION_NOTE_TABLE,
        "description": (
            "Dein Gedächtnis: eine Notiz zur Tabelle festhalten — was sie "
            "ist, welche Rechenlogik Du erkennst, Hypothesen und Ergebnisse, "
            "Auffälligkeiten, was später (Querbezüge) zu prüfen wäre. Aus "
            "dem Inventar mit sheet=... auch als BEGRÜNDETER Verzicht für "
            "reine Text-/Anhangsblätter (statt sie zu öffnen). Behauptet der "
            "Text, eine Formel-ROLLE (signature_group, aus profile_table) sei "
            "'bestätigt' oder 'geprüft', gib deren group_ids zusätzlich in "
            "verified_groups an — akzeptiert wird NUR, was zuvor tatsächlich "
            "per calculate auf einer Zelle dieser Gruppe gelandet ist "
            "(target_group_id); eine describe_table-Beschriftung allein "
            "genügt NICHT als Nachweis, sonst wird abgelehnt "
            "(note_claim_unverified). Dasselbe gilt für den freien Text "
            "selbst: die Formulierung 'bestätigt für Zeile(n) <Nummern>' "
            "wird geprüft — steht dort eine Zeile ohne echten calculate-"
            "Treffer (target_cell) auf dieser Tabelle, wird abgelehnt "
            "(note_claim_unverified_row). verified_groups umgeht diese "
            "Prüfung NICHT, sie ist zusätzlich."),
        "parameters": {"type": "object", "properties": {
            "sheet": {"type": "string",
                      "description": "nur nötig, wenn keine Tabelle offen ist"},
            "text": {"type": "string"},
            "verified_groups": {
                "type": "array", "items": {"type": "string"},
                "description": ("optional: group_ids, für die dieser Text "
                                "eine Rechenlogik als bestätigt/geprüft "
                                "bezeichnet — nur per calculate bereits "
                                "getroffene Gruppen werden akzeptiert."),
            },
        }, "required": ["text"]},
    }},
    {"type": "function", "function": {
        "name": ACTION_RECORD_FINDING,
        "description": (
            "Einen DEFEKT der offenen Tabelle als formalen BEFUND festhalten. "
            "scope entscheidet die Wirkung: 'kalkulation' = der Defekt "
            "betrifft die geprüfte Rechenlogik oder das Ergebnis (fließt ins "
            "KALKULATIONSURTEIL ein — die Tabelle wird auffällig); 'blatt' = "
            "reale Beschädigung der Datei AUSSERHALB der Kalkulation "
            "(kaputte Überschriften, tote Bereiche, ungenutzte Varianten) — "
            "erscheint im Bericht als Mangel, ändert das Kalkulationsurteil "
            "NICHT. Geprüft wird die KALKULATION, nicht die Datei. PFLICHT: "
            "Ein Defekt nur in einer Notiz genügt nicht. Wird cells "
            "angegeben, MUSS zuvor trace_impact für (mindestens) eine "
            "dieser Zellen aufgerufen worden sein und dessen Ergebnis den "
            "scope stützen ('ja' für 'kalkulation', 'nein' für 'blatt') — "
            "sonst wird abgelehnt. Antwortete trace_impact 'unklar', ist "
            "weder scope zulässig: record_abstention verwenden. scope="
            "'kalkulation' für eine Zelle OHNE eigenen sichtbaren "
            "Fehlerwert braucht zusätzlich einen ECHTEN calculate()-"
            "Treffer (Übereinstimmung oder Abweichung) auf genau dieser "
            "Zelle — ein bloßer Werkzeugfehler (invalid_expression/"
            "cells_not_numeric) genügt nicht, sonst wird abgelehnt; erst "
            "Formel/Syntax korrigieren, bis calculate() wirklich rechnet. "
            "Behauptet die description eine ZIRKULÄRE Referenz (Zelle "
            "referenziert sich selbst), wird das GEGEN die tatsächliche "
            "Formel geprüft und bei Widerspruch abgelehnt — lies die "
            "Formel direkt per inspect_formulas, nicht die relative "
            "Signatur aus profile_table/describe_table (die zeigt die "
            "FORM eines Musters, keine absoluten Zellbezüge). Die Antwort "
            "enthält finding_id — merken, falls dieser Befund später als "
            "Irrtum erkannt und per retract_finding zurückgenommen werden "
            "muss. Hat DIESER LAUF bereits einen calculate()-TREFFER auf "
            "genau einer der genannten Zellen erzielt (matched=true), "
            "widerspricht scope='kalkulation' dieser eigenen Evidenz — wird "
            "ohne override_reason abgelehnt. PFLICHT bei scope="
            "'kalkulation', solange keine der genannten Zellen bereits "
            "selbst einen sichtbaren Fehlerwert trägt: impact_values muss "
            "mindestens EINEN Eintrag enthalten, der GENAU EINE der "
            "genannten cells korrigiert — 'diese Formel ist falsch' allein "
            "genügt nicht, der richtige Wert muss mit berechnet werden "
            "(nachgerechnet aus ECHTEN Nachbarzellen, nie geraten). Ohne "
            "das wird abgelehnt, außer impact_undeterminable_reason erklärt "
            "ehrlich, warum sich der korrekte Wert nicht bestimmen lässt."),
        "parameters": {"type": "object", "properties": {
            "description": {"type": "string"},
            "scope": {"type": "string", "enum": ["kalkulation", "blatt"]},
            "cells": {"type": "array", "items": {"type": "string"},
                      "description": "betroffene Zellen, z.B. [\"L12\",\"L13\"]"},
            "override_reason": {
                "type": "string",
                "description": ("PFLICHT nur, wenn dieser Lauf bereits einen "
                                "calculate()-Treffer (matched=true) auf einer "
                                "der genannten Zellen erzielt hat: erklärt, "
                                "warum der Befund trotz dieses eigenen "
                                "früheren Treffers weiter gilt."),
            },
            "impact_values": {
                "type": "array",
                "description": (
                    "optional: quantifiziert die WIRKUNG auf laut "
                    "trace_impact betroffene Zellen. Je Eintrag {cell, "
                    "corrected_expression} — corrected_expression aus ECHTEN "
                    "Nachbarzellen (z.B. der aus dem Label erwarteten "
                    "Formel), NIE aus einer Vermutung. Der korrigierte Wert "
                    "wird vom Werkzeug selbst berechnet (nie vom Modell "
                    "übernommen) und im Bericht neben dem aktuellen "
                    "(falschen) Wert gezeigt."),
                "items": {"type": "object", "properties": {
                    "cell": {"type": "string"},
                    "corrected_expression": {"type": "string"},
                }},
            },
            "impact_undeterminable_reason": {
                "type": "string",
                "description": (
                    "NUR wenn scope='kalkulation' UND KEINE der genannten "
                    "Zellen bereits selbst einen sichtbaren Fehlerwert "
                    "trägt: impact_values ist dann PFLICHT (mind. ein "
                    "Eintrag muss EINE der genannten cells korrigieren) — "
                    "dieses Feld ist der einzige Ausweg, wenn sich der "
                    "korrekte Wert ehrlich nicht bestimmen lässt (z.B. "
                    "echte Mehrdeutigkeit, keine echte Nachbarzelle liefert "
                    "die richtige Formel). Ersetzt impact_values NICHT, "
                    "wenn ein korrigierter Wert bestimmbar ist — nur wenn "
                    "er es nachweislich nicht ist."),
            },
        }, "required": ["description", "scope"]},
    }},
    {"type": "function", "function": {
        "name": ACTION_RETRACT_FINDING,
        "description": (
            "Einen FRÜHEREN eigenen record_finding-Befund zurücknehmen, "
            "wenn sich die ursprüngliche Einschätzung als Irrtum erweist "
            "(z.B. eine Formel falsch gelesen). KEIN Meinungswechsel allein "
            "genügt — die Rücknahme braucht denselben mechanischen Beleg, "
            "den record_finding selbst schon verlangt hätte: entweder "
            "widerlegt eine erneute Prüfung die ZIRKULÄRE-Referenz-Behauptung "
            "(die Formel referenziert sich nachweislich NICHT selbst), oder "
            "ein NEUER calculate()-Aufruf auf einer der zitierten Zellen "
            "trifft jetzt (matched). Ohne einen der beiden Belege wird "
            "abgelehnt (retraction_unverified) — der ursprüngliche Befund "
            "bleibt bestehen. Der ursprüngliche Befund wird NICHT gelöscht, "
            "nur als zurückgenommen markiert (samt Begründung und Beleg) und "
            "zählt ab sofort nicht mehr für das Kalkulationsurteil, bleibt "
            "aber im Bericht sichtbar."),
        "parameters": {"type": "object", "properties": {
            "finding_id": {"type": "integer",
                           "description": ("die id aus der Antwort des "
                                            "ursprünglichen record_finding-"
                                            "Aufrufs")},
            "reason": {"type": "string",
                       "description": "warum der Befund falsch war"},
        }, "required": ["finding_id", "reason"]},
    }},
    {"type": "function", "function": {
        "name": ACTION_TRACE_IMPACT,
        "description": (
            "WIRKUNGSPRÜFUNG für eine kaputte oder verdächtige Zelle: "
            "verfolgt deterministisch im Formelgraphen, ob ihr Wert "
            "tatsächlich in eines der genannten ERGEBNISSE einfließt. "
            "Antwort: 'ja' (mit Pfad — dann scope='kalkulation'), 'nein' "
            "(nachweislich ohne Wirkung — dann scope='blatt'), oder "
            "'unklar' (Graph unvollständig — dann NICHT als harmlos "
            "einstufen, sondern record_abstention). Nutze dies, BEVOR Du "
            "einen Defekt einordnest — rate die Wirkung nicht. AUCH ZUM "
            "PLANEN: statt cell kannst Du cells angeben (Bereich oder "
            "Spalten, z.B. 'AI:AK') und bekommst für JEDE Formelzelle "
            "darin die Antwort auf einen Schlag — so siehst Du vor der "
            "ersten Prüfung, welche Teile eines Blatts das Ergebnis "
            "überhaupt erreichen. Ist bereits ein Endergebnis per "
            "designate_result benannt, darf result_cells entfallen."),
        "parameters": {"type": "object", "properties": {
            "cell": {"type": "string",
                     "description": "die defekte Zelle, z.B. A2"},
            "cells": {"type": "string",
                      "description": ("statt cell: viele Zellen auf einmal, "
                                      "z.B. 'AI:AK' oder 'D6:D40' — "
                                      "Planungsabfrage")},
            "result_cells": {
                "type": "array", "items": {"type": "string"},
                "description": ("die ERGEBNISSE, auf die es ankommt — z.B. "
                                "der Gebührensatz. Qualifiziert, wenn auf "
                                "einem anderen Blatt: \"'GBK 2026'!D82\". "
                                "Entfällt, wenn schon designate_result "
                                "aufgerufen wurde.")},
        }, "required": []},
    }},
    {"type": "function", "function": {
        "name": ACTION_DESIGNATE_RESULT,
        "description": (
            "Nur in der Querbezugs-Phase: eine oder mehrere Zellen als "
            "ENDERGEBNIS der Kalkulation benennen (z.B. der Gebührensatz, "
            "oder mehrere Ergebnisse bei mehreren Nutzungsarten/Jahren). "
            "Legt fest, welche Formel-Rollen als GESICHERT gelten müssen, "
            "bevor finalize_report gelingt: für jede Rolle auf dem Weg zu "
            "einer benannten Zelle (rückwärts durch den Formelgraphen — "
            "genau wie trace_impact, nur umgekehrt) braucht es SOWOHL ein "
            "describe_table-Label ALS AUCH einen echten calculate()-Treffer "
            "auf einer Zelle dieser Rolle — Du benennst das ERGEBNIS "
            "(Interpretation), der Graph entscheidet, was tatsächlich auf "
            "dem Weg dorthin liegt (Fakt). Zellen qualifizieren, wenn nicht "
            "auf dem zuletzt offenen Blatt: \"'GBK 2026'!D82\". "
            "finalize_report verlangt mindestens einen Aufruf hiervon. "
            "ZWEISTUFIG (designate_result_confirm): der ERSTE Aufruf auf "
            "eine neue Zelle ist VORLÄUFIG; ein ZWEITER Aufruf auf "
            "GENAU DIESELBE Zelle bestätigt sie — und braucht dann "
            "ZUSÄTZLICH alternatives_considered (siehe unten), da diese "
            "zweite Runde die einzige Stelle ist, an der ein echter "
            "Vergleich stattfindet, bevor die Zelle endgültig als "
            "Endergebnis gilt. RÜCKNAHME (retract=true): eine bereits "
            "bestätigte Zelle als FALSCH benannt zurücknehmen — nur "
            "möglich, wenn superseded_by eine ANDERE, bereits bestätigte "
            "Endergebnis-Zelle nennt, die diese Rolle korrekt abdeckt "
            "(eine bloße Begründung ohne echten Ersatz genügt nicht). "
            "Ohne superseded_by wird die Rücknahme abgelehnt, nicht "
            "stillschweigend ignoriert."),
        "parameters": {"type": "object", "properties": {
            "cells": {"type": "array", "items": {"type": "string"},
                      "description": "die Endergebnis-Zelle(n), qualifiziert"},
            "reason": {"type": "string",
                       "description": "warum diese Zelle(n) das Endergebnis sind "
                                      "(oder, bei retract=true, warum die "
                                      "Zelle KEIN Endergebnis ist)"},
            "retract": {"type": "boolean",
                        "description": "true, um eine bereits designierte Zelle "
                                       "als falsch zurückzunehmen, statt eine "
                                       "neue zu benennen/bestätigen"},
            "superseded_by": {"type": "string",
                              "description": "NUR bei retract=true: eine "
                                             "ANDERE, bereits bestätigte "
                                             "Endergebnis-Zelle, die diese "
                                             "Rolle stattdessen korrekt "
                                             "abdeckt"},
            "alternatives_considered": {
                "type": "array",
                "description": (
                    "NUR beim BESTÄTIGENDEN (zweiten) Aufruf auf eine "
                    "bereits vorläufige Zelle nötig: welche ANDEREN "
                    "Zellen hast Du als mögliches Endergebnis erwogen und "
                    "warum nicht gewählt? Nutze find_cells "
                    "(label_pattern=..., ggf. terminal_only=true) VORHER, "
                    "um echte Kandidaten in der ganzen Arbeitsmappe zu "
                    "finden — nicht nur auf dem zuletzt offenen Blatt. "
                    "Das Tool prüft nur, dass die genannten Zellen "
                    "existieren, und spiegelt ihre echten Label/Werte "
                    "zurück; es bewertet NICHT, welche Zelle richtig ist "
                    "— das bleibt Deine Entscheidung."),
                "items": {"type": "object", "properties": {
                    "cell": {"type": "string"},
                    "reason": {"type": "string",
                              "description": "warum diese Alternative NICHT gewählt wurde"},
                }, "required": ["cell", "reason"]},
            },
        }, "required": ["cells", "reason"]},
    }},
    {"type": "function", "function": {
        "name": ACTION_CLOSE_TABLE,
        "description": ("Die offene Tabelle abschließen (erfordert mindestens "
                        "eine Notiz zu ihr). Ihre Prüfergebnisse sind danach "
                        "versiegelt. Wird verweigert, solange eine Zielzelle "
                        "abgewichen ist und nie zu einem Treffer aufgelöst "
                        "wurde: dann zuerst record_finding oder "
                        "record_abstention MIT dieser Zelle in cells "
                        "aufrufen (Regel 2). Wird auch verweigert, wenn mehr "
                        "als die Hälfte der Formel-Rollen des Blatts weder "
                        "beschrieben noch geprüft sind UND residue_reason "
                        "fehlt — dann entweder describe_table für die "
                        "auffälligsten Rollen aufrufen, oder residue_reason "
                        "kurz begründen (z.B. 'Wiederholung desselben "
                        "Musters, stichprobenhaft bestätigt' oder 'Blatt "
                        "ohne Querbezüge, nicht Teil des Endergebnisses')."),
        "parameters": {"type": "object", "properties": {
            "residue_reason": {
                "type": "string",
                "description": ("Nur nötig, wenn über die Hälfte der "
                                "Formel-Rollen dieses Blatts unbeschrieben "
                                "bleiben: kurz, warum das vertretbar ist. "
                                "Kein Deckmantel für 'keine Zeit mehr' — "
                                "eine ehrliche Begründung (Wiederholung, "
                                "kein Konsument, etc.) wird genauso "
                                "protokolliert wie ein Befund.")},
            "table_report": {
                "type": "array",
                "description": (
                    "DEIN eigener, fachlicher Bericht über die "
                    "Prüfungen DIESES Blatts, für den Kurzbericht "
                    "(summary.html) — schreib ihn wie ein Prüfer, der "
                    "einem Bürgermeister/Kämmerer ohne technisches "
                    "Vorwissen berichtet, nicht wie ein Excel-Protokoll. "
                    "Kein Zwang zur Vollständigkeit (nicht jeder "
                    "calculate()-Aufruf braucht einen Eintrag) — DEINE "
                    "Einschätzung, was fachlich wichtig genug ist. Sowohl "
                    "korrekte als auch fehlerhafte Ergebnisse gehören "
                    "hinein. note darf NIE eine Zelladresse, einen "
                    "Excel-Fehlercode oder den Namen eines Werkzeugs "
                    "enthalten — beschreibe stattdessen, WAS an der "
                    "Berechnung stimmt oder nicht stimmt, mit der echten "
                    "Zeilen-Bezeichnung. cells trägt die Adresse(n), "
                    "damit das Werkzeug deine Aussage gegen die "
                    "tatsächliche Berechnung prüft — die berichteten/"
                    "nachgerechneten Werte holt das Werkzeug sich selbst, "
                    "du musst sie nicht nennen."),
                "items": {"type": "object", "properties": {
                    "cells": {"type": "array",
                             "items": {"type": "string"}},
                    "status": {"type": "string",
                              "enum": ["correct", "wrong"]},
                    "note": {"type": "string"},
                }, "required": ["cells", "status", "note"]},
            },
        }, "required": []},
    }},
    {"type": "function", "function": {
        "name": ACTION_RECORD_ABSTENTION,
        "description": ("Ehrliche Enthaltung mit Begründung, wenn etwas "
                        "nicht prüfbar ist — z.B. wenn trace_impact 'unklar' "
                        "antwortet: DANN HIERHER, nicht record_finding mit "
                        "scope='blatt' (das behauptet nachweislich KEINE "
                        "Wirkung, was 'unklar' gerade nicht hergibt). sheet "
                        "und cells optional angeben, damit eine Enthaltung "
                        "genauso nachvollziehbar bleibt wie ein Befund — "
                        "eine Enthaltung ist ein Erfolg, kein Rückzug, und "
                        "verdient dieselbe Sorgfalt. Das einzige echte "
                        "Versagen wäre ein falsches 'korrekt'. WICHTIG: für "
                        "jede in cells genannte Zelle mit echtem Wert "
                        "(kein Fehler, keine Leerzelle) muss vorher "
                        "mindestens EIN calculate()-Versuch dazu "
                        "stattgefunden haben — egal mit welchem Ausgang "
                        "(Treffer, Abweichung, oder auch ein Werkzeugfehler "
                        "zählt als Versuch). 'Nicht prüfbar' ohne einen "
                        "einzigen Versuch wird abgelehnt."),
        "parameters": {"type": "object", "properties": {
            "reason": {"type": "string"},
            "sheet": {"type": "string",
                      "description": "optional: welches Blatt dies betrifft"},
            "cells": {"type": "array", "items": {"type": "string"},
                      "description": ("optional: die konkreten Zellen, auf "
                                      "die sich die Enthaltung bezieht, z.B. "
                                      "[\"H894\",\"I894\"] — für jede davon "
                                      "muss vorher ein calculate()-Versuch "
                                      "stattgefunden haben (siehe oben), "
                                      "sonst wird abgelehnt")},
            "group_ids": {"type": "array", "items": {"type": "string"},
                         "description": ("optional (braucht sheet): "
                                         "Formel-Rollen (group_ids aus "
                                         "describe_table/profile_table), auf "
                                         "die sich die Enthaltung bezieht, "
                                         "z.B. [\"g8\",\"g12\"] — direkter "
                                         "als cells, wenn Du bereits in "
                                         "Rollen denkst (z.B. bei "
                                         "unresolved_slice_group).")},
        }, "required": ["reason"]},
    }},
    {"type": "function", "function": {
        "name": ACTION_REQUEST_USER,
        "description": ("Eine Entscheidung, die dem Nutzer gehört, explizit "
                        "eskalieren. Beendet den Lauf mit offener Frage."),
        "parameters": {"type": "object", "properties": {
            "question": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"}},
        }, "required": ["question"]},
    }},
    {"type": "function", "function": {
        "name": ACTION_FINALIZE,
        "description": ("Lauf abschließen. Erst erlaubt, wenn JEDES Blatt "
                        "einen Ausgang hat (geprüft+geschlossen oder "
                        "begründet notiert) UND jede blattübergreifende "
                        "Zielzelle (Querbezugs-Phase) aufgelöst ist — "
                        "dieselbe Regel 2 wie bei close_table gilt auch "
                        "hier: eine abgewichene Querbezugs-Zelle allein in "
                        "der Urteilsbegründung als harmlos zu erklären "
                        "genügt nicht, sie braucht einen erneuten Treffer, "
                        "record_finding oder record_abstention MIT dieser "
                        "Zelle. DU gibst das Gesamturteil über "
                        "die KALKULATION ab (verdict + verdict_reason). Die "
                        "dokumentierten Fakten (Befunde, ungelöste "
                        "Abweichungen) bilden die UNTERGRENZE: Dein Urteil "
                        "kann strenger sein als die Faktenlage, nie milder."),
        "parameters": {"type": "object", "properties": {
            "verdict": {"type": "string",
                        "enum": ["correct", "suspicious", "incorrect",
                                 "unverifiable"]},
            "verdict_reason": {"type": "string",
                               "description": "Begründung des Urteils"},
            "assessment_note": {"type": "string"},
            "report_summary": {
                "type": "object",
                "description": (
                    "Dein kuratierter Kurzbericht für den Bürgermeister/"
                    "Kämmerer — was WIRKLICH gezeigt werden soll, in "
                    "Deiner eigenen Auswahl und Sprache, nicht eine "
                    "automatische Tabelle. WICHTIG (2026-08-15): dieser "
                    "Text landet auf der Seite, die der Bürgermeister/"
                    "Kämmerer tatsächlich liest — er kennt keine "
                    "Zelladressen. Für die Wichtige-Prüfungen-Tabellen "
                    "selbst siehe close_table's eigenes table_report — "
                    "headline hier ist NUR für das tatsächliche "
                    "Endergebnis, siehe dessen eigene Feldbeschreibung."),
                "properties": {
                    "headline": {
                        "type": "array",
                        "description": (
                            "NUR die tatsächlich erhobene(n) Gebühr(en) "
                            "dieser Arbeitsmappe — der Betrag, den die "
                            "Gemeinde am Ende von Bürgern verlangt (z.B. "
                            "Gebührensatz pro m³, monatliche Grundgebühr, "
                            "Bauwassergebühr). Mehrere Einträge sind "
                            "richtig, wenn die Mappe wirklich mehrere "
                            "eigenständige Gebühren berechnet (z.B. "
                            "Verbrauchsgebühr UND Grundgebühr) — aber "
                            "NIEMALS ein Zwischenergebnis eines Blatts "
                            "(Erlöse, Betriebsaufwand, Gesamtkosten, "
                            "Bemessungsgrundlage), NIEMALS ein Endbestand/"
                            "Restbuchwert eines Hilfsblatts, NIEMALS eine "
                            "Eingabe/Konstante, die INNERHALB einer "
                            "Berechnung verwendet wird (z.B. eine "
                            "Äquivalenzziffer). Ein konkreter, bereits "
                            "aufgetretener Fehler: 'Grundgebühr Äquivalenz-"
                            "ziffern' (die Koeffizienten C58:C65, reine "
                            "Rechen-Eingaben) wurde fälschlich hier "
                            "eingetragen, während die echte Grundgebühr "
                            "(die monatlichen Beträge je Zählerart, "
                            "z.B. E58:E69) gar nirgends im Kurzbericht "
                            "auftauchte — jenes Zwischenergebnis gehört ins "
                            "table_report des jeweiligen Blatts (siehe "
                            "close_table), die echte Gebühr hierher. Im "
                            "Zweifel: würde ein Bürger diesen Betrag auf "
                            "seinem Gebührenbescheid sehen? Nur dann gehört "
                            "er hierher. (Einträge werden zusätzlich zu "
                            "designated_results übernommen.)"),
                        "items": {"type": "object", "properties": {
                            "cells": {"type": "array",
                                      "items": {"type": "string"}},
                            "caption": {"type": "string"},
                            "note": {"type": "string"},
                        }, "required": ["cells", "caption"]},
                    },
                    "header": {
                        "type": "object",
                        "description": (
                            "Gemeinde-Name und/oder Kalkulationszeitraum "
                            "für die Kopfzeile des Kurzberichts, falls Du "
                            "sie beim Lesen der Blätter erkannt hast — Du "
                            "benennst den Wert UND die Zelle, die ihn "
                            "belegt (source_cell); das Tool prüft nur, "
                            "dass diese Zelle wirklich existiert, erfindet "
                            "aber keinen Wert. finalize_report VERLANGT "
                            "entweder dieses Feld (ein Wert genügt) oder "
                            "header_acknowledgment (siehe unten) — sonst "
                            "versucht der Bericht eine automatische, rein "
                            "strukturelle Suche, die NICHTS versteht: sie "
                            "kann eine Spaltenüberschrift oder eine "
                            "zufällig danebenstehende Zahl für die "
                            "Gemeinde halten. Beispiel eines echten "
                            "Fehlers dieser Suche: 'Gemeinde' wurde als "
                            "einem numerischen Wert (einer Kostenzeile "
                            "ohne Ortsbezug) und als 'HHJ' "
                            "(eine Spaltenabkürzung neben einer Zeile "
                            "'Stadt') ausgegeben. Nenne NUR, was Du "
                            "wirklich im Blatt gelesen hast."),
                        "properties": {
                            "municipality": {"type": "object", "properties": {
                                "value": {"type": "string"},
                                "source_cell": {"type": "string"},
                            }, "required": ["value", "source_cell"]},
                            "period": {"type": "object", "properties": {
                                "value": {"type": "string"},
                                "source_cell": {"type": "string"},
                            }, "required": ["value", "source_cell"]},
                        },
                    },
                    "calculation_chain": {
                        "type": "array",
                        "description": (
                            "Die EINE zusammenhängende Geschichte der "
                            "gesamten Gebührenkalkulation — nicht fünf "
                            "getrennte Blatt-Berichte, sondern EIN "
                            "Ursache-Wirkung-Pfad von einem gefundenen "
                            "Fehler bis zum tatsächlichen Endergebnis "
                            "(headline). Ein Eintrag je Schritt: von "
                            "welcher Zelle zu welcher NÄCHSTEN Zelle, und "
                            "was das dort bewirkt — in Fachsprache, nicht "
                            "Excel-Sprache. Beispiel: from_cell='GBK 2024!"
                            "E44', to_cell='GBK 2024!E48', explanation="
                            "'Übernimmt den Vorzeichenfehler unverändert'; "
                            "dann from_cell='GBK 2024!E48', to_cell='GBK "
                            "2024!E52', explanation='Macht daraus einen "
                            "rechnerisch negativen Gebührensatz'. to_cell "
                            "muss die formeltechnisch ECHTE, direkte "
                            "Folgezelle von from_cell sein (das Werkzeug "
                            "prüft das gegen den Formelgraphen) — kein "
                            "erfundener Zusammenhang. Nicht Pflicht, aber "
                            "wenn irgendeine Zelle bereits korrigiert "
                            "wurde (impact_values), sollte die Kette bis "
                            "zum benannten Endergebnis reichen, damit der "
                            "Bürgermeister/Kämmerer die VOLLSTÄNDIGE "
                            "Auswirkung sieht, nicht nur einzelne, "
                            "unverbundene Befunde."),
                        "items": {"type": "object", "properties": {
                            "from_cell": {"type": "string"},
                            "to_cell": {"type": "string"},
                            "explanation": {"type": "string"},
                        }, "required": ["from_cell", "to_cell", "explanation"]},
                    },
                    "cross_table_report": {
                        "type": "array",
                        "description": (
                            "Wie close_table's table_report, aber für "
                            "Prüfungen, die Du ERST in der "
                            "blattübergreifenden Phase angestellt hast — "
                            "nachdem das betroffene Blatt schon "
                            "geschlossen war, z.B. eine Zielzelle wie "
                            "'GBK 2024'!E52, die selbst das Endergebnis "
                            "ist und deren Vorzeichenfehler erst hier per "
                            "record_finding/calculate() aufgefallen ist. "
                            "Ohne diesen Eintrag landet so ein Befund NUR "
                            "im schmalen headline-Feld, nie in der "
                            "ausführlichen Wichtige-Prüfungen-Tabelle mit "
                            "berichtetem/nachgerechnetem Wert — genau "
                            "diese Lücke schließt dieses Feld. Gleiche "
                            "Regeln wie table_report: cells, status "
                            "('correct'/'wrong'), note (Fachsprache, keine "
                            "Zelladresse/Formel darin); das Werkzeug holt "
                            "sich die echten Werte selbst und prüft gegen "
                            "einen bereits gelandeten calculate()-Treffer "
                            "oder einen aktiven Befund — nicht Pflicht, "
                            "aber der einzige Weg, eine Querbezugs-Prüfung "
                            "so ausführlich darzustellen wie eine normale."),
                        "items": {"type": "object", "properties": {
                            "cells": {"type": "array",
                                     "items": {"type": "string"}},
                            "status": {"type": "string",
                                      "enum": ["correct", "wrong"]},
                            "note": {"type": "string"},
                        }, "required": ["cells", "status", "note"]},
                    },
                    "sheet_groups": {
                        "type": "array",
                        "description": (
                            "Welche Blätter fachlich ZUSAMMENGEHÖREN und "
                            "im Kurzbericht EINE gemeinsame 'Wichtige "
                            "Prüfungen'-Tabelle bekommen sollen, statt "
                            "einer je Blatt — z.B. dieselbe Berechnung "
                            "über mehrere Kalkulationsjahre oder "
                            "Varianten ('kk_1'/'kk_2'/'kk_3', die drei "
                            "Jahre einer Wasserversorgung). Ein Blatt, "
                            "das Du keiner Gruppe zuordnest, bekommt "
                            "automatisch seine eigene Tabelle — keine "
                            "Pflicht, jedes Blatt einzuordnen, nur eine "
                            "Hilfe für die Lesbarkeit bei Arbeitsmappen "
                            "mit vielen ähnlichen Blättern."),
                        "items": {"type": "object", "properties": {
                            "sheets": {"type": "array",
                                      "items": {"type": "string"}},
                            "label": {"type": "string"},
                        }, "required": ["sheets", "label"]},
                    },
                },
            },
            "header_acknowledgment": {
                "type": "string",
                "description": (
                    "Nur nötig, falls finalize_report mit header_missing "
                    "ablehnt: EIN Satz, warum weder Gemeinde-Name noch "
                    "Kalkulationszeitraum im Blatt zu finden waren. Wie "
                    "output_acknowledgment: irgendein ehrlicher Satz "
                    "genügt."),
            },
        }, "required": ["verdict", "verdict_reason"]},
    }},
    {"type": "function", "function": {
        "name": ACTION_REOPEN_TABLE,
        "description": ("NUR in der unabhängigen Zweitprüfung verfügbar: "
                        "ein bereits geschlossenes Blatt erneut öffnen, "
                        "weil die Gesamtschau der Arbeitsmappe Zweifel an "
                        "seinem Ergebnis weckt. Jedes Blatt lässt sich nur "
                        "EIN einziges Mal wiedereröffnen — Begründung ist "
                        "Pflicht. Ein nur notiertes (nie geöffnetes) Blatt "
                        "braucht dies nicht, open_table funktioniert dort "
                        "direkt."),
        "parameters": {"type": "object", "properties": {
            "sheet": {"type": "string"},
            "reason": {"type": "string",
                      "description": "Warum dieses Blatt erneut geprüft wird"},
        }, "required": ["sheet", "reason"]},
    }},
]


def _build_action_schemas(plan_driven_coverage=False):
    """The tool schemas actually sent to the model this conversation."""
    return ACTION_SCHEMAS if plan_driven_coverage else [
        s for s in ACTION_SCHEMAS if s["function"]["name"] != ACTION_PLAN_TABLE]




_MAX_MALFORMED_TOOLCALL_RETRIES = 2


# Policy and transport.
class MistralPolicy:
    """The live policy: one Mistral tool-calling conversation per run."""

    _PRUNABLE_ACTIONS = frozenset(
        {"open_table", "profile_table", "inspect_formulas",
         "find_cells", "consumers_of", "plan_table"})
    _COMPACTED_CONTENT = '{"note": "gekuerzt: Tabelle geschlossen, Details in note_table"}'

    def __init__(self, model="mistral-medium-2604", anonymizer=None,
                 reasoning_effort="none", use_ontology_roles=True,
                 use_review_prompt=False, plan_driven_coverage=False,
                 materiality_hint=False, unprovable_material_hint=False,
                 designate_result_confirm=False, temperature=0.0):
        self.model = model
        self.anonymizer = anonymizer
        self.reasoning_effort = reasoning_effort
        self.temperature = temperature
        self.action_schemas = _build_action_schemas(plan_driven_coverage)
        self.use_ontology_roles = use_ontology_roles
        self.use_review_prompt = use_review_prompt
        self.plan_driven_coverage = plan_driven_coverage
        self.materiality_hint = materiality_hint
        self.unprovable_material_hint = unprovable_material_hint
        self.designate_result_confirm = designate_result_confirm
        self.messages = None
        self.goal_prompt = None
        self.usage = {}
        self.outbound_payloads = []       # redacted copies, for leak auditing
        self.round_usage = []             # per-round usage deltas, for logging
        self.truncated_rounds = 0         # max_tokens cut-offs (see _post)
        self.malformed_toolcall_retries = 0


    def _post(self):
        payload = llm_client.build_payload(
            self.model, self.messages, self.action_schemas, self.goal_prompt,
            reasoning_effort=self.reasoning_effort, temperature=self.temperature)
        if self.anonymizer:
            payload = self.anonymizer.redact_obj(payload)
        self.outbound_payloads.append(payload)   # logged once — identical
        round_usage = {}
        response = None
        message = None
        for attempt in range(_MAX_MALFORMED_TOOLCALL_RETRIES):
            response = llm_client.post_with_retry(payload).json()
            llm_client.tally_usage(self.usage, response)
            llm_client.tally_usage(round_usage, response)
            message = response["choices"][0]["message"]
            if not llm_client.has_malformed_tool_call(message, ALL_ACTIONS):
                break
            self.malformed_toolcall_retries += 1
        if llm_client.was_truncated(response):
            round_usage["truncated"] = True
            self.truncated_rounds += 1
            print("WARNING: Antwort bei max_tokens=%d abgeschnitten "
                  "(finish_reason=length) — diese Runde enthält vermutlich "
                  "keinen Tool-Call und geht verloren."
                  % payload.get("max_tokens", -1))
        self.round_usage.append(round_usage)
        return message

    def _prunable_sheets(self, state_snapshot):
        """Return sheets whose detailed tool history can be compacted safely."""
        snapshot = state_snapshot or {}
        tables = snapshot.get("tables") or {}
        batch_scope = snapshot.get("batch_scope")
        open_table = snapshot.get("open_table")
        prunable = {name for name, status in tables.items()
                   if isinstance(status, str) and status.startswith("closed")}
        if batch_scope is not None:
            scope = set(batch_scope)
            prunable |= {name for name in tables
                        if name not in scope and name != open_table}
        return prunable

    def _compact_closed_tables(self, state_snapshot, boundary=None):
        """Shrink now-superseded orientation/formula-dump tool results for sheets this conversation can no longer usefully act on."""
        prunable = self._prunable_sheets(state_snapshot)
        if not prunable:
            return
        messages = self.messages if boundary is None else self.messages[:boundary]
        for message in messages:
            if message.get("role") != "tool":
                continue
            if message.get("name") not in self._PRUNABLE_ACTIONS:
                continue
            content = message.get("content")
            if content == self._COMPACTED_CONTENT:
                continue
            try:
                body = json.loads(content)
            except (TypeError, ValueError):
                continue
            sheet = (body.get("result") or {}).get("sheet")
            if sheet in prunable:
                message["content"] = self._COMPACTED_CONTENT

    def _prune_stale_run_state(self):
        """Keep only the NEWEST run_state blob in the transcript; strip it from every older tool message."""
        newest_seen = False
        for message in reversed(self.messages):
            if message.get("role") != "tool":
                continue
            content = message.get("content")
            try:
                body = json.loads(content)
            except (TypeError, ValueError):
                continue
            if not isinstance(body, dict) or "run_state" not in body:
                continue
            if not newest_seen:
                newest_seen = True      # the live one — leave it alone
                continue
            body.pop("run_state", None)
            message["content"] = llm_client.dump_result(body)

    _COMPACTED_PROSE = '{"note": "gekuerzt: verworfener Zug ohne Tool-Call"}'

    def _compact_dead_assistant_turns(self):
        """Compact rejected assistant turns that contained no tool calls."""
        last_live = -1
        for index, message in enumerate(self.messages):
            if message.get("role") == "assistant" and message.get("tool_calls"):
                last_live = index
        for index, message in enumerate(self.messages):
            if index >= last_live:
                break
            if message.get("role") != "assistant" or message.get("tool_calls"):
                continue
            if message.get("content") == self._COMPACTED_PROSE:
                continue
            following = self.messages[index + 1] if index + 1 < len(self.messages) else {}
            if (following.get("role") == "user"
                    and "no_tool_call_received" in (following.get("content") or "")):
                message["content"] = self._COMPACTED_PROSE

    def propose(self, observation):
        if self.messages is None:
            initial = {"task": observation.get("task"),
                       "run_state": observation.get("state"),
                       "carried_forward_briefing": observation.get(
                           "carried_forward_briefing")}
            if self.use_review_prompt:
                base_prompt = REVIEW_PROMPT
                initial["review_priority"] = observation.get("review_priority")
            else:
                base_prompt = GOAL_PROMPT
                if self.use_ontology_roles:
                    base_prompt = base_prompt.replace(
                        "AUFTRAG UND START-STATE:",
                        SEMANTIC_ROLES_BLOCK + "\n\nAUFTRAG UND START-STATE:", 1)
                if self.plan_driven_coverage:
                    base_prompt = base_prompt.replace(
                        "AUFTRAG UND START-STATE:",
                        TABLE_ROLES_BLOCK + "\n\nAUFTRAG UND START-STATE:", 1)
                if self.materiality_hint:
                    base_prompt = base_prompt.replace(
                        "AUFTRAG UND START-STATE:",
                        MATERIALITY_HINT_BLOCK + "\n\nAUFTRAG UND START-STATE:", 1)
                if self.unprovable_material_hint:
                    base_prompt = base_prompt.replace(
                        "AUFTRAG UND START-STATE:",
                        UNPROVABLE_MATERIAL_HINT_BLOCK
                        + "\n\nAUFTRAG UND START-STATE:", 1)
                if self.designate_result_confirm:
                    base_prompt = base_prompt.replace(
                        "AUFTRAG UND START-STATE:",
                        DESIGNATE_RESULT_CONFIRM_BLOCK
                        + "\n\nAUFTRAG UND START-STATE:", 1)
                base_prompt = base_prompt.replace(
                    "AUFTRAG UND START-STATE:",
                    ERROR_TYPES_BLOCK + "\n\nAUFTRAG UND START-STATE:", 1)
            self.goal_prompt = base_prompt % json.dumps(
                initial, ensure_ascii=False, indent=1)
            self.messages = [{"role": "user", "content": self.goal_prompt}]
        else:
            prior_len = len(self.messages)
            results = observation.get("results") or []
            for index, item in enumerate(results):
                body = {"result": item["result"]}
                if index == len(results) - 1:      # ground once per round
                    body["run_state"] = observation.get("state")
                self.messages.append({
                    "role": "tool",
                    "tool_call_id": item["id"],
                    "name": item["name"],
                    "content": llm_client.dump_result(body),
                })
            if not results:                        # protocol anchor round
                self.messages.append({"role": "user", "content": llm_client.dump_result({
                    "error": "no_tool_call_received",
                    "instruction": ("Führe mindestens eine der erlaubten "
                                    "Aktionen als Tool-Call aus (mehrere "
                                    "unabhängige Prüf-Aktionen dürfen in "
                                    "derselben Runde stehen — Regel 10)."),
                    "run_state": observation.get("state"),
                })})
            self._compact_closed_tables(observation.get("state"), prior_len)
            self._prune_stale_run_state()
            self._compact_dead_assistant_turns()
        message = self._post()
        reasoning = llm_client.extract_reasoning(message)
        if not reasoning.strip():
            reasoning = (llm_client.content_text(message.get("content")) or "").strip()
        history_message = message
        content = history_message.get("content")
        has_content = isinstance(content, str) and content.strip() != ""
        has_tool_calls = bool(history_message.get("tool_calls"))
        if not has_content and not has_tool_calls:
            if history_message is message:
                history_message = dict(message)
            history_message["content"] = self._COMPACTED_PROSE
        self.messages.append(history_message)
        actions = []
        for call_id, name, raw_args in llm_client.parse_tool_calls(message):
            if self.anonymizer:
                raw_args = (self.anonymizer.restore_obj(raw_args)
                            if isinstance(raw_args, dict)
                            else self.anonymizer.restore(raw_args))
            action = {"id": call_id, "name": name}
            try:
                args = raw_args if isinstance(raw_args, dict) else json.loads(raw_args)
                if isinstance(args, dict):
                    action["args"] = args
                else:
                    action["args_error"] = "arguments_not_object"
            except (TypeError, ValueError):
                action["args_error"] = "invalid_arguments_json"
            actions.append(action)
        return actions, reasoning


# Executor and bounded run loop.
class Orchestrator:
    def __init__(self, request, policy, max_actions=220, max_rounds=None,
                 progress=False, quiet=False, state=None,
                 context_token_budget=220000):
        self.progress = progress                # per-action stdout line (CLI)
        self.quiet = quiet                       # per-sheet summary instead
        if request.get("only_sheets") and request.get("batch_scope") is not None:
            raise ValueError("only_sheets and batch_scope are mutually "
                             "exclusive — a batched run must not also narrow "
                             "coverage via only_sheets.")
        if (request.get("materiality_hint")
                and not request.get("plan_driven_coverage")):
            raise ValueError("materiality_hint requires "
                             "plan_driven_coverage.")
        if state is not None:
            self.state = state
            self.state.request = dict(request)
        else:
            self.state = RunState(request=dict(request), max_actions=max_actions)
        self.tools = TableWalkTools(self.state.request)
        self.policy = policy
        self.max_rounds = (max_rounds if max_rounds is not None
                           else self.state.max_actions + 10)
        self.assessment_note = None
        self.agent_verdict = None
        self.agent_verdict_reason = None
        self.computed_verdict = None
        self.report_summary = None
        self.output_acknowledgment = None
        self.highlighted_checks_acknowledgment = None
        self.header_acknowledgment = None
        self.forced = False
        self.trajectory = []
        self.run_started_at = None
        self.run_duration_seconds = None
        self._hypothesis_counts = {}      # target_cell -> attempts, current open sheet only
        self.context_token_budget = context_token_budget
        self.pause_reason = None


    def _reject(self, error, **extra):
        result = {"ok": False, "error": error}
        result.update(extra)
        return result

    @staticmethod
    def _formula_target_key(target, default_sheet=None):
        text = str(target or "").strip().replace("$", "")
        if "!" in text:
            sheet, _, cell = text.rpartition("!")
            return sheet.strip().strip("'").upper(), cell.strip().upper()
        if default_sheet and text:
            return str(default_sheet).strip().upper(), text.upper()
        return None

    @classmethod
    def _formula_was_seen(cls, state, target, default_sheet=None,
                          seen_snapshot=None):
        key = cls._formula_target_key(target, default_sheet)
        if key is None:
            return None
        sheet, cell = key
        if seen_snapshot is not None:
            if sheet not in seen_snapshot:
                return None
            return cell in seen_snapshot[sheet]
        record = next((value for name, value in state.tables.items()
                       if str(name).strip().upper() == sheet), None)
        if record is None:
            return None
        seen = {str(value).replace("$", "").upper()
                for value in record.get("formula_cells_seen", [])}
        return cell in seen

    # "E58 = =E56-E23": how plan_table's flow examples show a cell's formula.
    _FORMULA_EXAMPLE_RE = re.compile(
        r"^\s*((?:'[^']+'|[^\s=!']+)!)?\$?([A-Z]{1,3})\$?(\d+)\s*=\s*=")

    @classmethod
    def _mark_formula_seen(cls, state, target, default_sheet):
        key = cls._formula_target_key(target, default_sheet)
        if key is None:
            return
        sheet, cell = key
        name = next((existing for existing in state.sheet_names
                     if str(existing).strip().upper() == sheet), None)
        if name is None:
            return
        seen = state.table(name).setdefault("formula_cells_seen", [])
        if cell not in {str(value).replace("$", "").upper() for value in seen}:
            seen.append(cell)

    @classmethod
    def _remember_visible_formulas(cls, state, result, default_sheet=None):
        """Remember exact formula text returned to the agent, by cell.

        Walks the whole tool result: formula text can reach the agent through
        any tool (formula listings, calculate's target_formula, plan_table's
        flow contradictions and their examples), not only inspect_formulas."""
        def walk(node, sheet):
            if isinstance(node, dict):
                sheet = node.get("sheet") or sheet
                if node.get("formula") and node.get("cell"):
                    cls._mark_formula_seen(state, node["cell"], sheet)
                if node.get("target_formula"):
                    cls._mark_formula_seen(
                        state, node.get("target_cell") or node.get("target"),
                        sheet)
                for value in node.values():
                    walk(value, sheet)
            elif isinstance(node, (list, tuple)):
                for value in node:
                    walk(value, sheet)
            elif isinstance(node, str):
                match = cls._FORMULA_EXAMPLE_RE.match(node)
                if match:
                    cls._mark_formula_seen(
                        state, (match.group(1) or "") + match.group(2)
                        + match.group(3), sheet)

        if isinstance(result, dict):
            walk(result, default_sheet)

    def _batch_scope_reject(self, sheet):
        """None unless `sheet` is out of this batch's scope."""
        batch_scope = self.state.request.get("batch_scope")
        if (batch_scope is not None and sheet not in batch_scope
                and not self.state.tables.get(sheet, {}).get("closed")):
            return self._reject(
                "sheet_out_of_batch_scope", batch_scope=list(batch_scope),
                message=("Dieses Blatt gehört zu einem späteren, eigenen "
                         "Durchlauf und kann jetzt nicht geöffnet werden."))
        return None

    def _grade_table_close(self, sheet, record, residue_reason=""):
        """Apply all evidence, correction, anomaly, and C1–C5 close-table gates."""
        state = self.state
        if not record["notes"]:
            return self._reject(
                "note_required",
                message=("Vor close_table eine Notiz festhalten: was die "
                         "Tabelle ist, geprüfte Logik, Ergebnis."))
        def _normalize(address):
            return address.strip().rpartition("!")[2].upper()
        unresolved = unresolved_targets(record)
        if unresolved:
            cited = {_normalize(cell) for finding in record["findings"]
                     for cell in finding.get("cells") or []}
            cited |= {_normalize(cell) for abstention in state.abstentions
                     if abstention.get("sheet") == sheet
                     for cell in abstention.get("cells") or []}
            still_open = sorted(t for t in unresolved
                                if _normalize(t) not in cited)
            if still_open:
                count = state.close_table_unresolved_rejection_history.get(
                    sheet, 0) + 1
                state.close_table_unresolved_rejection_history[sheet] = count
                result = self._reject(
                    "unresolved_target_needs_resolution",
                    cells=still_open,
                    message=("Diese Zielzelle(n) sind abgewichen und "
                             "wurden nie aufgelöst: %s. Eine Notiz allein "
                             "genügt nicht — die Abweichung muss "
                             "inhaltlich geklärt sein, bevor dieses Blatt "
                             "geschlossen werden kann." % ", ".join(still_open)))
                if count > 1:
                    result["repeat_rejection_note"] = (
                        "Das ist bereits der %d. Versuch, '%s' mit "
                        "denselben ungeklärten Zellen zu schließen: %s. "
                        "Eine weitere Notiz oder ein erneuter close_table-"
                        "Versuch ohne echte Klärung ändert daran nichts. "
                        "Für jede dieser Zellen: entweder calculate() mit "
                        "einer NEUEN, noch nicht getesteten Hypothese "
                        "erneut versuchen, oder — falls die Zelle nicht "
                        "sinnvoll prüfbar ist (z. B. eine reine Eingabe "
                        "ohne Herleitung im Blatt) — record_abstention"
                        "(sheet='%s', cells=[...]) mit genau dieser Zelle "
                        "aufrufen." % (count, sheet, ", ".join(still_open),
                                       sheet))
                return result
        uncovered_here = self._uncovered_correction_consumers(only_sheet=sheet)
        if uncovered_here:
            named = sorted(uncovered_here)[:20]
            detail = "; ".join(
                "%s (hängt von %s ab)" % (
                    cell, ", ".join(uncovered_here[cell][:3]))
                for cell in named)
            return self._reject(
                "uncorrected_consumer_needs_recheck",
                cells=named,
                message=(
                    "Diese Zelle(n) auf diesem Blatt lesen eine bereits "
                    "als falsch nachgewiesene und korrigierte Zelle, "
                    "wurden aber NIE gegen den korrigierten Wert neu "
                    "geprüft: %s. Ein früherer Treffer aus der Zeit VOR "
                    "der Korrektur zählt nicht — ruf calculate() erneut "
                    "für diese Zelle(n) auf (der korrigierte Wert wird "
                    "automatisch als Eingabe verwendet) und trage das "
                    "Ergebnis ehrlich in table_report ein, bevor dieses "
                    "Blatt geschlossen wird." % detail))
        reading = (record.get("plan") or {}).get("reading") or {}
        if reading:
            cited = state.cited_cells_for_sheet(sheet)
            undisposed = []
            for unit_id, entry in reading.items():
                if not entry.get("self_provable") or not entry.get(
                        "kind_of_problem"):
                    continue
                cells = [str(c).strip().upper()
                         for c in (entry.get("cells") or [])]
                if not cells or any(c in cited for c in cells):
                    continue
                undisposed.append({
                    "unit": unit_id, "cells": entry.get("cells"),
                    "kind_of_problem": entry.get("kind_of_problem"),
                    "detail": entry.get("detail")})
            if undisposed:
                flat_cells = sorted({c for e in undisposed
                                     for c in (e.get("cells") or [])})
                return self._reject(
                    "self_provable_contradiction_undisposed",
                    entries=undisposed[:6],
                    message=(
                        "%d nachweisbare(r) Widerspruch/Widersprüche "
                        "zwischen Beschriftung und Formel wurden nie per "
                        "record_finding oder record_abstention "
                        "festgehalten (betroffene Zellen: %s). Das ist "
                        "AUF DIESEM BLATT nachweisbar — keine Enthaltung "
                        "mit Verweis auf ein anderes Blatt nötig. Eine "
                        "reine note_table-Erwähnung genügt nicht; halte "
                        "jede genannte Zelle per record_finding oder "
                        "record_abstention fest, bevor dieses Blatt "
                        "geschlossen werden kann." % (
                            len(undisposed), ", ".join(flat_cells)[:200])))
        if self.state.request.get("anomaly_sweep_gate", True):
            cited = state.cited_cells_for_sheet(sheet)
            open_hits = [hit for hit in self.tools.anomaly_sweep(sheet)
                         if hit.get("gate_tier") == "high"
                         and str(hit["cell"]).strip().upper() not in cited]
            if open_hits:
                named = [h["cell"] for h in open_hits]
                return self._reject(
                    "structural_anomaly_undisposed",
                    entries=[{"cell": h["cell"], "signals": h["signals"],
                              "reasons": [error_types.label_de(s)
                                          for s in h["signals"]]}
                             for h in open_hits[:6]],
                    entries_count=len(open_hits),
                    message=(
                        "%d Zelle(n) dieses Blatts sind der strukturellen "
                        "Prüfung als auffällig aufgefallen und wurden nie "
                        "per record_finding oder record_abstention "
                        "eingeordnet: %s. Das sind die hochpräzisen "
                        "Signale (eingetippte Zahl mitten in einer "
                        "Formelspalte, Summenbereich der eine gefüllte "
                        "Zelle überspringt, Formel-Einzelfall auf einem "
                        "betragsmäßig großen Wert) — jedes davon ist AUF "
                        "DIESEM BLATT prüfbar. Rechne die Zelle per "
                        "calculate nach und halte das Ergebnis fest; wenn "
                        "sie nachweislich in Ordnung ist, genügt eine "
                        "record_abstention mit genau dieser Begründung."
                        % (len(open_hits), ", ".join(named)[:240])))
        if state.request.get("plan_driven_coverage"):
            declared_plain = self._declared_plain_outputs(
                sheet, (record.get("plan") or {}).get("outputs") or [])
            gated = (self.tools.gated_formula_cells(sheet)
                    | declared_plain)
            if gated:
                plan = record.get("plan") or {}
                if not (plan.get("regions") or []):
                    return self._reject(
                        "plan_required",
                        gated_cells=len(gated),
                        message=(
                            "Bevor dieses Blatt geschlossen wird: sag mit "
                            "plan_table, WAS diese Tabelle ist (archetype, "
                            "purpose), wie sie sich herleitet (flow) und "
                            "wie Du sie aufteilst (regions mit verify/"
                            "sample/exempt und Begründung). %d Formelzellen "
                            "warten auf eine Einordnung." % len(gated)))
                buckets = self._plan_buckets(sheet, record)
                unclaimed = sorted(gated - (buckets["verify"]
                                            | buckets["sample"]
                                            | buckets["exempt"]))
                if unclaimed:
                    groups = sorted({g for g in (
                        self.tools._group_of(sheet, a)
                        for a in unclaimed) if g})
                    return self._reject(
                        "plan_incomplete",
                        uncovered_count=len(unclaimed),
                        uncovered_sample=unclaimed[:20],
                        groups=groups[:12],
                        message=(
                            "%d Formelzellen gehören zu keiner Region "
                            "Deines Plans (z.B. %s%s). Jede Formelzelle "
                            "braucht eine Einordnung — verify, sample oder "
                            "exempt — nicht unbedingt eine Prüfung."
                            % (len(unclaimed), ", ".join(unclaimed[:12]),
                               (" — Formel-Rollen %s" % ", ".join(groups[:8]))
                               if groups else "")))
                gaps = self._sample_gaps(sheet, record)
                if gaps:
                    return self._reject(
                        "sample_not_representative",
                        missing=gaps[:12], missing_count=len(gaps),
                        message=(
                            "Deine sample-Regionen sind noch nicht "
                            "repräsentativ: %d Kombination(en) aus "
                            "Formel-Rolle und Varianten-Block haben noch "
                            "keinen einzigen calculate()-Treffer (z.B. %s). "
                            "Je Rolle UND je Block genügt EIN Exemplar — "
                            "aber keines darf ganz fehlen, sonst bliebe "
                            "eine abweichende Variante unentdeckt."
                            % (len(gaps), ", ".join(
                                "%s in %s" % (g["example"],
                                              g["block"] or "Haupttabelle")
                                for g in gaps[:6]))))
                exempt_state = None
                if buckets["exempt"]:
                    proven, basis, provisional, on_path = \
                        self._plan_exemption_evidence(
                            sheet, buckets["exempt"], record)
                    if on_path:
                        return self._reject(
                            "exempt_cell_on_result_path",
                            cells=on_path[:12], count=len(on_path),
                            message=(
                                "Diese Zellen hast Du als 'gehört nicht zur "
                                "Herleitung' eingestuft, sie liegen aber "
                                "nachweislich auf dem Weg zum benannten "
                                "Endergebnis: %s. Sie gehören geprüft "
                                "(verify/sample), nicht ausgenommen."
                                % ", ".join(on_path[:12])))
                    unproven = sorted(set(buckets["exempt"]) - proven)
                    if unproven:
                        archetype = (record.get("plan") or {}).get("archetype")
                        has_prior_check = any(
                            not d.get("exploratory")
                            for d in record.get("disposals", []))
                        if (archetype in self._RESULT_BEARING_ARCHETYPES
                                and not has_prior_check):
                            return self._reject(
                                "exempt_unprovable",
                                cells=unproven[:12], count=len(unproven),
                                message=(
                                    "Für %d als exempt eingestufte Zellen "
                                    "(z.B. %s) lässt sich das nicht "
                                    "belegen: 'kein anderes Blatt liest "
                                    "dieses Blatt' allein reicht bei einem "
                                    "Blatt vom Typ '%s' nicht — genau das "
                                    "ist bei einem eigenständigen "
                                    "Endergebnis erwartet, nicht Beweis "
                                    "für Irrelevanz. Prüfe mindestens EINE "
                                    "echte Zelle dieses Blatts mit "
                                    "calculate(), bevor Du den Rest als "
                                    "exempt einstufst — danach greift der "
                                    "Nachweis wieder."
                                    % (len(unproven), ", ".join(unproven[:10]),
                                       archetype)))
                        return self._reject(
                            "exempt_unprovable",
                            cells=unproven[:12], count=len(unproven),
                            message=(
                                "Für %d als exempt eingestufte Zellen (z.B. "
                                "%s) lässt sich das nicht belegen: sie sind "
                                "weder strukturell (sequence_index), noch "
                                "ausserhalb eines benannten Endergebnis-"
                                "Slice, noch liegt dieses Blatt ausserhalb "
                                "jeder Leserichtung. Benenne mit "
                                "designate_result das Endergebnis — dann "
                                "entscheidet der Graph — oder stufe die "
                                "Region auf verify/sample um — oder rufe "
                                "record_abstention für die betroffene(n) "
                                "Zelle(n) auf, falls bereits ein "
                                "calculate()-Versuch darauf lief (auch ein "
                                "abgelehnter zählt). Eine Behauptung allein "
                                "genügt hier nicht."
                                % (len(unproven), ", ".join(unproven[:10]))))
                    exempt_state = {
                        "cells": sorted(buckets["exempt"]),
                        "basis": basis, "provisional": provisional,
                    }
                checked = {d["target_cell"]
                           for d in record.get("disposals", [])
                           if not d.get("exploratory")}
                cited = self._cited_groups_for_sheet(sheet)
                open_verify = sorted(
                    a for a in buckets["verify"]
                    if a not in checked
                    and self.tools._group_of(sheet, a) not in cited)
                if open_verify:
                    return self._reject(
                        "verify_region_uncovered",
                        uncovered_count=len(open_verify),
                        uncovered_sample=open_verify[:20],
                        message=(
                            "%d Zellen in Regionen, die Du selbst mit "
                            "disposition='verify' belegt hast, haben noch "
                            "keinen calculate()-Treffer und sind auch "
                            "nicht begründet abgesichert (z.B. %s)."
                            % (len(open_verify),
                               ", ".join(open_verify[:15]))))
                if exempt_state is not None:
                    record["plan_exempt"] = exempt_state
        role_coverage = self._role_coverage(sheet, record)
        # Without a plan, role coverage is the closure gate the prompt and the
        # close_table schema describe. Under plan_driven_coverage the plan
        # gates above already account for every formula cell, so the role
        # summary stays informative only.
        if (role_coverage and role_coverage["groups_total"]
                and not state.request.get("plan_driven_coverage")):
            residue_ratio = (role_coverage["residue_count"] /
                             role_coverage["groups_total"])
            if residue_ratio > 0.5 and not residue_reason.strip():
                return self._reject(
                    "residue_not_acknowledged",
                    residue=role_coverage["residue_count"],
                    groups_total=role_coverage["groups_total"],
                    message=(
                        "Über die Hälfte der Formel-Rollen dieses "
                        "Blatts (%d von %d) sind weder beschrieben noch "
                        "geprüft. close_table braucht entweder mehr "
                        "Abdeckung oder residue_reason (kurz begründen, "
                        "z.B. Wiederholung desselben Musters oder kein "
                        "Konsument dieses Blatts)."
                        % (role_coverage["residue_count"],
                           role_coverage["groups_total"])))
            # Full describe_table coverage drives residue_count to zero, so
            # also require at least one real calculate() hit on the sheet.
            if (role_coverage["checked_residue_count"]
                    == role_coverage["groups_total"]
                    and not residue_reason.strip()):
                return self._reject(
                    "residue_not_acknowledged",
                    residue=role_coverage["residue_count"],
                    checked_residue=role_coverage["checked_residue_count"],
                    groups_total=role_coverage["groups_total"],
                    message=(
                        "Alle Formel-Rollen dieses Blatts sind zwar "
                        "beschrieben (describe_table), aber KEINE "
                        "einzige wurde durch einen echten "
                        "calculate()-Treffer geprüft (%d von %d). "
                        "close_table braucht mindestens einen echten "
                        "Treffer oder residue_reason (kurz begründen, "
                        "z.B. kein Konsument dieses Blatts)."
                        % (role_coverage["checked_residue_count"],
                           role_coverage["groups_total"])))
        return {"ok": True, "role_coverage": role_coverage}

    # Action dispatch and validation.
    def _validate_and_execute(self, name, args):
        """One attempted action: transition check, argument guards, then the
        deterministic tool. Rejections never mutate audit state."""
        state = self.state
        if name not in ALL_ACTIONS:
            if llm_client.is_malformed_tool_call_name(name, ALL_ACTIONS):
                return self._reject(
                    "malformed_tool_call_transport",
                    message=(
                        "Der Name deines letzten Tool-Calls kam durch "
                        "einen bekannten Transport-Fehler beschädigt an "
                        "(ein JSON-Objekt wurde ohne Trennzeichen vor den "
                        "echten Aktionsnamen gesetzt) — das ist KEIN "
                        "Fehler in deiner Argumentation. Sende denselben "
                        "Aufruf einfach erneut."))
            return self._reject("unknown_action", allowed=state.allowed_actions())
        if name not in state.allowed_actions():
            if (name == ACTION_CALCULATE and state.status == STATUS_TABLE_OPEN
                    and state.request.get("plan_driven_coverage")
                    and not (state.tables.get(state.open_table) or {}).get("plan")):
                return self._reject(
                    "plan_required_before_calculate",
                    message=(
                        "Bevor Du diese Tabelle prüfst: sag mit plan_table "
                        "zuerst, WAS dieses Blatt ist (archetype, purpose, "
                        "flow, inputs/outputs, Regionen) — auch ein "
                        "teilweise akzeptierter erster Versuch genügt, um "
                        "calculate freizuschalten. Orientierung "
                        "(profile_table, find_cells, consumers_of, "
                        "describe_table, inspect_formulas, trace_impact) "
                        "bleibt vorher verfügbar."))
            if (name in (ACTION_PLAN_TABLE, ACTION_NOTE_TABLE)
                    and args.get("sheet")
                    and (state.tables.get(args["sheet"]) or {}).get("closed")):
                if state.request.get("review_pass"):
                    remedy = (
                        "reopen_table('%s') aufrufen, die betroffenen "
                        "Zellen prüfen, dann erneut schließen."
                        % args["sheet"])
                else:
                    remedy = (
                        "Diese Konversation kann ein geschlossenes Blatt "
                        "NICHT erneut öffnen oder seine Notiz ändern — "
                        "reopen_table ist hier nicht verfügbar. Nutze "
                        "stattdessen calculate mit einem qualifizierten "
                        "Bezug (z.B. '%s'!A1), das funktioniert auch auf "
                        "ein bereits geschlossenes Blatt; das genügt, um "
                        "eine frühere Annahme mit einem echten Treffer zu "
                        "bestätigen." % args["sheet"])
                return self._reject(
                    "table_closed_use_reopen",
                    sheet=args["sheet"],
                    message=("'%s' ist bereits geschlossen — %s kann ein "
                             "geschlossenes Blatt nicht mehr ändern. %s"
                             % (args["sheet"], name, remedy)))
            return self._reject("action_not_allowed", status=state.status,
                                allowed=state.allowed_actions())

        if name == ACTION_LIST_SHEETS:
            result = self.tools.list_sheets()
            if result["ok"]:
                state.sheet_names = [entry["sheet"] for entry in result["sheets"]
                                     if entry.get("in_scope", True)]
                state.inventory_errors = {entry["sheet"]: entry["errors"]
                                          for entry in result["sheets"]}
                for entry in result["sheets"]:
                    state.table(entry["sheet"])["manifest"] = {
                        "populated": entry["populated"],
                        "numbers": entry["numbers"],
                        "formulas": entry["formulas"],
                        "errors": entry["errors"],
                        "visible": entry["visible"],
                    }
                state.status = STATUS_INVENTORY
            else:
                state.blocking_issues.append({
                    "kind": "workbook_unreadable",
                    "message": result.get("message"),
                })
                state.status = STATUS_INVENTORY
            return result

        if name == ACTION_OPEN_TABLE:
            sheet = args.get("sheet")
            if state.status == STATUS_TABLE_OPEN and sheet != state.open_table:
                return self._reject(
                    "table_already_open", open_table=state.open_table,
                    message="Erst close_table, dann die nächste Tabelle öffnen.")
            if sheet not in state.sheet_names:
                return self._reject("unknown_sheet", available=state.sheet_names)
            if state.tables.get(sheet, {}).get("closed"):
                if state.coverage_complete():
                    view = self.tools.open_table(sheet, rows=args.get("rows"))
                    if view.get("ok"):
                        view = dict(view)
                        view["read_only"] = True
                        view["table_closed"] = True
                        view["note"] = (
                            "NUR-LESEN: '%s' ist abgeschlossen und bleibt es "
                            "— dies ist die Zeilenansicht zur Orientierung in "
                            "der Querbezugs-Phase, KEIN erneutes Öffnen. Du "
                            "kannst dieses Blatt weiterhin per calculate "
                            "(qualifiziert, z.B. '%s'!A1), inspect_formulas, "
                            "record_finding und record_abstention prüfen; "
                            "close_table/plan_table sind hier weder nötig "
                            "noch möglich." % (sheet, sheet))
                    return view
                return self._table_closed_reject(state, sheet)
            scope_reject = self._batch_scope_reject(sheet)
            if scope_reject is not None:
                return scope_reject
            result = self.tools.open_table(sheet, rows=args.get("rows"))
            if result["ok"]:
                record = state.table(sheet)
                if not record["opened"]:
                    record["opened_at"] = time.time()
                    record["visits"] += 1
                record["opened"] = True
                record["blocks"] = [b["block"] for b in
                                    (result.get("row_blocks") or [])
                                    + (result.get("column_blocks") or [])]
                state.open_table = sheet
                state.status = STATUS_TABLE_OPEN
            return result

        if name in (ACTION_PROFILE_TABLE, ACTION_CONSUMERS_OF):
            sheet = args.get("sheet") or state.open_table
            if not sheet:
                return self._reject(
                    "missing_sheet",
                    message="sheet angeben — es ist keine Tabelle offen.")
            if sheet not in state.sheet_names:
                return self._reject("unknown_sheet", available=state.sheet_names)
            if name == ACTION_PROFILE_TABLE:
                return self.tools.profile_table(sheet)
            return self.tools.consumers_of(sheet)

        if name == ACTION_FIND_CELLS:
            if args.get("all_sheets"):
                sheet = None
            else:
                sheet = args.get("sheet")
                if sheet and sheet not in state.sheet_names:
                    return self._reject("unknown_sheet", available=state.sheet_names)
                if not sheet:
                    sheet = state.open_table
            return self.tools.find_cells(
                sheet, formula_pattern=args.get("formula_pattern"),
                value=args.get("value"), tolerance=args.get("tolerance"),
                value_min=args.get("value_min"), value_max=args.get("value_max"),
                column=args.get("column"), label_pattern=args.get("label_pattern"),
                header_pattern=args.get("header_pattern"),
                has_formula=args.get("has_formula"), type=args.get("type"),
                row_min=args.get("row_min"), row_max=args.get("row_max"),
                terminal_only=args.get("terminal_only"))

        if name == ACTION_PLAN_TABLE:
            sheet = args.get("sheet") or state.open_table
            if not sheet:
                return self._reject(
                    "missing_sheet",
                    message="sheet angeben — es ist keine Tabelle offen.")
            if sheet not in state.sheet_names:
                return self._reject("unknown_sheet", available=state.sheet_names)
            regions = args.get("regions")
            if not isinstance(regions, list) or not regions:
                return self._reject(
                    "missing_regions",
                    message=("regions angeben: die Aufteilung des Blatts nach "
                             "AUSDEHNUNG, je mit cells, label, disposition "
                             "und reason." + _ARGUMENT_SHAPE_RETRY_HINT))

            archetype = args.get("archetype")
            archetype_ok = None
            archetype_rejected = None
            if archetype:
                support = self.tools.archetype_support(sheet, archetype)
                if not support.get("ok"):
                    return self._reject(
                        "unknown_archetype",
                        available=support.get("available"),
                        message=("archetype muss einer von %s sein."
                                 % ", ".join(support.get("available") or [])))
                if support["supported"]:
                    archetype_ok = archetype
                else:
                    archetype_rejected = {
                        "archetype": archetype, "detail": support["detail"],
                        "message": ("Die Struktur des Blatts stützt "
                                    "archetype='%s' nicht: %s Wähle den "
                                    "Archetyp, der zu dem passt, was Du "
                                    "tatsächlich siehst."
                                    % (archetype, support["detail"]))}

            flow = args.get("flow")
            flow_result = None
            flow_accepted_raw = []
            flow_rejected = None
            if flow:
                flow_result = self.tools.verify_flow(sheet, flow)
                if flow_result.get("error"):
                    return self._reject(flow_result["error"],
                                        message=flow_result.get("message"),
                                        line=flow_result.get("line"),
                                        detail=flow_result.get("detail"))
                flow_accepted_raw = [c["raw"] for c in flow_result["verified"]]
                if flow_result["problems"]:
                    flow_rejected = {
                        "problems": flow_result["problems"][:6],
                        "message": self._flow_rejection_message(
                            flow_result["problems"])}

            reading = args.get("reading")
            reading_result = None
            if reading:
                effective_archetype = (
                    archetype_ok
                    or (state.table(sheet).get("plan") or {}).get("archetype"))
                reading_result = self.tools.verify_reading(
                    sheet, reading, effective_archetype)
                if reading_result.get("error"):
                    return self._reject(reading_result["error"],
                                        message=reading_result.get("message"))

            expected_flow = args.get("expected_flow")
            expected_result = None
            if expected_flow:
                expected_result = self.tools.verify_expected_flow(
                    sheet, expected_flow)
                if expected_result.get("error"):
                    return self._reject(expected_result["error"],
                                        message=expected_result.get("message"),
                                        line=expected_result.get("line"),
                                        detail=expected_result.get("detail"))

            declared_inputs = args.get("inputs") or []
            accepted_inputs = []
            rejected_input_specs = []
            for spec in declared_inputs:
                addresses, problem = self.tools.expand_cell_spec(sheet, spec)
                if problem:
                    return self._reject(
                        "invalid_inputs",
                        message=problem + _ARGUMENT_SHAPE_RETRY_HINT)
                bad = sorted(addresses & self.tools.gated_formula_cells(sheet))
                if bad:
                    rejected_input_specs.append(
                        {"spec": str(spec)[:120], "formula_cells": bad[:8]})
                else:
                    accepted_inputs.append(spec)
            inputs_rejected = None
            if rejected_input_specs:
                all_bad = sorted({c for r in rejected_input_specs
                                  for c in r["formula_cells"]})
                inputs_rejected = {
                    "specs": rejected_input_specs[:8],
                    "message": ("Diese als EINGABE bezeichneten Angaben "
                                "enthalten Zellen mit eigener Formel, werden "
                                "also hergeleitet, nicht eingegeben: %s. Eine "
                                "Eingabe ist eine Zelle OHNE Formel."
                                % ", ".join(all_bad[:8]))}

            declared_outputs = args.get("outputs") or []
            unread_by_spec = self._unread_outputs(sheet, declared_outputs)
            partial_by_spec = {str(r["spec"]): r for r in unread_by_spec}
            accepted_outputs = []
            for spec in declared_outputs:
                partial = partial_by_spec.get(str(spec))
                if partial is None:
                    accepted_outputs.append(spec)
                else:
                    accepted_outputs.extend(partial["accepted_cells"])
            accepted_outputs = list(dict.fromkeys(accepted_outputs))
            outputs_rejected = None
            if unread_by_spec:
                all_unread = sorted({c for r in unread_by_spec
                                     for c in r["unread_cells"]})
                outputs_rejected = {
                    "specs": unread_by_spec[:8],
                    "message": ("Diese EINZELNEN Zellen aus Deiner "
                                "ERGEBNIS-Angabe liest kein anderes Blatt "
                                "und sie sind auch kein benanntes "
                                "Endergebnis: %s. Die übrigen Zellen "
                                "derselben Angabe(n), die sehr wohl "
                                "gelesen werden, wurden bereits als "
                                "Ergebnis übernommen — nur diese hier "
                                "fehlen: entweder liegt ihr Ergebnis "
                                "woanders, sie gehören per designate_"
                                "result benannt, oder es sind schlicht "
                                "andere, nicht individuell gelesene "
                                "Zeilen derselben Spalte (dann nicht "
                                "erneut senden)."
                                % ", ".join(all_unread[:8]))}

            plain_output_specs = accepted_outputs or (
                (state.table(sheet).get("plan") or {}).get("outputs") or [])
            declared_plain_cells = self._declared_plain_outputs(
                sheet, plain_output_specs)

            record = state.table(sheet)
            plan = record.get("plan") or {"regions": []}
            prior_exempt = self._plan_buckets(sheet, record)["exempt"]

            resolved = []
            regions_rejected = []
            seen_here: "dict[str, str]" = {}
            for region in regions:
                if not isinstance(region, dict):
                    return self._reject(
                        "invalid_region",
                        message=("Jede Region ist ein Objekt mit cells, "
                                 "label, disposition, reason."
                                 + _ARGUMENT_SHAPE_RETRY_HINT))
                disposition = str(region.get("disposition") or "").strip()
                label = str(region.get("label") or "").strip()
                reason = str(region.get("reason") or "").strip()
                if disposition not in ("verify", "sample", "exempt"):
                    regions_rejected.append({
                        "label": label[:60] or None, "reason": "invalid_disposition",
                        "detail": ("disposition muss verify, sample oder "
                                   "exempt sein, nicht '%s'."
                                   % disposition[:20])})
                    continue
                if not label or not reason:
                    regions_rejected.append({
                        "label": label[:60] or None,
                        "reason": "missing_region_label_or_reason",
                        "detail": ("Jede Region braucht label (was ist das "
                                   "fachlich) und reason (warum diese "
                                   "Behandlung).")})
                    continue
                spec = region.get("cells")
                addresses = set()
                if spec:
                    addresses, problem = self.tools.expand_cell_spec(sheet, spec)
                    if problem:
                        return self._reject("invalid_region_cells",
                                            message=problem)
                for group_id in (region.get("group_ids") or []):
                    for group in self.tools.groups_of(sheet):
                        if group["signature_id"] == str(group_id):
                            addresses |= set(group.get("cells") or [])
                if not addresses:
                    regions_rejected.append({
                        "label": label[:60], "reason": "empty_region",
                        "detail": ("Region '%s' umfasst keine Zelle."
                                   % label[:60])})
                    continue
                extent = len(addresses)
                addresses &= (self.tools.gated_formula_cells(sheet)
                              | declared_plain_cells)
                overlap_cell = None
                for address in addresses:
                    if address in seen_here and seen_here[address] != label:
                        overlap_cell = address
                        break
                if overlap_cell:
                    regions_rejected.append({
                        "label": label[:60], "reason": "region_overlap",
                        "detail": ("%s liegt in zwei Regionen desselben "
                                   "Aufrufs ('%s' und '%s') — eine Zelle "
                                   "kann nur eine Behandlung haben. Diese "
                                   "Region wurde NICHT gespeichert."
                                   % (overlap_cell, seen_here[overlap_cell][:40],
                                      label[:40]))})
                    continue
                if disposition in ("sample", "verify") and prior_exempt:
                    eroded = addresses & prior_exempt
                    on_path_excused = set()
                    if eroded:
                        _, _, _, on_path = self._plan_exemption_evidence(
                            sheet, eroded, record)
                        on_path_excused = set(on_path)
                        eroded = eroded - on_path_excused
                    if eroded:
                        fraction = len(eroded) / len(prior_exempt)
                        if (len(eroded) >= _EROSION_MIN_CELLS
                                and fraction >= _EROSION_MIN_FRACTION):
                            excused_note = (
                                (" (%d davon bereits als nachweislich auf "
                                 "dem Ergebnis-Pfad anerkannt und nicht "
                                 "mitgezählt)" % len(on_path_excused))
                                if on_path_excused else "")
                            regions_rejected.append({
                                "label": label[:60],
                                "reason": "region_erodes_exempt",
                                "detail": (
                                    "Diese Region stuft %d der aktuell %d "
                                    "als 'exempt' geführten Zellen auf "
                                    "'%s' um (%d%% des bisherigen exempt-"
                                    "Bestands auf einen Schlag)%s, ohne "
                                    "dass reason erkennen lässt, warum "
                                    "die frühere Befreiung nicht mehr "
                                    "gilt. Diese Region wurde NICHT "
                                    "gespeichert — die früheren exempt-"
                                    "Regionen gelten unverändert weiter. "
                                    "Kleine, gezielte Korrekturen (wenige "
                                    "Zellen) sind ausdrücklich erlaubt: "
                                    "sende bei Bedarf eine ENGERE Region, "
                                    "die NUR die tatsächlich neu zu "
                                    "bewertenden Zellen umfasst, statt "
                                    "das halbe oder ganze Blatt neu zu "
                                    "deklarieren."
                                    % (len(eroded), len(prior_exempt),
                                       disposition, round(fraction * 100),
                                       excused_note))})
                            continue
                for address in addresses:
                    seen_here[address] = label
                resolved.append({
                    "cells": spec, "label": label[:200],
                    "disposition": disposition, "reason": reason[:400],
                    "group_ids": [str(g) for g in (region.get("group_ids") or [])],
                    "addresses": sorted(addresses),
                    "extent_cells": extent,
                })

            purpose_provided = bool(args.get("purpose"))
            nothing_accepted = (
                archetype_ok is None and not purpose_provided
                and not flow_accepted_raw and not accepted_inputs
                and not accepted_outputs and not resolved
                and expected_result is None and reading_result is None)
            if nothing_accepted:
                return self._reject(
                    "plan_table_nothing_accepted",
                    archetype_rejected=archetype_rejected,
                    flow_rejected=flow_rejected,
                    inputs_rejected=inputs_rejected,
                    outputs_rejected=outputs_rejected,
                    regions_rejected=regions_rejected[:8],
                    message=("Nichts aus diesem Aufruf konnte übernommen "
                             "werden — siehe die einzelnen *_rejected-Felder. "
                             "Es wurde NICHTS gespeichert; der ganze Aufruf "
                             "kann korrigiert erneut gesendet werden."))

            if archetype_ok:
                plan["archetype"] = str(archetype_ok)[:600]
            if purpose_provided:
                plan["purpose"] = str(args["purpose"])[:600]
            if flow_accepted_raw:
                plan["flow"] = [str(x)[:120] for x in flow_accepted_raw][:60]
            if reading_result is not None:
                described = plan.setdefault("reading", {})
                for item in (reading_result["accepted"]
                             + reading_result["contradictions"]):
                    described[str(item["unit"])] = item
                for conflict in self.tools.afa_basis_conflicts(sheet, described):
                    entry = described.get(conflict["unit"])
                    if entry is None:
                        continue
                    prior_kind = entry.get("kind_of_problem")
                    if prior_kind not in (None, "declared_input_is_derived"):
                        continue
                    entry["kind_of_problem"] = "afa_references_rbw_not_ahk"
                    entry["self_provable"] = True
                    entry["conflicting_unit"] = conflict["rbw_unit"]
                    entry["shared_reference"] = conflict["shared_reference"]
                    role_note = (
                        " (zusätzlich fälschlich als role='input' "
                        "beschrieben, obwohl die Zelle eine eigene Formel "
                        "hat)" if prior_kind == "declared_input_is_derived"
                        else "")
                    entry["detail"] = (
                        "Diese Einheit ist als AfA/Abschreibung beschrieben "
                        "(role=%s)%s, liest aber eine Zelle, die Du selbst als "
                        "RBW/Buchwert beschrieben hast (%s). Lineare AfA "
                        "berechnet sich aus AHK bzw. dem Neuzugang, NICHT "
                        "aus dem Restbuchwert -- nur bei einer ausdrücklich "
                        "degressiven Abschreibung wäre das RBW-basiert; "
                        "falls das hier zutrifft, nenne es explizit in "
                        "Deinem Befund/Deiner Notiz. Andernfalls ist das "
                        "AUF DIESEM BLATT nachweisbar (beide Angaben "
                        "stammen von Dir selbst) -- keine Enthaltung mit "
                        "Verweis auf ein anderes Blatt nötig."
                        % (entry.get("role"), role_note,
                           ", ".join(conflict["shared_reference"])[:60]))
                    reading_result["contradictions"].append(entry)
            described = plan.setdefault("reading", {})
            new_rate_contradictions = []
            for conflict in self.tools.literal_rate_conflicts(
                    sheet, described, plan.get("archetype")):
                entry = described.get(conflict["unit"])
                if entry is None:
                    entry = {"unit": conflict["unit"],
                              "kind": conflict.get("kind"),
                              "cells": conflict.get("cells"), "says": None,
                              "role": None,
                              "real_caption": conflict.get("real_caption")}
                    described[conflict["unit"]] = entry
                prior_kind = entry.get("kind_of_problem")
                if prior_kind not in (None, "declared_input_is_derived"):
                    continue
                entry["cells"] = conflict.get("cells") or entry.get("cells")
                entry["kind_of_problem"] = "literal_rate_conflicts"
                entry["self_provable"] = True
                entry["detail"] = (
                    "Die Beschriftung dieser Einheit nennt %s, die Formel "
                    "enthält aber keinen Wert in dieser Größenordnung "
                    "(gefundene Zahlen in der Formel: %s). Das ist AUF "
                    "DIESEM BLATT nachweisbar (Beschriftung und Formel "
                    "widersprechen sich direkt) -- keine Enthaltung mit "
                    "Verweis auf ein anderes Blatt nötig."
                    % (conflict["stated_percent"],
                       ", ".join(str(x) for x in
                                 conflict["formula_literals"]) or "keine"))
                new_rate_contradictions.append(entry)
            if expected_result is not None:
                stored = plan.setdefault("expected_flow", [])
                seen = {str(e.get("raw") or e.get("line")) for e in stored}
                for entry in expected_result["contradictions"]:
                    if str(entry.get("raw")) not in seen:
                        stored.append(entry)
                        seen.add(str(entry.get("raw")))
                consistent = plan.setdefault("expected_flow_consistent", [])
                seen_ok = {str(x) for x in consistent}
                for entry in expected_result["consistent"]:
                    raw = str(entry.get("raw") or entry.get("line"))
                    if raw not in seen_ok:
                        consistent.append(raw[:120])
                        seen_ok.add(raw)
            if accepted_inputs:
                plan["inputs"] = [str(x)[:120] for x in accepted_inputs][:60]
            if accepted_outputs:
                plan["outputs"] = [str(x)[:120] for x in accepted_outputs][:60]
            plan.setdefault("regions", []).extend(resolved)
            record["plan"] = plan
            response = {"ok": True, "sheet": sheet,
                        "regions_recorded": len(resolved),
                        "regions_total": len(plan["regions"])}
            if flow_result:
                response["flow_verified"] = flow_result["verified"]
            all_reading_contradictions = (
                (reading_result["contradictions"] if reading_result else [])
                + new_rate_contradictions)
            if reading_result is not None:
                response["reading_coverage"] = reading_result["coverage"]
                if reading_result["rejected"]:
                    response["reading_rejected"] = reading_result["rejected"][:6]
            if all_reading_contradictions:
                response["reading_contradicted"] = \
                    all_reading_contradictions[:8]
                kinds = {c.get("kind_of_problem")
                         for c in all_reading_contradictions
                         if c.get("kind_of_problem")}
                kind_explanations = error_types.kind_explanations()
                provable_kinds = kinds & self._SELF_PROVABLE_READING_KINDS
                provable_tail = ""
                if provable_kinds:
                    provable_tail = (
                        " Für nachweisbare Widersprüche (%s) genügt eine "
                        "reine note_table-Erwähnung NICHT — close_table "
                        "prüft, dass jede dieser Zellen per record_finding "
                        "oder record_abstention zitiert wurde, bevor das "
                        "Blatt geschlossen werden kann."
                        % ", ".join(sorted(provable_kinds)))
                response["reading_contradicted_note"] = (
                    "%d Deiner Beschreibungen passen nicht zu dem, was im "
                    "Blatt steht. %s Halte jede genannte Zelle per "
                    "record_finding, record_abstention oder einer "
                    "note_table-Aussage fest — sieh Dir auch das detail-"
                    "Feld jedes einzelnen Eintrags an.%s"
                    % (len(all_reading_contradictions),
                       " ".join("'%s': %s" % (k, kind_explanations.get(
                           k, "siehe detail-Feld des Eintrags."))
                           for k in sorted(kinds)),
                       provable_tail))
            if expected_result is not None:
                if expected_result["consistent"]:
                    response["expected_flow_consistent"] = [
                        c.get("raw") for c in expected_result["consistent"]]
                if expected_result["contradictions"]:
                    response["expected_flow_contradicted"] = \
                        expected_result["contradictions"][:8]
                    response["expected_flow_contradicted_note"] = (
                        "%d Deiner Erwartungen aus den BESCHRIFTUNGEN werden "
                        "vom Formelgraph widerlegt. Das ist KEIN Fehler "
                        "Deiner Angabe und nicht zu korrigieren — die "
                        "Beschriftung sagt das eine, die Formel tut das "
                        "andere. Genau das ist ein Prüfergebnis: entscheide "
                        "je Zelle, ob Deine Lesart des Labels falsch war "
                        "oder die Formel — und erledige jede genannte Zelle "
                        "per record_finding, record_abstention oder einer "
                        "note_table-Aussage, die die Zelle benennt. "
                        "Unerledigt erscheint sie im Bericht als "
                        "'undisposed'."
                        % len(expected_result["contradictions"]))
            caption_advisories = self._output_caption_advisories(
                sheet, args.get("outputs"))
            if caption_advisories:
                response["output_caption_advisory"] = caption_advisories[:6]
                response["output_caption_advisory_note"] = (
                    "Deine Benennung dieser Ergebniszelle(n) teilt kein Wort "
                    "mit der Zeilenbeschriftung im Blatt selbst. Das ist kein "
                    "Fehler des Aufrufs (nichts wurde abgelehnt), aber genau "
                    "die Stelle, an der in früheren Läufen eine Mengen- als "
                    "Preiszelle benannt wurde: prüfe die Beschriftung noch "
                    "einmal, bevor Du diese Zelle als Ergebnis führst.")
            if purpose_provided:
                purpose_advisory = self._purpose_advisory(
                    sheet, args.get("purpose"))
                if purpose_advisory:
                    response["purpose_advisory"] = purpose_advisory
            if archetype_rejected:
                response["archetype_rejected"] = archetype_rejected
            if flow_rejected:
                response["flow_rejected"] = flow_rejected
            if inputs_rejected:
                response["inputs_rejected"] = inputs_rejected
            if outputs_rejected:
                response["outputs_rejected"] = outputs_rejected
            if regions_rejected:
                response["regions_rejected"] = regions_rejected[:8]
                response["regions_rejected_count"] = len(regions_rejected)
            if (archetype_rejected or flow_rejected or inputs_rejected
                    or outputs_rejected or regions_rejected):
                response["note"] = (
                    "Die akzeptierten Teile dieses Aufrufs sind bereits "
                    "gespeichert — NICHT erneut senden. Sende nur eine "
                    "korrigierte Version der oben genannten *_rejected-Teile.")
            if state.request.get("plan_driven_coverage"):
                dead_end_hint = self._dead_end_plan_hint(sheet, record)
                if dead_end_hint:
                    response["dead_end_plan_hint"] = dead_end_hint
                if state.request.get("materiality_hint"):
                    materiality_hint = self._materiality_hint(sheet, record)
                    if materiality_hint:
                        response["materiality_hint"] = materiality_hint
                if state.request.get("unprovable_material_hint"):
                    unprovable_hint = self._unprovable_material_hint(
                        sheet, record)
                    if unprovable_hint:
                        response["unprovable_material_hint"] = unprovable_hint
            sweep_hint = self._anomaly_sweep_hint(sheet)
            if sweep_hint:
                response["anomaly_sweep_hint"] = sweep_hint
            response.update(self._plan_coverage(sheet, record))
            return response

        if name == ACTION_DESCRIBE_TABLE:
            sheet = args.get("sheet") or state.open_table
            if not sheet:
                return self._reject(
                    "missing_sheet",
                    message="sheet angeben — es ist keine Tabelle offen.")
            if sheet not in state.sheet_names:
                return self._reject("unknown_sheet", available=state.sheet_names)
            result = self.tools.describe_table(sheet, args.get("parts"))
            if result.get("ok"):
                record = state.table(sheet)
                record["parts"].extend(result["described"])
                result["role_coverage"] = self._role_coverage(sheet, record)
            return result

        if name == ACTION_CALCULATE:
            cross_phase = state.status == STATUS_INVENTORY
            closed_sheets = None
            if not cross_phase:
                closed_sheets = {s for s, rec in state.tables.items()
                                 if rec.get("closed")}
            result = self.tools.calculate(
                None if cross_phase else state.open_table,
                args.get("expression"),
                compare_to=args.get("compare_to"), check=args.get("check"),
                target_role=args.get("target_role"),
                allow_cross=cross_phase,
                closed_sheets=closed_sheets,
                corrected_values=state.corrected_values)
            if result.get("ok"):
                disposal = {
                    "check": result.get("check"),
                    "expression": result["expression"],
                    "inputs": result["inputs"],
                    "computed": result["computed"],
                    "target_cell": result.get("target_cell"),
                    "target_formula_seen_before": self._formula_was_seen(
                        state, result.get("target_cell"), state.open_table,
                        seen_snapshot=getattr(
                            self, "_round_formula_cells_seen", None)),
                    "target_value": result.get("target_value"),
                    "difference": result.get("difference"),
                    "matched": result.get("matched"),
                    "exploratory": result["exploratory"],
                    "target_is_input": result.get("target_is_input", False),
                    "cross_block": result.get("cross_block", False),
                    "target_block": result.get("target_block"),
                    "target_group_id": result.get("target_group_id"),
                    "target_role": result.get("target_role"),
                    "target_formula": result.get("target_formula"),
                    "target_is_external_link": result.get(
                        "target_is_external_link", False),
                    "formula_shape_caveat": result.get(
                        "formula_shape_caveat", False),
                    "formula_shape_note": result.get("formula_shape_note"),
                    "formula_shape_partial_match": result.get(
                        "formula_shape_partial_match", False),
                    "formula_shape_partial_note": result.get(
                        "formula_shape_partial_note"),
                    "divergence_unrelated_to_target_formula": result.get(
                        "divergence_unrelated_to_target_formula", False),
                    "divergence_unrelated_note": result.get(
                        "divergence_unrelated_note"),
                    "hypothesis_reproduces_target_formula": result.get(
                        "hypothesis_reproduces_target_formula", False),
                    "hypothesis_reproduces_target_formula_note": result.get(
                        "hypothesis_reproduces_target_formula_note"),
                    "target_formula_column_outlier": result.get(
                        "target_formula_column_outlier", False),
                    "target_formula_column_outlier_note": result.get(
                        "target_formula_column_outlier_note"),
                    "target_formula_column_outlier_detail": result.get(
                        "target_formula_column_outlier_detail"),
                    "implicit_intersection": result.get("implicit_intersection"),
                    "implicit_intersection_note": result.get(
                        "implicit_intersection_note"),
                    "subtotal_excluded": result.get("subtotal_excluded"),
                    "subtotal_excluded_count": result.get(
                        "subtotal_excluded_count"),
                    "subtotal_note": result.get("subtotal_note"),
                    "tainted_inputs": result.get("tainted_inputs"),
                    "tainted_inputs_note": result.get("tainted_inputs_note"),
                    "corrected_inputs_used": result.get("corrected_inputs_used"),
                }
                if cross_phase:
                    state.cross_checks.append(disposal)
                else:
                    record = state.table(state.open_table)
                    disposal["after_formulas"] = record["formulas_seen"]
                    record["disposals"].append(disposal)
            compare_to = args.get("compare_to")
            if compare_to:
                facts = self.tools.cell_facts(
                    compare_to, None if cross_phase else state.open_table)
                if facts.get("ok"):
                    qualified = "%s!%s" % (facts["sheet"], facts["cell"])
                    if qualified not in state.attempted_calculate_targets:
                        state.attempted_calculate_targets.append(qualified)
                    error_code = result.get("error")
                    if not result.get("ok") and error_code:
                        per_cell = state.calculate_rejection_history.setdefault(
                            qualified, {})
                        per_cell[error_code] = per_cell.get(error_code, 0) + 1
                        expr = args.get("expression")
                        if expr:
                            per_expr = (state.calculate_rejection_expressions
                                        .setdefault(qualified, {})
                                        .setdefault(error_code, {}))
                            per_expr[expr] = per_expr.get(expr, 0) + 1
                        if per_cell[error_code] > 1:
                            result = dict(result)
                            result["repeat_rejection_note"] = (
                                "Diese exakte Ablehnung (%s) ist bei %s "
                                "bereits das %d. Mal — die Abhilfe stand "
                                "bereits in der vorherigen Fehlermeldung zu "
                                "dieser Zelle. Nicht denselben Ausdruck "
                                "erneut versuchen."
                                % (error_code, qualified, per_cell[error_code]))
                    if (result.get("ok") and result.get("matched") is False
                            and not result.get("exploratory")):
                        had_prior_divergence = (
                            qualified in state.calculate_divergence_history)
                        expr = result.get("expression")
                        if expr:
                            per_target = (state.calculate_divergence_history
                                         .setdefault(qualified, {}))
                            per_target[expr] = per_target.get(expr, 0) + 1
                            if per_target[expr] > 1:
                                result = dict(result)
                                note = (
                                    "Dieser exakte Ausdruck ('%s') wurde "
                                    "gegen %s bereits %d Mal geprüft und "
                                    "jedes Mal widerlegt — nicht "
                                    "unverändert erneut versuchen."
                                    % (expr[:80], qualified, per_target[expr]))
                                if result.get("target_formula"):
                                    outlier_detail = (
                                        result.get(
                                            "target_formula_column_outlier_detail")
                                        or {})
                                    if outlier_detail.get(
                                            "sibling_outlier_count"):
                                        outlier_tail = (
                                            " ACHTUNG: %d weitere Zeile(n) "
                                            "in derselben Spalte/Nachbarschaft "
                                            "weichen ebenfalls vom Mehrheits"
                                            "muster ab (target_formula_"
                                            "column_outlier) — das spricht "
                                            "für einen GEMEINSAMEN "
                                            "strukturellen Grund, nicht für "
                                            "einen Fehler in GENAU dieser "
                                            "einen Zelle. Prüfe erst, ob das "
                                            "abweichende Element ein "
                                            "Aggregat eines separaten Blocks "
                                            "ist, bevor Du record_finding "
                                            "aufrufst."
                                            % outlier_detail[
                                                "sibling_outlier_count"])
                                    else:
                                        outlier_tail = (
                                            " Weicht nur diese eine Zelle "
                                            "vom Muster ihrer Spalte ab, ist "
                                            "record_finding richtig.")
                                    note += (
                                        " Die echte Formel der Zielzelle "
                                        "lautet '%s'. Sie hier erneut als "
                                        "Hypothese einzugeben beweist NICHTS "
                                        "— eine Zelle stimmt immer mit ihrer "
                                        "eigenen Formel überein, auch wenn "
                                        "diese falsch ist. Die offene Frage "
                                        "ist, ob Dein Verständnis des "
                                        "ZEILENLABELS oder die Formel falsch "
                                        "ist: Vergleiche die Formel mit dem "
                                        "Label und mit den Nachbarzeilen "
                                        "desselben Musters (beachte "
                                        "target_formula_column_outlier, "
                                        "falls gesetzt).%s"
                                        % (result["target_formula"][:80],
                                           outlier_tail))
                                elif result.get("target_is_input"):
                                    note += (
                                        " Die Zielzelle ist eine Eingabe "
                                        "ohne Formel — eine weitere "
                                        "Hypothese gegen SIE wird nichts "
                                        "Neues zeigen; entweder eine "
                                        "andere, abgeleitete Zelle prüfen "
                                        "oder (bei echtem Zweifel an der "
                                        "Eingabe selbst) record_finding.")
                                result["repeat_divergence_note"] = note
                        if not had_prior_divergence and result.get("target_formula"):
                            result = dict(result)
                            if cross_phase:
                                result["target_formula_uninspected"] = True
                            result.pop("target_formula", None)
            if result.get("ok"):
                for reference in result.get("inputs", []):
                    if reference not in state.attempted_calculate_targets:
                        state.attempted_calculate_targets.append(reference)
            return result

        if name == ACTION_INSPECT_FORMULAS:
            if state.status == STATUS_INVENTORY:      # cross phase
                sheet = args.get("sheet")
                if sheet not in state.sheet_names:
                    return self._reject("unknown_sheet",
                                        available=state.sheet_names)
                result = self.tools.inspect_formulas(sheet, rows=args.get("rows"))
                if result["ok"]:
                    state.table(sheet)["formulas_seen"] = True
                return result
            result = self.tools.inspect_formulas(
                state.open_table, rows=args.get("rows"))
            if result["ok"]:
                state.table(state.open_table)["formulas_seen"] = True
            return result

        if name == ACTION_NOTE_TABLE:
            text = (args.get("text") or "").strip()
            if not text:
                return self._reject("missing_text")
            sheet = args.get("sheet") or state.open_table
            if state.status == STATUS_TABLE_OPEN and sheet != state.open_table:
                return self._reject("note_only_for_open_table",
                                    open_table=state.open_table)
            if sheet not in state.sheet_names:
                return self._reject("unknown_sheet", available=state.sheet_names)
            if state.tables.get(sheet, {}).get("closed"):
                return self._table_closed_reject(state, sheet)
            scope_reject = self._batch_scope_reject(sheet)
            if scope_reject is not None:
                return scope_reject
            verified_groups = args.get("verified_groups") or []
            if verified_groups:
                valid_ids = {g["signature_id"]
                            for g in self.tools.groups_of(sheet)}
                record = state.table(sheet)
                role_coverage = self._role_coverage(sheet, record)
                checked = set(role_coverage["checked"]) if role_coverage else set()
                unknown_ids = []
                unverified_ids = []
                for group_id in verified_groups:
                    group_id = str(group_id)
                    if group_id not in valid_ids:
                        unknown_ids.append(group_id)
                    elif group_id not in checked:
                        unverified_ids.append(group_id)
                if unknown_ids:
                    return self._reject(
                        "unknown_group_id", group_id=unknown_ids[0],
                        group_ids=unknown_ids,
                        available=sorted(valid_ids,
                                         key=lambda g: int(g[1:])))
                if unverified_ids:
                    return self._reject(
                        "note_claim_unverified", group_id=unverified_ids[0],
                        group_ids=unverified_ids,
                        message=("Für Gruppe(n) %s liegt kein per "
                                 "calculate geprüfter Treffer vor "
                                 "(target_group_id) — eine "
                                 "describe_table-Beschriftung allein "
                                 "genügt hier NICHT als Nachweis für "
                                 "'bestätigt/geprüft'."
                                 % ", ".join("'%s'" % g for g in unverified_ids)))
            claimed_rows: "set[int]" = set()
            for match in _NOTE_ROW_CLAIM_RE.finditer(text):
                for num in re.finditer(r"\d+", match.group(1)):
                    end = match.start(1) + num.end()
                    if text[end:end + 1] == "→":
                        continue
                    claimed_rows.add(int(num.group()))
            if claimed_rows:
                checked_rows = set()
                for disposal in state.table(sheet).get("disposals", []):
                    if disposal.get("exploratory"):
                        continue
                    row_match = _TARGET_ROW_RE.search(disposal.get("target_cell") or "")
                    if row_match:
                        checked_rows.add(int(row_match.group(1)))
                unchecked_rows = sorted(claimed_rows - checked_rows)
                if unchecked_rows:
                    return self._reject(
                        "note_claim_unverified_row", rows=unchecked_rows,
                        message=("Die Notiz behauptet 'bestätigt' für "
                                 "Zeile(n) %s, aber keine dieser Zeilen "
                                 "hat einen tatsächlichen calculate-Treffer "
                                 "(target_cell) auf dieser Tabelle. Ein "
                                 "gemeinsames Formel-Muster ('ein Exemplar "
                                 "genügt') reicht nur, wenn die Zeilen "
                                 "TATSÄCHLICH dieselbe Herleitung teilen — "
                                 "prüfe das, statt es anzunehmen." %
                                 ", ".join(str(r) for r in unchecked_rows)))
            for match in _NOTE_REFERENCE_CLAIM_RE.finditer(text):
                source_cell = match.group(1).upper()
                claimed_raw = match.group(2).strip().rstrip(",;")
                if not claimed_raw:
                    continue
                real_formula = self.tools._formula_of(sheet, source_cell)
                if not real_formula:
                    continue
                resolved = self.tools.cell_facts(claimed_raw, sheet)
                if not resolved.get("ok"):
                    continue
                target_token = resolved["cell"]
                found = re.search(r"\b%s\b" % re.escape(target_token),
                                   real_formula)
                if resolved["sheet"] != sheet and found:
                    found = (re.search(r"\b%s\b" % re.escape(resolved["sheet"]),
                                       real_formula)
                             or ("'%s'" % resolved["sheet"]) in real_formula)
                if not found:
                    return self._reject(
                        "note_reference_claim_unverified",
                        cell="%s!%s" % (sheet, source_cell),
                        real_formula=real_formula,
                        message=(
                            "Die Notiz behauptet '%s referenziert %s', "
                            "aber die ECHTE Formel von %s!%s ist %s — das "
                            "kommt darin nicht vor. Nenne die tatsächliche "
                            "Formel, oder entferne die Behauptung."
                            % (source_cell, claimed_raw, sheet, source_cell,
                               real_formula)))
            state.table(sheet)["notes"].append(text[:_MAX_NOTE_CHARS])
            return {"ok": True, "sheet": sheet,
                    "notes": len(state.table(sheet)["notes"])}

        if name == ACTION_TRACE_IMPACT:
            if args.get("cells"):
                targets = args.get("result_cells") or state.designated_results
                if not targets:
                    return self._reject(
                        "missing_result_cells",
                        message=("result_cells angeben — oder zuerst per "
                                 "designate_result ein Endergebnis benennen, "
                                 "dann genügt cells allein."))
                sheet = args.get("sheet") or state.open_table
                if not sheet:
                    return self._reject(
                        "missing_sheet",
                        message="sheet angeben — es ist keine Tabelle offen.")
                bulk_result = self.tools.bulk_impact(args["cells"], targets, sheet)
                if bulk_result.get("ok"):
                    for address, verdict in bulk_result.get("impact", {}).items():
                        self.state.impact_traces.append({
                            "cell": "%s!%s" % (sheet, address),
                            "result_cells": bulk_result["result_cells"],
                            "impact": verdict,
                            "path": None,
                            "unresolved_count": None,
                        })
                return bulk_result
            result = self.tools.trace_impact(
                cell=args.get("cell"),
                result_cells=args.get("result_cells"),
                sheet=args.get("sheet") or state.open_table)
            if result.get("ok"):
                self.state.impact_traces.append({
                    "cell": result["cell"],
                    "result_cells": result["result_cells"],
                    "impact": result["impact"],
                    "path": result.get("path"),
                    "unresolved_count": result.get("unresolved_count"),
                })
            return result

        if name == ACTION_DESIGNATE_RESULT:
            reason = (args.get("reason") or "").strip()
            if not reason:
                return self._reject("missing_reason")
            raw_cells = [str(c).strip() for c in (args.get("cells") or [])
                        if str(c).strip()]
            if not raw_cells:
                return self._reject(
                    "missing_cells",
                    message=("cells angeben: welche Zelle(n) sind ein "
                             "ENDERGEBNIS der Kalkulation (z.B. der "
                             "Gebührensatz)?"))
            if args.get("retract"):
                superseded_by = (args.get("superseded_by") or "").strip()
                if not superseded_by:
                    return self._reject(
                        "retraction_requires_superseding_result",
                        message=("Eine Rücknahme braucht superseded_by: "
                                 "eine ANDERE, bereits bestätigte "
                                 "Endergebnis-Zelle, die diese Rolle "
                                 "stattdessen korrekt abdeckt."))
                sup_fact = self.tools.cell_facts(superseded_by,
                                                 state.open_table)
                if not sup_fact.get("ok"):
                    return self._reject(
                        "invalid_cell", cell=superseded_by[:40],
                        message=sup_fact.get("message")
                                or sup_fact.get("error"))
                sup_qualified = "'%s'!%s" % (sup_fact["sheet"],
                                             sup_fact["cell"])
                if sup_qualified not in state.designated_results:
                    return self._reject(
                        "retraction_superseding_not_designated",
                        superseded_by=sup_qualified,
                        message=("%s ist selbst noch nicht als bestätigtes "
                                 "Endergebnis designiert — zuerst "
                                 "designate_result darauf aufrufen "
                                 "(zweimal, zum Bestätigen), bevor damit "
                                 "eine andere Zelle zurückgenommen werden "
                                 "kann." % sup_qualified))
                retracted = []
                not_found = []
                for cell in raw_cells:
                    fact = self.tools.cell_facts(cell, state.open_table)
                    if not fact.get("ok"):
                        not_found.append(cell[:40])
                        continue
                    qualified = "'%s'!%s" % (fact["sheet"], fact["cell"])
                    if qualified == sup_qualified:
                        not_found.append(cell[:40])
                        continue
                    if qualified in state.designated_results:
                        state.designated_results.remove(qualified)
                        retracted.append(qualified)
                    state.pending_designated_results.pop(qualified, None)
                if not retracted:
                    return self._reject(
                        "retraction_target_not_designated", cells=raw_cells,
                        message=("Keine der genannten Zellen ist aktuell "
                                 "als designiertes Endergebnis "
                                 "eingetragen — nichts zurückzunehmen."))
                result = {"ok": True, "retracted": retracted,
                         "superseded_by": sup_qualified}
                if not_found:
                    result["cells_not_found"] = not_found
                return result
            facts = []
            for cell in raw_cells:
                fact = self.tools.cell_facts(cell, state.open_table)
                if not fact.get("ok"):
                    return self._reject(
                        "invalid_cell", cell=cell[:40],
                        message=fact.get("message") or fact.get("error"))
                fact = dict(fact)
                fact["is_input"] = fact.get("formula") is None
                facts.append(fact)
            advisory = []
            for fact in facts:
                consumers = self.tools.consumers_of(fact["sheet"])
                if consumers.get("ok") and consumers.get("consumer_count"):
                    advisory.append({
                        "cell": "%s!%s" % (fact["sheet"], fact["cell"]),
                        "consumer_count": consumers["consumer_count"],
                        "message": ("Diese Zelle wird noch von %d anderem "
                                   "Blatt/Blättern gelesen — üblich bei "
                                   "Rundung/Anzeige-Duplikaten oder "
                                   "Varianten-Summen, aber prüfe, ob es "
                                   "wirklich das Endergebnis ist."
                                   % consumers["consumer_count"]),
                    })
                if label_caption_mismatch(reason, fact.get("label"),
                                          fact.get("label_parts")):
                    row_text = fact.get("label_parts") or [fact.get("label")]
                    advisory.append({
                        "cell": "%s!%s" % (fact["sheet"], fact["cell"]),
                        "label_caption_mismatch": True,
                        "message": ("Deine Begründung teilt kein Wort mit "
                                   "der echten Zeilen-Beschriftung dieser "
                                   "Zelle (%r) — prüfe, ob Du wirklich "
                                   "diese Zelle meinst." % row_text),
                    })
            qualified = ["'%s'!%s" % (f["sheet"], f["cell"]) for f in facts]
            if state.request.get("designate_result_confirm"):
                confirming = any(q in state.pending_designated_results
                                 for q in qualified)
                if confirming:
                    raw_alts = args.get("alternatives_considered")
                    if not isinstance(raw_alts, list) or not raw_alts:
                        return self._reject(
                            "missing_alternatives",
                            message=(
                                "Dies ist eine BESTÄTIGUNG (die Zelle steht "
                                "bereits als PENDING) — alternatives_"
                                "considered angeben: welche ANDEREN "
                                "Zellen hast Du als Endergebnis erwogen "
                                "und warum nicht gewählt? Nutze find_cells "
                                "(label_pattern, ggf. terminal_only), um "
                                "echte Kandidaten zu suchen, statt die "
                                "erste Zelle unverglichen zu bestätigen."
                                + _ARGUMENT_SHAPE_RETRY_HINT))
                    alt_facts = []
                    for alt in raw_alts:
                        if not isinstance(alt, dict) or not str(
                                alt.get("cell") or "").strip():
                            return self._reject(
                                "missing_alternatives",
                                message=("jedes alternatives_considered-"
                                         "Element braucht cell und reason."
                                         + _ARGUMENT_SHAPE_RETRY_HINT))
                        alt_cell = str(alt["cell"]).strip()
                        alt_fact = self.tools.cell_facts(alt_cell, state.open_table)
                        if not alt_fact.get("ok"):
                            return self._reject(
                                "invalid_cell", cell=alt_cell[:40],
                                message=alt_fact.get("message")
                                        or alt_fact.get("error"))
                        alt_facts.append({
                            "cell": "%s!%s" % (alt_fact["sheet"],
                                               alt_fact["cell"]),
                            "reason": str(alt.get("reason") or "")[:300],
                            "label": alt_fact.get("label"),
                            "label_parts": alt_fact.get("label_parts"),
                            "value": alt_fact.get("value"),
                        })
                newly_committed, still_pending = [], []
                for q, fact in zip(qualified, facts):
                    if q in state.designated_results:
                        continue  # already committed — idempotent no-op
                    if q in state.pending_designated_results:
                        state.pending_designated_results.pop(q, None)
                        state.designated_results.append(q)
                        newly_committed.append(q)
                    else:
                        state.pending_designated_results[q] = {
                            "reason": reason, "label": fact.get("label")}
                        still_pending.append(q)
                response = {"ok": True, "designated": newly_committed,
                            "cell_facts": facts,
                            "advisory_consumers": advisory or None,
                            "designated_results_total":
                                len(state.designated_results)}
                if confirming and newly_committed:
                    response["alternatives_considered"] = alt_facts
                if still_pending:
                    response["pending_confirmation"] = [
                        {"cell": q,
                         "label": state.pending_designated_results[q]["label"]}
                        for q in still_pending]
                    response["note"] = (
                        "%d Zelle(n) sind PENDING, noch NICHT als "
                        "Endergebnis übernommen: %s. Echtes Zeilen-Label "
                        "oben in pending_confirmation — passt es zu Deiner "
                        "Begründung? Rufe designate_result ERNEUT mit "
                        "genau dieser/diesen Zelle(n) auf, um zu "
                        "bestätigen, oder wähle eine andere Zelle."
                        % (len(still_pending), ", ".join(still_pending)))
                return response
            for q in qualified:
                if q not in state.designated_results:
                    state.designated_results.append(q)
            return {"ok": True, "designated": qualified, "cell_facts": facts,
                    "advisory_consumers": advisory or None,
                    "designated_results_total": len(state.designated_results)}

        if name == ACTION_RECORD_FINDING:
            description = (args.get("description") or "").strip()
            override_reason = (args.get("override_reason") or "").strip()
            if not description:
                return self._reject(
                    "missing_description",
                    message="description fehlt." + _ARGUMENT_SHAPE_RETRY_HINT)
            scope = args.get("scope")
            if scope not in ("kalkulation", "blatt"):
                return self._reject(
                    "missing_scope", allowed=["kalkulation", "blatt"],
                    message=("scope angeben: betrifft der Defekt die "
                             "Rechenlogik ('kalkulation') oder nur die Datei "
                             "('blatt')?" + _ARGUMENT_SHAPE_RETRY_HINT))
            cells = []
            for cell in (args.get("cells") or []):
                cell = str(cell).strip()
                if not re.match(r"^(?:'[^'!]{1,60}'!|[\w.ÄÖÜäöüß ]{1,40}!)?"
                                r"[A-Za-z]{1,3}[0-9]+$", cell):
                    return self._reject(
                        "invalid_cell_address", cell=cell[:40],
                        message=("Zelladresse ungültig: %s." % cell[:40]
                                + _ARGUMENT_SHAPE_RETRY_HINT))
                cells.append(cell)
            prior_conflicts = []
            if cells:
                def _qualify(address):
                    facts = self.tools.cell_facts(address, state.open_table)
                    if facts.get("ok"):
                        return "%s!%s" % (facts["sheet"], facts["cell"])
                    if "!" in address:
                        return address
                    return ("%s!%s" % (state.open_table, address)
                           if state.open_table else address)
                wanted_impact = "ja" if scope == "kalkulation" else "nein"
                qualified_cells = {_qualify(c) for c in cells}
                matching = [t for t in self.state.impact_traces
                           if t["cell"] in qualified_cells]
                if not any(t["impact"] == wanted_impact for t in matching):
                    if any(t["impact"] == "unklar" for t in matching):
                        return self._reject(
                            "trace_impact_unklar",
                            message=("trace_impact antwortete 'unklar' für "
                                     "diese Zelle(n) — das ist KEIN Beweis "
                                     "für scope='%s'. Nicht als harmlos "
                                     "einstufen." % scope))
                    if matching:
                        observed = matching[0]["impact"]
                        opposite = "blatt" if scope == "kalkulation" else "kalkulation"
                        return self._reject(
                            "trace_impact_contradicts_scope",
                            message=("trace_impact antwortete '%s' für diese "
                                     "Zelle(n) — das stützt scope='%s', nicht "
                                     "scope='%s'." % (observed, opposite, scope)))
                    return self._reject(
                        "trace_impact_required",
                        message=("Rufe VOR record_finding mit scope='%s' "
                                 "trace_impact genau für diese Zelle(n) auf "
                                 "— die Wirkung entscheidet der "
                                 "Formelgraph, nicht Gefühl." % scope))
                if scope == "kalkulation" and self.state.designated_results:
                    def _requote(qualified):
                        sheet, _, cell = qualified.rpartition("!")
                        return "'%s'!%s" % (sheet, cell)
                    real_checks = [
                        self.tools.trace_impact(
                            cell=_requote(q),
                            result_cells=self.state.designated_results)
                        for q in qualified_cells]
                    if not any(r.get("ok") and r.get("impact") == "ja"
                              for r in real_checks):
                        return self._reject(
                            "trace_impact_target_not_designated_result",
                            designated_results=list(self.state.designated_results),
                            message=(
                                "Die zitierte(n) Zelle(n) erreichen "
                                "nachweislich KEINES der benannten "
                                "Endergebnisse (%s) — auch wenn ein "
                                "früherer trace_impact-Aufruf 'ja' zu "
                                "einer ANDEREN Zielzelle ergab, ist das "
                                "kein Beweis für scope='kalkulation' am "
                                "echten Endergebnis. Rufe trace_impact "
                                "erneut auf, diesmal GENAU gegen die "
                                "benannten Endergebnisse als result_cells."
                                % ", ".join(self.state.designated_results)))
            prior_conflicts = []
            if scope == "kalkulation":
                for q in sorted(qualified_cells):
                    prior = self._prior_disposal_for(q)
                    if (prior and prior.get("matched")
                            and not prior.get(
                                "hypothesis_reproduces_target_formula")):
                        prior_conflicts.append({
                            "cell": q, "prior_check": prior.get("check"),
                            "prior_expression": prior.get("expression"),
                            "prior_matched": True,
                        })
            if prior_conflicts and not override_reason:
                names = ", ".join(
                    "%s (bereits geprüft als '%s' mit %s, Treffer)"
                    % (c["cell"], c["prior_check"], c["prior_expression"])
                    for c in prior_conflicts)
                return self._reject(
                    "prior_disposal_conflict_unaddressed",
                    prior_disposal_conflicts=prior_conflicts,
                    message=(
                        "Widerspruch zur eigenen Evidenz: %s. Dieser Lauf "
                        "hat bereits einen echten calculate()-Treffer auf "
                        "genau dieser Zelle/diesem Check erzielt — ein "
                        "scope='kalkulation'-Befund auf derselben Zelle "
                        "braucht override_reason, der konkret erklärt, "
                        "warum der frühere Treffer trotzdem nicht zählt "
                        "(z.B.: der Treffer testete nur die Zelle gegen "
                        "ihre eigene — bereits falsche — Formel, keine "
                        "unabhängige Rechenlogik). Ein bloßes Wiederholen "
                        "der Behauptung genügt nicht." % names))
            if cells and scope == "kalkulation":
                for cell in cells:
                    facts = self.tools.cell_facts(cell, state.open_table)
                    if not facts.get("ok") or facts.get("type") == "error":
                        continue
                    qualified = "%s!%s" % (facts["sheet"], facts["cell"])
                    if self._prior_disposal_for(qualified) is None:
                        return self._reject(
                            "calculate_required_for_finding",
                            cell=qualified,
                            message=(
                                "%s enthält selbst keinen sichtbaren "
                                "Fehlerwert — bevor ein Kalkulationsbefund "
                                "für diese Zelle dokumentiert wird, muss "
                                "mindestens ein calculate()-Aufruf auf "
                                "GENAU dieser Zelle einen echten Treffer "
                                "erzielt haben (Übereinstimmung ODER "
                                "Abweichung) — ein reiner Werkzeugfehler "
                                "(invalid_expression/cells_not_numeric) "
                                "zählt nicht." % qualified))
                    prior = self._prior_disposal_for(qualified)
                    if (prior and not prior.get("matched")
                            and not prior.get("target_is_input")
                            and prior.get("divergence_unrelated_to_target_formula")
                            and not override_reason):
                        return self._reject(
                            "finding_based_on_unrelated_hypothesis",
                            cell=qualified,
                            real_target_formula=prior.get("target_formula"),
                            message=(
                                "Die einzige Prüfung von %s war eine "
                                "Abweichung gegen '%s' — ein Ausdruck, der "
                                "KEINE Zelle der echten Formel (%s) "
                                "referenziert. Das beweist nichts über die "
                                "Zielzelle, nur dass Deine Hypothese "
                                "unabhängig von der echten Formel war. "
                                "Prüfe die echte Formel (oder ihre "
                                "Herleitung aus dem Zeilenlabel) direkt, "
                                "bevor Du dies als Kalkulationsbefund "
                                "festhältst — oder nenne override_reason, "
                                "falls Du unabhängig davon bereits weisst, "
                                "dass die echte Formel falsch ist."
                                % (qualified, prior.get("expression"),
                                   prior.get("target_formula"))))
            if cells and _CIRCULAR_CLAIM_RE.search(description):
                for cell in cells:
                    check = self.tools.is_self_referential(cell, state.open_table)
                    if check.get("ok") and not check["self_referential"]:
                        real = self.tools.cell_facts(cell, state.open_table)
                        return self._reject(
                            "circular_reference_claim_unverified",
                            cell=check["cell"],
                            real_formula=real.get("formula"),
                            message=(
                                "%s referenziert sich in seiner eigenen "
                                "Formel NICHT selbst — die tatsächliche "
                                "Formel ist %s. Das ist keine zirkuläre "
                                "Referenz." % (check["cell"],
                                              real.get("formula"))))
            cited_cell_facts = [self.tools.cell_facts(c, state.open_table)
                                for c in cells]
            origin_qualified = {
                "%s!%s" % (f["sheet"], f["cell"])
                for f in cited_cell_facts if f.get("ok")}
            impact_values = []
            impact_values_rejected = []
            for raw in (args.get("impact_values") or []):
                if not isinstance(raw, dict):
                    impact_values_rejected.append(
                        {"entry": str(raw)[:60], "reason": "not_an_object"})
                    continue
                impact_cell = str(raw.get("cell") or "").strip()
                impact_expr = str(raw.get("corrected_expression") or "").strip()
                if not impact_cell or not impact_expr:
                    impact_values_rejected.append({
                        "entry": (impact_cell or impact_expr)[:60],
                        "reason": "missing_cell_or_expression"})
                    continue
                impact_facts = self.tools.cell_facts(impact_cell, state.open_table)
                if not impact_facts.get("ok"):
                    impact_values_rejected.append(
                        {"entry": impact_cell[:60], "reason": "unknown_cell"})
                    continue
                computed = self.tools.calculate(
                    sheet=impact_facts["sheet"], expression=impact_expr,
                    corrected_values=state.corrected_values)
                if not computed.get("ok"):
                    impact_values_rejected.append({
                        "entry": impact_cell[:60],
                        "reason": "expression_unevaluable",
                        "detail": computed.get("message") or computed.get("error")})
                    continue
                impact_qualified = "%s!%s" % (impact_facts["sheet"],
                                              impact_facts["cell"])
                entry = {
                    "cell": impact_qualified,
                    "label": impact_facts.get("label"),
                    "current_value": impact_facts.get("value"),
                    "corrected_expression": impact_expr[:200],
                    "corrected_value": computed.get("computed")}
                if impact_qualified in origin_qualified:
                    shape = self.tools.classify_correction_shape(
                        impact_facts["sheet"], impact_facts["cell"], impact_expr)
                    if shape:
                        entry["error_type"] = shape["error_type"]
                        entry["error_type_label"] = error_types.ERROR_TYPES.get(
                            shape["error_type"], {}).get("label_de")
                    range_containment = self.tools._range_self_containment_evidence(
                        impact_facts["sheet"], impact_facts["cell"])
                    computed_value = computed.get("computed")
                    if (range_containment
                            and isinstance(computed_value, (int, float))
                            and not isinstance(computed_value, bool)
                            and abs(float(computed_value)
                                    - range_containment["raw_range_sum"])
                                <= TOLERANCE
                            and not override_reason):
                        subtotal_desc = "; ".join(
                            "%s (%s) = %s" % (item["cell"], item["range"],
                                              item["value"])
                            for item in range_containment["subtotal_cells"])
                        return self._reject(
                            "range_self_containment_contradicted",
                            cell=impact_qualified,
                            message=(
                                "%s korrigiert %s auf die ROHE, ungeteilte "
                                "Summe des Bereichs %s (%s) — aber dieser "
                                "Bereich enthält bereits eigene Teilsummen-"
                                "Zeilen, die einen Teil davon erneut "
                                "aufsummieren: %s. Die Teilung durch %s im "
                                "echten Wert (%s) ist deshalb KEINE "
                                "Formel-Schwäche, sondern eine fachlich "
                                "korrekte Doppelzählungs-Korrektur — Deine "
                                "vorgeschlagene 'Korrektur' würde diese "
                                "Doppelzählung wieder einführen, nicht "
                                "beheben. Ziehe den Befund zurück, oder "
                                "nenne override_reason mit einem konkreten "
                                "Grund, warum die Teilsummen NICHT bereits "
                                "Teile des Bereichs abdecken (z.B. eine "
                                "unabhängig bestätigte, andersartige "
                                "fachliche Absicht)."
                                % (impact_expr[:80], impact_qualified,
                                   range_containment["range"],
                                   range_containment["raw_range_sum"],
                                   subtotal_desc, range_containment["divisor"],
                                   range_containment["target_value"])))
                impact_values.append(entry)
            impact_reason = (
                args.get("impact_undeterminable_reason") or "").strip()
            if cells and scope == "kalkulation":
                needs_correction = []
                for cell in cells:
                    facts = self.tools.cell_facts(cell, state.open_table)
                    if facts.get("ok") and facts.get("type") != "error":
                        needs_correction.append(_qualify(cell))
                accepted_cells = {iv["cell"] for iv in impact_values}
                if (needs_correction
                        and not (accepted_cells & set(needs_correction))
                        and not impact_reason):
                    return self._reject(
                        "impact_values_required_for_finding",
                        cells=needs_correction,
                        message=(
                            "scope='kalkulation' braucht mindestens einen "
                            "ECHTEN impact_values-Eintrag, der GENAU EINE "
                            "der genannten Zellen (%s) korrigiert -- "
                            "'diese Formel ist falsch' allein genügt "
                            "nicht mehr, der richtige Wert muss "
                            "mitberechnet werden (nachgerechnet aus "
                            "ECHTEN Nachbarzellen, nie geraten). Lässt "
                            "sich der korrekte Wert ehrlich nicht "
                            "bestimmen, erkläre das in "
                            "impact_undeterminable_reason statt den "
                            "Befund ganz aufzugeben."
                            % ", ".join(needs_correction)))
            finding_id = state.next_finding_id
            state.next_finding_id += 1
            finding = {"id": finding_id,
                       "description": description[:_MAX_NOTE_CHARS],
                       "scope": scope, "cells": cells,
                       "cited_cell_facts": cited_cell_facts,
                       "prior_disposal_conflicts": prior_conflicts,
                       "override_reason": (override_reason[:_MAX_NOTE_CHARS]
                                          if override_reason else None),
                       "impact_values": impact_values,
                       "impact_values_rejected": impact_values_rejected or None,
                       "impact_undeterminable_reason": (
                           impact_reason[:_MAX_NOTE_CHARS] if impact_reason
                           else None)}
            for entry in impact_values:
                state.corrected_values[entry["cell"]] = {
                    "value": entry["corrected_value"],
                    "reason": entry["corrected_expression"],
                    "from_finding": finding_id,
                    "error_type": entry.get("error_type"),
                    "error_type_label": entry.get("error_type_label"),
                }
            if state.status == STATUS_INVENTORY:       # cross phase
                state.cross_findings.append(finding)
                return {"ok": True, "phase": "querbezuege", "scope": scope,
                        "finding_id": finding_id,
                        "findings": len(state.cross_findings),
                        "cited_cell_facts": cited_cell_facts,
                        "prior_disposal_conflicts": prior_conflicts or None,
                        "impact_values": impact_values or None,
                        "impact_values_rejected": impact_values_rejected or None}
            record = state.table(state.open_table)
            record["findings"].append(finding)
            return {"ok": True, "sheet": state.open_table,
                    "scope": scope,
                    "finding_id": finding_id,
                    "findings": len(record["findings"]),
                    "table_status": table_status(record),
                    "cited_cell_facts": cited_cell_facts,
                    "prior_disposal_conflicts": prior_conflicts or None,
                    "impact_values": impact_values or None,
                    "impact_values_rejected": impact_values_rejected or None}

        if name == ACTION_RETRACT_FINDING:
            raw_id = args.get("finding_id")
            try:
                finding_id = int(raw_id)
            except (TypeError, ValueError):
                return self._reject(
                    "missing_finding_id",
                    message=("finding_id (die Zahl aus der Antwort des "
                              "ursprünglichen record_finding-Aufrufs) fehlt "
                              "oder ist keine Zahl." + _ARGUMENT_SHAPE_RETRY_HINT))
            reason = (args.get("reason") or "").strip()
            if not reason:
                return self._reject(
                    "missing_reason",
                    message="reason fehlt." + _ARGUMENT_SHAPE_RETRY_HINT)
            located = state.find_finding(finding_id)
            if located is None:
                return self._reject(
                    "finding_not_found", finding_id=finding_id,
                    message=("Kein Befund mit finding_id=%d gefunden — die "
                              "id kommt aus der Antwort des ursprünglichen "
                              "record_finding-Aufrufs, nicht erfunden."
                              % finding_id))
            finding_sheet, finding = located
            if finding.get("retracted"):
                return self._reject(
                    "finding_already_retracted", finding_id=finding_id,
                    message="Dieser Befund wurde bereits zurückgenommen.")
            corroboration = None
            finding_cells = finding.get("cells") or []
            finding_description = finding.get("description") or ""
            if finding_cells and _CIRCULAR_CLAIM_RE.search(finding_description):
                for cell in finding_cells:
                    check = self.tools.is_self_referential(cell, finding_sheet)
                    if check.get("ok") and not check["self_referential"]:
                        corroboration = {
                            "kind": "circular_claim_disproven",
                            "cell": check["cell"],
                        }
                        break
            if corroboration is None and finding_cells:
                for cell in finding_cells:
                    facts = self.tools.cell_facts(cell, finding_sheet)
                    if not facts.get("ok"):
                        continue
                    qualified = "%s!%s" % (facts["sheet"], facts["cell"])
                    prior = self._prior_disposal_for(qualified)
                    if (prior and prior.get("matched")
                            and not prior.get(
                                "hypothesis_reproduces_target_formula")
                            and not prior.get("formula_shape_caveat")
                            and not prior.get("formula_shape_partial_match")):
                        corroboration = {
                            "kind": "recheck_matched", "cell": qualified,
                            "check": prior.get("check"),
                            "expression": prior.get("expression"),
                        }
                        break
            if corroboration is None and finding_cells:
                for cell in finding_cells:
                    facts = self.tools.cell_facts(cell, finding_sheet)
                    if not facts.get("ok"):
                        continue
                    hit = self._extra_reference_shares_row_label(
                        facts["sheet"], facts["cell"])
                    if hit:
                        corroboration = {
                            "kind": "extra_reference_same_category",
                            "cell": "%s!%s" % (facts["sheet"], facts["cell"]),
                            "extra_cell": hit["extra_cell"],
                            "extra_label": hit["extra_label"],
                            "own_label": hit["own_label"],
                        }
                        break
            if corroboration is None:
                return self._reject(
                    "retraction_unverified", finding_id=finding_id,
                    cells=finding_cells,
                    message=(
                        "Rücknahme braucht denselben mechanischen Beleg, "
                        "den record_finding selbst schon verlangt: entweder "
                        "widerlegt is_self_referential die ursprüngliche "
                        "Zirkularitäts-Behauptung, oder ein NEUER "
                        "calculate()-Aufruf auf einer der zitierten Zellen "
                        "trifft jetzt (matched), oder der zusätzliche Term "
                        "einer als 'Strukturbruch' gemeldeten Zelle liegt in "
                        "einer Zeile, deren Beschriftung dieselbe Kategorie "
                        "trägt wie die gemeldete Zeile selbst (Beleg: "
                        "legitime Verrechnung, kein Fehler). Eine reine "
                        "Meinungsänderung genügt nicht — der ursprüngliche "
                        "Befund bleibt bestehen, bis einer der drei Belege "
                        "vorliegt. Ein Treffer mit formula_shape_caveat "
                        "(Zufallstreffer möglich, da der Ausdruck auf KEINE "
                        "Zelle der tatsächlichen Formel verweist) oder "
                        "formula_shape_partial_match (nur teilweise "
                        "überlappender Bereich, trifft nur weil der "
                        "fehlende Term zufällig klein genug für die "
                        "Toleranz ist) zählt dafür NICHT — ebenso wenig ein "
                        "Treffer, der nur die eigene (bereits fragliche) "
                        "Formel der Zielzelle reproduziert "
                        "(hypothesis_reproduces_target_formula)."))
            finding["retracted"] = True
            finding["retracted_reason"] = reason[:_MAX_NOTE_CHARS]
            finding["retraction_evidence"] = corroboration
            for key in [k for k, v in state.corrected_values.items()
                       if v.get("from_finding") == finding_id]:
                del state.corrected_values[key]
            response = {"ok": True, "finding_id": finding_id,
                        "sheet": finding_sheet,
                        "retracted_reason": finding["retracted_reason"],
                        "corroboration": corroboration}
            if finding_sheet:
                record = state.table(finding_sheet)
                response["table_status"] = table_status(
                    record, state.cited_cells_for_sheet(finding_sheet))
            return response

        if name == ACTION_CLOSE_TABLE:
            record = state.table(state.open_table)
            residue_reason = (args.get("residue_reason") or "").strip()
            grading = self._grade_table_close(
                state.open_table, record, residue_reason=residue_reason)
            if not grading["ok"]:
                return grading
            role_coverage = grading["role_coverage"]

            table_report_accepted, table_report_rejected = (
                self._grade_table_report_entries(
                    args.get("table_report"), default_sheet=state.open_table))
            if table_report_accepted:
                record.setdefault("table_report", []).extend(
                    table_report_accepted)

            record["closed"] = True
            record["closed_at"] = time.time()
            if residue_reason:
                record["residue_reason"] = residue_reason
            sheet, state.open_table = state.open_table, None
            state.status = STATUS_INVENTORY
            response = {"ok": True, "sheet": sheet,
                        "table_status": table_status(
                            record, state.cited_cells_for_sheet(sheet)),
                        "role_coverage": role_coverage}
            if residue_reason:
                response["residue_reason_recorded"] = residue_reason
            if table_report_accepted or table_report_rejected:
                response["table_report_accepted"] = len(table_report_accepted)
                if table_report_rejected:
                    response["table_report_rejected"] = table_report_rejected
            if state.request.get("plan_driven_coverage"):
                cluster_advisory = self._label_cluster_advisory(sheet, record)
                if cluster_advisory:
                    response["label_cluster_advisory"] = cluster_advisory
            return response

        if name == ACTION_REOPEN_TABLE:
            sheet = args.get("sheet")
            reason = (args.get("reason") or "").strip()
            if not reason:
                return self._reject("missing_reason")
            if sheet not in state.sheet_names:
                return self._reject("unknown_sheet", available=state.sheet_names)
            if sheet in state.reopened_sheets:
                return self._reject(
                    "sheet_already_reopened_once", sheet=sheet,
                    message=("Dieses Blatt wurde in dieser Prüfung bereits "
                             "einmal wiedereröffnet — ein zweites Mal ist "
                             "nicht vorgesehen."))
            record = state.tables.get(sheet)
            if not record or not record.get("closed"):
                return self._reject(
                    "table_not_closed", sheet=sheet,
                    message=("Nur ein bereits geschlossenes Blatt kann "
                             "wiedereröffnet werden — ein nur notiertes "
                             "Blatt lässt sich direkt mit open_table "
                             "erneut öffnen."))
            record["closed"] = False
            record["closed_at"] = None
            record.pop("plan_exempt", None)
            state.reopened_sheets[sheet] = reason[:_MAX_NOTE_CHARS]
            return {"ok": True, "sheet": sheet, "reopened": True,
                    "reason": reason[:_MAX_NOTE_CHARS]}

        if name == ACTION_RECORD_ABSTENTION:
            reason = (args.get("reason") or "").strip()
            if not reason:
                return self._reject(
                    "missing_reason",
                    message="reason fehlt." + _ARGUMENT_SHAPE_RETRY_HINT)
            entry = {"reason": reason}
            _sheet_raw = str(args.get("sheet") or "")
            sheet_arg = _sheet_raw if _sheet_raw.strip() else ""
            cells_arg = [str(c) for c in (args.get("cells") or []) if str(c).strip()]
            group_ids_arg = [str(g).strip() for g in (args.get("group_ids") or [])
                             if str(g).strip()]
            if group_ids_arg:
                if not sheet_arg:
                    return self._reject(
                        "missing_sheet_for_group_ids",
                        message=("group_ids braucht sheet, um die Rollen "
                                 "zuzuordnen." + _ARGUMENT_SHAPE_RETRY_HINT))
                real_groups = {g["signature_id"]: g
                               for g in self.tools.groups_of(sheet_arg)}
                valid = [g for g in group_ids_arg if g in real_groups]
                if valid and _EXTERNAL_CLAIM_RE.search(reason):
                    not_external = []
                    for g in valid:
                        sample_cell = real_groups[g].get("sample_cell")
                        formula = (self.tools._formula_of(sheet_arg, sample_cell)
                                  if sample_cell else None)
                        if not dependency_graph._EXTERNAL_RE.search(formula or ""):
                            not_external.append(g)
                    if not_external:
                        return self._reject(
                            "abstention_external_claim_unverified",
                            groups=not_external,
                            message=(
                                "Die Begründung nennt eine externe "
                                "Querbeziehung, aber die echte Formel von "
                                "%s enthält keinen externen Bezug — das "
                                "ist keine externe Referenz. Entweder die "
                                "echte Begründung nennen oder andere, "
                                "tatsächlich externe Rollen zitieren."
                                % ", ".join(not_external)))
                if valid:
                    entry["group_ids"] = valid[:40]
            default_sheet = sheet_arg or state.open_table
            rejected_cells = []
            accepted_cells = []
            for cell in cells_arg:
                facts = self.tools.cell_facts(cell, default_sheet)
                if not facts.get("ok"):
                    rejected_cells.append({"cell": cell, "reason": "invalid_cell"})
                    continue
                if facts.get("type") in ("error", "blank"):
                    accepted_cells.append(cell)
                    continue
                qualified = "%s!%s" % (facts["sheet"], facts["cell"])
                formula = self.tools._formula_of(facts["sheet"], facts["cell"])
                if formula and dependency_graph._EXTERNAL_RE.search(formula):
                    accepted_cells.append(cell)
                    continue
                if (facts.get("type") == "number"
                        and self.tools._column_role(
                            facts["sheet"], facts["cell"]) != "sequence_index"
                        and not (set(state.calculate_rejection_history.get(
                            qualified, {})) & _ABSTENTION_LANDING_EXEMPT_CODES)
                        and self._prior_disposal_for(qualified) is None):
                    rejected_cells.append({
                        "cell": qualified,
                        "reason": "abstention_unverified_no_landed_test",
                        "message": (
                            "%s enthält eine echte, numerische Formel, "
                            "aber es liegt noch KEIN gelandetes "
                            "calculate()-Ergebnis dafür vor (weder Treffer "
                            "noch Abweichung) — nur ein Versuch, der einen "
                            "Werkzeugfehler ergab. Rufe calculate() mit "
                            "einem korrigierten Ausdruck erneut auf, bis "
                            "ein echtes Ergebnis landet, bevor Du Dich hier "
                            "enthältst." % qualified)})
                    continue
                if qualified not in state.attempted_calculate_targets:
                    count = state.abstention_rejection_history.get(qualified, 0) + 1
                    state.abstention_rejection_history[qualified] = count
                    rejection = {
                        "cell": qualified,
                        "reason": "calculate_attempt_required_for_abstention",
                        "message": (
                            "%s wurde nie per calculate() versucht — der "
                            "Wert ist geladen und normal verwendbar. Rufe "
                            "zuerst calculate() für eine Formel auf, die "
                            "diese Zelle als Eingabe oder Ziel nutzt (jedes "
                            "Ergebnis zählt: Treffer, Abweichung, oder auch "
                            "ein Werkzeugfehler zeigt zumindest den echten "
                            "Wert/die echte Formel), bevor Du Dich hier "
                            "enthältst." % qualified)}
                    if count > 1:
                        rejection["repeat_rejection_note"] = (
                            "Das ist bereits der %d. Versuch, %s ohne "
                            "vorherigen calculate()-Versuch zu enthalten — "
                            "ein einziger calculate()-Aufruf, der diese "
                            "Zelle als Eingabe oder Ziel nutzt (auch ein "
                            "abgelehnter Versuch zählt), genügt."
                            % (count, qualified))
                    rejected_cells.append(rejection)
                    continue
                accepted_cells.append(cell)
            if cells_arg and not accepted_cells:
                return self._reject(
                    "abstention_nothing_accepted",
                    cells_rejected=rejected_cells,
                    message=(
                        "Keine der %d zitierten Zellen konnte enthalten "
                        "werden — jede einzelne braucht entweder einen "
                        "bereits gelandeten calculate()-Versuch oder einen "
                        "der anerkannten Ausnahmegründe (siehe "
                        "cells_rejected für die genauen Gründe je Zelle)."
                        % len(cells_arg)))
            if default_sheet:
                entry["sheet"] = default_sheet
            if accepted_cells:
                entry["cells"] = accepted_cells[:40]
            state.abstentions.append(entry)
            result = {"ok": True, "recorded": reason[:200]}
            if rejected_cells:
                result["cells_rejected"] = rejected_cells
            return result

        if name == ACTION_REQUEST_USER:
            question = (args.get("question") or "").strip()
            if not question:
                return self._reject("missing_question")
            if state.request.get("batch_scope") is not None:
                return self._reject(
                    "no_user_available_in_batched_run",
                    message=("Dieser Durchlauf ist Teil eines mehrteiligen "
                             "Batch-Laufs ohne Nutzer, der mitten im Lauf "
                             "antworten könnte. Betrifft die Frage, welche "
                             "Blätter jetzt geprüft werden oder wann die "
                             "Querbezugs-Phase beginnt: das entscheidet "
                             "batch_scope automatisch — einfach mit den "
                             "verbleibenden Blättern in DIESEM batch_scope "
                             "weiterarbeiten. Betrifft sie eine echte "
                             "fachliche Mehrdeutigkeit: record_abstention "
                             "mit Begründung verwenden, das hält den Lauf "
                             "nicht an und wird im Endbericht sichtbar."))
            options = [str(option) for option in (args.get("options") or [])]
            state.pending_question = {"question": question, "options": options}
            state.status = STATUS_AWAITING_USER
            return {"ok": True, "stopped": "awaiting_user"}

        if name == ACTION_FINALIZE:
            allowed = state.coverage_complete() or (
                not state.sheet_names
                and (state.blocking_issues or state.abstentions))
            if not allowed:
                return self._reject(
                    "coverage_incomplete", unvisited=state.unvisited(),
                    message=("Jedes Blatt braucht einen Ausgang: geprüft und "
                             "geschlossen, oder begründet notiert."))
            def _normalize_qualified(address, default_sheet=None):
                text = str(address).strip()
                sheet_part, sep, cell_part = text.rpartition("!")
                if not sep:
                    if default_sheet:
                        sheet_part, cell_part = default_sheet, text
                    else:
                        return text.upper()
                return "%s!%s" % (sheet_part.strip().strip("'\"").upper(),
                                  cell_part.strip().upper())
            cross_unresolved = unresolved_cross_targets(state.cross_checks)
            if cross_unresolved:
                cited = state.cited_cross_cells()
                still_open = sorted(t for t in cross_unresolved
                                    if _normalize_qualified(t) not in cited)
                if still_open:
                    return self._reject(
                        "unresolved_cross_target_needs_resolution",
                        cells=still_open,
                        message=("Diese blattübergreifenden Zielzelle(n) "
                                 "sind abgewichen und wurden nie aufgelöst: "
                                 "%s. Eine Notiz oder freie "
                                 "Urteilsbegründung allein genügt nicht "
                                 "(Regel 2)." % ", ".join(still_open)))
                def _sheet_of(qualified_cell):
                    sheet_part, sep, _cell = str(qualified_cell).rpartition("!")
                    return sheet_part.strip().strip("'\"") if sep else None
                uninspected = sorted(
                    t for t in cross_unresolved
                    if not state.tables.get(_sheet_of(t) or "", {})
                                       .get("formulas_seen"))
                if uninspected:
                    return self._reject(
                        "cross_target_needs_inspection_before_resolution",
                        cells=uninspected,
                        message=("Diese blattübergreifenden Zielzelle(n) "
                                 "wurden per record_finding/"
                                 "record_abstention benannt, aber die "
                                 "Formel der Zielzelle SELBST wurde nie "
                                 "angesehen: %s. Ein bloß benannter "
                                 "Verzicht ohne diesen Blick zählt nicht "
                                 "als Auflösung (Regel 2)." %
                                 ", ".join(uninspected)))
            uncovered_consumers = self._uncovered_correction_consumers()
            if uncovered_consumers:
                named = sorted(uncovered_consumers)[:20]
                detail = "; ".join(
                    "%s (hängt von %s ab)" % (
                        cell, ", ".join(uncovered_consumers[cell][:3]))
                    for cell in named)
                return self._reject(
                    "uncorrected_consumer_needs_recheck",
                    cells=named,
                    message=(
                        "Diese Zelle(n) lesen (direkt oder über mehrere "
                        "Formelschritte) eine bereits als falsch "
                        "nachgewiesene und korrigierte Zelle, wurden aber "
                        "NIE gegen den korrigierten Wert neu geprüft: %s. "
                        "Ein früherer Treffer aus der Zeit VOR der "
                        "Korrektur zählt nicht — ruf calculate() erneut "
                        "für diese Zelle(n) auf (der korrigierte Wert wird "
                        "automatisch als Eingabe verwendet, sichtbar an "
                        "corrected_inputs_used) und trage das Ergebnis "
                        "ehrlich in table_report ein, oder erkläre per "
                        "record_finding/record_abstention, warum sie "
                        "unverändert bleiben." % detail))
            if state.designated_results:
                drifted = {}
                slice_outcome = self.tools.slice_from(state.designated_results)
                if slice_outcome.get("ok"):
                    on_slice = set(slice_outcome["cells"])
                    cross_verified = {
                        d["target_cell"] for d in state.cross_checks
                        if d.get("matched") and not d.get("exploratory")}
                    for sheet_name, table in state.tables.items():
                        exempt = table.get("plan_exempt") or {}
                        if not exempt.get("provisional"):
                            continue
                        same_table_verified = {
                            d["target_cell"] for d in table.get("disposals", [])
                            if d.get("matched") and not d.get("exploratory")}
                        hits = sorted(
                            address for address in exempt.get("cells", [])
                            if "%s!%s" % (sheet_name, address) in on_slice
                            and address not in same_table_verified
                            and "%s!%s" % (sheet_name, address) not in cross_verified)
                        if hits:
                            drifted[sheet_name] = hits
                if drifted:
                    return self._reject(
                        "plan_exemption_unverified",
                        sheets=sorted(drifted),
                        cells={s: c[:10] for s, c in list(drifted.items())[:5]},
                        message=(
                            "Diese Regionen wurden nur VORLÄUFIG ausgenommen "
                            "(damals las kein Blatt sie, ein Endergebnis war "
                            "noch nicht benannt) — inzwischen liegen sie auf "
                            "dem Weg zum benannten Endergebnis, und wurden "
                            "noch nicht mit einem echten calculate()-Treffer "
                            "bestätigt: %s. Prüfe GENAU diese Zellen mit "
                            "calculate (ein qualifizierter Querbezug "
                            "funktioniert auch auf ein bereits geschlossenes "
                            "Blatt); der Rest des Plans bleibt gültig."
                            % "; ".join("%s: %s" % (s, ", ".join(c[:8]))
                                        for s, c in sorted(drifted.items()))))
            if state.status == STATUS_TABLE_OPEN:
                return self._reject("table_still_open",
                                    open_table=state.open_table)
            verdict = args.get("verdict")
            if verdict not in STATUS_SEVERITY:
                return self._reject("invalid_verdict",
                                    allowed=sorted(STATUS_SEVERITY))
            reason = (args.get("verdict_reason") or "").strip()
            if not reason:
                return self._reject("missing_verdict_reason")
            self.assessment_note = args.get("assessment_note")
            self.agent_verdict = verdict
            self.agent_verdict_reason = reason[:_MAX_NOTE_CHARS]
            self.computed_verdict = state.compute_verdict()
            if (state.request.get("review_enabled")
                    and state.review_status != "done"
                    and not state.request.get("review_pass")):
                state.review_status = "pending"
                return {"ok": True, "pending_review": True,
                        "provisional_verdict": (
                            verdict if STATUS_SEVERITY[verdict]
                            >= STATUS_SEVERITY[self.computed_verdict]
                            else self.computed_verdict),
                        "message": ("Alle Blätter haben einen Ausgang und "
                                    "alle Querbezüge sind aufgelöst — bevor "
                                    "der Bericht endgültig wird, prüft eine "
                                    "unabhängige Zweitprüfung das Ergebnis "
                                    "mit frischem Blick. finalize_report "
                                    "wird danach automatisch wieder "
                                    "möglich.")}
            summary_raw = args.get("report_summary")
            accepted = {"headline": [], "header": {}, "sheet_groups": [],
                       "calculation_chain": [], "cross_table_report": []}
            rejected = {"headline_rejected": [], "header_rejected": [],
                       "sheet_groups_rejected": [],
                       "calculation_chain_rejected": [],
                       "cross_table_report_rejected": []}
            if isinstance(summary_raw, dict):
                for entry in (summary_raw.get("headline") or []):
                    if not isinstance(entry, dict):
                        continue
                    caption = (entry.get("caption") or "").strip()
                    cells_in = entry.get("cells") or []
                    if not caption or not cells_in:
                        rejected["headline_rejected"].append(
                            {"cells": cells_in,
                             "reason": "missing_caption_or_cells"})
                        continue
                    resolved = [f for f in
                               (self.tools.cell_facts(str(c)) for c in cells_in)
                               if f.get("ok")]
                    if not resolved:
                        rejected["headline_rejected"].append(
                            {"cells": cells_in, "reason": "no_resolvable_cell"})
                        continue
                    for fact in resolved:
                        qualified = "'%s'!%s" % (fact["sheet"], fact["cell"])
                        if qualified in state.designated_results:
                            continue
                        if state.request.get("designate_result_confirm"):
                            if qualified not in state.pending_designated_results:
                                state.pending_designated_results[qualified] = {
                                    "reason": caption, "label": fact.get("label")}
                                continue
                            state.pending_designated_results.pop(qualified, None)
                        state.designated_results.append(qualified)
                    mismatched = [
                        "%s!%s" % (f["sheet"], f["cell"]) for f in resolved
                        if label_caption_mismatch(caption, f.get("label"),
                                                  f.get("label_parts"))]
                    accepted["headline"].append({
                        "cells": resolved, "caption": caption[:400],
                        "note": (entry.get("note") or "").strip()[:400] or None,
                        "label_caption_mismatch": mismatched or None,
                    })
                header_raw = summary_raw.get("header")
                if isinstance(header_raw, dict):
                    for field in ("municipality", "period"):
                        entry = header_raw.get(field)
                        if entry is None:
                            continue
                        if not isinstance(entry, dict):
                            rejected["header_rejected"].append(
                                {"field": field, "reason": "not_a_dict"})
                            continue
                        value = (entry.get("value") or "").strip()
                        source_cell = str(entry.get("source_cell") or "").strip()
                        if not value or not source_cell:
                            rejected["header_rejected"].append(
                                {"field": field,
                                 "reason": "missing_value_or_source_cell"})
                            continue
                        fact = self.tools.cell_facts(source_cell)
                        if not fact.get("ok") or fact.get("value") in (None, ""):
                            rejected["header_rejected"].append(
                                {"field": field, "source_cell": source_cell,
                                 "reason": "unresolvable_source_cell"})
                            continue
                        accepted["header"][field] = {
                            "value": value[:120],
                            "source_cell": "%s!%s" % (fact["sheet"], fact["cell"]),
                            "source_label": fact.get("label"),
                        }
                claimed: "set[str]" = set()
                for group in (summary_raw.get("sheet_groups") or []):
                    if not isinstance(group, dict):
                        continue
                    label = (group.get("label") or "").strip()
                    sheets_in = group.get("sheets") or []
                    if not label or not sheets_in:
                        rejected["sheet_groups_rejected"].append(
                            {"sheets": sheets_in,
                             "reason": "missing_label_or_sheets"})
                        continue
                    real, unknown, dup = [], [], []
                    for s in sheets_in:
                        s = str(s).strip()
                        if s not in state.sheet_names:
                            unknown.append(s)
                        elif s in claimed:
                            dup.append(s)
                        else:
                            real.append(s)
                    if not real:
                        rejected["sheet_groups_rejected"].append(
                            {"sheets": sheets_in, "label": label,
                             "reason": "no_new_real_sheet",
                             "unknown": unknown, "duplicate": dup})
                        continue
                    claimed.update(real)
                    entry = {"label": label[:120], "sheets": real}
                    if unknown or dup:
                        entry["dropped"] = {"unknown": unknown,
                                            "duplicate": dup}
                    accepted["sheet_groups"].append(entry)
                graph = self.tools._ensure_graph()
                for entry in (summary_raw.get("calculation_chain") or []):
                    if not isinstance(entry, dict):
                        continue
                    explanation = (entry.get("explanation") or "").strip()
                    from_raw = str(entry.get("from_cell") or "").strip()
                    to_raw = str(entry.get("to_cell") or "").strip()
                    if not explanation or not from_raw or not to_raw:
                        rejected["calculation_chain_rejected"].append({
                            "from_cell": from_raw, "to_cell": to_raw,
                            "reason": "missing_field"})
                        continue
                    from_facts = self.tools.cell_facts(from_raw)
                    to_facts = self.tools.cell_facts(to_raw)
                    if not from_facts.get("ok") or not to_facts.get("ok"):
                        rejected["calculation_chain_rejected"].append({
                            "from_cell": from_raw, "to_cell": to_raw,
                            "reason": "unresolvable_cell"})
                        continue
                    from_qualified = "%s!%s" % (from_facts["sheet"],
                                                from_facts["cell"])
                    to_qualified = "%s!%s" % (to_facts["sheet"],
                                              to_facts["cell"])
                    from_key = dependency_graph.key(from_facts["sheet"],
                                                    from_facts["cell"])
                    to_key = dependency_graph.key(to_facts["sheet"],
                                                  to_facts["cell"])
                    if graph is None or to_key not in graph.dependents.get(
                            from_key, ()):
                        rejected["calculation_chain_rejected"].append({
                            "from_cell": from_qualified,
                            "to_cell": to_qualified,
                            "reason": "not_a_real_direct_dependency"})
                        continue
                    accepted["calculation_chain"].append({
                        "from_cell": from_qualified, "to_cell": to_qualified,
                        "explanation": explanation[:400]})
                cross_accepted, cross_rejected = (
                    self._grade_table_report_entries(
                        summary_raw.get("cross_table_report"),
                        default_sheet=None))
                for entry in cross_accepted:
                    home_sheet = str(entry["cells"][0]).rpartition("!")[0]
                    home_record = state.tables.get(home_sheet)
                    if home_record is None:
                        rejected["cross_table_report_rejected"].append(
                            {"cells": entry["cells"],
                             "reason": "unknown_home_sheet"})
                        continue
                    home_record.setdefault("table_report", []).append(entry)
                    accepted["cross_table_report"].append(entry)
                rejected["cross_table_report_rejected"].extend(cross_rejected)
            if (self.state.corrected_values
                    and not accepted["calculation_chain"]):
                calculation_chain_hint = (
                    "Es gibt mindestens eine korrigierte Zelle "
                    "(RunState.corrected_values), aber report_summary."
                    "calculation_chain wurde nie ausgefüllt — der "
                    "Bürgermeister/Kämmerer sieht dadurch einzelne "
                    "Befunde, aber nie die VOLLSTÄNDIGE Kette bis zum "
                    "Endergebnis. Erwäge, sie nachzutragen.")
            else:
                calculation_chain_hint = None
            if not accepted["header"]:
                header_ack = (args.get("header_acknowledgment") or "").strip()
                if not header_ack:
                    return self._reject(
                        "header_missing",
                        message=(
                            "report_summary.header (Gemeinde-Name und/oder "
                            "Kalkulationszeitraum, mit belegender "
                            "source_cell) fehlt oder wurde abgelehnt "
                            "(header_rejected: %s). Gib es an, oder "
                            "header_acknowledgment mit einem Satz, warum "
                            "keins der beiden im Blatt zu finden war."
                            % (rejected["header_rejected"] or "keins angegeben")))
                self.header_acknowledgment = header_ack[:_MAX_NOTE_CHARS]
            if (accepted["headline"] or accepted["header"]
                    or accepted["sheet_groups"]
                    or accepted["calculation_chain"]
                    or accepted["cross_table_report"]):
                self.report_summary = accepted
            state.overall_verdict = (
                verdict if STATUS_SEVERITY[verdict]
                >= STATUS_SEVERITY[self.computed_verdict]
                else self.computed_verdict)
            state.status = STATUS_FINALIZED
            state.report_ready = True
            if state.request.get("review_pass"):
                state.review_status = "done"
            result = {"ok": True, "overall_verdict": state.overall_verdict,
                     "agent_verdict": verdict,
                     "facts_floor": self.computed_verdict}
            if summary_raw is not None:
                result["report_summary_accepted"] = {
                    k: len(v) for k, v in accepted.items()}
                result.update({k: v for k, v in rejected.items() if v})
            if calculation_chain_hint:
                result["calculation_chain_hint"] = calculation_chain_hint
            if (state.request.get("designate_result_confirm")
                    and state.pending_designated_results):
                result["pending_designated_results"] = [
                    {"cell": q, "reason": v.get("reason"), "label": v.get("label")}
                    for q, v in state.pending_designated_results.items()]
            return result

        raise AssertionError("unreachable action %r" % name)  # pragma: no cover

    _SLOW_ACTION_SECONDS = 10.0

    def _elapsed_prefix(self):
        elapsed = time.time() - (self.run_started_at or time.time())
        return "[%02d:%02d]" % (elapsed // 60, elapsed % 60)

    def _attempt(self, action):
        """Execute one proposed action, with budget + logging."""
        state = self.state
        state.actions_taken += 1
        name = action.get("name") or ""
        started = time.time()
        if action.get("args_error"):
            result = self._reject(
                "tool_protocol_error", kind=action["args_error"],
                instruction=("Argumente müssen ein JSON-Objekt sein; nutze exakt "
                             "die Schemas der erlaubten Aktionen."))
        else:
            result = self._validate_and_execute(name, action.get("args") or {})
        duration = time.time() - started
        args = action.get("args") or {}
        sheet = result.get("sheet") or args.get("sheet") or state.open_table
        if (name == ACTION_OPEN_TABLE and result.get("ok")
                and not result.get("read_only")):
            self._hypothesis_counts = {}
        target_cell = None
        hypothesis_number = None
        if name == ACTION_CALCULATE and result.get("ok") and not result.get("exploratory"):
            target_cell = result.get("target_cell")
            if target_cell:
                prior = self._hypothesis_counts.get(target_cell, 0)
                hypothesis_number = prior + 1
                self._hypothesis_counts[target_cell] = hypothesis_number
        state.action_log.append({
            "action": name,
            "args": args,
            "accepted": bool(result.get("ok")),
            "error": result.get("error") if not result.get("ok") else None,
            "sheet": sheet,
            "timestamp": started,
            "duration": duration,
            "hypothesis_number": hypothesis_number,
        })
        if self.progress and not self.quiet:
            check_name = result.get("check") if name == ACTION_CALCULATE else None
            if hypothesis_number == 2:
                record = state.tables.get(sheet) or {}
                same_target = [d for d in record.get("disposals", [])
                               if d.get("target_cell") == target_cell]
                prior_disposal = same_target[-2] if len(same_target) >= 2 else None
                reason = ("diverged, difference=%s" % prior_disposal["difference"]
                          if prior_disposal is not None else "no previous match")
                prior_check = (prior_disposal or {}).get("check") or "?"
                print("%s          -- retrying %s / \"%s\" (hypothesis #1 failed: %s) --" % (
                    self._elapsed_prefix(), target_cell, prior_check, reason), flush=True)
            brief = " ".join(
                "%s=%s" % (key, str(args[key])[:40])
                for key in ("expression", "compare_to", "check", "scope", "verdict")
                if args.get(key) is not None)
            elapsed = time.time() - (self.run_started_at or time.time())
            slow = (" [SLOW: %.1fs]" % duration
                    if duration >= self._SLOW_ACTION_SECONDS else "")
            hyp = (" [hyp #%d on %s]" % (hypothesis_number, target_cell)
                   if hypothesis_number and hypothesis_number > 1 else "")
            print("[%02d:%02d] [a%03d] %-16s sheet=%-24s %-40s%s -> %s%s" % (
                elapsed // 60, elapsed % 60, state.actions_taken, name,
                sheet or "-", brief, hyp,
                "ok" if result.get("ok") else result.get("error"),
                slow), flush=True)
            if (hypothesis_number and hypothesis_number > 1
                    and result.get("matched")):
                print("%s          -- %s resolved after %d hypotheses: \"%s\" (%s) matches (%s diff) --" % (
                    self._elapsed_prefix(), target_cell, hypothesis_number,
                    check_name or "?", result.get("expression"),
                    result.get("difference")), flush=True)
        if self.progress and self.quiet and name == ACTION_CLOSE_TABLE and result.get("ok"):
            record = state.tables.get(sheet) or {}
            table_duration = (record.get("closed_at") or 0) - (record.get("opened_at") or 0)
            action_count = sum(1 for entry in state.action_log if entry.get("sheet") == sheet)
            print("[sheet] %-24s %6.1fs  %2d actions  -> %s" % (
                sheet, table_duration, action_count,
                result.get("table_status")), flush=True)
        if name == ACTION_CLOSE_TABLE and result.get("ok") and self.progress and not self.quiet:
            record = state.tables.get(sheet) or {}
            unresolved = {d["target_cell"] for d in record.get("disposals", [])
                         if not d.get("exploratory") and not d.get("matched")}
            resolved_targets = {d["target_cell"] for d in record.get("disposals", [])
                                if d.get("matched")}
            last_check = {}
            for d in record.get("disposals", []):
                if not d.get("exploratory"):
                    last_check[d["target_cell"]] = d.get("check")
            for cell, count in self._hypothesis_counts.items():
                if count > 1 and cell in unresolved and cell not in resolved_targets:
                    print("%s          -- %s / \"%s\" UNRESOLVED after %d hypotheses (closing %s) --" % (
                        self._elapsed_prefix(), cell, last_check.get(cell) or "?",
                        count, sheet), flush=True)
            self._hypothesis_counts = {}
        return result


    def _terminal(self):
        return self.state.status in (STATUS_FINALIZED, STATUS_AWAITING_USER)

    def _force_finalize(self, kind, message):
        state = self.state
        state.blocking_issues.append({"kind": kind, "message": message})
        self.computed_verdict = state.compute_verdict()
        state.overall_verdict = self.computed_verdict  # no agent verdict given
        state.status = STATUS_FINALIZED
        state.report_ready = True
        self.forced = True

    def _round_reasoning_effort(self):
        """Select `none` or `high` reasoning effort from the current run state."""
        state = self.state
        if state.open_table is None:
            return "high"
        if not (state.table(state.open_table).get("plan") or {}):
            return "high"
        if not self.trajectory:
            return "high"
        last_round_actions = self.trajectory[-1].get("actions") or []
        if any(self._action_had_partial_rejection(item)
               for item in last_round_actions):
            return "high"
        return "none"

    _PARTIAL_REJECTION_FIELDS = (
        "regions_rejected", "archetype_rejected", "flow_rejected",
        "inputs_rejected", "outputs_rejected")

    @classmethod
    def _action_had_partial_rejection(cls, item):
        """Return whether an action result requires a high-effort follow-up."""
        if not item.get("result_ok"):
            return True
        result = item.get("result") or {}
        return any(result.get(k) for k in cls._PARTIAL_REJECTION_FIELDS)

    # Bounded policy loop.
    def run(self, batch_scope=None):
        state = self.state
        # Each run() invocation starts a fresh model conversation (batched
        # runs resume from saved audit state in a new context). A formula
        # shown in an earlier batch is not visible in this conversation
        # unless it is shown again, so this per-context evidence must reset.
        for record in state.tables.values():
            record["formula_cells_seen"] = []
        self.run_started_at = time.time()
        batch_paused = False
        review_paused = False
        briefing = state.carried_forward_briefing()
        briefing = self._plan_replay_briefing(briefing)
        observation = {"task": self.tools.describe_request(),
                       "state": self._state_view(),
                       "carried_forward_briefing": briefing}
        if state.request.get("review_pass"):
            observation["review_priority"] = ReportBuilder(
                self.tools, self.state)._review_priority()
        for _ in range(self.max_rounds):
            if self._terminal():
                break
            if state.review_status == "pending" and not state.request.get("review_pass"):
                review_paused = True
                break
            if batch_scope and all(
                    state.outcome_for(sheet) is not None for sheet in batch_scope):
                batch_paused = True
                self.pause_reason = "batch_scope_complete"
                break
            if (self.policy.round_usage
                    and self.policy.round_usage[-1].get("prompt_tokens", 0)
                        >= self.context_token_budget
                    and ((state.open_table is not None
                          and state.outcome_for(state.open_table) is None)
                         or (state.status == STATUS_INVENTORY
                             and state.coverage_complete()))):
                batch_paused = True
                self.pause_reason = "context_budget"
                break
            if state.budget_exhausted():
                self._force_finalize(
                    "action_budget_exhausted",
                    "Maximal %d Aktionen erreicht." % state.max_actions)
                break
            if state.request.get("dynamic_reasoning_effort"):
                self.policy.reasoning_effort = self._round_reasoning_effort()
            proposals, reasoning = self.policy.propose(observation)
            # A model may propose several actions in one response. Their
            # results are returned together after execution, so formula
            # visibility acquired during this round cannot inform another
            # proposal from the same round.
            self._round_formula_cells_seen = {
                str(name).strip().upper(): {
                    str(cell).replace("$", "").upper()
                    for cell in record.get("formula_cells_seen", [])
                }
                for name, record in state.tables.items()
            }
            results = []
            barrier_hit = None
            for action in proposals:
                if self._terminal() or state.budget_exhausted():
                    results.append({"id": action.get("id"), "name": action.get("name"),
                                    "args": action.get("args"),
                                    "result": self._reject("run_already_stopped")})
                    continue
                if barrier_hit is not None:
                    results.append({
                        "id": action.get("id"), "name": action.get("name"),
                        "args": action.get("args"),
                        "result": self._reject(
                            "batch_stopped_after_barrier",
                            barrier=barrier_hit,
                            message=(
                                "Nicht ausgeführt: '%s' in derselben Runde hat "
                                "den Zustand geändert (offene Tabelle/Phase), "
                                "also wäre die Planung dieser Aktion veraltet. "
                                "Das ist KEIN inhaltlicher Fehler — fordere "
                                "diese Aktion in der nächsten Runde erneut an, "
                                "dann mit aktuellem run_state. Mehrere "
                                "Prüf-Aktionen (calculate/inspect_formulas/...) "
                                "dürfen weiterhin gemeinsam in einer Runde "
                                "stehen — stelle '%s' beim nächsten Mal als "
                                "LETZTE Aktion einer vollen Prüf-Runde, nicht "
                                "allein: die Prüfungen davor laufen zuerst und "
                                "zählen bereits."
                                % (barrier_hit, barrier_hit))),
                    })
                    continue
                result = self._attempt(action)
                self._remember_visible_formulas(
                    state, result,
                    default_sheet=(action.get("args") or {}).get("sheet")
                    or state.open_table)
                if action.get("name") in _BARRIER_ACTIONS and result.get("ok"):
                    barrier_hit = action.get("name")
                results.append({"id": action.get("id"),
                                "name": action.get("name"),
                                "args": action.get("args"),
                                "result": result})
            self.trajectory.append({
                "round": len(self.trajectory) + 1,
                "reasoning": reasoning,
                "actions": [{"name": item["name"],
                             "args": item.get("args"),
                             "result_ok": bool(item["result"].get("ok")),
                             "result": item["result"]} for item in results],
                "state": self._state_view(),
            })
            observation = {"results": results, "state": self._state_view()}
        if not self._terminal() and not batch_paused and not review_paused:
            self._force_finalize(
                "round_budget_exhausted",
                "Maximal %d Policy-Runden erreicht." % self.max_rounds)
        if state.status == STATUS_AWAITING_USER:
            state.overall_verdict = state.compute_verdict()
            state.report_ready = True
        self.run_duration_seconds = time.time() - self.run_started_at
        return self.report()

    # Reporting adapters.
    def report(self):
        """Build the current report through the stable public entry point."""
        return ReportBuilder(
            tools=self.tools, state=self.state, policy=self.policy,
            agent_verdict=self.agent_verdict,
            agent_verdict_reason=self.agent_verdict_reason,
            assessment_note=self.assessment_note,
            computed_verdict=self.computed_verdict, forced=self.forced,
            report_summary=self.report_summary,
            output_acknowledgment=self.output_acknowledgment,
            highlighted_checks_acknowledgment=self.highlighted_checks_acknowledgment,
            header_acknowledgment=self.header_acknowledgment,
        ).build()

    def _role_coverage(self, sheet, record):
        """Return per-sheet semantic-role coverage from the report builder."""
        return ReportBuilder(self.tools, self.state)._role_coverage(
            sheet, record)

    def _state_view(self):
        """RunState.snapshot() plus the executor-side facts it cannot compute itself (they need the tools layer)."""
        snapshot = self.state.snapshot()
        coverage = self._coverage_snapshot()
        if coverage:
            snapshot["open_table_coverage"] = coverage
        return snapshot

    # Plan and evidence helpers.
    @staticmethod
    def _flow_rejection_message(problems):
        """Explain a rejected derivation in terms of the declared table flow."""
        lines = []
        for problem in problems[:4]:
            if problem["kind"] == "target_has_no_formulas":
                lines.append("- %s" % problem["detail"])
                continue
            parts = []
            if problem["declared_but_unread"]:
                parts.append("liest NICHT %s"
                             % ", ".join(problem["declared_but_unread"][:4]))
            if problem["not_declared"]:
                examples = problem.get("examples") or {}
                shown = ", ".join(
                    "%s%s" % (token, (" (%s)" % examples[token])
                              if token in examples else "")
                    for token in problem["not_declared"][:4])
                parts.append("(liest ausserdem %s — das ist KEIN Fehler, "
                             "nur zur Kenntnis)" % shown)
            lines.append("- '%s': %s" % (problem["line"], "; ".join(parts)))
        return ("Diese Herleitung behauptet eine Quelle, die es nicht gibt:\n"
                + "\n".join(lines)
                + "\nNenne nur Quellen, die tatsächlich gelesen werden — "
                  "unvollständig ist in Ordnung, erfunden nicht. Du musst "
                  "NICHT alle Quellen einer Spalte aufzählen.")

    def _unread_outputs(self, sheet, outputs):
        """Return declared outputs that are neither consumed nor designated results."""
        if not outputs:
            return []
        data = self.tools._load()
        if data is None:
            return []
        if self.tools._graph is None:
            self.tools._graph = dependency_graph.build(data)
        graph = self.tools._graph
        designated = {str(cell).replace("'", "")
                      for cell in (self.state.designated_results or [])}
        prefix = "%s!" % sheet
        results = []
        for spec in outputs:
            addresses, problem = self.tools.expand_cell_spec(sheet, spec)
            if problem:
                continue
            gated = sorted(addresses & self.tools.gated_formula_cells(sheet))
            if not gated:
                continue
            accepted_cells, unread = [], []
            for address in gated:
                key = prefix + address
                readers = {r for r in graph.dependents.get(key, ())
                           if not r.startswith(prefix)}
                if readers or key.replace("'", "") in designated:
                    accepted_cells.append(address)
                else:
                    unread.append(address)
            if unread:
                results.append({"spec": spec, "accepted_cells": accepted_cells,
                                "unread_cells": unread})
        return results

    _RESULT_BEARING_ARCHETYPES = ("derivation_chain", "summary_link")

    _SELF_PROVABLE_READING_KINDS = error_types.self_provable_signals()

    def _plan_exemption_evidence(self, sheet, addresses, record=None):
        """Can the agent's `exempt` claim be PROVEN, and how strongly?"""
        remaining = set(addresses)
        proven, basis = set(), []
        structural = {a for a in remaining
                      if self.tools._column_role(sheet, a) == "sequence_index"}
        if structural:
            proven |= structural
            remaining -= structural
            basis.append("sequence_index (%d)" % len(structural))
        if not remaining:
            return proven, basis, False, []
        if self.state.designated_results:
            outcome = self.tools.slice_from(self.state.designated_results)
            if outcome.get("ok"):
                prefix = "%s!" % sheet
                on_slice = {k[len(prefix):] for k in outcome["cells"]
                            if k.startswith(prefix)}
                on_path = sorted(remaining & on_slice)
                if on_path:
                    return proven, basis, False, on_path
                proven |= remaining
                basis.append("ausserhalb des Rückwärts-Slice (%d)"
                             % len(remaining))
                return proven, basis, False, []
        facts = self.tools.consumers_of(sheet)
        if (facts.get("ok") and not facts.get("consumer_count")
                and not facts.get("holes_relevant")):
            archetype = (record or {}).get("plan", {}).get("archetype")
            if archetype in self._RESULT_BEARING_ARCHETYPES:
                has_prior_check = any(
                    not d.get("exploratory")
                    for d in (record or {}).get("disposals", []))
                if not has_prior_check:
                    return proven, basis, False, []
            proven |= remaining
            basis.append("kein anderes Blatt liest dieses Blatt (%d, vorläufig)"
                         % len(remaining))
            return proven, basis, True, []
        return proven, basis, False, []

    def _plan_buckets(self, sheet, record):
        """Return current plan buckets restricted to coverage-eligible cells."""
        buckets = RunState.plan_cells_by_disposition(record)
        declared_plain = self._declared_plain_outputs(
            sheet, (record.get("plan") or {}).get("outputs") or [])
        gated_now = self.tools.gated_formula_cells(sheet) | declared_plain
        return {disposition: (cells & gated_now)
                for disposition, cells in buckets.items()}

    def _plan_coverage(self, sheet, record):
        """What the declared plan still owes, recomputed from the same helpers the gate itself uses — so what the agent is told and what close_table will demand can never disagree"""
        declared_plain = self._declared_plain_outputs(
            sheet, (record.get("plan") or {}).get("outputs") or [])
        gated = self.tools.gated_formula_cells(sheet) | declared_plain
        buckets = self._plan_buckets(sheet, record)
        claimed = buckets["verify"] | buckets["sample"] | buckets["exempt"]
        unclaimed = sorted(gated - claimed)
        checked = {d["target_cell"] for d in record.get("disposals", [])
                   if not d.get("exploratory")}
        verify_open = sorted(buckets["verify"] - checked)
        return {
            "plan_coverage": {
                "gated_cells": len(gated),
                "verify": len(buckets["verify"]),
                "sample": len(buckets["sample"]),
                "exempt": len(buckets["exempt"]),
                "unclaimed": len(unclaimed),
                "unclaimed_next": unclaimed[:20],
                "verify_still_unchecked": len(verify_open),
                "verify_next": verify_open[:20],
            }
        }

    def _plan_replay_briefing(self, briefing):
        """Add the open table's qualitative plan to a resumed batch briefing."""
        state = self.state
        if not (state.request.get("plan_driven_coverage")
                and state.request.get("plan_replay_briefing")):
            return briefing
        sheet = state.open_table
        if not sheet or state.outcome_for(sheet) is not None:
            return briefing
        record = state.tables.get(sheet)
        if record is None:
            return briefing
        plan = record.get("plan")
        if not plan or not (plan.get("regions") or []):
            return briefing  # _plan_summary would return None anyway

        governing_ids = {id(region) for region in
                          state.plan_regions_effective(record).values()}
        governing_regions = [region for region in plan["regions"]
                             if id(region) in governing_ids]
        total_regions = len(governing_regions)
        truncated_regions = total_regions > _MAX_PLAN_REGIONS_REPLAYED
        replayed_regions = governing_regions[-_MAX_PLAN_REGIONS_REPLAYED:]
        filtered_plan = dict(plan)
        filtered_plan["regions"] = replayed_regions
        plan_summary = _plan_summary(filtered_plan)
        if plan_summary is None:
            return briefing

        used = sum(len(f.get("description") or "")
                   for f in briefing.get("cross_findings") or [])
        for entry in briefing.get("closed_tables") or []:
            used += (len(entry.get("sheet") or "")
                     + len(entry.get("summary") or "")
                     + sum(len(f.get("description") or "")
                           for f in entry.get("findings") or []))
        existing_open = briefing.get("open_table")
        if existing_open:
            used += (len(existing_open.get("sheet") or "")
                     + len(",".join(existing_open.get(
                         "already_matched_cells") or [])))
        plan_json_size = len(json.dumps(plan_summary, ensure_ascii=False))
        budget = _MAX_BRIEFING_CHARS
        while plan_json_size > 0 and used + plan_json_size > budget \
                and len(replayed_regions) > 1:
            replayed_regions = replayed_regions[1:]
            truncated_regions = True
            filtered_plan["regions"] = replayed_regions
            plan_summary = _plan_summary(filtered_plan)
            plan_json_size = len(json.dumps(plan_summary, ensure_ascii=False))

        open_table_entry = briefing.get("open_table")
        if open_table_entry is None:
            open_table_entry = {"sheet": sheet, "already_matched_cells": [],
                                "still_open_divergence_count": 0}
            briefing["open_table"] = open_table_entry
        open_table_entry["plan_summary"] = plan_summary
        open_table_entry["plan_regions_total"] = total_regions
        open_table_entry["plan_regions_truncated"] = truncated_regions
        if truncated_regions:
            briefing["truncated"] = True
        return briefing

    def _sample_gaps(self, sheet, record):
        """(group, variant-block) pairs a `sample` region claims to cover but has no landed disposal in AND no corroborated abstention on its group."""
        buckets = self._plan_buckets(sheet, record)
        sampled = buckets["sample"]
        if not sampled:
            return []
        checked = {d["target_cell"] for d in record.get("disposals", [])
                   if not d.get("exploratory")}
        cited = self._cited_groups_for_sheet(sheet)
        covered, needed = set(), {}
        for address in sampled:
            slot = (self.tools._group_of(sheet, address),
                    self.tools._block_of(sheet, address))
            if slot[0] is None:
                continue
            needed.setdefault(slot, address)
            if address in checked or slot[0] in cited:
                covered.add(slot)
        return [{"group_id": slot[0], "block": slot[1], "example": example}
                for slot, example in sorted(
                    needed.items(), key=lambda kv: (kv[0][0] or "", kv[0][1] or ""))
                if slot not in covered]

    def _dead_end_plan_hint(self, sheet, record):
        """Suggest exemption evidence for a table with no downstream consumers."""
        if self.state.designated_results:
            prefix = "%s!" % sheet
            quoted_prefix = "'%s'!" % sheet
            if any(c.startswith(prefix) or c.startswith(quoted_prefix)
                   for c in self.state.designated_results):
                return None
        buckets = self._plan_buckets(sheet, record)
        non_exempt = buckets["sample"] | buckets["verify"]
        if not non_exempt or buckets["exempt"]:
            return None
        archetype = (record.get("plan") or {}).get("archetype")
        if archetype in self._RESULT_BEARING_ARCHETYPES:
            return None
        facts = self.tools.consumers_of(sheet)
        if not (facts.get("ok") and not facts.get("consumer_count")
                and not facts.get("holes_relevant")):
            return None
        count = record.get("dead_end_hint_count", 0) + 1
        record["dead_end_hint_count"] = count
        base = (
            "'Blatt %s' hat laut consumers_of() 0 Konsumenten (kein "
            "anderes Blatt liest es) — %d Zelle(n) in Deinem Plan stehen "
            "aktuell auf sample/verify." % (sheet, len(non_exempt)))
        if count == 1:
            return (
                "Hinweis: %s Falls es dafuer keinen eigenen Grund gibt "
                "(z.B. das Blatt haelt ein designiertes Endergebnis oder "
                "ist trotz fehlender Leser inhaltlich auffaellig), kannst "
                "Du die betroffenen Regionen stattdessen mit "
                "disposition='exempt' neu deklarieren — C4 akzeptiert die "
                "0-Konsumenten-Tatsache als Nachweis (vorlaeufig, bei "
                "finalize_report erneut geprueft)." % base)
        if count <= 3:
            return (
                "Hinweis (%d. Mal): %s Du hast diesen Hinweis bereits "
                "gesehen, ohne disposition='exempt' zu versuchen. Wenn Du "
                "einen konkreten Grund hast, dieses Blatt trotzdem einzeln "
                "zu pruefen (Endergebnis, fachliche Auffaelligkeit trotz "
                "fehlender Leser), nenne ihn kurz in Deinem naechsten "
                "plan_table-Aufruf; andernfalls probiere jetzt "
                "disposition='exempt' fuer zumindest einen Teil der "
                "sample/verify-Regionen, statt weiter Einzelpruefungen zu "
                "sammeln." % (count, base))
        return (
            "Hinweis (%d. Mal wiederholt): %s Dieser Hinweis wiederholt "
            "sich, weil weiterhin keine exempt-Region fuer dieses "
            "nachweislich konsumentenlose Blatt deklariert wurde. BEVOR Du "
            "weitere sample/verify-Zellen einzeln pruefst: probiere "
            "disposition='exempt' mit consumers_of()==0 als Begruendung "
            "fuer die betroffenen Regionen — C4 prueft das eigenstaendig "
            "nach, eine falsche Begruendung wird also ohnehin "
            "zurueckgewiesen, es kostet nur den einen Versuch." % (count, base))

    def _materiality_hint(self, sheet, record):
        """Flag sampled cells with high relative materiality; never a gate."""
        buckets = self._plan_buckets(sheet, record)
        sampled = buckets["sample"]
        if not sampled:
            return None
        magnitudes = self.tools.formula_cell_magnitudes(sheet)
        if len(magnitudes) < 8:
            return None
        values = sorted(magnitudes.values())
        threshold = values[int(len(values) * 0.75)]
        if threshold <= 0:
            return None
        flagged = sorted(a for a in sampled if magnitudes.get(a, 0.0) >= threshold)
        if not flagged:
            return None
        return (
            "Hinweis: %d Zelle(n) in Deinen aktuell auf sample stehenden "
            "Regionen von '%s' gehoeren zum oberen Viertel der Betraege auf "
            "diesem Blatt (relativ zum Blatt, kein fester Schwellwert): %s. "
            "Erwaege, die betroffene(n) Region(en) stattdessen mit "
            "disposition='verify' neu zu deklarieren — das ist ein "
            "Vorschlag, keine Pflicht." % (len(flagged), sheet,
                                            ", ".join(flagged[:12])))

    def _anomaly_sweep_hint(self, sheet):
        """Present sheet-wide anomaly findings during planning."""
        hits = self.tools.anomaly_sweep(sheet)
        if not hits:
            return None
        high = [h for h in hits if h.get("gate_tier") == "high"]
        rest = [h for h in hits if h.get("gate_tier") != "high"]
        out = {"flagged_cells": len(hits)}
        if high:
            out["must_be_addressed"] = [
                {"cell": h["cell"],
                 "reasons": [error_types.label_de(s) for s in h["signals"]]}
                for h in high[:12]]
            out["must_be_addressed_count"] = len(high)
        if rest:
            counts = {}
            for hit in rest:
                for signal_name in hit["signals"]:
                    counts[signal_name] = counts.get(signal_name, 0) + 1
            out["worth_a_look"] = {error_types.label_de(name): count
                                   for name, count in sorted(counts.items())}
        out["note"] = (
            "Die strukturelle Prüfung hat diese Zellen von sich aus als "
            "auffällig gemeldet — das ist ein Verdacht, kein Urteil. Die "
            "unter must_be_addressed genannten Zellen musst Du vor "
            "close_table per record_finding oder record_abstention "
            "einordnen; rechne sie vorher per calculate nach. Die übrigen "
            "sind eine Empfehlung: sieh sie Dir an, wenn Du die betroffene "
            "Region ohnehin prüfst.")
        return out

    def _unprovable_material_hint(self, sheet, record):
        """Flag material values that lack independent workbook evidence."""
        plan = record.get("plan") or {}
        described = plan.get("reading") or {}
        magnitudes = self.tools.formula_cell_magnitudes(sheet)
        if len(magnitudes) < 8:
            return None
        values = sorted(magnitudes.values())
        threshold = values[int(len(values) * 0.75)]
        if threshold <= 0:
            return None

        units_by_id = {u["unit"]: u for u in
                       self.tools.reading_units(sheet, plan.get("archetype"))}
        sheet_values = self.tools._sheet_values(sheet)

        no_formula_flagged = []
        for unit in units_by_id.values():
            if unit["has_formula"] or unit["unit"] in described:
                continue
            mags = [abs(v) for c in unit["cells"]
                    for v in [sheet_values.get(c)]
                    if isinstance(v, (int, float)) and not isinstance(v, bool)]
            if mags and max(mags) >= threshold:
                no_formula_flagged.append(unit["unit"])

        rate_flagged = []
        for unit_id, entry in described.items():
            if entry.get("role") != "rate":
                continue
            label = str(entry.get("real_caption") or "")
            if self.tools._LABEL_PERCENT_RE.search(label):
                continue
            real_cells = (units_by_id.get(unit_id) or {}).get("cells") \
                or entry.get("cells") or []
            mags = [magnitudes.get(c, 0.0) for c in real_cells]
            if mags and max(mags) >= threshold:
                rate_flagged.append(unit_id)

        if not no_formula_flagged and not rate_flagged:
            return None
        parts = []
        if no_formula_flagged:
            parts.append(
                "%d handschriftlich eingetragene Einheit(en) ohne jede "
                "Formel, nie beschrieben, betragsmaessig im oberen "
                "Viertel: %s"
                % (len(no_formula_flagged),
                   ", ".join(sorted(no_formula_flagged)[:8])))
        if rate_flagged:
            parts.append(
                "%d als role='rate' beschriebene Einheit(en), deren "
                "Beschriftung keinen Prozentsatz nennt (nichts zum "
                "Abgleich vorhanden), betragsmaessig im oberen Viertel: %s"
                % (len(rate_flagged), ", ".join(sorted(rate_flagged)[:8])))
        return {
            "no_formula_units": sorted(no_formula_flagged)[:8],
            "rate_units": sorted(rate_flagged)[:8],
            "message": (
                "Hinweis: Fuer diese Zelle(n) gibt es in der Datei nichts, "
                "was den Wert unabhaengig bestaetigen koennte, falls er "
                "falsch waere. " + " | ".join(parts) +
                " Erwaege describe_table/reading fuer die "
                "unbeschriebene(n) Einheit(en) bzw. eine gezielte Pruefung "
                "der Rate(n) gegen echte Nachbarzellen — das ist ein "
                "Vorschlag, keine Pflicht."),
        }

    _OUTPUT_GLOSS_RE = re.compile(r"\(([^()]{2,120})\)\s*$")

    def _output_caption_advisories(self, sheet, output_specs):
        """Compare output captions with the corresponding workbook row labels."""
        advisories = []
        for spec in (output_specs or []):
            text = str(spec).strip()
            match = self._OUTPUT_GLOSS_RE.search(text)
            if not match:
                continue
            caption = match.group(1).strip()
            address = self._OUTPUT_GLOSS_RE.sub("", text).strip()
            addresses, problem = self.tools.expand_cell_spec(sheet, address)
            if problem or not addresses or len(addresses) != 1:
                continue
            facts = self.tools.cell_facts(sorted(addresses)[0], sheet)
            if not facts.get("ok"):
                continue
            if label_caption_mismatch(caption, facts.get("label"),
                                      facts.get("label_parts")):
                advisories.append({
                    "cell": sorted(addresses)[0],
                    "caption": caption[:120],
                    "row_label": facts.get("label"),
                    "label_parts": facts.get("label_parts") or []})
        return advisories

    def _purpose_advisory(self, sheet, purpose):
        """The same word-overlap grounding, one level up: does the sheet's declared `purpose` share any vocabulary with the sheet's own text?"""
        if not purpose:
            return None
        view = self.tools._view(sheet)
        if not view:
            return None
        vocabulary = []
        for row in (view.get("rows") or [])[:120]:
            if row.get("label"):
                vocabulary.append(row["label"])
            vocabulary.extend(row.get("label_parts") or [])
        if not vocabulary:
            return None
        if not label_caption_mismatch(purpose, vocabulary[0], vocabulary[1:]):
            return None
        return {"purpose": str(purpose)[:200], "sheet": sheet,
                "message": ("Dieser purpose teilt KEIN Wort mit den "
                            "Beschriftungen des Blatts selbst. Entweder "
                            "beschreibt er ein anderes Blatt, oder er ist so "
                            "allgemein formuliert, dass er nichts über "
                            "dieses Blatt aussagt — formuliere ihn in den "
                            "Worten, die im Blatt tatsächlich stehen.")}

    def _declared_plain_outputs(self, sheet, output_specs):
        """Return explicitly declared output cells that contain values but no formulas."""
        if not output_specs:
            return set()
        errors = self.tools._error_cells_of(sheet)
        result = set()
        for spec in output_specs:
            addresses, _problem = self.tools.expand_cell_spec(sheet, spec)
            if not addresses:
                continue
            for address in addresses:
                if address in errors or self.tools._has_formula(sheet, address):
                    continue
                fact = self.tools.cell_facts("%s!%s" % (sheet, address))
                if fact.get("ok") and fact.get("value") not in (None, ""):
                    result.add(address)
        return result

    def _label_cluster_advisory(self, sheet, record):
        """Identify unchecked label clusters as an advisory sampling risk."""
        buckets = self._plan_buckets(sheet, record)
        sampled = buckets["sample"]
        if not sampled:
            return []
        checked = {d["target_cell"] for d in record.get("disposals", [])
                   if not d.get("exploratory")}
        cited = self._cited_groups_for_sheet(sheet)
        by_group = {}
        for address in sampled:
            group_id = self.tools._group_of(sheet, address)
            if group_id is None:
                continue
            cluster = self.tools._label_cluster_of(sheet, address)
            if cluster is None:      # unflagged group — no-op, zero cost
                continue
            by_group.setdefault(group_id, {}).setdefault(cluster, []).append(address)
        advisory = []
        for group_id, clusters in by_group.items():
            if group_id in cited or len(clusters) < 2:
                continue      # a single cluster has nothing to compare against
            covered = {c for c, addrs in clusters.items()
                      if any(a in checked for a in addrs)}
            missing = sorted(set(clusters) - covered)
            if missing and covered:
                advisory.append({
                    "group_id": group_id,
                    "checked_clusters": sorted(covered),
                    "unchecked_clusters": missing,
                    "example_cells": [clusters[c][0] for c in missing[:3]],
                })
        return advisory

    def _table_already_closed_message(self, state):
        """Explain why a closed table cannot be modified in the current phase."""
        if state.status == STATUS_INVENTORY and state.coverage_complete():
            return ("Dieses Blatt ist bereits geschlossen — in der "
                     "Querbezugs-Phase muss es dafür NICHT erneut geöffnet "
                     "werden: inspect_formulas und calculate funktionieren "
                     "direkt auf jedem Blatt, offen oder geschlossen. "
                     "Wiederhole NICHT denselben open_table-Aufruf.")
        return ("Dieses Blatt ist bereits geschlossen. Ein erneutes "
                "open_table ist hier nicht vorgesehen (reopen_table "
                "existiert nur im unabhängigen Review-Durchgang) — die "
                "bisherigen Erkenntnisse (Formeln, calculate-Ergebnisse) "
                "stehen bereits im Tabellen-Datensatz. Wiederhole NICHT "
                "denselben open_table-Aufruf.")

    def _table_closed_reject(self, state, sheet):
        """Create a consistent, repeat-aware rejection for closed tables."""
        count = state.table_closed_rejection_history.get(sheet, 0) + 1
        state.table_closed_rejection_history[sheet] = count
        result = self._reject("table_already_closed", sheet=sheet,
                              message=self._table_already_closed_message(state))
        if count > 1:
            result["repeat_rejection_note"] = (
                "Das ist bereits der %d. Versuch, '%s' erneut zu öffnen — "
                "es bleibt geschlossen, ein weiterer Versuch ändert nichts "
                "daran. Für einen Zeilen-Überblick wie bei open_table: "
                "find_cells(sheet='%s', row_min=..., row_max=...) OHNE "
                "weitere Filter (kein value/type/column/has_formula) "
                "liefert JEDE belegte Zelle in diesem Zeilenbereich über "
                "alle Spalten — das ist der Ersatz für die open_table-"
                "Ansicht. Für eine einzelne Zelle: calculate()/"
                "inspect_formulas() funktionieren direkt auf geschlossenen "
                "Blättern, ohne erneutes Öffnen."
                % (count, sheet, sheet))
        return result

    def _coverage_snapshot(self):
        """Per-cell coverage of the CURRENTLY OPEN table, or None."""
        state = self.state
        if not state.open_table:
            return None
        record = state.tables.get(state.open_table)
        if record is None:
            return None
        if state.request.get("plan_driven_coverage"):
            return self._plan_coverage(state.open_table, record)["plan_coverage"]
        return None

    def _prior_disposal_for(self, qualified_cell):
        """Return the prior calculate disposal for one qualified cell, if any."""
        sheet_part, sep, cell_part = qualified_cell.rpartition("!")
        if not sep:
            return None
        cell_part = cell_part.upper()
        candidates = []
        record = self.state.tables.get(sheet_part)
        if record:
            for disposal in record.get("disposals", []):
                if disposal.get("exploratory"):
                    continue
                if (disposal.get("target_cell") or "").upper() == cell_part:
                    candidates.append(disposal)
        for disposal in self.state.cross_checks:
            if disposal.get("exploratory"):
                continue
            t_sheet, t_sep, t_cell = (disposal.get("target_cell") or "").rpartition("!")
            if t_sep and t_sheet == sheet_part and t_cell.upper() == cell_part:
                candidates.append(disposal)
        if not candidates:
            return None
        matched = [c for c in candidates if c.get("matched")]
        return matched[-1] if matched else candidates[-1]

    def _grade_table_report_entries(self, entries_in, default_sheet=None):
        """Grade table-report entries against recorded calculation evidence."""
        accepted = []
        rejected = []
        for entry in (entries_in or []):
            if not isinstance(entry, dict):
                continue
            note = (entry.get("note") or "").strip()
            report_status = entry.get("status")
            cells_in = entry.get("cells") or []
            if not note or report_status not in ("correct", "wrong") \
                    or not cells_in:
                rejected.append(
                    {"cells": cells_in,
                     "reason": "missing_note_status_or_cells"})
                continue
            resolved = []
            for c in cells_in:
                fact = self.tools.cell_facts(str(c), default_sheet)
                if fact.get("ok"):
                    resolved.append("%s!%s" % (fact["sheet"], fact["cell"]))
            if not resolved:
                rejected.append(
                    {"cells": cells_in, "reason": "no_resolvable_cell"})
                continue

            def _finding_backing(qualified):
                norm_target = _normalize_qualified_cell(qualified)
                found = False
                found_impact = None
                for sheet_name, table in self.state.tables.items():
                    for finding in table.get("findings") or []:
                        if finding.get("retracted"):
                            continue
                        if any(_normalize_qualified_cell(c, sheet_name)
                              == norm_target
                              for c in finding.get("cells") or []):
                            found = True
                            found_impact = found_impact or next(
                                (iv for iv in finding.get(
                                    "impact_values") or []
                                 if _normalize_qualified_cell(
                                     iv.get("cell") or "")
                                 == norm_target), None)
                for finding in self.state.cross_findings:
                    if finding.get("retracted"):
                        continue
                    if any(_normalize_qualified_cell(c) == norm_target
                          for c in finding.get("cells") or []):
                        found = True
                        found_impact = found_impact or next(
                            (iv for iv in finding.get(
                                "impact_values") or []
                             if _normalize_qualified_cell(
                                 iv.get("cell") or "") == norm_target),
                            None)
                if not found:
                    return None
                current = (found_impact or {}).get("current_value")
                corrected = (found_impact or {}).get("corrected_value")
                diff = (corrected - current
                       if isinstance(current, (int, float))
                       and not isinstance(current, bool)
                       and isinstance(corrected, (int, float))
                       and not isinstance(corrected, bool)
                       else None)
                return {"target_value": current, "computed": corrected,
                        "difference": diff, "matched": False}

            per_cell = []
            unverified_cells = []
            for qualified in resolved:
                disposal = self._prior_disposal_for(qualified)
                backing = None
                if disposal is not None:
                    if (report_status == "correct"
                            and disposal.get("matched") is True):
                        backing = disposal
                    elif (report_status == "wrong"
                            and disposal.get("matched") is False):
                        backing = disposal
                if backing is None and report_status == "wrong":
                    backing = _finding_backing(qualified)
                if backing is None:
                    unverified_cells.append(qualified)
                    continue
                per_cell.append({
                    "cell": qualified,
                    "reported": backing.get("target_value"),
                    "computed": backing.get("computed"),
                    "difference": backing.get("difference"),
                    "corrected_inputs_used":
                        backing.get("corrected_inputs_used"),
                })
            if not per_cell:
                rejected.append(
                    {"cells": resolved, "status": report_status,
                     "reason": "table_report_unverified"})
                continue
            accepted.append({
                "cells": resolved, "status": report_status,
                "note": note[:_MAX_NOTE_CHARS],
                "reported": per_cell[0]["reported"],
                "computed": per_cell[0]["computed"],
                "difference": per_cell[0]["difference"],
                "corrected_inputs_used": per_cell[0]["corrected_inputs_used"],
                "per_cell": per_cell,
                "unverified_cells": unverified_cells,
            })
        return accepted, rejected

    def _extra_reference_shares_row_label(self, sheet, address):
        """Is this cell's "column outlier" shape actually a legitimate same-category consolidation reference, not a formula defect?"""
        profile = self.tools._column_signature_profile(sheet, address)
        if not profile:
            return None
        row_match = re.match(r"[A-Za-z]+([0-9]+)$", address)
        if not row_match:
            return None
        own_row = int(row_match.group(1))
        own_label = self.tools._row_label_of(sheet, address)
        if not own_label:
            return None
        candidates = []          # (column, absolute row)
        strength = profile.get("strength")
        if strength == "different_inputs":
            extra_cols = {c.upper() for c in
                         (profile.get("extra_terms") or [])}
            formula = self.tools._formula_of(sheet, address)
            if extra_cols and formula:
                for match in re.finditer(
                        r"\$?([A-Za-z]{1,3})\$?([0-9]+)", formula):
                    col = match.group(1).upper()
                    if col in extra_cols:
                        candidates.append((col, int(match.group(2))))
        else:
            body = profile.get("own_signature") or ""
            for match in _SIG_OFFSET_TERM_RE.finditer(body):
                offset = int(match.group(2))
                if offset != 0:           # "[+0]" = ordinary same-row term
                    candidates.append(
                        (match.group(1).upper(), own_row + offset))
        for col, abs_row in candidates:
            extra_addr = "%s%d" % (col, abs_row)
            if extra_addr == address:
                continue
            extra_label = self.tools._row_label_of(sheet, extra_addr)
            if not extra_label:
                continue
            if not label_caption_mismatch(extra_label, own_label):
                return {"extra_cell": "%s!%s" % (sheet, extra_addr),
                        "extra_label": extra_label, "own_label": own_label}
        return None

    def _disposal_used_correction(self, sheet, cell, corrected_qualified):
        """Did ANY disposal targeting `sheet!cell` actually get the correction at `corrected_qualified` substituted in (`corrected_inputs_used`)?"""
        cell_up = cell.upper()
        candidates = []
        record = self.state.tables.get(sheet)
        if record:
            candidates.extend(
                d for d in record.get("disposals", [])
                if (d.get("target_cell") or "").upper() == cell_up)
        for d in self.state.cross_checks:
            t_sheet, t_sep, t_cell = (d.get("target_cell") or "").rpartition("!")
            if t_sep and t_sheet == sheet and t_cell.upper() == cell_up:
                candidates.append(d)
        norm_target = _normalize_qualified_cell(corrected_qualified)
        return any(
            _normalize_qualified_cell(c.get("cell") or "") == norm_target
            for d in candidates
            for c in (d.get("corrected_inputs_used") or []))

    def _uncovered_correction_consumers(self, only_sheet=None):
        """Return consumers that have not been rechecked after an upstream correction."""
        if not self.state.corrected_values:
            return {}
        graph = self.tools._ensure_graph()
        if graph is None:
            return {}
        corrected_norm = {_normalize_qualified_cell(k) for k in
                          self.state.corrected_values}
        sheet_cited_cache = {}

        def _sheet_cited(sheet):
            if sheet not in sheet_cited_cache:
                sheet_cited_cache[sheet] = self.state.cited_cells_for_sheet(sheet)
            return sheet_cited_cache[sheet]

        cross_cited = self.state.cited_cross_cells()
        uncovered: "dict[str, list]" = {}
        for corrected_qualified in self.state.corrected_values:
            c_sheet, c_sep, c_cell = corrected_qualified.rpartition("!")
            if not c_sep:
                continue
            source_key = dependency_graph.key(c_sheet, c_cell)
            for consumer_key in graph.dependents.get(source_key, ()):
                if _normalize_qualified_cell(consumer_key) in corrected_norm:
                    continue     # has its own correction/finding -- settled
                cons_sheet, cons_sep, cons_cell = consumer_key.rpartition("!")
                if not cons_sep:
                    continue
                if only_sheet is not None and cons_sheet != only_sheet:
                    continue
                if _normalize_cell(cons_cell) in _sheet_cited(cons_sheet):
                    continue
                if _normalize_qualified_cell(consumer_key) in cross_cited:
                    continue
                if self._disposal_used_correction(cons_sheet, cons_cell,
                                                  corrected_qualified):
                    continue
                uncovered.setdefault(consumer_key, []).append(
                    corrected_qualified)
        return uncovered

    def _cited_groups_for_sheet(self, sheet):
        """Return formula groups already cited by a finding or abstention."""
        def _cell_of(text, default_sheet):
            text = str(text).strip()
            s, sep, c = text.rpartition("!")
            if sep:
                return s.strip().strip("'\""), c.strip().upper()
            return default_sheet, text.upper()

        cited = set()
        record = self.state.tables.get(sheet) or {}
        for finding in record.get("findings", []):
            for cell in finding.get("cells") or []:
                c_sheet, c_cell = _cell_of(cell, sheet)
                if c_sheet == sheet:
                    group_id = self.tools._group_of(sheet, c_cell)
                    if group_id:
                        cited.add(group_id)
        for finding in self.state.cross_findings:
            for cell in finding.get("cells") or []:
                c_sheet, c_cell = _cell_of(cell, None)
                if c_sheet == sheet:
                    group_id = self.tools._group_of(sheet, c_cell)
                    if group_id:
                        cited.add(group_id)
        for abstention in self.state.abstentions:
            default_sheet = abstention.get("sheet")
            for cell in abstention.get("cells") or []:
                c_sheet, c_cell = _cell_of(cell, default_sheet)
                if c_sheet == sheet:
                    group_id = self.tools._group_of(sheet, c_cell)
                    if group_id:
                        cited.add(group_id)
            if default_sheet == sheet:
                for group_id in abstention.get("group_ids") or []:
                    cited.add(group_id)
        return cited
