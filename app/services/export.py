import csv
import io
from datetime import datetime

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.services.urls import normalize_url

RESULT_COLUMNS = [
    "Company",
    "Website",
    "Country",
    "Industry",
    "Status",
    "Original classification",
    "Reviewed classification",
    "Match score",
    "Evidence coverage",
    "Rationale",
    "Missing information",
    "Analyst notes",
    "Provider",
    "Model",
    "Latency (ms)",
    "Estimated USD",
    "Processing error",
]
PALETTE = {"FIT": ("CFF4E3", "136048"), "MAYBE": ("FFF0CC", "805000"), "NON-FIT": ("FCE1E2", "9C2736")}


def spreadsheet_text(value):
    if not isinstance(value, str):
        return value
    cleaned = ILLEGAL_CHARACTERS_RE.sub("", value)
    significant = cleaned
    while significant.startswith("\ufeff") or (significant and significant[0].isspace()):
        significant = significant[1:]
    if significant.startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")) or cleaned.startswith(
        ("\t", "\r", "\n")
    ):
        return "'" + cleaned
    return cleaned


def rows_for(records: list[dict]):
    rows = []
    for record in records:
        profile = (record["output"] or {}).get("profile", {})
        review = record["review"] or {}
        rows.append(
            [
                record["name"],
                record["website"],
                (profile.get("country") or {}).get("value"),
                (profile.get("industry") or {}).get("value"),
                record["status"],
                record["classification"],
                review.get("classification"),
                record["match_score"],
                record["coverage"],
                record["rationale"],
                ", ".join((record["output"] or {}).get("missing", [])),
                review.get("notes"),
                record["provider"],
                record["model"],
                record["latency_ms"],
                record["cost"],
                record["error"],
            ]
        )
    return rows


def csv_export(records: list[dict]) -> bytes:
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(RESULT_COLUMNS)
    writer.writerows([spreadsheet_text(value) for value in row] for row in rows_for(records))
    return out.getvalue().encode("utf-8-sig")


def evidence_rows(records: list[dict]):
    for record in records:
        output = record["output"] or {}
        for field, value in output.get("profile", {}).items():
            for fact in value if isinstance(value, list) else [value] if value else []:
                for evidence in fact["evidence"]:
                    yield [
                        record["name"],
                        field.replace("_", " ").capitalize(),
                        evidence["quote"],
                        evidence["url"],
                    ]
        for item in output.get("assessments", []):
            label = record["mandate"]["criteria"][item["criterion_index"]]["label"]
            for evidence in item["evidence"]:
                yield [record["name"], label, evidence["quote"], evidence["url"]]


def excel_export(records: list[dict], mandate: dict, date: datetime) -> bytes:
    book = Workbook()
    summary = book.active
    summary.title = "Summary"
    results = book.create_sheet("Screening Results")
    sources = book.create_sheet("Evidence & Sources")
    effective = [(item["review"] or {}).get("classification", item["classification"]) for item in records]
    scores = [item["coverage"] for item in records if item["coverage"] is not None]
    costs = [item["cost"] for item in records]
    summary_rows = [
        ["Metric", "Value"],
        ["Acquisition mandate", mandate["name"]],
        ["Screening date (UTC)", date.strftime("%Y-%m-%d %H:%M")],
        ["Companies", len(records)],
        ["FIT", effective.count("FIT")],
        ["MAYBE", effective.count("MAYBE")],
        ["NON-FIT", effective.count("NON-FIT")],
        ["Failed", sum(row["status"] == "failed" for row in records)],
        ["Average evidence coverage", (sum(scores) / len(scores) / 100) if scores else None],
        [
            "Estimated API cost (USD)",
            sum(costs) if costs and all(cost is not None for cost in costs) else "Unknown",
        ],
    ]
    for sheet, rows, widths in (
        (summary, summary_rows, [32, 54]),
        (
            results,
            [RESULT_COLUMNS, *rows_for(records)],
            [29, 34, 20, 26, 16, 20, 20, 14, 17, 58, 45, 50, 16, 24, 15, 17, 48],
        ),
        (
            sources,
            [["Company", "Criterion or field", "Supporting excerpt", "Source URL"], *evidence_rows(records)],
            [29, 31, 78, 57],
        ),
    ):
        for row in rows:
            sheet.append([spreadsheet_text(value) for value in row])
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        sheet.sheet_view.showGridLines = False
        for index, width in enumerate(widths, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = width
        for cell in sheet[1]:
            cell.fill = PatternFill("solid", fgColor="132541")
            cell.font = Font(bold=True, color="FFFFFF")
        sheet.row_dimensions[1].height = 23
        for row in list(sheet.rows)[1:]:
            for cell in row:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
                if cell.row % 2 == 0:
                    cell.fill = PatternFill("solid", fgColor="F2F5FA")
    if results.max_row > 1:
        for column in ("F", "G"):
            for label, (fill, color) in PALETTE.items():
                results.conditional_formatting.add(
                    f"{column}2:{column}{results.max_row}",
                    FormulaRule(
                        formula=[f'{column}2="{label}"'],
                        fill=PatternFill("solid", fgColor=fill),
                        font=Font(color=color, bold=True),
                    ),
                )
    for sheet, column in ((results, "B"), (sources, "D")):
        for cell in sheet[column][1:]:
            if isinstance(cell.value, str):
                try:
                    cell.hyperlink = normalize_url(cell.value)
                except ValueError:
                    continue
                cell.font = Font(color="2454A4", underline="single")
    summary["B9"].number_format = "0.0%"
    summary["B10"].number_format = '"$"0.0000'
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
