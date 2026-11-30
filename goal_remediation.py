"""Operator-facing CPH goal/baseline remediation layer (D-36).

`goal_match_report.csv` is the authoritative ROW-LEVEL audit — one row per
actuals row, every match/exclusion decision recorded. It is evidence, not a
work queue: an operator cannot read 9,431 rows to learn "which workbook cells
do I fix today".

This module derives two operator artifacts from that same evidence:

  cph_goal_data_issues.csv        actionable BACKEND DEFECTS — something is
                                  missing, malformed, duplicated or mismatched
                                  and a specific artifact needs correcting.

  cph_goal_calibration_review.csv ADVISORY calibration candidates — the data
                                  is fine, but a resolved goal may no longer
                                  reflect reality. Never a defect claim.

The split is deliberate and load-bearing. A goal that differs from actual
performance is NOT automatically wrong: the goal may be right and the
operation underperforming. Conflating the two would turn a target-setting
conversation into a data-quality ticket (or worse, invite someone to "fix"
a goal by moving it to whatever the actuals happen to say — the exact
self-referential failure the D-34 L6 retirement removed).

Both artifacts reconcile back to goal_match_report.csv: every issue row
carries a deterministic filter (Reconcile_Filter) that retrieves its
supporting rows.

NOTHING here mutates the goals workbook or any source feed. These are
read-only diagnostics that tell a human what to go and change.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
import csv
import hashlib

import business_days
import cph_goals
import paths

# ===========================================================================
# ISSUE TAXONOMY
# ===========================================================================
ISSUE_MISSING_GOAL = "MISSING_GOAL"
ISSUE_MISSING_BASELINE = "MISSING_BASELINE"
ISSUE_BROAD_FALLBACK = "BROAD_FALLBACK"
ISSUE_MAPPING_MISMATCH = "MAPPING_MISMATCH"
ISSUE_UNKNOWN_DIMENSION = "UNKNOWN_DIMENSION"
ISSUE_CONFLICTING_GOALS = "CONFLICTING_GOALS"
ISSUE_DUPLICATE_GOAL = "DUPLICATE_GOAL"
ISSUE_INVALID_GOAL = "INVALID_GOAL"
ISSUE_INVALID_BASELINE = "INVALID_BASELINE"
ISSUE_ZERO_MINUTES = "ZERO_MINUTES_WITH_PRODUCTION"
ISSUE_STALE_GOAL_PERIOD = "STALE_GOAL_PERIOD"

# Backend artifact vocabulary (where the operator goes to fix it).
BACKEND_GOALS_WORKBOOK = "CPH goals workbook"
BACKEND_CLIENT_MAPPING = "client mapping"
BACKEND_CODING_TYPE_NORM = "coding-type normalization"
BACKEND_REVIEW_CASE_NORM = "review-case normalization"
BACKEND_SOURCE_FEED = "source feed"
BACKEND_MINUTES_FEED = "productive-minutes feed"
BACKEND_BASELINE_FIELD = "baseline field"
BACKEND_PROJECT_YEAR = "project-year field"

# ---------------------------------------------------------------------------
# PRIORITY MODEL (deterministic; documented in the completion report).
#
#   P0  a PUBLISHED result is materially misleading or internally conflicting
#       (conflicting goals for one key; production with no productive time)
#   P1  unresolved goal or missing baseline over MATERIAL productive minutes
#   P2  broad fallback / low coverage over a meaningful but non-critical
#       population
#   P3  small or currently-inactive exposure — maintenance backlog
#
# Materiality is measured in PRODUCTIVE MINUTES and CHARTS, never row counts
# (a single row can carry more exposure than a hundred). Thresholds are
# module constants so they can be tuned without touching the logic; they are
# NEW in D-36 and are not an inherited business rule.
# ---------------------------------------------------------------------------
MATERIAL_MINUTES = 50_000.0      # ~833 productive hours
MEANINGFUL_MINUTES = 5_000.0     # ~83 productive hours
MATERIAL_CHARTS = 1_000.0

# Levels 3-5 drop Client entirely — a goal borrowed from other clients.
BROAD_FALLBACK_LEVELS = (3, 4, 5)

DATA_ISSUE_FIELDS = [
    "Issue_ID", "Priority", "Issue_Type", "Issue_Description",
    "Recommended_Action",
    "Client_Raw", "Client_Standardized", "Source", "Segment",
    "Review_Case", "Coding_Type", "Project_Year",
    "Current_Match_Status", "Current_Match_Level", "Current_Match_Source",
    "Resolved_Goal", "Resolved_Baseline",
    "Goal_Coverage_Pct", "Baseline_Coverage_Pct",
    "Productive_Minutes", "Actual_Charts", "Impacted_Row_Count",
    "First_Seen_Date", "Last_Seen_Date",
    "Suggested_Backend_File", "Suggested_Backend_Field",
    "Suggested_Backend_Key", "DQ_Status",
    "Expected_Key", "Actual_Key", "Reconcile_Filter",
]

# ===========================================================================
# CALIBRATION CONTRACT
# ===========================================================================
# Observation windows. 7BD/30BD mirror the repo's existing trailing-window
# idiom (client_pulse DOH uses 7 business days; capacity_needed uses a
# 20-business-day trailing window). 60D is a calendar window for a slower
# structural read. All three are computed from the ACTUALS feed's own max
# date, never the calendar date — a stale feed must not silently shrink a
# window (the same feed-aligned rule the O-G engine uses).
CALIB_WINDOW_SHORT_BDAYS = 7
CALIB_WINDOW_MID_BDAYS = 30
CALIB_WINDOW_LONG_DAYS = 60

# Variance thresholds — NEW in D-36, configurable, NOT an inherited rule.
# A goal is a candidate for review only when actual performance sits outside
# this band. Deliberately wide: normal operational variation must not create
# review noise.
CALIB_VARIANCE_THRESHOLD = 0.20          # ±20% vs goal
# Persistence: a single short-window excursion is never enough.
CALIB_MIN_PERSISTENT_PERIODS = 2
# Evidence floors.
CALIB_MIN_MINUTES_MID = 3_000.0          # ~50 productive hours in the 30BD window
CALIB_MIN_GOAL_COVERAGE = 0.80           # goal must actually cover the grain
CALIB_MIN_BASELINE_COVERAGE = 0.50       # for baseline-informed commentary only

# ---------------------------------------------------------------------------
# W-37 B1 — EXPLANATORY SEMANTICS
# ---------------------------------------------------------------------------
# Pre-W-37 this layer used "more than one Coding_Type is present" as a proxy
# for "an operational/mix effect may explain the variance". That proxy was
# not merely weak — it was STRUCTURALLY UNREACHABLE. Coding_Type is the 5th
# component of `_key_tuple`, and the only value ever added to the per-grain
# `types` set is that same row's Coding_Type, so `len(types) > 1` could never
# be true. Evidence: `Mix_Change_Flag` was empty on 148/148 live rows and
# `REVIEW_OPERATIONAL_UNDERPERFORMANCE` had never once fired.
#
# The redesign separates two things the old flag conflated, exactly as the
# W-37 contract requires:
#
#   POPULATION COMPOSITION (a fact about what is in the window)
#       SINGLE_TYPE_POPULATION / MULTI_TYPE_POPULATION
#   OBSERVED TEMPORAL SHIFT (a measurement across time)
#       CODING_TYPE_SHIFT_DETECTED / PROGRAM_SHIFT_DETECTED /
#       PAGE_COMPLEXITY_SHIFT_DETECTED / NO_EXPLANATORY_SHIFT /
#       INSUFFICIENT_EVIDENCE / DATA_QUALITY_BLOCKED
#
# A multi-type population is NEVER reported as a shift. A shift is only ever
# claimed when two time-separated sub-windows were both observable and the
# measured composition actually moved.
#
# Composition can only move at a scope where the moving dimension is free, so
# each signal is measured at the parent scope that frees its dimension and is
# then attributed down to the grain as a COMPETING EXPLANATION:
#   coding-type mix   → parent (Client, Source, Segment, Review_Case)
#   program mix       → parent (Client, Source, Segment)   [Review_Case = program]
#   page complexity   → the grain itself (pages-per-chart is grain-intrinsic)
POP_SINGLE_TYPE = "SINGLE_TYPE_POPULATION"
POP_MULTI_TYPE = "MULTI_TYPE_POPULATION"

SHIFT_CODING_TYPE = "CODING_TYPE_SHIFT_DETECTED"
SHIFT_PROGRAM = "PROGRAM_SHIFT_DETECTED"
SHIFT_PAGE_COMPLEXITY = "PAGE_COMPLEXITY_SHIFT_DETECTED"
SHIFT_NONE = "NO_EXPLANATORY_SHIFT"
SHIFT_INSUFFICIENT = "INSUFFICIENT_EVIDENCE"
SHIFT_BLOCKED = "DATA_QUALITY_BLOCKED"

# When more than one shift is measured, THIS order picks the single primary
# state for the artifact column. Every detected shift still appears in the
# reason codes and the evidence ledger, so nothing is lost by the collapse.
SHIFT_PRIORITY = (SHIFT_CODING_TYPE, SHIFT_PROGRAM, SHIFT_PAGE_COMPLEXITY)

# Temporal sub-windows, both INSIDE the existing 60-day long window so no new
# observation period is introduced:
#     RECENT = [w30, feed_max]    PRIOR = [w60, w30)
# Each side must clear its own exposure floor; otherwise the comparison is
# reported as INSUFFICIENT_EVIDENCE and NO shift is claimed.
CALIB_SHIFT_MIN_MINUTES_PER_PHASE = 1_000.0   # ~17 productive hours per side
# Composition distance = total variation = ½·Σ|share_recent − share_prior|,
# i.e. "what fraction of the mix moved". 0.15 = 15 points of the mix.
CALIB_MIX_SHIFT_TVD = 0.15
# Pages-per-chart is a ratio, so its move is measured relatively.
CALIB_PAGE_SHIFT_REL = 0.15

# ---------------------------------------------------------------------------
# W-37 B3 — REASON CODES (deterministic, documented in SEMANTIC_CONTRACTS.md)
# ---------------------------------------------------------------------------
RV01 = "RV01"   # Sustained positive variance
RV02 = "RV02"   # Sustained negative variance
RV03 = "RV03"   # Goal coverage below threshold
RV04 = "RV04"   # Baseline coverage limited
RV05 = "RV05"   # Multi-type population
RV06 = "RV06"   # Coding-type shift detected
RV07 = "RV07"   # Program shift detected
RV08 = "RV08"   # Page complexity shift detected
RV09 = "RV09"   # Data-quality blocked
RV10 = "RV10"   # Insufficient persistence
REASON_CODE_TEXT = {
    RV01: "Sustained positive variance",
    RV02: "Sustained negative variance",
    RV03: "Goal coverage below threshold",
    RV04: "Baseline coverage limited",
    RV05: "Multi-type population",
    RV06: "Coding-type shift detected",
    RV07: "Program shift detected",
    RV08: "Page complexity shift detected",
    RV09: "Data-quality blocked",
    RV10: "Insufficient persistence",
}

# ---------------------------------------------------------------------------
# W-37 B2 — CONFIDENCE MODEL (deterministic; never an arbitrary label)
# ---------------------------------------------------------------------------
# Confidence answers ONE question: how much weight should an operator put on
# this row as a genuine GOAL-CALIBRATION question? It is not a probability and
# it never expresses an opinion about whether the goal is right.
#
#   BLOCKED  the row cannot be judged at all — a data-quality defect or an
#            unresolvable goal must be fixed first (it is a data issue, not a
#            calibration question).
#   LOW      judged, but either the evidence floor was not met, or a competing
#            explanation was DETECTED — the variance may not be about the goal.
#   MEDIUM / HIGH  scored on the ladder below (competing signals absent).
#
# Points (max 8). Each term is one of the five factors the contract names:
#   persistence          3+ consecutive periods = 2, exactly 2 = 1
#   coverage (exposure)  ≥4× the minutes floor = 2, ≥2× = 1
#   data quality         baseline coverage at/above its floor = 1
#   evidence completeness  explanatory shift evaluation actually ran = 1
#   agreement            7BD/30BD/60D all outside the band, same sign = 2;
#                        30BD+60D agree = 1
# HIGH ≥ 6, MEDIUM ≥ 3, else LOW.
CONF_HIGH = "HIGH"
CONF_MEDIUM = "MEDIUM"
CONF_LOW = "LOW"
CONF_BLOCKED = "BLOCKED"
CONF_HIGH_MIN_SCORE = 6
CONF_MEDIUM_MIN_SCORE = 3
CONF_MAX_SCORE = 8

CALIB_RETAIN = "RETAIN_GOAL"
CALIB_LOW = "REVIEW_GOAL_POSSIBLY_LOW"
CALIB_HIGH = "REVIEW_GOAL_POSSIBLY_HIGH"
CALIB_UNDERPERF = "REVIEW_OPERATIONAL_UNDERPERFORMANCE"
CALIB_INSUFFICIENT = "INSUFFICIENT_EVIDENCE"
CALIB_BLOCKED = "DATA_QUALITY_BLOCKED"

# Rule-set version. BUMP whenever any threshold above changes, so a stored
# queue stays interpretable against the parameters that produced it. These
# are INITIAL DIAGNOSTIC PARAMETERS, not established enterprise policy.
# w37.1 — adds the explanatory-shift thresholds, the confidence model and the
# reason codes; no pre-existing threshold moved.
CALIBRATION_RULE_VERSION = "w37.1"

CALIBRATION_FIELDS = [
    "Client", "Source", "Segment", "Review_Case", "Coding_Type", "Project_Year",
    "Resolved_Goal", "Actual_CPH_7BD", "Actual_CPH_30BD", "Actual_CPH_60D",
    "Variance_7BD_vs_Goal", "Variance_30BD_vs_Goal", "Variance_60D_vs_Goal",
    "Productive_Minutes_30BD", "Productive_Minutes_60D",
    "Goal_Coverage_Pct", "Baseline_Coverage_Pct",
    "Consecutive_Periods_Outside_Threshold", "Mix_Change_Flag",
    "Data_Quality_Flag", "Calibration_Status", "Calibration_Reason",
    "Recommended_Review", "Reconcile_Filter",
    # Rule provenance — the artifact stays interpretable if thresholds move.
    "Calibration_Rule_Version", "Applied_Variance_Threshold",
    "Applied_Persistence_Threshold", "Applied_Minutes_Threshold",
    "Applied_Goal_Coverage_Threshold", "Applied_Baseline_Coverage_Threshold",
    "Evaluation_As_Of_Date",
    # --- W-37 B1/B2/B3: explicit semantics, explainability, reason codes ---
    # Population composition and observed temporal shift are SEPARATE columns
    # precisely so a multi-type population can never be read as a shift.
    "Population_State", "Explanatory_Shift_State",
    "Coding_Type_Shift_Distance", "Program_Shift_Distance",
    "Page_Complexity_Shift_Pct",
    "Shift_Evidence_Window_Recent", "Shift_Evidence_Window_Prior",
    "Shift_Minutes_Recent", "Shift_Minutes_Prior",
    # Structured evidence ledger — machine-readable booleans plus the human
    # ✓/✗ rendering of the same facts (they can never disagree: the string is
    # generated FROM the booleans).
    "EV_Sustained_Variance", "EV_Sufficient_Productive_Minutes",
    "EV_Sufficient_Goal_Coverage", "EV_Sufficient_Baseline_Coverage",
    "EV_Coding_Type_Shift", "EV_Program_Shift", "EV_Page_Complexity_Shift",
    "Evidence_Summary",
    "Confidence", "Confidence_Score", "Confidence_Basis",
    "Reason_Codes", "Reason_Code_Text",
    "Applied_Mix_Shift_Threshold", "Applied_Page_Shift_Threshold",
    "Applied_Shift_Phase_Minutes_Threshold",
]


def _bdays_back(end: date, n: int) -> date:
    """Start of the trailing window of `n` business days ending on and
    including `end`. Delegates to the ONE business-day calendar."""
    return business_days.business_days_back(end, n)


def _parse_iso(s):
    try:
        return datetime.strptime((s or "").strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        return None


def _key_tuple(r: dict) -> tuple:
    """The resolver's L0 key for a row, in display order."""
    return (r.get("Client", ""), r.get("Source", ""), r.get("Segment", ""),
            r.get("Review_Case", ""), r.get("Coding_Type", ""))


