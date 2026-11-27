"""Runs in its own subprocess per workbook so openpyxl's memory is fully
released on exit, regardless of Python GC behavior — this is the direct fix
for the 12GB+ RAM blowup a prior single-process, all-91-workbooks pass hit
(session 235ca05a, 2026-07-24). Prints exactly one JSON line to stdout:
either the extracted workbook summary or an {"error": ...} record. Never
raises — a failed workbook must not stop the driver's loop over the rest of
the corpus.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)


def summarize(path):
    from structured_agent import sheet_json

    name = os.path.basename(path)
    data = sheet_json.load_workbook_data(path)
    sheets_out = []
    for sheet_name in data.get("sheets", {}):
        view = sheet_json.sheet_to_json(data, sheet_name)
        headers = {}  # column -> first non-empty header text seen
        row_count = 0
        col_roles = view.get("column_roles", {}) or {}
        for row in view.get("rows", []):
            row_count += 1
            for cell in row.get("cells", []):
                h = cell.get("header")
                col = cell.get("column")
                if h and col not in headers:
                    headers[col] = h
        row_blocks = view.get("row_blocks", []) or []
        sig_groups = view.get("signature_groups", []) or []
        stride = (row_blocks[1]["first_row"] - row_blocks[0]["first_row"]
                  if len(row_blocks) >= 2 else None)
        sheets_out.append({
            "sheet": sheet_name,
            "row_count": row_count,
            "headers": headers,
            "column_roles": dict(col_roles) if isinstance(col_roles, dict) else col_roles,
            "row_block_count": len(row_blocks),
            "row_block_stride": stride,
            "signature_group_count": len(sig_groups),
            "hidden_rows": bool(view.get("hidden_rows")),
            "auto_filter": bool(view.get("auto_filter")),
        })
    defined_names = data.get("defined_names", []) or []
    unresolved_names = [e["name"] for e in defined_names
                        if isinstance(e, dict) and e.get("unresolved")]
    return {
        "workbook": name,
        "sheet_count": len(sheets_out),
        "sheets": sheets_out,
        "unresolved_defined_names": unresolved_names,
    }


def main():
    path = sys.argv[1]
    try:
        result = summarize(path)
    except Exception as exc:  # noqa: BLE001 — must never crash the driver
        result = {"workbook": os.path.basename(path), "error": repr(exc)}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
