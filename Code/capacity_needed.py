"""Capacity Needed — executive DIRECTIONAL capacity view (v1.4 Loop D, D-32).

Answers, at leadership altitude: "given the committed volume still to code
and how we are currently producing, do we directionally have enough
capacity — by coding Source and by downstream function — and what kind of
gap/cushion exists?"

D-19 boundary: this tab is a VISIBILITY / planning signal only. It never
assigns owners, creates tasks, sets due dates, or prescribes workflow;
levers are pure arithmetic re-statements of the same gap. Action routes to
CIP (D-19).

Every figure is DIRECTIONAL by design (independent-review-locked language):
  - "Current resources" is a staffing PROXY — per-Source daily max
    Unique_Coders (a lower bound; same grain as the Option C bridge proxy,
    design-lock DL.1) and QA auditor-share for downstream — not a roster.
  - Needs convert remaining committed volume through scenario CPH bases
    (trailing actual = "current pace"; exposure-weighted goal blend =
    "plan") and a 6.5 productive-hours/day assumption (scope §227, extended
    to coders + NPI as a labeled assumption per VH lock 2026-07-07).
  - Downstream demand comes from the O-G engine's remaining-basis expected
    demand (exec `downstreamDemand.byStream`) and inherits O-G confidence,
    including Cannot Evaluate.

Horizons (VH lock #6): DEADLINE-TRUE is primary for coding lanes —
Σ_w remaining_w / workingDays(today → deadline_w), i.e. the staffing that
finishes every window exactly on time; YEAR-END (Dec 31) is the reference
lane and matches the D-25 Capacity-Utilization card's semantics (full
remaining ÷ working days to Dec 31, post-year-end deadlines included —
conservative). Downstream lanes use the year-end horizon only (QA follows
coding completion; a per-window downstream deadline would be invented
precision).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
import csv

import business_days
import coding_type as coding_type_map
import cph_goals
import execution_clock
import paths
from business_days import business_days_in_range as _working_days_in_range
from client_pulse import _parse_iso

# Parity constants (scope §227 LOCKED for QA; VH lock 2026-07-07 extends the
# 6.5 h/day assumption to coders + NPI as a labeled assumption).
CAPACITY_HOURS_PER_DAY = 6.5
TRAILING_WINDOW_BDAYS = 20          # same basis as the Pulse capacity strip
PROXY_SANE_BAND = (3.0, 9.0)        # implied hours/coder sanity (DL.0 parity)

# Confidence tiers from basis-feed staleness (calendar-anchored, D-12).
FRESH_HIGH_DAYS = 5
FRESH_MED_DAYS = 20

# Independent-review-locked directional lexicon. NEVER exact-staffing language.
#
# D-UX2-e (CAP-UX-2 §4.8): rewritten for a non-technical reader. "proxy, not
# roster-confirmed FTE" named two pieces of jargon to explain one idea. CN.6 is
# constant-referential (`assert _cn.METHOD_LINE in _cn_body`), so changing the
# constant is mechanically safe; CN.7 is the corridor, and the words below stay
# inside it -- "Directional" is required vocabulary, and nothing here reaches
# for assign / owner / hire / task / shortfall.
METHOD_LINE = ("Directional estimate of the people the committed work needs — "
               "counted from what teams actually produced, not from a roster.")
#: The two scenarios, named exactly as leadership reads them (§C.3). The goal
#: scenario is PRIMARY: it is the structural requirement the approved rates
#: imply. The current scenario is the execution/recovery view beside it — the
#: difference between them is a productivity-recovery opportunity, not
#: automatically additional hiring need.
LABEL_SCENARIO_GOAL = "At approved productivity"
LABEL_SCENARIO_CURRENT = "At current productivity"

LABEL_SURPLUS = "Directional surplus"
LABEL_GAP = "Directional gap"
LABEL_PRESSURE = "Potential capacity pressure"
LABEL_CUSHION = "Potential capacity cushion"

CN_TAB_BUTTON = ('<button class="tab-btn" onclick="showTab(\'capacity-needed\')"'
                 ' data-tab="capacity-needed">Capacity Needed</button>')

CODING_SOURCES = ("MRM", "Episource", "Gamma")

# Downstream work-function taxonomy — MATCHES the O-G demand engine's sets
# (og_ratios.NU_WORK_FUNCTIONS etc.) so "resources available" counts the
# same functions the demand was derived from.
DOWNSTREAM_STREAMS = ("N&U", "PercentQA", "NPI")
_STREAM_WFS = {
    "N&U": {"NUQA", "2QA", "Vendor QA"},
    "PercentQA": {"PercentQA", "LAPercentQA"},
    "NPI": {"NPI Research"},
}


# ============================================================================
# WAVE 3 — REQUIRED HOURS AT CODING TYPE GRAIN
# ============================================================================
# The defect this replaces: a lane's requirement was
# `total remaining ÷ ONE blended source CPH`. Blending a source's coding
# types into a single rate lets a fast type's throughput pay for a slow
# type's backlog — arithmetic that is only valid if the remaining work has
# the same mix as the work already done, which is exactly what the Coding
# Type mix result shows it does not.
#
# Hours are the primitive because hours ADD across types and rates do not.
# 100 charts at 5 CPH is 20 h; 100 at 10 CPH is 10 h; together 30 h. The
# rate that "explains" 30 h is 200/30 = 6.67, NOT the average of 5 and 10
# (7.5, which would claim 26.67 h and understate the requirement by 11%).

def type_required_hours(remaining_charts, planning_cph) -> float | None:
    """Productive hours one coding type's remaining volume requires.

    Returns **None**, never 0.0, when the type has no supported planning
    rate. Zero hours is a claim that the work is free; None is the truth,
    which is that we cannot cost it. Callers must carry the unsupported
    remaining volume forward as explicit unsupported demand.
    """
    try:
        remaining = float(remaining_charts or 0.0)
    except (TypeError, ValueError):
        return None
    if remaining <= 0:
        return 0.0
    if planning_cph is None:
        return None
    try:
        cph = float(planning_cph)
    except (TypeError, ValueError):
        return None
    if cph <= 0:
        return None
    return remaining / cph


def _coders(daily_hours: float | None) -> float | None:
    """Coders implied by a daily productive-hours requirement.

    `daily_hours ÷ CAPACITY_HOURS_PER_DAY`. Returns None (never 0.0) for a
    missing requirement, and 0.0 only for a real zero — "no requirement" and
    "we cannot compute the requirement" must not render the same.
    """
    if daily_hours is None:
        return None
    try:
        hours = float(daily_hours)
    except (TypeError, ValueError):
        return None
    if hours < 0:
        return None
    return hours / CAPACITY_HOURS_PER_DAY


def _type_pair(row: dict) -> tuple:
    return (row.get("volumeRemaining"), row.get("planningCph"))


def parent_required_hours(type_rows: list[dict]) -> float:
    """Σ of the per-type required hours — the parent's requirement.

    Types whose rate is unsupported contribute NOTHING here and are reported
    separately by `unsupported_remaining_charts`; a partial total that is
    labelled partial is honest, a total padded with a borrowed rate is not.
    A fast type's surplus can never reduce this sum, because each term is a
    non-negative quantity of hours.
    """
    total = 0.0
    for row in type_rows or []:
        hours = type_required_hours(*_type_pair(row))
        if hours is not None:
            total += hours
    return total


def unsupported_remaining_charts(type_rows: list[dict]) -> float:
    """Remaining volume whose type has no supported planning rate. This is
    the population `parent_required_hours` could not cost."""
    total = 0.0
    for row in type_rows or []:
        if type_required_hours(*_type_pair(row)) is None:
            try:
                total += max(0.0, float(row.get("volumeRemaining") or 0.0))
            except (TypeError, ValueError):
                continue
    return total


def demand_weighted_parent_cph(type_rows: list[dict]) -> float | None:
    """EXPLANATORY ONLY — the single rate that reproduces the parent's hours.

    `Σ remaining ÷ Σ(remaining ÷ type CPH)`. It exists so a reader can see
    what rate the parent number implies; it is NEVER the input to a
    requirement. Every requirement above is built type by type and summed.
    Anything that displays this must say it is derived.
    """
    hours = parent_required_hours(type_rows)
    if hours <= 0:
        return None
    remaining = 0.0
    for row in type_rows or []:
        if type_required_hours(*_type_pair(row)) is None:
            continue
        try:
            remaining += max(0.0, float(row.get("volumeRemaining") or 0.0))
        except (TypeError, ValueError):
            continue
    return (remaining / hours) if remaining > 0 else None


def _bdays_back(end: date, n: int) -> date:
    """Start of the trailing window of `n` business days ending on and
    including `end`.

    Delegates to the ONE business-day calendar. This module's convention was
    the correct one and is the convention `business_days` now carries for
    every caller; the local implementation is gone so a second copy cannot
    drift back apart from it."""
    return business_days.business_days_back(end, n)


def load_gamma_capacity_rows(path: str | Path | None = None) -> list[dict]:
    """Light Gamma read for downstream capacity: work-function, date, charts,
    production hours, and the share-weighted daily auditor count. Includes
    NPI Research (the QA tab's EXCLUDED_WORK_FUNCTIONS is untouched — same
    separate-read pattern as the O-G engine). Returns [] when the feed is
    missing/unreadable (rows degrade to Cannot Evaluate)."""
    path = Path(path) if path is not None else paths.DAILY_GAMMA_CSV
    wanted = set().union(*_STREAM_WFS.values())
    out: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                wf = (row.get("Work_Function") or "").strip()
                if wf not in wanted:
                    continue
                try:
                    charts = float(row.get("Chart_Count") or 0)
                except (TypeError, ValueError):
                    charts = 0.0
                try:
                    hours = float(row.get("Slice_Prod_Hours") or 0)
                except (TypeError, ValueError):
                    hours = 0.0
                try:
                    share = float(row.get("Share_of_Daily_QA_Time") or 0)
                    daily_aud = float(row.get("Daily_QA_Auditors") or 0)
                except (TypeError, ValueError):
                    share, daily_aud = 0.0, 0.0
                out.append({
                    "wf": wf,
                    "date": (row.get("StatusDate") or "").strip(),
                    "charts": charts,
                    "hours": hours,
                    "staffed": share * daily_aud,
                })
    except OSError:
        return []
    return out


def _confidence_from_staleness(days: int | None) -> str:
    if days is None:
        return "Cannot Evaluate"
    if days <= FRESH_HIGH_DAYS:
        return "High"
    if days <= FRESH_MED_DAYS:
        return "Medium"
    return "Low"


_CONF_RANK = {"High": 0, "Medium": 1, "Low": 2, "Cannot Evaluate": 3,
              "cannot_evaluate": 3}


def _worst_conf(*confs: str | None) -> str:
    vals = [c for c in confs if c]
    if not vals:
        return "Cannot Evaluate"
    worst = max(vals, key=lambda c: _CONF_RANK.get(c, 3))
    return "Cannot Evaluate" if _CONF_RANK.get(worst, 3) >= 3 else worst


def _fmt_res(x: float | None) -> str:
    return "—" if x is None else f"≈{x:,.0f}"


#: D-113 (owner ruling 2026-09-14) — capacity availability, observed
#: productivity and demand align at Source × Work_Function. Gamma Coding and
#: Gamma Informed Audit are separate, dedicated teams: a lane's staffing proxy
#: and its observed CPH are measured on THAT lane's rows only (Source AND
#: derived work function), never on the Source's other work function, and the
#: Source's complete proxy is never assigned to either lane. `Unique_Coders`
#: is a distinct count inside one row and is non-additive across clients,
#: programs, Coding Types and project years, so the daily MAXIMUM over the
#: lane's rows — never a row sum — remains mandatory (DL.1 grain, applied per
#: lane). The proxy is an observed lower bound of active coders, not a roster.
#: Each lane passes its own freshness, observation-count and proxy-sanity
#: gates; a lane that fails any of them publishes NO availability and NO gap,
#: with the failing gate named. A dedicated (non-coding) lane is never netted
#: against the Coding lane of the same Source in any summed total.
#: Weekday observations a lane needs in the window before its proxy average
#: is published. Set to the floor the governed D-32 fixtures already accept
#: (a three-weekday partial month), not to a new threshold; a lane below it
#: names INSUFFICIENT_OBSERVATION_COVERAGE rather than averaging a handful.
MIN_PROXY_OBSERVATION_DAYS = 3
AVAIL_RESOLVED = "RESOLVED"
AVAIL_NO_OBSERVATIONS = "NO_OBSERVATIONS_IN_WINDOW"
AVAIL_INSUFFICIENT = "INSUFFICIENT_OBSERVATION_COVERAGE"
AVAIL_PROXY_INSANE = "PROXY_SANITY_GATE_FAILED"
LANE_GRAIN = "Source x Work_Function"
HEADLINE_NETTED_LANE = "NETTED_CODING_LANE"
HEADLINE_DEDICATED_LANE = "DEDICATED_LANE_NOT_NETTED"

_WF_DISPLAY = {"Coding": "coding-active", "Informed_Audit": "Informed Audit active"}


def availability_label(source: str, work_function: str) -> str:
    """The explicit label for one lane's staffing proxy (D-113)."""
    wf = _WF_DISPLAY.get(work_function, f"{(work_function or '').replace('_', ' ')} active")
    return f"{source} {wf} capacity — observed lower-bound proxy"


