"""FROM-SCRATCH Phase 2 evidence builder. No reference to the old core.ttl.

For a full inventory of candidate semantic concepts (defined by German label
patterns spanning the whole municipal-fee-calculation domain), report per
concept: how many workbooks, how many distinct TOPICS, how many distinct
(sheet,column) COORDINATES it appears at (the independence signal — a concept
seen at many workbooks but ONE coordinate is a template clone, not independent
evidence), and sample citations tagged by topic.

This grounds the fresh taxonomy in what the corpus actually shows, so the
clustering doc is evidence-driven rather than memory-driven. The clustering
JUDGMENT (which patterns are one concept, which survive admission) stays with
the human-reviewed markdown.
"""
import json
import os
import re
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
CENSUS = os.path.join(HERE, "census.jsonl")


def topic_of(workbook):
    w = workbook.lower()
    if "bestattung" in w:
        return "Bestattung"
    if "abwasser" in w or "sw_nw" in w or "gbnk" in w or "_rw_" in w or "gbnk_sw" in w:
        return "Abwasser"
    if "kita" in w or "kindergarten" in w:
        return "KiTa"
    if "unterkunft" in w or "obdach" in w:
        return "Unterkunft"
    if "wasser" in w or w.startswith("wv") or "wv_" in w or "nachkalkulationwv" in w:
        return "Wasser"
    return "GBK/other"


# Full-domain concept patterns (from-scratch; NOT derived from core.ttl class
# names — derived from what these calculations contain). Each concept = a
# regex over the normalized label. Deliberately broad clustering; the doc
# refines. Order-independent (a label may match several — reported per concept).
CONCEPTS = {
    # --- Assets / depreciation ---
    "AcquisitionCost (AHK)": r"\bahk\b|anschaffungs.*herstellungs|anschaffungswert|herstellungskost",
    "AssetAddition (Zugang)": r"\bzugang|zugänge",
    "AssetDisposal (Abgang)": r"\babgang|abgänge",
    "Reclassification (Umbuchung)": r"umbuchung",
    "WriteUp (Zuschreibung)": r"zuschreibung",
    "AnnualDepreciation (AfA)": r"\bafa\b|abschreibung",
    "DepreciationRate (AfA-Satz)": r"afa[- ]?satz|abschreibungssatz",
    "AccumulatedDepreciation": r"kumuli.*abschreib|aufgelaufen.*abschreib|wertberichtigung",
    "ResidualBookValue (RBW)": r"restbuchwert|\brbw\b|restwert|buchwert",
    "UsefulLife (Nutzungsdauer)": r"nutzungsdauer|\bnd\b|lebensdauer|restnutzung",
    "DepreciationStart": r"beginn.*abschreib|afa[- ]?beginn|anschaffungs.?datum",
    # --- Capital / interest ---
    "Capital base": r"\bkapital|anlagekapital|gebundenes kapital|kapitalbasis",
    "InterestRate": r"zinssatz|zinsfuß",
    "InterestAmount": r"kalkulatorische zinsen|\bzinsen\b|verzinsung",
    "BorrowedCapitalInterest": r"fremdkapital|fk[- ]?zins",
    "EquityInterest": r"eigenkapital|ek[- ]?verzins",
    # --- Costs ---
    "OperatingCost": r"betriebskosten|laufende.*kosten|sachkosten|unterhaltung",
    "PersonnelCost": r"personal(kosten|aufwand|aufwendung)",
    "AdministrativeCost": r"verwaltungskosten|verwaltungskostenumlage|gemeinkosten",
    "ImputedCost": r"kalkulatorische kosten|kalk.*kosten",
    "CostCenter": r"kostenstelle|kostenst",
    "NonChargeableCost (nicht ansatzfähig)": r"ansatzfähig|ansatzfaehig|nicht ansatz",
    # --- Revenue / deductions ---
    "Revenue": r"erlös|ertrag|einnahme|gebühreneinnahm",
    "Subsidy/Contribution deduction": r"zuschuss|zuschüsse|beiträge|auflösung.*zuschü|ertragszuschü",
    # --- Usage / allocation ---
    "AssessmentBase (Bemessungsgrundlage)": r"bemessungsgrundlage|bemessungseinheit|maßstab|verbrauch",
    "EquivalenceCoefficient/Weighting": r"äquivalenz|gewichtung",
    "AllocationKey (Schlüssel)": r"verteilungsschlüssel|umlageschlüssel|^schlüssel|verteilung auf",
    # --- Adjustment ---
    "OverUnderRecovery": r"überdeckung|unterdeckung|über-/unter|über/unter",
    "Settlement (Ausgleich/Verrechnung)": r"ausgleich|verrechnung",
    # --- Final result ---
    "UnitCost / Fee (Gebühr)": r"gebührensatz|gebühr pro|gebühr je|entgelt|gebührenobergrenze",
    "ChargeableEvent (Gebührentatbestand)": r"gebührentatbestand",
    # --- Periods / rollforward / forecast ---
    "CalculationYear": r"kalkulationsjahr|haushaltsjahr|\bhhj\b|wirtschaftsjahr",
    "OpeningClosingBalance": r"anfangsbestand|endbestand|anfangsstand|endstand|e_stand|a_stand",
    "Forecast/Planned basis": r"prognos|geplant|voraussichtlich|\bplan\b",
    "PriceEscalation": r"preissteigerung|steigerungsrate|indexierung|preisindex",
    # --- Meta / audit-internal ---
    "EmbeddedControl (Kontrolle)": r"^kontrolle|kontrolle ",
    "AuxiliaryColumn (Hilfsspalte)": r"hilfsspalte|hilfssp\.|nebenrechnung",
    "Total/Subtotal": r"^summe|gesamtkosten|gesamtsumme|zwischensumme|zwischenergebnis|^gesamt$",
}


