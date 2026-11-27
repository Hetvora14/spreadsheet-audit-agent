"""Canonical error-type taxonomy and signal registry: pure data + tiny
accessors, no I/O or workbook knowledge, so every other module can import
it without a cycle.

Two levels, deliberately distinct:

  ERROR_TYPES -- the 11 human error types a spreadsheet auditor recognises,
                 in the three buckets the literature uses (Panko/EuSpRIG:
                 mechanical / logic / omission).
  SIGNALS     -- the concrete things this codebase can actually detect.
                 Several signals map to one error type; some error types
                 have no deterministic signal at all and say so.

Keeping them separate lets the report state honestly, per error type,
whether a deterministic detector exists or only the model's own reading
of the labels can find it.
"""

# --------------------------------------------------------------------------
# Buckets (Panko/EuSpRIG's own three-way split, kept as-is)
# --------------------------------------------------------------------------
BUCKET_MECHANICAL = "mechanical"
BUCKET_LOGIC = "logic"
BUCKET_OMISSION = "omission"

BUCKET_LABELS_DE = {
    BUCKET_MECHANICAL: "Flüchtigkeitsfehler",
    BUCKET_LOGIC: "Denkfehler",
    BUCKET_OMISSION: "Auslassungsfehler",
}

# --------------------------------------------------------------------------
# The 11 error types. `deterministic: False` means no tool in this codebase
# flags this shape, and the report says so rather than implying silence
# means absence.
# --------------------------------------------------------------------------
ERROR_TYPES = {
    "wrong_reference": {
        "bucket": BUCKET_MECHANICAL,
        "label_de": "Falscher Bezug",
        "explanation_de": ("Die Formel zeigt auf die falsche Zelle — z.B. auf "
                           "den Wert des Vorjahres statt des laufenden Jahres."),
        "deterministic": True,
    },
    "sign_operator_flip": {
        "bucket": BUCKET_LOGIC,
        "label_de": "Vorzeichen- oder Operatorfehler",
        "explanation_de": ("Addiert, wo abgezogen werden müsste (oder mal statt "
                           "geteilt)."),
        "deterministic": True,
    },
    "fill_down_drift": {
        "bucket": BUCKET_MECHANICAL,
        "label_de": "Kopier-/Ausfüllfehler",
        "explanation_de": ("Eine heruntergezogene Formel ist in einer Zeile "
                           "verrutscht und prüft still gegen die falsche Zeile."),
        "deterministic": True,
    },
    "omitted_term": {
        "bucket": BUCKET_OMISSION,
        "label_de": "Fehlender Bestandteil",
        "explanation_de": ("Der Summe fehlt ein Bestandteil, den sie enthalten "
                           "müsste — z.B. eine vergessene Kostenzeile."),
        "deterministic": True,
    },
    "double_count": {
        "bucket": BUCKET_LOGIC,
        "label_de": "Doppelerfassung",
        "explanation_de": ("Derselbe Betrag geht versehentlich zweimal in die "
                           "Summe ein."),
        "deterministic": True,
    },
    "frozen_value": {
        "bucket": BUCKET_MECHANICAL,
        "label_de": "Überschriebener Festwert",
        "explanation_de": ("Eine Zelle, die sich per Formel fortschreiben "
                           "sollte, wurde von Hand mit einer festen Zahl "
                           "überschrieben und aktualisiert sich nie wieder."),
        "deterministic": True,
    },
    "stale_figure": {
        "bucket": BUCKET_OMISSION,
        "label_de": "Veralteter Wert",
        "explanation_de": ("Ein alter Wert (Vorjahressatz, überholter Preis) "
                           "wurde nie nachgeführt, obwohl das Blatt "
                           "weitergerechnet wurde."),
        "deterministic": False,
    },
    "off_by_one_range": {
        "bucket": BUCKET_OMISSION,
        "label_de": "Bereich um eins verschoben",
        "explanation_de": ("Ein Summenbereich beginnt oder endet eine Zeile zu "
                           "früh oder zu spät und lässt still etwas aus."),
        "deterministic": True,
    },
    "wrong_rate": {
        "bucket": BUCKET_LOGIC,
        "label_de": "Falscher Satz / Prozentwert",
        "explanation_de": ("Die Formel rechnet mit einem anderen Prozentsatz, "
                           "als die Beschriftung nennt."),
        "deterministic": True,
    },
    "unit_mismatch": {
        "bucket": BUCKET_LOGIC,
        "label_de": "Einheiten-/Skalenfehler",
        "explanation_de": ("Einheiten werden vermischt — Prozent als ganze Zahl "
                           "behandelt, oder Euro gegen Tausend Euro gerechnet."),
        "deterministic": False,
    },
    "domain_rule": {
        "bucket": BUCKET_LOGIC,
        "label_de": "Verstoß gegen eine Fachregel",
        "explanation_de": ("Rechnerisch stimmig, aber nicht das, was die "
                           "Fachregel für diesen Fall verlangt."),
        # deliberately capped at the one self-provable case
        # (afa_references_rbw_not_ahk); broader legal/state-specific rule
        # coverage is out of scope for a topic-neutral agent
        "deterministic": True,
    },
}