def availability_reason(state: str, *, work_function: str, source: str,
                        observation_days: int = 0, last_observation: str | None = None,
                        reference: str = "", staleness_days: int | None = None,
                        implied_hours: float | None = None) -> str:
    wf = (work_function or "").replace("_", " ")
    if state == AVAIL_RESOLVED:
        return (f"Observed lower-bound proxy: daily max Unique_Coders over "
                f"{source} {wf} rows on {observation_days} weekday(s) in the "
                f"trailing window, averaged; not a scheduled roster.")
    if state == AVAIL_NO_OBSERVATIONS:
        if last_observation:
            return (f"Cannot Evaluate: no {source} {wf} staffing observations "
                    f"in the trailing window; the last observation is "
                    f"{last_observation}, {staleness_days} day(s) before the "
                    f"reference date {reference}. Stale evidence is not "
                    f"carried forward.")
        return (f"Cannot Evaluate: the actuals feed carries no {source} {wf} "
                f"rows, so no staffing observation exists for this lane.")
    if state == AVAIL_INSUFFICIENT:
        return (f"Cannot Evaluate: only {observation_days} weekday "
                f"observation(s) of {source} {wf} staffing in the trailing "
                f"window; at least {MIN_PROXY_OBSERVATION_DAYS} are required "
                f"before an average is published.")
    if state == AVAIL_PROXY_INSANE:
        return (f"Cannot Evaluate: the {source} {wf} proxy implies "
                f"{implied_hours:.1f} productive hours per coder-day, outside "
                f"the believable band {PROXY_SANE_BAND}; the proxy is not "
                f"published.")
    return "Cannot Evaluate"


GAP_BASIS_AVAILABILITY_UNRESOLVED = "Not calculable: {reason}"
GAP_BASIS_NO_PAYLOAD_LANE = ("Not calculable: no remaining volume in this lane, "
                             "so the payload carries no lane and no staffing "
                             "proxy is evaluated for it")

#: D-112 — the strict capacity-planning coverage statement. Distinct from the
#: CPH Goal Maintenance counter, which classifies PRODUCTION rows through the
#: generic L0-L5 waterfall; this one classifies REMAINING COMMITMENT volume
#: through the type-preserving L0/L3 resolver, so a type can be "resolved"
#: there and uncosted here at the same time.
GAP_BASIS_APPROVED = ("source available proxy - sum of per-type coder need "
                      "at approved goal CPH x {hours} h/coder-day")
GAP_BASIS_NOT_CALCULABLE = ("Not calculable: no supported requirement or no "
                            "staffing proxy")


def goal_unsupported_statement(charts: float, types: int) -> str:
    """The strict-coverage sentence, one wording for every surface."""
    return (f"Remaining commitment volume with no type-specific rate approved "
            f"for capacity planning (L0/L3): {charts:,.0f} chart(s) across "
            f"{types} Coding Type(s).")


def gap_basis_suppressed(charts: float, types: int) -> str:
    return ("Suppressed: " + goal_unsupported_statement(charts, types)
            + " The requirement is incomplete, so a gap computed from it "
              "would look complete.")


PARTIAL_GAP_SHORTAGE = "PARTIAL_SHORTAGE"
PARTIAL_GAP_SURPLUS = "PARTIAL_SURPLUS"
PARTIAL_GAP_NOT_QUANTIFIED = "NOT_QUANTIFIED"


def partial_gap_state(row: dict) -> str | None:
    """None when the lane's complete gap is published; otherwise which of the
    three withheld states applies. State-aware BY CONSTRUCTION: a costed
    shortage is a lower bound (uncosted demand can only add need), while a
    costed surplus is NOT a bound in either direction, because the uncosted
    demand could consume it."""
    if row.get("gapGoal") is not None:
        return None
    partial = row.get("gapGoalPartial")
    if partial is None:
        return PARTIAL_GAP_NOT_QUANTIFIED
    return PARTIAL_GAP_SHORTAGE if partial < 0 else PARTIAL_GAP_SURPLUS


def partial_gap_statement(row: dict) -> str:
    """D-112 — the withheld-gap sentence, derived from the lane's own
    figures. Empty when nothing is known or when the complete gap is
    published. Never asserts a complete surplus, never omits "at least" on a
    costed shortage, and always names the uncosted population and its share
    of the lane's remaining demand."""
    state = partial_gap_state(row)
    if state in (None, PARTIAL_GAP_NOT_QUANTIFIED):
        return ""
    src = row.get("source") or row.get("lane") or "this lane"
    charts = row.get("goalUnsupportedCharts") or 0.0
    types = row.get("goalUnsupportedTypes") or 0
    share = row.get("goalUnsupportedShare")
    share_txt = (f"{share * 100:.1f}%" if share is not None
                 else "an unmeasured share")
    partial = row["gapGoalPartial"]
    tail = (f"{charts:,.0f} chart(s) across {types} Coding Type(s), "
            f"representing {share_txt} of remaining {src} demand, lack a "
            f"type-specific approved rate")
    if state == PARTIAL_GAP_SHORTAGE:
        return (f"At least {abs(partial):,.0f} coders short on {src} based on "
                f"the costed portion. {tail}; the complete shortage may be "
                f"larger.")
    return (f"{partial:,.0f} coders of capacity remain over the costed "
            f"portion of {src} only. {tail} and could consume it; no "
            f"complete surplus is asserted.")


def _gap_label(gap: float | None) -> str:
    if gap is None:
        return "—"
    return LABEL_SURPLUS if gap >= 0 else LABEL_GAP


def _levers(gap: float | None, needed: float | None, available: float | None,
            cph_current: float | None) -> str:
    """Pure-arithmetic levers (D-19: statements of the same gap, never
    instructions to anyone)."""
    if gap is None or needed is None or gap >= 0:
        if gap is not None and gap >= 0 and needed is not None:
            return (f"{LABEL_CUSHION}: ≈{gap:,.0f} resources above the "
                    f"directional need at current pace")
        return "—"
    if not available or available <= 0 or not cph_current:
        return f"{LABEL_PRESSURE}: ≈{-gap:,.0f} resources short of the directional need"
    lift_pct = (needed / available - 1.0) * 100.0
    # CAP-UX-2 §4.1.2 — state the basis. The CPH-lift lever divides by
    # `cph_current`, so both alternatives are current-pace statements; the
    # cushion branch above already says so and this one did not. Naming it
    # matters more now that the lever is promoted onto the decision card next
    # to a plan-CPH column, where an unlabelled percentage invites the reader
    # to attach it to the wrong basis.
    return (f"{LABEL_PRESSURE}: close directionally with ≈{-gap:,.0f} more "
            f"resources, OR ≈{lift_pct:,.0f}% higher CPH, OR "
            f"≈{lift_pct:,.0f}% more productive hours — at current pace, and "
            f"any combination of the two")


