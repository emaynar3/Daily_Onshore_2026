"""QA Production tab (Phase 3; inventory layout updated Phase 7).

Sources (all loaded by the orchestrator and handed in pre-mapped):
  - Daily_Onshore_CoderQA_2026.csv  → CoderQA_NonAIER + CoderQA_AIER buckets
  - Daily_Onshore_Gamma_2026.csv    → NUQA + PercentQA + 2QA buckets
  - Open_Inventory_Gamma.csv        → Gamma-side inventory (latest snapshot only)
  - CoderQA_Inventory.csv           → CoderQA-side inventory (Phase 7, closed O17)

Layout (per scope §240-246, post-Phase-7 inventory section):
  - KPI strip (5 cards): Total QA Charts MTD · Total QA Hours MTD ·
    Capacity Util % · Avg CPH vs Goal · Avg Daily Auditors MTD
  - Inventory: 4 aggregate stat cards (Total Open · Avg Days Old ·
    % Under 20d · % Over 20d, pooling Gamma + CoderQA latest snapshots)
    + 5 per-bucket count cards in BUCKET_DISPLAY_ORDER (the pre-Phase-7
    "source not yet available" CoderQA placeholder banner is gone)
  - QA Performance section: Quarter card + Monthly cards (parallels Onshore tab)
  - Daily Production Grid: rollup row per Work_Date + expandable per-bucket subs
  - MTD Breakdowns: WorkItemType + Segment + Program_Bucket + Client + Review_Type

Reused from Phase 2 (no duplication):
  - fmt / pct / fmt_cph_goal / fmt_var_abs / var_pct_color
  - match_rate_badge / build_breakdown_rows / breakdown_panel
  - compute_daily_pace (drives the status badges on QA monthly cards)

The QA tab inherits the locked Phase 2 review rules (scope §551-558),
updated by the goal-integrity contract (2026-07-24):
  - L0 plain · L1-5 dotted underline · UNRESOLVED muted dash on goal cells
  - 3-bucket badge counts Direct / Fallback / Unresolved (not 2)
  - Aggregate cells render the WORST RESOLVED level present
QA resolver emits levels {0, 1} or None (UNRESOLVED — the former level-6
global QA fallback was actual-derived and is no longer returned as a
goal); L1 falls into the Fallback badge bucket. Goal blends are
Hours-weighted over RESOLVED exposure only; unresolved hours stay in
actual CPH/production totals and are disclosed via the badge/tooltips.
"""
from __future__ import annotations

import csv
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import canonical_numeric
import Onshore_Monthly_Tracker as tracker
import cph_goals

# ============================================================================
# CONSTANTS — work-function bucket assignment (scope §187-197 LOCKED)
# ============================================================================

# Gamma file Work_Function values → QA_Bucket. CoderQA file is handled
# separately because it splits on QA_Source (NonAIER / AIER), not Work_Function.
GAMMA_WF_TO_BUCKET: dict[str, str] = {
    "NUQA": "NUQA",
    "LANUQA": "NUQA",
    "Vendor QA": "NUQA",
    "PercentQA": "PercentQA",
    "LAPercentQA": "PercentQA",
    "2QA": "2QA",
}

# Explicit out-of-scope set — everything not in GAMMA_WF_TO_BUCKET. Listed
# for clarity + to fail-loudly if a new Work_Function value appears upstream.
EXCLUDED_WORK_FUNCTIONS: set[str] = {
    "NPI Research",
    "SANUQA", "SAPercentQA",
    "RADV Coding", "RADV OBMR QA", "RADV OBMR QA Mgr",
    "RADV QA", "RADV QA ReReview",
}

# Inventory: filter to in-scope WorkItemTypes only (mirrors activity scope —
# excludes SANUQA, NPI Research, all SA*).
IN_SCOPE_INVENTORY_TYPES: set[str] = {"NUQA", "LANUQA", "2QA", "PercentQA"}

# Phase 7 — CoderQA inventory uses the same shape but a different
# WorkItemType vocabulary (CoderQA_NonAIER / CoderQA_AIER).
IN_SCOPE_CODERQA_INVENTORY_TYPES: set[str] = {"CoderQA_NonAIER", "CoderQA_AIER"}

# Phase 7 — Project_Year filter on CoderQA inventory rows. Today's prod
# data ships rows tagged 2025 + 2026; the current operational scope is
# CY26 with CY25 as the baseline year. Out-of-scope rows (e.g. 2024
# leftovers, 2027 forward-looking) are dropped from card aggregation.
# Stored as strings to match the loader's _to_str pass-through.
IN_SCOPE_PROJECT_YEARS: set[str] = {"2025", "2026"}

# Phase 7 — stale-snapshot soft-warning threshold (days). When the
# latest CoderQA inventory snapshot is older than this vs the dashboard's
# today_str, a row is appended to data_quality_warnings.csv (informational,
# not a halt).
CODERQA_INVENTORY_STALE_THRESHOLD_DAYS = 14

# Display order for KPIs / cards / daily grid sub-rows.
BUCKET_DISPLAY_ORDER: list[str] = [
    "CoderQA_NonAIER", "CoderQA_AIER", "NUQA", "PercentQA", "2QA",
]

CAPACITY_HOURS_PER_DAY = 6.5  # universal across all buckets (scope §227 LOCKED)


# ============================================================================
# Phase 3.2 — Avg Hours / FTE color thresholds (LOCKED)
# Target = 6.5h/day; bands ±0.5h green, ±1.5h orange, beyond red.
# Closed-on-low, open-on-high (so 6.0 and 7.0 land in green; 5.0 and 8.0
# land in orange — VH locked these boundaries 2026-04-27).
# ============================================================================

AVG_HOURS_FTE_GREEN = "#15A796"   # at-target
AVG_HOURS_FTE_ORANGE = "#E4780C"  # off by ~1h
AVG_HOURS_FTE_RED = "#FF612B"     # significantly off
AVG_HOURS_FTE_NEUTRAL = "#7D7F81" # missing / not applicable


def avg_hours_fte_color(value) -> str:
    """Return the hex color for an Avg Hours/FTE value per the locked
    threshold band. None / 0 → neutral grey."""
    if value is None or value <= 0:
        return AVG_HOURS_FTE_NEUTRAL
    # Green:  6.0 ≤ x ≤ 7.0
    # Orange: 5.0 ≤ x < 6.0  OR  7.0 < x ≤ 8.0
    # Red:    x < 5.0  OR  x > 8.0
    if 6.0 <= value <= 7.0:
        return AVG_HOURS_FTE_GREEN
    if (5.0 <= value < 6.0) or (7.0 < value <= 8.0):
        return AVG_HOURS_FTE_ORANGE
    return AVG_HOURS_FTE_RED


# ============================================================================
# DATA LOADERS — CSV in, dict rows out (Client column raw, mapping NOT applied)
# ============================================================================

def _to_float(x, default: float = 0.0) -> float:
    if x is None or x == "":
        return default
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def _to_int(x, default: int = 0) -> int:
    if x is None or x == "":
        return default
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return default


def load_coderqa(path: str | Path) -> list[dict]:
    """Read Daily_Onshore_CoderQA_2026.csv and return type-coerced rows.

    Each row gains:
      - StatusDate (ISO, normalized via tracker._normalize_status_date)
      - QA_Bucket  ('CoderQA_NonAIER' | 'CoderQA_AIER')
      - _qa_hours  = Hours    (CoderQA file already in hours)
      - _qa_auditors_id = AR_Emp_MSID (used for distinct-counts)
      - Source     = 'CoderQA' (informational, not in source CSV)

    The orchestrator applies client_mapping after this returns.
    """
    path = Path(path)
    rows: list[dict] = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            qa_source = (row.get("QA_Source") or "").strip()
            if qa_source == "AIER":
                bucket = "CoderQA_AIER"
            elif qa_source == "NonAIER":
                bucket = "CoderQA_NonAIER"
            else:
                # Unknown QA_Source — skip with no bucket assignment.
                continue
            rows.append({
                "StatusDate": tracker._normalize_status_date(row.get("Work_Date", "")),
                "Client": (row.get("Client") or "").strip(),
                "Segment": (row.get("Segment") or "").strip(),
                "Review_Type": (row.get("Review_Type") or "").strip(),
                "Program_Bucket": (row.get("Program_Bucket") or "").strip(),
                "WorkItemType": (row.get("Work_Function") or "").strip(),  # 'Coder_QA'
                "Work_Function": (row.get("Work_Function") or "").strip(),
                "QA_Source": qa_source,
                "AR_Emp_MSID": (row.get("AR_Emp_MSID") or "").strip(),
                "Chart_Count": _to_float(row.get("Chart_Count")),
                "Hours": _to_float(row.get("Hours")),
                "_qa_hours": _to_float(row.get("Hours")),
                "_qa_auditors": 0.0,  # CoderQA uses distinct AR_Emp_MSID, not Slice_Auditors
                "QA_Bucket": bucket,
                "Source": "CoderQA",
            })
    return rows


def load_gamma_qa(path: str | Path) -> list[dict]:
    """Read Daily_Onshore_Gamma_2026.csv and return rows with QA_Bucket assigned.

    Rows whose Work_Function isn't in GAMMA_WF_TO_BUCKET are dropped (NPI
    Research, all SA*, all RADV variants). Returns only in-scope QA rows.

    Phase 3.1 (LOCKED 2026-04-27): each row carries `_qa_share` and
    `_daily_qa_total` for the share-weighted bucket-auditor calc. The
    legacy `_qa_auditors` (from Slice_Auditors) is kept for diagnostic
    spot-checks but no consumer reads it post-Phase-3.1.
    """
    path = Path(path)
    rows: list[dict] = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            wf = (row.get("Work_Function") or "").strip()
            bucket = GAMMA_WF_TO_BUCKET.get(wf)
            if bucket is None:
                continue  # excluded WorkItemType
            rows.append({
                "StatusDate": tracker._normalize_status_date(row.get("StatusDate", "")),
                "Client": (row.get("Client") or "").strip(),
                "Segment": "",  # not present in Gamma file
                "Review_Type": (row.get("Review_Type") or "").strip(),
                "Program_Bucket": (row.get("Program_Bucket") or "").strip(),
                "WorkItemType": wf,
                "Work_Function": wf,
                "Project_Year": (row.get("Project_Year") or "").strip(),
                "Chart_Count": _to_float(row.get("Chart_Count")),
                "Hours": _to_float(row.get("Slice_Prod_Hours")),
                "_qa_hours": _to_float(row.get("Slice_Prod_Hours")),
                # Phase 3 legacy (Slice_Auditors) — diagnostics only post-3.1.
                "_qa_auditors": _to_float(row.get("Slice_Auditors")),
                # Phase 3.1 inputs to corrected bucket-auditor calc:
                "_qa_share": _to_float(row.get("Share_of_Daily_QA_Time")),
                "_daily_qa_total": _to_float(row.get("Daily_QA_Auditors")),
                "QA_Bucket": bucket,
                "Source": "Gamma",
            })
    return rows