# Insertion order is the report's display order: it walks the three buckets
# in the order a reader meets them, which `ERROR_TYPES` above already follows.
ERROR_TYPE_ORDER = tuple(ERROR_TYPES)

# --------------------------------------------------------------------------
# Signals -- what this codebase can actually detect.
#
#   error_types    : which of the 11 above this is evidence for
#   label_de       : the reader-facing one-liner
#   contradiction  : True -> a positive claim something is wrong;
#                    False -> a coverage gap ("never really checked")
#   strong         : sorts first in anomaly_dispositions
#   self_provable  : provable within this one sheet, so close_table gates on it
#   gate_tier      : "high" blocks close_table; "report_only" never blocks
#   explanation_de : the model-facing remedy sentence (optional)
# --------------------------------------------------------------------------
SIGNALS = {
    # ---- finding-borne (set on record_finding's own impact_values) --------
    "finding_correction_shape": {
        # classifies an already-confirmed finding's shape by diffing the
        # real vs. corrected formula; not a pre-disposal detector itself
        "error_types": ("sign_operator_flip", "wrong_reference",
                        "fill_down_drift", "omitted_term",
                        "off_by_one_range", "double_count"),
        "label_de": "Fehlerart aus Formel-Vergleich hergeleitet",
        "contradiction": True,
        "strong": True,
        "self_provable": False,
        "gate_tier": "report_only",
    },
    # ---- disposal-borne (set on a calculate() disposal) -------------------
    "structural_outlier": {
        # tier 1 (different inputs) is a wrong reference or omitted term;
        # tier 2 (same inputs, different operation) is a sign/operator flip
        "error_types": ("wrong_reference", "omitted_term",
                        "sign_operator_flip"),
        "label_de": "Formel ist Einzelfall in ihrer Spalte",
        "contradiction": False,
        "strong": True,
        "self_provable": False,
        "gate_tier": "report_only",
    },
    "only_self_confirmed": {
        "error_types": ("frozen_value",),
        "label_de": "nur gegen die eigene Formel geprüft",
        "contradiction": False,
        "strong": False,
        "self_provable": False,
        "gate_tier": "report_only",
    },
    # ---- plan-level: expected_flow ---------------------------------------
    "expected_flow_contradicted": {
        "error_types": ("wrong_reference",),
        "label_de": "Formel widerspricht der eigenen Beschriftung",
        "contradiction": True,
        "strong": True,
        "self_provable": False,
        "gate_tier": "report_only",
    },
    "expected_derivation_missing": {
        "error_types": ("frozen_value",),
        "label_de": "laut Beschriftung hergeleitet, hat aber keine Formel",
        "contradiction": True,
        "strong": True,
        "self_provable": False,
        "gate_tier": "report_only",
    },
    # ---- plan-level: reading (kind_of_problem) ---------------------------
    "says_not_in_label": {
        "error_types": ("wrong_reference",),
        "label_de": "Beschreibung steht so nicht in der Tabelle",
        "contradiction": True,
        "strong": True,
        "self_provable": False,
        "gate_tier": "report_only",
        "explanation_de": ("die Beschreibung steht so nicht im Blatt — entweder "
                           "falsche Einheit erwischt oder eigene Worte statt "
                           "der echten Beschriftung verwendet."),
    },
    "declared_input_is_derived": {
        "error_types": ("wrong_reference",),
        "label_de": "als Eingabe beschrieben, hat aber eine eigene Formel",
        "contradiction": True,
        "strong": True,
        "self_provable": False,
        "gate_tier": "report_only",
        "explanation_de": ("als Eingabe beschrieben, hat aber eine eigene "
                           "Formel — sie wird hergeleitet, nicht vorgegeben."),
    },
    "derived_but_typed": {
        "error_types": ("frozen_value",),
        "label_de": "als Berechnung beschrieben, aber eingetippt (keine Formel)",
        "contradiction": True,
        "strong": True,
        "self_provable": False,
        "gate_tier": "report_only",
        "explanation_de": ("die Beschriftung verspricht eine Berechnung, "
                           "dahinter steht aber nur eine eingetippte Zahl — "
                           "dort wurde möglicherweise von Hand gerechnet, was "
                           "keine Formelprüfung je sehen würde. Rechne solche "
                           "Werte per calculate nach."),
    },
    "total_equals_component": {
        "error_types": ("double_count",),
        "label_de": ("als Summe beschrieben, liest aber dasselbe wie ihr "
                     "Bestandteil"),
        "contradiction": True,
        "strong": True,
        "self_provable": True,
        "gate_tier": "report_only",   # already gated by the self_provable gate
        "explanation_de": ("als Summe beschrieben, liest aber genau dasselbe "
                           "wie einer ihrer eigenen Bestandteile — das ist AUF "
                           "DIESEM BLATT nachweisbar, keine Enthaltung mit "
                           "Verweis auf ein anderes Blatt löst das auf."),
    },
    "afa_references_rbw_not_ahk": {
        "error_types": ("domain_rule",),
        "label_de": ("als AfA beschrieben, liest aber eine als RBW beschriebene "
                     "Zelle"),
        "contradiction": True,
        "strong": True,
        "self_provable": True,
        "gate_tier": "report_only",
        "explanation_de": ("als AfA/Abschreibung beschrieben, liest aber eine "
                           "Zelle, die Du selbst als RBW/Buchwert beschrieben "
                           "hast — nur bei einer ausdrücklich degressiven "
                           "Methode wäre das korrekt, sonst ein Befund zur "
                           "AfA-Basis."),
    },
    "literal_rate_conflicts": {
        "error_types": ("wrong_rate",),
        "label_de": ("Beschriftung nennt einen Prozentsatz, den die Formel "
                     "nicht verwendet"),
        "contradiction": True,
        "strong": True,
        "self_provable": True,
        "gate_tier": "report_only",
        "explanation_de": ("die Beschriftung nennt einen Prozentsatz, den die "
                           "Formel nicht verwendet — direkter Widerspruch auf "
                           "diesem Blatt."),
    },
    # ---- sweep-borne (agent_tools.anomaly_sweep) --------------------------
    # These three scan every cell on the sheet, rather than only a cell the
    # model happened to calculate().
    "local_band_outlier": {
        # peers are the cell's own contiguous run, not the whole column --
        # catches fill-down drift a whole-column majority is blind to
        "error_types": ("fill_down_drift", "wrong_reference"),
        "label_de": ("Formel bricht aus dem Muster ihrer unmittelbaren "
                     "Nachbarzeilen aus"),
        "contradiction": False,
        "strong": True,
        "self_provable": False,
        "gate_tier": "report_only",
    },
    "isolated_typed_cell": {
        "error_types": ("frozen_value", "wrong_rate"),
        "label_de": ("eingetippte Zahl mitten in einer Formelspalte "
                     "(oben und unten Formeln)"),
        "contradiction": True,
        "strong": True,
        "self_provable": True,
        "gate_tier": "high",
        "explanation_de": ("in dieser Spalte stehen ober- UND unterhalb "
                           "Formeln, hier aber eine von Hand eingetippte Zahl "
                           "— entweder wurde eine Formel überschrieben oder "
                           "hier wurde von Hand gerechnet. Auf diesem Blatt "
                           "nachweisbar: per calculate nachrechnen und das "
                           "Ergebnis per record_finding oder "
                           "record_abstention festhalten."),
    },
    "aggregate_range_gap": {
        "error_types": ("off_by_one_range", "omitted_term"),
        "label_de": ("Summenbereich überspringt eine gefüllte Zelle derselben "
                     "Spalte"),
        "contradiction": True,
        "strong": True,
        "self_provable": True,
        "gate_tier": "high",
        "explanation_de": ("der Summenbereich lässt eine gefüllte Zelle "
                           "derselben Spalte aus, die zwischen dem Bereich und "
                           "der Summe selbst liegt. Prüfe, ob sie zur Summe "
                           "gehört — auf diesem Blatt nachweisbar."),
    },
    "aggregate_range_gap_subtotal": {
        # the benign sibling of the above: skipping a subtotal is normally
        # correct (avoids double-counting), but occasionally the wrong one
        "error_types": ("double_count",),
        "label_de": ("Summenbereich überspringt eine Zwischensumme "
                     "(meist korrekt)"),
        "contradiction": False,
        "strong": False,
        "self_provable": False,
        "gate_tier": "report_only",
    },
}