def scenario_callout(row: dict) -> str:
    """The leadership sentence for one lane, recomputed from the lane's own
    source-derived figures (§C.10).

    Every number is read off the payload — nothing here is a constant. The
    example in the specification (2,127 / 314 / 2,725) is an ILLUSTRATION of
    the shape, not a target: hard-coding it would put a figure in front of a
    leader that no longer traces to the snapshot on the page.

    The two scenarios are stated as what they are: the approved-productivity
    requirement is the structural need, and the distance up to the
    current-productivity requirement is a productivity-recovery opportunity,
    NOT automatically additional hiring need. Saying otherwise would convert
    an execution problem into a headcount ask.

    When goal coverage is incomplete the sentence qualifies itself with the
    measured share and the uncosted population, because a requirement built
    on part of the demand reads exactly like a complete one.
    """
    goal = row.get("neededGoal")
    cur = row.get("neededCurrent")
    avail = row.get("available")
    complete = bool(row.get("goalComplete"))
    if goal is None or goal <= 0:
        return ""
    parts = [f"{LABEL_SCENARIO_GOAL}, the workload requires approximately "
             f"{goal:,.0f} coders"]
    # A coder delta is a GAP. Where the lane's gap cell withholds the gap
    # because the requirement is partial, this sentence must not turn round
    # and state that same delta as fact — two surfaces on one tab, one
    # declining to size the gap and the other sizing it, and the reader
    # believes whichever they read first. The qualifier arriving later in the
    # paragraph does not fix it: a proxy is named as a proxy AT THE POINT OF
    # DISPLAY, every time. It is worse in the surplus direction, where an
    # unqualified "below the proxy" reads as a clean all-clear drawn from a
    # requirement that is knowingly incomplete.
    if avail:
        delta = goal - avail
        if not complete:
            _dir = "above" if delta > 0 else "below" if delta < 0 else "level with"
            parts.append(
                f"which is {abs(delta):,.0f} {_dir} the current-capacity proxy "
                f"of {avail:,.0f} ON THE COSTED PORTION ONLY — not a staffing "
                f"gap, because the requirement above excludes demand this "
                f"model cannot cost")
        elif delta > 0:
            parts.append(f"around {delta:,.0f} above the current-capacity "
                         f"proxy of {avail:,.0f}")
        elif delta < 0:
            parts.append(f"around {-delta:,.0f} below the current-capacity "
                         f"proxy of {avail:,.0f}")
        else:
            parts.append(f"level with the current-capacity proxy of {avail:,.0f}")
    sentence = ". ".join([", ".join(parts)])
    if cur and cur > 0:
        sentence += (f". {LABEL_SCENARIO_CURRENT}, the equivalent requirement "
                     f"{'rises' if cur > goal else 'falls'} to approximately "
                     f"{cur:,.0f}")
        if cur > goal:
            sentence += (". The additional exposure is a productivity-recovery "
                         "opportunity, not automatically additional hiring need")
    sentence += "."
    share = row.get("goalCoverageShare")
    if not row.get("goalComplete"):
        sentence += (
            f" This covers {share*100:.1f}% of remaining volume by charts: "
            f"{row.get('goalUnsupportedCharts') or 0:,.0f} chart(s) across "
            f"{row.get('goalUnsupportedTypes') or 0} Coding Type(s) have no "
            f"approved goal rate and are excluded from the requirement."
            if share is not None else
            " Goal coverage is incomplete and the requirement is partial.")
    return sentence


