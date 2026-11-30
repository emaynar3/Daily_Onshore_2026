"""Render-input artifacts — written BEFORE the render consumes them (D-89).

A render input is a produced artifact that the renderer itself reads while
building the page. Two rules govern them, both enforced by gates ORD.1a-c:

1. REGISTRY — every produced artifact a render-path module reads must be
   declared in `RENDER_INPUT_ARTIFACTS` (constant NAMES from `paths.py`, so
   redirected builds resolve the redirected location at call time).
2. ORDER — every registered artifact is written from the payload build,
   after its in-memory state is complete and before any render-path read;
   the orchestrator never writes one after `tracker.run` returns.

History: `capacity_calendar_year` reads three artifacts the orchestrator used
to write only after rendering — `commitment_allocation.csv` (attributed
actuals), `client_pulse_start_reconciliation.csv` (effective starts) and
`commitment_allocation_reconciliation.csv` (the §7.6 attribution PASS
precondition). A first build in a clean clone therefore consumed the PREVIOUS
run's files, or their absence, and rendered Cannot Evaluate. That was the
second instance of the pattern TGT.10 closed for
`quality_dimension_exceptions.csv`; this module and the ORD gates are the
general fix (VH authorization 2026-08-05, D-89): the gate is the deliverable,
the reorder is incidental.

Single-writer discipline: these three artifacts are written HERE and only
here; the orchestrator logs from the payload's `renderInputCounts`.
"""
from __future__ import annotations

import csv

import paths
import commitment_allocation_audit

# paths.py constant names (not Path objects: redirected builds re-resolve).
RENDER_INPUT_ARTIFACTS = (
    "COMMITMENT_ALLOCATION_CSV",
    "CLIENT_PULSE_START_RECONCILIATION_CSV",
    "COMMITMENT_ALLOCATION_RECONCILIATION_CSV",
)

# D-29 / D-36 public allocation columns — moved verbatim from the
# orchestrator's `_write_commitment_allocation` (single writer, new home).
ALLOCATION_FIELDS = [
    "Client", "Source", "Segment", "Program_Bucket", "Project_Year",
    "Start_Date", "Completion_Deadline", "Review_Type",
    # Wave 1 — the allocation identity carries the committed coding type and
    # its centrally derived work function (`coding_type.work_function_for`).
    "Coding_Type", "Work_Function",
    "Commitment_Row_IDs", "Committed_Onshore",
    "Measured_Charts", "Allocated_Charts", "Late_Tail_Charts",
    "Allocated_Share", "Prorata_Status", "EDF_Shadow_Status",
    "Split_Sensitive",
    "Directly_Matched_Charts", "Pooled_Allocated_Charts",
    "Total_Attributed_Charts", "Pooled_Attribution_Share",
    "Allocation_Method", "EDF_Shadow_Attributed_Charts",
    "Shadow_Status_Disagreement", "Split_Sensitive_Reason",
    "Allocated_Exceeds_Commitment",
    "Total_Attributed_Exceeds_Commitment", "Excess_Attributed_Charts",
]

START_RECONCILIATION_FIELDS = [
    "Client Pulse key", "Planned start", "Oldest actual record",
    "Effective start", "Start source", "Final status", "Matching rule",
    "Broad client-only match",
]


def write_commitment_allocation(alloc_rows: list[dict]) -> int:
    """commitment_allocation.csv — one row per (client, Review_Type ×
    Coding_Type window), i.e. the TYPE grain. Its parent is the same window
    without Coding_Type; parent totals are the SUM of these rows.

    Always (re)writes so a cleared state leaves no stale rows.
    """
    public_rows = commitment_allocation_audit.build_public_allocation_rows(
        alloc_rows)
    with open(paths.COMMITMENT_ALLOCATION_CSV, "w", encoding="utf-8",
              newline="") as f:
        w = csv.DictWriter(f, fieldnames=ALLOCATION_FIELDS)
        w.writeheader()
        for row in public_rows:
            w.writerow({k: row.get(k, "") for k in ALLOCATION_FIELDS})
    return len(public_rows)


def write_client_pulse_start_reconciliation(rows: list[dict]) -> int:
    """client_pulse_start_reconciliation.csv — the effective-start audit."""
    with open(paths.CLIENT_PULSE_START_RECONCILIATION_CSV, "w",
              encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=START_RECONCILIATION_FIELDS)
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in
                        START_RECONCILIATION_FIELDS})
    return len(rows)


def write_allocation_reconciliation(actuals, alloc_rows, filtered_actuals,
                                    commitment_clients, as_of_date) -> list[dict]:
    """commitment_allocation_reconciliation.csv — §7.6's attribution truth."""
    rows = commitment_allocation_audit.build_reconciliation_rows(
        actuals, alloc_rows, filtered_actuals, commitment_clients, as_of_date)
    commitment_allocation_audit.write_csv(
        paths.COMMITMENT_ALLOCATION_RECONCILIATION_CSV, rows,
        commitment_allocation_audit.ALLOCATION_RECONCILIATION_FIELDS)
    return rows


def write_all(*, actuals, alloc_rows, start_rows, filtered_actuals,
              commitment_clients, as_of_date) -> dict:
    """Write every registered render input; returns counts + the recon rows.

    Called from the payload build after the Pulse payload is complete and
    BEFORE `_build_calendar_year_block` performs the first render-path read.
    """
    n_alloc = write_commitment_allocation(alloc_rows)
    n_start = write_client_pulse_start_reconciliation(start_rows)
    recon_rows = write_allocation_reconciliation(
        actuals, alloc_rows, filtered_actuals, commitment_clients, as_of_date)
    return {
        "commitmentAllocationRows": n_alloc,
        "startReconciliationRows": n_start,
        "allocationReconciliationRows": recon_rows,
    }
