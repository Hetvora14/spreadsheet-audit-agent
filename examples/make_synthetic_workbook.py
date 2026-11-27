"""Create invented input for an offline batch-planning smoke check."""
import argparse
from pathlib import Path
from openpyxl import Workbook


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Synthetic costs"
    for row in [("Item", "Annual cost EUR"), ("Operations", 12000),
                ("Maintenance", 3000), ("Total", "=SUM(B2:B3)"),
                ("Volume m3", 5000), ("Fee EUR per m3", "=B4/B5")]:
        sheet.append(row)
    workbook.save(args.output)
    print(args.output)


if __name__ == "__main__":
    main()