def build_capacity_needed(
    pulse_data: dict | None,
    exec_data: dict | None,
    actuals: list[dict] | None,
    resolver,
    today_str: str,
    calendar_today_str: str | None = None,
    gamma_rows: list[dict] | None = None,
) -> dict | None:
    """Compute the Capacity Needed payload. Returns None when the pulse
    (commitments) layer is absent — the tab simply doesn't render, same
    conditional pattern as the Pulse/KA tabs."""
    if not pulse_data or not actuals:
        return None
    cards = pulse_data.get("cards") or []
    if not cards:
        return None
    today = _parse_iso(today_str) or execution_clock.execution_date()
    cal_today = (_parse_iso(calendar_today_str)
                 or execution_clock.execution_date())
    year_end = date(today.year, 12, 31)
    wd_year_end = max(1, _working_days_in_range(today, year_end))

    # ---------------- coding lanes (by Source) ----------------
    win_start = _bdays_back(today, TRAILING_WINDOW_BDAYS)
    win_start_iso, today_iso = win_start.isoformat(), today.isoformat()

    # Wave 3: the lane grain is (Source × Work Function), and inside each lane
    # the demand is held PER CODING TYPE. Work Function splits the lane
    # because the staffing proxy is a coding-coder count: audit demand is real
    # and costable, but it cannot be compared against a coding supply proxy
    # without asserting a compatibility nobody has established.
    per_lane: dict[tuple, dict] = {}

    def _lane(src: str, wf: str) -> dict:
        return per_lane.setdefault((src, wf), {
            "remaining": 0.0, "overdue": 0.0, "deadline_true_daily": 0.0,
            "types": {},
        })

    def _new_type(ct: str, wf: str) -> dict:
        return {
            "codingType": ct, "workFunction": wf,
            "volumeRemaining": 0.0, "volumeOverdue": 0.0,
            # Charts per working day, split by horizon. Future-due volume is
            # paced to its own deadline; overdue volume is paced to the
            # Dec-31 recovery horizon because it cannot still meet a date
            # that has passed. The two are held APART so the page can show
            # them apart, and summed only where a total is what is wanted.
            "deadlineTrueDaily": 0.0,
            "overdueDailyNeedCt": 0.0,
            # Goal-scenario HOURS, accumulated per COMMITMENT CHILD at that
            # child's own approved rate, then summed. Never a blended rate:
            # two children of the same type under different clients can carry
            # different approved goals, and averaging them would invent a
            # third rate that no goal sheet authorizes.
            "goalDailyHoursFuture": 0.0,
            "goalDailyHoursOverdue": 0.0,
            "goalRequiredHours": 0.0,
            "goalSupportedRemaining": 0.0,
            "goalUnsupportedRemaining": 0.0,
            "goalProvenances": set(),
            "goalRefusedLevels": set(),
            "goalCphObserved": set(),
            "goalMatchLevels": set(),
        }

    for c in cards:
        for r in c.get("nestedRows") or []:
            src = r.get("source")
            if src not in CODING_SOURCES:
                continue
            for child in (r.get("codingTypeChildren") or []):
                remaining = max(0.0, child.get("typeRemainingCharts") or 0.0)
                if remaining <= 0:
                    continue
                ct = str(child.get("codingType") or "")
                wf = (child.get("workFunction")
                      or coding_type_map.WORK_FUNCTION_UNMAPPED)
                agg = _lane(src, wf)
                t = agg["types"].setdefault(ct, _new_type(ct, wf))
                agg["remaining"] += remaining
                t["volumeRemaining"] += remaining

                dl = _parse_iso(r.get("completionDeadline"))
                overdue = dl is None or dl < today
                if overdue:
                    # Undated or already-overdue remaining volume cannot be
                    # finished "on time" by definition. It stays IN SCOPE on
                    # the year-end recovery horizon rather than being dropped
                    # (which would understate the requirement) or paced to a
                    # past date (which would pretend it can still be met).
                    wd = wd_year_end
                    agg["overdue"] += remaining
                    t["volumeOverdue"] += remaining
                else:
                    wd = max(1, _working_days_in_range(today, dl))
                    agg["deadline_true_daily"] += remaining / wd
                daily = remaining / wd
                if overdue:
                    t["overdueDailyNeedCt"] += daily
                else:
                    t["deadlineTrueDaily"] += daily

                # ---- goal scenario, at this child's own approved rate ----
                g_cph = child.get("typeGoalCph")
                if child.get("typeGoalSupported") and g_cph and g_cph > 0:
                    t["goalSupportedRemaining"] += remaining
                    t["goalCphObserved"].add(round(float(g_cph), 6))
                    if child.get("typeGoalMatchLevel") is not None:
                        t["goalMatchLevels"].add(int(child["typeGoalMatchLevel"]))
                    if child.get("typeGoalProvenance"):
                        t["goalProvenances"].add(child["typeGoalProvenance"])
                    t["goalRequiredHours"] += remaining / g_cph
                    if overdue:
                        t["goalDailyHoursOverdue"] += daily / g_cph
                    else:
                        t["goalDailyHoursFuture"] += daily / g_cph
                else:
                    # Visible and uncosted. Not zero, not borrowed.
                    t["goalUnsupportedRemaining"] += remaining
                    lvl = child.get("typeGoalRefusedLevel")
                    if lvl is not None:
                        t["goalRefusedLevels"].add(int(lvl))

    coding_rows: list[dict] = []
    for src, wf in sorted(per_lane):
        agg = per_lane[(src, wf)]
        is_coding_wf = (wf == coding_type_map.WORK_FUNCTION_CODING)
        # D-113: the lane's evidence is the rows of ITS Source AND ITS derived
        # work function. Nothing from the Source's other work function reaches
        # this lane's staffing proxy, observed CPH, sanity band or freshness.
        rows_lane_all = [
            r for r in actuals
            if (r.get("Source") or "").strip() == src
            and coding_type_map.work_function_for(
                r.get("Coding_Type"))["workFunction"] == wf]
        rows_s = [r for r in rows_lane_all
                  if win_start_iso <= (r.get("StatusDate") or "") <= today_iso]
        last_obs_any = max((r.get("StatusDate") or "" for r in rows_lane_all),
                           default="") or None
        minutes = sum((r.get("Minutes") or 0) for r in rows_s)
        charts = sum((r.get("Chart_Count") or 0) for r in rows_s)
        cph_current = (charts / (minutes / 60.0)) if minutes > 0 else None
        # Exposure-weighted goal blend (goal-integrity contract): the "plan"
        # basis is Σ(min×goal)/Σmin over RESOLVED (L0-L5) exposure ONLY —
        # unresolved minutes never enter the plan CPH, so plan-based needs
        # are scoped to resolved-goal exposure and disclosed as such.
        cph_plan = None
        plan_coverage_pct = None       # resolved share of positive minutes
        plan_unresolved_minutes = 0.0
        if resolver is not None and minutes > 0:
            _blend = cph_goals.blend_goal_over_rows(rows_s, resolver)
            _cov = _blend["coverage"]
            cph_plan = _blend["blendedGoal"]
            plan_coverage_pct = (_cov["resolvedPct"]
                                 if _cov["totalProductiveMinutes"] > 0 else None)
            plan_unresolved_minutes = _cov["unresolvedProductiveMinutes"]

        # Staffing proxy (DL.1 grain, per Source): weekday daily max
        # Unique_Coders, trailing-window average. Lower bound, not roster.
        day_max: dict[str, int] = {}
        for r in rows_s:
            d = _parse_iso(r.get("StatusDate"))
            if d is None or not business_days.is_business_day(d):
                continue
            uc = int(r.get("Unique_Coders", 0) or 0)
            key = r["StatusDate"]
            if uc > day_max.get(key, 0):
                day_max[key] = uc
        available = (sum(day_max.values()) / len(day_max)) if day_max else None
        weekday_minutes = sum(
            (r.get("Minutes") or 0) for r in rows_s
            if business_days.is_business_day(
                _parse_iso(r.get("StatusDate")) or today))
        proxy_days = sum(day_max.values())
        implied_hpc = (weekday_minutes / 60.0 / proxy_days) if proxy_days > 0 else None
        proxy_sane = (implied_hpc is not None
                      and PROXY_SANE_BAND[0] < implied_hpc < PROXY_SANE_BAND[1])

        max_status = max((r.get("StatusDate") or "" for r in rows_s), default="")
        staleness = ((cal_today - _parse_iso(max_status)).days
                     if max_status and _parse_iso(max_status) else None)
        conf = _confidence_from_staleness(staleness)
        # D-113: the lane's own availability gates, applied independently.
        _obs_days = len(day_max)
        _stale_days = ((cal_today - _parse_iso(last_obs_any)).days
                       if last_obs_any and _parse_iso(last_obs_any) else None)
        if available is None:
            avail_state = AVAIL_NO_OBSERVATIONS
        elif _obs_days < MIN_PROXY_OBSERVATION_DAYS:
            avail_state = AVAIL_INSUFFICIENT
        elif not proxy_sane:
            avail_state = AVAIL_PROXY_INSANE
        else:
            avail_state = AVAIL_RESOLVED
        avail_reason = availability_reason(
            avail_state, work_function=wf, source=src,
            observation_days=_obs_days, last_observation=last_obs_any,
            reference=cal_today.isoformat(), staleness_days=_stale_days,
            implied_hours=implied_hpc)
        avail_label = availability_label(src, wf)
        if avail_state != AVAIL_RESOLVED:
            available = None
            conf = "Cannot Evaluate"

        # ---- per Coding Type rates + required hours (Wave 3) -------------
        # Each type is costed at ITS OWN rate. Nothing is blended before the
        # sum, so a fast type cannot pay for a slow one.
        type_lanes: list[dict] = []
        for ct in sorted(agg["types"],
                         key=lambda k: (-agg["types"][k]["volumeRemaining"], k)):
            t = dict(agg["types"][ct])
            ct_key = coding_type_map.comparison_key(ct)
            rows_t = [r for r in rows_s
                      if coding_type_map.comparison_key(
                          r.get("Coding_Type")) == ct_key]
            t_min = sum((r.get("Minutes") or 0) for r in rows_t)
            t_chr = sum((r.get("Chart_Count") or 0) for r in rows_t)
            t["cphCurrent"] = (t_chr / (t_min / 60.0)) if t_min > 0 else None
            t["cphPlan"] = None
            t["cphPlanCoveragePct"] = None
            if resolver is not None and t_min > 0:
                _tb = cph_goals.blend_goal_over_rows(rows_t, resolver)
                t["cphPlan"] = _tb["blendedGoal"]
                _tc = _tb["coverage"]
                t["cphPlanCoveragePct"] = (
                    _tc["resolvedPct"]
                    if _tc["totalProductiveMinutes"] > 0 else None)
            # ---- PRIMARY scenario: At approved productivity ---------------
            # Hours were accumulated per child at each child's own approved
            # goal, so this is a SUM of approved-rate needs, never a rate
            # average. `goalCph` below is published for the reader and is
            # explanatory only: it is the single rate that reproduces the
            # hours, and it is None when the type's children disagree.
            t["goalSupported"] = (t["goalSupportedRemaining"] > 0
                                  and t["goalRequiredHours"] > 0)
            _g_obs = sorted(t.pop("goalCphObserved"))
            t["goalCph"] = _g_obs[0] if len(_g_obs) == 1 else None
            t["goalCphDerived"] = (
                (t["goalSupportedRemaining"] / t["goalRequiredHours"])
                if t["goalRequiredHours"] > 0 else None)
            t["goalCphIsUniform"] = len(_g_obs) == 1
            # 0 or 3 ONLY — the strict resolver admits no other level. When a
            # type's children resolved at both, the WORST (highest) is
            # published: the weakest link governs how the number may be read.
            _g_lvls = sorted(t.pop("goalMatchLevels"))
            t["goalCphMatchLevel"] = _g_lvls[-1] if _g_lvls else None
            t["goalCphMatchLevels"] = _g_lvls
            t["goalProvenance"] = (
                " · ".join(sorted(t.pop("goalProvenances")))
                or cph_goals.TYPE_DROPPED_PROVENANCE)
            _refused = sorted(t.pop("goalRefusedLevels"))
            t["goalRefusedLevels"] = _refused
            t["requiredHoursGoal"] = (t["goalRequiredHours"]
                                      if t["goalSupported"] else None)
            # A type with no approved rate contributes None to EVERY goal
            # component, not 0.0. Zero would say "this type needs no coders",
            # which is the opposite of what is true: it needs an unknown
            # number. A SUPPORTED type may legitimately report 0.0 on one
            # horizon (e.g. all of its demand is overdue), so the gate is
            # supportedness, never the value.
            t["codersNeededGoalFuture"] = (_coders(t["goalDailyHoursFuture"])
                                           if t["goalSupported"] else None)
            t["codersNeededGoalOverdue"] = (_coders(t["goalDailyHoursOverdue"])
                                            if t["goalSupported"] else None)
            t["codersNeededGoal"] = (
                _coders(t["goalDailyHoursFuture"] + t["goalDailyHoursOverdue"])
                if t["goalSupported"] else None)
            # True only when EVERY chart of this type is costed. A type with a
            # supported rate on some children and none on others is partial,
            # and a consumer must be able to see that without recomputing it.
            t["goalComplete"] = (t["goalSupported"]
                                 and t["goalUnsupportedRemaining"] <= 0)
            t["goalUnsupportedReason"] = (
                "" if not t["goalUnsupportedRemaining"] else
                ("No approved CPH goal for this Coding Type at L0 (exact) or "
                 "L3 (drop client, retain type)"
                 + (f"; a generic goal exists at L{_refused[0]} but reaching "
                    f"it drops Coding_Type, so it is an average across types "
                    f"and cannot cost this one" if _refused else "")))

            # ---- SECONDARY scenario: At current productivity --------------
            # This type's own trailing actual CPH, at (Source × Coding Type).
            # Its unsupported population is INDEPENDENT of the goal
            # scenario's: a type can hold an approved goal and still have no
            # recent production to measure, and vice versa.
            t["planningCph"] = t["cphCurrent"]
            t["requiredHoursCurrent"] = type_required_hours(
                t["volumeRemaining"], t["cphCurrent"])
            t["requiredHoursPlan"] = type_required_hours(
                t["volumeRemaining"], t["cphPlan"])
            t["dailyHoursDeadlineTrue"] = type_required_hours(
                t["deadlineTrueDaily"], t["cphCurrent"])
            t["dailyHoursOverdue"] = type_required_hours(
                t["overdueDailyNeedCt"], t["cphCurrent"])
            t["rateSupported"] = t["requiredHoursCurrent"] is not None
            # Same rule, independently, for the execution scenario: no recent
            # production means an unknown requirement, not a zero one.
            t["codersNeededCurrentFuture"] = (
                _coders(t["dailyHoursDeadlineTrue"])
                if t["rateSupported"] else None)
            t["codersNeededCurrentOverdue"] = (
                _coders(t["dailyHoursOverdue"])
                if t["rateSupported"] else None)
            t["codersNeededCurrent"] = (
                _coders((t["dailyHoursDeadlineTrue"] or 0.0)
                        + (t["dailyHoursOverdue"] or 0.0))
                if t["rateSupported"] else None)
            t["currentUnsupportedRemaining"] = (
                0.0 if t["rateSupported"] else t["volumeRemaining"])
            t["unsupportedReason"] = (
                "" if t["rateSupported"] else
                "No trailing production for this Coding Type in the rate "
                "window, so no rate exists to cost its remaining volume")
            type_lanes.append(t)

        required_hours_current = parent_required_hours(
            [{"volumeRemaining": t["volumeRemaining"],
              "planningCph": t["cphCurrent"]} for t in type_lanes])
        required_hours_plan = parent_required_hours(
            [{"volumeRemaining": t["volumeRemaining"],
              "planningCph": t["cphPlan"]} for t in type_lanes])
        unsupported_remaining = unsupported_remaining_charts(
            [{"volumeRemaining": t["volumeRemaining"],
              "planningCph": t["cphCurrent"]} for t in type_lanes])
        derived_cph = demand_weighted_parent_cph(
            [{"volumeRemaining": t["volumeRemaining"],
              "planningCph": t["cphCurrent"]} for t in type_lanes])

        def _needed_from_daily_hours(daily_hours: float | None) -> float | None:
            if daily_hours is None or daily_hours <= 0:
                return None
            return _coders(daily_hours)

        # Deadline-true: Σ over types of (that type's daily charts ÷ that
        # type's rate) → daily hours → resources. Year-end: Σ required hours
        # spread over the working days to Dec 31.
        _dt_daily_hours = sum(
            t["dailyHoursDeadlineTrue"] for t in type_lanes
            if t["dailyHoursDeadlineTrue"] is not None)
        needed_dt_cur = _needed_from_daily_hours(_dt_daily_hours or None)
        needed_ye_cur = _needed_from_daily_hours(
            (required_hours_current / wd_year_end) if required_hours_current
            else None)
        needed_dt_plan = _needed_from_daily_hours(sum(
            (type_required_hours(t["deadlineTrueDaily"], t["cphPlan"]) or 0.0)
            for t in type_lanes) or None)
        needed_ye_plan = _needed_from_daily_hours(
            (required_hours_plan / wd_year_end) if required_hours_plan else None)

        # ---- PARENT = EXACT SUM OF SUPPORTED CHILD NEEDS (§C.4) ----------
        # Every parent figure below is a Σ over the child rows the page
        # itself renders. Nothing here recomputes the parent from a lane-level
        # rate: a derived parent CPH is published (`derivedParentCph`) to
        # EXPLAIN the sum, and is never an input to it. The identity is
        # asserted rather than assumed — see `childToParentIdentity`.
        def _sum_children(field: str) -> float:
            return sum((t.get(field) or 0.0) for t in type_lanes)

        # A sum over children that ALL declined to produce a number is not
        # zero — it is unmeasured. Σ of nothing is 0.0 arithmetically, and
        # rendering that as the requirement would tell a leader the work needs
        # no coders. `_sum_or_none` returns a number only when at least one
        # child actually contributed one.
        def _sum_or_none(field: str) -> float | None:
            vals = [t.get(field) for t in type_lanes if t.get(field) is not None]
            return sum(vals) if vals else None

        needed_goal_future = _sum_or_none("codersNeededGoalFuture")
        needed_goal_overdue = _sum_or_none("codersNeededGoalOverdue")
        needed_goal = _sum_or_none("codersNeededGoal")
        needed_current_future = _sum_or_none("codersNeededCurrentFuture")
        needed_current_overdue = _sum_or_none("codersNeededCurrentOverdue")
        needed_current = _sum_or_none("codersNeededCurrent")

        goal_unsupported_charts = _sum_children("goalUnsupportedRemaining")
        goal_unsupported_types = sum(
            1 for t in type_lanes if t["goalUnsupportedRemaining"] > 0)
        goal_supported_charts = _sum_children("goalSupportedRemaining")
        current_unsupported_charts = _sum_children("currentUnsupportedRemaining")
        current_unsupported_types = sum(
            1 for t in type_lanes if not t["rateSupported"])
        # Measured coverage of the PRIMARY scenario, by volume. The callout
        # and the gap cell both qualify themselves with this.
        _cov_denom = goal_supported_charts + goal_unsupported_charts
        goal_coverage_share = ((goal_supported_charts / _cov_denom)
                               if _cov_denom > 0 else None)
        goal_complete = goal_unsupported_charts <= 0

        # The identity, computed independently of the sums above so that a
        # future refactor which starts producing a parent some other way
        # fails here instead of shipping.
        _identity_terms = {
            "goalFuture": (needed_goal_future, "codersNeededGoalFuture"),
            "goalOverdue": (needed_goal_overdue, "codersNeededGoalOverdue"),
            "currentFuture": (needed_current_future, "codersNeededCurrentFuture"),
            "currentOverdue": (needed_current_overdue, "codersNeededCurrentOverdue"),
        }
        child_to_parent_identity = {}
        for _k, (_parent, _field) in _identity_terms.items():
            _contribs = [t.get(_field) for t in type_lanes
                         if t.get(_field) is not None]
            _s = sum(_contribs) if _contribs else None
            if _parent is None or _s is None:
                # Both unmeasured is a HOLDING identity (nothing was claimed);
                # one measured and the other not is a genuine violation.
                _holds, _resid = (_parent is None and _s is None), None
            else:
                _resid = _parent - _s
                _holds = abs(_resid) <= 1e-9
            child_to_parent_identity[_k] = {
                "parent": _parent, "sumOfChildren": _s,
                "contributingChildren": len(_contribs),
                "residual": _resid, "holds": _holds}

        # D-113: every lane, coding or not, is compared against ITS OWN
        # work-function proxy. There is no cross-function supply to borrow
        # and none to withhold on principle; a lane without a usable proxy
        # of its own says which gate it failed (`availabilityState`).

        # ---- The gap (§C.5) ----------------------------------------------
        # SOURCE-level availability minus the SUM of per-type goal needs.
        # Availability stays at Source level because the feed carries no
        # coder-skill roster: we know how many coders a Source fielded, not
        # which types they can work. So per-type NEEDS are published and NO
        # per-type gap is invented — subtracting a source-wide supply from
        # one type's demand would assert an allocation nobody has made.
        #
        # The primary gap is the APPROVED-PRODUCTIVITY one. It is suppressed
        # outright when any remaining volume in the lane is uncosted: a gap
        # computed over part of the requirement looks complete and is not,
        # and a leader cannot tell the difference by looking. The magnitude
        # that IS known still ships, as `gapGoalPartial`.
        _gap_goal_raw = (available - needed_goal) if (
            available is not None and needed_goal
            and conf != "Cannot Evaluate") else None
        gap_goal = _gap_goal_raw if goal_complete else None
        gap_goal_partial = _gap_goal_raw if not goal_complete else None
        gap_current = (available - needed_current) if (
            available is not None and needed_current
            and current_unsupported_charts <= 0
            and conf != "Cannot Evaluate") else None
        # `gap` remains the lane's headline gap. It is now the approved-
        # productivity gap — the structural requirement — not the
        # current-productivity one.
        gap = gap_goal
        # D-112: a non-coding work-function lane names the input it lacks —
        # isolatable staffing, not productivity — so a costed audit need never
        # reads as "not calculable" for a reason that is untrue.
        gap_basis = (
            GAP_BASIS_APPROVED.format(hours=CAPACITY_HOURS_PER_DAY)
            if gap_goal is not None else
            gap_basis_suppressed(goal_unsupported_charts, goal_unsupported_types)
            if _gap_goal_raw is not None or goal_unsupported_charts > 0 else
            GAP_BASIS_AVAILABILITY_UNRESOLVED.format(reason=avail_reason)
            if avail_state != AVAIL_RESOLVED else
            GAP_BASIS_NOT_CALCULABLE)
        _lane_remaining = agg["remaining"]
        goal_unsupported_share = ((goal_unsupported_charts / _lane_remaining)
                                  if _lane_remaining > 0 else None)

        coding_rows.append({
            "lane": (f"{src} coders" if is_coding_wf
                     else f"{src} — {wf.replace('_', ' ')}"),
            "kind": "coding",
            "source": src,
            "workFunction": wf,
            "codingTypeLanes": type_lanes,
            "codingTypeCount": len(type_lanes),
            "requiredHoursCurrent": required_hours_current,
            "requiredHoursPlan": required_hours_plan,
            "unsupportedRemainingCharts": unsupported_remaining,
            "unsupportedTypeCount": sum(
                1 for t in type_lanes if not t["rateSupported"]),

            # ---- §C dual-scenario parent figures -------------------------
            # Every one of these is a Σ over the child rows the page renders.
            "neededGoal": needed_goal,
            "neededGoalFuture": needed_goal_future,
            "neededGoalOverdue": needed_goal_overdue,
            "neededCurrent": needed_current,
            "neededCurrentFuture": needed_current_future,
            "neededCurrentOverdue": needed_current_overdue,
            "childToParentIdentity": child_to_parent_identity,
            "scenarioLabels": {"goal": LABEL_SCENARIO_GOAL,
                               "current": LABEL_SCENARIO_CURRENT},
            # Coverage of the PRIMARY scenario.
            "goalSupportedCharts": goal_supported_charts,
            "goalUnsupportedCharts": goal_unsupported_charts,
            "goalUnsupportedTypes": goal_unsupported_types,
            "goalCoverageShare": goal_coverage_share,
            "goalComplete": goal_complete,
            "currentUnsupportedCharts": current_unsupported_charts,
            "currentUnsupportedTypes": current_unsupported_types,
            "gapGoal": gap_goal,
            "gapGoalPartial": gap_goal_partial,
            "gapCurrent": gap_current,
            "gapBasis": gap_basis,
            # D-112: dynamic strict-coverage figures and the withheld-gap
            # sentence, published on the lane so every surface reads ONE
            # statement rather than composing its own.
            # D-113: lane grain, availability provenance and aggregation rule.
            "laneGrain": LANE_GRAIN,
            "availabilityState": avail_state,
            "availabilityReason": avail_reason,
            "availabilityLabel": avail_label,
            "proxyObservationDays": _obs_days,
            "proxyLastObservation": last_obs_any,
            "headlineAggregation": (HEADLINE_NETTED_LANE if is_coding_wf
                                    else HEADLINE_DEDICATED_LANE),
            "goalUnsupportedShare": goal_unsupported_share,
            "goalUnsupportedStatement": (
                goal_unsupported_statement(goal_unsupported_charts,
                                           goal_unsupported_types)
                if goal_unsupported_charts > 0 else ""),
            "partialGapState": None,        # filled below, once the row is complete
            "partialGapStatement": "",      # filled below, once the row is complete
            "scenarioCallout": "",   # filled below, once the row is complete
            # EXPLANATORY ONLY — never an input to any requirement above.
            "derivedParentCph": derived_cph,
            "derivedParentCphBasis": (
                "Σ remaining ÷ Σ required hours — derived FROM the per-type "
                "hours to explain them, never used to produce them"),
            "volumeRemaining": agg["remaining"],
            "volumeOverdue": agg["overdue"],
            "cphCurrent": cph_current,
            # cphPlan provenance (goal-integrity contract): resolved-goal
            # exposure only — never padded with unresolved exposure or the
            # portfolio actual CPH.
            "cphPlan": cph_plan,
            "cphPlanCoveragePct": plan_coverage_pct,
            "cphPlanUnresolvedMinutes": plan_unresolved_minutes,
            "capacityScope": "RESOLVED_GOAL_EXPOSURE_ONLY",
            "available": available,
            "impliedHoursPerCoder": implied_hpc,
            "proxySane": proxy_sane,
            "neededDeadlineTrueCurrent": needed_dt_cur,
            "neededDeadlineTruePlan": needed_dt_plan,
            "neededYearEndCurrent": needed_ye_cur,
            "neededYearEndPlan": needed_ye_plan,
            "gap": gap,
            "gapLabel": _gap_label(gap),
            "lever": _levers(gap, needed_dt_cur, available, cph_current),
            "confidence": conf,
            "stalenessDays": staleness,
            # N-A4: the REAL maximum StatusDate observed in this lane's own
            # basis feed. `stalenessDays` is DERIVED from it; the reverse
            # derivation (clock - staleness) is forbidden because it silently
            # reconstructs a source fact from an execution fact and lands on
            # the wrong date whenever the clock and the feed disagree.
            "feedMaxDate": max_status or None,
            "basisWindow": f"trailing {TRAILING_WINDOW_BDAYS} business days through {today_iso}",
            "proxySource": (
                f"{avail_label}: daily max Unique_Coders over this lane's "
                f"rows only ({src} x {wf.replace('_', ' ')}), trailing-window "
                f"average"),
            "caveat": (
                avail_reason if avail_state != AVAIL_RESOLVED else
                "Proxy understates roster; gap direction is conservative"),
        })
        coding_rows[-1]["partialGapState"] = partial_gap_state(coding_rows[-1])
        coding_rows[-1]["partialGapStatement"] = partial_gap_statement(coding_rows[-1])
        if is_coding_wf:
            coding_rows[-1]["scenarioCallout"] = scenario_callout(coding_rows[-1])

    # ---------------- downstream lanes (year-end horizon) ----------------
    demand = (exec_data or {}).get("downstreamDemand") or {}
    by_stream = demand.get("byStream") or {}
    demand_conf = demand.get("confidence")
    if gamma_rows is None:
        gamma_rows = load_gamma_capacity_rows()
    gamma_max = max((r["date"] for r in gamma_rows if r["date"]), default="")
    gamma_stale = ((cal_today - _parse_iso(gamma_max)).days
                   if gamma_max and _parse_iso(gamma_max) else None)

    downstream_rows: list[dict] = []
    for stream in DOWNSTREAM_STREAMS:
        wfs = _STREAM_WFS[stream]
        srows = [r for r in gamma_rows if r["wf"] in wfs]
        # Feed-aligned trailing window (O-G rule): trail back from the
        # gamma feed's own max date, never divide a fresh denominator by a
        # stale numerator.
        if gamma_max and _parse_iso(gamma_max):
            f_end = _parse_iso(gamma_max)
            f_start_iso = _bdays_back(f_end, TRAILING_WINDOW_BDAYS).isoformat()
            srows = [r for r in srows if f_start_iso <= r["date"] <= gamma_max]
        hours = sum(r["hours"] for r in srows)
        charts = sum(r["charts"] for r in srows)
        cph_current = (charts / hours) if hours > 0 else None
        by_day: dict[str, float] = {}
        for r in srows:
            by_day[r["date"]] = by_day.get(r["date"], 0.0) + r["staffed"]
        available = (sum(by_day.values()) / len(by_day)) if by_day else None

        demand_charts = by_stream.get(stream)
        conf = _worst_conf(demand_conf, _confidence_from_staleness(gamma_stale))
        if demand_charts is None or cph_current is None or available is None:
            conf = "Cannot Evaluate"
        needed = None
        if conf != "Cannot Evaluate" and demand_charts is not None and cph_current:
            needed = (demand_charts / wd_year_end) / (cph_current * CAPACITY_HOURS_PER_DAY)
        gap = (available - needed) if (needed is not None and available is not None) else None

        downstream_rows.append({
            "lane": f"{stream} resources",
            "kind": "downstream",
            "stream": stream,
            "volumeRemaining": demand_charts,
            "cphCurrent": cph_current,
            "cphPlan": None,  # v1: empirical throughput basis (VH lock #7)
            "available": available,
            "neededYearEndCurrent": needed,
            "gap": gap,
            "gapLabel": _gap_label(gap),
            "lever": _levers(gap, needed, available, cph_current),
            "confidence": conf,
            "stalenessDays": gamma_stale,
            # N-A4: the Gamma feed's own real maximum date (see the coding
            # lane above). This lane already aligns its window to it.
            "feedMaxDate": gamma_max or None,
            "basisWindow": (f"trailing {TRAILING_WINDOW_BDAYS} business days "
                            f"through {gamma_max or '—'} (feed-aligned)"),
            "proxySource": ("Gamma QA auditor-share (Daily_QA_Auditors × "
                            "share of daily QA time)" if stream != "NPI" else
                            "Gamma NPI Research auditor-share (empirical)"),
            "caveat": ("Demand is derived per commitment source and work "
                       "type from the remaining eligible coding volume; "
                       "follows coding completion (year-end horizon)"),
        })

    # N-A4: ONE source-data-through date for the whole capacity signal — the
    # maximum real feed date across every lane that underwrites it. This is a
    # SOURCE fact and is never the run date: when the build runs on 2026-08-24
    # against feeds that stop on 2026-08-20, the signal is as-of 2026-08-20,
    # and saying otherwise would date the evidence to a day it does not cover.
    # Consumers must read this rather than reconstruct it from staleness.
    _feed_maxima = [d for d in
                    ((r.get("feedMaxDate") or "") for r in
                     (coding_rows + downstream_rows))
                    if d]
    source_data_max = max(_feed_maxima) if _feed_maxima else None

    return {
        "methodLine": METHOD_LINE,
        "todayStr": today_str,
        "calendarTodayStr": cal_today.isoformat(),
        # The real feed maximum. None (never a substitute date) when no lane
        # carried a usable date — the surface then renders its governed
        # refusal instead of a number nobody can trace.
        "sourceDataMaxDate": source_data_max,
        "workingDaysToYearEnd": wd_year_end,
        "hoursPerDay": CAPACITY_HOURS_PER_DAY,
        "trailingWindowBdays": TRAILING_WINDOW_BDAYS,
        "coding": coding_rows,
        "downstream": downstream_rows,
        "downstreamDemandConfidence": demand_conf,
    }