def _key_str(t) -> str:
    return " | ".join(str(x) for x in t)


def stable_issue_id(issue_type: str, key: tuple, extra: str = "") -> str:
    """Deterministic, human-workflow-stable Issue_ID.

    Derived ONLY from the backend issue IDENTITY — issue type + the exact
    key that must be corrected (+ an optional discriminator such as the
    offending field). Deliberately NOT derived from row position, exposure
    amount, priority or reporting date, so an external action log can join
    on Issue_ID across refreshes while volumes and priorities move.
    """
    payload = "|".join([issue_type, *(str(x) for x in key), extra])
    return "GI-" + hashlib.sha1(payload.encode("utf-8")).hexdigest()[:10].upper()


def _recon_filter(r: dict) -> str:
    """Deterministic filter retrieving this issue's supporting rows from
    goal_match_report.csv."""
    return (f'Client_Raw={r.get("Client","")};Source={r.get("Source","")};'
            f'Segment={r.get("Segment","")};Review_Case={r.get("Review_Case","")};'
            f'Coding_Type={r.get("Coding_Type","")}')


# ===========================================================================
# DATA ISSUES
# ===========================================================================
def build_data_issues(actuals: list[dict], resolver, goals: list[dict],
                      mapping: dict | None = None,
                      raw_goal_rows: list[dict] | None = None) -> list[dict]:
    """Derive the operator work queue. Grouped to the exact backend key that
    needs correcting — never collapsed across unrelated clients/dimensions."""
    mapping = mapping or {}
    issues: list[dict] = []
    seq = 0

    def _std(raw: str) -> str:
        e = mapping.get((raw or "").strip())
        return (e["standardized"] if e and e.get("standardized") else raw) or ""

    # ---- goal-table integrity (independent of actuals) --------------------
    by_key: dict[tuple, list[dict]] = defaultdict(list)
    for g in goals:
        by_key[(g["Client"], g["Source"], g["Segment"],
                g["Review_Case"], g["Coding_Type"])].append(g)
    for key, rows in sorted(by_key.items(), key=lambda kv: _key_str(kv[0])):
        if len(rows) < 2:
            continue
        vals = {round(float(x["CPH_Goal_2026"]), 6) for x in rows}
        seq += 1
        conflicting = len(vals) > 1
        issues.append({
            "Issue_ID": stable_issue_id(
                ISSUE_CONFLICTING_GOALS if conflicting else ISSUE_DUPLICATE_GOAL,
                key, "CPH_Goal_2026"),
            "Priority": "P0" if conflicting else "P3",
            "Issue_Type": (ISSUE_CONFLICTING_GOALS if conflicting
                           else ISSUE_DUPLICATE_GOAL),
            "Issue_Description": (
                f"{len(rows)} goal rows share one key with "
                f"{'DIFFERING' if conflicting else 'identical'} CPH_Goal_2026 "
                f"({sorted(vals)}). The resolver takes first-write-wins, so "
                + ("the published goal depends on sheet row order."
                   if conflicting else "the duplicate is inert but misleading.")),
            "Recommended_Action": (
                "Resolve to a single authoritative row for this key."
                if conflicting else "Remove the redundant duplicate row."),
            "Client_Raw": key[0], "Client_Standardized": _std(key[0]),
            "Source": key[1], "Segment": key[2],
            "Review_Case": key[3], "Coding_Type": key[4],
            "Project_Year": "", "Current_Match_Status": "", "Current_Match_Level": "",
            "Current_Match_Source": "", "Resolved_Goal": "", "Resolved_Baseline": "",
            "Goal_Coverage_Pct": "", "Baseline_Coverage_Pct": "",
            "Productive_Minutes": 0, "Actual_Charts": 0,
            "Impacted_Row_Count": len(rows),
            "First_Seen_Date": "", "Last_Seen_Date": "",
            "Suggested_Backend_File": BACKEND_GOALS_WORKBOOK,
            "Suggested_Backend_Field": "CPH_Goal_2026",
            "Suggested_Backend_Key": _key_str(key),
            "DQ_Status": "OPEN",
            "Expected_Key": _key_str(key), "Actual_Key": _key_str(key),
            "Reconcile_Filter": (
                f"Client_Raw={key[0]};Source={key[1]};Segment={key[2]};"
                f"Review_Case={key[3]};Coding_Type={key[4]}"),
        })

    # Rows the loader dropped (unparseable goal) / invalid baselines.
    for raw in (raw_goal_rows or []):
        g_raw = raw.get("CPH_Goal_2026")
        b_raw = raw.get("Baseline_CPH_2025")
        bad_goal = True
        try:
            bad_goal = g_raw is None or g_raw == "" or float(g_raw) <= 0
        except (TypeError, ValueError):
            bad_goal = True
        bad_base = (b_raw not in (None, "")
                    and not cph_goals._is_valid_baseline(b_raw))
        if not (bad_goal or bad_base):
            continue
        seq += 1
        key = (raw.get("Client", ""), raw.get("Source", ""), raw.get("Segment", ""),
               raw.get("Review_Case", ""), raw.get("Coding_Type", ""))
        issues.append({
            "Issue_ID": stable_issue_id(
                ISSUE_INVALID_GOAL if bad_goal else ISSUE_INVALID_BASELINE,
                key, "CPH_Goal_2026" if bad_goal else "Baseline_CPH_2025"),
            "Priority": "P0" if bad_goal else "P2",
            "Issue_Type": ISSUE_INVALID_GOAL if bad_goal else ISSUE_INVALID_BASELINE,
            "Issue_Description": (
                f"Goal row has an unusable CPH_Goal_2026 ({g_raw!r}) and is "
                f"DROPPED at load — the key silently falls through to a "
                f"fallback level or to UNRESOLVED." if bad_goal else
                f"Goal row has an unusable Baseline_CPH_2025 ({b_raw!r}); it is "
                f"treated as missing and excluded from baseline blends."),
            "Recommended_Action": (
                "Enter a positive numeric CPH_Goal_2026 or delete the row."
                if bad_goal else
                "Enter a positive numeric Baseline_CPH_2025 or leave it blank."),
            "Client_Raw": key[0], "Client_Standardized": _std(key[0]),
            "Source": key[1], "Segment": key[2],
            "Review_Case": key[3], "Coding_Type": key[4],
            "Project_Year": "", "Current_Match_Status": "", "Current_Match_Level": "",
            "Current_Match_Source": "", "Resolved_Goal": "", "Resolved_Baseline": "",
            "Goal_Coverage_Pct": "", "Baseline_Coverage_Pct": "",
            "Productive_Minutes": 0, "Actual_Charts": 0, "Impacted_Row_Count": 1,
            "First_Seen_Date": "", "Last_Seen_Date": "",
            "Suggested_Backend_File": BACKEND_GOALS_WORKBOOK,
            "Suggested_Backend_Field": ("CPH_Goal_2026" if bad_goal
                                        else "Baseline_CPH_2025"),
            "Suggested_Backend_Key": _key_str(key), "DQ_Status": "OPEN",
            "Expected_Key": _key_str(key), "Actual_Key": _key_str(key),
            "Reconcile_Filter": (
                f"Client_Raw={key[0]};Source={key[1]};Segment={key[2]};"
                f"Review_Case={key[3]};Coding_Type={key[4]}"),
        })

    # ---- exposure-driven issues (grouped at the resolver's L0 key) --------
    goal_dims = {
        "Source": {g["Source"] for g in goals},
        "Segment": {g["Segment"] for g in goals},
        "Review_Case": {g["Review_Case"] for g in goals},
        "Coding_Type": {g["Coding_Type"] for g in goals},
    }
    goal_std_clients = {_std(g["Client"]) for g in goals}
    goal_raw_clients = {g["Client"] for g in goals}
    goal_years = {str(g.get("Project_Year", "") or "") for g in goals}

    grains: dict[tuple, dict] = defaultdict(lambda: {
        "minutes": 0.0, "charts": 0.0, "rows": 0, "zero_min_charts": 0.0,
        "zero_min_rows": 0, "first": "", "last": "", "years": set(),
    })
    for r in actuals:
        k = _key_tuple(r)
        a = grains[k]
        m = r.get("Minutes", 0) or 0
        c = r.get("Chart_Count", 0) or 0
        d = (r.get("StatusDate") or "").strip()
        a["rows"] += 1
        a["years"].add(str(r.get("Project_Year", "") or ""))
        if d:
            a["first"] = d if not a["first"] else min(a["first"], d)
            a["last"] = d if not a["last"] else max(a["last"], d)
        if m > 0:
            a["minutes"] += m
            a["charts"] += c
        elif c > 0:
            a["zero_min_charts"] += c
            a["zero_min_rows"] += 1

    for k in sorted(grains, key=_key_str):
        a = grains[k]
        client, source, segment, review_case, coding_type = k
        std_client = _std(client)
        res = resolver.resolve(client, source, segment, review_case, coding_type)
        lvl, status = res["matchLevel"], res["matchStatus"]
        base = None
        if res["isResolved"]:
            _g, base, _l = resolver.lookup(client, source, segment,
                                           review_case, coding_type)
        years = sorted(y for y in a["years"] if y)

        common = {
            "Client_Raw": client, "Client_Standardized": std_client,
            "Source": source, "Segment": segment,
            "Review_Case": review_case, "Coding_Type": coding_type,
            "Project_Year": ",".join(years),
            "Current_Match_Status": status,
            "Current_Match_Level": "" if lvl is None else lvl,
            "Current_Match_Source": res["matchSource"] or "",
            "Resolved_Goal": ("" if res["goal"] is None
                              else round(res["goal"], 4)),
            "Resolved_Baseline": ("" if base is None else round(base, 4)),
            "Goal_Coverage_Pct": 0.0 if lvl is None else 1.0,
            "Baseline_Coverage_Pct": 0.0 if base is None else 1.0,
            "Productive_Minutes": round(a["minutes"], 1),
            "Actual_Charts": round(a["charts"], 1),
            "Impacted_Row_Count": a["rows"],
            "First_Seen_Date": a["first"], "Last_Seen_Date": a["last"],
            "DQ_Status": "OPEN",
            "Reconcile_Filter": (
                f"Client_Raw={client};Source={source};Segment={segment};"
                f"Review_Case={review_case};Coding_Type={coding_type}"),
        }

        def _emit(issue_type, priority, desc, action, bfile, bfield,
                  expected="", actual="", exposure=None):
            nonlocal seq
            seq += 1
            row = dict(common)
            if exposure:
                row.update(exposure)
            row.update({
                "Issue_ID": stable_issue_id(issue_type, k, bfield),
                "Priority": priority,
                "Issue_Type": issue_type, "Issue_Description": desc,
                "Recommended_Action": action,
                "Suggested_Backend_File": bfile,
                "Suggested_Backend_Field": bfield,
                "Suggested_Backend_Key": _key_str(k),
                "Expected_Key": expected or _key_str(k),
                "Actual_Key": actual or _key_str(k),
            })
            issues.append(row)

        # production recorded with no productive time
        if a["zero_min_charts"] > 0:
            # INVARIANT: this issue describes ONLY the zero-minute rows —
            # Productive_Minutes = 0 and Actual_Charts = the stranded charts.
            # Reporting the grain's positive-minute exposure here would
            # overstate the defect by orders of magnitude (the grain usually
            # also contains healthy rows).
            _emit(ISSUE_ZERO_MINUTES,
                  "P0" if a["zero_min_charts"] >= MATERIAL_CHARTS else "P2",
                  f"{a['zero_min_rows']} row(s) carry {a['zero_min_charts']:,.0f} "
                  f"charts with zero/absent productive minutes. Charts remain in "
                  f"production totals, but the exposure cannot enter any "
                  f"minutes-weighted CPH, goal or baseline blend.",
                  "Confirm whether the minutes are genuinely absent or dropped "
                  "upstream; restore productive minutes for these rows.",
                  BACKEND_MINUTES_FEED, "Minutes",
                  exposure={"Productive_Minutes": 0.0,
                            "Actual_Charts": round(a["zero_min_charts"], 1),
                            "Impacted_Row_Count": a["zero_min_rows"]})

        if a["minutes"] <= 0:
            continue

        if lvl is None:
            # Why did it miss? Point at the most specific likely cause.
            unknown = [d for d, vals in goal_dims.items()
                       if (k[["Client", "Source", "Segment", "Review_Case",
                              "Coding_Type"].index(d)] not in vals)]
            client_known = (client in goal_raw_clients
                            or std_client in goal_std_clients)
            if unknown:
                dim = unknown[0]
                actual_val = k[["Client", "Source", "Segment", "Review_Case",
                                "Coding_Type"].index(dim)]
                bfile = {"Coding_Type": BACKEND_CODING_TYPE_NORM,
                         "Review_Case": BACKEND_REVIEW_CASE_NORM}.get(
                             dim, BACKEND_SOURCE_FEED)
                _emit(ISSUE_UNKNOWN_DIMENSION,
                      "P1" if a["minutes"] >= MATERIAL_MINUTES else
                      ("P2" if a["minutes"] >= MEANINGFUL_MINUTES else "P3"),
                      f"{dim}={actual_val!r} never appears in the goals sheet, so "
                      f"no L0-L5 key can match. {a['minutes']:,.0f} productive "
                      f"minutes are excluded from every goal comparison.",
                      f"Review the {dim} alias/normalization for {actual_val!r}, "
                      f"or add a goal row carrying that value.",
                      bfile, dim,
                      expected=_key_str(k), actual=_key_str(k))
            elif not client_known:
                _emit(ISSUE_MAPPING_MISMATCH,
                      "P1" if a["minutes"] >= MATERIAL_MINUTES else "P2",
                      f"Client {client!r} (standardized {std_client!r}) has "
                      f"production but no goal row resolves for it. Every other "
                      f"dimension value is known to the goals sheet, so this is "
                      f"most likely a client-name/mapping drift.",
                      "Align the goals-workbook Client spelling with the "
                      "actuals' standardized client, or add the mapping entry.",
                      BACKEND_CLIENT_MAPPING, "StandardizedClient",
                      expected=_key_str((std_client,) + k[1:]),
                      actual=_key_str(k))
            else:
                _emit(ISSUE_MISSING_GOAL,
                      "P1" if a["minutes"] >= MATERIAL_MINUTES else
                      ("P2" if a["minutes"] >= MEANINGFUL_MINUTES else "P3"),
                      f"No goal row matches this key through fallback level L5. "
                      f"{a['minutes']:,.0f} productive minutes / "
                      f"{a['charts']:,.0f} charts are excluded from the goal "
                      f"blend, variance, attainment and goal-derived capacity.",
                      "Add a CY26 goal row for this exact key (or a broader key "
                      "the fallback can reach).",
                      BACKEND_GOALS_WORKBOOK, "CPH_Goal_2026")
        else:
            if lvl in BROAD_FALLBACK_LEVELS:
                _emit(ISSUE_BROAD_FALLBACK,
                      "P1" if a["minutes"] >= MATERIAL_MINUTES else
                      ("P2" if a["minutes"] >= MEANINGFUL_MINUTES else "P3"),
                      f"Resolves only at L{lvl} ({res['matchSource']}), a "
                      f"CLIENT-FREE level — the goal is borrowed from other "
                      f"clients' rows, not set for this one. "
                      f"{a['minutes']:,.0f} productive minutes are measured "
                      f"against it.",
                      "Add a client-specific goal row so this exposure stops "
                      "inheriting a cross-client average.",
                      BACKEND_GOALS_WORKBOOK, "CPH_Goal_2026")
            if base is None:
                _emit(ISSUE_MISSING_BASELINE,
                      "P1" if a["minutes"] >= MATERIAL_MINUTES else
                      ("P2" if a["minutes"] >= MEANINGFUL_MINUTES else "P3"),
                      f"A goal resolves (L{lvl}) but no valid 2025 baseline "
                      f"does, so improvement-vs-baseline cannot be computed "
                      f"for {a['minutes']:,.0f} productive minutes.",
                      "Populate Baseline_CPH_2025 for the matching goal row(s).",
                      BACKEND_BASELINE_FIELD, "Baseline_CPH_2025")

        if goal_years and years and not (set(years) & goal_years) and \
                any(y for y in goal_years):
            _emit(ISSUE_STALE_GOAL_PERIOD, "P3",
                  f"Actuals carry Project_Year {years}, which does not appear "
                  f"among the goal rows' periods {sorted(goal_years)}.",
                  "Confirm the goal set covers the reporting period.",
                  BACKEND_PROJECT_YEAR, "Project_Year")

    _PRIO = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
    issues.sort(key=lambda r: (_PRIO.get(r["Priority"], 9),
                               -float(r.get("Productive_Minutes") or 0),
                               r["Issue_Type"], r["Issue_ID"]))
    return issues


