"""Phase 2 aggregation helper (mechanical part only — the clustering JUDGMENT
stays with the model reading this output). Surfaces recurring header labels
across the census, tags each by inferred workbook topic, filters obvious
noise, and flags labels whose German keywords already map to an existing
core.ttl concept. Output is a ranked TSV-ish digest to stdout.
"""
import json
import os
import re
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
CENSUS = os.path.join(HERE, "census.jsonl")


def topic_of(workbook):
    w = workbook.lower()
    # order matters: check more specific patterns first
    if "bestattung" in w or "gbk bestattung" in w:
        return "Bestattung"
    if "abwasser" in w or re.search(r"\bsw[_ ]", w) or "gbnk" in w or "_rw_" in w \
            or "sw_nw" in w or "sw_rw" in w:
        return "Abwasser"
    if "kita" in w or "kindergarten" in w or "betreuung" in w:
        return "KiTa"
    if "unterkunft" in w or "obdach" in w or "flüchtl" in w or "asyl" in w:
        return "Unterkunft"
    if "wasser" in w or re.search(r"\bwv[_ ]", w) or w.startswith("wv") \
            or "gbk wasser" in w or "nachkalkulationwv" in w or "gbk_" in w:
        return "Wasser"
    if "gag" in w or "gbk" in w:
        return "GBK_generic"  # GBK/GAG without a clear topic keyword
    return "unknown"


NOISE_RE = re.compile(
    r"^\s*$|^[\d.,%/:\-\s]+$|^[A-Za-z]$"  # blank, pure numeric/date, single letter
)
DATE_RE = re.compile(r"^\d{1,2}\.\d{1,2}\.(\d{2,4})?$|^\d{4}$|^20\d\d$")


def is_noise(label):
    l = label.strip()
    if len(l) < 2:
        return True
    if NOISE_RE.match(l):
        return True
    if DATE_RE.match(l):
        return True
    if len(l) > 60:  # long instructional sentences, not concept labels
        return True
    return False


def normalize(label):
    l = label.strip().lower()
    l = re.sub(r"\s+", " ", l)
    l = l.replace("\n", " ")
    l = re.sub(r"[.:;,!?()]+$", "", l)
    return l


# German keyword -> existing core.ttl concept it already maps to. Used only to
# FLAG "already covered"; not authoritative (verified manually against
# core.ttl). Deliberately conservative — a keyword hit means "probably
# already grounded, look closer", not "definitely skip".
COVERED = {
    r"ahk|anschaffungs|herstellungskost": "AcquisitionCostValue",
    r"\bafa\b|abschreibung": "AnnualDepreciationValue/AccumulatedDepreciationValue",
    r"restbuchwert|\brbw\b|restwert": "ResidualBookValue",
    r"zugang|zugänge": "AssetAdditionValue",
    r"abgang|abgänge": "AssetDisposal*",
    r"umbuchung": "AssetReclassification*",
    r"zuschreibung": "WriteUpValue",
    r"zins|verzinsung": "InterestRate/InterestAmount/InterestCalculation",
    r"kapital": "CapitalValue",
    r"überdeckung|unterdeckung|über-/unter|ausgleich|verrechnung": "AdjustmentValue/AdjustmentSection",
    r"gebühr|entgelt|satz je|je m³|je cbm|€/m|preis je": "UnitCost",
    r"summe|gesamt|zwischensumme|zwischenergebnis|teilsumme": "Subtotal/TotalValue",
    r"erlös|ertrag|einnahme": "RevenueItem/RevenueBlock",
    r"kosten": "CostItem/CostBlock (generic)",
    r"nutzungsdauer|\bnd\b|lebensdauer": "usefulLifeYears (property)",
    r"menge|m³|cbm|einheit|maßstab|verteil|umlage": "UsageMetric/AssessmentBase",
}


def covered_by(norm_label):
    hits = []
    for pat, concept in COVERED.items():
        if re.search(pat, norm_label):
            hits.append(concept)
    return hits


def main():
    rows = [json.loads(l) for l in open(CENSUS, encoding="utf-8")]

    # topic distribution
    topic_wb = defaultdict(list)
    for r in rows:
        topic_wb[topic_of(r["workbook"])].append(r["workbook"])
    print("=== TOPIC DISTRIBUTION (inferred from filename) ===")
    for t, wbs in sorted(topic_wb.items(), key=lambda x: -len(x[1])):
        print("  %-14s %2d workbooks" % (t, len(wbs)))
    print()

    # label -> {workbooks, topics, citations}
    agg = defaultdict(lambda: {"wb": set(), "topics": set(), "cites": [], "raw": set()})
    for r in rows:
        topic = topic_of(r["workbook"])
        for s in r.get("sheets", []):
            for col, h in s.get("headers", {}).items():
                if not h or is_noise(h):
                    continue
                norm = normalize(h)
                if not norm:
                    continue
                a = agg[norm]
                a["wb"].add(r["workbook"])
                a["topics"].add(topic)
                a["raw"].add(h.strip().replace("\n", " "))
                if len(a["cites"]) < 3:
                    a["cites"].append("%s|%s|%s" % (r["workbook"][:28], s["sheet"][:14], col))

    # Candidate = recurs across >=2 workbooks AND not obviously covered.
    # Sort by cross-topic breadth first, then workbook count.
    items = []
    for norm, a in agg.items():
        if len(a["wb"]) < 2:
            continue
        cov = covered_by(norm)
        items.append((norm, a, cov))

    # Group A: NOT covered by any keyword, multi-topic — highest interest
    print("=== GROUP A: recurring, NOT keyword-covered, multi-topic (>=2 topics) ===")
    ga = [x for x in items if not x[2] and len(x[1]["topics"] - {"unknown", "GBK_generic"}) >= 2]
    ga.sort(key=lambda x: (-len(x[1]["topics"]), -len(x[1]["wb"])))
    for norm, a, cov in ga[:80]:
        print("  [%2dwb %s] %s" % (
            len(a["wb"]), ",".join(sorted(a["topics"])), list(a["raw"])[0][:50]))
    print("  ... (%d total in group A)" % len(ga))
    print()

    # Group B: NOT covered, single real topic (topic-specific candidates —
    # likely REJECTED later, but must be surfaced honestly)
    print("=== GROUP B: recurring, NOT keyword-covered, single-topic ===")
    gb = [x for x in items if not x[2] and len(x[1]["topics"] - {"unknown", "GBK_generic"}) == 1]
    gb.sort(key=lambda x: -len(x[1]["wb"]))
    for norm, a, cov in gb[:50]:
        realtopics = a["topics"] - {"unknown", "GBK_generic"}
        print("  [%2dwb %s] %s" % (
            len(a["wb"]), ",".join(sorted(realtopics)), list(a["raw"])[0][:50]))
    print("  ... (%d total in group B)" % len(gb))
    print()

    # Group C: covered — report count only (sanity check the ontology is used)
    print("=== GROUP C: recurring but keyword-covered (already grounded, sample) ===")
    gc = [x for x in items if x[2]]
    gc.sort(key=lambda x: -len(x[1]["wb"]))
    for norm, a, cov in gc[:25]:
        print("  [%2dwb] %-40s -> %s" % (len(a["wb"]), list(a["raw"])[0][:40], cov[0]))
    print("  ... (%d total in group C)" % len(gc))


if __name__ == "__main__":
    main()