# ============================================================================
# RENDER
# ============================================================================

CN_CSS = """
.cn-method { background: #FAF8F2; border-left: 4px solid #8A6D3B; padding: 10px 14px;
  margin: 12px 0; font-size: 13px; color: #4B4D4F; }
.cn-table { width: 100%; border-collapse: collapse; margin: 10px 0 18px; font-size: 13px; }
.cn-table th { text-align: left; padding: 7px 9px; border-bottom: 2px solid #D9D9D6;
  font-size: 11px; text-transform: uppercase; letter-spacing: .04em; color: #63666A; }
.cn-table td { padding: 7px 9px; border-bottom: 1px solid #EDECE7; vertical-align: top; }
.cn-gap-pos { color: #0E7A6E; font-weight: 600; }
.cn-gap-neg { color: #B33A26; font-weight: 600; }
.cn-conf { display: inline-block; padding: 1px 8px; border-radius: 9px; font-size: 11px;
  color: #FFFFFF; }
.cn-note { font-size: 12px; color: #63666A; margin: 6px 0 14px; }
.cn-lever { font-size: 12px; color: #4B4D4F; }
/* §4.8 progressive disclosure. One plain sentence stays visible; the full
   governed method sits behind a native disclosure, keyboard-operable with no
   script, closed by default so the methodology never occupies the first
   screen. */
.cn-how { margin: 10px 0 0; }
.cn-how summary { cursor: pointer; font-weight: 600; font-size: 12px;
  color: #002677; padding: 4px 0; }
.cn-how summary:focus { outline: 2px solid #002677; outline-offset: 2px; }
.cn-how p { font-size: 12px; color: #4B4D4F; line-height: 1.55; margin: 8px 0; }
/* Wave 3 — Coding Type child lanes. Same in-table parent/child expander the
   Pulse drilldown and the QA daily table use, so the page has one interaction
   pattern rather than three. Child lanes deliberately carry NO staffing and
   NO gap: the supply proxy is a source-level coder count and there is no
   type-level roster to compare against. */
.cn-type-head, .cn-type-row { display: none; }
.cn-type-head.expanded, .cn-type-row.expanded { display: table-row; }
.cn-table tr.cn-type-head td { font-size: 10px; text-transform: uppercase;
  letter-spacing: .04em; color: #63666A; font-weight: 700; background: #FAFBFC; }
.cn-table tr.cn-type-row td { background: #FFFFFF; font-size: 12px; }
.cn-type-name { padding-left: 26px; font-weight: 600; }
.cn-ct-toggle { display: inline-block; width: 12px; text-align: center;
  font-weight: 700; color: #63666A; font-family: monospace; margin-right: 4px; }
.cn-lane-parent { cursor: pointer; }
.cn-unsupported { color: #63666A; font-style: italic; }
.cn-derived { color: #63666A; font-size: 11px; }
"""

