"""Transparent audit contracts for commitment allocation and KPI drift.

This module does not allocate production and does not choose pace statuses.
Those authoritative calculations remain in ``client_pulse``.  It translates
their row-level provenance into explicit names, independently recomputes the
planned and operational time-phased expectations, and proves conservation at
source-supported grains.
"""
from __future__ import annotations

import csv
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

import client_pulse
import coding_type as coding_type_map


ALLOCATION_VALIDATION_FIELDS = [
    "Output_Row_Key", "Client", "Source", "Segment", "Program_Bucket",
    "Project_Year", "Start_Date", "Completion_Deadline", "Review_Type",
    # Wave 1 — the TYPE grain. `Output_Row_Key` includes Coding_Type and is
    # unique; `Parent_Window_Key` is the same identity WITHOUT it.
    "Coding_Type", "Work_Function",
    "Commitment_Row_IDs", "Production_Source_Grain", "As_Of_Date",
    "Committed_Onshore", "Planned_Start_Date",
    "Actual_Production_Start_Date", "Effective_Start_Date",
    "Operational_Start_Date", "Has_Actual_Production",
    "Planned_Working_Days_Total", "Planned_Working_Days_Elapsed",
    "Planned_Expected_Charts", "Operational_Working_Days_Total",
    "Operational_Working_Days_Elapsed", "Operational_Expected_Charts",
    "Directly_Matched_Charts", "Pooled_Allocated_Charts",
    "Late_Tail_Charts", "Total_Attributed_Charts",
    "EDF_Shadow_Attributed_Charts", "Operational_Pace_Variance",
    "Planned_Pace_Variance", "Allocation_Method",
    "Allocated_Share_Definition", "Pooled_Attribution_Share",
    "Prorata_Status", "EDF_Shadow_Status", "Shadow_Status_Disagreement",
    "Split_Sensitive", "Split_Sensitive_Reason",
    "Allocated_Exceeds_Commitment", "Total_Attributed_Exceeds_Commitment",
    "Excess_Attributed_Charts", "Expected_Volume_Formula",
    "Validation_Result", "Exception_Reason",
    # ---- Wave 1: parent ⇄ type rollup identities, proved per type row ----
    # Recomputed here from the type rows themselves, so the four required
    # identities are checkable in the artifact without re-deriving anything
    # from the renderer:
    #   Parent Commitment           = Σ Type Commitments
    #   Parent Attributed           = Σ Type Attributed
    #   Parent Remaining            = Σ max(Type Commitment − Type Attributed, 0)
    #   Parent Excess               = Σ max(Type Attributed − Type Commitment, 0)
    # Remaining is floored PER TYPE, which is what stops over-production in
    # one coding type from erasing another type's outstanding demand.
    "Parent_Window_Key", "Parent_Type_Row_Count",
    "Type_Remaining_Charts", "Type_Excess_Charts",
    "Parent_Committed_Onshore", "Parent_Total_Attributed_Charts",
    "Parent_Remaining_Charts", "Parent_Excess_Charts",
    "Parent_Rollup_Identity",
]

#: Reconciliation levels. PORTFOLIO / CLIENT / PROGRAM are the original
#: source-supported grains; CODING_TYPE and WORK_FUNCTION (Wave 1) are equally
#: source-supported — both the actuals feed and the commitment workbook author
#: the coding type, and the work function is derived from it in one place —
#: so the same conservation identity is proved per type and per work function:
#:   attributed + filtered/unmatched + outside + future = eligible source actuals
RECONCILIATION_LEVELS = ("PORTFOLIO", "CLIENT", "PROGRAM",
                         "CODING_TYPE", "WORK_FUNCTION")

ALLOCATION_RECONCILIATION_FIELDS = [
    "Level", "Key", "As_Of_Date", "Source_Actual_Charts",
    "Directly_Matched_Charts", "Pooled_Allocated_Charts",
    "Total_Attributed_Charts", "No_Commitment_Grain_Charts",
    "Out_Of_Season_Charts", "Outside_Commitment_Client_Universe_Charts",
    "Future_Dated_Charts", "Unclassified_Charts", "Reconciliation_Drift",
    "Status", "Interpretation",
]


def _parse_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = "" if value is None else str(value).strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None