def check_daily_qa_auditors_consistency(gamma_rows: list[dict]) -> list[dict]:
    """Phase 3.1 data-quality probe.

    Daily_QA_Auditors is a per-day total (the global QA team headcount that
    day). It is expected to be CONSTANT across all rows for the same
    StatusDate. Today's data confirms that. If a future refresh produces
    divergent values within a day, we use `max(...)` (defensive upper
    bound — preserves the ceiling property
    `bucket_auditors(d) <= Daily_QA_Auditors(d)`) and return a warning
    row so the orchestrator can surface it in `data_quality_warnings.csv`.

    Returns a list of warning dicts (empty when data is clean).
    """
    by_day: dict[str, set] = defaultdict(set)
    for r in gamma_rows:
        v = r.get("_daily_qa_total")
        if v is None:
            continue
        by_day[r["StatusDate"]].add(v)
    warnings: list[dict] = []
    for d in sorted(by_day):
        vals = by_day[d]
        if len(vals) > 1:
            warnings.append({
                "source_file": "Daily_Onshore_Gamma_2026.csv",
                "check": "Daily_QA_Auditors_constancy",
                "key": d,
                "severity": "WARN",
                "detail": (
                    f"Daily_QA_Auditors diverges within {d}: "
                    f"values={sorted(vals)} (using max={max(vals)} for "
                    f"bucket-auditor calc; expected single value per day)"
                ),
            })
    return warnings


def load_qa_inventory(path: str | Path) -> dict:
    """Read Open_Inventory_Gamma.csv. Returns:

        {
            "latest_snapshot": "YYYY-MM-DD",
            "rows": [<all rows for that snapshot, in-scope WorkItemTypes only>],
            "snapshot_count": int,
        }

    In-scope per IN_SCOPE_INVENTORY_TYPES — NUQA / LANUQA / 2QA / PercentQA.
    Excludes SANUQA + NPI Research per the activity-scope rule.
    """
    path = Path(path)
    raw: list[dict] = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            raw.append({
                "SnapshotDate": tracker._normalize_status_date(row.get("SnapshotDate", "")),
                "Client": (row.get("Client") or "").strip(),
                "BusinessSegment": (row.get("BusinessSegment") or "").strip(),
                "Review_Type": (row.get("Review_Type") or "").strip(),
                "Program_Bucket": (row.get("Program_Bucket") or "").strip(),
                "WorkItemType": (row.get("WorkItemType") or "").strip(),
                "Total_Open": _to_int(row.get("Total_Open_WorkItems")),
                "Avg_DaysOld": _to_float(row.get("Avg_DaysOld")),
                "Total_Under_20d": _to_int(row.get("Total_Under_20d")),
                "Total_Over_20d": _to_int(row.get("Total_Over_20d")),
            })
    if not raw:
        return {"latest_snapshot": None, "rows": [], "snapshot_count": 0}
    snapshots = sorted({r["SnapshotDate"] for r in raw if r["SnapshotDate"]})
    latest = snapshots[-1]
    rows = [
        r for r in raw
        if r["SnapshotDate"] == latest and r["WorkItemType"] in IN_SCOPE_INVENTORY_TYPES
    ]
    return {
        "latest_snapshot": latest,
        "rows": rows,
        "snapshot_count": len(snapshots),
    }


def load_coderqa_inventory(path: str | Path) -> dict:
    """Phase 7 — Read Data_Source/CoderQA_Inventory.csv.

    Same return shape as `load_qa_inventory`:
        {
            "latest_snapshot": "YYYY-MM-DD",
            "rows": [<latest-snapshot rows, in-scope project years only>],
            "snapshot_count": int,
        }

    Filters applied at load time:
      - Latest-snapshot only (max SnapshotDate in the file).
      - WorkItemType ∈ IN_SCOPE_CODERQA_INVENTORY_TYPES (defensive — the
        prod export today only emits CoderQA_NonAIER / CoderQA_AIER, but
        future schema drift gets dropped silently here and surfaced via
        gate 7.A's column-presence check).
      - Project_Year ∈ IN_SCOPE_PROJECT_YEARS.

    Aging columns (`Avg_DaysOld`, `Min_DaysOld`, `Max_DaysOld`,
    `Total_Under_20d`, `Total_Over_20d`) are retained on rows so the
    KPI-strip aggregator (Decision 2) can fold them into the holistic
    5-bucket math. Per-bucket cards display count-only.

    The Client column flows through raw; orchestrator runs
    `client_mapping.apply_mapping(...)` after this returns, same pattern
    as `load_qa_inventory`.
    """
    path = Path(path)
    raw: list[dict] = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            raw.append({
                "SnapshotDate": tracker._normalize_status_date(row.get("SnapshotDate", "")),
                "WorkItemType": (row.get("WorkItemType") or "").strip(),
                "Project_Year": (row.get("Project_Year") or "").strip(),
                "BusinessSegment": (row.get("BusinessSegment") or "").strip(),
                "Client": (row.get("Client") or "").strip(),
                "Program": (row.get("Program") or "").strip(),
                "Review_Type": (row.get("Review_Type") or "").strip(),
                "Program_Bucket": (row.get("Program_Bucket") or "").strip(),
                "Total_Open": _to_int(row.get("Total_Open_WorkItems")),
                "Avg_DaysOld": _to_float(row.get("Avg_DaysOld")),
                "Min_DaysOld": _to_int(row.get("Min_DaysOld")),
                "Max_DaysOld": _to_int(row.get("Max_DaysOld")),
                "Total_Under_20d": _to_int(row.get("Total_Under_20d")),
                "Total_Over_20d": _to_int(row.get("Total_Over_20d")),
            })
    if not raw:
        return {"latest_snapshot": None, "rows": [], "snapshot_count": 0}
    snapshots = sorted({r["SnapshotDate"] for r in raw if r["SnapshotDate"]})
    latest = snapshots[-1] if snapshots else None
    rows = [
        r for r in raw
        if r["SnapshotDate"] == latest
        and r["WorkItemType"] in IN_SCOPE_CODERQA_INVENTORY_TYPES
        and r["Project_Year"] in IN_SCOPE_PROJECT_YEARS
    ]
    return {
        "latest_snapshot": latest,
        "rows": rows,
        "snapshot_count": len(snapshots),
    }