# ===========================================================================
# CALIBRATION REVIEW
# ===========================================================================
def _mix_total_variation(recent: dict, prior: dict) -> float | None:
    """Composition distance between two minutes-keyed mixes.

    Total variation = ½·Σ|share_recent − share_prior| ∈ [0, 1], read as "what
    fraction of the mix moved". Returns None when either side has no exposure
    — an unobservable comparison, never a zero-distance one.
    """
    rt, pt = sum(recent.values()), sum(prior.values())
    if rt <= 0 or pt <= 0:
        return None
    keys = set(recent) | set(prior)
    return 0.5 * sum(abs(recent.get(k, 0.0) / rt - prior.get(k, 0.0) / pt)
                     for k in keys)


def _phase_of(d: str, w30: str, w60: str) -> str | None:
    """RECENT = [w30, feed_max]; PRIOR = [w60, w30). Outside the 60-day long
    window the row takes part in no temporal comparison."""
    if d >= w30:
        return "recent"
    if d >= w60:
        return "prior"
    return None


def _shift_verdict(recent: dict, prior: dict, threshold: float) -> tuple:
    """(detected: bool|None, distance: float|None). `None` detected means the
    comparison was not observable — the caller must report INSUFFICIENT
    EVIDENCE and must NOT claim a shift."""
    if (sum(recent.values()) < CALIB_SHIFT_MIN_MINUTES_PER_PHASE
            or sum(prior.values()) < CALIB_SHIFT_MIN_MINUTES_PER_PHASE):
        return (None, None)
    dist = _mix_total_variation(recent, prior)
    if dist is None:
        return (None, None)
    return (dist > threshold, dist)