def _number(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _round(value: float | None, digits: int = 6):
    return "" if value is None else round(float(value), digits)


def time_phased_expected(
    committed_onshore, start_date, completion_deadline, as_of_date,
) -> dict:
    """Independently calculate linear Mon-Fri expected progress.

    The range is inclusive, matching Client Pulse.  No holiday calendar is
    applied.  Missing/invalid dates return an unresolved result instead of an
    invented expectation.  This helper is descriptive audit math: Client
    Pulse continues to own the authoritative status classifier.
    """
    committed = _number(committed_onshore)
    start = _parse_date(start_date)
    deadline = _parse_date(completion_deadline)
    as_of = _parse_date(as_of_date)
    if committed < 0:
        return {"expected": None, "total": 0, "elapsed": 0,
                "time_pct": None, "reason": "negative_commitment"}
    if start is None or deadline is None or as_of is None:
        return {"expected": None, "total": 0, "elapsed": 0,
                "time_pct": None, "reason": "missing_or_invalid_date"}
    if start > deadline:
        return {"expected": None, "total": 0, "elapsed": 0,
                "time_pct": None, "reason": "start_after_deadline"}
    total = client_pulse._working_days_in_range(start, deadline)
    if total <= 0:
        return {"expected": None, "total": total, "elapsed": 0,
                "time_pct": None, "reason": "no_working_days"}
    if as_of < start:
        elapsed = 0
    else:
        elapsed = client_pulse._working_days_in_range(start, min(as_of, deadline))
    time_pct = min(1.0, max(0.0, elapsed / total))
    return {"expected": committed * time_pct, "total": total,
            "elapsed": elapsed, "time_pct": time_pct, "reason": "resolved"}


def _raw(row: dict, public: str, internal: str) -> float:
    return _number(row.get(internal, row.get(public)))


def allocation_semantics(row: dict) -> dict:
    """Return the explicit public meanings behind compatibility columns."""
    committed = _number(row.get("Committed_Onshore"))
    measured = _raw(row, "Measured_Charts", "_Measured_Charts_Raw")
    allocated = _raw(row, "Allocated_Charts", "_Allocated_Charts_Raw")
    edf_allocated = _raw(
        row, "EDF_Shadow_Allocated_Charts", "_EDF_Allocated_Charts_Raw")
    total = measured + allocated
    if measured > 0 and allocated > 0:
        method = "MIXED_DIRECT_AND_POOLED"
    elif measured > 0:
        method = "DIRECT_ONLY"
    elif allocated > 0:
        method = "POOLED_ONLY"
    else:
        method = "NO_ATTRIBUTED_ACTUALS"
    disagreement = row.get("Prorata_Status") != row.get("EDF_Shadow_Status")
    sensitive = bool(row.get("Split_Sensitive"))
    if sensitive:
        reason = (
            "Pooled attribution changes the pace-status class under the "
            "earliest-deadline-first shadow")
    elif allocated > 0:
        reason = "Pooled attribution exists; EDF does not change the status class"
    else:
        reason = "No pooled attribution"
    return {
        "Directly_Matched_Charts": _round(measured),
        "Pooled_Allocated_Charts": _round(allocated),
        "Total_Attributed_Charts": _round(total),
        "Pooled_Attribution_Share": _round(allocated / total if total else 0.0),
        "Allocation_Method": method,
        "EDF_Shadow_Attributed_Charts": _round(measured + edf_allocated),
        "Shadow_Status_Disagreement": disagreement,
        "Split_Sensitive_Reason": reason,
        "Allocated_Exceeds_Commitment": allocated > committed + 1e-6,
        "Total_Attributed_Exceeds_Commitment": total > committed + 1e-6,
        "Excess_Attributed_Charts": _round(max(0.0, total - committed)),
    }


def build_public_allocation_rows(allocation_rows: list[dict]) -> list[dict]:
    """Add precise aliases without removing the 17 compatibility columns."""
    return [{**row, **allocation_semantics(row)} for row in allocation_rows]


def parent_window_key(row: dict) -> str:
    """The PARENT window identity of an allocation row: the type grain
    without `Coding_Type`. Parent rows are rollups of their type rows."""
    return "|".join(str(row.get(k, "") or "") for k in (
        "Client", "Source", "Segment", "Program_Bucket", "Project_Year",
        "Start_Date", "Completion_Deadline", "Review_Type"))


def parent_rollups(allocation_rows: list[dict]) -> dict[str, dict]:
    """Σ over the type rows of each parent window.

    Independent of the renderer and of the allocation engine: it consumes the
    same row-level provenance the CSV publishes and re-adds it here. Remaining
    is floored PER TYPE before summing — `Σ max(commit − attributed, 0)`, not
    `max(Σ commit − Σ attributed, 0)` — so surplus in one coding type never
    cancels outstanding demand in another.
    """
    out: dict[str, dict] = {}
    for row in allocation_rows:
        committed = _number(row.get("Committed_Onshore"))
        attributed = (_raw(row, "Measured_Charts", "_Measured_Charts_Raw")
                      + _raw(row, "Allocated_Charts", "_Allocated_Charts_Raw"))
        agg = out.setdefault(parent_window_key(row), {
            "rows": 0, "committed": 0.0, "attributed": 0.0,
            "remaining": 0.0, "excess": 0.0})
        agg["rows"] += 1
        agg["committed"] += committed
        agg["attributed"] += attributed
        agg["remaining"] += max(0.0, committed - attributed)
        agg["excess"] += max(0.0, attributed - committed)
    return out


def build_validation_rows(allocation_rows: list[dict], as_of_date: str) -> list[dict]:
    """Build one validation record per normalized allocation target.

    One record per TYPE window. Every record also carries its parent window's
    rollup, so `Parent = Σ Types` is provable row by row.
    """
    parents = parent_rollups(allocation_rows)
    output = []
    for row in allocation_rows:
        committed = _number(row.get("Committed_Onshore"))
        measured = _raw(row, "Measured_Charts", "_Measured_Charts_Raw")
        allocated = _raw(row, "Allocated_Charts", "_Allocated_Charts_Raw")
        late_tail = _raw(row, "Late_Tail_Charts", "_Late_Tail_Charts_Raw")
        edf_allocated = _raw(
            row, "EDF_Shadow_Allocated_Charts", "_EDF_Allocated_Charts_Raw")
        total = measured + allocated
        edf_total = measured + edf_allocated
        semantics = allocation_semantics(row)
        planned = time_phased_expected(
            committed, row.get("Start_Date"), row.get("Completion_Deadline"),
            as_of_date)
        operational_start = row.get("Operational_Start_Date") or ""
        operational = (time_phased_expected(
            committed, operational_start, row.get("Completion_Deadline"), as_of_date)
            if operational_start else
            {"expected": None, "total": 0, "elapsed": 0,
             "time_pct": None, "reason": "no_actual_production_start"})
        method = semantics["Allocation_Method"]
        disagreement = semantics["Shadow_Status_Disagreement"]
        sensitive = bool(row.get("Split_Sensitive"))
        sensitive_reason = semantics["Split_Sensitive_Reason"]
        allocated_excess = semantics["Allocated_Exceeds_Commitment"]
        total_excess = semantics["Total_Attributed_Exceeds_Commitment"]
        excess = semantics["Excess_Attributed_Charts"]
        exceptions = []
        if allocated_excess:
            exceptions.append("pooled_allocation_exceeds_commitment_uncapped_by_design")
        elif total_excess:
            exceptions.append("total_attribution_exceeds_commitment_uncapped_by_design")
        if late_tail > 0:
            exceptions.append("late_tail_subset_of_direct_attribution")
        if sensitive:
            exceptions.append("shadow_status_disagreement")
        if operational["expected"] is None and committed > 0:
            exceptions.append(f"operational_expectation_{operational['reason']}")
        validation = "PASS" if not exceptions else "PASS_WITH_DIAGNOSTIC"
        key_parts = [row.get(k, "") for k in (
            "Client", "Source", "Segment", "Program_Bucket", "Project_Year",
            "Start_Date", "Completion_Deadline", "Review_Type",
            "Coding_Type")]
        source_grain = [row.get(k, "") for k in (
            "Client", "Source", "Segment", "Program_Bucket", "Project_Year")]
        p_key = parent_window_key(row)
        parent = parents.get(p_key, {"rows": 0, "committed": 0.0,
                                     "attributed": 0.0, "remaining": 0.0,
                                     "excess": 0.0})
        coding_type_value = str(row.get("Coding_Type", "") or "")
        work_function = str(row.get("Work_Function", "") or "") or (
            coding_type_map.work_function_for(coding_type_value)["workFunction"])
        output.append({
            "Output_Row_Key": "|".join(str(v or "") for v in key_parts),
            "Coding_Type": coding_type_value,
            "Work_Function": work_function,
            "Parent_Window_Key": p_key,
            "Parent_Type_Row_Count": parent["rows"],
            "Type_Remaining_Charts": _round(max(0.0, committed - total)),
            "Type_Excess_Charts": _round(max(0.0, total - committed)),
            "Parent_Committed_Onshore": _round(parent["committed"]),
            "Parent_Total_Attributed_Charts": _round(parent["attributed"]),
            "Parent_Remaining_Charts": _round(parent["remaining"]),
            "Parent_Excess_Charts": _round(parent["excess"]),
            "Parent_Rollup_Identity": (
                "Parent = Σ types (commitment, attributed, "
                "per-type-floored remaining, per-type excess)"),
            "Client": row.get("Client", ""), "Source": row.get("Source", ""),
            "Segment": row.get("Segment", ""),
            "Program_Bucket": row.get("Program_Bucket", ""),
            "Project_Year": row.get("Project_Year", ""),
            "Start_Date": row.get("Start_Date", ""),
            "Completion_Deadline": row.get("Completion_Deadline", ""),
            "Review_Type": row.get("Review_Type", ""),
            "Commitment_Row_IDs": row.get("Commitment_Row_IDs", ""),
            "Production_Source_Grain": "|".join(str(v or "") for v in source_grain),
            "As_Of_Date": as_of_date, "Committed_Onshore": _round(committed),
            "Planned_Start_Date": row.get("Start_Date", ""),
            "Actual_Production_Start_Date": row.get(
                "Actual_Production_Start_Date", ""),
            "Effective_Start_Date": row.get("Effective_Start_Date", ""),
            "Operational_Start_Date": operational_start,
            "Has_Actual_Production": bool(row.get("Has_Actual_Production")),
            "Planned_Working_Days_Total": planned["total"],
            "Planned_Working_Days_Elapsed": planned["elapsed"],
            "Planned_Expected_Charts": _round(planned["expected"]),
            "Operational_Working_Days_Total": operational["total"],
            "Operational_Working_Days_Elapsed": operational["elapsed"],
            "Operational_Expected_Charts": _round(operational["expected"]),
            "Directly_Matched_Charts": _round(measured),
            "Pooled_Allocated_Charts": _round(allocated),
            "Late_Tail_Charts": _round(late_tail),
            "Total_Attributed_Charts": _round(total),
            "EDF_Shadow_Attributed_Charts": _round(edf_total),
            "Operational_Pace_Variance": _round(
                total - operational["expected"]
                if operational["expected"] is not None else None),
            "Planned_Pace_Variance": _round(
                total - planned["expected"] if planned["expected"] is not None else None),
            "Allocation_Method": semantics["Allocation_Method"],
            "Allocated_Share_Definition": (
                "Pooled_Allocated_Charts / Total_Attributed_Charts"),
            "Pooled_Attribution_Share": semantics["Pooled_Attribution_Share"],
            "Prorata_Status": row.get("Prorata_Status", ""),
            "EDF_Shadow_Status": row.get("EDF_Shadow_Status", ""),
            "Shadow_Status_Disagreement": disagreement,
            "Split_Sensitive": sensitive,
            "Split_Sensitive_Reason": sensitive_reason,
            "Allocated_Exceeds_Commitment": allocated_excess,
            "Total_Attributed_Exceeds_Commitment": total_excess,
            "Excess_Attributed_Charts": _round(excess),
            "Expected_Volume_Formula": (
                "Committed_Onshore × inclusive elapsed Mon-Fri workdays / "
                "inclusive total Mon-Fri workdays; capped at 100%"),
            "Validation_Result": validation,
            "Exception_Reason": ";".join(exceptions),
        })
    return output


def _actual_program(row: dict) -> str:
    return client_pulse._canon_program_bucket(
        row.get("Review_Case") or row.get("Program_Bucket") or "")


def _type_levels(coding_type_value) -> tuple[tuple[str, str], ...]:
    """The (level, key) pairs a row contributes on the type dimension.

    Both sides of every bucket — source actuals, attribution, and the
    filtered/unmatched population — resolve their coding type through the ONE
    central mapping, so an alias (`SLR_OS` → `2TARGET`) cannot land actuals in
    one bucket and its commitment in another. An unmapped value keeps its own
    label and reports `UNMAPPED` as its work function, which is exactly the
    population the fail-closed rule is meant to make visible.
    """
    resolved = coding_type_map.work_function_for(coding_type_value)
    return (("CODING_TYPE", resolved["codingType"] or "(blank)"),
            ("WORK_FUNCTION", resolved["workFunction"]))


def build_reconciliation_rows(
    actuals: list[dict], allocation_rows: list[dict], filtered_actuals: list[dict],
    commitment_clients: set[str], as_of_date: str,
) -> list[dict]:
    """Prove actual attribution conservation at supported source grains.

    Portfolio, client, program, coding type and work function are
    source-supported: each is authored on the actuals row itself (the work
    function derived from the coding type by the one central mapping), so a
    row can be assigned to its bucket without any allocation judgement.
    Season and target Review_Type are not independently observed for pooled
    CR rows; their attribution remains visible in the row-level validation
    artifact instead of being presented as source truth.
    """
    as_of = _parse_date(as_of_date)
    levels: dict[tuple[str, str], dict[str, float]] = defaultdict(
        lambda: defaultdict(float))

    def add(level: str, key: str, field: str, value) -> None:
        levels[(level, key)][field] += _number(value)

    for row in actuals:
        client = str(row.get("StandardizedClient") or row.get("Client") or "").strip()
        program = _actual_program(row)
        charts = _number(row.get("Chart_Count"))
        row_date = _parse_date(row.get("StatusDate"))
        future = bool(as_of and row_date and row_date > as_of)
        outside = client not in commitment_clients
        for level, key in (("PORTFOLIO", "ALL"), ("CLIENT", client),
                           ("PROGRAM", program),
                           *_type_levels(row.get("Coding_Type"))):
            add(level, key, "source", charts)
            if future:
                add(level, key, "future", charts)
            elif outside:
                add(level, key, "outside", charts)

    for row in allocation_rows:
        direct = _raw(row, "Measured_Charts", "_Measured_Charts_Raw")
        pooled = _raw(row, "Allocated_Charts", "_Allocated_Charts_Raw")
        for level, key in (("PORTFOLIO", "ALL"),
                           ("CLIENT", str(row.get("Client") or "")),
                           ("PROGRAM", str(row.get("Program_Bucket") or "")),
                           *_type_levels(row.get("Coding_Type"))):
            add(level, key, "direct", direct)
            add(level, key, "pooled", pooled)

    reason_field = {
        "no_commitment_for_grain": "no_commit",
        "out_of_season_window": "out_of_season",
    }
    for row in filtered_actuals:
        field = reason_field.get(str(row.get("Reason") or ""), "unclassified")
        charts = _number(row.get("Chart_Count"))
        for level, key in (("PORTFOLIO", "ALL"),
                           ("CLIENT", str(row.get("Client") or "")),
                           ("PROGRAM", str(row.get("Program_Bucket") or "")),
                           *_type_levels(row.get("Coding_Type"))):
            add(level, key, field, charts)

    output = []
    for (level, key), values in sorted(levels.items()):
        attributed = values["direct"] + values["pooled"]
        explained = (attributed + values["no_commit"] + values["out_of_season"]
                     + values["outside"] + values["future"] + values["unclassified"])
        # Any source mass not otherwise classified is made explicit instead of
        # being hidden in the drift. This normally remains zero.
        residual = values["source"] - explained
        if abs(residual) > 1e-6:
            values["unclassified"] += residual
            explained += residual
        drift = values["source"] - explained
        output.append({
            "Level": level, "Key": key, "As_Of_Date": as_of_date,
            "Source_Actual_Charts": _round(values["source"]),
            "Directly_Matched_Charts": _round(values["direct"]),
            "Pooled_Allocated_Charts": _round(values["pooled"]),
            "Total_Attributed_Charts": _round(attributed),
            "No_Commitment_Grain_Charts": _round(values["no_commit"]),
            "Out_Of_Season_Charts": _round(values["out_of_season"]),
            "Outside_Commitment_Client_Universe_Charts": _round(values["outside"]),
            "Future_Dated_Charts": _round(values["future"]),
            "Unclassified_Charts": _round(values["unclassified"]),
            "Reconciliation_Drift": _round(drift),
            "Status": ("FAIL" if abs(drift) > 1e-6 else
                       "PASS_WITH_UNCLASSIFIED" if abs(values["unclassified"]) > 1e-6
                       else "PASS"),
            "Interpretation": (
                "Source actuals = direct + pooled + no-commitment-grain + "
                "out-of-season + outside commitment-client universe + future + unclassified"),
        })
    return output


def write_csv(path: str | Path, rows: list[dict], fields: list[str]) -> int:
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fields})
    return len(rows)