# The per-entry fields anomaly_dispositions carries through to the report.
ANOMALY_ENTRY_EXTRA_FIELDS = (
    "label", "expected_sources", "actually_reads", "declared_role",
    "self_provable", "detail", "gate_tier",
)


# --------------------------------------------------------------------------
# Accessors -- the derived views the rest of the package imports instead of
# maintaining its own copy.
# --------------------------------------------------------------------------
def signal(name):
    """The registry entry for `name`, or None if it is not registered."""
    return SIGNALS.get(name)


def label_de(name):
    """Reader-facing German label; falls back to the raw key if unregistered."""
    entry = SIGNALS.get(name)
    return entry["label_de"] if entry else name


def explanation_de(name):
    """Model-facing remedy sentence, or None when this signal never reaches
    the model as a plan_table note."""
    return (SIGNALS.get(name) or {}).get("explanation_de")


def reason_labels():
    """name -> label_de for every signal."""
    return {name: entry["label_de"] for name, entry in SIGNALS.items()}


def contradiction_signals():
    """Signals that positively claim something is wrong, as opposed to
    reporting a coverage gap."""
    return tuple(name for name, entry in SIGNALS.items()
                 if entry.get("contradiction"))


def strong_signals():
    """Signals that sort first in anomaly_dispositions."""
    return tuple(name for name, entry in SIGNALS.items()
                 if entry.get("strong"))