CN_EXPAND_JS = """
function cnToggleTypes(laneKey) {
    var rows = document.querySelectorAll('[data-cn-lane="' + laneKey + '"]');
    var expanded = false;
    rows.forEach(function (r) {
        if (r.classList.contains('expanded')) { expanded = true; }
    });
    rows.forEach(function (r) {
        if (expanded) { r.classList.remove('expanded'); }
        else { r.classList.add('expanded'); }
    });
    var t = document.querySelector('#cn-toggle-' + laneKey);
    if (t) { t.textContent = expanded ? '+' : '−'; }
    var lane = document.querySelector('#cn-lane-' + laneKey);
    if (lane) { lane.setAttribute('aria-expanded', expanded ? 'false' : 'true'); }
}
document.addEventListener('keydown', function (e) {
    if ((e.key === 'Enter' || e.key === ' ') && e.target &&
            e.target.classList && e.target.classList.contains('cn-lane-parent')) {
        e.preventDefault();
        e.target.click();
    }
});
"""

# CONTRAST ONLY — the confidence ranking is deliberate and is retained. This
# is an evidence-grade chip (how well-supported is the number), not a severity
# verdict, so unlike `capacity_render.STATE_COLOR` it keeps its ordering.
# White on 11px text needs 4.5:1; the previous High (#15A796) and Medium
# (#E4780C) both measured 3.00 and Cannot Evaluate (#7D7F81) 4.02. The
# replacements are the same darker tones already used by the O-G confidence
# chips, so the two surfaces stay consistent:
#   High 5.21 · Medium 5.47 · Low 5.92 · Cannot Evaluate 5.77
_CONF_COLOR = {"High": "#0E7A6E", "Medium": "#9A5A00", "Low": "#B33A26",
               "Cannot Evaluate": "#63666A"}


