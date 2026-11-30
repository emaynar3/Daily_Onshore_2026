"""Executive Summary tab — Phase 5 (Ask 7 LOCKED).

The first tab in the dashboard. Built for ~30-second exec scan time. Pulls
signals from all other tabs (Onshore Monthly · QA Production · Client
Pulse · Key Accounts) into four sections:

  1. Headline Band            — Month/Quarter/Forecast badges + narrative
  2. Operational Expected Bridge — Monthly + QTD two-layer model (Option C,
                                VH 2026-07-05): goal frame (plan-at-pace /
                                operational expected / actual) + operational
                                waterfall (Productive Hours vs staffing proxy →
                                Density/Complexity → CPH Performance →
                                Residual); contract in
                                _waterfall_design_lock_test.py. Legacy
                                compute_waterfall RETIRED v1.4 Loop C (D-31).
  3. Cross-Tab Insights       — 14 O30 rules, three modes (Hide/Inform/Flag)
  4. Action Items             — 7 O31 templates, top-3 by priority
  + Confidence caveat banner  — 5 O32 triggers + season-age 6th (Phase 5)

The module consumes the dashboard-data dicts already built by Phases 1-4
(Onshore Monthly + QA + Pulse) plus the raw mapped actuals for the
waterfall recompute. No new file loaders — all source data flows in via
`build_exec_summary_dashboard_data(...)`.

Three pre-loaded design constraints from Phase 4 real-data observations:
  1. Headline narrative respects season age (< 20% elapsed → directional
     phrasing, not declarative "X clients in crisis"). Insights #3 / #4
     prefix with "(early-season)" while the season-age caveat is firing.
     A 6th O32 caveat fires below 20% complete.
  2. "No flags today" renders gracefully — Action Items emits an
     informational placeholder when fewer than 3 templates trigger.
     Insight rules distinguish `triggered` / `not_triggered` /
     `cannot_evaluate`; the third surfaces as a sidebar data-quality note.
  3. Waterfall narrative + interpretive label stay factually neutral. No
     period-over-period framing, no "performance declined" copy. The
     CPH residual absorbs the post-3.3 goal-blend widening; the
     interpretive label uses scope §405 phrasing only.

Public APIs:
  build_exec_summary_dashboard_data(...) → dict
  render_exec_summary_tab_html(data)     → str
  EXEC_SUMMARY_CSS, EXEC_SUMMARY_TAB_BUTTON
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import client_pulse
import cph_goals
import execution_clock

try:
    from openpyxl import load_workbook
except ImportError:
    load_workbook = None  # mock-data detection downgrades to OFF when missing


# ============================================================================
# CONSTANTS
# ============================================================================

CAPACITY_HOURS_PER_DAY = 6.5  # parity with qa_production / client_pulse

# Season-age volatility threshold (Phase 5 design constraint #1).
SEASON_AGE_EARLY_THRESHOLD = 0.20

# Insight rule modes.
INSIGHT_MODE_HIDE = "hide"
INSIGHT_MODE_INFORM = "inform"
INSIGHT_MODE_FLAG = "flag"

# Three trigger states (Phase 5 design constraint #2).
INSIGHT_TRIGGERED = "triggered"
INSIGHT_NOT_TRIGGERED = "not_triggered"
INSIGHT_CANNOT_EVALUATE = "cannot_evaluate"

# Status colors mirror legacy 5-tier (Onshore tab compute_daily_pace uses 4
# tiers; we extend with At Risk for the headline badge per scope §399).
HEADLINE_STATUS_COLOR = {
    "Ahead":     "#0E7A6E",
    "On Track":  "#15A796",
    "Monitor":   "#E4780C",
    "Behind":    "#FF612B",
    "At Risk":   "#7A1F0E",
    "Awaiting":  "#7D7F81",
}

# Action-item priority order (lower = higher priority shown first).
# Anchored by O31 list order; #1 (Behind+Empty=Upstream) is the most
# operationally urgent and wins ties.
ACTION_PRIORITY = {1: 1, 2: 2, 4: 3, 5: 4, 6: 5, 3: 6, 7: 7}

# Forbidden-phrase scan (Phase 5 design constraint #3).
FORBIDDEN_NARRATIVE_PHRASES = (
    "declined", "worsened", "got worse", "deteriorated", "vs prior period",
)


# ============================================================================
# UTILITIES
# ============================================================================

def _working_days_in_range(start: date, end_inclusive: date) -> int:
    """Count Mon-Fri days from start through end_inclusive (parity with
    client_pulse._working_days_in_range)."""
    if end_inclusive < start:
        return 0
    n = 0
    d = start
    while d <= end_inclusive:
        if d.weekday() < 5:
            n += 1
        d += timedelta(days=1)
    return n


def _parse_iso(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _safe_div(num: float, den: float) -> float:
    return num / den if den else 0.0


def _signed_pct(x: float) -> str:
    return f"{'+' if x >= 0 else ''}{x*100:.1f}%"


def _signed_int(x: float) -> str:
    return f"{'+' if x >= 0 else ''}{int(round(x)):,}"


# ============================================================================
# WATERFALL COMPUTATION (Step 20 — scope §623-647 LOCKED)
# ============================================================================

def _filter_rows_for_period(rows: list[dict], period_start: str, period_end: str) -> list[dict]:
    """Slice rows to [period_start, period_end] inclusive on StatusDate (ISO)."""
    return [r for r in rows
            if period_start <= r.get("StatusDate", "") <= period_end]


def _historical_window_bounds(today: date, available_min_date: date | None,
                              fallback_start: date) -> tuple[date, date]:
    """Trailing-90 window ending today; if < 90 days of data available, use
    season-to-date (scope §630 — 'or season-to-date if <90 days available').
    `fallback_start` is the season start (period start) used when fallback
    is required."""
    target_start = today - timedelta(days=90)
    if available_min_date is None:
        return target_start, today
    earliest = max(target_start, available_min_date)
    if (today - earliest).days < 90:
        # season-to-date fallback
        return fallback_start, today
    return earliest, today


# ============================================================================
# RETIRED (v1.4 Loop C, D-31): the legacy Performance-Waterfall path —
# _aggregate_by_coding_type / _blend_goal_cph (the only charts-mix-weighted
# goal blend in the repo) / compute_waterfall (Hours → Mix → Density → CPH
# decomposition with driver %s, D-01) — was dead code with zero callers
# since Option C shipped (v1.3). Deleted, not quarantined (VH decision;
# git history retains it). The visible Executive Summary waterfall is
# compute_two_layer_bridge below; the payload keys under "waterfalls"
# are unchanged. D-01 is fully retired with this deletion.
# ============================================================================


def _format_narrative_volume(plan: float, actual: float) -> tuple[str, float]:
    """Returns (direction_phrase, gap_pct). gap_pct is signed (negative =
    behind plan). direction_phrase is 'behind' / 'above' / 'on'."""
    gap = actual - plan
    gap_pct = (gap / plan) if plan > 0 else 0.0
    if abs(gap_pct) < 0.005:
        return "on", gap_pct
    return ("above" if gap_pct > 0 else "behind"), gap_pct


# ============================================================================
# TWO-LAYER BRIDGE (Option C — VH approved 2026-07-05)
#
# Replaces the Hours → Mix → Density → CPH decomposition (scope §623-647)
# with a goal frame (plan-at-pace / operational expected / actual) plus an
# operational bridge whose effects are computed per coding type and valued
# at goal CPH. The full contract, including every formula and wording rule,
# is locked in Code/_waterfall_design_lock_test.py — change that file first.
# The legacy compute_waterfall path was RETIRED in v1.4 Loop C (D-31) —
# deleted with zero callers; git history retains it.
# ============================================================================

CALC_MODE_FULL_PROXY = "full_operational_expected_bridge_with_staffing_proxy"
CALC_MODE_ACTUAL_HOURS = "actual_hours_execution_bridge"
CALC_MODE_CANNOT_EVALUATE = "cannot_evaluate"

# Weekday implied hours/coder outside this band ⇒ the staffing proxy is not
# believable for the period and the bridge degrades to the actual-hours mode.
STAFFING_PROXY_SANE_BAND = (3.0, 9.0)

STAFFING_PROXY_DISCLOSURE = (
    "Expected productive hours use source-level daily max Unique_Coders × 6.5h "
    "as a staffing proxy. This avoids row-level double counting but is not a "
    "roster-confirmed FTE measure."
)
GAMMA_PROXY_DISCLOSURE = (
    "The small Gamma slice, about 2% of hours, may undercount staffing at this "
    "grain."
)
WEEKEND_CONVENTION_NOTE = (
    "Expected staffing hours accrue on weekdays only (parity with plan-at-pace "
    "working-day pacing); weekend production hours appear in Productive Hours "
    "as a tailwind."
)
# Round-3 finding 1: the note above explains WEEKDAY ACCRUAL by analogy to
# plan-at-pace pacing. With no volume goal there is no plan-at-pace to be in
# parity with, so the same convention is stated on its own terms rather than
# referencing a frame the document is withholding.
WEEKEND_CONVENTION_NOTE_NO_GOAL_FRAME = (
    "Expected staffing hours accrue on weekdays only; weekend production hours "
    "appear in Productive Hours as a tailwind."
)
MIX_EMBEDDED_NOTE = (
    "Expected volume is valued at the period's actual completed coding-type "
    "mix; mix is embedded in the baseline and is not shown as a separate effect."
)

BRIDGE_LABEL_PH = "Productive Hours vs staffing proxy"
BRIDGE_LABEL_DENSITY = "Density / Complexity"
BRIDGE_LABEL_CPH = "CPH Performance"
# O-I hybrid (D-41): production outside the goal-valued scope is carried by its
# OWN named component instead of being priced through the resolved goal blend.
# The label deliberately names a SCOPE, not a performance judgement — this
# population has no goal, so nothing about it can be called variance, loss or
# opportunity.
BRIDGE_LABEL_UNRESOLVED = "Unresolved Scope"
BRIDGE_LABEL_RESIDUAL = "Residual / unexplained"
UNRESOLVED_SCOPE_NOTE = (
    "Unresolved Scope carries production that has no resolvable CPH goal "
    "(unresolved through fallback level L5) plus charts recorded without "
    "productive minutes. It is a scope boundary, not a performance result: no "
    "goal is imputed for this population, so it is never valued at the "
    "resolved goal blend."
)

DENSITY_EXCLUDED_CODING_TYPES = ("1AIER", "3AIER")
DENSITY_EXCLUSION_NOTE = (
    "Density / Complexity excludes 1AIER and 3AIER (structurally different "
    "page economics); excluded types contribute their full gap to CPH "
    "Performance instead."
)

DENSITY_UNSUPPORTED_CAVEAT = (
    "Density / Complexity could not be evaluated for some non-AIER coding types "
    "due to insufficient historical page/hour support; those effects may be "
    "reflected in CPH Performance or Residual."
)
# Materiality gates for the unsupported-density caveat (conservative).
DENSITY_UNSUPPORTED_MINUTES_SHARE = 0.05
DENSITY_UNSUPPORTED_CHARTS_SHARE = 0.05
DENSITY_UNSUPPORTED_SINGLE_TYPE_SHARE = 0.02

BRIDGE_CANNOT_EVALUATE_MESSAGE = (
    "Operational bridge cannot be evaluated because required goal / resolver "
    "inputs are unavailable. Actual production and plan-at-pace may still be "
    "shown, but operational expected volume and bridge effects are suppressed."
)

# Goal-integrity contract: zero L0-L5 goal coverage is its own degrade
# state (distinct constant — BRIDGE_CANNOT_EVALUATE_MESSAGE is DL.0
# verbatim-locked and must not be reworded). No performance alarm may be
# built on a goal comparison with zero coverage.
BRIDGE_NO_GOAL_COVERAGE_MESSAGE = (
    "No CPH goal resolves (L0-L5) for any productive minutes in this period — "
    "goal-based bridge effects are suppressed. Actual production and "
    "plan-at-pace are still shown. This is a target-coverage condition, not "
    "an operational performance signal."
)

# CAP-WP0R-R1 / independent review round 3, finding 1 — the goal FRAME is a
# governed state.
#
# `planAtPace` and `goalGap` were treated as "known facts" and preserved on
# every exit. They are not facts when the goal was never set: plan-at-pace is
# `goal * elapsed_fraction`, so an unsourced goal makes it a fabricated 0 and
# `goalGap = actual - 0 = actual` — which is exactly the reported
# "plan at pace 0 (goal gap +791,408)" leak. Under UNSET_SOURCE the whole goal
# frame is suppressed and the operational layer (actual charts, actual hours,
# operational expected) continues to publish on its own evidence.
def _tracker_goal_is_sourced(goal_state) -> bool:
    """Delegate to the single sanctioned goal-state test in the tracker.

    Imported lazily: `Onshore_Monthly_Tracker` imports this module, so a
    module-level import here would be circular.
    """
    import Onshore_Monthly_Tracker as _t
    return _t.goal_is_sourced(goal_state)


GOAL_FRAME_UNAVAILABLE_MESSAGE = (
    "No goal is set for this period (goalState=UNSET_SOURCE), so plan-at-pace, "
    "goal gap and position-versus-plan are not calculated. Actual production "
    "and operational expectation are unaffected."
)

RESIDUAL_WARN_MOVEMENT_SHARE = 0.25
RESIDUAL_WARN_PLAN_SHARE = 0.10

BRIDGE_CASE_NARRATIVES = {
    "A": "Actual production was below plan. Operational expected volume was also "
         "below plan, meaning the operation was not positioned to meet plan even "
         "if execution matched expected operating conditions.",
    "B": "Expected operating capacity was sufficient to meet plan, but actual "
         "production underperformed operational expectation.",
    "C": "Execution outperformed operational expectation, but expected operating "
         "capacity was not sufficient to meet plan.",
    "D": "Actual production exceeded both plan-at-pace and operational expectation.",
    # D2 is the uncovered corner of the approved A-D grid (above plan, yet
    # below operational expectation) — factual extension, same wording rules.
    "D2": "Actual production exceeded plan-at-pace but fell short of operational "
          "expectation.",
    "E": "Residual / unexplained variance is large, so the bridge should be "
         "treated as directional rather than a complete root-cause decomposition.",
}


def _suppress_goal_frame(bridge: dict) -> dict:
    """Withhold the VOLUME-goal frame from an otherwise complete bridge.

    Round-3 finding 1. Called on every exit when goalState is not SOURCED, so
    there is exactly one place where the goal frame can be suppressed and
    exactly one place a reviewer must read to know what is withheld.

    Suppressed: plan-at-pace, goal gap, position-versus-plan, the case
    narrative and the plan-relative tolerance. Untouched: actual, actual hours,
    operational expected, operational gap, and every operational effect — none
    of those is derived from the volume goal.
    """
    bridge["planAtPace"] = None
    bridge["goalGap"] = None
    bridge["goalSufficiency"] = None
    bridge["case"] = ""
    caveats = list(bridge.get("caveats") or [])
    if GOAL_FRAME_UNAVAILABLE_MESSAGE not in caveats:
        caveats.insert(0, GOAL_FRAME_UNAVAILABLE_MESSAGE)
    bridge["caveats"] = caveats
    return bridge


def _bridge_shell(mode: str, caveat: str, plan: float, elapsed_fraction: float,
                  wd_elapsed: int, working_days_in_period: int,
                  period_label: str, actual_charts: float = 0.0,
                  actual_hours: float = 0.0,
                  goal_coverage: dict | None = None) -> dict:
    """Locked dict shape for the cannot_evaluate path. Known facts (actual
    charts/hours, plan-at-pace, goal gap) are PRESERVED; derived bridge
    values are suppressed as None so they can never render as fake zeros.
    `goal_coverage` (cph_goals.coverage_meta) is a known fact too — passed
    through at the zero-goal-coverage exit, None on the other exits."""
    return {
        "periodLabel": period_label,
        "calculationMode": mode,
        "planAtPace": plan,
        "operationalExpected": None,
        "actual": actual_charts,
        # Round-3 finding 1: no goal frame => no goal gap. Never `actual - 0`.
        "goalGap": (None if plan is None else actual_charts - plan),
        "operationalGap": None,
        "goalSufficiency": None,
        "productiveHoursEffect": None,
        "densityComplexityEffect": None,
        "cphPerformanceEffect": None,
        # D-41: the unresolved component is DERIVED from a resolved-scope
        # bridge that does not exist here, so it is suppressed like every
        # other derived value — never a fake 0 (DL.17).
        "unresolvedScopeEffect": None,
        "residualUnexplained": None,
        "residualWarning": False,
        "case": "",
        "actualHours": actual_hours,
        "expectedProductiveHours": None,
        "scopeLedger": None,
        "dailyStaffingProxyAvg": None,
        "impliedHoursPerCoder": None,
        "goalCphBlend": 0.0,
        "cphGoalMatchCoverage": None,
        "goalCoverage": goal_coverage,
        "fteDenominatorStatus": "cannot_evaluate",
        "densityExclusionNote": DENSITY_EXCLUSION_NOTE,
        "densityUnsupported": {"types": [], "charts": 0.0, "minutes": 0.0,
                               "material": False},
        "caveats": [caveat] if caveat else [],
        "effectShares": {},
        "elapsedFraction": elapsed_fraction,
        "workingDaysElapsed": wd_elapsed,
        "workingDaysInPeriod": working_days_in_period,
        "reconcileDrift": 0.0,
    }


def compute_two_layer_bridge(
    period_actuals: list[dict],
    historical_actuals: list[dict],
    resolver,
    volume_goal: float,
    working_days_in_period: int,
    working_days_elapsed: int | None = None,
    period_label: str = "",
    goal_state: str | None = None,
) -> dict:
    """Two-layer executive bridge (contract: _waterfall_design_lock_test.py).

    Layer 1 (goal frame): plan_at_pace vs operational_expected vs actual.
    Layer 2 (operational bridge, chart equivalents, signed):
      operational_expected + productive_hours + density + cph_performance
      + residual = actual.

    Staffing proxy: Σ_source max(Unique_Coders) per StatusDate, weekdays
    only (Variant B — weekend hours read as Productive Hours tailwind).
    Rows with Chart_Count > 0 and Minutes <= 0 are excluded from all
    per-type aggregation; their charts flow to the residual as
    unattributable volume. working_days_elapsed=None keeps full-period
    plan (parity with the legacy compute_waterfall entry point).
    """
    # ----- elapsed / plan-at-pace (parity with compute_waterfall) -----
    if working_days_elapsed is None or working_days_in_period <= 0:
        elapsed_fraction = 1.0
        wd_elapsed = working_days_in_period
    else:
        wd_elapsed = max(0, min(working_days_elapsed, working_days_in_period))
        elapsed_fraction = (
            wd_elapsed / working_days_in_period if working_days_in_period > 0 else 1.0
        )
    # Round-3 finding 1: the VOLUME-goal frame is produced only when a volume
    # goal was actually sourced. `goal_state=None` preserves the legacy contract
    # for callers that pass no state (the design-lock fixtures supply a real
    # goal); production always passes the state.
    #
    # Scope matters here. `goalState` describes the VOLUME goal in
    # Quarterly_Goals.csv. The operational layer — operational expected, the
    # productive-hours / density / CPH decomposition and the residual — is
    # priced off the CPH GOAL from CY26_CPH_Goals.xlsx, which is a different,
    # sourced target. Suppressing the operational layer as well would discard
    # valid evidence and is NOT what finding 1 asks for, so only
    # plan-at-pace, goal gap, position-versus-plan and the case narrative are
    # withheld. `_suppress_goal_frame` below applies exactly that.
    _frame_sourced = (goal_state is None
                      or _tracker_goal_is_sourced(goal_state))
    plan = volume_goal * elapsed_fraction

    # Known facts — computed before any cannot-evaluate exit so the shell can
    # preserve them (independent review patch 1: no fake zeros for facts we
    # do know).
    actual_charts = sum((r.get("Chart_Count", 0) or 0) for r in (period_actuals or []))
    actual_hours = sum((r.get("Minutes", 0) or 0) for r in (period_actuals or [])) / 60.0

    if resolver is None or not period_actuals:
        reason = ("CPH goal resolver unavailable — bridge cannot be evaluated."
                  if resolver is None else
                  "No production rows in the period — bridge cannot be evaluated.")
        _shell = _bridge_shell(CALC_MODE_CANNOT_EVALUATE, reason, plan,
                               elapsed_fraction, wd_elapsed,
                               working_days_in_period, period_label,
                               actual_charts, actual_hours)
        return _shell if _frame_sourced else _suppress_goal_frame(_shell)

    # ----- row partition: attributable vs unattributable (row-level rule) ---
    attributable = [r for r in period_actuals if (r.get("Minutes", 0) or 0) > 0]

    # ----- goal resolution split (goal-integrity contract) ------------------
    # Resolve once per attributable row. UNRESOLVED rows (no L0-L5 goal)
    # stay in the facts (actual charts/hours) but are excluded from ALL
    # goal-valued aggregation — no per-type 0.0 goal is ever invented,
    # mirroring the existing unattributable-rows convention, and coverage
    # below discloses the split.
    #
    # SCOPE (O-I, stated precisely — the earlier "their volume flows to
    # Residual" shorthand was incomplete): excluding a row from the BLEND
    # does not exclude it from the BRIDGE. `actual_charts`, `actual_hours`
    # and the staffing proxy are FULL-population; only the blend and the
    # per-type effects are RESOLVED-population. The exact consequence is
    #
    #   residual = off_scope_charts − off_scope_hours × blend_resolved
    #
    # so unresolved exposure both (a) moves the named effects, because its
    # hours are priced at the resolved blend, and (b) reaches Residual net
    # of that valuation rather than gross. Zero production impact while
    # coverage is 100% (unresolvedPct = 0.0 on live data). This mixing is
    # the open architecture decision O-I — see DECISIONS.md and
    # SEMANTIC_CONTRACTS.md "Executive Bridge".
    resolved_rows: list[tuple[dict, float, int]] = []   # (row, goal, level)
    direct_min = partial_min = unresolved_min = 0.0
    worst_resolved: int | None = None
    for r in attributable:
        m = r.get("Minutes", 0) or 0
        cph_g, _base, lvl = resolver.lookup(
            r.get("Client", ""), r.get("Source", ""), r.get("Segment", ""),
            r.get("Review_Case", ""), r.get("Coding_Type", "") or "",
        )
        if lvl is None:
            unresolved_min += m
            continue
        resolved_rows.append((r, cph_g, lvl))
        if lvl == 0:
            direct_min += m
        else:
            partial_min += m
        if worst_resolved is None or lvl > worst_resolved:
            worst_resolved = lvl
    goal_coverage = cph_goals.coverage_meta(direct_min, partial_min,
                                            unresolved_min, worst_resolved)

    # ----- per-type aggregation (goal-resolved rows only for the period) ----
    def _agg_types(rows) -> dict:
        agg: dict[str, dict] = defaultdict(lambda: {
            "charts": 0.0, "minutes": 0.0, "pages": 0.0, "goal_min_x_cph": 0.0,
        })
        for item in rows:
            r, goal = (item[0], item[1]) if isinstance(item, tuple) else (item, None)
            m = r.get("Minutes", 0) or 0
            if m <= 0:
                continue
            ct = r.get("Coding_Type", "") or ""
            b = agg[ct]
            cc = r.get("Chart_Count", 0) or 0
            b["charts"] += cc
            b["minutes"] += m
            b["pages"] += cc * (r.get("Avg-Pages", 0) or 0)
            if goal is not None:
                b["goal_min_x_cph"] += m * goal
        return dict(agg)

    period_agg = _agg_types(resolved_rows)
    # POPULATION SYMMETRY (goal-integrity contract): the density/complexity
    # term compares this period's pages-per-chart against HISTORY's, and the
    # resulting incremental hours feed both densityComplexityEffect and
    # cphPerformanceEffect (with opposite signs). The period side is
    # goal-resolved rows only, so history must be filtered through the SAME
    # resolver — otherwise cur_ppc (resolved population) is compared against
    # hist_ppc (full population) and a pages-per-chart difference that is
    # purely a population artifact is booked as a real complexity movement.
    # Both sides are now "rows with a resolvable L0-L5 goal", which is also
    # the exact population every goal-valued effect is computed over.
    _hist_resolved = []
    for _hr in (historical_actuals or []):
        if (_hr.get("Minutes", 0) or 0) <= 0:
            continue
        _hg, _hb, _hlvl = resolver.lookup(
            _hr.get("Client", ""), _hr.get("Source", ""), _hr.get("Segment", ""),
            _hr.get("Review_Case", ""), _hr.get("Coding_Type", "") or "",
        )
        if _hlvl is None:
            continue
        _hist_resolved.append(_hr)
    hist_agg = _agg_types(_hist_resolved)

    tot_min = direct_min + partial_min + unresolved_min
    # cphGoalMatchCoverage keeps its historical meaning: DIRECT (L0) share
    # of all attributable minutes (DL.15 caveat basis).
    coverage = (direct_min / tot_min) if tot_min > 0 else None

    if goal_coverage["resolvedProductiveMinutes"] <= 0:
        # Zero L0-L5 goal coverage — facts-preserving shell; never an alarm.
        return _bridge_shell(
            CALC_MODE_CANNOT_EVALUATE,
            BRIDGE_NO_GOAL_COVERAGE_MESSAGE,
            plan, elapsed_fraction, wd_elapsed, working_days_in_period,
            period_label, actual_charts, actual_hours,
            goal_coverage=goal_coverage)

    # goal_cph_by_type is a RESOLVED-exposure blend per type (period_agg
    # contains only goal-resolved rows, so minutes == resolved minutes).
    goal_cph_by_type = {
        ct: (b["goal_min_x_cph"] / b["minutes"])
        for ct, b in period_agg.items() if b["minutes"] > 0
    }
    # RESOLVED-scope hours: the population every goal-valued term below is
    # computed over. Named `resolved_hours` (D-41) — the old name
    # `attributable_hours` implied the full attributable population and was
    # part of how the O-I scope mixing stayed invisible.
    resolved_hours = sum(b["minutes"] for b in period_agg.values()) / 60.0
    resolved_charts = sum(b["charts"] for b in period_agg.values())
    expected_at_actual_hours = sum(
        (b["minutes"] / 60.0) * goal_cph_by_type.get(ct, 0.0)
        for ct, b in period_agg.items()
    )
    blend = (expected_at_actual_hours / resolved_hours
             if resolved_hours > 0 else 0.0)

    if blend <= 0:
        return _bridge_shell(
            CALC_MODE_CANNOT_EVALUATE,
            "No usable CPH goal blend for the period — bridge cannot be evaluated.",
            plan, elapsed_fraction, wd_elapsed, working_days_in_period,
            period_label, actual_charts, actual_hours,
            goal_coverage=goal_coverage)

    # ----- staffing proxy: Σ_source max(Unique_Coders) per weekday ----------
    # D-41 (O-I hybrid): the proxy is now measured over the RESOLVED rows —
    # the same population as the blend and every per-type effect. Scoping the
    # proxy (rather than apportioning a full-population proxy by hours share)
    # is what makes the resolved effects INVARIANT to unresolved exposure: add
    # or remove unresolved rows and `expected_hours` does not move, so
    # Productive Hours cannot swing for a reason that has nothing to do with
    # the goal-measured population. Apportioning would have failed that test —
    # it makes the resolved share, and therefore PH, a function of how much
    # unresolved work happens to exist.
    #
    # At 100% goal coverage `resolved_rows` == the attributable population and
    # this is bit-for-bit the pre-D-41 proxy. Rows excluded from the proxy are
    # exactly the rows excluded from every other goal-valued term: unresolved
    # rows, and rows with no productive minutes (which cannot evidence
    # staffing hours anyway).
    #
    # The FULL-population proxy is still computed and published in the scope
    # ledger, so the narrowing is auditable and never silent.
    def _staffing_proxy(rows) -> tuple:
        dsm: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        wh = 0.0
        for _r in rows:
            _d = _parse_iso(_r.get("StatusDate"))
            if _d is None or _d.weekday() >= 5:
                continue
            _src = (_r.get("Source") or "").strip()
            _uc = int(_r.get("Unique_Coders", 0) or 0)
            if _uc > dsm[_r["StatusDate"]][_src]:
                dsm[_r["StatusDate"]][_src] = _uc
            wh += (_r.get("Minutes", 0) or 0) / 60.0
        _coder_days = sum(sum(per_src.values()) for per_src in dsm.values())
        return dsm, wh, _coder_days

    day_source_max, weekday_hours, weekday_proxy_coder_days = _staffing_proxy(
        [_item[0] for _item in resolved_rows])
    _, _full_weekday_hours, full_proxy_coder_days = _staffing_proxy(period_actuals)

    n_weekdays = len(day_source_max)
    implied = (weekday_hours / weekday_proxy_coder_days
               if weekday_proxy_coder_days > 0 else None)

    band_lo, band_hi = STAFFING_PROXY_SANE_BAND
    proxy_sane = implied is not None and band_lo <= implied <= band_hi

    # Share of the FULL-population coder-day proxy that the resolved
    # population represents — published for auditability only; it is
    # deliberately NOT used to scale any effect (see the proxy note above).
    resolved_proxy_share = (weekday_proxy_coder_days / full_proxy_coder_days
                            if full_proxy_coder_days > 0 else None)

    caveats: list[str] = []
    if proxy_sane:
        mode = CALC_MODE_FULL_PROXY
        # RESOLVED-scope expected hours: the proxy is already resolved-scoped
        # above, so this needs no apportionment.
        expected_hours = weekday_proxy_coder_days * CAPACITY_HOURS_PER_DAY
        expected_hours_resolved = expected_hours
        # RESOLVED-scope Productive Hours: resolved hours worked vs the
        # resolved population's own proxy-expected hours. Unresolved hours are
        # never priced through the resolved blend — that implicit valuation
        # was the O-I defect — and unresolved rows do not enter the proxy, so
        # this effect cannot move when unresolved exposure changes.
        productive_hours_effect = (resolved_hours - expected_hours_resolved) * blend
        fte_status = "staffing_proxy_not_roster_confirmed"
        caveats.extend([STAFFING_PROXY_DISCLOSURE, GAMMA_PROXY_DISCLOSURE,
                        WEEKEND_CONVENTION_NOTE if _frame_sourced
                        else WEEKEND_CONVENTION_NOTE_NO_GOAL_FRAME])
    else:
        mode = CALC_MODE_ACTUAL_HOURS
        expected_hours = None
        expected_hours_resolved = None
        productive_hours_effect = 0.0
        fte_status = "degraded_implied_hours_out_of_band"
        if implied is None:
            _imp_txt = "no weekday staffing signal"
        else:
            _imp_txt = f"implied {implied:.1f} h/coder outside {band_lo:.1f}-{band_hi:.1f}"
        caveats.append(
            f"Productive Hours cannot be evaluated because the staffing proxy "
            f"failed its plausibility check ({_imp_txt}). This bridge evaluates "
            f"execution at observed coding hours, not staffing sufficiency."
        )
    caveats.append(MIX_EMBEDDED_NOTE)

    # ----- operational expected volume (RESOLVED scope, D-41) ----------------
    # Both the hours and the rate are now resolved-population, so
    # `operationalExpected` answers a single well-posed question: how many
    # charts should the GOAL-MEASURED population have produced at its own goal
    # rate. In degraded mode the proxy is unavailable, so resolved hours
    # worked stand in — and Productive Hours is suppressed to 0 accordingly.
    opex_hours = (expected_hours_resolved if mode == CALC_MODE_FULL_PROXY
                  else resolved_hours)
    operational_expected = opex_hours * blend

    # ----- density / complexity (per type, AIER excluded, goal-CPH valued) --
    # Non-AIER types without valid historical page/hour support are skipped
    # AND tracked: their complexity variance flows into CPH Performance or
    # Residual, which must be disclosed when material (independent review
    # patch 3).
    density_effect = 0.0
    incr_hours_by_type: dict[str, float] = {}
    density_skipped: list[tuple[str, float, float]] = []  # (type, charts, minutes)
    for ct in sorted(period_agg):
        b = period_agg[ct]
        if ct in DENSITY_EXCLUDED_CODING_TYPES:
            continue
        h = hist_agg.get(ct)
        hist_pph = (h["pages"] / (h["minutes"] / 60.0)
                    if h and h["minutes"] > 0 else 0.0)
        if (not h or h["charts"] <= 0 or h["minutes"] <= 0 or h["pages"] <= 0
                or b["charts"] <= 0 or hist_pph <= 0):
            density_skipped.append((ct, b["charts"], b["minutes"]))
            continue
        hist_ppc = h["pages"] / h["charts"]
        cur_ppc = b["pages"] / b["charts"]
        incr_hours = (cur_ppc - hist_ppc) * b["charts"] / hist_pph
        incr_hours_by_type[ct] = incr_hours
        density_effect += -incr_hours * goal_cph_by_type.get(ct, 0.0)

    attr_charts = sum(b["charts"] for b in period_agg.values())
    attr_minutes = sum(b["minutes"] for b in period_agg.values())
    skipped_charts = sum(c for _ct, c, _m in density_skipped)
    skipped_minutes = sum(m for _ct, _c, m in density_skipped)
    density_unsupported_material = bool(density_skipped) and bool(
        (attr_minutes > 0
         and skipped_minutes > DENSITY_UNSUPPORTED_MINUTES_SHARE * attr_minutes)
        or (attr_charts > 0
            and skipped_charts > DENSITY_UNSUPPORTED_CHARTS_SHARE * attr_charts)
        or any(attr_charts > 0
               and c > DENSITY_UNSUPPORTED_SINGLE_TYPE_SHARE * attr_charts
               for _ct, c, _m in density_skipped)
    )
    if density_unsupported_material:
        caveats.append(DENSITY_UNSUPPORTED_CAVEAT)

    # ----- CPH performance (own formula — never a balancing plug) -----------
    cph_effect = 0.0
    for ct, b in period_agg.items():
        hours_t = b["minutes"] / 60.0
        if hours_t <= 0:
            continue
        incr = incr_hours_by_type.get(ct, 0.0)
        cph_effect += b["charts"] - (hours_t - incr) * goal_cph_by_type.get(ct, 0.0)

    # ----- unresolved scope component (D-41, O-I hybrid) ---------------------
    # THE ALGEBRA. Every resolved-scope term above sums, exactly, to resolved
    # charts:
    #
    #   operational_expected + productive_hours_effect
    #     = expected_hours_resolved × blend
    #       + (resolved_hours − expected_hours_resolved) × blend
    #     = resolved_hours × blend
    #
    #   density_effect + cph_effect
    #     = Σ_t[charts_t − (hours_t − incr_t)·goal_t] + Σ_t[−incr_t·goal_t]
    #     = resolved_charts − Σ_t hours_t·goal_t
    #     = resolved_charts − resolved_hours × blend
    #
    #   ⇒ Σ(resolved-scope effects) = resolved_charts     (identically)
    #
    # So the ONLY quantity still needed to reach full-population actual is the
    # production that sits outside the goal-valued scope:
    #
    #   unresolved_scope_effect = actual_charts − resolved_charts
    #                           = unresolved charts + unattributable charts
    #
    # This is DERIVED, never imputed: it is a count of real charts, carried at
    # face value. No goal is invented for this population and its hours are
    # never multiplied by the resolved blend — which is exactly the O-I defect
    # this replaces. Before D-41 these charts reached the bridge only through
    # `residual = off_charts − off_hours × blend`, i.e. NET of an implicit
    # valuation the population never had a target for.
    unresolved_scope_effect = actual_charts - resolved_charts
    unresolved_hours = max(0.0, actual_hours - resolved_hours)

    # ----- residual (first-class, signed) + warning gate ---------------------
    # Residual is now a GENUINE unexplained-reconciliation term: with all
    # resolved-scope effects and the explicit unresolved component applied it
    # is 0 by construction, so any material non-zero value means an invariant
    # broke (a new term, a double count, arithmetic drift) — which is a far
    # stronger signal than the pre-D-41 behaviour, where a non-zero residual
    # merely meant the populations disagreed.
    residual = actual_charts - (operational_expected + productive_hours_effect
                                + density_effect + cph_effect
                                + unresolved_scope_effect)
    movement = (abs(productive_hours_effect) + abs(density_effect)
                + abs(cph_effect) + abs(unresolved_scope_effect)
                + abs(residual))
    residual_warning = bool(
        (movement > 0 and abs(residual) > RESIDUAL_WARN_MOVEMENT_SHARE * movement)
        or (plan > 0 and abs(residual) > RESIDUAL_WARN_PLAN_SHARE * plan)
    )

    if coverage is not None and coverage < 0.5:
        caveats.append(
            f"CPH goal coverage: {coverage * 100:.0f}% of period coding minutes "
            f"matched a direct goal — variance attribution is directional."
        )
    if goal_coverage["hasUnresolved"]:
        # Goal-integrity contract: qualified comparison at partial coverage.
        _rp = goal_coverage["resolvedPct"] * 100
        # D-41 (O-I hybrid). The W-37 disclosure described the OLD mixed-scope
        # behaviour ("its hours are still valued at the resolved-scope blend…
        # Residual carries its charts net of that valuation"). That behaviour
        # no longer exists: unresolved exposure now has its own named
        # component and is never priced through the resolved blend. The
        # disclosure states the architecture that is actually running.
        caveats.append(
            f"Operational Expected, Productive Hours, Density / Complexity and "
            f"CPH Performance are measured ONLY over the {_rp:.1f}% of "
            f"productive minutes with a resolvable CPH goal. The remaining "
            f"{100 - _rp:.1f}% has no resolvable target (unresolved through "
            f"fallback level L5); its production is carried at face value in "
            f"{BRIDGE_LABEL_UNRESOLVED} and no goal is imputed for it, so it "
            f"neither moves the named effects nor sits in Residual."
        )
        caveats.append(UNRESOLVED_SCOPE_NOTE)

    # ----- goal frame + case ------------------------------------------------
    goal_gap = actual_charts - plan
    operational_gap = actual_charts - operational_expected
    goal_sufficiency = operational_expected - plan
    tol = 0.005 * plan if plan > 0 else 0.0
    if actual_charts >= plan and actual_charts >= operational_expected:
        case = "D"
    elif actual_charts >= plan:
        case = "D2"
    elif operational_expected >= plan - tol:
        case = "B"
    elif actual_charts > operational_expected:
        case = "C"
    else:
        case = "A"

    effects = [
        (BRIDGE_LABEL_PH, productive_hours_effect),
        (BRIDGE_LABEL_DENSITY, density_effect),
        (BRIDGE_LABEL_CPH, cph_effect),
        (BRIDGE_LABEL_UNRESOLVED, unresolved_scope_effect),
        (BRIDGE_LABEL_RESIDUAL, residual),
    ]
    effect_shares = {lbl: (abs(v) / movement if movement > 0 else 0.0)
                     for lbl, v in effects}

    reconciled = (operational_expected + productive_hours_effect + density_effect
                  + cph_effect + unresolved_scope_effect + residual)
    _result = {
        "periodLabel": period_label,
        "calculationMode": mode,
        "planAtPace": plan,
        "operationalExpected": operational_expected,
        "actual": actual_charts,
        "goalGap": goal_gap,
        "operationalGap": operational_gap,
        "goalSufficiency": goal_sufficiency,
        "productiveHoursEffect": productive_hours_effect,
        "densityComplexityEffect": density_effect,
        "cphPerformanceEffect": cph_effect,
        "unresolvedScopeEffect": unresolved_scope_effect,
        "residualUnexplained": residual,
        "residualWarning": residual_warning,
        "case": case,
        "actualHours": actual_hours,
        "expectedProductiveHours": expected_hours,
        # D-41 scope ledger — every quantity the hybrid identity needs, so the
        # bridge can be audited without re-deriving it from the renderer.
        "scopeLedger": {
            "resolvedCharts": resolved_charts,
            "resolvedProductiveHours": resolved_hours,
            "unresolvedOrUnattributableCharts": unresolved_scope_effect,
            "unresolvedOrUnattributableHours": unresolved_hours,
            "resolvedGoalBlend": blend,
            "resolvedOperationalExpectedCharts": operational_expected,
            "expectedProductiveHoursResolved": expected_hours_resolved,
            "resolvedProxyCoderDays": weekday_proxy_coder_days,
            "fullPopulationProxyCoderDays": full_proxy_coder_days,
            "resolvedShareOfProxyCoderDays": resolved_proxy_share,
            "fullPopulationActualCharts": actual_charts,
            "fullPopulationActualHours": actual_hours,
            "unresolvedScopeContribution": unresolved_scope_effect,
            "unexplainedResidual": residual,
        },
        "dailyStaffingProxyAvg": (weekday_proxy_coder_days / n_weekdays
                                  if n_weekdays > 0 else None),
        "impliedHoursPerCoder": implied,
        "goalCphBlend": blend,
        "cphGoalMatchCoverage": coverage,
        "goalCoverage": goal_coverage,
        "fteDenominatorStatus": fte_status,
        "densityExclusionNote": DENSITY_EXCLUSION_NOTE,
        "densityUnsupported": {
            "types": [ct for ct, _c, _m in density_skipped],
            "charts": skipped_charts,
            "minutes": skipped_minutes,
            "material": density_unsupported_material,
        },
        "caveats": caveats,
        "effectShares": effect_shares,
        "elapsedFraction": elapsed_fraction,
        "workingDaysElapsed": int(wd_elapsed),
        "workingDaysInPeriod": working_days_in_period,
        "reconcileDrift": reconciled - actual_charts,
    }
    # Round-3 finding 1: the ONE place the volume-goal frame is withheld on the
    # complete-bridge path. The operational layer above is untouched.
    return _result if _frame_sourced else _suppress_goal_frame(_result)


def _two_layer_narrative_sentence(label: str, br: dict) -> str:
    """Factual goal-frame sentence + the approved case narrative. Wording
    rules: no 'driver'/'driven', no FORBIDDEN_NARRATIVE_PHRASES; both gaps
    are named with their scope. Case E is appended when the residual
    warning fires."""
    if br.get("calculationMode") == CALC_MODE_CANNOT_EVALUATE:
        # Round-3 finding 1: distinguish "no goal was set" from "the bridge
        # could not be evaluated", and in neither case state a plan-at-pace,
        # a goal gap or a case narrative.
        if GOAL_FRAME_UNAVAILABLE_MESSAGE in (br.get("caveats") or []):
            return (f"{label}: actual {int(round(br.get('actual') or 0)):,} "
                    f"charts. {GOAL_FRAME_UNAVAILABLE_MESSAGE}")
        return f"{label}: the operational bridge cannot be evaluated for this period."
    if br.get("planAtPace") is None:
        # Round-3 finding 1: the operational half of the sentence stands on its
        # own evidence; the goal half is not stated because it does not exist.
        parts = (
            f"{label}: actual {int(round(br['actual'])):,} charts and "
            f"operational expected {int(round(br['operationalExpected'])):,} "
            f"(operational gap {_signed_int(br['operationalGap'])}). "
            f"{GOAL_FRAME_UNAVAILABLE_MESSAGE}"
        )
    else:
        parts = (
            f"{label}: actual {int(round(br['actual'])):,} charts vs plan at pace "
            f"{int(round(br['planAtPace'])):,} (goal gap {_signed_int(br['goalGap'])}) "
            f"and operational expected {int(round(br['operationalExpected'])):,} "
            f"(operational gap {_signed_int(br['operationalGap'])}). "
            f"{BRIDGE_CASE_NARRATIVES.get(br.get('case', ''), '')}"
        )
    if br.get("residualWarning"):
        parts += " " + BRIDGE_CASE_NARRATIVES["E"]
    _cov = br.get("goalCoverage")
    if _cov and _cov.get("hasUnresolved"):
        # Goal-integrity contract: a goal comparison at partial coverage is
        # never presented unqualified.
        _rp = _cov["resolvedPct"] * 100
        parts += (f" Goal comparison covers {_rp:.1f}% of productive minutes; "
                  f"{100 - _rp:.1f}% has no resolvable CPH goal and is carried "
                  f"in {BRIDGE_LABEL_UNRESOLVED}.")
    return parts


def _two_layer_interpretive(br: dict) -> str:
    """Locked structure: one sentence scoped to the Operational Gap;
    negative effects listed under the literal marker 'headwinds —',
    positive effects under 'offsets —' (headwinds first); empty groups
    omitted; labels never appear outside their own group."""
    if br.get("calculationMode") == CALC_MODE_CANNOT_EVALUATE:
        return "Operational gap: not evaluable for this period."
    effects = [
        (BRIDGE_LABEL_PH, br["productiveHoursEffect"]),
        (BRIDGE_LABEL_DENSITY, br["densityComplexityEffect"]),
        (BRIDGE_LABEL_CPH, br["cphPerformanceEffect"]),
        # D-41: Operational Expected is resolved-scope while Actual is
        # full-population, so Unresolved Scope is one of the terms that
        # bridges the operational gap and must be named alongside the others.
        (BRIDGE_LABEL_UNRESOLVED, br.get("unresolvedScopeEffect", 0.0) or 0.0),
        (BRIDGE_LABEL_RESIDUAL, br["residualUnexplained"]),
    ]
    # Half-chart materiality floor: float noise (e.g. a -0.0 residual) must
    # not be named as a headwind of the operational gap.
    headwinds = [f"{lbl} ({_signed_int(v)})" for lbl, v in effects if v <= -0.5]
    offsets = [f"{lbl} ({_signed_int(v)})" for lbl, v in effects if v >= 0.5]
    groups = []
    if headwinds:
        groups.append("headwinds — " + ", ".join(headwinds))
    if offsets:
        groups.append("offsets — " + ", ".join(offsets))
    body = "; ".join(groups) if groups else "no material effects"
    return f"Operational gap {_signed_int(br['operationalGap'])}: {body}."


def _render_two_layer_bridge(label: str, br: dict, narrative: str,
                             interpretive: str) -> str:
    """Two-layer bridge renderer: headline goal frame + operational
    waterfall + disclosures. Deterministic output (fixed iteration order)
    — required by smoke gate 6.5.F."""
    if br is None:
        return f'''<div class="exec-section">
            <div class="exec-section-title">{label}</div>
            <div class="exec-waterfall-narrative">No data available for this period.</div>
        </div>'''
    if br.get("calculationMode") == CALC_MODE_CANNOT_EVALUATE:
        # Known facts only (plan-at-pace + actual); every derived bridge
        # value is suppressed — no zero-valued frame or effect bars.
        # Zero-goal-coverage periods show their own message (goal-integrity
        # contract) — a target-coverage condition, not a resolver failure.
        _ce_msg = BRIDGE_CANNOT_EVALUATE_MESSAGE
        if BRIDGE_NO_GOAL_COVERAGE_MESSAGE in (br.get("caveats") or []):
            _ce_msg = BRIDGE_NO_GOAL_COVERAGE_MESSAGE
        if GOAL_FRAME_UNAVAILABLE_MESSAGE in (br.get("caveats") or []):
            _ce_msg = GOAL_FRAME_UNAVAILABLE_MESSAGE
        # Round-3 finding 1: a tile whose value is None is a goal-frame tile
        # with no goal behind it. It is not rendered as 0 — it is not rendered.
        _ce_tiles = [(name, val) for name, val in
                     (("Plan at pace", br["planAtPace"]), ("Actual", br["actual"]))
                     if val is not None]
        facts_html = "".join(
            f'<div class="exec-bridge-frame-item"><span>{name}</span>'
            f'<strong>{int(round(val)):,}</strong></div>'
            for name, val in _ce_tiles
        )
        notes_html = "".join(f"<div>• {c}</div>" for c in br.get("caveats", []) if c)
        return f'''
    <div class="exec-section">
        <div class="exec-section-title">{label}</div>
        <div class="exec-waterfall-narrative">{narrative}</div>
        <div class="exec-bridge-unavailable">{_ce_msg}</div>
        <div class="exec-bridge-frame">{facts_html}</div>
        <div class="exec-bridge-notes">{notes_html}</div>
    </div>'''
    # (name, value, definition sub-label, signed?) — the three gap tiles
    # carry their defining formula so the frame reads unambiguously.
    frame_rows = [
        ("Plan at pace", br["planAtPace"], "", False),
        ("Operational expected", br["operationalExpected"], "", False),
        ("Actual", br["actual"], "", False),
        ("Goal gap", br["goalGap"], "Actual − Plan at pace", True),
        ("Operational gap", br["operationalGap"],
         "Actual − Operational expected", True),
        # "Position vs plan" (was "Goal sufficiency") — Loop 5 visual read:
        # a signed "position" reads naturally; the defining formula stays.
        ("Position vs plan", br["goalSufficiency"],
         "Operational expected − Plan at pace", True),
    ]
    # Round-3 finding 1: drop the goal-frame tiles when the volume goal was
    # never sourced. They are not rendered as 0 and not hidden after being
    # computed — `_suppress_goal_frame` never produced a value for them.
    frame_rows = [r for r in frame_rows if r[1] is not None]
    # The scope disclaimer names what the waterfall does NOT decompose. Naming
    # the Goal Gap is right when one exists and wrong when the document is
    # withholding it.
    _scope_note = (
        "The waterfall decomposes the Operational Gap (Actual vs Operational "
        "expected) — not the entire Goal Gap."
        if br.get("planAtPace") is not None else
        "The waterfall decomposes the Operational Gap (Actual vs Operational "
        "expected)."
    )
    frame_html = ""
    for name, val, sub, signed in frame_rows:
        if signed:
            color = "#0E7A6E" if val >= 0 else "#FF612B"
            val_html = f'<strong style="color:{color};">{_signed_int(val)}</strong>'
        else:
            val_html = f'<strong>{int(round(val)):,}</strong>'
        sub_html = f'<div class="exec-bridge-sub">{sub}</div>' if sub else ""
        frame_html += (f'<div class="exec-bridge-frame-item"><span>{name}</span>'
                       f'{val_html}{sub_html}</div>')
    def _effect_kind(v: float) -> str:
        # A ~zero bar (float noise or true zero) is NEUTRAL — painting it in
        # headwind/offset color would imply a suppressed effect.
        if abs(v) < 0.5:
            return "zero"
        return "neg" if v < 0 else "pos"

    bars = [
        ("Operational Expected", br["operationalExpected"], "plan"),
        (BRIDGE_LABEL_PH, br["productiveHoursEffect"],
         _effect_kind(br["productiveHoursEffect"])),
        (BRIDGE_LABEL_DENSITY, br["densityComplexityEffect"],
         _effect_kind(br["densityComplexityEffect"])),
        (BRIDGE_LABEL_CPH, br["cphPerformanceEffect"],
         _effect_kind(br["cphPerformanceEffect"])),
        # D-41: rendered between the goal-valued effects and Residual so the
        # waterfall reads left-to-right in the order of the identity.
        (BRIDGE_LABEL_UNRESOLVED, br.get("unresolvedScopeEffect", 0.0) or 0.0,
         _effect_kind(br.get("unresolvedScopeEffect", 0.0) or 0.0)),
        (BRIDGE_LABEL_RESIDUAL, br["residualUnexplained"],
         _effect_kind(br["residualUnexplained"])),
        ("Actual", br["actual"], "actual"),
    ]
    # Two-band scaling (Loop 5): anchor columns (levels) use the 160px band;
    # effect bars (deltas) scale against their own max in a 64px band so the
    # decomposition stays legible next to million-chart anchors. Heights are
    # proportional WITHIN each band; cross-band heights are not comparable
    # (levels vs deltas), which the printed values make unambiguous.
    anchor_max = max(abs(br["operationalExpected"]), abs(br["actual"])) or 1
    effect_max = max(abs(v) for n, v, k in bars if k in ("neg", "pos", "zero")) or 1
    bars_html = ""
    for name, val, kind in bars:
        if kind in ("plan", "actual"):
            height_px = max(2, int(round(abs(val) / anchor_max * 160)))
            display_val = f"{int(round(val)):,}"
        else:
            height_px = (2 if kind == "zero"
                         else max(4, int(round(abs(val) / effect_max * 64))))
            display_val = "0" if kind == "zero" else _signed_int(val)
        bars_html += (f'<div class="exec-bar-col">'
                      f'<div class="exec-bar-value">{display_val}</div>'
                      f'<div class="exec-bar {kind}" style="height:{height_px}px;"></div>'
                      f'<div class="exec-bar-label">{name}</div></div>')
    # Goal-integrity contract: incomplete goal coverage is disclosed
    # VISIBLY (amber feed-health style — a coverage condition, not a
    # performance alarm), not only inside the collapsed method notes.
    coverage_html = ""
    _rcov = br.get("goalCoverage")
    if _rcov and _rcov.get("hasUnresolved"):
        _rp = _rcov["resolvedPct"] * 100
        coverage_html = (
            f'<div class="exec-feedhealth">'
            f'<div class="exec-feedhealth-title">Goal coverage: '
            f'{_rp:.1f}% of productive minutes</div>'
            f'<div class="fh-row">The remaining {100 - _rp:.1f}% has no '
            f'resolvable CPH goal (unresolved through fallback level L5) and '
            f'is excluded from the goal blend — the blended goal CPH is '
            f'computed over resolved exposure only. Read the effect sizes as '
            f'directional: this period&rsquo;s expected volume is stated at '
            f'that resolved-exposure rate applied to all productive hours, so '
            f'the unresolved share is measured against a rate derived '
            f'elsewhere in the book rather than against a target of its '
            f'own.</div>'
            f'</div>')
    warn_html = ""
    if br.get("residualWarning"):
        warn_html = (f'<div class="exec-bridge-residual-warning">'
                     f'{BRIDGE_CASE_NARRATIVES["E"]}</div>')
    notes = list(br.get("caveats", [])) + [br.get("densityExclusionNote", "")]
    notes_items = "".join(f"<div>• {c}</div>" for c in notes if c)
    n_notes = sum(1 for c in notes if c)
    notes_html = (f'<details class="exec-details exec-bridge-notes">'
                  f'<summary>Method notes &amp; caveats ({n_notes})</summary>'
                  f'{notes_items}</details>')
    return f'''
    <div class="exec-section">
        <div class="exec-section-title">{label}</div>
        <div class="exec-waterfall-narrative">{narrative}</div>
        {coverage_html}
        <div class="exec-bridge-frame">{frame_html}</div>
        <div class="exec-waterfall-chart">{bars_html}</div>
        <div class="exec-bridge-scope">{_scope_note}</div>
        {warn_html}
        <div class="exec-waterfall-interpretive">{interpretive}</div>
        {notes_html}
    </div>'''


# ============================================================================
# WAVE 3 — MIX-vs-PLAN COMPANION (renders with the waterfall)
# ============================================================================
# DELIBERATELY NOT A WATERFALL BAR. The two-layer bridge is a closed identity
# under a design lock (`_waterfall_design_lock_test.py`, gate 5.B'): Plan at
# pace + Hours + Mix + Density + CPH residual = Actual. A Coding Type term
# would either duplicate the existing Mix effect — which is a
# client/program-mix effect over the SAME charts — or break the identity's
# closure. The mix story is therefore published as a signed companion panel
# beside the bridge, where it can carry its own basis and its own coverage
# without renegotiating a locked contract.

#: Below this share of planned volume carrying a resolvable goal, the
#: Plan-Mix CPH is NOT published at all. It is a display-availability floor
#: for a derived rate, not a materiality rule and not a threshold on any
#: business quantity: under it the number would describe a minority of the
#: book while reading as if it described the book.
MIX_PLAN_CPH_MIN_COVERAGE = 0.50

MIX_CPH_UNAVAILABLE_NO_COVERAGE = "NO_RESOLVABLE_TYPE_GOAL"
MIX_CPH_UNAVAILABLE_LOW_COVERAGE = "INSUFFICIENT_GOAL_COVERAGE"


def _demand_weighted_cph(pairs) -> float | None:
    """Σ charts ÷ Σ(charts ÷ rate) — the ONLY correct way to combine rates
    over volumes. An arithmetic average of rates answers a different and
    wrong question: it weights a 200-chart type like a 200,000-chart one.
    `pairs` is an iterable of (charts, rate); a None/zero rate is skipped and
    its charts are excluded from BOTH sides."""
    charts_total = 0.0
    hours_total = 0.0
    for charts, rate in pairs:
        if not charts or charts <= 0 or not rate or rate <= 0:
            continue
        charts_total += charts
        hours_total += charts / rate
    if hours_total <= 0 or charts_total <= 0:
        return None
    return charts_total / hours_total


def build_coding_type_mix_companion(pulse_data: dict | None) -> dict | None:
    """The Mix-vs-Plan companion payload.

    Reads the Coding Type mix result the Pulse layer already publishes
    (`coding_type_mix.csv` / `pulse["codingTypeMix"]`) plus the per-type goal
    rates blended off the same cards, so the panel and the artifact cannot
    disagree. Returns None when there is no type mix to describe.

    Every share is denominator-weighted from charts. Every rate is
    demand-weighted, never averaged. A type with no resolvable goal keeps its
    volume in the factual totals and is excluded from every goal-valued
    figure, with its size disclosed.
    """
    if not pulse_data:
        return None
    mix_rows = pulse_data.get("codingTypeMix") or []
    type_rows = [r for r in mix_rows if r.get("Level") == "PORTFOLIO_TYPE"]
    if not type_rows:
        return None
    portfolio = next((r for r in mix_rows if r.get("Level") == "PORTFOLIO"), {})

    # ---- per-type goal rate, demand-weighted across that type's windows ----
    goal_pairs: dict[str, list] = defaultdict(list)
    type_exact: dict[str, float] = defaultdict(float)
    type_planned_seen: dict[str, float] = defaultdict(float)
    for card in (pulse_data.get("cards") or []):
        for parent in (card.get("nestedRows") or []):
            for child in (parent.get("codingTypeChildren") or []):
                ct = str(child.get("codingType") or "")
                planned = child.get("typeCommittedOnshore") or 0.0
                if planned <= 0:
                    continue
                type_planned_seen[ct] += planned
                goal = child.get("cphGoal")
                if goal:
                    goal_pairs[ct].append((planned, goal))
                    if child.get("goalPreservesCodingType"):
                        type_exact[ct] += planned

    def _num(row, field):
        try:
            return float(row.get(field) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    types = []
    for row in type_rows:
        ct = row.get("Coding_Type") or ""
        planned = _num(row, "Planned_Charts")
        actual = _num(row, "Actual_Charts")
        goal_cph = _demand_weighted_cph(goal_pairs.get(ct, []))
        covered = sum(c for c, _ in goal_pairs.get(ct, []))
        types.append({
            "codingType": ct,
            "workFunction": row.get("Work_Function") or "",
            "plannedCharts": planned,
            "plannedShare": (_num(row, "Planned_Share")
                             if row.get("Planned_Share") != "" else None),
            "actualCharts": actual,
            "actualShare": (_num(row, "Actual_Share")
                            if row.get("Actual_Share") != "" else None),
            "shareDelta": (_num(row, "Share_Delta")
                           if row.get("Share_Delta") != "" else None),
            "remainingCharts": _num(row, "Remaining_Charts"),
            "unplannedCharts": _num(row, "Unplanned_Type_Charts"),
            "goalCph": goal_cph,
            "goalCoveredPlannedCharts": covered,
            "goalCoveragePct": (covered / planned) if planned > 0 else None,
            "goalTypeExactPct": ((type_exact.get(ct, 0.0) / covered)
                                 if covered > 0 else None),
        })

    total_planned = sum(t["plannedCharts"] for t in types)
    covered_planned = sum(t["goalCoveredPlannedCharts"] for t in types)
    coverage_pct = (covered_planned / total_planned) if total_planned > 0 else None

    # Plan-Mix CPH = Total Planned Charts / Σ(Planned Type Charts / Type Goal
    # CPH), over the covered population only.
    plan_mix_cph = _demand_weighted_cph(
        (t["goalCoveredPlannedCharts"], t["goalCph"]) for t in types)
    unavailable_reason = ""
    if plan_mix_cph is None or not coverage_pct:
        plan_mix_cph, unavailable_reason = None, MIX_CPH_UNAVAILABLE_NO_COVERAGE
    elif coverage_pct < MIX_PLAN_CPH_MIN_COVERAGE:
        plan_mix_cph, unavailable_reason = None, MIX_CPH_UNAVAILABLE_LOW_COVERAGE

    # ---- implied required-hours impact of the REMAINING mix ---------------
    # What is left is composed differently from what was planned. Costed at
    # the same per-type goal rates, that difference is exact arithmetic — no
    # target is invented, because both legs use the authored plan's own rates.
    remaining_pairs = [(t["remainingCharts"], t["goalCph"]) for t in types]
    remaining_hours_by_type = sum(
        (c / r) for c, r in remaining_pairs if c > 0 and r and r > 0)
    remaining_covered = sum(
        c for c, r in remaining_pairs if c > 0 and r and r > 0)
    remaining_uncosted = sum(
        t["remainingCharts"] for t in types
        if t["remainingCharts"] > 0 and not t["goalCph"])
    hours_at_plan_mix = ((remaining_covered / plan_mix_cph)
                         if (plan_mix_cph and remaining_covered > 0) else None)
    hours_delta = ((remaining_hours_by_type - hours_at_plan_mix)
                   if hours_at_plan_mix is not None else None)

    ranked = [t for t in types if t["shareDelta"] is not None]
    over = sorted(ranked, key=lambda t: -t["shareDelta"])[:3]
    under = sorted(ranked, key=lambda t: t["shareDelta"])[:3]
    behind = [t for t in ranked
              if t["shareDelta"] < -client_pulse.MIX_TO_PLAN_TOLERANCE]

    return {
        "types": sorted(types, key=lambda t: (-t["plannedCharts"],
                                              t["codingType"])),
        "totalPlannedCharts": total_planned,
        "totalActualCharts": sum(t["actualCharts"] for t in types),
        "totalRemainingCharts": sum(t["remainingCharts"] for t in types),
        "unplannedTypeCharts": (float(portfolio.get("Unplanned_Type_Charts") or 0.0)
                                if portfolio else 0.0),
        "planMixCph": plan_mix_cph,
        "planMixCphFormula": ("Total Planned Charts ÷ Σ(Planned Type Charts ÷ "
                              "Type Goal CPH) — demand-weighted, never an "
                              "average of type rates"),
        "planMixCphCoveragePct": coverage_pct,
        "planMixCphUnavailableReason": unavailable_reason,
        "planMixCphMinCoverage": MIX_PLAN_CPH_MIN_COVERAGE,
        "remainingHoursAtTypeRates": (remaining_hours_by_type
                                      if remaining_covered > 0 else None),
        "remainingHoursAtPlanMix": hours_at_plan_mix,
        "remainingHoursDelta": hours_delta,
        "remainingUncostedCharts": remaining_uncosted,
        "largestOverWeighted": over,
        "largestUnderWeighted": under,
        "typesBehindPlan": behind,
    }


def _mix_pct(value) -> str:
    return "—" if value is None else f"{value*100:.1f}%"


def _render_coding_type_mix(mix: dict | None) -> str:
    """The signed Mix-vs-Plan companion panel, rendered with the bridges.

    It states composition, not a verdict: there is no approved materiality
    rule for a mix deviation, so nothing here is ranked or coloured by
    severity. Where a rate cannot be supported the panel says so instead of
    substituting one.
    """
    if not mix or not mix.get("types"):
        return ""
    cov = mix.get("planMixCphCoveragePct")
    if mix.get("planMixCph") is not None:
        cph_line = (f'<strong>{mix["planMixCph"]:.2f}</strong> charts/hour'
                    f'<div class="exec-bridge-sub">{mix["planMixCphFormula"]}'
                    f'{f" · covers {cov*100:.0f}% of planned charts" if cov is not None and cov < 1 else ""}'
                    f'</div>')
    else:
        reason = mix.get("planMixCphUnavailableReason")
        why = ("no coding type in the plan has a resolvable CPH goal"
               if reason == MIX_CPH_UNAVAILABLE_NO_COVERAGE else
               f"resolvable goals cover only {(cov or 0)*100:.0f}% of planned "
               f"charts, below the {mix['planMixCphMinCoverage']*100:.0f}% "
               f"needed for the figure to describe the plan rather than a "
               f"minority of it")
        cph_line = (f'<strong>Unavailable</strong>'
                    f'<div class="exec-bridge-sub">Plan-Mix CPH is not '
                    f'published — {why}. No substitute rate is used.</div>')

    rows = ""
    for t in mix["types"]:
        if t["plannedCharts"] <= 0 and t["actualCharts"] <= 0:
            continue
        goal = (f'{t["goalCph"]:.2f}' if t["goalCph"] else
                '<span class="exec-mix-unavailable">no goal</span>')
        prov = ""
        if t["goalCph"] and t.get("goalTypeExactPct") is not None and \
                t["goalTypeExactPct"] < 1.0:
            prov = (f'<div class="exec-bridge-sub">'
                    f'{t["goalTypeExactPct"]*100:.0f}% of this rate comes from '
                    f'type-exact goals; the rest from a fallback that drops '
                    f'Coding Type — no type-level performance verdict is drawn '
                    f'from it</div>')
        delta = t["shareDelta"]
        delta_txt = ("—" if delta is None else
                     f'{"+" if delta >= 0 else "−"}{abs(delta)*100:.1f} pp')
        rows += (
            f'<tr><td>{t["codingType"] or "—"}</td>'
            f'<td class="num">{t["plannedCharts"]:,.0f}</td>'
            f'<td class="num">{_mix_pct(t["plannedShare"])}</td>'
            f'<td class="num">{t["actualCharts"]:,.0f}</td>'
            f'<td class="num">{_mix_pct(t["actualShare"])}</td>'
            f'<td class="num">{delta_txt}</td>'
            f'<td class="num">{t["remainingCharts"]:,.0f}</td>'
            f'<td class="num">{goal}{prov}</td></tr>'
        )

    hours = ""
    if mix.get("remainingHoursDelta") is not None:
        d = mix["remainingHoursDelta"]
        direction = "more" if d >= 0 else "fewer"
        hours = (
            f'<div class="exec-bridge-frame-item"><span>Remaining mix — '
            f'implied hours</span><strong>{abs(d):,.0f} h {direction}</strong>'
            f'<div class="exec-bridge-sub">Costing the remaining volume type '
            f'by type at plan rates needs {mix["remainingHoursAtTypeRates"]:,.0f} h; '
            f'the same volume at the plan\'s own mix rate would need '
            f'{mix["remainingHoursAtPlanMix"]:,.0f} h. Both legs use the '
            f'authored plan\'s rates — no target is invented.</div></div>')
    elif mix.get("remainingHoursAtTypeRates") is not None:
        hours = (
            f'<div class="exec-bridge-frame-item"><span>Remaining mix — '
            f'implied hours</span><strong>'
            f'{mix["remainingHoursAtTypeRates"]:,.0f} h</strong>'
            f'<div class="exec-bridge-sub">Remaining volume costed type by '
            f'type at plan rates. The comparison against a plan-mix rate is '
            f'unavailable while Plan-Mix CPH is.</div></div>')

    uncosted = ""
    if mix.get("remainingUncostedCharts"):
        uncosted = (f'<div class="exec-bridge-sub exec-mix-unavailable">'
                    f'{mix["remainingUncostedCharts"]:,.0f} remaining charts '
                    f'sit in coding types with no resolvable goal rate. They '
                    f'stay in the volume totals above and are excluded from '
                    f'every hours figure — unsupported, not zero.</div>')
    unplanned = ""
    if mix.get("unplannedTypeCharts"):
        unplanned = (f'<div class="exec-bridge-sub">'
                     f'{mix["unplannedTypeCharts"]:,.0f} delivered charts are '
                     f'in coding types with no compatible commitment at their '
                     f'grain. They are real production and are not counted as '
                     f'committed delivery.</div>')

    behind = mix.get("typesBehindPlan") or []
    behind_html = ""
    if behind:
        names = ", ".join(
            f'{t["codingType"]} ({t["shareDelta"]*100:+.1f} pp)'
            for t in sorted(behind, key=lambda x: x["shareDelta"])[:4])
        behind_html = (
            f'<div class="exec-mix-callout">Portfolio totals can be on plan '
            f'while individual coding types are not. {len(behind)} type(s) '
            f'are delivering a smaller share of the book than they were '
            f'committed for: {names}. Volume totals do not show this, because '
            f'a type delivering more than its share offsets one delivering '
            f'less.</div>')

    return f'''
    <div class="exec-section">
        <div class="exec-section-title">Mix vs Plan — by Coding Type</div>
        <div class="exec-waterfall-narrative">Companion to the bridges above,
        not a term in them. The bridge decomposes the operational gap over the
        charts actually produced; this panel asks a different question —
        whether the work delivered is the work that was committed, type by
        type. It is deliberately not a waterfall bar: the bridge is a closed
        identity under a design lock, and its existing Mix effect is a
        client/program-mix effect over the same charts.</div>
        <div class="exec-bridge-frame">
            <div class="exec-bridge-frame-item"><span>Plan-Mix CPH</span>
            {cph_line}</div>
            {hours}
        </div>
        {behind_html}
        <div class="exec-mix-scroll">
        <table class="exec-mix-table">
        <thead><tr><th>Coding Type</th><th class="num">Planned</th>
        <th class="num">Plan mix</th><th class="num">Delivered</th>
        <th class="num">Actual mix</th><th class="num">Δ share</th>
        <th class="num">Remaining</th><th class="num">Type goal CPH</th></tr>
        </thead><tbody>{rows}</tbody></table>
        </div>
        {uncosted}{unplanned}
    </div>'''


def generate_headline_narrative(
    month_pace: dict,
    quarter_pace: dict,
    season_age: float,
) -> str:
    """Single sentence summarizing month + quarter posture for the headline
    band. Constraint #1 honored: when season_age < 0.20, copy is
    directional ('early-season projection'), never declarative
    ('X clients in crisis')."""
    # CAP-WP0R-R1 / independent review finding 1 (full-DOM): the headline
    # narrative is a GOAL-DEPENDENT claim. It previously guarded on
    # `month_goal > 0`, which yields 0.0 for an un-set goal and rendered
    #   "Month pacing 78.3% behind goal (projected 0% of goal)"
    #   "Q3 2026 status ... (projected 0% of quarter goal)"
    # — a pacing verdict and an attainment percentage derived from a goal that
    # was never supplied. Branch on goalState, never on the number.
    # Lazy import keeps the goal-state vocabulary single-sourced in the tracker
    # rather than duplicating the literals here, without adding a module-level
    # dependency between these two modules.
    import Onshore_Monthly_Tracker as _tracker
    _m_sourced = _tracker.goal_is_sourced(month_pace.get("goalState"))
    _q_sourced = _tracker.goal_is_sourced(quarter_pace.get("goalState"))
    if not (_m_sourced or _q_sourced):
        return (f"Month and quarter goals are not set — pacing and attainment "
                f"cannot be stated. {_tracker.GOAL_UNAVAILABLE_STATUS}.")

    mtd_actual = month_pace.get("mtdActual", 0) or 0
    month_goal = month_pace.get("goal", 0) or 0
    month_gap_pct = ((mtd_actual - month_goal) / month_goal) if month_goal > 0 else 0.0
    proj = month_pace.get("projected", 0) or 0
    proj_pct = (proj / month_goal) if month_goal > 0 else 0.0

    qtr_actual = quarter_pace.get("actual", 0) or 0
    qtr_goal = quarter_pace.get("goal", 0) or 0
    qtr_proj = quarter_pace.get("projected", 0) or 0
    qtr_proj_pct = (qtr_proj / qtr_goal) if qtr_goal > 0 else 0.0

    pct_time = month_pace.get("pctTime", 0) or 0
    pct_complete = month_pace.get("pctComplete", 0) or 0
    diff = pct_complete - pct_time

    # Month phrasing — directional below threshold, declarative above.
    if season_age < SEASON_AGE_EARLY_THRESHOLD:
        if diff < 0:
            month_clause = (
                f"Month pacing {abs(diff)*100:.1f}% behind early-season "
                f"projection ({proj_pct*100:.0f}% of goal at current rate)"
            )
        elif diff > 0.005:
            month_clause = (
                f"Month pacing {diff*100:.1f}% ahead of early-season "
                f"projection ({proj_pct*100:.0f}% of goal at current rate)"
            )
        else:
            month_clause = (
                f"Month pacing on early-season projection "
                f"({proj_pct*100:.0f}% of goal at current rate)"
            )
    else:
        if diff < -0.05:
            month_clause = (
                f"Month pacing {abs(diff)*100:.1f}% behind goal "
                f"(projected {proj_pct*100:.0f}% of goal)"
            )
        elif diff > 0.05:
            month_clause = (
                f"Month pacing {diff*100:.1f}% ahead of goal "
                f"(projected {proj_pct*100:.0f}% of goal)"
            )
        else:
            month_clause = (
                f"Month pacing on goal ({proj_pct*100:.0f}% projected)"
            )

    # Quarter clause — purely factual; quarter posture word from existing
    # 4-tier classifier on the quarter dict.
    qtr_status = quarter_pace.get("statusLabel", "")
    qtr_clause = (
        f"{quarter_pace.get('label', 'Quarter')} status {qtr_status} "
        f"(projected {qtr_proj_pct*100:.0f}% of quarter goal)"
    )

    return f"{month_clause}. {qtr_clause}."


# ============================================================================
# INSIGHT RULES ENGINE (Step 22 — O30 scope §493-508, 14 rules)
# ============================================================================

def _make_insight(rule_id: int, title: str, mode: str, state: str,
                  text: str, link_tab: str | None = None) -> dict:
    return {
        "id": rule_id,
        "title": title,
        "mode": mode,
        "state": state,
        "text": text,
        "linkTab": link_tab,
    }


def evaluate_insight_rules(
    quarter_pace: dict,
    month_pace: dict,
    cph_vs_baseline_pct: float | None,
    pulse_kpis: dict | None,
    qa_kpis: dict | None,
    qa_capacity_over_days: int,
    mrm_aging: dict | None,        # {"pctOver20d": float} | None
    match_rate: float | None,
    commitments_near_deadline: list[dict],   # rows with <30d & <80% complete
    npi_data: dict | None,         # {"backlogDays": float} | None
    forecast_total: float,
    forecast_goal: float,
    season_age: float,
) -> list[dict]:
    """Apply all 14 O30 rules. Returns a list of insight records (one per
    rule, in scope-table order). Each record carries mode, state, and
    rendered text. Rules with `mode=hide` or `state=not_triggered` are
    excluded from rendering by `render_exec_summary_tab_html`. Rules that
    return `state=cannot_evaluate` surface in the data-quality sidebar
    (Phase 5 design constraint #2)."""
    out: list[dict] = []
    early_prefix = "(early-season) " if season_age < SEASON_AGE_EARLY_THRESHOLD else ""

    # --- 1. Quarter pacing (anchor, always shown) ---
    qtr_status = quarter_pace.get("statusLabel", "")
    qtr_pct_complete = quarter_pace.get("pctComplete", 0) or 0
    qtr_pct_time = quarter_pace.get("pctTime", 0) or 0
    flag_q = qtr_status in ("Monitor", "Behind", "At Risk")
    # CAP-WP0R-R1 / independent review finding 1 (full-DOM): "X% complete vs
    # Y% time elapsed" is a PACING COMPARISON against the goal. With no
    # sourced goal, `pctComplete` is 0/0 → 0, so this rendered "0.0% complete
    # vs 27.3% time elapsed" — a comparison manufactured from a goal that was
    # never set. Time elapsed remains factual and is still reported; only the
    # goal-derived side is withheld.
    import Onshore_Monthly_Tracker as _tracker_q
    if _tracker_q.goal_is_sourced(quarter_pace.get("goalState")):
        q_text = (
            f"Quarter pacing: {qtr_status} — "
            f"{qtr_pct_complete*100:.1f}% complete vs "
            f"{qtr_pct_time*100:.1f}% time elapsed."
        )
    else:
        q_text = (
            f"Quarter pacing: {_tracker_q.GOAL_UNAVAILABLE_STATUS} — no quarter "
            f"goal is set, so completion against goal cannot be stated. "
            f"{qtr_pct_time*100:.1f}% of quarter time elapsed."
        )
    out.append(_make_insight(
        1, "Quarter pacing",
        INSIGHT_MODE_FLAG if flag_q else INSIGHT_MODE_INFORM,
        INSIGHT_TRIGGERED, q_text,
        link_tab="monthly",
    ))

    # --- 2. CPH vs Baseline (anchor, always shown) ---
    if cph_vs_baseline_pct is None:
        out.append(_make_insight(
            2, "CPH vs Baseline", INSIGHT_MODE_INFORM,
            INSIGHT_CANNOT_EVALUATE,
            "CPH vs Baseline: baseline data unavailable — "
            "verify Baseline_CPH_2025 column in goals file.",
            link_tab="monthly",
        ))
    else:
        # Direction-aware copy: a negative number labeled "improvement" reads
        # as a contradiction on an always-rendered anchor insight. "below
        # baseline" stays clear of the forbidden narrative phrases (gate 5.D).
        if cph_vs_baseline_pct >= 0:
            _text2 = (f"CPH vs Baseline: +{cph_vs_baseline_pct*100:.1f}% "
                      f"improvement on Minutes-weighted blend.")
        else:
            _text2 = (f"CPH vs Baseline: {cph_vs_baseline_pct*100:.1f}% "
                      f"below baseline on Minutes-weighted blend.")
        out.append(_make_insight(
            2, "CPH vs Baseline", INSIGHT_MODE_INFORM, INSIGHT_TRIGGERED,
            _text2,
            link_tab="monthly",
        ))

    # --- 3. Pulse — At Risk count ---
    if pulse_kpis is None:
        out.append(_make_insight(
            3, "Pulse — At Risk", INSIGHT_MODE_FLAG,
            INSIGHT_CANNOT_EVALUATE,
            "Pulse At Risk count: commitments + Pulse data unavailable.",
            link_tab="client-pulse",
        ))
    else:
        n = pulse_kpis.get("atRisk", 0)
        if n > 0:
            out.append(_make_insight(
                3, "Pulse — At Risk", INSIGHT_MODE_FLAG, INSIGHT_TRIGGERED,
                f"{early_prefix}{n} client{'s' if n != 1 else ''} flagged At Risk on the Pulse tab.",
                link_tab="client-pulse",
            ))
        else:
            out.append(_make_insight(
                3, "Pulse — At Risk", INSIGHT_MODE_FLAG, INSIGHT_NOT_TRIGGERED,
                "", link_tab="client-pulse",
            ))

    # --- 4. Pulse — Behind count ---
    if pulse_kpis is None:
        out.append(_make_insight(
            4, "Pulse — Behind", INSIGHT_MODE_FLAG,
            INSIGHT_CANNOT_EVALUATE,
            "Pulse Behind count: commitments + Pulse data unavailable.",
            link_tab="client-pulse",
        ))
    else:
        n = pulse_kpis.get("behind", 0)
        if n > 0:
            out.append(_make_insight(
                4, "Pulse — Behind", INSIGHT_MODE_FLAG, INSIGHT_TRIGGERED,
                f"{early_prefix}{n} client{'s' if n != 1 else ''} flagged Behind on the Pulse tab.",
                link_tab="client-pulse",
            ))
        else:
            out.append(_make_insight(
                4, "Pulse — Behind", INSIGHT_MODE_FLAG, INSIGHT_NOT_TRIGGERED,
                "", link_tab="client-pulse",
            ))

    # --- 5. Pulse — Behind + Empty Inventory (Upstream-Blocked) ---
    if pulse_kpis is None:
        out.append(_make_insight(
            5, "Pulse — Upstream-Blocked", INSIGHT_MODE_FLAG,
            INSIGHT_CANNOT_EVALUATE,
            "Upstream-Blocked: commitments + MRM inventory data unavailable.",
            link_tab="client-pulse",
        ))
    else:
        n = pulse_kpis.get("upstreamBlocked", 0)
        if n > 0:
            out.append(_make_insight(
                5, "Pulse — Upstream-Blocked", INSIGHT_MODE_FLAG, INSIGHT_TRIGGERED,
                f"{n} client{'s' if n != 1 else ''} Behind/At Risk with Empty inventory — "
                f"upstream-blocked (retrievals or assignment).",
                link_tab="client-pulse",
            ))
        else:
            out.append(_make_insight(
                5, "Pulse — Upstream-Blocked", INSIGHT_MODE_FLAG, INSIGHT_NOT_TRIGGERED,
                "", link_tab="client-pulse",
            ))

    # --- 6. QA Capacity Util — Under (< 85%) ---
    # Goal-integrity contract: this threshold verdict is goal-derived (the
    # expectation is QA hours × blended goal CPH). At partial goal coverage
    # it must disclose the covered share; with no resolvable goal it is a
    # target-coverage condition, NOT "QA data unavailable".
    _qa_cov = (qa_kpis or {}).get("goalCoveragePct")
    _qa_cov_note = ("" if (_qa_cov is None or _qa_cov >= 1.0)
                    else f" Goal comparison covers {_qa_cov*100:.1f}% of QA hours; "
                         f"{(1-_qa_cov)*100:.1f}% has no resolvable target.")
    _qa_unavailable_reason = (
        "QA Capacity Util: QA data unavailable."
        if qa_kpis is None or qa_kpis.get("cphGoalBlended") is not None
        else "QA Capacity Util: no resolvable QA CPH goal for this exposure — "
             "capacity utilization is not evaluable.")
    if qa_kpis is None or qa_kpis.get("capacityExpected", 0) <= 0:
        out.append(_make_insight(
            6, "QA Capacity Util — Under", INSIGHT_MODE_INFORM,
            INSIGHT_CANNOT_EVALUATE,
            _qa_unavailable_reason,
            link_tab="qa-production",
        ))
    else:
        util = qa_kpis.get("capacityUtilPct", 0) or 0
        if util < 0.85:
            out.append(_make_insight(
                6, "QA Capacity Util — Under", INSIGHT_MODE_INFORM, INSIGHT_TRIGGERED,
                f"QA capacity utilization {util*100:.0f}% (under 85% threshold)."
                + _qa_cov_note,
                link_tab="qa-production",
            ))
        else:
            out.append(_make_insight(
                6, "QA Capacity Util — Under", INSIGHT_MODE_INFORM,
                INSIGHT_NOT_TRIGGERED, "", link_tab="qa-production",
            ))

    # --- 7. QA Capacity Util — Over (> 105%) ---
    if qa_kpis is None or qa_kpis.get("capacityExpected", 0) <= 0:
        out.append(_make_insight(
            7, "QA Capacity Util — Over", INSIGHT_MODE_FLAG,
            INSIGHT_CANNOT_EVALUATE,
            _qa_unavailable_reason.replace("QA Capacity Util:",
                                           "QA Capacity Util — Over:"),
            link_tab="qa-production",
        ))
    else:
        util = qa_kpis.get("capacityUtilPct", 0) or 0
        if util > 1.05:
            out.append(_make_insight(
                7, "QA Capacity Util — Over", INSIGHT_MODE_FLAG, INSIGHT_TRIGGERED,
                f"QA capacity utilization {util*100:.0f}% (over 105% threshold) — "
                f"overworking risk." + _qa_cov_note,
                link_tab="qa-production",
            ))
        else:
            out.append(_make_insight(
                7, "QA Capacity Util — Over", INSIGHT_MODE_FLAG,
                INSIGHT_NOT_TRIGGERED, "", link_tab="qa-production",
            ))

    # --- 8. Inventory Aging — MRM (Over_20d% > 30%) ---
    if mrm_aging is None:
        out.append(_make_insight(
            8, "Inventory Aging — MRM", INSIGHT_MODE_FLAG,
            INSIGHT_CANNOT_EVALUATE,
            "MRM inventory aging: MRM inventory data unavailable / partial.",
            link_tab="client-pulse",
        ))
    else:
        pct = mrm_aging.get("pctOver20d", 0) or 0
        if pct > 0.30:
            out.append(_make_insight(
                8, "Inventory Aging — MRM", INSIGHT_MODE_FLAG, INSIGHT_TRIGGERED,
                f"MRM inventory: {pct*100:.0f}% at or over "
                f"{mrm_aging.get('slaLabel', 'SLA')} old "
                f"(latest snapshot {mrm_aging.get('snapshotDate', '—')}).",
                link_tab="client-pulse",
            ))
        else:
            out.append(_make_insight(
                8, "Inventory Aging — MRM", INSIGHT_MODE_FLAG,
                INSIGHT_NOT_TRIGGERED, "", link_tab="client-pulse",
            ))

    # --- 9. Inventory Aging — MRM Watch (20% < Over_20d% ≤ 30%) ---
    if mrm_aging is None:
        out.append(_make_insight(
            9, "Inventory Aging — Watch", INSIGHT_MODE_INFORM,
            INSIGHT_CANNOT_EVALUATE,
            "MRM aging watch: MRM inventory data unavailable / partial.",
            link_tab="client-pulse",
        ))
    else:
        pct = mrm_aging.get("pctOver20d", 0) or 0
        if 0.20 < pct <= 0.30:
            out.append(_make_insight(
                9, "Inventory Aging — Watch", INSIGHT_MODE_INFORM, INSIGHT_TRIGGERED,
                f"MRM inventory aging in watch band: {pct*100:.0f}% at or "
                f"over {mrm_aging.get('slaLabel', 'SLA')}.",
                link_tab="client-pulse",
            ))
        else:
            out.append(_make_insight(
                9, "Inventory Aging — Watch", INSIGHT_MODE_INFORM,
                INSIGHT_NOT_TRIGGERED, "", link_tab="client-pulse",
            ))

    # --- 10. Match-Rate Health (% direct CPH lookup < 50%) ---
    if match_rate is None:
        out.append(_make_insight(
            10, "Match-Rate Health", INSIGHT_MODE_FLAG,
            INSIGHT_CANNOT_EVALUATE,
            "Match-rate health: resolver match data unavailable.",
            link_tab="monthly",
        ))
    else:
        # match_rate is the L0 share (0.0–1.0). Trigger when fallback share
        # > 50% — i.e., match_rate < 50% direct.
        if match_rate < 0.50:
            out.append(_make_insight(
                10, "Match-Rate Health", INSIGHT_MODE_FLAG, INSIGHT_TRIGGERED,
                f"Goal lookup match-rate {match_rate*100:.0f}% direct — "
                f"data quality warning.",
                link_tab="monthly",
            ))
        else:
            out.append(_make_insight(
                10, "Match-Rate Health", INSIGHT_MODE_FLAG,
                INSIGHT_NOT_TRIGGERED, "", link_tab="monthly",
            ))

    # --- 11. Commitment approaching deadline ---
    if commitments_near_deadline is None:
        out.append(_make_insight(
            11, "Approaching Deadline", INSIGHT_MODE_FLAG,
            INSIGHT_CANNOT_EVALUATE,
            "Approaching deadline: commitments data unavailable.",
            link_tab="client-pulse",
        ))
    elif commitments_near_deadline:
        n = len(commitments_near_deadline)
        # Single example for readability
        sample = commitments_near_deadline[0]
        out.append(_make_insight(
            11, "Approaching Deadline", INSIGHT_MODE_FLAG, INSIGHT_TRIGGERED,
            f"{n} commitment{'s' if n != 1 else ''} &lt;30 days from deadline AND "
            f"&lt;80% complete (e.g., {sample.get('client', '—')} "
            f"{sample.get('segment', '')}/{sample.get('programBucket', '')}).",
            link_tab="client-pulse",
        ))
    else:
        out.append(_make_insight(
            11, "Approaching Deadline", INSIGHT_MODE_FLAG,
            INSIGHT_NOT_TRIGGERED, "", link_tab="client-pulse",
        ))

    # --- 12. NPI Backlog Building ---
    if npi_data is None:
        out.append(_make_insight(
            12, "NPI Backlog", INSIGHT_MODE_INFORM,
            INSIGHT_CANNOT_EVALUATE,
            "NPI backlog: NPI throughput / open data unavailable.",
            link_tab=None,
        ))
    else:
        days = npi_data.get("backlogDays")
        if days is not None and days > 14:
            out.append(_make_insight(
                12, "NPI Backlog", INSIGHT_MODE_INFORM, INSIGHT_TRIGGERED,
                f"NPI backlog {days:.1f} days at current 7-day throughput.",
                link_tab=None,
            ))
        else:
            out.append(_make_insight(
                12, "NPI Backlog", INSIGHT_MODE_INFORM,
                INSIGHT_NOT_TRIGGERED, "", link_tab=None,
            ))

    # --- 13. Forecast Off-Track (forecast_total < 0.92 × goal) ---
    if forecast_goal <= 0:
        out.append(_make_insight(
            13, "Forecast Off-Track", INSIGHT_MODE_FLAG,
            INSIGHT_CANNOT_EVALUATE,
            "Forecast: monthly goal unavailable.",
            link_tab="monthly",
        ))
    else:
        fpct = forecast_total / forecast_goal
        if fpct < 0.92:
            out.append(_make_insight(
                13, "Forecast Off-Track", INSIGHT_MODE_FLAG, INSIGHT_TRIGGERED,
                f"Forecast {fpct*100:.0f}% of monthly goal at current pace "
                f"(below 92% threshold).",
                link_tab="monthly",
            ))
        else:
            out.append(_make_insight(
                13, "Forecast Off-Track", INSIGHT_MODE_FLAG,
                INSIGHT_NOT_TRIGGERED, "", link_tab="monthly",
            ))

    # --- 14. Forecast Surplus (forecast_total > 1.05 × goal) ---
    if forecast_goal <= 0:
        out.append(_make_insight(
            14, "Forecast Surplus", INSIGHT_MODE_INFORM,
            INSIGHT_CANNOT_EVALUATE,
            "Forecast surplus: monthly goal unavailable.",
            link_tab="monthly",
        ))
    else:
        fpct = forecast_total / forecast_goal
        if fpct > 1.05:
            out.append(_make_insight(
                14, "Forecast Surplus", INSIGHT_MODE_INFORM, INSIGHT_TRIGGERED,
                f"Forecast {fpct*100:.0f}% of monthly goal at current pace "
                f"(surplus signal).",
                link_tab="monthly",
            ))
        else:
            out.append(_make_insight(
                14, "Forecast Surplus", INSIGHT_MODE_INFORM,
                INSIGHT_NOT_TRIGGERED, "", link_tab="monthly",
            ))

    return out


def filter_insights_for_render(insights: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split insights into (renderable, data_quality_notes).

    Renderable: anchor insights (#1, #2 always render), plus any
    triggered Inform/Flag insight. Hide-mode rules and not_triggered
    rules drop. cannot_evaluate rules go to the data-quality sidebar
    (Phase 5 design constraint #2)."""
    renderable: list[dict] = []
    data_quality: list[dict] = []
    for ins in insights:
        if ins["state"] == INSIGHT_CANNOT_EVALUATE:
            data_quality.append(ins)
            continue
        if ins["mode"] == INSIGHT_MODE_HIDE:
            continue
        if ins["state"] == INSIGHT_NOT_TRIGGERED:
            if ins["id"] in (1, 2):
                renderable.append(ins)
            continue
        renderable.append(ins)
    # Anchor first (#1, #2), then by mode (Flag before Inform), then by id.
    def _rank(ins):
        is_anchor = 0 if ins["id"] in (1, 2) else 1
        is_flag = 0 if ins["mode"] == INSIGHT_MODE_FLAG else 1
        return (is_anchor, is_flag, ins["id"])
    renderable.sort(key=_rank)
    return renderable, data_quality


# ============================================================================
# ACTION ITEMS (Step 23 — O31 scope §520-528, 7 templates)
# ============================================================================

ACTION_PLACEHOLDER_TEXT = (
    "No flagged action items at this time. Drill into Client Pulse or "
    "Onshore Monthly tabs for operational detail."
)


def evaluate_action_items(
    pulse_cards: list[dict],
    pulse_kpis: dict | None,
    forecast_total: float,
    forecast_goal: float,
    working_days_remaining: int,
    daily_required: float,
    daily_rate: float,
    qa_capacity_over_days: int,
    qa_capacity_util: float | None,
    mrm_aging: dict | None,
    mrm_aging_prior: dict | None,
    match_rate: float | None,
) -> list[dict]:
    """Evaluate the 7 O31 templates. Returns one record per fired template
    (zero-or-more per template — #1 / #2 fire per qualifying client).
    Records carry rule_id (for priority sort) and `text` (rendered).

    Top-3 selection happens in `select_top_action_items`; this function is
    pure evaluation."""
    items: list[dict] = []

    # Templates #1 and #2 fire per pulse card matching the trigger.
    for c in pulse_cards or []:
        if c.get("status") not in ("Behind", "At Risk"):
            continue
        inv = c.get("inventoryState", "")
        client_label = c.get("group") or c.get("standardizedClient", "")
        nested = c.get("nestedRows") or []
        # Pick the first behind/at-risk + Empty grain for the template
        # snippet (most actionable — what to point retrievals at).
        empty_grains = [
            r for r in nested
            if r.get("status") in ("Behind", "At Risk")
            and r.get("inventoryState") == "Empty"
        ]
        avail_grains = [
            r for r in nested
            if r.get("status") in ("Behind", "At Risk")
            and r.get("inventoryState") in ("Healthy", "Excessive")
        ]
        if inv == "Empty" or empty_grains:
            # Grain parenthetical only when a concrete grain exists — never
            # leak an em-dash placeholder into an executive action item.
            if empty_grains:
                grain = f"{empty_grains[0]['segment']}/{empty_grains[0]['programBucket']}"
                grain_part = f" ({grain})"
            else:
                grain_part = ""
            items.append({
                "ruleId": 1,
                "priority": ACTION_PRIORITY[1],
                "text": (
                    f"<strong>{client_label}</strong> — production behind "
                    f"but inventory empty{grain_part}. Likely "
                    f"<strong>upstream issue (retrievals or assignment)</strong> "
                    f"— escalate to retrievals team, not production."
                ),
                "client": client_label,
            })
        elif inv in ("Healthy", "Excessive") or avail_grains:
            if avail_grains:
                seg_pb = f"{avail_grains[0]['segment']}/{avail_grains[0]['programBucket']}"
                items.append({
                    "ruleId": 2,
                    "priority": ACTION_PRIORITY[2],
                    "text": (
                        f"<strong>{client_label}</strong> — production behind "
                        f"with inventory available ({seg_pb}). "
                        f"<strong>Production team accountability</strong> — "
                        f"review staffing and CPH performance for {seg_pb}."
                    ),
                    "client": client_label,
                })
            else:
                items.append({
                    "ruleId": 2,
                    "priority": ACTION_PRIORITY[2],
                    "text": (
                        f"<strong>{client_label}</strong> — production behind "
                        f"with inventory available. "
                        f"<strong>Production team accountability</strong> — "
                        f"review staffing and CPH performance for this client."
                    ),
                    "client": client_label,
                })

    # #3 — At Risk count >= 3 (portfolio-level intervention).
    if pulse_kpis is not None:
        at_risk_count = pulse_kpis.get("atRisk", 0) or 0
        if at_risk_count >= 3:
            items.append({
                "ruleId": 3,
                "priority": ACTION_PRIORITY[3],
                "text": (
                    f"<strong>{at_risk_count} clients at risk</strong> "
                    f"simultaneously — consider portfolio-level intervention "
                    f"vs case-by-case."
                ),
            })

    # #4 — Forecast off-track AND working_days_remaining > 5.
    if forecast_goal > 0 and working_days_remaining > 5:
        forecast_pct = forecast_total / forecast_goal
        if forecast_pct < 0.92:
            gap_pct = max(0.0, 1.0 - forecast_pct)
            items.append({
                "ruleId": 4,
                "priority": ACTION_PRIORITY[4],
                "text": (
                    f"<strong>Month forecast is {forecast_pct*100:.0f}%</strong> "
                    f"of goal with {working_days_remaining} working days left "
                    f"— daily required pace is {int(round(daily_required)):,}, "
                    f"current rate is {int(round(daily_rate)):,}. Recovery "
                    f"requires +{gap_pct*100:.0f}% production lift."
                ),
            })

    # #5 — QA capacity util > 105% for >5 working days.
    if qa_capacity_util is not None and qa_capacity_over_days > 5:
        items.append({
            "ruleId": 5,
            "priority": ACTION_PRIORITY[5],
            "text": (
                f"<strong>QA team consistently over capacity</strong> "
                f"({qa_capacity_util*100:.0f}% × {qa_capacity_over_days} days) "
                f"— risk of burnout / quality drop. Consider headcount "
                f"adjustment or scope rebalancing."
            ),
        })

    # #6 — Inventory aging deteriorating (>30% AND trending up).
    if mrm_aging is not None and mrm_aging_prior is not None:
        pct = mrm_aging.get("pctOver20d") or 0
        prior_pct = mrm_aging_prior.get("pctOver20d") or 0
        if pct > 0.30 and pct > prior_pct:
            items.append({
                "ruleId": 6,
                "priority": ACTION_PRIORITY[6],
                "text": (
                    f"<strong>Inventory aging deteriorating</strong> — "
                    f"{pct*100:.0f}% at or over "
                    f"{mrm_aging.get('slaLabel', 'SLA')} "
                    f"(was {prior_pct*100:.0f}% last "
                    f"week). Review inventory allocation and aging "
                    f"prioritization."
                ),
            })

    # #7 — Match-rate < 50%.
    if match_rate is not None and match_rate < 0.50:
        items.append({
            "ruleId": 7,
            "priority": ACTION_PRIORITY[7],
            "text": (
                f"<strong>Goal lookup match-rate is {match_rate*100:.0f}%</strong> "
                f"— most metrics derived from hierarchical fallback, not "
                f"direct goals. Fill missing rows in CY26_CPH_Goals.xlsx to "
                f"improve precision."
            ),
        })

    return items


def select_top_action_items(items: list[dict], n: int = 3) -> list[dict]:
    """Top-N by priority (lower priority value = higher importance).

    When fewer than `n` triggers fired, returns whatever fired — the
    renderer is responsible for emitting the placeholder when needed.
    Phase 5 design constraint #2 — never auto-promote weak signals to
    fill slots.
    """
    items = sorted(items, key=lambda it: (it["priority"], it["ruleId"]))
    return items[:n]


# ============================================================================
# CONFIDENCE CAVEATS (Step 24 — O32 scope §540-546, 5 + Phase-5 6th)
# ============================================================================

def evaluate_caveats(
    inventory_snapshot: str | None,
    actuals_data_through: str | None,
    today_str: str,
    match_rate: float | None,
    season_age_days: int,
    season_age_pct: float,
    mock_data_detected: bool | None,
) -> list[dict]:
    """Evaluate the O32 caveat triggers. Returns a list of fired caveats
    (zero-or-more). Multiple caveats stack in the banner.

    Triggers (1-5 from scope §540-546; #6 added per Phase 5 specification step 24):
      1. Inventory snapshot age > 3 days
      2. Daily actuals > 1 day stale
      3. Match-rate < 50% direct
      4. Live-ratio season age < 30 days
      5. Mock data still in goals file (cell-fill detection)
      6. Season-age volatility (working_days_elapsed / total < 0.20)
    """
    fired: list[dict] = []
    today_dt = _parse_iso(today_str)

    # 1. Inventory snapshot age
    inv_dt = _parse_iso(inventory_snapshot)
    if inv_dt and today_dt and (today_dt - inv_dt).days > 3:
        n = (today_dt - inv_dt).days
        fired.append({
            "id": 1, "severity": "warn",
            "text": f"Inventory data {n} days old — DOH and aging metrics may be stale",
        })

    # 2. Daily actuals freshness
    actuals_dt = _parse_iso(actuals_data_through)
    if actuals_dt and today_dt and (today_dt - actuals_dt).days > 1:
        fired.append({
            "id": 2, "severity": "warn",
            "text": f"Daily actuals through {actuals_data_through} — newer activity not reflected",
        })

    # 3. Match-rate < 50%
    if match_rate is not None and match_rate < 0.50:
        fired.append({
            "id": 3, "severity": "warn",
            "text": (
                f"Most CPH goals derived from fallback ({match_rate*100:.0f}% direct match) — "
                f"variance attribution is directional"
            ),
        })

    # 4. Live-ratio season age < 30 days
    if season_age_days < 30:
        fired.append({
            "id": 4, "severity": "warn",
            "text": (
                f"QA target derived from early-season live ratio — will stabilize over coming weeks"
            ),
        })

    # 5. Mock data
    if mock_data_detected:
        fired.append({
            "id": 5, "severity": "critical",
            "text": (
                "<strong>WARNING: MOCK DATA IN PRODUCTION</strong> — replace before relying on numbers"
            ),
        })

    # 6. Season-age volatility (Phase 5 design constraint #1).
    if season_age_pct < SEASON_AGE_EARLY_THRESHOLD:
        fired.append({
            "id": 6, "severity": "warn",
            "text": (
                f"Season {season_age_pct*100:.0f}% complete — count-based metrics are "
                f"early-season projections; read directionally"
            ),
        })

    return fired


def detect_mock_data_in_goals(path: str | Path) -> bool | None:
    """Detect mock cells in the goals file.

    Two-tier detection (added 2026-04-27 patch — see Phase5_Status.md addendum):
      1. **Primary — Notes column "MOCK" substring scan.** The goals template
         tags every mock row with "MOCK — replace before prod" (or any value
         containing the substring "MOCK" case-insensitive) in the Notes column.
         Plain text — robust to LibreOffice / OneDrive formatting round-trips.
      2. **Fallback — pale-yellow fill scan.** When Notes column is missing
         (legacy templates), scan data cells for fills with high R, high G,
         lowish B. Threshold relaxed from the original Phase 5 (B≤200) to
         B≤230 so cornsilk (FFFFF8DC, B=220) and other pale yellows are
         caught. Any non-white solid fill matching the relaxed threshold is
         a mock signal.

    Returns:
      True   — mock cells detected → trigger O32 row 5
      False  — no mock cells detected
      None   — detection unavailable (openpyxl missing OR file unreadable)
    """
    if load_workbook is None:
        return None
    try:
        wb = load_workbook(path, data_only=True, read_only=False)
    except Exception:
        return None
    try:
        for sheet_name in ("Coder_CPH_Goals", "QA_CPH_Goals"):
            if sheet_name not in wb.sheetnames:
                continue
            ws = wb[sheet_name]
            # Tier 1 — Notes column "MOCK" substring scan (primary).
            headers = [
                (str(c.value).strip().lower() if c.value is not None else "")
                for c in ws[1]
            ]
            notes_col_idx = None
            for i, h in enumerate(headers, start=1):
                if h == "notes":
                    notes_col_idx = i
                    break
            if notes_col_idx is not None:
                for row in ws.iter_rows(
                    min_row=2,
                    min_col=notes_col_idx,
                    max_col=notes_col_idx,
                    values_only=True,
                ):
                    v = row[0]
                    if v and "MOCK" in str(v).upper():
                        return True
            # Tier 2 — pale-yellow fill scan (fallback).
            for row in ws.iter_rows(min_row=2, values_only=False):
                for cell in row:
                    fill = getattr(cell, "fill", None)
                    if not fill:
                        continue
                    fg = getattr(fill, "fgColor", None)
                    rgb = getattr(fg, "rgb", None) if fg else None
                    if not rgb:
                        continue
                    rgb_str = str(rgb).upper()
                    if rgb_str in ("00000000", "FFFFFFFF", "00FFFFFF"):
                        continue
                    # Yellowish hue — relaxed B threshold to catch cornsilk
                    # (FFFFF8DC, B=220) and other pale yellows the original
                    # Phase 5 threshold (B≤200) missed. Format "AARRGGBB"
                    # or "RRGGBB".
                    if len(rgb_str) == 8:
                        hex_rgb = rgb_str[2:]
                    elif len(rgb_str) == 6:
                        hex_rgb = rgb_str
                    else:
                        continue
                    try:
                        r = int(hex_rgb[0:2], 16)
                        g = int(hex_rgb[2:4], 16)
                        b = int(hex_rgb[4:6], 16)
                    except ValueError:
                        continue
                    if r >= 200 and g >= 200 and b <= 230:
                        return True
        return False
    except Exception:
        return None
    finally:
        try:
            wb.close()
        except Exception:
            pass


# ============================================================================
# DASHBOARD ENTRY POINT
# ============================================================================

def _compute_match_rate(actuals: list[dict], resolver) -> float | None:
    """Minutes-weighted L0 share across the actuals — same metric the
    confidence caveat row 3 (< 50%) uses (scope §544)."""
    if resolver is None or not actuals:
        return None
    l0_minutes = 0.0
    total_minutes = 0.0
    for r in actuals:
        m = r.get("Minutes", 0) or 0
        if m <= 0:
            continue
        _cph, _b, lvl = resolver.lookup(
            r.get("Client", ""), r.get("Source", ""), r.get("Segment", ""),
            r.get("Review_Case", ""), r.get("Coding_Type", ""),
        )
        total_minutes += m
        if lvl == 0:
            l0_minutes += m
    if total_minutes <= 0:
        return None
    return l0_minutes / total_minutes


def _compute_cph_vs_baseline_pct(actuals: list[dict], resolver, current_month: str) -> float | None:
    """Minutes-weighted % improvement: (CPH actual - baseline) / baseline,
    over current-month actuals. None when baseline data is missing or
    Minutes are zero."""
    if resolver is None or not actuals:
        return None
    minutes = 0.0
    charts = 0.0
    base_min_x = 0.0
    baseline_minutes = 0.0
    for r in actuals:
        if r.get("StatusDate", "")[:7] != current_month:
            continue
        m = r.get("Minutes", 0) or 0
        if m <= 0:
            continue
        _cph, base, _lvl = resolver.lookup(
            r.get("Client", ""), r.get("Source", ""), r.get("Segment", ""),
            r.get("Review_Case", ""), r.get("Coding_Type", ""),
        )
        minutes += m
        charts += r.get("Chart_Count", 0) or 0
        base_min_x += m * (base or 0)
        # Weight the baseline only over baseline-bearing minutes: rows with
        # base None/0 (unresolved goal or blank Baseline_CPH_2025) add nothing
        # to the numerator and must not sit in the denominator — that would drag
        # the blended baseline down and OVERSTATE the improvement. Mirrors the
        # compute_breakdown_metrics / _resolve_grain_cph baseline-denominator fix.
        if (base or 0) > 0:
            baseline_minutes += m
    if minutes <= 0:
        return None
    cph_actual = charts / (minutes / 60.0)
    # cph_actual stays over total minutes (the real worked rate); only the
    # baseline blend switches to baseline-bearing minutes.
    blended_baseline = (base_min_x / baseline_minutes) if baseline_minutes > 0 else None
    if not blended_baseline or blended_baseline <= 0:
        return None
    return (cph_actual - blended_baseline) / blended_baseline


def _aggregate_mrm_aging(mrm_inventory: dict | None) -> dict | None:
    """Roll up MRM inventory aging to a single (snapshot, total_open,
    at-or-over-SLA share) record. None when no MRM rows.

    The 2026-08 feed refresh renamed the aging split to `Total_Under_SLA` /
    `Total_AtOrOver_SLA` and moved the threshold into a per-row `SLA_Days`.
    Reading the retired `Total_Over_20d` produced a hard zero, so this
    surface published "0% aged" while 872,555 of 1,338,102 open charts —
    65% — were at or over SLA. The share is denominator-weighted from the
    counts, never averaged across rows.

    `slaDays` / `slaLabel` carry the threshold the feed actually states.
    Callers writing prose MUST use `slaLabel` instead of hardcoding "20
    days": if a future refresh changes the threshold, the sentence changes
    with it rather than describing the wrong thing under the old wording.
    """
    if not mrm_inventory or not mrm_inventory.get("rows"):
        return None
    rows = mrm_inventory["rows"]
    total_open = sum(r.get("Total_Open", 0) or 0 for r in rows)
    if total_open <= 0:
        return None
    over_sla = sum(r.get("Total_AtOrOver_SLA", 0) or 0 for r in rows)
    under_sla = sum(r.get("Total_Under_SLA", 0) or 0 for r in rows)
    sla_days = mrm_inventory.get("sla_days")
    return {
        "snapshotDate": mrm_inventory.get("latest_snapshot"),
        "totalOpen": int(total_open),
        "totalUnderSla": int(under_sla),
        "totalAtOrOverSla": int(over_sla),
        # Compatibility aliases — the published key names predate the feed
        # rename and are consumed by the insight/action rules below.
        "totalOver20d": int(over_sla),
        "pctOver20d": over_sla / total_open if total_open else 0.0,
        "slaDays": sla_days,
        "slaDaysUniform": bool(mrm_inventory.get("sla_days_uniform")),
        "slaLabel": (f"{sla_days} days" if sla_days is not None
                     else "the feed's SLA"),
    }


def _commitments_near_deadline(
    pulse_cards: list[dict] | None,
    today_str: str,
) -> list[dict]:
    """For O30 rule #11: nested commitments with <30 days to deadline AND
    <80% complete. Pulled off the pulse cards (which already carry the
    nested grain calc + deadlines)."""
    today = _parse_iso(today_str)
    if today is None:
        return []
    out: list[dict] = []
    for c in pulse_cards or []:
        for r in c.get("nestedRows") or []:
            deadline = _parse_iso(r.get("completionDeadline"))
            if not deadline:
                continue
            days_to = (deadline - today).days
            pace = r.get("pacePct", 0) or 0
            if days_to < 30 and pace < 0.80:
                out.append({
                    "client": c.get("standardizedClient"),
                    "segment": r.get("segment"),
                    "programBucket": r.get("programBucket"),
                    "daysTo": days_to,
                    "pacePct": pace,
                })
    return out


# ============================================================================
# EXECUTIVE SUMMARY v2 — leadership alarm-panel signals (2026-06-23)
# Three commitment-based exposure signals, computed from the Pulse cards +
# capacity strip (read-only — never perturbs the reconciled KPI aggregates):
#   1. Portfolio Dependency   — "How concentrated is our book?"
#   2. Deadline Concentration — "When does the risk arrive?"
#   3. Capacity Utilization   — "Can we finish the committed work?"
# All three are pure visibility/exposure (D-19 clean): no assignment, no
# ownership, no actuals dependency for #1/#2. Anchors validated against
# Post_TrustSprint2_Mapping_and_ExecSummary_v2.md on 2026-06-23 (post-
# Housecalls-bridge): Portfolio matches exactly (UHC 44.0% / top-3 70.4% /
# KA 86.1%); Deadline + Capacity drifted off the doc's pre-bridge §2.1/§2.2
# anchors by exactly the 518,036-chart bridge credit (documented in the
# build report). Numbers below recompute live every build — never hardcoded.
# ============================================================================

# Capacity status ladder thresholds (utilization = required ÷ available).
CAPACITY_TIER_ON_TRACK = 1.00   # required at/under run-rate
CAPACITY_TIER_TIGHT = 1.25      # up to +25% lift needed
# above CAPACITY_TIER_TIGHT -> At Risk
DEADLINE_WINDOW_THRESHOLD = 0.90   # tightest contiguous month-window covering >=90%


def _family_key(card: dict) -> str:
    """Family label for portfolio aggregation: the Group, falling back to the
    StandardizedClient when a card carries no Group (mirrors the Key Accounts
    rollup, client_pulse `c.get("group") or c["standardizedClient"]`), so
    ungrouped cards form singleton families instead of collapsing into one
    bogus empty bucket."""
    return card.get("group") or card.get("standardizedClient") or "(unmapped)"


def _fmt_month(ym: str) -> str:
    """'2027-01' -> \"Jan '27\" (executive-readable, locale-free)."""
    months = ("", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    try:
        y, m = ym.split("-")
        return f"{months[int(m)]} '{y[2:]}"
    except (ValueError, IndexError):
        return ym


def compute_portfolio_dependency(cards: list[dict] | None) -> dict | None:
    """Priority 1 — commitment-based family concentration. Answers "how
    concentrated is our book?" No actuals dependency: aggregates
    `commitmentOnshore` by family (Group, with StandardizedClient fallback)."""
    if not cards:
        return None
    total = sum(c.get("commitmentOnshore", 0) or 0 for c in cards)
    if total <= 0:
        return None
    by_family: dict[str, float] = defaultdict(float)
    ka_commit = 0.0
    for c in cards:
        v = c.get("commitmentOnshore", 0) or 0
        by_family[_family_key(c)] += v
        if c.get("isKeyAccount"):
            ka_commit += v
    ranked = sorted(by_family.items(), key=lambda kv: kv[1], reverse=True)
    top1_name, top1_val = ranked[0]
    return {
        "totalCommitment": total,
        "familyCount": len(ranked),
        "topFamilyName": top1_name,
        "topFamilyPct": top1_val / total,
        "top3Pct": sum(v for _, v in ranked[:3]) / total,
        "top5Pct": sum(v for _, v in ranked[:5]) / total,
        "keyAccountsPct": ka_commit / total,
        "topFamilies": [(n, v / total) for n, v in ranked[:3]],
    }


def compute_deadline_concentration(cards: list[dict] | None, today_str: str) -> dict | None:
    """Priority 2 — remaining committed volume by completion-deadline month
    (season grain). Answers "when does the risk arrive?" Remaining volume
    only; no rate assumptions. Clamps remaining per season (>=0), so the
    denominator is the season-grain remaining total (>= the strip's toCode,
    which clamps once at the aggregate)."""
    if not cards:
        return None
    by_month: dict[str, float] = defaultdict(float)
    no_deadline = 0.0
    for c in cards:
        for r in c.get("nestedRows") or []:
            rem = max(0.0, (r.get("commitmentOnshore") or 0.0) - (r.get("seasonToDate") or 0.0))
            if rem <= 0:
                continue
            dl = r.get("completionDeadline")
            if not dl:
                no_deadline += rem
                continue
            by_month[dl[:7]] += rem
    total = sum(by_month.values()) + no_deadline
    if total <= 0 or not by_month:
        return None

    months_sorted = sorted(by_month.items())  # YYYY-MM strings sort chronologically
    peak_month, peak_val = max(by_month.items(), key=lambda kv: kv[1])

    # Tightest contiguous month-window covering >= DEADLINE_WINDOW_THRESHOLD of
    # remaining volume (zero-remaining months between non-zero ones are simply
    # absent from the list, so "Dec'26->Mar'27" reads as one window even though
    # Feb carries nothing). Min length, ties -> larger cumulative share.
    vals = [v for _, v in months_sorted]
    n = len(vals)
    target = DEADLINE_WINDOW_THRESHOLD * total
    best = None  # (length, -cumulative, i, j)
    for i in range(n):
        s = 0.0
        for j in range(i, n):
            s += vals[j]
            if s >= target:
                cand = (j - i, -s, i, j)
                if best is None or cand < best:
                    best = cand
                break
    if best is not None:
        _len, _negs, wi, wj = best
        window = {
            "startMonth": months_sorted[wi][0],
            "endMonth": months_sorted[wj][0],
            "pct": -_negs / total,
        }
    else:
        window = None

    # Visible bars: months carrying >= 1% of remaining (chronological). Smaller
    # months roll into an "earlier / other" remainder note.
    visible = [(m, v) for m, v in months_sorted if v / total >= 0.01]
    visible_sum = sum(v for _, v in visible)
    return {
        "totalRemaining": total,
        "noDeadline": no_deadline,
        "peakMonth": peak_month,
        "peakPct": peak_val / total,
        "window": window,
        "months": [(m, v, v / total) for m, v in visible],
        "otherPct": (total - visible_sum) / total,
    }


def _forecast_band(forecast_pct: float) -> tuple[str, str]:
    """Exec headline Forecast badge band (PB.2-gated truth table; extracted
    verbatim from the former inline ladder — behavior-preserving):
    ≥1.05 Surplus · ≥0.98 On Track · ≥0.92 Monitor · ≥0.80 Behind ·
    else At Risk. Returns (label, color)."""
    if forecast_pct >= 1.05:
        return "Surplus", HEADLINE_STATUS_COLOR["Ahead"]
    if forecast_pct >= 0.98:
        return "On Track", HEADLINE_STATUS_COLOR["On Track"]
    if forecast_pct >= 0.92:
        return "Monitor", HEADLINE_STATUS_COLOR["Monitor"]
    if forecast_pct >= 0.80:
        return "Behind", HEADLINE_STATUS_COLOR["Behind"]
    return "At Risk", HEADLINE_STATUS_COLOR["At Risk"]


def compute_capacity_utilization(capacity: dict | None, today_str: str) -> dict | None:
    """Priority 3 — stable single-horizon utilization. Answers "can we finish
    the committed work?" Required = To-Code / working days to a horizon;
    Available = trailing-window coding run-rate (both from the Pulse capacity
    strip). Single-horizon only — NOT per-season summed (that figure swings
    with deadline consolidation). Published as a directional band across three
    horizons; the headline is the year-end horizon."""
    if not capacity:
        return None
    available = capacity.get("dailyRate") or 0.0
    to_code = capacity.get("toCode") or 0.0
    today = _parse_iso(today_str)
    if available <= 0 or to_code <= 0 or today is None:
        return None

    horizons = [
        ("year-end", date(today.year, 12, 31)),
        (f"Jan {today.year + 1}", date(today.year + 1, 1, 31)),
        (f"Mar {today.year + 1}", date(today.year + 1, 3, 31)),
    ]
    band = []
    headline = None
    for label, end in horizons:
        wd = _working_days_in_range(today, end)
        if wd <= 0:
            continue
        required = to_code / wd
        entry = {
            "label": label,
            "horizon": end.isoformat(),
            "workingDays": wd,
            "required": required,
            "util": required / available,
        }
        band.append(entry)
        if label == "year-end":
            headline = entry  # year-end single-horizon (the headline anchor)
    # The headline + prose are year-end framed ("clear by year-end"). If no
    # working days remain to year-end (a late-December weekend build), that
    # framing is undefined — omit the section rather than silently relabel a
    # later horizon as "year-end".
    if headline is None:
        return None

    util = headline["util"]
    if util <= CAPACITY_TIER_ON_TRACK:
        tier = "On Track"
    elif util <= CAPACITY_TIER_TIGHT:
        tier = "Tight"
    else:
        tier = "At Risk"
    # "Tight" has no own color key — alias to Monitor's amber (per design:
    # reuse HEADLINE_STATUS_COLOR, don't introduce a new color).
    tier_color = HEADLINE_STATUS_COLOR["Monitor" if tier == "Tight" else tier]
    return {
        "available": available,
        "toCode": to_code,
        "rateWindowBdays": capacity.get("rateWindowBdays"),
        "estDaysToClear": capacity.get("estDaysToClear"),
        "headline": headline,
        "band": band,
        "tier": tier,
        "tierColor": tier_color,
    }


def compute_downstream_demand(cards: list[dict] | None, og_engine: dict | None) -> dict | None:
    """O-G portfolio downstream-demand estimate (Phase A) — "how much N&U / QA /
    NPI work will the remaining committed coding generate?" Demand + confidence
    ONLY. No E2E health verdict (deferred — a keeping-up signal is not trustworthy
    on feed-stale data). Read-only off the Pulse cards + ratio engine."""
    if not cards or not og_engine:
        return None
    import og_ratios
    per_stream: dict = {"N&U": 0.0, "PercentQA": 0.0, "NPI": 0.0}        # remaining-coding basis
    per_stream_full: dict = {"N&U": 0.0, "PercentQA": 0.0, "NPI": 0.0}   # full committed-season basis
    per_stream_done: dict = {"N&U": 0.0, "PercentQA": 0.0, "NPI": 0.0}   # completed to date
    confs: list[str] = []
    evaluated = 0
    for c in cards:
        bucket, py = og_ratios.dominant_cell(c)
        if not bucket:
            continue
        # Only aggregate streams the client is actually committed to (per the
        # commitment-file scope markers): N&U / PercentQA via QA_Type, NPI via
        # NPI_Flag. An out-of-scope stream contributes no downstream demand.
        scope = og_ratios.streams_in_scope(c)
        demand = og_ratios.demand_for_card(
            og_engine, c["standardizedClient"], c.get("group") or c["standardizedClient"],
            bucket, py, c.get("commitmentOnshore") or 0, c.get("seasonToDate") or 0)
        card_has = False
        for stream, d in demand.items():
            if stream not in scope:
                continue
            per_stream[stream] += d["expectedRemaining"]
            per_stream_full[stream] += d["expectedFullSeason"]
            per_stream_done[stream] += d["actualCompleted"]
            confs.append(d["confidence"])
            card_has = True
        if card_has:
            evaluated += 1
    if evaluated == 0:
        return None
    empirical = per_stream["N&U"] + per_stream["NPI"]   # empirically-derived core
    planned_qa = per_stream["PercentQA"]                  # planned-basis (observed feed-incomplete)
    full_total = sum(per_stream_full.values())
    done_total = sum(per_stream_done.values())
    feed = og_engine.get("feedMax", {}).get("N&U")
    _verdicts = og_engine.get("verdicts") or {}
    return {
        "byStream": per_stream,
        "byStreamFull": per_stream_full,     # full committed-season expected demand
        "byStreamDone": per_stream_done,     # completed to date
        "totalFullSeason": full_total,
        "totalCompleted": done_total,
        "totalToComplete": max(0.0, full_total - done_total),
        "totalEmpirical": empirical,
        "plannedQA": planned_qa,
        "total": empirical + planned_qa,
        "confidence": og_ratios.worst_confidence(confs),
        "feedMax": feed,
        "evaluatedClients": evaluated,
        # Phase B — portfolio E2E cascade-health verdict (queue-aging). On stale
        # feeds this is Cannot Evaluate (with reasoning); on fresh feeds it is
        # On Track / Tight / At Risk.
        "verdict": _verdicts.get("portfolio"),
        # Clarity Sprint P3 (feed-health) — the downstream-queue inventory
        # snapshot date + its staleness live on the PARENT verdicts dict, not
        # the portfolio rollup. Forward them so a Cannot-Evaluate verdict can
        # state WHICH feed is stale, HOW stale, and what refresh re-activates
        # scoring. Visibility only (D-19) — no workflow.
        "feedSnapshot": _verdicts.get("snapshot"),
        "feedStalenessDays": _verdicts.get("stalenessDays"),
        "grayThresholdDays": og_ratios.STALENESS_GRAY_DAYS,
    }


# E2E verdict -> color (reuse the locked headline status palette).
VERDICT_COLOR = {
    "On Track": HEADLINE_STATUS_COLOR["On Track"],
    "Tight": HEADLINE_STATUS_COLOR["Monitor"],
    "At Risk": HEADLINE_STATUS_COLOR["At Risk"],
    "Cannot Evaluate": HEADLINE_STATUS_COLOR["Awaiting"],
}


def build_exec_summary_dashboard_data(
    monthly: dict,             # current-month entry from dashboard["months"]
    quarterly: dict,           # dashboard["quarter"]
    pulse_data: dict | None,   # dashboard["pulse"]
    qa_data: dict | None,      # dashboard["qa"]
    actuals: list[dict],
    mrm_inventory: dict | None,
    resolver,
    today_str: str,
    actuals_data_through: str | None = None,
    goals_path: str | Path | None = None,
    calendar_today_str: str | None = None,
    og_engine: dict | None = None,
) -> dict:
    """Single entry point for the Executive Summary tab.

    `today_str` is data-relative (max actuals StatusDate) and drives ALL
    metric math — unchanged. `calendar_today_str` is the wall-clock build
    date, used ONLY by the confidence caveats so the staleness caveats
    (#1 inventory age, #2 actuals age) measure real age. Historically the
    call site passed today_str for both, which made caveat #2 structurally
    unable to fire (today - today > 1 is never true). Falls back to
    today_str when None (legacy entry points unchanged).
    """
    # ----- Period bounds -----
    if not monthly:
        return {
            "metadata": {"today": today_str, "available": False},
            "headline": {"narrative": "Monthly tracker data unavailable.",
                         "monthBadge": {}, "quarterBadge": {}, "forecastBadge": {}},
            "waterfalls": {"month": None, "qtd": None},
            "insights": [], "dataQuality": [],
            "actionItems": {"items": [], "placeholder": ACTION_PLACEHOLDER_TEXT},
            "caveats": [],
        }
    pace = monthly["pace"]
    month_key = monthly["monthKey"]
    yr, mo = int(month_key[:4]), int(month_key[5:7])
    if mo == 12:
        last_day = date(yr + 1, 1, 1) - timedelta(days=1)
    else:
        last_day = date(yr, mo + 1, 1) - timedelta(days=1)
    month_start = date(yr, mo, 1)
    today = _parse_iso(today_str) or execution_clock.execution_date()
    month_end_for_filter = min(today, last_day).isoformat()

    # QTD bounds (entire active quarter, not just MTD)
    qtr_first_month = quarterly["monthSummary"][0]["monthKey"]
    qtr_last_month = quarterly["monthSummary"][-1]["monthKey"]
    qtr_yr, qtr_mo = int(qtr_first_month[:4]), int(qtr_first_month[5:7])
    qtr_start = date(qtr_yr, qtr_mo, 1)
    qtr_yr_e, qtr_mo_e = int(qtr_last_month[:4]), int(qtr_last_month[5:7])
    if qtr_mo_e == 12:
        qtr_end = date(qtr_yr_e + 1, 1, 1) - timedelta(days=1)
    else:
        qtr_end = date(qtr_yr_e, qtr_mo_e + 1, 1) - timedelta(days=1)
    qtr_end_for_filter = min(today, qtr_end).isoformat()

    # ----- Historical-mix window: trailing-90 from today, fallback season-to-date -----
    if actuals:
        min_dt_str = min((r.get("StatusDate") or "") for r in actuals if r.get("StatusDate"))
        min_dt = _parse_iso(min_dt_str) or qtr_start
    else:
        min_dt = qtr_start
    hist_start_month, hist_end_month = _historical_window_bounds(today, min_dt, month_start)
    hist_start_qtr, hist_end_qtr = _historical_window_bounds(today, min_dt, qtr_start)
    hist_rows_month = _filter_rows_for_period(
        actuals, hist_start_month.isoformat(), hist_end_month.isoformat()
    )
    hist_rows_qtr = _filter_rows_for_period(
        actuals, hist_start_qtr.isoformat(), hist_end_qtr.isoformat()
    )

    # ----- Period actuals (Month MTD; QTD up to today) -----
    month_rows = _filter_rows_for_period(actuals, month_start.isoformat(), month_end_for_filter)
    qtr_rows = _filter_rows_for_period(actuals, qtr_start.isoformat(), qtr_end_for_filter)

    # ----- Two-layer bridges (Option C, VH approved 2026-07-05) -----
    # Replaces the legacy compute_waterfall decomposition in the rendered
    # Exec Summary. The dict keys under "waterfalls" are retained so the
    # narrative-key contract (5.D / 5.I) survives; the inner value dicts are
    # the bridge shape locked in Code/_waterfall_design_lock_test.py.
    _month_bridge_label = f"{monthly.get('label', month_key)} (MTD)"
    _qtd_bridge_label = f"{quarterly.get('label', '')} (QTD)"
    waterfall_month = compute_two_layer_bridge(
        month_rows, hist_rows_month, resolver,
        volume_goal=pace["goal"],
        working_days_in_period=pace["workingDaysTotal"],
        working_days_elapsed=pace.get("workingDaysElapsed"),
        period_label=_month_bridge_label,
        goal_state=pace.get("goalState"),
    )
    waterfall_qtd = compute_two_layer_bridge(
        qtr_rows, hist_rows_qtr, resolver,
        volume_goal=quarterly["goal"],
        working_days_in_period=quarterly["workingDaysTotal"],
        working_days_elapsed=quarterly.get("workingDaysElapsed"),
        period_label=_qtd_bridge_label,
        goal_state=quarterly.get("goalState"),
    )

    # ----- Season age — commitment-driven when Pulse cards exist -----
    # Phase 5 design constraint #1: the volatility caveat is about the
    # *commitment* season (10-month windows ending Q1 2027), not the
    # current-month progression. Phase 6 (b) factored the calculation into
    # `client_pulse.compute_commitment_weighted_age` so the same value
    # drives both this caveat AND the Forecast-badge early-season suffix.
    # Helper returns None when no cards have positive commitment + working
    # days; we fall back to current-month progression in that case (legacy
    # entry point preservation — same threshold, same trigger semantics).
    import client_pulse as _cp_age
    pulse_cards_for_age = pulse_data["cards"] if pulse_data else []
    weighted_age = _cp_age.compute_commitment_weighted_age(pulse_cards_for_age)
    if weighted_age is not None:
        season_age_pct = weighted_age
    else:
        wd_total = pace.get("workingDaysTotal", 0) or 0
        wd_elapsed = pace.get("workingDaysElapsed", 0) or 0
        season_age_pct = (wd_elapsed / wd_total) if wd_total > 0 else 0.0
    # Season age in DAYS for caveat #4 ("QA target derived from early-season
    # live ratio"). The original input was (today - month_start).days — i.e.
    # CURRENT-MONTH age — which is < 30 on all but the last day of 31-day
    # months, so the caveat fired essentially forever (caveat fatigue on the
    # same banner that carries the mock-data warning). The live ratio is
    # derived from the actuals history, so its stability scales with how
    # much actuals history exists: measure days since the earliest actuals
    # StatusDate. Falls back to the legacy month-age when actuals are absent.
    if actuals:
        try:
            _earliest = min(r["StatusDate"] for r in actuals if r.get("StatusDate"))
            season_age_days = (today - datetime.strptime(_earliest, "%Y-%m-%d").date()).days
        except (ValueError, TypeError):
            season_age_days = (today - month_start).days
    else:
        season_age_days = (today - month_start).days

    # ----- Cross-cutting metrics for insights / actions -----
    match_rate = _compute_match_rate(actuals, resolver)
    cph_vs_baseline = _compute_cph_vs_baseline_pct(actuals, resolver, month_key)
    mrm_aging = _aggregate_mrm_aging(mrm_inventory)
    pulse_kpis = pulse_data["kpis"] if pulse_data else None
    pulse_cards_all_count = (pulse_data["metadata"].get("totalCardsAll") if pulse_data else 0)
    qa_kpis = qa_data.get("kpis") if qa_data else None

    # Compute "QA over capacity for X working days" — simple approx using the
    # qa daily metrics if present. Conservative: count days where capacity
    # util > 1.05.
    qa_over_days = 0
    if qa_data is not None:
        for entry in qa_data.get("daily", []) or []:
            util = entry.get("capacityUtilPct") or 0
            if util > 1.05:
                qa_over_days += 1

    forecast_total = pace.get("projected", 0) or 0
    forecast_goal = pace.get("goal", 0) or 0
    forecast_band = "±5%" if season_age_pct > 0.50 else "±10%"

    pulse_cards_full = []  # full all_cards list, for action-items #1/#2 selection
    if pulse_data is not None:
        pulse_cards_full = pulse_data["cards"]
    near_deadline = _commitments_near_deadline(pulse_cards_full, today_str)

    # ----- Executive Summary v2 alarm-panel signals (read-only off Pulse) -----
    portfolio_dependency = compute_portfolio_dependency(pulse_cards_full)
    deadline_concentration = compute_deadline_concentration(pulse_cards_full, today_str)
    capacity_utilization = compute_capacity_utilization(
        pulse_data.get("capacity") if pulse_data else None, today_str
    )
    # O-G downstream demand (Phase A) — demand estimate + confidence only.
    # The E2E health VERDICT is intentionally NOT computed here: on feed-stale
    # data it would be a lag artifact, so it is deferred (Trust First).
    # Source/work-type components are calculated inside Client Pulse before any
    # client aggregation.  Reuse that exact semantic summary so Exec and
    # Capacity cannot regress to the former client-card denominator.
    downstream_demand = ((pulse_data or {}).get("ogDemandSummary")
                         or compute_downstream_demand(pulse_cards_full, og_engine))

    insights = evaluate_insight_rules(
        quarter_pace=quarterly,
        month_pace=pace,
        cph_vs_baseline_pct=cph_vs_baseline,
        pulse_kpis=pulse_kpis,
        qa_kpis=qa_kpis,
        qa_capacity_over_days=qa_over_days,
        mrm_aging=mrm_aging,
        match_rate=match_rate,
        commitments_near_deadline=near_deadline,
        npi_data=None,  # NPI throughput vs open not surfaced in current data
        forecast_total=forecast_total,
        forecast_goal=forecast_goal,
        season_age=season_age_pct,
    )
    insights_render, dq_notes = filter_insights_for_render(insights)

    actions = evaluate_action_items(
        pulse_cards=pulse_cards_full,
        pulse_kpis=pulse_kpis,
        forecast_total=forecast_total,
        forecast_goal=forecast_goal,
        working_days_remaining=pace.get("workingDaysRemaining", 0),
        daily_required=pace.get("dailyRequired", 0) or 0,
        daily_rate=pace.get("dailyRate", 0) or 0,
        qa_capacity_over_days=qa_over_days,
        qa_capacity_util=(qa_kpis.get("capacityUtilPct") if qa_kpis else None),
        mrm_aging=mrm_aging,
        mrm_aging_prior=None,  # prior-week MRM not retained in current data
        match_rate=match_rate,
    )
    top_actions = select_top_action_items(actions, n=3)

    # Mock-data detection (if path supplied)
    mock_detected = None
    if goals_path is not None:
        mock_detected = detect_mock_data_in_goals(goals_path)

    caveats = evaluate_caveats(
        inventory_snapshot=(mrm_inventory.get("latest_snapshot") if mrm_inventory else None),
        actuals_data_through=actuals_data_through or today_str,
        # Wall-clock anchor: staleness caveats measure real age, not
        # age-relative-to-the-possibly-stale-data-itself.
        today_str=calendar_today_str or today_str,
        match_rate=match_rate,
        season_age_days=season_age_days,
        season_age_pct=season_age_pct,
        mock_data_detected=mock_detected,
    )

    # ----- Headline narrative + badges -----
    narrative = generate_headline_narrative(pace, quarterly, season_age_pct)

    month_badge = {
        "label": pace.get("statusLabel", ""),
        "color": pace.get("statusColor", "#7D7F81"),
    }
    quarter_badge = {
        "label": quarterly.get("statusLabel", ""),
        "color": quarterly.get("statusColor", "#7D7F81"),
    }
    forecast_pct = (forecast_total / forecast_goal) if forecast_goal > 0 else 0
    f_label, f_color = _forecast_band(forecast_pct)
    forecast_badge = {
        "label": f"{f_label} ({forecast_band})",
        "color": f_color,
        "pct": forecast_pct,
    }

    return {
        "metadata": {
            "today": today_str,
            "available": True,
            "currentMonth": month_key,
            "monthLabel": monthly.get("label", month_key),
            "quarterLabel": quarterly.get("label", quarterly.get("key", "")),
            "actualsDataThrough": actuals_data_through or today_str,
            "seasonAgePct": season_age_pct,
            "seasonAgeDays": season_age_days,
            "matchRate": match_rate,
            "mockDetected": mock_detected,
            "totalPulseCards": pulse_cards_all_count,
        },
        "headline": {
            "narrative": narrative,
            "monthBadge": month_badge,
            "quarterBadge": quarter_badge,
            "forecastBadge": forecast_badge,
        },
        "waterfalls": {
            "month": waterfall_month,
            "qtd": waterfall_qtd,
            "monthNarrative": _two_layer_narrative_sentence(
                _month_bridge_label, waterfall_month
            ),
            "qtdNarrative": _two_layer_narrative_sentence(
                _qtd_bridge_label, waterfall_qtd
            ),
            "monthInterpretive": _two_layer_interpretive(waterfall_month),
            "qtdInterpretive": _two_layer_interpretive(waterfall_qtd),
        },
        "portfolioDependency": portfolio_dependency,
        "deadlineConcentration": deadline_concentration,
        "capacityUtilization": capacity_utilization,
        "downstreamDemand": downstream_demand,
        "insights": insights_render,
        # Wave 3 — the Mix-vs-Plan companion. Built from the Pulse layer's own
        # Coding Type mix result so this panel and `coding_type_mix.csv`
        # cannot drift apart.
        "codingTypeMix": build_coding_type_mix_companion(pulse_data),
        "dataQuality": dq_notes,
        "actionItems": {
            "items": top_actions,
            "totalEvaluated": len(actions),
            "placeholder": ACTION_PLACEHOLDER_TEXT,
        },
        "caveats": caveats,
    }


# ============================================================================
# RENDERING
# ============================================================================

EXEC_SUMMARY_CSS = """
        /* Executive Summary tab — Phase 5 */
        .exec-headline {
            background: var(--bg-card); border: 1px solid var(--border);
            border-radius: 12px; padding: 18px 22px; margin-bottom: 16px;
            box-shadow: 0 2px 6px rgba(0,0,0,0.04);
        }
        .exec-narrative {
            font-size: 16px; font-weight: 600; color: var(--text-primary);
            line-height: 1.5; margin-bottom: 12px;
        }
        .exec-badge-row {
            display: flex; gap: 12px; flex-wrap: wrap; align-items: center;
            margin-top: 8px;
        }
        .exec-badge {
            padding: 6px 14px; border-radius: 16px;
            font-size: 11px; font-weight: 700;
            text-transform: uppercase; letter-spacing: 0.5px;
            color: white;
        }
        .exec-badge-label {
            font-size: 10px; color: var(--text-muted);
            text-transform: uppercase; letter-spacing: 0.4px;
            margin-right: 4px;
        }
        .exec-asof {
            font-size: 11px; color: var(--text-muted); margin-top: 12px;
        }
        .exec-caveats {
            background: #FFF8E1; border-left: 4px solid #E4B300;
            border-radius: 6px; padding: 10px 14px; margin-bottom: 16px;
        }
        .exec-caveats.has-mock {
            background: #FCE4E4; border-left-color: #FF612B;
        }
        .exec-caveats-title {
            font-size: 11px; font-weight: 700; text-transform: uppercase;
            letter-spacing: 0.4px; color: #7A5C00; margin-bottom: 6px;
        }
        .exec-caveat-item {
            font-size: 12px; color: var(--text-primary); margin: 4px 0;
        }
        .exec-section {
            background: var(--bg-card); border: 1px solid var(--border);
            border-radius: 12px; padding: 18px 22px; margin-bottom: 16px;
        }
        .exec-section-title {
            font-size: 13px; font-weight: 700; text-transform: uppercase;
            letter-spacing: 0.5px; color: var(--uhc-blue); margin-bottom: 12px;
        }
        .exec-waterfall-narrative {
            font-size: 12px; color: var(--text-primary);
            margin-bottom: 8px; line-height: 1.45;
        }
        .exec-waterfall-interpretive {
            font-size: 11px; color: var(--text-muted);
            font-style: italic; margin-top: 8px;
        }
        /* Seven 60px columns plus gaps cannot fit a 375px viewport, and an
           unwrapped flex row pushed documentElement.scrollWidth past
           clientWidth — the whole page scrolled sideways because of this one
           chart. Scroll the wide content inside its own container, the same
           pattern the nested Pulse table already uses on mobile. The
           waterfall itself is unchanged: same columns, same widths, same
           values. */
        .exec-waterfall-chart {
            display: flex; gap: 8px; align-items: flex-end;
            padding: 16px 0 4px 0; min-height: 200px;
            border-bottom: 1px solid var(--border);
            overflow-x: auto;
        }
        .exec-bar-col {
            flex: 1 0 60px; display: flex; flex-direction: column;
            align-items: center; min-width: 60px;
        }
        .exec-bar {
            width: 100%; min-height: 2px; border-radius: 2px 2px 0 0;
            transition: height 0.3s;
        }
        .exec-bar.plan       { background: #4B6CB7; }
        .exec-bar.actual     { background: #002677; }
        .exec-bar.pos        { background: #15A796; }
        .exec-bar.neg        { background: #FF612B; }
        .exec-bar-label {
            font-size: 9px; text-align: center; padding-top: 4px;
            text-transform: uppercase; letter-spacing: 0.3px;
            color: var(--text-muted); font-weight: 600;
        }
        .exec-bar-value {
            font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; font-size: 11px;
            font-weight: 700; padding-top: 2px; color: var(--text-primary);
        }
        .exec-bar-pct {
            font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; font-size: 9px;
            font-weight: 600; color: var(--text-muted);
            min-height: 11px; line-height: 11px; padding-top: 1px;
            white-space: nowrap; text-align: center;
        }
        /* Wave 3 — Mix-vs-Plan companion. Wide content scrolls inside its
           own container so the page body never scrolls sideways (same rule
           the waterfall chart now uses). */
        /* U-5 (Checkpoint C): scroll-shadow cue while columns are off-screen
           and a sticky first column (Coding Type) so a scrolled row keeps
           its label. CSS only — no markup or number changes. */
        .exec-mix-scroll {
            overflow-x: auto; margin-top: 10px; position: relative;
            background:
                linear-gradient(to right, var(--bg-card) 30%, rgba(255,255,255,0)) left/40px 100% no-repeat,
                linear-gradient(to left, var(--bg-card) 30%, rgba(255,255,255,0)) right/40px 100% no-repeat,
                radial-gradient(farthest-side at 0 50%, rgba(0,38,119,.28), rgba(0,38,119,0)) left/18px 100% no-repeat,
                radial-gradient(farthest-side at 100% 50%, rgba(0,38,119,.28), rgba(0,38,119,0)) right/18px 100% no-repeat;
            background-attachment: local, local, scroll, scroll;
        }
        .exec-mix-table { width: 100%; border-collapse: collapse; font-size: 12px; }
        .exec-mix-table th {
            text-align: left; padding: 6px 8px; border-bottom: 2px solid var(--border);
            font-size: 10px; text-transform: uppercase; letter-spacing: 0.4px;
            color: var(--text-muted); white-space: nowrap;
        }
        .exec-mix-table td { padding: 6px 8px; border-bottom: 1px solid var(--border); }
        .exec-mix-table th:first-child, .exec-mix-table td:first-child {
            position: sticky; left: 0; z-index: 1; background: var(--bg-card);
            box-shadow: inset -1px 0 0 var(--border);
        }
        /* the provenance note under a goal CPH may wrap instead of widening the column */
        .exec-mix-table td .exec-bridge-sub { white-space: normal; min-width: 220px; max-width: 360px; }
        /* Below tablet width the sticky first column would cover the long
           note cells at maximum scroll; let it scroll with the row instead. */
        @media (max-width: 768px) {
            .exec-mix-table th:first-child, .exec-mix-table td:first-child { position: static; box-shadow: none; }
        }
        .exec-mix-table td.num, .exec-mix-table th.num {
            font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
            text-align: right; white-space: nowrap;
        }
        .exec-mix-unavailable { color: var(--text-muted); font-style: italic; }
        .exec-mix-callout {
            font-size: 12px; color: var(--text-primary); line-height: 1.5;
            background: var(--bg-tertiary); border-left: 3px solid #63666A;
            padding: 8px 12px; margin: 10px 0;
        }
        .exec-recon-note {
            font-size: 10px; color: var(--text-muted);
            margin-top: 6px; text-align: right; font-style: italic;
        }
        .exec-bar.zero { background: #B7B9BB; }
        .exec-bridge-frame {
            display: flex; flex-wrap: wrap; gap: 8px; margin: 10px 0 14px;
        }
        .exec-bridge-frame-item {
            flex: 1 1 150px; background: #F7F7F7; border: 1px solid #E3E3E3;
            border-radius: 6px; padding: 8px 10px;
        }
        .exec-bridge-frame-item span {
            display: block; font-size: 11px; color: var(--text-muted);
            margin-bottom: 2px;
        }
        .exec-bridge-frame-item strong {
            font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
            font-size: 16px; color: var(--text-primary);
        }
        .exec-bridge-sub {
            font-size: 10px; color: var(--text-muted); margin-top: 2px;
        }
        .exec-bridge-scope {
            font-size: 10px; color: var(--text-muted);
            margin-top: 6px; text-align: right; font-style: italic;
        }
        .exec-bridge-unavailable {
            margin: 10px 0; padding: 10px 12px; background: #F4F4F4;
            border-left: 3px solid #7D7F81; font-size: 12px;
        }
        .exec-bridge-residual-warning {
            margin-top: 8px; padding: 8px 10px; background: #FCEBE6;
            border-left: 3px solid #7A1F0E; color: #7A1F0E; font-size: 12px;
        }
        .exec-bridge-notes {
            font-size: 11px; color: var(--text-muted); margin-top: 8px;
        }
        .exec-bridge-notes div { margin: 3px 0; }
        .exec-insight {
            display: flex; gap: 10px; align-items: flex-start;
            padding: 10px 12px; border-radius: 8px; margin: 6px 0;
            font-size: 12px; line-height: 1.4;
        }
        .exec-insight.flag {
            background: #FCEBE6; border-left: 4px solid #FF612B;
        }
        .exec-insight.inform {
            background: #E8F4FA; border-left: 4px solid #4B6CB7;
        }
        .exec-insight-icon {
            font-weight: 700; font-size: 14px;
        }
        .exec-insight-icon.flag { color: #FF612B; }
        .exec-insight-icon.inform { color: #4B6CB7; }
        .exec-insight-title {
            font-weight: 700; color: var(--text-primary); margin-bottom: 2px;
        }
        .exec-action {
            background: var(--bg-tertiary); border: 1px solid var(--border);
            border-radius: 8px; padding: 10px 14px; margin: 6px 0;
            font-size: 12px; line-height: 1.5;
        }
        .exec-action-num {
            display: inline-block; width: 22px; height: 22px;
            border-radius: 50%; background: var(--uhc-blue); color: white;
            text-align: center; line-height: 22px; font-size: 11px;
            font-weight: 700; margin-right: 8px; vertical-align: middle;
        }
        .exec-action-placeholder {
            font-size: 12px; color: var(--text-muted);
            font-style: italic; padding: 12px; text-align: center;
        }
        .exec-dq-sidebar {
            background: var(--bg-tertiary); border: 1px solid var(--border);
            border-radius: 8px; padding: 8px 12px; margin-top: 10px;
            font-size: 11px; color: var(--text-muted);
        }
        .exec-dq-title {
            font-weight: 700; text-transform: uppercase; letter-spacing: 0.4px;
            color: var(--text-primary); margin-bottom: 4px; font-size: 10px;
        }
        /* Executive Summary v2 — leadership alarm-panel signals */
        .exec-section-title.alarm { display: flex; align-items: center; gap: 10px; }
        .exec-signal {
            font-size: 14px; font-weight: 600; color: var(--text-primary);
            line-height: 1.5; margin: 2px 0 14px 0;
        }
        .exec-signal strong { color: #7A1F0E; }
        .exec-signal strong.level { color: var(--text-primary); }
        .exec-signal .sub { color: var(--text-muted); font-weight: 500; }
        .exec-stat-row { display: flex; gap: 12px; flex-wrap: wrap; margin: 4px 0 6px 0; }
        .exec-stat {
            flex: 1; min-width: 130px; background: var(--bg-tertiary);
            border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px;
        }
        .exec-stat-value {
            font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
            font-size: 24px; font-weight: 700; color: var(--text-primary); line-height: 1.1;
        }
        .exec-stat-value.alarm { color: #7A1F0E; }
        .exec-stat-label {
            font-size: 10px; text-transform: uppercase; letter-spacing: 0.4px;
            color: var(--text-muted); margin-top: 5px;
        }
        .exec-method {
            font-size: 10px; color: var(--text-muted); font-style: italic;
            margin-top: 12px; line-height: 1.4;
        }
        .exec-hbar-list { margin: 6px 0 2px 0; }
        .exec-hbar-row { display: flex; align-items: center; gap: 8px; margin: 4px 0; }
        .exec-hbar-label {
            width: 64px; text-align: right; flex-shrink: 0;
            font-size: 11px; color: var(--text-muted); white-space: nowrap;
        }
        .exec-hbar-track {
            flex: 1; background: var(--bg-tertiary); border-radius: 4px;
            height: 16px; overflow: hidden;
        }
        .exec-hbar-fill { height: 100%; border-radius: 4px; background: #4B6CB7; }
        .exec-hbar-fill.peak { background: #FF612B; }
        .exec-hbar-val {
            width: 52px; text-align: left; flex-shrink: 0;
            font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
            font-size: 11px; font-weight: 700; color: var(--text-primary);
        }
        .exec-band-row {
            display: flex; gap: 10px; flex-wrap: wrap; margin: 8px 0 2px 0;
            font-size: 11px; color: var(--text-muted);
        }
        .exec-band-item { white-space: nowrap; }
        .exec-band-item strong {
            font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
            color: var(--text-primary);
        }
        /* Clarity Sprint — Forward Exposure consolidation (one story, <30s read) */
        .exec-fx-detail {
            font-size: 12px; color: var(--text-primary); line-height: 1.5;
            margin: 7px 0; padding-left: 14px; position: relative;
        }
        .exec-fx-detail::before {
            content: "›"; position: absolute; left: 0; color: var(--text-muted);
            font-weight: 700;
        }
        .exec-fx-detail .sub { color: var(--text-muted); }
        .exec-fx-detail strong { color: var(--text-primary); }
        .exec-verdict-chip {
            display: inline-block; padding: 2px 9px; border-radius: 11px;
            font-size: 11px; font-weight: 700; color: white; line-height: 1.4;
            vertical-align: middle;
        }
        .exec-feedhealth {
            background: #FFF8E1; border-left: 3px solid #E4B300;
            border-radius: 6px; padding: 9px 13px; margin: 8px 0 2px 0;
            font-size: 11px; color: var(--text-primary); line-height: 1.5;
        }
        .exec-feedhealth-title {
            font-size: 10px; font-weight: 700; text-transform: uppercase;
            letter-spacing: 0.4px; color: #7A5C00; margin-bottom: 4px;
        }
        .exec-feedhealth .fh-row { margin: 2px 0; }
        .exec-feedhealth .fh-k { color: var(--text-muted); }
        .exec-details {
            margin-top: 12px; border-top: 1px solid var(--border); padding-top: 8px;
        }
        .exec-details > summary {
            font-size: 11px; font-weight: 600; color: var(--uhc-blue);
            cursor: pointer; list-style: none; user-select: none;
        }
        .exec-details > summary::-webkit-details-marker { display: none; }
        .exec-details > summary::before { content: "▸ "; }
        .exec-details[open] > summary::before { content: "▾ "; }
        .exec-details .exec-method { margin-top: 8px; }
"""

EXEC_SUMMARY_TAB_BUTTON = (
    '<button class="tab-btn" onclick="showTab(\'exec-summary\')"'
    ' data-tab="exec-summary">Executive Summary</button>'
)


def _render_caveats(caveats: list[dict]) -> str:
    if not caveats:
        return ""
    has_mock = any(c.get("severity") == "critical" for c in caveats)
    cls = "exec-caveats has-mock" if has_mock else "exec-caveats"
    items = "".join(f'<div class="exec-caveat-item">• {c["text"]}</div>' for c in caveats)
    return f'''
    <div class="{cls}">
        <div class="exec-caveats-title">Confidence Caveats ({len(caveats)})</div>
        {items}
    </div>'''


def _render_headline(headline: dict, meta: dict) -> str:
    mb = headline["monthBadge"]
    qb = headline["quarterBadge"]
    fb = headline["forecastBadge"]
    return f'''
    <div class="exec-headline">
        <div class="exec-narrative">{headline["narrative"]}</div>
        <div class="exec-badge-row">
            <span class="exec-badge-label">Month</span>
            <span class="exec-badge" style="background:{mb["color"]};">{mb["label"] or "—"}</span>
            <span class="exec-badge-label" style="margin-left:12px;">Quarter</span>
            <span class="exec-badge" style="background:{qb["color"]};">{qb["label"] or "—"}</span>
            <span class="exec-badge-label" style="margin-left:12px;">Forecast</span>
            <span class="exec-badge" style="background:{fb["color"]};">{fb["label"]}</span>
        </div>
        <div class="exec-asof">
            As of {meta["today"]} &nbsp;·&nbsp;
            Data through {meta.get("actualsDataThrough", meta["today"])} &nbsp;·&nbsp;
            Match-rate: {f"{meta['matchRate']*100:.0f}% direct" if meta.get("matchRate") is not None else "n/a — resolver unavailable"}
        </div>
    </div>'''


def _format_driver_pct(pct: float | None) -> str:
    """Unsigned magnitude-share label for a driver bar (from driverPcts).

    Direction is already conveyed by the bar's sign / color, so the % is
    rendered unsigned. None (Plan / Actual — not in driverPcts) -> ''. A true
    zero stays '0%'; a nonzero share that would round to '0%' shows '<1%' so a
    real-but-tiny driver is never displayed as zero."""
    if pct is None:
        return ""
    if pct <= 0:
        return "0%"
    text = f"{pct * 100:.0f}%"
    return "<1%" if text == "0%" else text


def _render_waterfall(label: str, wf: dict, narrative: str, interpretive: str) -> str:
    if wf is None:
        return f'''<div class="exec-section">
            <div class="exec-section-title">{label}</div>
            <div class="exec-waterfall-narrative">No data available for this period.</div>
        </div>'''
    # Plan-at-pace patch (2026-04-27): label the Plan bar with elapsed
    # fraction so execs read it as "where we should be NOW" not "full period."
    elapsed_pct = wf.get("elapsedFraction", 1.0) * 100
    plan_label = (
        f"Plan (at pace · {elapsed_pct:.0f}% elapsed)"
        if 0 < elapsed_pct < 100 else "Plan"
    )
    bars = [
        (plan_label, wf["plan"], "plan"),
        ("Hours", wf["hoursVar"], "neg" if wf["hoursVar"] < 0 else "pos"),
        ("Mix", wf["mixVar"], "neg" if wf["mixVar"] < 0 else "pos"),
        ("Density", wf["densityVar"], "neg" if wf["densityVar"] < 0 else "pos"),
        ("CPH", wf["cphResidual"], "neg" if wf["cphResidual"] < 0 else "pos"),
        ("Actual", wf["actual"], "actual"),
    ]
    abs_max = max(abs(v) for _l, v, _c in bars) or 1
    driver_pcts = wf.get("driverPcts", {})
    # Ask 2 — signed Actual-vs-Plan-at-pace gap % (the scale the per-driver abs
    # shares lack). Same helper the narrative sentence uses, so the numbers agree.
    # Guarded on plan > 0 to avoid divide-by-zero.
    actual_gap_label = ""
    if wf.get("plan", 0) > 0:
        _direction, gap_pct = _format_narrative_volume(wf["plan"], wf["actual"])
        actual_gap_label = f"{gap_pct * 100:+.1f}% vs plan"
    cols_html = ""
    for label_b, val, kind in bars:
        height_px = max(2, int(round(abs(val) / abs_max * 160)))
        sign = "" if kind in ("plan", "actual") else _signed_int(val)
        if kind in ("plan", "actual"):
            display_val = f"{int(round(val)):,}"
        else:
            display_val = sign
        # Per-bar % sub-line: driver bars get their magnitude share of total
        # variance; the Actual bar gets the net gap %; Plan gets none.
        if kind == "actual":
            pct_line = actual_gap_label
        elif kind in ("pos", "neg"):
            pct_line = _format_driver_pct(driver_pcts.get(label_b))
        else:  # plan
            pct_line = ""
        cols_html += f'''
        <div class="exec-bar-col">
            <div class="exec-bar-value">{display_val}</div>
            <div class="exec-bar-pct">{pct_line}</div>
            <div class="exec-bar {kind}" style="height:{height_px}px;"></div>
            <div class="exec-bar-label">{label_b}</div>
        </div>'''
    drift = wf.get("reconcileDrift", 0)
    return f'''
    <div class="exec-section">
        <div class="exec-section-title">{label}</div>
        <div class="exec-waterfall-narrative">{narrative}</div>
        <div class="exec-waterfall-chart">{cols_html}</div>
        <div class="exec-recon-note">
            Plan (at-pace) + Hours + Mix + Density + CPH residual = Actual
            (drift {drift:+.2f} ≤ 1)
        </div>
        <div class="exec-waterfall-interpretive">{interpretive}</div>
    </div>'''


def _render_insights(insights: list[dict], data_quality: list[dict]) -> str:
    if not insights and not data_quality:
        return f'''
        <div class="exec-section">
            <div class="exec-section-title">Cross-Tab Insights</div>
            <div class="exec-action-placeholder">
                No insights available — anchor signals could not be computed.
            </div>
        </div>'''
    items = ""
    for ins in insights:
        if not ins["text"]:
            continue
        cls = ins["mode"]  # "flag" or "inform"
        icon = "▲" if cls == "flag" else "ⓘ"
        # linkTab has been computed for every rule since Phase 5 but was
        # never rendered — surfacing it turns each insight from "measurement
        # displayed" into "one click to the tab where you act on it".
        link = ins.get("linkTab")
        link_html = (
            f' <a href="javascript:void(0)" onclick="showTab(\'{link}\')"'
            f' style="font-size:11px;white-space:nowrap;">View tab →</a>'
            if link else ""
        )
        items += f'''
        <div class="exec-insight {cls}">
            <div class="exec-insight-icon {cls}">{icon}</div>
            <div>
                <div class="exec-insight-title">{ins["title"]}</div>
                <div>{ins["text"]}{link_html}</div>
            </div>
        </div>'''
    dq_html = ""
    if data_quality:
        n = len(data_quality)
        dq_html = f'''
        <div class="exec-dq-sidebar">
            <div class="exec-dq-title">Data quality — {n} insight{"s" if n != 1 else ""} cannot be evaluated</div>
            ''' + "".join(
                f'<div>• {dq["title"]}: {dq["text"]}</div>' for dq in data_quality
            ) + '</div>'
    body = items if items else (
        '<div class="exec-action-placeholder">No insights triggered — '
        'all rules in not_triggered state.</div>'
    )
    return f'''
    <div class="exec-section">
        <div class="exec-section-title">Cross-Tab Insights</div>
        {body}
        {dq_html}
    </div>'''


def _render_action_items(action_block: dict) -> str:
    items = action_block["items"]
    placeholder = action_block.get("placeholder", ACTION_PLACEHOLDER_TEXT)
    if len(items) < 3:
        # Show whatever fired (if any) + the placeholder underneath. Per
        # Phase 5 design constraint #2 — never auto-promote weak signals
        # to fill slots.
        rendered = "".join(
            f'<div class="exec-action"><span class="exec-action-num">{i+1}</span>{it["text"]}</div>'
            for i, it in enumerate(items)
        )
        return f'''
        <div class="exec-section">
            <div class="exec-section-title">Action Items</div>
            {rendered}
            <div class="exec-action-placeholder">{placeholder}</div>
        </div>'''
    rendered = "".join(
        f'<div class="exec-action"><span class="exec-action-num">{i+1}</span>{it["text"]}</div>'
        for i, it in enumerate(items)
    )
    # totalEvaluated has been in the payload since Phase 5; rendering it
    # tells leaders the top-3 is a cut of a larger fired set, not the
    # whole picture.
    total = action_block.get("totalEvaluated") or 0
    more = total - len(items)
    more_html = (
        f'<div style="font-size:11px;color:var(--text-muted);margin-top:6px;">'
        f'{more} more action item{"s" if more != 1 else ""} fired beyond the '
        f'top 3 — see Client Pulse for the full flagged set.</div>'
        if more > 0 else ""
    )
    return f'''
    <div class="exec-section">
        <div class="exec-section-title">Action Items (Top 3)</div>
        {rendered}
        {more_html}
    </div>'''


# E2E cascade-health band -> plain-English face label (the canonical band is
# preserved verbatim in the method note for the OG.8 gate + accuracy).
VERDICT_PLAIN = {
    "On Track": "On track",
    "Tight": "Tight",
    "At Risk": "At risk",
    "Cannot Evaluate": "Not scored yet",
}


def _cap(s: str) -> str:
    """Capitalize the first character only if it is a lowercase letter (leaves
    leading HTML tags / proper nouns untouched)."""
    return s[0].upper() + s[1:] if s and s[:1].islower() else s


def _exec_stat_tile(value: str, label: str, value_cls: str = "") -> str:
    return (f'''<div class="exec-stat">
                <div class="exec-stat-value{value_cls}">{value}</div>
                <div class="exec-stat-label">{label}</div>
            </div>''')


def _render_forward_exposure(pd: dict | None, dc: dict | None,
                             cu: dict | None, dd: dict | None) -> str:
    """Clarity Sprint P1 consolidation — the four forward-looking signals
    (book concentration, deadline timing, required pace, downstream pipeline
    health) merged into ONE leadership story readable in under 30 seconds.

    Plain-English on the face (P2): the methodology and the canonical
    O-G / E2E cascade-health / D-19 anchors live in a single collapsed method
    note. Each input may be None (guarded). This restates the existing D-25 +
    O-G signals once, together — no new signals. D-19 visibility only."""
    if not any((pd, dc, cu, dd)):
        return ""

    exposure = []      # synthesis fragments for sentence 1 (book/deadline/pace)
    pipeline_part = ""  # synthesis fragment for sentence 2 (pipeline health)
    tiles = []         # the unified headline-number strip
    details = []       # tightened, additive supporting detail
    methods = []       # collapsed "how computed" notes

    # ---- 1. Book concentration (was Portfolio Dependency) ----
    if pd:
        top = pd["topFamilyName"]
        top_pct = pd["topFamilyPct"]
        sev = top_pct >= 0.40
        if top_pct >= 0.40:
            exposure.append(f'most of the committed book sits with <strong class="level">{top} ({top_pct*100:.0f}%)</strong>')
        elif top_pct >= 0.25:
            exposure.append(f'<strong class="level">{top}</strong> carries a large share of the committed book (<strong class="level">{top_pct*100:.0f}%</strong>)')
        else:
            exposure.append(f'book exposure is spread across families (largest: <strong class="level">{top} {top_pct*100:.0f}%</strong>)')
        tiles.append(_exec_stat_tile(f"{top_pct*100:.0f}%", f"{top} — top family",
                                     " alarm" if sev else ""))
        details.append(
            f'<div class="exec-fx-detail"><strong>Book concentration:</strong> '
            f'top 3 families {pd["top3Pct"]*100:.0f}% · key accounts {pd["keyAccountsPct"]*100:.0f}% '
            f'of the committed book.</div>'
        )
        methods.append(
            f'<div class="exec-method"><strong style="color:var(--text-primary);font-weight:600;">Book concentration.</strong> '
            f'Commitment-based · {pd["totalCommitment"]:,.0f} committed charts across {pd["familyCount"]} '
            f'customer families · no actuals dependency.</div>'
        )

    # ---- 2. Deadline timing (was Deadline Concentration) ----
    if dc:
        peak_label = _fmt_month(dc["peakMonth"])
        peak_pct = dc["peakPct"]
        win = dc["window"]
        exposure.append(f'the workload peaks at <strong class="level">{peak_label}</strong> ({peak_pct*100:.0f}% of what is left to code)')
        tiles.append(_exec_stat_tile(peak_label, f"Peak deadline · {peak_pct*100:.0f}% of remaining"))
        # keep the compact peak-scaled month bars inline — they answer "when".
        peak_share = peak_pct or 1.0
        bars = ""
        for m, _val, share in dc["months"]:
            is_peak = (m == dc["peakMonth"])
            width = max(2.0, min(100.0, share / peak_share * 100.0))
            bars += (
                f'<div class="exec-hbar-row"><div class="exec-hbar-label">{_fmt_month(m)}</div>'
                f'<div class="exec-hbar-track"><div class="exec-hbar-fill{" peak" if is_peak else ""}" '
                f'style="width:{width:.1f}%;"></div></div>'
                f'<div class="exec-hbar-val">{share*100:.0f}%</div></div>'
            )
        win_html = ""
        if win and win["startMonth"] != win["endMonth"]:
            win_html = (f'<div class="exec-fx-detail"><strong>Deadline window:</strong> '
                        f'{_fmt_month(win["startMonth"])}–{_fmt_month(win["endMonth"])} '
                        f'together hold {win["pct"]*100:.0f}% of what remains.</div>')
        details.append(f'{win_html}<div class="exec-hbar-list">{bars}</div>')
        other = dc.get("otherPct", 0) or 0
        other_note = (f' + {other*100:.0f}% across earlier / smaller deadline months.'
                      if other >= 0.005 else "")
        methods.append(
            f'<div class="exec-method"><strong style="color:var(--text-primary);font-weight:600;">Deadline timing.</strong> '
            f'Remaining committed volume by completion-deadline month · {dc["totalRemaining"]:,.0f} '
            f'charts left to code · no rate assumptions.{other_note}</div>'
        )

    # ---- 3. Required pace (was Capacity Utilization) ----
    if cu:
        h = cu["headline"]
        util = h["util"]
        tier = cu["tier"]
        tier_plain = {"On Track": "on track", "Tight": "tight",
                      "At Risk": "at risk"}.get(tier, tier.lower())
        sev = (tier == "At Risk")
        exposure.append(f'clearing it on schedule needs <strong class="level">{util*100:.0f}% of recent coding pace</strong> ({tier_plain})')
        tiles.append(_exec_stat_tile(f"{util*100:.0f}%", "of recent pace needed",
                                     " alarm" if sev else ""))
        est = cu.get("estDaysToClear")
        est_txt = (f" · about {est:,.0f} working days to clear at recent pace" if est else "")
        details.append(
            f'<div class="exec-fx-detail"><strong>Pace to finish by year-end:</strong> '
            f'recent pace <strong>{cu["available"]:,.0f}/day</strong>, '
            f'need <strong>{h["required"]:,.0f}/day</strong>{est_txt}.</div>'
        )
        band_items = " · ".join(f'{b["label"]} {b["util"]*100:.0f}%' for b in cu["band"])
        win = cu.get("rateWindowBdays") or 20
        methods.append(
            f'<div class="exec-method"><strong style="color:var(--text-primary);font-weight:600;">Required pace.</strong> '
            f'Charts left to code ({cu["toCode"]:,.0f}) ÷ working days to each horizon, vs the '
            f'trailing-{win}-business-day coding pace. A throughput proxy, not staffed capacity. '
            f'Status ladder: On Track ≤100% · Tight ≤125% · At Risk &gt;125%. '
            f'By horizon → {band_items}.</div>'
        )

    # ---- 4. Downstream pipeline health (O-G Downstream Demand + E2E verdict) ----
    if dd:
        conf = dd["confidence"]
        by = dd["byStream"]
        v = dd.get("verdict") or {}
        v_band = v.get("verdict", "Cannot Evaluate")
        v_plain = VERDICT_PLAIN.get(v_band, v_band)
        v_color = VERDICT_COLOR.get(v_band, HEADLINE_STATUS_COLOR["Awaiting"])
        v_conf = v.get("confidence", "cannot_evaluate")
        v_conf_label = "Cannot Evaluate" if v_conf == "cannot_evaluate" else v_conf
        v_reason = v.get("reason", "no downstream inventory feed")
        not_scored = (v_band == "Cannot Evaluate")
        stale = dd.get("feedStalenessDays")

        if not_scored:
            stale_txt = f"{stale} days" if stale is not None else "out of date"
            pipeline_part = (f'downstream QA pipeline health is <strong class="level">not scored yet — by design</strong> '
                             f'(we do not rate downstream health on stale data; the queue feed is {stale_txt} old)')
        else:
            pipeline_part = f'downstream QA pipeline health is <strong class="level">{v_plain.lower()}</strong>'

        tiles.append(
            f'''<div class="exec-stat">
                <div class="exec-stat-value" style="font-size:13px;line-height:1.7;">
                    <span class="exec-verdict-chip" style="background:{v_color};">{v_plain}</span>
                </div>
                <div class="exec-stat-label">Pipeline (QA) health</div>
            </div>'''
        )
        _full = dd.get("byStreamFull") or {}
        _tot = dd.get("totalFullSeason") or 0
        _done = dd.get("totalCompleted") or 0
        _togo = dd.get("totalToComplete") or 0
        details.append(
            f'<div class="exec-fx-detail"><strong>Downstream QA demand (full committed season):</strong> '
            f'~{_tot/1e6:.1f}M total · {_done/1e6:.1f}M completed · <strong>{_togo/1e6:.1f}M to complete</strong> '
            f'— New/Updated QA {_full.get("N&U",0)/1e6:.2f}M · new-provider setup {_full.get("NPI",0)/1e3:,.0f}K · '
            f'planned QA (exact source-row rates) {_full.get("PercentQA",0)/1e3:,.0f}K · '
            f'<span class="sub">estimate confidence {conf}</span>.</div>'
        )

        # P3 feed-health note — only when the verdict cannot be scored. Tells the
        # leader WHICH feed is stale, HOW stale, what refresh re-activates it, and
        # what it activates. Visibility only (D-19) — no workflow.
        if not_scored:
            snap = dd.get("feedSnapshot") or "none on file"
            stale_d = f"{stale} days old" if stale is not None else "out of date"
            gray = dd.get("grayThresholdDays") or 45
            details.append(
                f'<div class="exec-feedhealth">'
                f'<div class="exec-feedhealth-title">Pipeline health: intentionally not scored (safeguard)</div>'
                f'<div class="fh-row">A deliberate Trust-First safeguard, not a missing metric — we decline to rate downstream health on stale data rather than show a misleading score.</div>'
                f'<div class="fh-row"><span class="fh-k">Stale feed:</span> downstream QA queue (open-inventory snapshot).</div>'
                f'<div class="fh-row"><span class="fh-k">How stale:</span> {stale_d} (snapshot {snap}).</div>'
                f'<div class="fh-row"><span class="fh-k">Refresh needed:</span> a queue snapshot within {gray} days.</div>'
                f'<div class="fh-row"><span class="fh-k">Once fresh:</span> pipeline health scores On track / Tight / At risk from the open queue aging.</div>'
                f'</div>'
            )

        # Method note — preserves the OG.8 anchors VERBATIM ("Downstream Demand",
        # "E2E cascade health:", "Estimate, not a commitment", "follow-up
        # planning is managed in the improvement program" — 2026-08-05 close-out
        # replaced the internal "Action routes to CIP (D-19)" wording with
        # business language (D-19 boundary unchanged). Do not reword these
        # without lockstep smoke-gate edits (OG.8).
        methods.append(
            f'''<div class="exec-method"><strong style="color:var(--text-primary);font-weight:600;">Downstream Demand &amp; cascade health.</strong> <strong style="color:var(--text-primary);font-weight:600;">E2E cascade health: {v_band} ({v_conf_label}).</strong> {v_reason}. The verdict reads the open downstream QA queue's aging (avg age + share aged &gt;20d) — independent of the demand ratio, and it moves with operations (queue clears → improves), not with a data refresh. It degrades to Cannot Evaluate rather than invent certainty when the feed is stale, the queue is thin, or there is no backlog feed (NPI). Demand is calculated independently by exact commitment source row and work type before aggregation: PercentQA uses that row's parsed plan rate; N&amp;U/NPI use exact-row eligibility plus feed-aligned empirical conversion ratios (feed through {dd["feedMax"] or "—"}). A source's requirement never applies to sibling-source volume. Estimate, not a commitment. Per-source derivation: Client Pulse. Visibility only — follow-up planning is managed in the improvement program, outside this dashboard.</div>'''
        )

    # ---- assemble the one story ----
    sentences = []
    if exposure:
        sentences.append(_cap("; ".join(exposure)) + ".")
    if pipeline_part:
        sentences.append(_cap(pipeline_part) + ".")
    lead_html = (f'<div class="exec-signal">{" ".join(sentences)}</div>'
                 if sentences else "")
    tiles_html = f'<div class="exec-stat-row">{"".join(tiles)}</div>' if tiles else ""
    details_html = "".join(details)
    methods_html = (
        f'<details class="exec-details"><summary>How these numbers are computed</summary>'
        f'{"".join(methods)}</details>'
    ) if methods else ""

    return f'''
    <div class="exec-section">
        <div class="exec-section-title alarm">Forward Exposure</div>
        {lead_html}
        {tiles_html}
        {details_html}
        {methods_html}
    </div>'''


def render_exec_summary_tab_html(data: dict) -> str:
    """Render the Executive Summary tab body (drops into <div id="tab-exec-summary">)."""
    meta = data["metadata"]
    if not meta.get("available"):
        return ('<div class="exec-action-placeholder">'
                'Executive Summary unavailable — Onshore Monthly data missing.'
                '</div>')
    headline_html = _render_headline(data["headline"], meta)
    caveats_html = _render_caveats(data["caveats"])
    # Clarity Sprint — the four forward-exposure signals (book concentration,
    # deadline timing, required pace, downstream pipeline health) consolidated
    # into ONE leadership story under the headline + caveats, before the
    # waterfall calculations.
    alarm_html = _render_forward_exposure(
        data.get("portfolioDependency"),
        data.get("deadlineConcentration"),
        data.get("capacityUtilization"),
        data.get("downstreamDemand"),
    )
    wf = data["waterfalls"]
    wf_month_html = _render_two_layer_bridge(
        f"Operational Expected Bridge — {meta.get('monthLabel', '')} (MTD)",
        wf["month"], wf["monthNarrative"], wf["monthInterpretive"],
    )
    wf_qtd_html = _render_two_layer_bridge(
        f"Operational Expected Bridge — {meta.get('quarterLabel', '')} (QTD)",
        wf["qtd"], wf["qtdNarrative"], wf["qtdInterpretive"],
    )
    mix_html = _render_coding_type_mix(data.get("codingTypeMix"))
    insights_html = _render_insights(data["insights"], data["dataQuality"])
    actions_html = _render_action_items(data["actionItems"])
    return f'''
    {headline_html}
    {caveats_html}
    {alarm_html}
    {wf_month_html}
    {wf_qtd_html}
    {mix_html}
    {insights_html}
    {actions_html}'''