def self_provable_signals():
    """Signals provable within one sheet."""
    return frozenset(name for name, entry in SIGNALS.items()
                     if entry.get("self_provable"))


def kind_explanations():
    """name -> explanation_de, for the signals that have one."""
    return {name: entry["explanation_de"] for name, entry in SIGNALS.items()
            if entry.get("explanation_de")}


def gate_tier(name):
    """"high" (blocks close_table) or "report_only". An unregistered signal
    is treated as report_only: a new detector must opt IN to gating, so
    forgetting to register one can never silently start blocking a run."""
    return (SIGNALS.get(name) or {}).get("gate_tier", "report_only")


def error_types_of(name):
    """Which of the 11 error types this signal is evidence for — a tuple,
    since several detectors are genuinely evidence for more than one."""
    return (SIGNALS.get(name) or {}).get("error_types", ())


def error_type_rows():
    """One row per error type, in display order, for the report's coverage
    matrix: id, bucket, labels, whether a deterministic detector exists,
    and which signals feed it."""
    rows = []
    for type_id in ERROR_TYPE_ORDER:
        spec = ERROR_TYPES[type_id]
        rows.append({
            "id": type_id,
            "bucket": spec["bucket"],
            "bucket_label_de": BUCKET_LABELS_DE[spec["bucket"]],
            "label_de": spec["label_de"],
            "explanation_de": spec["explanation_de"],
            "deterministic": spec["deterministic"],
            "signals": tuple(name for name, entry in SIGNALS.items()
                             if type_id in (entry.get("error_types") or ())),
        })
    return rows