def check_coderqa_inventory_freshness(
    coderqa_inv: dict,
    today_str: str,
    threshold_days: int = CODERQA_INVENTORY_STALE_THRESHOLD_DAYS,
) -> list[dict]:
    """Phase 7 (gate 7.M) — soft warning when the latest CoderQA inventory
    snapshot is older than `threshold_days` vs the dashboard's `today_str`.

    Returns a warning list compatible with `data_quality_warnings.csv`
    (same shape as `check_daily_qa_auditors_consistency`). Empty when
    fresh OR when the inventory has no snapshots at all.
    """
    snap = coderqa_inv.get("latest_snapshot")
    if not snap or not today_str:
        return []
    try:
        snap_d = datetime.strptime(snap, "%Y-%m-%d").date()
        today_d = datetime.strptime(today_str, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return []
    delta_days = (today_d - snap_d).days
    if delta_days <= threshold_days:
        return []
    return [{
        "source_file": "CoderQA_Inventory.csv",
        "check": "CoderQA_inventory_freshness",
        "key": snap,
        "severity": "WARN",
        "detail": (
            f"latest CoderQA inventory snapshot {snap} is "
            f"{delta_days} days old vs run date {today_str} "
            f"(threshold {threshold_days} days)"
        ),
    }]


def check_feed_freshness(
    source_file: str,
    check_name: str,
    latest_date_str: str | None,
    today_str: str,
    threshold_days: int,
) -> list[dict]:
    """Generic feed-staleness probe — same row shape as
    `data_quality_warnings.csv` / `check_coderqa_inventory_freshness`.

    Anchored to whatever `today_str` the caller passes; the orchestrator
    passes the CALENDAR run date so a stalled feed cannot shrink its own
    staleness signal (the old data-relative anchor under-reported CoderQA
    staleness by 9 days and reported nothing at all when the primary
    actuals feed itself went stale). Empty when fresh or unparseable.
    """
    if not latest_date_str or not today_str:
        return []
    try:
        latest_d = datetime.strptime(latest_date_str, "%Y-%m-%d").date()
        today_d = datetime.strptime(today_str, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        # A probe that cannot parse its input must not masquerade as
        # "fresh" — that would recreate the silent-shrink failure mode
        # this battery exists to eliminate.
        return [{
            "source_file": source_file,
            "check": f"{check_name}_unparseable",
            "key": str(latest_date_str),
            "severity": "WARN",
            "detail": (
                f"freshness probe could not parse latest date "
                f"{latest_date_str!r} for {source_file} — staleness UNKNOWN"
            ),
        }]
    delta_days = (today_d - latest_d).days
    if delta_days <= threshold_days:
        return []
    return [{
        "source_file": source_file,
        "check": check_name,
        "key": latest_date_str,
        "severity": "WARN",
        "detail": (
            f"latest {source_file} date {latest_date_str} is "
            f"{delta_days} days old vs run date {today_str} "
            f"(threshold {threshold_days} days)"
        ),
    }]


# ============================================================================
# COMPUTATION
# ============================================================================

def _working_days_in_range(start: date, end_inclusive: date) -> int:
    """Count Mon-Fri days from start through end_inclusive."""
    if end_inclusive < start:
        return 0
    n = 0
    d = start
    while d <= end_inclusive:
        if d.weekday() < 5:
            n += 1
        d += timedelta(days=1)
    return n


def _month_bounds(month_key: str) -> tuple[date, date]:
    yr = int(month_key[:4])
    mo = int(month_key[5:7])
    first = date(yr, mo, 1)
    if mo == 12:
        last = date(yr + 1, 1, 1) - timedelta(days=1)
    else:
        last = date(yr, mo + 1, 1) - timedelta(days=1)
    return first, last


def _filter_by_month(rows: list[dict], month_key: str) -> list[dict]:
    return [r for r in rows if r["StatusDate"][:7] == month_key]


def _gamma_bucket_auditors_per_day(gamma_rows: list[dict]) -> dict[str, float]:
    """Phase 3.1 corrected per-day bucket-auditor calc (LOCKED 2026-04-27).

    For each StatusDate present in `gamma_rows`:
      bucket_share(d)    = sum(Share_of_Daily_QA_Time) over the rows for d
      Daily_QA_Auditors  = max(_daily_qa_total) over the rows for d
                           (max is defensive against intra-day divergence;
                            consistency-check warnings emitted by
                            `check_daily_qa_auditors_consistency`)
      bucket_auditors(d) = Daily_QA_Auditors × bucket_share(d)

    Returns {StatusDate: bucket_auditors_for_that_day_within_filter}.
    The "bucket" in the name reflects that the input row set is already
    filtered to whatever scope the caller wants (single bucket, all
    in-scope buckets, MTD, QTD, etc.). Per scope §216-219 the share-sum
    across all in-scope rows for a day is bounded above by 1.0, so the
    returned per-day count is bounded above by Daily_QA_Auditors(d).
    """
    by_day_share: dict[str, float] = defaultdict(float)
    by_day_total: dict[str, float] = defaultdict(float)
    for r in gamma_rows:
        if r.get("Source") != "Gamma":
            continue
        d = r["StatusDate"]
        by_day_share[d] += r.get("_qa_share", 0.0) or 0.0
        # max(...) per scope §211 — defensive against future intra-day drift
        v = r.get("_daily_qa_total", 0.0) or 0.0
        if v > by_day_total[d]:
            by_day_total[d] = v
    return {d: by_day_total[d] * by_day_share[d] for d in by_day_share}


def _staffing_for_period(rows: list[dict], working_days: int) -> float:
    """Average daily staffed auditors across the period (LOCKED 2026-04-27).

    For CoderQA rows: per-day distinct AR_Emp_MSID, then averaged by
    working_days.
    For Gamma rows: per-day `Daily_QA_Auditors × bucket_share` (Phase 3.1
    corrected formula — see `_gamma_bucket_auditors_per_day`), summed
    across days, then averaged by working_days.
    The two halves combine additively because the populations don't
    overlap (CoderQA file vs Gamma file, distinct WorkItemTypes).

    Phase 3.1 supersedes Phase 3 decision #5 ("For Gamma: sum of
    Slice_Auditors per row / working_days_elapsed") which double-counted
    auditors splitting time across clients within a bucket on the same
    day.
    """
    if working_days <= 0:
        return 0.0
    coderqa_per_day: dict[str, set] = defaultdict(set)
    gamma_rows: list[dict] = []
    for r in rows:
        if r.get("Source") == "CoderQA":
            ms = r.get("AR_Emp_MSID")
            if ms:
                coderqa_per_day[r["StatusDate"]].add(ms)
        elif r.get("Source") == "Gamma":
            gamma_rows.append(r)
    coderqa_total = sum(len(s) for s in coderqa_per_day.values())
    gamma_per_day = _gamma_bucket_auditors_per_day(gamma_rows)
    gamma_total = sum(gamma_per_day.values())
    return (coderqa_total + gamma_total) / working_days


def _resolve_row_goal(qa_resolver, row: dict):
    """Look up the QA goal for a row. Returns (cph, baseline, level).

    Goal-integrity contract: UNRESOLVED (no goal row for the bucket, or no
    resolver at all) returns (None, None, None) — callers must exclude that
    exposure from goal blends/variance instead of substituting a default."""
    if qa_resolver is None:
        return None, None, None
    return qa_resolver.lookup(row.get("QA_Bucket", ""), row.get("Review_Type", ""))


def _qa_goal_blend(rows: list[dict], qa_resolver):
    """Hours-weighted QA goal blend over RESOLVED exposure only.

    Returns (blended_goal | None, goal_coverage_pct | None):
        blended_goal      Σ(goal × hours | resolved) ÷ Σ(hours | resolved),
                          None at zero resolved exposure (never substituted)
        goal_coverage_pct resolved hours ÷ total positive hours, None when
                          no resolver / no positive-hour exposure
    """
    if qa_resolver is None:
        return None, None
    goal_h_x_cph = 0.0
    resolved_hours = 0.0
    total_hours = 0.0
    for r in rows:
        h = r.get("_qa_hours", 0) or 0
        if h <= 0:
            continue
        cph_goal_row, _b, lvl = _resolve_row_goal(qa_resolver, r)
        total_hours += h
        if lvl is None:
            continue
        goal_h_x_cph += h * cph_goal_row
        resolved_hours += h
    if total_hours <= 0:
        return None, None
    blended = (goal_h_x_cph / resolved_hours) if resolved_hours > 0 else None
    return blended, resolved_hours / total_hours


def compute_qa_kpi_strip(
    qa_rows: list[dict],
    qa_resolver,
    today_str: str,
    current_month: str,
) -> dict:
    """5 KPI cards: Charts MTD · Hours MTD · Capacity Util % · Avg CPH vs Goal ·
    Avg Daily Auditors MTD. All MTD = current month, working days elapsed only
    (consistent with the Onshore-tab pace logic)."""
    mtd = _filter_by_month(qa_rows, current_month)
    today = datetime.strptime(today_str, "%Y-%m-%d").date()
    first, _ = _month_bounds(current_month)
    end = min(today, _month_bounds(current_month)[1])
    wd_elapsed = _working_days_in_range(first, end)

    total_charts = sum(r["Chart_Count"] for r in mtd)
    total_hours = sum(r["_qa_hours"] for r in mtd)
    cph_actual = (total_charts / total_hours) if total_hours > 0 else 0.0

    # Hours-weighted goal CPH for the current MTD mix — RESOLVED exposure
    # only (goal-integrity contract); coverage < 100% is disclosed.
    goal_blended_cph, goal_coverage_pct = _qa_goal_blend(mtd, qa_resolver)

    avg_daily_staffed = _staffing_for_period(mtd, wd_elapsed)
    capacity_hours = avg_daily_staffed * CAPACITY_HOURS_PER_DAY * wd_elapsed
    # Goal-derived capacity is computed on resolved exposure only. With no
    # resolved goal (or no staffing signal) there is no expected volume, so
    # utilization is UNEVALUABLE — None, never 0.0, which the RAG renderer
    # would paint red as if it were a performance failure (goal-integrity
    # contract §4.2: zero coverage ⇒ unavailable, no RAG classification).
    capacity_expected = capacity_hours * (goal_blended_cph or 0.0)
    capacity_util_pct = (total_charts / capacity_expected) if capacity_expected > 0 else None

    cph_vs_goal_pct = ((cph_actual - goal_blended_cph) / goal_blended_cph
                       if goal_blended_cph and goal_blended_cph > 0 else None)

    return {
        "totalCharts": round(total_charts),
        "totalHours": round(total_hours, 1),
        "capacityUtilPct": capacity_util_pct,
        "capacityExpected": round(capacity_expected),
        "cphActual": round(cph_actual, 2),
        "cphGoalBlended": (round(goal_blended_cph, 2)
                           if goal_blended_cph is not None else None),
        "cphVsGoalPct": cph_vs_goal_pct,
        "goalCoveragePct": goal_coverage_pct,
        "avgDailyAuditors": round(avg_daily_staffed, 1),
        "workingDaysElapsed": wd_elapsed,
    }


def _inventory_display_bucket(work_item_type: str) -> str | None:
    """Phase 7 — collapse raw inventory WorkItemType values onto the
    `BUCKET_DISPLAY_ORDER` namespace. Returns None for any value outside
    the 5-bucket scope (LANUQA folds into NUQA; LAPercentQA folds into
    PercentQA — same pattern as `GAMMA_WF_TO_BUCKET` for actuals)."""
    if work_item_type in BUCKET_DISPLAY_ORDER:
        return work_item_type
    if work_item_type in ("LANUQA", "Vendor QA"):
        return "NUQA"
    if work_item_type == "LAPercentQA":
        return "PercentQA"
    return None


def compute_qa_inventory_metrics(inv: dict, coderqa_inv: dict | None = None) -> dict:
    """Inventory metrics off the LATEST snapshot of each source.

    Aggregate stat cards (Total Open · Avg Days Old · % Under 20d ·
    % Over 20d) compute holistically across ALL 5 buckets — Gamma rows
    (NUQA / PercentQA / 2QA, with LANUQA / LAPercentQA folded in) plus
    Phase 7 CoderQA rows (CoderQA_NonAIER / CoderQA_AIER). Threshold
    colors per scope §234 LOCKED.

    `coderqa_inv` is the Phase 7 add-on (output of
    `load_coderqa_inventory`). When None, the function reproduces the
    pre-Phase-7 Gamma-only aggregation (legacy callers preserved).

    Per-bucket counts in `byBucket` are keyed by display-bucket name
    (i.e. LANUQA already folded into NUQA) so the render path can
    iterate `BUCKET_DISPLAY_ORDER` and look each up directly. Missing
    buckets are absent from `byBucket`; render must default to 0/no-data
    on lookup miss (gate 7.H — empty-bucket placeholder).
    """
    gamma_rows = inv.get("rows") or []
    coderqa_rows = (coderqa_inv or {}).get("rows") or []
    pool: list[tuple[str, dict]] = []
    for r in gamma_rows:
        db = _inventory_display_bucket(r.get("WorkItemType", ""))
        if db is not None:
            pool.append((db, r))
    for r in coderqa_rows:
        db = _inventory_display_bucket(r.get("WorkItemType", ""))
        if db is not None:
            pool.append((db, r))

    total_open = sum(r["Total_Open"] for _, r in pool)
    if total_open == 0:
        return {
            "snapshotDate": inv.get("latest_snapshot"),
            "coderqaSnapshotDate": (coderqa_inv or {}).get("latest_snapshot"),
            "totalOpen": 0,
            "avgDaysOld": 0.0,
            "pctUnder20d": 0.0,
            "pctOver20d": 0.0,
            "pctOver20dColor": "#15A796",
            "byBucket": {},
            "rowCount": 0,
            "gammaRowCount": len(gamma_rows),
            "coderqaRowCount": len(coderqa_rows),
        }
    weighted_age = sum(r["Avg_DaysOld"] * r["Total_Open"] for _, r in pool)
    avg_days = weighted_age / total_open
    under = sum(r["Total_Under_20d"] for _, r in pool)
    over = sum(r["Total_Over_20d"] for _, r in pool)
    pct_under = under / total_open if total_open else 0.0
    pct_over = over / total_open if total_open else 0.0
    if pct_over > 0.30:
        over_color = "#FF612B"   # red
    elif pct_over > 0.20:
        over_color = "#E4780C"   # orange
    else:
        over_color = "#15A796"   # green
    by_bucket: dict[str, dict] = defaultdict(
        lambda: {"open": 0, "under_20d": 0, "over_20d": 0}
    )
    for db, r in pool:
        by_bucket[db]["open"] += r["Total_Open"]
        by_bucket[db]["under_20d"] += r["Total_Under_20d"]
        by_bucket[db]["over_20d"] += r["Total_Over_20d"]
    return {
        "snapshotDate": inv.get("latest_snapshot"),
        "coderqaSnapshotDate": (coderqa_inv or {}).get("latest_snapshot"),
        "totalOpen": total_open,
        "avgDaysOld": round(avg_days, 1),
        "pctUnder20d": pct_under,
        "pctOver20d": pct_over,
        "pctOver20dColor": over_color,
        "byBucket": dict(by_bucket),
        "rowCount": len(pool),
        "gammaRowCount": len(gamma_rows),
        "coderqaRowCount": len(coderqa_rows),
    }


def compute_qa_performance_month(
    qa_rows: list[dict],
    qa_resolver,
    month_key: str,
    today_str: str,
) -> dict:
    """Per-month QA performance: Volume Completed · Capacity Expected ·
    Performance Expected · Variance · Capacity Util %. Drives the Monthly cards
    in the QA Performance section."""
    rows = _filter_by_month(qa_rows, month_key)
    first, last = _month_bounds(month_key)
    today = datetime.strptime(today_str, "%Y-%m-%d").date()
    wd_total = _working_days_in_range(first, last)
    is_past = today >= last
    is_future = today < first
    end = last if is_past else today
    wd_elapsed = 0 if is_future else _working_days_in_range(first, end)

    total_charts = sum(r["Chart_Count"] for r in rows)
    total_hours = sum(r["_qa_hours"] for r in rows)
    cph_actual = (total_charts / total_hours) if total_hours > 0 else 0.0

    # Resolved-exposure blend (goal-integrity contract); goal-derived
    # capacity/performance expectations degrade to 0 when nothing resolves.
    goal_blended_cph, goal_coverage_pct = _qa_goal_blend(rows, qa_resolver)

    avg_daily_staffed = _staffing_for_period(rows, max(1, wd_elapsed)) if not is_future else 0.0

    # Capacity Expected for the period elapsed (so MTD compares like-for-like)
    cap_hours_period = avg_daily_staffed * CAPACITY_HOURS_PER_DAY * wd_elapsed
    capacity_expected = cap_hours_period * (goal_blended_cph or 0.0)
    # Performance Expected — what the actual hours should have produced at goal CPH
    performance_expected = total_hours * (goal_blended_cph or 0.0)

    capacity_util_pct = (total_charts / capacity_expected) if capacity_expected > 0 else None
    capacity_variance = total_charts - capacity_expected
    performance_variance = total_charts - performance_expected

    # Status — reuse Onshore 4-tier logic by calling compute_daily_pace with
    # mtd_actual=charts and goal=capacity_expected_full_month (projection of the
    # current staffing through the rest of the month).
    # Goal-integrity contract: when nothing resolves, cap_expected_full_month
    # is 0 and the legacy `or 1` guard would substitute a 1-chart month goal,
    # manufacturing an "Ahead" RAG pill out of a goal that does not exist.
    # A goal-derived status is only computed when a real goal-derived
    # expectation exists; otherwise the month reports Goal unavailable (grey,
    # same neutral treatment as the future-month "Upcoming" state).
    cap_expected_full_month = (avg_daily_staffed * CAPACITY_HOURS_PER_DAY *
                               wd_total * (goal_blended_cph or 0.0))
    goal_status_evaluable = cap_expected_full_month > 0
    pace = (tracker.compute_daily_pace(
        month_key, total_charts, cap_expected_full_month, today_str)
        if goal_status_evaluable else None)
    return {
        "monthKey": month_key,
        "isPast": is_past,
        "isFuture": is_future,
        "totalCharts": round(total_charts),
        "totalHours": round(total_hours, 1),
        "capacityExpected": round(capacity_expected),
        "performanceExpected": round(performance_expected),
        "capacityVariance": round(capacity_variance),
        "performanceVariance": round(performance_variance),
        "capacityUtilPct": capacity_util_pct,
        "cphActual": round(cph_actual, 2),
        "cphGoalBlended": (round(goal_blended_cph, 2)
                           if goal_blended_cph is not None else None),
        "goalCoveragePct": goal_coverage_pct,
        "avgDailyStaffed": round(avg_daily_staffed, 1),
        "workingDaysElapsed": wd_elapsed,
        "workingDaysTotal": wd_total,
        "statusLabel": ("Upcoming" if is_future else
                        (pace["statusLabel"] if pace else "Goal unavailable")),
        "statusColor": ("#7D7F81" if (is_future or pace is None)
                        else pace["statusColor"]),
        "goalStatusEvaluable": (goal_status_evaluable and not is_future),
    }


def compute_qa_performance_quarter(
    qa_rows: list[dict],
    qa_resolver,
    qtr_months: list[str],
    today_str: str,
) -> dict:
    """Quarter aggregation paralleling the Onshore tab's quarter card."""
    today = datetime.strptime(today_str, "%Y-%m-%d").date()
    first_month_first, _ = _month_bounds(qtr_months[0])
    _, last_month_last = _month_bounds(qtr_months[-1])
    qtr_start = first_month_first
    qtr_end = last_month_last
    wd_total = _working_days_in_range(qtr_start, qtr_end)
    end = min(today, qtr_end)
    wd_elapsed = _working_days_in_range(qtr_start, end) if today >= qtr_start else 0

    qtr_rows = [r for r in qa_rows if r["StatusDate"][:7] in qtr_months]
    total_charts = sum(r["Chart_Count"] for r in qtr_rows)
    total_hours = sum(r["_qa_hours"] for r in qtr_rows)
    cph_actual = (total_charts / total_hours) if total_hours > 0 else 0.0
    # Resolved-exposure blend (goal-integrity contract).
    goal_blended_cph, goal_coverage_pct = _qa_goal_blend(qtr_rows, qa_resolver)
    avg_daily_staffed = _staffing_for_period(qtr_rows, max(1, wd_elapsed))
    cap_hours_qtd = avg_daily_staffed * CAPACITY_HOURS_PER_DAY * wd_elapsed
    capacity_expected_qtd = cap_hours_qtd * (goal_blended_cph or 0.0)
    # None (not 0.0) when there is no goal-derived expectation — see
    # compute_qa_kpi_strip for the contract rationale.
    capacity_util_pct = ((total_charts / capacity_expected_qtd)
                         if capacity_expected_qtd > 0 else None)

    monthly = [
        compute_qa_performance_month(qa_rows, qa_resolver, mk, today_str)
        for mk in qtr_months
    ]
    return {
        "totalCharts": round(total_charts),
        "totalHours": round(total_hours, 1),
        "capacityExpected": round(capacity_expected_qtd),
        "capacityUtilPct": capacity_util_pct,
        "cphActual": round(cph_actual, 2),
        "cphGoalBlended": (round(goal_blended_cph, 2)
                           if goal_blended_cph is not None else None),
        "goalCoveragePct": goal_coverage_pct,
        "avgDailyStaffed": round(avg_daily_staffed, 1),
        "workingDaysElapsed": wd_elapsed,
        "workingDaysTotal": wd_total,
        "monthly": monthly,
    }


def compute_qa_daily_grid(qa_rows: list[dict], qa_resolver, current_month: str) -> dict:
    """Per-Work_Date rollup with per-bucket sub-rows. Restricted to current
    month so the grid stays scannable. Each day row carries:
        date · charts · hours · auditors · cph · cph_goal · varPct
        + matchLevel + matchDist (for the locked UI treatment)
        + buckets[]: per-bucket breakouts (only buckets with activity that day)

    Phase 3.1 (LOCKED 2026-04-27): Gamma auditor count is finalized per
    (day, bucket) as `Daily_QA_Auditors(d) × sum(Share_of_Daily_QA_Time)`
    over the rows in scope. CoderQA per-(day, bucket) keeps
    `count_distinct(AR_Emp_MSID)` (untouched).
    """
    mtd = _filter_by_month(qa_rows, current_month)
    by_day: dict[str, dict] = defaultdict(lambda: {
        "charts": 0.0, "hours": 0.0,
        "coderqa_msids": set(),
        "gamma_share_sum": 0.0, "gamma_daily_total_max": 0.0,
        "goal_h_x_cph": 0.0, "goal_hours": 0.0, "unresolved_hours": 0.0,
        "level_hours": defaultdict(float),
        "buckets": defaultdict(lambda: {
            "charts": 0.0, "hours": 0.0,
            "coderqa_msids": set(),
            "gamma_share_sum": 0.0, "gamma_daily_total_max": 0.0,
            "goal_h_x_cph": 0.0, "goal_hours": 0.0, "unresolved_hours": 0.0,
            "level_hours": defaultdict(float),
        }),
    })
    for r in mtd:
        d = r["StatusDate"]
        b = r["QA_Bucket"]
        h = r.get("_qa_hours", 0) or 0
        agg = by_day[d]
        bag = agg["buckets"][b]
        agg["charts"] += r["Chart_Count"]; bag["charts"] += r["Chart_Count"]
        agg["hours"] += h; bag["hours"] += h
        if r.get("Source") == "CoderQA":
            ms = r.get("AR_Emp_MSID")
            if ms:
                agg["coderqa_msids"].add(ms); bag["coderqa_msids"].add(ms)
        elif r.get("Source") == "Gamma":
            share = r.get("_qa_share", 0.0) or 0.0
            daily_total = r.get("_daily_qa_total", 0.0) or 0.0
            agg["gamma_share_sum"] += share
            bag["gamma_share_sum"] += share
            # max(...) per scope §211 — defensive against future intra-day
            # divergence; today's data is constant per day.
            if daily_total > agg["gamma_daily_total_max"]:
                agg["gamma_daily_total_max"] = daily_total
            if daily_total > bag["gamma_daily_total_max"]:
                bag["gamma_daily_total_max"] = daily_total
        if qa_resolver is not None and h > 0:
            cph_goal_row, _b, lvl = qa_resolver.lookup(b, r.get("Review_Type", ""))
            if lvl is None:
                # UNRESOLVED — excluded from the goal blend, tracked for
                # coverage (goal-integrity contract).
                agg["unresolved_hours"] += h
                bag["unresolved_hours"] += h
            else:
                agg["goal_h_x_cph"] += h * cph_goal_row
                agg["goal_hours"] += h
                agg["level_hours"][lvl] += h
                bag["goal_h_x_cph"] += h * cph_goal_row
                bag["goal_hours"] += h
                bag["level_hours"][lvl] += h

    def _finalize(bag: dict) -> dict:
        h = bag["hours"]
        cph_actual = (bag["charts"] / h) if h > 0 else 0.0
        cph_goal = (bag["goal_h_x_cph"] / bag["goal_hours"]
                    if qa_resolver is not None and bag["goal_hours"] > 0 else None)
        var_pct = ((cph_actual - cph_goal) / cph_goal) if cph_goal and cph_goal > 0 else None
        exposure = bag["goal_hours"] + bag["unresolved_hours"]
        if qa_resolver is not None and exposure > 0:
            present = [lv for lv, hh in bag["level_hours"].items() if hh > 0]
            worst = max(present) if present else None
            match_dist = {
                "direct": bag["level_hours"].get(0, 0.0) / exposure,
                "partial": sum(bag["level_hours"].get(lv, 0.0)
                               for lv in (1, 2, 3, 4, 5)) / exposure,
                "unresolved": bag["unresolved_hours"] / exposure,
            }
        else:
            worst = None
            match_dist = None
        # Phase 3.1: bucket_auditors = Daily_QA_Auditors × sum_share over
        # the rows in this bag's scope. Day rollup's bag carries share
        # summed across all in-scope buckets present that day → equals
        # sum of per-bucket auditor counts (max(daily_total) is the same
        # constant for any bag on the same day).
        gamma_auditors = bag["gamma_daily_total_max"] * bag["gamma_share_sum"]
        auditors = len(bag["coderqa_msids"]) + gamma_auditors
        # Phase 3.2: Avg Hours / FTE (approx.). Per scope §205-211:
        #   CoderQA: sum(Hours) / count_distinct(AR_Emp_MSID)
        #   Gamma:   Bucket Prod Hours / total_bucket_auditor_days
        # Both reduce to `hours / auditors` once `auditors` carries the
        # share-weighted Gamma count + distinct CoderQA count. Day rollup
        # mixes the two populations — "(approx.)" caveat carries that.
        avg_hours_per_fte = (h / auditors) if auditors > 0 else None
        return {
            "charts": round(bag["charts"]),
            "hours": round(h, 2),
            "auditors": round(auditors, 1),
            "avgHoursPerFte": round(avg_hours_per_fte, 2) if avg_hours_per_fte is not None else None,
            "cphActual": round(cph_actual, 2),
            "cphGoal": round(cph_goal, 2) if cph_goal is not None else None,
            "varPct": var_pct,
            "matchLevel": worst,
            "matchDist": match_dist,
        }

    days = []
    for d in sorted(by_day.keys()):
        agg = by_day[d]
        rollup = _finalize(agg)
        rollup["date"] = d
        rollup["dayName"] = datetime.strptime(d, "%Y-%m-%d").strftime("%a")
        bucket_rows = []
        for b in BUCKET_DISPLAY_ORDER:
            if b in agg["buckets"]:
                bag = agg["buckets"][b]
                br = _finalize(bag)
                br["bucket"] = b
                bucket_rows.append(br)
        rollup["buckets"] = bucket_rows
        days.append(rollup)
    return {"days": days}


def compute_qa_breakdown(
    qa_rows: list[dict],
    dim: str,
    current_month: str,
    qa_resolver,
) -> dict:
    """QA breakdown card data — same output shape as
    tracker.compute_breakdown_metrics (so build_breakdown_rows works), but
    Hours-weighted (not Minutes-weighted) and using the QA resolver.

    `dim` is one of: 'WorkItemType' / 'Segment' / 'Program_Bucket' /
    'StandardizedClient' / 'Review_Type' / 'QA_Bucket'.
    Falls back to '(blank)' when the row's value is empty (Gamma rows have no
    Segment, etc.).
    """
    mtd = _filter_by_month(qa_rows, current_month)
    cat_agg: dict = defaultdict(lambda: {
        "charts": 0.0, "hours": 0.0,
        "goal_h_x_cph": 0.0, "goal_hours": 0.0, "unresolved_hours": 0.0,
        "level_hours": defaultdict(float),
    })
    for r in mtd:
        cat = (r.get(dim) or "").strip() or "(blank)"
        a = cat_agg[cat]
        a["charts"] += r["Chart_Count"]
        a["hours"] += r["_qa_hours"]
        if qa_resolver is not None and r["_qa_hours"] > 0:
            cph_goal_row, _b, lvl = qa_resolver.lookup(
                r.get("QA_Bucket", ""), r.get("Review_Type", "")
            )
            if lvl is None:
                # UNRESOLVED — coverage exposure only, never in the blend.
                a["unresolved_hours"] += r["_qa_hours"]
            else:
                a["goal_h_x_cph"] += r["_qa_hours"] * cph_goal_row
                a["goal_hours"] += r["_qa_hours"]
                a["level_hours"][lvl] += r["_qa_hours"]

    total_charts = sum(a["charts"] for a in cat_agg.values())
    total_hours = sum(a["hours"] for a in cat_agg.values())
    rows_out = []
    card_levels: dict = defaultdict(float)
    card_unresolved = 0.0
    for cat, a in cat_agg.items():
        cph_actual = (a["charts"] / a["hours"]) if a["hours"] > 0 else 0.0
        exposure = a["goal_hours"] + a["unresolved_hours"]
        if qa_resolver is not None and a["hours"] > 0:
            cph_goal = (a["goal_h_x_cph"] / a["goal_hours"]
                        if a["goal_hours"] > 0 else None)
            var = (cph_actual - cph_goal) if cph_goal is not None else None
            var_pct = (var / cph_goal) if cph_goal else None
            present = [lv for lv, h in a["level_hours"].items() if h > 0]
            worst_level = max(present) if present else None
            if exposure > 0:
                match_dist = {
                    "direct": a["level_hours"].get(0, 0.0) / exposure,
                    "partial": sum(a["level_hours"].get(lv, 0.0)
                                   for lv in (1, 2, 3, 4, 5)) / exposure,
                    "unresolved": a["unresolved_hours"] / exposure,
                }
            else:
                match_dist = None
            for lv, h in a["level_hours"].items():
                card_levels[lv] += h
            card_unresolved += a["unresolved_hours"]
        else:
            cph_goal = var = var_pct = worst_level = match_dist = None
        rows_out.append({
            "category": cat, "charts": a["charts"], "minutes": a["hours"] * 60.0,
            "cph_actual": cph_actual,
            "pct_of_total": (a["charts"] / total_charts) if total_charts > 0 else 0.0,
            "cph_goal": cph_goal, "var": var, "var_pct": var_pct,
            "worst_level": worst_level, "match_dist": match_dist,
        })
    rows_out.sort(key=lambda r: -r["charts"])

    card_exposure = sum(card_levels.values()) + card_unresolved
    if qa_resolver is not None and card_exposure > 0:
        card_match_dist = {
            "direct": card_levels.get(0, 0.0) / card_exposure,
            "partial": sum(card_levels.get(lv, 0.0)
                           for lv in (1, 2, 3, 4, 5)) / card_exposure,
            "unresolved": card_unresolved / card_exposure,
        }
        # Authoritative coverage shape (cph_goals.coverage_meta) — never a
        # hand-built subset, so every consumer reads the same 13 keys as the
        # coder surfaces. QA exposure is HOURS-weighted; converted to minutes
        # so the *ProductiveMinutes field names stay literally true (all pct
        # fields are scale-invariant).
        _card_present = [lv for lv, h in card_levels.items() if h > 0]
        card_goal_coverage = cph_goals.coverage_meta(
            card_levels.get(0, 0.0) * 60.0,
            sum(card_levels.get(lv, 0.0) for lv in (1, 2, 3, 4, 5)) * 60.0,
            card_unresolved * 60.0,
            max(_card_present) if _card_present else None,
        )
    else:
        card_match_dist = None
        card_goal_coverage = None

    if qa_resolver is not None and total_hours > 0:
        # Resolved-exposure blend (goal-integrity contract).
        total_goal_hours = sum(a["goal_hours"] for a in cat_agg.values())
        total_goal_blend = (sum(a["goal_h_x_cph"] for a in cat_agg.values())
                            / total_goal_hours if total_goal_hours > 0 else None)
        total_cph_actual = total_charts / total_hours
        total_var = ((total_cph_actual - total_goal_blend)
                     if total_goal_blend is not None else None)
        total_var_pct = (total_var / total_goal_blend) if total_goal_blend else None
    else:
        total_goal_blend = total_var = total_var_pct = None
        total_cph_actual = (total_charts / total_hours) if total_hours > 0 else 0.0

    return {
        "rows": rows_out,
        "card_match_dist": card_match_dist,
        "card_goal_coverage": card_goal_coverage,
        "total_charts": total_charts,
        "total_minutes": total_hours * 60.0,
        "total_cph_actual": total_cph_actual,
        "total_cph_goal": total_goal_blend,
        "total_var": total_var,
        "total_var_pct": total_var_pct,
    }


def build_qa_dashboard_data(
    coderqa_rows: list[dict],
    gamma_rows: list[dict],
    inventory: dict,
    qa_resolver,
    qtr_months: list[str],
    current_month: str,
    today_str: str,
    coderqa_inventory: dict | None = None,
) -> dict:
    """Single entry point — produces everything the QA tab renderer needs.

    `coderqa_inventory` (Phase 7): output of `load_coderqa_inventory`.
    When supplied, its rows merge into the inventory aggregator so the
    KPI strip aging metrics (% Under 20d / % Over 20d / Avg Days Old) and
    the per-bucket card render reflect ALL 5 buckets. When None, the
    pre-Phase-7 Gamma-only behavior is preserved (legacy entry point).
    """
    qa_rows = list(coderqa_rows) + list(gamma_rows)

    # Per-bucket row counts (informational + for smoke test)
    bucket_counts: dict = defaultdict(int)
    for r in qa_rows:
        bucket_counts[r["QA_Bucket"]] += 1

    # Sources / row volume sanity
    coderqa_count = len(coderqa_rows)
    gamma_count = len(gamma_rows)

    # Date range across QA sources
    all_dates = [r["StatusDate"] for r in qa_rows if r.get("StatusDate")]
    qa_data_through = max(all_dates) if all_dates else None

    kpis = compute_qa_kpi_strip(qa_rows, qa_resolver, today_str, current_month)
    inv_metrics = compute_qa_inventory_metrics(inventory, coderqa_inventory)
    perf = compute_qa_performance_quarter(qa_rows, qa_resolver, qtr_months, today_str)
    daily_grid = compute_qa_daily_grid(qa_rows, qa_resolver, current_month)

    breakdowns = {
        "byBucket": compute_qa_breakdown(qa_rows, "QA_Bucket", current_month, qa_resolver),
        "byWorkItem": compute_qa_breakdown(qa_rows, "WorkItemType", current_month, qa_resolver),
        "bySegment": compute_qa_breakdown(qa_rows, "Segment", current_month, qa_resolver),
        "byProgramBucket": compute_qa_breakdown(qa_rows, "Program_Bucket", current_month, qa_resolver),
        "byClient": compute_qa_breakdown(qa_rows, "StandardizedClient", current_month, qa_resolver),
        "byReviewType": compute_qa_breakdown(qa_rows, "Review_Type", current_month, qa_resolver),
    }

    # Project_Year=2024 sanity flag (Gamma-only) — included per scope §219 but
    # surfaced so a future refresh can be questioned if numbers move.
    suspect_2024_in_month = sum(
        1 for r in gamma_rows
        if r.get("Project_Year") == "2024" and r["StatusDate"][:7] == current_month
    )

    coderqa_inv_rows = (coderqa_inventory or {}).get("rows") or []
    coderqa_inv_snapshot = (coderqa_inventory or {}).get("latest_snapshot")
    coderqa_inv_snapshot_count = (coderqa_inventory or {}).get("snapshot_count") or 0

    return {
        "metadata": {
            "qaDataThrough": qa_data_through,
            "inventorySnapshot": inventory.get("latest_snapshot"),
            "inventorySnapshotsAvailable": inventory.get("snapshot_count"),
            "coderqaInventorySnapshot": coderqa_inv_snapshot,
            "coderqaInventorySnapshotsAvailable": coderqa_inv_snapshot_count,
            "currentMonth": current_month,
            "qtrMonths": qtr_months,
            "rowCounts": {
                "coderqa": coderqa_count,
                "gamma": gamma_count,
                "inventory": len(inventory.get("rows") or []),
                "coderqaInventory": len(coderqa_inv_rows),
                "byBucket": dict(bucket_counts),
                "suspect2024InCurrentMonth": suspect_2024_in_month,
            },
        },
        "kpis": kpis,
        "inventory": inv_metrics,
        "performance": perf,
        "dailyGrid": daily_grid,
        "breakdowns": breakdowns,
    }


# ============================================================================
# RENDERING
# ============================================================================

# QA-tab-specific CSS — appended to the main file's <style> block via QA_CSS.
QA_CSS = """
        /* QA Production tab — Phase 3 */
        .qa-kpi-grid { display: grid; grid-template-columns: repeat(5, 1fr); gap: 12px; margin-bottom: 16px; }
        .qa-inv-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 16px; }
        .qa-inv-bucket-grid { display: grid; grid-template-columns: repeat(5, 1fr); gap: 12px; margin-bottom: 16px; }
        .qa-inv-bucket-card { font-size: 11px; }
        .qa-inv-bucket-card .kpi-label { font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; font-size: 10px; }
        .qa-section-hdr {
            font-size: 13px; font-weight: 700; color: var(--uhc-blue);
            text-transform: uppercase; letter-spacing: 0.5px;
            margin: 18px 0 10px 0;
        }
        .qa-inv-placeholder {
            background: var(--bg-card); border: 1px dashed var(--text-muted);
            border-radius: 8px; padding: 10px 16px; font-size: 11px;
            color: var(--text-muted); margin-bottom: 16px;
        }
        .qa-perf-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-bottom: 16px; }
        .qa-month-card {
            background: var(--bg-card); border: 1px solid var(--border);
            border-radius: 12px; padding: 14px 16px;
            box-shadow: 0 2px 6px rgba(0,0,0,0.04);
        }
        .qa-month-card.current { border-left: 4px solid var(--uhc-blue); }
        .qa-month-hdr {
            display: flex; justify-content: space-between; align-items: center;
            margin-bottom: 10px;
        }
        .qa-month-stats { display: grid; grid-template-columns: repeat(2, 1fr); gap: 6px 14px; margin-top: 10px; }
        .qa-month-stat-label { font-size: 9px; color: var(--text-muted); font-weight: 600; text-transform: uppercase; }
        .qa-month-stat-val { font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; font-size: 13px; font-weight: 700; color: var(--uhc-blue); }
        .qa-daily-table { width: 100%; border-collapse: collapse; font-size: 11px; }
        .qa-daily-table thead th {
            background: var(--bg-tertiary); font-size: 9px; font-weight: 700;
            text-transform: uppercase; letter-spacing: 0.4px;
            padding: 6px 8px; color: var(--text-primary);
            border-bottom: 2px solid var(--border); white-space: nowrap;
        }
        .qa-daily-table tbody td { padding: 5px 8px; border-bottom: 1px solid #F0F2F5; font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; }
        .qa-daily-table tbody tr.qa-rollup-row { background: #FAF8F2; cursor: pointer; }
        .qa-daily-table tbody tr.qa-rollup-row:hover { background: #F0F2F5; }
        .qa-daily-table tbody tr.qa-rollup-row .qa-bucket-cell { font-weight: 700; color: var(--uhc-blue); }
        .qa-daily-table tbody tr.qa-bucket-row { display: none; }
        .qa-daily-table tbody tr.qa-bucket-row.expanded { display: table-row; }
        .qa-daily-table tbody tr.qa-bucket-row td { padding-left: 26px; color: var(--text-body); background: #FFFFFF; }
        .qa-expand-toggle {
            display: inline-block; width: 12px; text-align: center; font-weight: 700;
            color: var(--text-muted); font-family: monospace;
        }
"""

QA_TAB_BUTTON = ('<button class="tab-btn" onclick="showTab(\'qa-production\')"'
                 ' data-tab="qa-production">QA Production</button>')

QA_EXPAND_JS = """
function qaToggleDay(dayKey) {
    var rows = document.querySelectorAll('.qa-bucket-row[data-day="' + dayKey + '"]');
    var expanded = false;
    rows.forEach(function(r){
        if (r.classList.contains('expanded')) { expanded = true; }
    });
    rows.forEach(function(r){
        if (expanded) { r.classList.remove('expanded'); }
        else { r.classList.add('expanded'); }
    });
    var toggle = document.querySelector('#qa-toggle-' + dayKey);
    if (toggle) { toggle.textContent = expanded ? '+' : '−'; }
    var row = toggle ? toggle.closest('.qa-rollup-row') : null;
    if (row) { row.setAttribute('aria-expanded', expanded ? 'false' : 'true'); }
}
// Keyboard parity for the click-only day expanders (same pattern as the
// pulse-card toggles): Enter/Space on a focused rollup row toggles it.
document.addEventListener('keydown', function (e) {
    if ((e.key === 'Enter' || e.key === ' ') &&
            e.target && e.target.classList &&
            e.target.classList.contains('qa-rollup-row')) {
        e.preventDefault();
        e.target.click();
    }
});
"""


def _kpi_card(step: str, label: str, value: str, color_class: str,
              sub: str = "", footnote: str = "") -> str:
    sub_html = f'<div class="kpi-pct">{sub}</div>' if sub else ""
    note_html = (f'<div style="font-size:9px;color:var(--text-muted);margin-top:2px;font-style:italic;">{footnote}</div>'
                 if footnote else "")
    return f'''
    <div class="kpi-card {color_class}">
        <div class="kpi-step">{step}</div>
        <div class="kpi-label">{label}</div>
        <div class="kpi-value">{value}</div>
        {sub_html}
        {note_html}
    </div>'''


def _qa_inventory_card(label: str, value: str, color_class: str,
                       sub: str = "") -> str:
    sub_html = f'<div class="kpi-pct">{sub}</div>' if sub else ""
    return f'''
    <div class="kpi-card {color_class}">
        <div class="kpi-step">Inventory</div>
        <div class="kpi-label">{label}</div>
        <div class="kpi-value">{value}</div>
        {sub_html}
    </div>'''


def _capacity_unavailable_reason(payload: dict) -> str:
    """Why a goal-derived capacity expectation is unavailable. The two causes
    are distinct and must never be conflated: an absent TARGET (no resolvable
    QA goal) versus an absent STAFFING signal. Attributing a staffing gap to
    the goals workbook sends readers to fix the wrong thing."""
    if payload.get("cphGoalBlended") is None:
        return "no resolvable QA goal for this exposure"
    return "no staffing signal for this period"


def _coverage_suffix(payload: dict) -> str:
    """Partial-coverage qualifier for any goal-derived QA figure. Emitted only
    when a goal actually resolved — otherwise it would contradict an
    'unavailable' message sitting next to it."""
    cov = payload.get("goalCoveragePct")
    if payload.get("cphGoalBlended") is None or cov is None or cov >= 1.0:
        return ""
    return (f' · goal comparison covers {cov*100:.1f}% of QA hours '
            f'({(1-cov)*100:.1f}% has no resolvable goal)')


def _render_kpi_strip(kpis: dict) -> str:
    util = kpis["capacityUtilPct"]
    # Goal-integrity contract: util is None when no goal-derived expectation
    # exists (zero resolved QA-goal coverage OR no staffing signal). Neutral
    # blue/grey — never a red RAG alarm for a target-coverage condition.
    util_unavailable = util is None
    if util_unavailable:
        util_color = "blue"
        util_value_class = ""
        util_display = "—"
        util_sub = (f'capacity expectation unavailable — '
                    f'{_capacity_unavailable_reason(kpis)}')
    else:
        util_color = "teal" if util >= 0.95 else "orange" if util >= 0.85 else "red"
        util_value_class = "green" if util >= 0.95 else "orange" if util >= 0.85 else "red"
        util_display = f"{util*100:.1f}%"
        util_sub = f'expected {tracker.fmt(kpis["capacityExpected"])} charts'
    # A partial-coverage utilization must never render identically to a
    # full-coverage one (same rule the quarter card follows).
    util_sub += _coverage_suffix(kpis)
    cph_vs = kpis["cphVsGoalPct"]
    _gcov = kpis.get("goalCoveragePct")
    if cph_vs is None:
        # Zero goal coverage (or no resolver): neutral, no RAG color —
        # goal status is Unavailable, not poor performance.
        cph_color = "blue"
        cph_sub = ("goal unavailable — no resolvable QA goal"
                   if kpis.get("cphGoalBlended") is None else "no goal")
    else:
        sign = "+" if cph_vs >= 0 else ""
        cph_color = "teal" if cph_vs >= 0 else "orange" if cph_vs >= -0.10 else "red"
        cph_sub = f"{sign}{cph_vs*100:.1f}% vs goal {kpis['cphGoalBlended']:.2f}"
        if _gcov is not None and _gcov < 1.0:
            cph_sub += (f" · goal covers {_gcov*100:.1f}% of QA hours")
    # Phase 3.2: integer-shaped totals (Charts, Hours, Auditors) render as
    # comma-thousands with no decimals; rate/ratio cells (CPH, %) up to 2.
    return f'''
    <div class="qa-kpi-grid">
        {_kpi_card("MTD", "Total QA Charts", tracker.fmt(kpis["totalCharts"]), "blue")}
        {_kpi_card("MTD", "Total QA Hours", tracker.fmt(kpis["totalHours"]), "teal")}
        <div class="kpi-card {util_color}">
            <div class="kpi-step">Capacity Util</div>
            <div class="kpi-label">Volume vs Capacity Expected</div>
            <div class="kpi-value {util_value_class}">{util_display}</div>
            <div class="kpi-pct">{util_sub}</div>
            <div style="font-size:9px;color:var(--text-muted);margin-top:2px;font-style:italic;">based on 6.5h/auditor estimate</div>
        </div>
        {_kpi_card("MTD", f"Avg CPH ({kpis['cphActual']:.2f}) vs Goal", f"{kpis['cphActual']:.2f}", cph_color, sub=cph_sub)}
        {_kpi_card("MTD", "Avg Daily Auditors", tracker.fmt(kpis["avgDailyAuditors"]), "blue", sub=f"{kpis['workingDaysElapsed']} working days")}
    </div>'''


def _qa_bucket_inventory_card(bucket: str, stats: dict, snapshot: str | None) -> str:
    """Phase 7 — per-bucket inventory card (count-only display).

    Empty-bucket placeholder per scope §239: when `stats` carries no
    open items, render the card with "0" + "no data" sub-line rather
    than auto-hiding. Layout stable; missing-data signal explicit.
    """
    open_cnt = stats.get("open", 0) if stats else 0
    if open_cnt == 0:
        sub = "no data"
        value = "0"
        color_class = "blue"
    else:
        value = tracker.fmt(open_cnt)
        sub = f"snapshot {snapshot}" if snapshot else ""
        color_class = "blue"
    sub_html = f'<div class="kpi-pct">{sub}</div>' if sub else ""
    bucket_id = bucket.replace("_", "-").lower()
    return f'''
    <div class="kpi-card {color_class} qa-inv-bucket-card" id="qa-inv-bucket-{bucket_id}" data-bucket="{bucket}">
        <div class="kpi-step">Inventory · Bucket</div>
        <div class="kpi-label">{bucket}</div>
        <div class="kpi-value">{value}</div>
        {sub_html}
    </div>'''


def _render_inventory_section(inv: dict) -> str:
    if inv["totalOpen"] == 0:
        body = '''
        <div class="qa-inv-placeholder">
            No in-scope QA inventory in latest snapshot.
        </div>'''
    else:
        snap = inv["snapshotDate"] or "—"
        coderqa_snap = inv.get("coderqaSnapshotDate")
        over_color_class = ("red" if inv["pctOver20d"] > 0.30
                            else "orange" if inv["pctOver20d"] > 0.20
                            else "teal")
        # Aggregate stat cards — now 5-bucket holistic per Phase 7 Decision 2
        # (KPI strip aging metrics aggregate over Gamma + CoderQA combined).
        top_total_sub = (f"Gamma snap {snap}" + (f" · CoderQA snap {coderqa_snap}"
                                                 if coderqa_snap else ""))
        # Per-bucket cards — Phase 7 Decision 1 (5-card symmetric layout in
        # BUCKET_DISPLAY_ORDER). Card-per-bucket count-only render. Empty
        # buckets get the "no data" placeholder per scope §239.
        by_bucket = inv.get("byBucket") or {}

        # Each bucket card is labeled with ITS OWN source's snapshot date:
        # CoderQA buckets come from CoderQA_Inventory.csv, the Gamma buckets
        # (NUQA / PercentQA / 2QA) from Open_Inventory_Gamma.csv. (A prior
        # version stamped every card with the CoderQA date, mislabeling the
        # Gamma cards whenever the two snapshots diverge.)
        def _snap_for_bucket(bucket: str) -> str:
            if bucket.startswith("CoderQA"):
                return coderqa_snap or snap
            return snap if snap != "—" else (coderqa_snap or "—")

        bucket_cards = "\n".join(
            _qa_bucket_inventory_card(b, by_bucket.get(b), _snap_for_bucket(b))
            for b in BUCKET_DISPLAY_ORDER
        )
        body = f'''
        <div class="qa-inv-grid">
            {_qa_inventory_card("Total Open", tracker.fmt(inv["totalOpen"]), "blue", sub=top_total_sub)}
            {_qa_inventory_card("Avg Days Old", f'{inv["avgDaysOld"]:.1f}', "blue")}
            {_qa_inventory_card("% Under 20d", f'{inv["pctUnder20d"]*100:.1f}%', "teal")}
            {_qa_inventory_card("% Over 20d", f'{inv["pctOver20d"]*100:.1f}%', over_color_class)}
        </div>
        <div class="qa-inv-bucket-grid">
            {bucket_cards}
        </div>'''
    return f'''
    <div class="qa-section-hdr">QA Workload Inventory</div>
    {body}'''


def _render_perf_section(perf: dict) -> str:
    util = perf["capacityUtilPct"]
    # None ⇒ no goal-derived expectation: neutral grey, em-dash, empty bar.
    if util is None:
        util_color = "#7D7F81"
        util_pct = 0.0
        util_display = "—"
        util_sub = (f'capacity expectation unavailable — '
                    f'{_capacity_unavailable_reason(perf)}')
    else:
        util_color = "#15A796" if util >= 0.95 else "#E4780C" if util >= 0.85 else "#FF612B"
        util_pct = min(100, util * 100)
        util_display = f"{util*100:.1f}%"
        util_sub = (f'{tracker.fmt(perf["totalCharts"])} of '
                    f'{tracker.fmt(perf["capacityExpected"])} expected')
    # Goal-integrity contract: a partial-coverage figure must never render
    # identically to a full-coverage one — the covered share of QA hours is
    # stated inline (the goal spans resolved exposure only; actual production
    # spans all QA hours). Suppressed when no goal resolved, so the qualifier
    # can never contradict an adjacent "unavailable" message.
    util_sub += _coverage_suffix(perf)
    # Quarter card
    quarter_card = f'''
    <div style="background:#FFFFFF;border:1px solid var(--border);border-radius:12px;padding:18px 20px;margin-bottom:16px;box-shadow:0 2px 6px rgba(0,0,0,0.04);border-left:4px solid {util_color};">
        <div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:14px;">
            <div>
                <div style="font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:0.8px;color:var(--text-muted);">QA Performance — Quarter</div>
                <div style="font-size:18px;font-weight:700;color:var(--uhc-blue);">QTD Capacity Util</div>
                <div style="font-size:11px;color:var(--text-muted);margin-top:2px;">{perf["workingDaysElapsed"]}/{perf["workingDaysTotal"]} working days · avg {tracker.fmt(perf["avgDailyStaffed"])} auditors/day</div>
            </div>
            <div style="text-align:right;">
                <div style="font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:28px;font-weight:700;color:{util_color};">{util_display}</div>
                <div style="font-size:11px;color:var(--text-muted);">{util_sub}</div>
            </div>
        </div>
        <div style="position:relative;height:18px;border-radius:9px;background:var(--border);">
            <div style="position:absolute;inset:0;background:var(--border);border-radius:9px;"></div>
            <div style="position:absolute;left:0;top:0;bottom:0;width:{canonical_numeric.css_percent(util_pct)}%;background:{util_color};border-radius:9px;"></div>
        </div>
    </div>'''

    # Monthly cards
    monthly_html = ""
    for m in perf["monthly"]:
        is_current = (not m["isPast"]) and (not m["isFuture"])
        m_util = m["capacityUtilPct"]
        m_color = m["statusColor"]
        # None ⇒ goal-derived expectation unavailable: empty bar, em-dash.
        m_pct_fill = 0.0 if m_util is None else min(100, m_util * 100)
        m_util_display = "—" if m_util is None else f"{m_util*100:.1f}%"
        # Goal-derived figures are suppressed whenever the capacity
        # EXPECTATION itself is not a real measurement — i.e. capacityExpected
        # <= 0, whether because no goal resolved OR because the staffing proxy
        # is zero. Publishing "Capacity Expected 0" alongside a +full-volume
        # "Variance vs Capacity" reads as a flattering measurement rather than
        # an absent expectation. (cphGoalBlended alone is the wrong predicate:
        # a resolved goal with zero staffing still yields a fabricated 0.)
        _m_has_goal = m.get("cphGoalBlended") is not None
        _m_expectation = (m["capacityExpected"] or 0) > 0
        m_cap_exp = tracker.fmt(m["capacityExpected"]) if _m_expectation else "—"
        m_perf_exp = (tracker.fmt(m["performanceExpected"])
                      if _m_has_goal and (m["performanceExpected"] or 0) > 0 else "—")
        m_cap_var = tracker.fmt(m["capacityVariance"]) if _m_expectation else "—"
        m_var_color = (tracker.var_pct_color(m["capacityVariance"] / m["capacityExpected"])
                       if _m_expectation else "")
        # Partial-coverage qualifier / unavailable attribution on the month.
        _m_cov = m.get("goalCoveragePct")
        m_cov_note = ""
        if _m_has_goal and _m_cov is not None and _m_cov < 1.0:
            m_cov_note = (f'<div style="font-size:10px;color:var(--text-muted);'
                          f'margin-top:4px;">Goal comparison covers '
                          f'{_m_cov*100:.1f}% of QA hours · '
                          f'{(1-_m_cov)*100:.1f}% has no resolvable goal</div>')
        elif not _m_has_goal and not m["isFuture"]:
            m_cov_note = ('<div style="font-size:10px;color:var(--text-muted);'
                          'margin-top:4px;">No resolvable QA goal for this '
                          'exposure — goal-derived figures unavailable</div>')
        elif not _m_expectation and not m["isFuture"]:
            m_cov_note = ('<div style="font-size:10px;color:var(--text-muted);'
                          'margin-top:4px;">No staffing signal for this period '
                          '— capacity expectation unavailable</div>')
        cls = "qa-month-card current" if is_current else "qa-month-card"
        monthly_html += f'''
        <div class="{cls}">
            <div class="qa-month-hdr">
                <div>
                    <div style="font-size:13px;font-weight:700;color:var(--uhc-blue);">{m["monthKey"]}</div>
                    <div style="font-size:10px;color:var(--text-muted);">{m["workingDaysElapsed"]}/{m["workingDaysTotal"]} wd · {tracker.fmt(m["avgDailyStaffed"])} avg auditors</div>
                </div>
                <span style="padding:3px 10px;border-radius:14px;background:{m_color};color:white;font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:0.3px;">{m["statusLabel"]}</span>
            </div>
            <div style="position:relative;height:14px;border-radius:7px;background:var(--border);margin-bottom:10px;">
                <div style="position:absolute;left:0;top:0;bottom:0;width:{canonical_numeric.css_percent(m_pct_fill)}%;background:{m_color};border-radius:7px;"></div>
                <div style="position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:10px;font-weight:700;color:#FFFFFF;text-shadow:0 0 2px rgba(0,0,0,0.3);">{m_util_display}</div>
            </div>
            <div class="qa-month-stats">
                <div><div class="qa-month-stat-label">Volume Completed</div><div class="qa-month-stat-val">{tracker.fmt(m["totalCharts"])}</div></div>
                <div><div class="qa-month-stat-label">Capacity Expected</div><div class="qa-month-stat-val">{m_cap_exp}</div></div>
                <div><div class="qa-month-stat-label">Performance Expected</div><div class="qa-month-stat-val">{m_perf_exp}</div></div>
                <div><div class="qa-month-stat-label">Variance vs Capacity</div><div class="qa-month-stat-val" style="color:{m_var_color};">{m_cap_var}</div></div>
            </div>
            {m_cov_note}
        </div>'''

    return f'''
    <div class="qa-section-hdr">QA Performance</div>
    {quarter_card}
    <div class="qa-perf-grid">{monthly_html}</div>'''


def _render_daily_grid(grid: dict) -> str:
    """Phase 3.2 number-format rules (LOCKED 2026-04-27):
        - Integer-shaped totals (charts, auditors, hours): comma-thousands,
          0 decimals — use `tracker.fmt(...)`.
        - Rate / ratio cells (CPH, Avg Hours/FTE, %, Δ%): up to 2 decimals.
    Phase 3.2 also adds the `Avg Hours / FTE (approx.)` column between
    Auditors and CPH, with tri-color thresholds keyed on the 6.5h target.
    """
    days = grid.get("days") or []
    if not days:
        return '''
        <div class="qa-section-hdr">Daily Production</div>
        <div class="qa-inv-placeholder">No QA actuals in current month yet.</div>'''

    def _hpf_cell(value) -> str:
        """Render an Avg Hours/FTE cell — 2 decimals, tri-color band."""
        if value is None:
            return '<td style="text-align:right;color:#7D7F81;">—</td>'
        color = avg_hours_fte_color(value)
        return (
            f'<td style="text-align:right;color:{color};font-weight:600;" '
            f'title="Target 6.5h ±0.5 = green; ±1.5 = orange; beyond = red">'
            f'{value:.2f}</td>'
        )

    body = ""
    for d in days:
        day_key = d["date"].replace("-", "")
        match_cell = tracker.fmt_cph_goal(d["cphGoal"], d["matchLevel"], d["matchDist"])
        vp_cell = "—"
        vp_color = ""
        if d["varPct"] is not None:
            vp_color = tracker.var_pct_color(d["varPct"])
            sign = "+" if d["varPct"] >= 0 else ""
            vp_cell = f'{sign}{d["varPct"]*100:.1f}%'
        body += f'''
        <tr class="qa-rollup-row" onclick="qaToggleDay('{day_key}')" role="button" tabindex="0" aria-expanded="false">
            <td><span id="qa-toggle-{day_key}" class="qa-expand-toggle">+</span></td>
            <td class="qa-bucket-cell">{d["dayName"]} {d["date"][5:]}</td>
            <td>(rollup)</td>
            <td style="text-align:right;">{tracker.fmt(d["charts"])}</td>
            <td style="text-align:right;">{tracker.fmt(d["hours"])}</td>
            <td style="text-align:right;">{tracker.fmt(d["auditors"])}</td>
            {_hpf_cell(d.get("avgHoursPerFte"))}
            <td style="text-align:right;">{d["cphActual"]:.2f}</td>
            <td style="text-align:right;">{match_cell}</td>
            <td style="text-align:right;color:{vp_color};font-weight:600;">{vp_cell}</td>
        </tr>'''
        for b in d["buckets"]:
            b_match_cell = tracker.fmt_cph_goal(b["cphGoal"], b["matchLevel"], b["matchDist"])
            bvp_cell = "—"; bvp_color = ""
            if b["varPct"] is not None:
                bvp_color = tracker.var_pct_color(b["varPct"])
                sign = "+" if b["varPct"] >= 0 else ""
                bvp_cell = f'{sign}{b["varPct"]*100:.1f}%'
            body += f'''
        <tr class="qa-bucket-row" data-day="{day_key}">
            <td></td>
            <td></td>
            <td style="font-size:11px;">{b["bucket"]}</td>
            <td style="text-align:right;">{tracker.fmt(b["charts"])}</td>
            <td style="text-align:right;">{tracker.fmt(b["hours"])}</td>
            <td style="text-align:right;">{tracker.fmt(b["auditors"])}</td>
            {_hpf_cell(b.get("avgHoursPerFte"))}
            <td style="text-align:right;">{b["cphActual"]:.2f}</td>
            <td style="text-align:right;">{b_match_cell}</td>
            <td style="text-align:right;color:{bvp_color};font-weight:600;">{bvp_cell}</td>
        </tr>'''
    return f'''
    <div class="qa-section-hdr">Daily Production — Current Month</div>
    <div style="background:#FFFFFF;border:1px solid var(--border);border-radius:12px;padding:12px 16px;margin-bottom:16px;box-shadow:0 2px 6px rgba(0,0,0,0.04);">
        <table class="qa-daily-table">
            <thead><tr>
                <th></th>
                <th style="text-align:left;">Date</th>
                <th style="text-align:left;">Bucket</th>
                <th style="text-align:right;">Charts</th>
                <th style="text-align:right;">Hours</th>
                <th style="text-align:right;">Auditors</th>
                <th style="text-align:right;" title="Avg Hours / FTE — bucket prod hours ÷ allocated auditors. (approx.) because Gamma denominator is share-derived, not headcount-exact.">Avg Hours / FTE (approx.)</th>
                <th style="text-align:right;">CPH</th>
                <th style="text-align:right;">CPH Goal</th>
                <th style="text-align:right;">Δ%</th>
            </tr></thead>
            <tbody>{body}</tbody>
        </table>
    </div>'''


def _render_breakdowns(bd: dict, current_month_label: str) -> str:
    out = ""
    out += tracker.breakdown_panel(f"By QA Bucket — {current_month_label}", bd["byBucket"], cat_label="Bucket")
    out += tracker.breakdown_panel(f"By WorkItemType — {current_month_label}", bd["byWorkItem"], cat_label="WorkItemType")
    out += tracker.breakdown_panel(f"By Segment — {current_month_label}", bd["bySegment"], cat_label="Segment")
    out += tracker.breakdown_panel(f"By Program Bucket — {current_month_label}", bd["byProgramBucket"], cat_label="Program_Bucket")
    out += tracker.breakdown_panel(f"By Client — {current_month_label}", bd["byClient"], cat_label="Client")
    out += tracker.breakdown_panel(f"By Review Type — {current_month_label}", bd["byReviewType"], cat_label="Review_Type")
    return f'''
    <div class="qa-section-hdr">MTD Breakdowns</div>
    <div class="bd-grid">{out}</div>'''


def render_qa_tab_html(qa_data: dict, current_month_label: str) -> str:
    """Full QA Production tab body (everything inside <div id='tab-qa-production'>)."""
    meta = qa_data["metadata"]
    qa_through = meta.get("qaDataThrough") or "—"
    inv_snap = meta.get("inventorySnapshot") or "—"
    coderqa_inv_snap = meta.get("coderqaInventorySnapshot")
    rc = meta.get("rowCounts", {})
    suspect = rc.get("suspect2024InCurrentMonth", 0)
    by_bucket = rc.get("byBucket", {})
    bucket_summary = " · ".join(
        f"{b} {by_bucket.get(b, 0)}" for b in BUCKET_DISPLAY_ORDER
    )
    suspect_html = (
        f'<div style="font-size:11px;color:var(--orange);margin-top:4px;">'
        f'⚠ {suspect} Gamma rows tagged Project_Year=2024 fall in current month — '
        f'included per scope §219 but flag for refresh.</div>'
        if suspect else ""
    )
    coderqa_inv_seg = (
        f' · <strong>CoderQA inv:</strong> {coderqa_inv_snap} '
        f'({meta.get("coderqaInventorySnapshotsAvailable", 0)} snapshots, '
        f'{rc.get("coderqaInventory", 0)} rows)'
        if coderqa_inv_snap else ""
    )
    return f'''
    <div style="background:var(--bg-card);border:1px solid var(--border);border-radius:8px;padding:10px 14px;margin-bottom:12px;font-size:11px;color:var(--text-muted);">
        <strong>QA data through:</strong> {qa_through} ·
        <strong>Inventory snapshot:</strong> {inv_snap} ({meta.get("inventorySnapshotsAvailable", 0)} snapshots available) ·
        <strong>Source rows:</strong> CoderQA {rc.get("coderqa", 0)} · Gamma {rc.get("gamma", 0)} · Inventory {rc.get("inventory", 0)}{coderqa_inv_seg} ·
        <strong>Buckets:</strong> {bucket_summary}
        {suspect_html}
    </div>
    {_render_kpi_strip(qa_data["kpis"])}
    {_render_inventory_section(qa_data["inventory"])}
    {_render_perf_section(qa_data["performance"])}
    {_render_daily_grid(qa_data["dailyGrid"])}
    {_render_breakdowns(qa_data["breakdowns"], current_month_label)}
    '''