def normalize(label):
    return re.sub(r"\s+", " ", label.strip().lower()).replace("\n", " ")


def main():
    rows = [json.loads(l) for l in open(CENSUS, encoding="utf-8")]
    stats = {c: {"wb": set(), "topics": set(), "coords": set(),
                 "cites": defaultdict(list)} for c in CONCEPTS}
    compiled = {c: re.compile(p, re.I) for c, p in CONCEPTS.items()}

    for r in rows:
        wb = r["workbook"]
        t = topic_of(wb)
        for s in r.get("sheets", []):
            sheet = s["sheet"]
            for col, h in s.get("headers", {}).items():
                if not h:
                    continue
                nl = normalize(h)
                if len(nl) < 2 or len(nl) > 70:
                    continue
                for c, rx in compiled.items():
                    if rx.search(nl):
                        st = stats[c]
                        st["wb"].add(wb)
                        st["topics"].add(t)
                        st["coords"].add((sheet, col))
                        if len(st["cites"][t]) < 2:
                            st["cites"][t].append((wb[:26], sheet[:14], col, h.strip().replace("\n", " ")[:34]))

    # Report ordered by (topic breadth, coordinate independence)
    order = sorted(CONCEPTS, key=lambda c: (-len(stats[c]["topics"]),
                                            -len(stats[c]["coords"]),
                                            -len(stats[c]["wb"])))
    print("%-42s %3s %3s %5s   %s" % ("CONCEPT", "wb", "top", "coord", "independence"))
    print("-" * 100)
    for c in order:
        st = stats[c]
        nwb, ntop, ncoord = len(st["wb"]), len(st["topics"]), len(st["coords"])
        # independence heuristic: coords/wb ratio. ~1 coord across many wb = template clone.
        indep = "TEMPLATE-CLONE" if (nwb >= 5 and ncoord <= 2) else \
                ("independent" if ncoord >= max(4, nwb * 0.4) else "mixed")
        print("%-42s %3d %3d %5d   %s" % (c, nwb, ntop, ncoord, indep))
    print()
    print("=== sample citations per concept (topic: workbook | sheet!col | label) ===")
    for c in order:
        st = stats[c]
        if not st["wb"]:
            print("\n### %s  — NO MATCHES (concept name may be wrong / absent)" % c)
            continue
        print("\n### %s  [%dwb, %dtopics, %dcoords]" % (
            c, len(st["wb"]), len(st["topics"]), len(st["coords"])))
        for t in sorted(st["cites"]):
            for cite in st["cites"][t][:1]:
                print("   %-11s %s | %s!%s | \"%s\"" % (t, cite[0], cite[1], cite[2], cite[3]))


if __name__ == "__main__":
    main()
