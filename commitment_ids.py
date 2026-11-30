"""Commitment row identity for Onshore_Commitments_v2.xlsx (Commitments sheet).

Every module that reads the Commitments sheet must give a commitment the SAME
ID, because the IDs join modules together (the Client Pulse allocation writes
`Commitment_Row_IDs`, and the calendar-year capacity module reads them back).

The ID is the sheet's own `Row_ID` column, not the row's position in the sheet,
so rows can be deleted, inserted and re-sorted without renumbering the
commitments below them. No calculation depends on the ID: commitments are
matched to actuals and inventory on their business fields (Volume_Source,
Client, Segment, Program_Bucket, Review_Type, Work_Function, Project_Year and
the Start_Date / Completion_Deadline window). The ID is a label for tracing a
row from the audit files back to the workbook.

A row whose Row_ID is blank, not a positive whole number, or already used by
an earlier row is still loaded; it gets the fallback ID
`FALLBACK_ID_OFFSET + sheet row`, which cannot collide with a real Row_ID, and
a data-quality warning names it so the cell can be fixed.

This module imports nothing from the repository, so any module may use it.
"""
from __future__ import annotations

ROW_ID_COLUMN = "Row_ID"
FALLBACK_ID_OFFSET = 1_000_000


def _positive_whole(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if number <= 0 or number != int(number) or number >= FALLBACK_ID_OFFSET:
        return None
    return int(number)


class CommitmentIdAssigner:
    """Assign IDs to commitment rows in sheet order.

    Call `assign(row_id_cell, sheet_row)` once per commitment row, in sheet
    order. Duplicate resolution is first-come in sheet order, so every reader
    of the same workbook assigns the same IDs.
    """

    def __init__(self) -> None:
        self._seen: dict[int, int] = {}
        self.issues: list[dict] = []

    def assign(self, row_id_cell, sheet_row: int) -> int:
        rid = _positive_whole(row_id_cell)
        if rid is not None and rid not in self._seen:
            self._seen[rid] = sheet_row
            return rid
        fallback = FALLBACK_ID_OFFSET + sheet_row
        if rid is None:
            reason = (f"Row_ID={row_id_cell!r} is blank or not a positive whole "
                      f"number")
        else:
            reason = (f"Row_ID {rid} is already used by sheet row "
                      f"{self._seen[rid]}")
        self.issues.append({
            "sheet_row": sheet_row,
            "row_id_cell": row_id_cell,
            "fallback_id": fallback,
            "detail": (f"{reason}; the row is still loaded under ID {fallback}. "
                       f"Give it a unique Row_ID (next number after the highest)."),
        })
        return fallback


def dq_warnings(issues: list[dict], source_file: str) -> list[dict]:
    """`data_quality_warnings.csv` rows for the assigner's issues."""
    return [{
        "source_file": source_file,
        "check": "commitment_row_id_invalid",
        "key": f"sheet row {i['sheet_row']}",
        "severity": "WARN",
        "detail": i["detail"],
    } for i in issues]