def _conf_chip(conf: str) -> str:
    return (f'<span class="cn-conf" style="background:'
            f'{_CONF_COLOR.get(conf, "#7D7F81")};">{conf}</span>')


def _fmt_cph(x: float | None) -> str:
    return "—" if x is None else f"{x:,.2f}"


def _fmt_vol(x: float | None) -> str:
    return "—" if x is None else f"{x:,.0f}"


def _fmt_hours(x: float | None) -> str:
    if x is None:
        return '<span class="cn-unsupported">not costable</span>'
    return f"{x:,.0f} h"


def _cn_type_rows_html(r: dict, lane_key: str) -> str:
    """Coding Type child lanes for one source lane.

    Each type carries its OWN rate and its own required hours. There is no
    per-type staffing column and no per-type gap: inventing type-specific
    available coders is exactly the thing this must not do. The lane's gap
    stays the only staffing comparison, made against the source-level proxy.
    """
    lanes = r.get("codingTypeLanes") or []
    if len(lanes) < 2:
        return ""
    head = (
        f'<tr class="cn-type-head" data-cn-lane="{lane_key}">'
        f'<td class="cn-type-name">Coding Type</td>'
        f'<td>Volume remaining</td>'
        f'<td>Goal CPH</td><td>Actual CPH</td>'
        f'<td>Coders — {LABEL_SCENARIO_GOAL}</td>'
        f'<td>Coders — {LABEL_SCENARIO_CURRENT}</td>'
        f'<td>Basis</td></tr>'
    )
    body = ""
    for t in lanes:
        # --- goal (PRIMARY) rate + its provenance ---
        if t.get("goalSupported"):
            if t.get("goalCphIsUniform"):
                goal_cell = _fmt_cph(t.get("goalCph"))
            else:
                # Children of this type carry DIFFERENT approved goals. There
                # is no single rate to show, and averaging them would invent a
                # rate no goal sheet authorizes. The hours are still exact
                # because each child was costed at its own rate.
                goal_cell = ('<span class="cn-note">mixed by client — '
                             f'{_fmt_cph(t.get("goalCphDerived"))} implied</span>')
            _lvl = t.get("goalCphMatchLevel")
            if _lvl is not None:
                goal_cell += (f'<br><span class="cn-note">'
                              f'{"exact" if _lvl == 0 else "drop-client, type kept"}'
                              f' (L{_lvl})</span>')
        else:
            goal_cell = '<span class="cn-unsupported">no approved rate</span>'

        coders_goal = t.get("codersNeededGoal")
        coders_cur = t.get("codersNeededCurrent")
        goal_staff = (f'{coders_goal:,.1f}' if coders_goal is not None
                      else '<span class="cn-unsupported">uncosted</span>')
        # Same recession in the type table: the secondary scenario's number
        # sits in the note grey so the primary reads first on every row.
        cur_staff = (f'<span class="cn-note">{coders_cur:,.1f}</span>'
                     if coders_cur is not None
                     else '<span class="cn-unsupported">no recent rate</span>')
        # Overdue recovery shown as its own component, never folded silently.
        _og, _oc = (t.get("codersNeededGoalOverdue"),
                    t.get("codersNeededCurrentOverdue"))
        if _og:
            goal_staff += (f'<br><span class="cn-note">incl. {_og:,.1f} '
                           f'overdue recovery</span>')
        if _oc:
            cur_staff += (f'<br><span class="cn-note">incl. {_oc:,.1f} '
                          f'overdue recovery</span>')

        # A type can be PARTIALLY costed: some of its commitment children
        # carry an approved goal and others do not. `goalSupported` is true
        # in that case, so without this the row would render a coder number
        # that silently covers only part of the type's own volume — the same
        # "partial requirement looks complete" defect the lane gap guards
        # against, one grain further down.
        _t_unsup = t.get("goalUnsupportedRemaining") or 0.0
        if _t_unsup > 0:
            _t_sup = t.get("goalSupportedRemaining") or 0.0
            _t_tot = _t_sup + _t_unsup
            goal_staff += (
                f'<br><span class="cn-unsupported">partial</span>'
                f'<span class="cn-note"> — covers {_t_sup:,.0f} of '
                f'{_t_tot:,.0f} charts; {_t_unsup:,.0f} uncosted</span>')

        bits = []
        if t.get("goalSupported") and _t_unsup <= 0:
            bits.append("Costed at this type's own approved goal; coder needs "
                        "add into the lane total")
        elif t.get("goalSupported"):
            bits.append("Partly costed: only the children with an approved "
                        "goal are in the number beside it")
        else:
            bits.append(t.get("goalUnsupportedReason") or "No approved rate")
        if not t.get("rateSupported"):
            bits.append(t.get("unsupportedReason") or "")
        basis = " · ".join(b for b in bits if b)

        body += (
            f'<tr class="cn-type-row" data-cn-lane="{lane_key}" '
            f'data-coding-type="{t.get("codingType", "")}" '
            f'data-work-function="{t.get("workFunction", "")}">'
            f'<td class="cn-type-name">{t.get("codingType") or "—"}</td>'
            f'<td>{_fmt_vol(t.get("volumeRemaining"))}</td>'
            f'<td>{goal_cell}</td>'
            f'<td>{_fmt_cph(t.get("cphCurrent"))}</td>'
            f'<td>{goal_staff}</td>'
            f'<td>{cur_staff}</td>'
            f'<td><span class="cn-note">{basis}</span></td></tr>'
        )
    # Per-type NEEDS are published; a per-type GAP is not. The staffing proxy
    # counts coders per Source with no skill roster, so there is no per-type
    # supply to subtract from a per-type need.
    body += (
        f'<tr class="cn-type-row cn-type-foot" data-cn-lane="{lane_key}">'
        f'<td class="cn-type-name">—</td><td colspan="6">'
        f'<span class="cn-note">Coder need is shown per Coding Type; the '
        f'staffing gap is not. Available coders are known per Source and '
        f'work function only — the feed carries no coder-skill roster — so '
        f'the gap stays at lane level: this lane\'s own available proxy − '
        f'the sum of these type needs.</span>'
        f'</td></tr>')
    return head + body


