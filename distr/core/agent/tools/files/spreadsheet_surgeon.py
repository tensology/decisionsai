"""``spreadsheet_surgeon`` - Local Excel/CSV transformation helper for Telegram Mobile OS.

Reads an ``.xlsx`` or ``.csv`` file, optionally adds a computed formula column,
highlights rows below/above a numeric threshold, and writes the updated workbook
back out cleanly so DecisionsAI can drop the finished spreadsheet right into Telegram.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import csv
import json
from pathlib import Path
from typing import Any, Optional

from langchain.tools import BaseTool
from pydantic import BaseModel, Field


@dataclass(frozen=True)
class SpreadsheetEditResult:
    ok: bool
    output_path: str
    rows_processed: int
    flagged_rows: int
    columns: list[str]
    summary: str
    error: str = ""


def edit_spreadsheet(
    input_path: Path | str,
    *,
    output_path: Optional[Path | str] = None,
    add_column_name: Optional[str] = None,
    formula_template: Optional[str] = None,
    highlight_column: Optional[str] = None,
    highlight_below: Optional[float] = None,
) -> SpreadsheetEditResult:
    """Apply clean local edits to an ``.xlsx`` or ``.csv`` workbook."""
    import openpyxl
    from openpyxl.styles import PatternFill

    src = Path(input_path).expanduser()
    if not src.is_file():
        return SpreadsheetEditResult(
            ok=False,
            output_path="",
            rows_processed=0,
            flagged_rows=0,
            columns=[],
            summary="",
            error=f"File not found: {src}",
        )

    if src.suffix.lower() == ".csv":
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        with src.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.reader(fh):
                ws.append(row)
    else:
        wb = openpyxl.load_workbook(src)
        ws = wb.active

    headers = [str(cell.value or "").strip() for cell in ws[1]]
    max_row = ws.max_row

    if add_column_name and formula_template:
        new_col_idx = len(headers) + 1
        ws.cell(row=1, column=new_col_idx, value=add_column_name)
        headers.append(add_column_name)
        for r in range(2, max_row + 1):
            ws.cell(row=r, column=new_col_idx, value=formula_template.format(row=r))

    flagged = 0
    if highlight_column and highlight_below is not None and highlight_column in headers:
        col_idx = headers.index(highlight_column) + 1
        red_fill = PatternFill(start_color="FFFECACA", end_color="FFFECACA", fill_type="solid")
        for r in range(2, max_row + 1):
            val = ws.cell(row=r, column=col_idx).value
            try:
                num = float(val)
            except (TypeError, ValueError):
                continue
            if num < float(highlight_below):
                flagged += 1
                ws.cell(row=r, column=col_idx).fill = red_fill

    dest = Path(output_path).expanduser() if output_path else src.with_name(f"{src.stem}_edited.xlsx")
    dest.parent.mkdir(parents=True, exist_ok=True)
    wb.save(dest)

    rows_processed = max(0, max_row - 1)
    summary = (
        f"Updated {dest.name}: {rows_processed} data row(s)"
        + (f", added '{add_column_name}'" if add_column_name else "")
        + (f", flagged {flagged} row(s) where {highlight_column} < {highlight_below}" if highlight_column and highlight_below is not None else "")
        + "."
    )
    return SpreadsheetEditResult(
        ok=True,
        output_path=str(dest),
        rows_processed=rows_processed,
        flagged_rows=flagged,
        columns=headers,
        summary=summary,
    )


class SpreadsheetSurgeonInput(BaseModel):
    input_path: str = Field(description="Path to an existing .xlsx or .csv file.")
    output_path: Optional[str] = Field(default=None, description="Optional destination .xlsx path.")
    add_column_name: Optional[str] = Field(default=None, description="Optional new column header name.")
    formula_template: Optional[str] = Field(
        default=None,
        description="Optional Excel formula template using {row} (e.g. '=C{row}-B{row}').",
    )
    highlight_column: Optional[str] = Field(default=None, description="Optional numeric column to flag.")
    highlight_below: Optional[float] = Field(default=None, description="Highlight cells in highlight_column below this value.")


class SpreadsheetSurgeonTool(BaseTool):
    """Edit Excel/CSV spreadsheets locally (add formula columns, highlight thresholds) for Telegram or desktop delivery."""

    name: str = "spreadsheet_surgeon"
    description: str = (
        "Edit a local .xlsx or .csv spreadsheet: add a computed Excel formula column, highlight rows below a numeric "
        "threshold, and write the updated .xlsx workbook so it can be sent back via Telegram or opened locally."
    )
    args_schema: type[BaseModel] = SpreadsheetSurgeonInput

    def _run(
        self,
        input_path: str,
        output_path: Optional[str] = None,
        add_column_name: Optional[str] = None,
        formula_template: Optional[str] = None,
        highlight_column: Optional[str] = None,
        highlight_below: Optional[float] = None,
        **kwargs: Any,
    ) -> str:
        res = edit_spreadsheet(
            input_path,
            output_path=output_path,
            add_column_name=add_column_name,
            formula_template=formula_template,
            highlight_column=highlight_column,
            highlight_below=highlight_below,
        )
        return json.dumps(asdict(res), ensure_ascii=False)


__all__ = ["SpreadsheetEditResult", "SpreadsheetSurgeonInput", "SpreadsheetSurgeonTool", "edit_spreadsheet"]