def build_calibration_review(actuals: list[dict], resolver,
                             dq_blocked_keys: set | None = None) -> list[dict]:
    """Advisory calibration candidates. Never asserts a goal is wrong.

    W-37: every row carries an explicit population state, an explicit
    OBSERVED-temporal-shift state, a structured evidence ledger, a
    deterministic confidence grade and deterministic reason codes. A shift is
    claimed only when two time-separated sub-windows were both observable and
    the composition actually moved; a multi-type population is reported as a
    population fact and never as a shift.
    """
    dq_blocked_keys = dq_blocked_keys or set()
    feed_max = max(((r.get("StatusDate") or "") for r in actuals), default="")
    end = _parse_iso(feed_max)
    if end is None:
        return []
    w7 = _bdays_back(end, CALIB_WINDOW_SHORT_BDAYS).isoformat()
    w30 = _bdays_back(end, CALIB_WINDOW_MID_BDAYS).isoformat()
    w60 = (end - timedelta(days=CALIB_WINDOW_LONG_DAYS)).isoformat()
    end_iso = end.isoformat()

    acc: dict[tuple, dict] = defaultdict(lambda: {
        "c7": 0.0, "m7": 0.0, "c30": 0.0, "m30": 0.0, "c60": 0.0, "m60": 0.0,
        "months": defaultdict(lambda: [0.0, 0.0]), "types": set(),
        "years": set(),
        # Grain-intrinsic page complexity, split by temporal phase.
        "pages": {"recent": 0.0, "prior": 0.0},
        "pgcharts": {"recent": 0.0, "prior": 0.0},
        # Per-phase minutes at the GRAIN. The page-complexity comparison is
        # grain-intrinsic, so it must clear the exposure floor on its own
        # exposure — the parent-scope minutes behind the composition signals
        # can be large while this grain's own sample is tiny.
        "pmin": {"recent": 0.0, "prior": 0.0},
    })
    # Parent-scope minutes mixes for the two composition signals. Composition
    # can only move where the dimension is free, so each is accumulated at the
    # scope that frees it (see the W-37 B1 contract block above).
    ct_mix: dict[tuple, dict] = defaultdict(
        lambda: {"recent": defaultdict(float), "prior": defaultdict(float)})
    pg_mix: dict[tuple, dict] = defaultdict(
        lambda: {"recent": defaultdict(float), "prior": defaultdict(float)})
    for r in actuals:
        m = r.get("Minutes", 0) or 0
        if m <= 0:
            continue
        d = (r.get("StatusDate") or "").strip()
        if not d or d > end_iso:
            continue
        k = _key_tuple(r)
        a = acc[k]
        c = r.get("Chart_Count", 0) or 0
        a["years"].add(str(r.get("Project_Year", "") or ""))
        a["types"].add(r.get("Coding_Type", ""))
        if d >= w7:
            a["c7"] += c; a["m7"] += m
        if d >= w30:
            a["c30"] += c; a["m30"] += m
        if d >= w60:
            a["c60"] += c; a["m60"] += m
            mk = d[:7]
            a["months"][mk][0] += c
            a["months"][mk][1] += m
        phase = _phase_of(d, w30, w60)
        if phase is not None:
            client, source, segment, review_case, coding_type = k
            ct_mix[(client, source, segment, review_case)][phase][coding_type] += m
            pg_mix[(client, source, segment)][phase][review_case] += m
            a["pages"][phase] += c * (r.get("Avg-Pages", 0) or 0)
            a["pgcharts"][phase] += c
            a["pmin"][phase] += m

    out: list[dict] = []
    for k in sorted(acc, key=_key_str):
        a = acc[k]
        client, source, segment, review_case, coding_type = k
        res = resolver.resolve(client, source, segment, review_case, coding_type)
        goal = res["goal"]
        base = None
        if res["isResolved"]:
            _g, base, _l = resolver.lookup(client, source, segment,
                                           review_case, coding_type)

        def cph(c, m):
            return (c / (m / 60.0)) if m > 0 else None
        a7, a30, a60 = cph(a["c7"], a["m7"]), cph(a["c30"], a["m30"]), cph(a["c60"], a["m60"])

        def var(x):
            return ((x - goal) / goal) if (goal and x is not None) else None
        v7, v30, v60 = var(a7), var(a30), var(a60)

        # Persistence: consecutive months in the long window outside the band.
        streak = 0
        best = 0
        for mk in sorted(a["months"]):
            c, m = a["months"][mk]
            mc = cph(c, m)
            mv = ((mc - goal) / goal) if (goal and mc is not None) else None
            if mv is not None and abs(mv) > CALIB_VARIANCE_THRESHOLD:
                streak += 1
                best = max(best, streak)
            else:
                streak = 0

        # NOTE (W-37, documented not changed): goal coverage is BINARY at this
        # grain by construction. Resolution depends only on the key, and the
        # key is constant inside a grain, so a grain either resolves entirely
        # (1.0) or not at all (0.0) — and the 0.0 case has already exited as
        # CALIB_BLOCKED two branches above. The `CALIB_MIN_GOAL_COVERAGE`
        # floor and reason code RV03 are therefore UNREACHABLE at this grain
        # today. Both are retained deliberately: they are part of the
        # published contract and become live the moment calibration is ever
        # evaluated at a coarser grain. See SEMANTIC_CONTRACTS.md
        # "Calibration → Coverage semantics". Baseline coverage is genuinely
        # variable (135 covered / 13 not on the current feed).
        goal_cov = 0.0 if not res["isResolved"] else 1.0
        base_cov = 0.0 if base is None else 1.0
        dq_flag = "BLOCKED" if k in dq_blocked_keys else ""

        # ---- W-37 B1: population composition (a FACT) --------------------
        # Measured at the parent scope that frees Coding_Type. At the grain
        # itself Coding_Type is fixed by construction, which is exactly why
        # the pre-W-37 grain-level `types` set could never exceed one member.
        _ct_parent = ct_mix.get((client, source, segment, review_case),
                                {"recent": {}, "prior": {}})
        _pg_parent = pg_mix.get((client, source, segment),
                                {"recent": {}, "prior": {}})
        _types_in_parent = set(_ct_parent["recent"]) | set(_ct_parent["prior"])
        population_state = (POP_MULTI_TYPE if len(_types_in_parent) > 1
                            else POP_SINGLE_TYPE)

        # ---- W-37 B1: OBSERVED temporal shift (a MEASUREMENT) ------------
        ct_detected, ct_dist = _shift_verdict(
            _ct_parent["recent"], _ct_parent["prior"], CALIB_MIX_SHIFT_TVD)
        pg_detected, pg_dist = _shift_verdict(
            _pg_parent["recent"], _pg_parent["prior"], CALIB_MIX_SHIFT_TVD)

        # Page complexity is grain-intrinsic: pages-per-chart, recent vs prior.
        _ppc_r = (a["pages"]["recent"] / a["pgcharts"]["recent"]
                  if a["pgcharts"]["recent"] > 0 else None)
        _ppc_p = (a["pages"]["prior"] / a["pgcharts"]["prior"]
                  if a["pgcharts"]["prior"] > 0 else None)
        _m_recent = sum(_ct_parent["recent"].values())
        _m_prior = sum(_ct_parent["prior"].values())
        # Same per-phase exposure floor as the composition signals — no signal
        # may be asserted from an under-exposed phase (W-37 contract).
        _pc_observable = (
            _ppc_r is not None and _ppc_p is not None and _ppc_p > 0
            and a["pgcharts"]["recent"] > 0 and a["pgcharts"]["prior"] > 0
            and a["pmin"]["recent"] >= CALIB_SHIFT_MIN_MINUTES_PER_PHASE
            and a["pmin"]["prior"] >= CALIB_SHIFT_MIN_MINUTES_PER_PHASE
        )
        if not _pc_observable:
            pc_detected, pc_rel = None, None
        else:
            pc_rel = (_ppc_r - _ppc_p) / _ppc_p
            pc_detected = abs(pc_rel) > CALIB_PAGE_SHIFT_REL

        _detected = {SHIFT_CODING_TYPE: ct_detected,
                     SHIFT_PROGRAM: pg_detected,
                     SHIFT_PAGE_COMPLEXITY: pc_detected}
        if dq_flag:
            # A DQ defect makes the composition evidence untrustworthy too.
            shift_state = SHIFT_BLOCKED
        elif any(v is True for v in _detected.values()):
            shift_state = next(s for s in SHIFT_PRIORITY
                               if _detected[s] is True)
        elif all(v is None for v in _detected.values()):
            # Nothing was observable — this is NOT evidence of stability.
            shift_state = SHIFT_INSUFFICIENT
        else:
            shift_state = SHIFT_NONE

        # `Mix_Change_Flag` is RETAINED for artifact-column stability but is
        # now truthful to its own name: it marks a MEASURED coding-type shift,
        # never mere multi-type presence. It was empty on every live row
        # before W-37, so no consumer can have depended on the old meaning.
        mix_flag = "Y" if ct_detected is True else ""

        # ---- eligibility ladder (documented; every exit is explicit) ----
        if dq_flag:
            status, reason = CALIB_BLOCKED, (
                "A data-quality issue affects this grain; calibration is not "
                "evaluated until it clears.")
        elif not res["isResolved"] or goal is None:
            status, reason = CALIB_BLOCKED, (
                "No resolvable CPH goal — this is a data issue, not a "
                "calibration question. See cph_goal_data_issues.csv.")
        elif goal_cov < CALIB_MIN_GOAL_COVERAGE:
            status, reason = CALIB_INSUFFICIENT, (
                f"Goal coverage {goal_cov*100:.0f}% is below the "
                f"{CALIB_MIN_GOAL_COVERAGE*100:.0f}% evidence floor.")
        elif a["m30"] < CALIB_MIN_MINUTES_MID:
            status, reason = CALIB_INSUFFICIENT, (
                f"Only {a['m30']:,.0f} productive minutes in the "
                f"{CALIB_WINDOW_MID_BDAYS}-business-day window (floor "
                f"{CALIB_MIN_MINUTES_MID:,.0f}).")
        elif v30 is None:
            status, reason = CALIB_INSUFFICIENT, "No usable variance."
        elif best < CALIB_MIN_PERSISTENT_PERIODS:
            status, reason = (CALIB_RETAIN, (
                f"Variance is within the ±{CALIB_VARIANCE_THRESHOLD*100:.0f}% "
                f"band or not persistent ({best} consecutive period(s); "
                f"{CALIB_MIN_PERSISTENT_PERIODS} required)."))
        elif v30 > CALIB_VARIANCE_THRESHOLD:
            # A competing explanation qualifies an OVER-performance reading
            # just as much as an under-performance one: if the work got
            # structurally lighter, beating the goal is not evidence that the
            # goal is unambitious. The status stays advisory either way.
            _competing_up = [s for s in SHIFT_PRIORITY if _detected[s] is True]
            status = CALIB_LOW
            reason = (
                f"Actual CPH has exceeded the goal by more than "
                f"{CALIB_VARIANCE_THRESHOLD*100:.0f}% for {best} consecutive "
                f"periods — the target may no longer be ambitious enough.")
            if _competing_up:
                _named_up = {
                    SHIFT_CODING_TYPE: "the coding-type mix",
                    SHIFT_PROGRAM: "the program mix",
                    SHIFT_PAGE_COMPLEXITY: "pages per chart",
                }
                reason += (
                    " Note: over the same window "
                    + ", ".join(_named_up[s] for s in _competing_up)
                    + " also moved materially, so part of the gain may be a "
                      "composition effect rather than headroom in the target.")
        elif v30 < -CALIB_VARIANCE_THRESHOLD:
            # W-37: the operational-underperformance branch now turns on a
            # MEASURED competing explanation, not on mere multi-type
            # presence. Pre-W-37 this condition was unreachable, so the
            # status had never once been emitted.
            _competing = [s for s in SHIFT_PRIORITY if _detected[s] is True]
            status = CALIB_UNDERPERF if _competing else CALIB_HIGH
            _lead = (f"Actual CPH has trailed the goal by more than "
                     f"{CALIB_VARIANCE_THRESHOLD*100:.0f}% for {best} "
                     f"consecutive periods. ")
            if _competing:
                _named = {
                    SHIFT_CODING_TYPE: "the coding-type mix",
                    SHIFT_PROGRAM: "the program mix",
                    SHIFT_PAGE_COMPLEXITY: "pages per chart",
                }
                _txt = ", ".join(_named[s] for s in _competing)
                reason = (
                    _lead + f"Over the same window {_txt} also moved "
                    f"materially, so the shortfall may be a composition or "
                    f"operational effect rather than a mis-set target. "
                    f"Investigate the shift before questioning the target.")
            else:
                reason = (
                    _lead + "No coding-type, program or page-complexity "
                    "shift was measured over the comparison windows. Either "
                    "the target is set too high or performance is genuinely "
                    "behind — review before changing anything.")
        else:
            status, reason = CALIB_RETAIN, "Within the approved variance band."

        if status == CALIB_RETAIN and best == 0:
            continue   # keep the queue to genuine candidates

        # ---- W-37 B2: structured evidence ledger -------------------------
        # Each entry is a fact about THIS row. The ✓/✗ string is rendered
        # from these booleans, so the two can never disagree. For the three
        # shift entries ✓ means "a competing explanation WAS detected" — i.e.
        # ✓ there weakens the goal-calibration reading rather than
        # strengthening it. That asymmetry is documented in
        # SEMANTIC_CONTRACTS.md and must stay documented.
        ev_sustained = bool(best >= CALIB_MIN_PERSISTENT_PERIODS)
        ev_minutes = bool(a["m30"] >= CALIB_MIN_MINUTES_MID)
        ev_goal_cov = bool(goal_cov >= CALIB_MIN_GOAL_COVERAGE)
        ev_base_cov = bool(base_cov >= CALIB_MIN_BASELINE_COVERAGE)
        ev_ct = ct_detected is True
        ev_pg = pg_detected is True
        ev_pc = pc_detected is True
        evidence_summary = " ".join([
            f"{'✓' if ev_sustained else '✗'} sustained variance",
            f"| {'✓' if ev_minutes else '✗'} sufficient productive minutes",
            f"| {'✓' if ev_goal_cov else '✗'} sufficient goal coverage",
            f"| {'✓' if ev_base_cov else '✗'} sufficient baseline coverage",
            f"| {'✓' if ev_ct else '✗'} coding-type shift detected",
            f"| {'✓' if ev_pg else '✗'} program shift detected",
            f"| {'✓' if ev_pc else '✗'} page-complexity shift detected",
            f"| DQ {dq_flag or 'clear'}",
        ])

        # ---- W-37 B3: deterministic reason codes -------------------------
        codes = set()
        if dq_flag:
            codes.add(RV09)
        if ev_sustained and v30 is not None:
            if v30 > CALIB_VARIANCE_THRESHOLD:
                codes.add(RV01)
            elif v30 < -CALIB_VARIANCE_THRESHOLD:
                codes.add(RV02)
        if not ev_goal_cov:
            codes.add(RV03)
        if not ev_base_cov:
            codes.add(RV04)
        if population_state == POP_MULTI_TYPE:
            codes.add(RV05)
        if ev_ct:
            codes.add(RV06)
        if ev_pg:
            codes.add(RV07)
        if ev_pc:
            codes.add(RV08)
        if best < CALIB_MIN_PERSISTENT_PERIODS:
            codes.add(RV10)
        reason_codes = sorted(codes)

        # ---- W-37 B2: confidence (deterministic ladder, never arbitrary) --
        _basis: list[str] = []
        if status == CALIB_BLOCKED:
            confidence, conf_score = CONF_BLOCKED, 0
            _basis.append("blocked: data-quality defect or unresolvable goal "
                          "must be corrected before calibration is meaningful")
        elif status == CALIB_INSUFFICIENT:
            confidence, conf_score = CONF_LOW, 0
            _basis.append("evidence floor not met")
        elif ev_ct or ev_pg or ev_pc:
            confidence, conf_score = CONF_LOW, 0
            _basis.append("a competing explanation was measured, so the "
                          "variance may not be a goal-calibration question")
        else:
            conf_score = 0
            if best >= CALIB_MIN_PERSISTENT_PERIODS + 1:
                conf_score += 2; _basis.append(f"persistence {best} periods (+2)")
            elif best >= CALIB_MIN_PERSISTENT_PERIODS:
                conf_score += 1; _basis.append(f"persistence {best} periods (+1)")
            if a["m30"] >= 4 * CALIB_MIN_MINUTES_MID:
                conf_score += 2; _basis.append("exposure ≥4× floor (+2)")
            elif a["m30"] >= 2 * CALIB_MIN_MINUTES_MID:
                conf_score += 1; _basis.append("exposure ≥2× floor (+1)")
            if ev_base_cov:
                conf_score += 1; _basis.append("baseline coverage met (+1)")
            if shift_state != SHIFT_INSUFFICIENT:
                conf_score += 1; _basis.append("shift evaluation observable (+1)")
            _outside = [v for v in (v7, v30, v60)
                        if v is not None and abs(v) > CALIB_VARIANCE_THRESHOLD]
            if (len(_outside) == 3
                    and len({v > 0 for v in _outside}) == 1):
                conf_score += 2; _basis.append("7BD/30BD/60D agree (+2)")
            elif (v30 is not None and v60 is not None
                  and abs(v60) > CALIB_VARIANCE_THRESHOLD
                  and (v30 > 0) == (v60 > 0)):
                conf_score += 1; _basis.append("30BD/60D agree (+1)")
            confidence = (CONF_HIGH if conf_score >= CONF_HIGH_MIN_SCORE else
                          CONF_MEDIUM if conf_score >= CONF_MEDIUM_MIN_SCORE
                          else CONF_LOW)
        confidence_basis = "; ".join(_basis) if _basis else "no positive factors"

        out.append({
            "Client": client, "Source": source, "Segment": segment,
            "Review_Case": review_case, "Coding_Type": coding_type,
            "Project_Year": ",".join(sorted(y for y in a["years"] if y)),
            "Resolved_Goal": "" if goal is None else round(goal, 4),
            "Actual_CPH_7BD": "" if a7 is None else round(a7, 4),
            "Actual_CPH_30BD": "" if a30 is None else round(a30, 4),
            "Actual_CPH_60D": "" if a60 is None else round(a60, 4),
            "Variance_7BD_vs_Goal": "" if v7 is None else round(v7, 4),
            "Variance_30BD_vs_Goal": "" if v30 is None else round(v30, 4),
            "Variance_60D_vs_Goal": "" if v60 is None else round(v60, 4),
            "Productive_Minutes_30BD": round(a["m30"], 1),
            "Productive_Minutes_60D": round(a["m60"], 1),
            "Goal_Coverage_Pct": round(goal_cov, 4),
            "Baseline_Coverage_Pct": round(base_cov, 4),
            "Consecutive_Periods_Outside_Threshold": best,
            "Mix_Change_Flag": mix_flag, "Data_Quality_Flag": dq_flag,
            "Calibration_Status": status, "Calibration_Reason": reason,
            "Recommended_Review": (
                "No action" if status == CALIB_RETAIN else
                "Resolve the data issue first" if status == CALIB_BLOCKED else
                "Gather more evidence" if status == CALIB_INSUFFICIENT else
                "Review recommended"),
            "Reconcile_Filter": (
                f"Client_Raw={client};Source={source};Segment={segment};"
                f"Review_Case={review_case};Coding_Type={coding_type}"),
            # Rule provenance: the thresholds THIS row was judged against.
            "Calibration_Rule_Version": CALIBRATION_RULE_VERSION,
            "Applied_Variance_Threshold": CALIB_VARIANCE_THRESHOLD,
            "Applied_Persistence_Threshold": CALIB_MIN_PERSISTENT_PERIODS,
            "Applied_Minutes_Threshold": CALIB_MIN_MINUTES_MID,
            "Applied_Goal_Coverage_Threshold": CALIB_MIN_GOAL_COVERAGE,
            "Applied_Baseline_Coverage_Threshold": CALIB_MIN_BASELINE_COVERAGE,
            "Evaluation_As_Of_Date": end_iso,
            # --- W-37 B1: composition FACT vs observed temporal SHIFT ---
            "Population_State": population_state,
            "Explanatory_Shift_State": shift_state,
            # Distances are blank (not 0) when the comparison was not
            # observable — a blank means "not measured", never "no movement".
            "Coding_Type_Shift_Distance": ("" if ct_dist is None
                                           else round(ct_dist, 4)),
            "Program_Shift_Distance": ("" if pg_dist is None
                                       else round(pg_dist, 4)),
            "Page_Complexity_Shift_Pct": ("" if pc_rel is None
                                          else round(pc_rel, 4)),
            "Shift_Evidence_Window_Recent": f"{w30}..{end_iso}",
            "Shift_Evidence_Window_Prior": f"{w60}..{w30}",
            "Shift_Minutes_Recent": round(_m_recent, 1),
            "Shift_Minutes_Prior": round(_m_prior, 1),
            # --- W-37 B2: evidence ledger + confidence ---
            "EV_Sustained_Variance": "Y" if ev_sustained else "N",
            "EV_Sufficient_Productive_Minutes": "Y" if ev_minutes else "N",
            "EV_Sufficient_Goal_Coverage": "Y" if ev_goal_cov else "N",
            "EV_Sufficient_Baseline_Coverage": "Y" if ev_base_cov else "N",
            "EV_Coding_Type_Shift": "Y" if ev_ct else "N",
            "EV_Program_Shift": "Y" if ev_pg else "N",
            "EV_Page_Complexity_Shift": "Y" if ev_pc else "N",
            "Evidence_Summary": evidence_summary,
            "Confidence": confidence,
            "Confidence_Score": f"{conf_score}/{CONF_MAX_SCORE}",
            "Confidence_Basis": confidence_basis,
            # --- W-37 B3: reason codes ---
            "Reason_Codes": ";".join(reason_codes),
            "Reason_Code_Text": "; ".join(REASON_CODE_TEXT[c]
                                          for c in reason_codes),
            "Applied_Mix_Shift_Threshold": CALIB_MIX_SHIFT_TVD,
            "Applied_Page_Shift_Threshold": CALIB_PAGE_SHIFT_REL,
            "Applied_Shift_Phase_Minutes_Threshold":
                CALIB_SHIFT_MIN_MINUTES_PER_PHASE,
        })

    _ORDER = {CALIB_LOW: 0, CALIB_HIGH: 1, CALIB_UNDERPERF: 2,
              CALIB_INSUFFICIENT: 3, CALIB_BLOCKED: 4, CALIB_RETAIN: 5}
    out.sort(key=lambda r: (_ORDER.get(r["Calibration_Status"], 9),
                            -float(r["Productive_Minutes_30BD"] or 0),
                            r["Client"], r["Source"]))
    return out


