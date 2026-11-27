"""Phase 5 helper: print the labelled structure of a chosen sheet so its rows
can be classified against the new ontology. Shows column headers (for
asset-register-style sheets keyed by column) and per-row column-A/B labels
with a formula/value hint (for calculation sheets keyed by row).
Usage: python3 dump_sheet.py "<workbook>" "<sheet>" [maxrows]
"""
import sys
import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from structured_agent import sheet_json  # noqa: E402


def main():
    wb, sheet = sys.argv[1], sys.argv[2]
    maxrows = int(sys.argv[3]) if len(sys.argv) > 3 else 55
    path = wb if os.path.isabs(wb) else os.path.join(ROOT, "Test files", wb)
    data = sheet_json.load_workbook_data(path)
    view = sheet_json.sheet_to_json(data, sheet)

    headers = {}
    for row in view.get("rows", []):
        for c in row.get("cells", []):
            if c.get("header") and c["column"] not in headers:
                headers[c["column"]] = c["header"]
    print("### %s :: %s" % (os.path.basename(path), sheet))
    print("HEADERS:", " | ".join("%s=%s" % (k, (v or "").replace(chr(10), " ")[:26])
                                 for k, v in sorted(headers.items()))[:400])
    print("-" * 90)
    shown = 0
    for row in view.get("rows", []):
        cells = row.get("cells", [])
        label = None
        for c in cells:
            if isinstance(c.get("value"), str) and c["value"].strip():
                label = (c["column"], c["value"].strip().replace("\n", " "))
                break
        has_formula = any(c.get("formula") for c in cells)
        nvals = [c for c in cells if isinstance(c.get("value"), (int, float)) and not isinstance(c.get("value"), bool)]
        if label is None and not nvals:
            continue
        tag = "f" if has_formula else ("#" if nvals else " ")
        lab = ("%s:%s" % (label[0], label[1][:44])) if label else "(numeric row)"
        nsample = ("  n=" + ",".join("%s=%s" % (c["column"], round(c["value"], 2) if isinstance(c["value"], float) else c["value"]) for c in nvals[:4])) if nvals else ""
        print("r%-4s [%s] %-46s%s" % (row.get("row"), tag, lab, nsample[:60]))
        shown += 1
        if shown >= maxrows:
            print("... (truncated at %d rows)" % maxrows)
            break


if __name__ == "__main__":
    main()