def _cn_row_html(r: dict, lane_key: str = "") -> str:
    # ---- the gap cell (§C.6, §C.9) ------------------------------------
    # `gap` is the APPROVED-PRODUCTIVITY gap and is None whenever any
    # remaining volume in the lane is uncosted. A suppressed gap must not
    # render as an em-dash indistinguishable from "no data": the reader is
    # told the gap was withheld, why, and how much demand sits outside it.
    gap = r.get("gap")
    _unsup_ch = r.get("goalUnsupportedCharts") or 0.0
    _unsup_ty = r.get("goalUnsupportedTypes") or 0
    if gap is None and _unsup_ch > 0 and r.get("gapGoalPartial") is not None:
        # D-112: state-aware wording read off the lane. A costed shortage is
        # a lower bound; a costed surplus is described as capacity remaining
        # over the costed portion only. The complete gap stays withheld.
        gap_cell = (
            f'<span class="cn-unsupported">withheld</span>'
            f'<br><span class="cn-note">'
            f'{r.get("partialGapStatement") or partial_gap_statement(r)} '
            f'Costed portion: {_fmt_vol(r.get("goalSupportedCharts"))} charts.'
            f'</span>')
    elif gap is None:
        gap_cell = ('—<br><span class="cn-note">'
                    f'{r.get("gapBasis") or "Not calculable"}</span>')
    else:
        cls = "cn-gap-pos" if gap >= 0 else "cn-gap-neg"
        gap_cell = (f'<span class="{cls}">{"+" if gap >= 0 else "−"}'
                    f'{abs(gap):,.0f} · {r["gapLabel"]}</span>'
                    f'<br><span class="cn-note">{r.get("gapBasis") or ""}</span>')
    if r.get("scenarioCallout"):
        gap_cell += (f'<br><span class="cn-note cn-callout">'
                     f'{r["scenarioCallout"]}</span>')
    # Goal-integrity contract: any figure derived from the plan (goal) CPH
    # blend is labeled with its goal coverage whenever coverage < 100%,
    # and a zero-coverage lane shows plan figures as unavailable.
    _pcov = r.get("cphPlanCoveragePct")
    _cov_note = ""
    if _pcov is not None and _pcov < 1.0:
        _cov_note = (f' <span class="cn-note">(goal coverage '
                     f'{_pcov*100:.1f}% of productive minutes · unresolved '
                     f'scope {100-_pcov*100:.1f}% excluded)</span>')
    if r["kind"] == "coding":
        # PRIMARY = At approved productivity. The structural requirement the
        # approved rates imply. The execution scenario sits beside it, and the
        # overdue-recovery component is named on both rather than folded in.
        _ng, _nc = r.get("neededGoal"), r.get("neededCurrent")
        _ngo, _nco = (r.get("neededGoalOverdue") or 0.0,
                      r.get("neededCurrentOverdue") or 0.0)
        needed_cell = (
            f'<strong>{_fmt_res(_ng)}</strong> <span class="cn-note">'
            f'{LABEL_SCENARIO_GOAL}</span>')
        if _ngo:
            needed_cell += (f'<br><span class="cn-note">'
                            f'{_fmt_res(r.get("neededGoalFuture"))} to deadline '
                            f'+ {_fmt_res(_ngo)} overdue recovery (to Dec 31)'
                            f'</span>')
        # The SECONDARY scenario is recessed, not the primary boosted. Both
        # figures were 13 px / weight 400 in the same colour, so primacy rested
        # on bold-vs-regular and reading order alone — and the current-
        # productivity number is ALWAYS the larger of the two, because current
        # need exceeds approved need on every lane. Two adjacent same-size
        # numbers in a dense table invite a glance-read of the bigger one, so
        # the weak signal was pointing at the wrong figure. Dropping the
        # secondary into the note grey its own label already uses widens the
        # separation without adding weight to a dense table.
        needed_cell += (f'<br><span class="cn-note">{_fmt_res(_nc)} '
                        f'{LABEL_SCENARIO_CURRENT}</span>')
        if _nco:
            needed_cell += (f'<br><span class="cn-note">'
                            f'{_fmt_res(r.get("neededCurrentFuture"))} to deadline '
                            f'+ {_fmt_res(_nco)} overdue recovery (to Dec 31)'
                            f'</span>')
        if not r.get("goalComplete"):
            _s = r.get("goalCoverageShare")
            needed_cell += (
                f'<br><span class="cn-unsupported">partial requirement</span>'
                f'<span class="cn-note"> — covers '
                f'{(f"{_s*100:.1f}%" if _s is not None else "an unmeasured share")}'
                f' of remaining charts. '
                f'{r.get("goalUnsupportedStatement") or goal_unsupported_statement(_unsup_ch, _unsup_ty)}'
                f'</span>')
    else:
        needed_cell = (f'{_fmt_res(r.get("neededYearEndCurrent"))} '
                       f'<span class="cn-note">(year-end)</span>')
    # §4.4.1 — `capacityScope` is on every coding row and states that
    # plan-based needs are scoped to resolved-goal exposure. The words are in
    # the needed cell; the governed token was invisible to anything reading the
    # DOM, which is what the structural CN.6 re-pin resolves against.
    _scope_attr = (f' data-capacity-scope="{r["capacityScope"]}"'
                   if r.get("capacityScope") else "")

    # ---- Wave 3: Coding Type child lanes + the derived-rate disclosure ----
    type_html = _cn_type_rows_html(r, lane_key) if lane_key else ""
    lane_cell = f'<strong>{r["lane"]}</strong>'
    row_attrs = _scope_attr
    if type_html:
        lane_cell = (f'<span class="cn-ct-toggle" id="cn-toggle-{lane_key}">+'
                     f'</span>{lane_cell}<br><span class="cn-note">'
                     f'{r.get("codingTypeCount", 0)} coding types</span>')
        row_attrs += (f' class="cn-lane-parent" id="cn-lane-{lane_key}"'
                      f' onclick="cnToggleTypes(\'{lane_key}\')"'
                      f' role="button" tabindex="0" aria-expanded="false"')

    # The lane's requirement is Σ of per-type hours. The single rate shown
    # beside it is DERIVED FROM that sum to explain it, and is never the
    # input to it — a blended rate would let a fast type pay for a slow one.
    cph_cell = f'{_fmt_cph(r.get("cphCurrent"))}'
    if r.get("kind") == "coding" and r.get("derivedParentCph") is not None:
        cph_cell = (f'{_fmt_cph(r.get("derivedParentCph"))} '
                    f'<span class="cn-derived">derived</span>'
                    f'<br><span class="cn-note">Σ remaining ÷ Σ required '
                    f'hours — derived from the per-type hours to explain '
                    f'them, never used to produce them. Lane blend '
                    f'{_fmt_cph(r.get("cphCurrent"))} is not a basis for any '
                    f'figure in this row.</span>')
    if r.get("cphPlan") is not None:
        cph_cell += (f'<br><span class="cn-note">plan '
                     f'{_fmt_cph(r.get("cphPlan"))}</span>' + _cov_note)

    hours_note = ""
    if r.get("kind") == "coding":
        hours_note = (f'<br><span class="cn-note">Σ per-type required hours: '
                      f'{_fmt_hours(r.get("requiredHoursCurrent"))}</span>')
        _unsup = r.get("unsupportedRemainingCharts") or 0.0
        if _unsup > 0:
            hours_note += (
                f'<br><span class="cn-unsupported">{_unsup:,.0f} charts in '
                f'{r.get("unsupportedTypeCount", 0)} coding type(s) have no '
                f'supported rate and are NOT costed above — unsupported '
                f'demand, not zero hours</span>')

    return (
        f'<tr{row_attrs}>'
        f'<td>{lane_cell}</td>'
        f'<td>{_fmt_vol(r.get("volumeRemaining"))}'
        + (f'<br><span class="cn-note">incl. {r["volumeOverdue"]:,.0f} past-'
           f'deadline</span>' if r.get("volumeOverdue") else "")
        + f'</td>'
        f'<td>{cph_cell}</td>'
        f'<td>{_fmt_res(r.get("available"))}'
        + (f'<br><span class="cn-note">{r["availabilityLabel"]}</span>'
           if r.get("availabilityLabel") else "")
        + (f'<br><span class="cn-note">{r["availabilityReason"]}</span>'
           if r.get("availabilityState") not in (None, AVAIL_RESOLVED)
           and r.get("availabilityReason") else "")
        + f'</td>'
        f'<td>{needed_cell}{hours_note}</td>'
        f'<td>{gap_cell}</td>'
        f'<td>{_conf_chip(r["confidence"])}<br>'
        f'<span class="cn-note">{r["basisWindow"]}<br>{r["proxySource"]}<br>'
        f'{r["caveat"]}</span></td>'
        f'</tr>'
        f'<tr><td></td><td colspan="6" class="cn-lever">{r["lever"]}</td></tr>'
        f'{type_html}'
    )


def render_capacity_tab_html(data: dict) -> str:
    # §4.4.0(b). The residual is computed on the CURRENT-PACE CPH only;
    # `neededDeadlineTruePlan` is produced but never drives `gap`. Showing both
    # bases side by side invites the reader to assume the plan column made the
    # residual, so the column that DID say so, in the header rather than only
    # in a footnote.
    head = (
        '<tr><th>Function / Source</th><th>Volume remaining</th>'
        '<th>CPH<br><span class="cn-note">current pace — this is the basis '
        'the gap is computed on; plan shown beneath for reference only'
        '</span></th>'
        '<th>Resources available (proxy)</th>'
        '<th>Resources needed</th><th>Gap / cushion</th>'
        '<th>Confidence & basis</th></tr>'
    )
    coding_html = "".join(
        _cn_row_html(r, lane_key=f"cd{_i}")
        for _i, r in enumerate(data["coding"]))
    downstream_html = "".join(
        _cn_row_html(r, lane_key=f"ds{_i}")
        for _i, r in enumerate(data["downstream"]))
    # The expander script travels with the markup it operates on rather than
    # through the tracker's head-injection block: `Onshore_Monthly_Tracker.py`
    # is a shared surface with a live editor on it, and this module already
    # owns both its CSS and its markup.
    return f'''
    <script>{CN_EXPAND_JS}</script>
    <h3>Demand, capacity and residual by lane</h3>
    <div class="cn-method"><strong>{data["methodLine"]}</strong><br>
    The leading lane holds its position under every method choice tested; the
    ordering among the lanes below it is method-sensitive.
    <details class="cn-how"><summary>How this is calculated</summary>
    <p>Needs = remaining committed volume ÷ CPH basis ÷ {data["hoursPerDay"]}h/day
    (a locked planning assumption) ÷ working days.
    Primary horizon is <strong>deadline-true</strong> (finish every window on
    its own deadline); the <strong>year-end reference</strong> matches the
    Executive Summary Required-Pace card (all remaining volume by Dec 31,
    {data["workingDaysToYearEnd"]} working days). CPH bases: trailing
    {data["trailingWindowBdays"]}-business-day actual ("current pace") and the
    goal blend ("plan") weighted over RESOLVED (L0-L5) goal exposure only —
    productive minutes with no resolvable CPH goal are excluded from the plan
    basis and disclosed per lane. Downstream demand is the expected wave
    derived from remaining committed coding work and carries that estimate's
    confidence rating. Data through {data["todayStr"]}. This view is an
    estimate for planning conversation — visibility only; follow-up planning
    is managed in the improvement program, outside this dashboard.</p>
    <p>Three method choices affect how lanes are ordered, and none of them
    affects every lane equally: the capacity proxy is a lower bound whose
    tightness differs by lane; the plan-CPH basis yields a smaller requirement
    than the current-pace basis, by roughly 9% to 57% depending on the lane;
    and the rate window is a choice to which lanes respond unequally — one
    change to it increases some lanes' gaps and reduces others'. The leading
    lane's margin is wide enough that none of the three reorders it. The lanes
    beneath it sit close enough together that any of the three can.</p>
    </details></div>
    <h4>Coding — by Source</h4>
    <table class="cn-table"><thead>{head}</thead>
    <tbody>{coding_html}</tbody></table>
    <h4>Downstream — derived demand</h4>
    <table class="cn-table"><thead>{head}</thead>
    <tbody>{downstream_html}</tbody></table>
    <div class="cn-note">Downstream functions use the standard work-function
    groupings (N&amp;U = NUQA + 2QA + Vendor QA; PercentQA exact commitment-row rate;
    NPI empirical from Gamma NPI Research). "Resources available" is a
    share-weighted auditor proxy, not a roster. Rows degrade to
    Cannot&nbsp;Evaluate rather than publishing a number on stale or missing
    inputs.</div>
    '''