# ===========================================================================
# WRITERS + SUMMARY
# ===========================================================================
def write_data_issues(path: Path, rows: list[dict]) -> int:
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=DATA_ISSUE_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in DATA_ISSUE_FIELDS})
    return len(rows)


def write_calibration_review(path: Path, rows: list[dict]) -> int:
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CALIBRATION_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in CALIBRATION_FIELDS})
    return len(rows)


def summarize(issues: list[dict], calibration: list[dict]) -> dict:
    def _n(t):
        return sum(1 for r in issues if r["Issue_Type"] == t)
    # Exposure is reported BOTH ways and they are not interchangeable.
    # A grain can raise several issue types (e.g. BROAD_FALLBACK and
    # MISSING_BASELINE); summing issue rows counts that operational exposure
    # more than once. Unique totals deduplicate on the operational grain.
    _EXPOSURE_TYPES = (ISSUE_MISSING_GOAL, ISSUE_MISSING_BASELINE,
                       ISSUE_BROAD_FALLBACK, ISSUE_UNKNOWN_DIMENSION,
                       ISSUE_MAPPING_MISMATCH)
    _exposure_rows = [r for r in issues if r["Issue_Type"] in _EXPOSURE_TYPES]
    issue_weighted_min = sum(float(r.get("Productive_Minutes") or 0)
                             for r in _exposure_rows)
    issue_weighted_charts = sum(float(r.get("Actual_Charts") or 0)
                                for r in _exposure_rows)
    _by_grain: dict[tuple, tuple] = {}
    for r in _exposure_rows:
        g = (r["Client_Raw"], r["Source"], r["Segment"],
             r["Review_Case"], r["Coding_Type"])
        _by_grain[g] = (float(r.get("Productive_Minutes") or 0),
                        float(r.get("Actual_Charts") or 0))
    unique_min = sum(v[0] for v in _by_grain.values())
    unique_charts = sum(v[1] for v in _by_grain.values())
    material = unique_min
    return {
        "missingGoals": _n(ISSUE_MISSING_GOAL),
        "missingBaselines": _n(ISSUE_MISSING_BASELINE),
        "broadFallbacks": _n(ISSUE_BROAD_FALLBACK),
        "mappingIssues": _n(ISSUE_MAPPING_MISMATCH) + _n(ISSUE_UNKNOWN_DIMENSION),
        "conflictingGoals": _n(ISSUE_CONFLICTING_GOALS),
        "calibrationReviews": sum(
            1 for r in calibration
            if r["Calibration_Status"] in (CALIB_LOW, CALIB_HIGH, CALIB_UNDERPERF)),
        "materialProductiveMinutes": material,     # == unique (back-compat)
        "uniqueProductiveMinutesAffected": unique_min,
        "uniqueChartsAffected": unique_charts,
        "issueWeightedProductiveMinutes": issue_weighted_min,
        "issueWeightedCharts": issue_weighted_charts,
        "uniqueGrainsAffected": len(_by_grain),
        # Calibration exposure is EXCLUDED from the figures above: calibration
        # is advisory commentary on grains whose data is fine, not defect
        # exposure. Reported separately so the two are never added together.
        "calibrationReviewGrains": sum(
            1 for r in calibration
            if r["Calibration_Status"] in (CALIB_LOW, CALIB_HIGH, CALIB_UNDERPERF)),
        "calibrationProductiveMinutes30BD": sum(
            float(r.get("Productive_Minutes_30BD") or 0) for r in calibration
            if r["Calibration_Status"] in (CALIB_LOW, CALIB_HIGH, CALIB_UNDERPERF)),
        "byPriority": {p: sum(1 for r in issues if r["Priority"] == p)
                       for p in ("P0", "P1", "P2", "P3")},
        "totalIssues": len(issues),
    }


REMEDIATION_CSS = """
.gm-panel { background: #FAF8F2; border-left: 4px solid #8A6D3B; padding: 10px 14px;
  margin: 12px 0; font-size: 12px; color: #4B4D4F; }
.gm-panel strong { color: #002677; }
.gm-nums { display: flex; gap: 18px; flex-wrap: wrap; margin-top: 6px; }
.gm-num { font-family: ui-monospace,'SF Mono',Menlo,Consolas,monospace; }
"""


def render_summary_panel(summary: dict) -> str:
    """Compact OPERATOR-only panel. Deliberately not an executive alarm:
    calibration entries are 'review recommended', never 'goal incorrect'."""
    if not summary or not summary.get("totalIssues"):
        return ""
    return f'''
    <div class="gm-panel">
      <strong>CPH Goal Maintenance</strong> — operator queue, not an executive signal.
      <div class="gm-nums">
        <span class="gm-num">Production with no resolvable goal at any permitted reporting level (L0–L5): {summary["missingGoals"]}</span>
        <span class="gm-num">Missing baselines: {summary["missingBaselines"]}</span>
        <span class="gm-num">Broad fallbacks: {summary["broadFallbacks"]}</span>
        <span class="gm-num">Calibration reviews: {summary["calibrationReviews"]}</span>
        <span class="gm-num">Material productive minutes affected:
          {summary["materialProductiveMinutes"]:,.0f}</span>
      </div>
      <div style="margin-top:6px;color:#63666A;">
        Detail: <code>cph_goal_data_issues.csv</code> (backend defects, P0-P3) ·
        <code>cph_goal_calibration_review.csv</code> (advisory — review
        recommended, never a confirmed target defect) ·
        <code>goal_match_report.csv</code> (row-level evidence).
      </div>
    </div>'''
