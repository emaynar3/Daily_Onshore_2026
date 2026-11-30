"""
Onshore Operations — Monthly Goal Tracker v1.1
================================================
Tracks daily production trends against monthly Chart_Count goals.
Reads Daily_Onshore_2026.csv and outputs a self-contained HTML dashboard.

Insights provided:
  - Monthly goal progress (Apr / May / Jun) with daily pace
  - Mix-adjusted daily goals (expected volume based on chart type CPH)
  - Breakdown by Coding_Type (with Review_Case fallback), Segment, Source, UHC vs NonUHC
  - Review_Case breakdown, CPH trend, Avg-Pages density trend


Author: VH Pinheiro
Version: 1.1.0
"""
from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, date
from pathlib import Path

import cph_goals
import canonical_numeric
import execution_clock
import goal_remediation
import paths

# ============================================================================
# CONFIGURATION — QUARTERLY GOALS
# ============================================================================
# Quarterly (monthly) volume goals.
# O-F (2026-06-22): goals now load from Data_Source/Quarterly_Goals.csv when
# present (VH-maintained); this dict is the FALLBACK used only when the file is
# missing/unreadable, so the dashboard never regresses. To change a goal, edit
# the CSV — no code change. `load_quarterly_goals()` (below) builds the live
# QUARTERLY_GOALS from the file or this fallback.

# This is the value a BLANK cell resolves to (see `load_quarterly_goals`), which
# makes it a goal OF RECORD, not merely a cosmetic default — so what it holds is
# a semantic choice, not housekeeping:
#
#   * a CLOSED quarter carries its authorized goals, so a blanked cell cannot
#     regress a settled number. D-74 syncs Q2 to the goals D-73 authorizes; it
#     previously held the pre-refresh 1,478,908 / 1,734,301 / 1,594,923, so a
#     blank Q2 cell silently resurrected a SUPERSEDED goal.
#   * an OPEN quarter stays ZERO, so a blank cell reads as UNSET_SOURCE. This is
#     the unsourced contract (GG.2, UG.*, VS.*) and it must stay exercisable:
#     filling these in would make "blank" mean "the last authorized goal" and no
#     fixture could reach the unset state at all.
_FALLBACK_QUARTERLY_GOALS = {
    "2026-Q1": {
        "label": "Q1 2026",
        "months": {
            "2026-01": {"label": "January 2026",  "goal": 0},
            "2026-02": {"label": "February 2026", "goal": 0},
            "2026-03": {"label": "March 2026",    "goal": 0},
        },
    },
    "2026-Q2": {
        "label": "Q2 2026",
        "months": {
            "2026-04": {"label": "April 2026", "goal": 1_320_644},
            "2026-05": {"label": "May 2026",   "goal": 1_165_194},
            "2026-06": {"label": "June 2026",  "goal": 1_039_481},
        },
    },
    "2026-Q3": {
        "label": "Q3 2026",
        "months": {
            "2026-07": {"label": "July 2026",      "goal": 0},
            "2026-08": {"label": "August 2026",    "goal": 0},
            "2026-09": {"label": "September 2026", "goal": 0},
        },
    },
    "2026-Q4": {
        "label": "Q4 2026",
        "months": {
            "2026-10": {"label": "October 2026",  "goal": 0},
            "2026-11": {"label": "November 2026", "goal": 0},
            "2026-12": {"label": "December 2026", "goal": 0},
        },
    },
}


def get_quarter_key(month_key: str) -> str:
    """'2026-04' → '2026-Q2'"""
    year = month_key[:4]
    month = int(month_key[5:7])
    q = (month - 1) // 3 + 1
    return f"{year}-Q{q}"


# CAP-WP0R / CAP-BL-003 — quarterly-goal SOURCE STATE.
#
# The numeric transport value is unchanged: an un-set month still carries
# `goal = 0`, so every existing consumer, aggregate and pinned KPI reconciles
# bit-for-bit. What was missing is that 0 was doing double duty — it meant both
# "the approved goal is zero" and "no goal has been supplied", and nothing in
# the payload could tell those apart. `goalState` carries that distinction
# independently, so a consumer can refuse to compute attainment against a goal
# that was never set instead of inferring it from a magic zero.
GOAL_STATE_SOURCED = "SOURCED"
GOAL_STATE_UNSET_SOURCE = "UNSET_SOURCE"

# CAP-WP0R-R1 / CAP-BL-003 rendering contract.
#
# Independent review CAP-M0 finding: the payload correctly carried
# goalValue=0 + goalState=UNSET_SOURCE, but the dashboard still rendered
# "Goal: 0 charts", "/ 0" and a "Behind" badge — presenting a goal that was
# never set as a real business target, and deriving a pace verdict from it.
#
# Binding rule: every goal-dependent calculation and every goal-dependent
# rendering branches on `goalState == SOURCED`, NEVER on `goal > 0` and never on
# truthiness of the numeric value. The numeric zero survives only as legacy
# transport.
# CAP-WP0R-R1 / Correction 7 — INJECTABLE GENERATION CLOCK.
#
# Independent review CAP-M0 finding: gate 6.5.F normalised the JSON
# `generatedAt` field but NOT the rendered footer `Generated YYYY-MM-DD
# HH:MM`. Two renders straddling a minute boundary therefore differed in the
# footer and the determinism gate failed. That is a genuine, reproducible
# defect in the gate's normalisation — it was previously and incorrectly
# attributed to OneDrive mutation.
#
# The fix is an injected clock rather than wider string-stripping: freezing the
# stamp makes the two renders TRULY identical, so the gate keeps its full power
# to detect a real content difference. Normalising more text would instead widen
# the blind spot.
#
# CAP-WP0R-R1 / independent re-review finding 6 — ONE clock, not one override.
#
# The Correction-7 fix froze only THIS stamp. Six other wall-clock samples
# survived in this module alone (future-date guards, the pace `today` fallback,
# two `calendar_today_str` samples, the freshness execution day), plus more in
# `orchestrator`, `capacity_needed` and `exec_summary`. A single execution could
# therefore straddle midnight and stamp two different dates, and the determinism
# gate was blind to every execution-derived value except the footer.
#
# All of them now read `execution_clock`, which samples the wall clock once per
# process and is injectable in-process and via CAP_EXECUTION_CLOCK. The former
# `GENERATED_AT_OVERRIDE` module global is deliberately GONE: two override
# mechanisms is the defect, not the fix.


def generated_at_now() -> str:
    """Generation stamp for metadata and footer; from the one execution clock."""
    return execution_clock.execution_stamp()


# Release identity — the ONE source for the app version. The rendered footer,
# the metadata block, and RELEASE_NOTES_v<major.minor>.md must all agree with
# this constant; gate RID.1 derives all three from it (2026-08-05 close-out 2A:
# the v1.5 candidate shipped self-identified as v1.4.0 because this string was
# hardcoded at the metadata site).
APP_VERSION = "1.6.4"

GOAL_UNAVAILABLE_STATUS = "Goal unavailable"
GOAL_UNAVAILABLE_COLOR = "#7D7F81"          # neutral; never red/green
GOAL_UNAVAILABLE_DISPLAY = "&mdash;"


def repo_relative(path) -> str:
    """A path as printed in logs: repo-relative where possible.

    CAP-WP0R-R1 / independent review round 3, finding 5. Build logs carried
    ABSOLUTE paths, so the same code in two checkouts produced different log
    bytes. The capture identity binds to the SHA-256 of one of those logs,
    which meant re-running the documented capture procedure from a fresh clone
    produced a DIFFERENT Capture_ID — reproducible artifacts but an
    unreproducible identity. Printing the path relative to the repository root
    removes the only location-dependent bytes in the log. Paths outside the
    repository print in full; nothing the build reads is outside it.
    """
    try:
        return str(Path(path).resolve().relative_to(paths.ROOT))
    except (ValueError, OSError):
        return str(path)


def goal_is_sourced(goal_state) -> bool:
    """The ONLY sanctioned test for whether a goal may drive output."""
    return goal_state == GOAL_STATE_SOURCED


def goal_display(goal, goal_state, formatter) -> str:
    """Render a goal, or an em-dash when no goal was ever supplied."""
    return formatter(goal) if goal_is_sourced(goal_state) else GOAL_UNAVAILABLE_DISPLAY


def goal_status(status_label, status_color, goal_state):
    """Collapse any goal-derived pace verdict when the goal is unsourced."""
    if goal_is_sourced(goal_state):
        return status_label, status_color
    return GOAL_UNAVAILABLE_STATUS, GOAL_UNAVAILABLE_COLOR


# CAP-WP0R-R1 / independent review round 3, finding 1 — STRUCTURAL suppression.
#
# The round-2 fix suppressed the goal NUMBER at some sites but left the goal
# LABEL, the unit and the goal-relative verdict behind, so the document still
# said "Goal 0 charts target", "— of goal", "Required to meet July goal 0
# charts/day" and "0%" month overlays. The independent review is right that a
# phrase-list gate cannot close that: the values were still being CALCULATED
# and rendered, and a new phrasing would leak again.
#
# The rule below is the whole contract: a goal-relative fact is a value AND its
# label AND its unit AND its colour. They are produced together or not at all.
# Nothing here hides a node after computing goal semantics — when the state is
# not SOURCED there is no goal-derived value to hide.

#: Label-side token. Distinct from GOAL_UNAVAILABLE_STATUS (a pace verdict) so
#: a reviewer can tell "no goal was set" from "the goal exists but pace is
#: unknown".
GOAL_UNAVAILABLE_LABEL = "Goal not set"


def goal_unit(unit: str, goal_state) -> str:
    """A unit suffix survives only when a real goal stands behind it."""
    return unit if goal_is_sourced(goal_state) else ""


def goal_value_html(goal, goal_state, formatter, unit: str = "") -> str:
    """A goal target with its unit, or the governed unavailable token."""
    if not goal_is_sourced(goal_state):
        return GOAL_UNAVAILABLE_DISPLAY
    return f"{formatter(goal)}{unit}"


def goal_metric_html(value_html: str, label: str, goal_state) -> str:
    """A goal-RELATIVE metric: value and label are suppressed as one unit.

    Suppressing only the value is what produced "— of goal": a sentence that
    still asserts a goal frame exists.
    """
    if not goal_is_sourced(goal_state):
        return GOAL_UNAVAILABLE_LABEL
    return f"{value_html} {label}"


def goal_attainment_html(actual, goal, goal_state) -> str:
    """Percent-of-goal, or the governed unavailable token. Never computed when
    the goal is unsourced, so no numeric substitute can be derived from zero."""
    if not goal_is_sourced(goal_state):
        return GOAL_UNAVAILABLE_LABEL
    return f"{pct(pct_of_goal(actual, goal))} of goal"


def goal_neutral_class(css_class: str, goal_state) -> str:
    """Strip a verdict colour class when no goal justifies a verdict."""
    return css_class if goal_is_sourced(goal_state) else ""


# CAP-WP0R-R2 / independent review round 4, finding 1 — goal-relative VISUAL
# semantics.
#
# Round 3 closed the textual leaks but left the *encoding* behind: two call
# sites still performed their own `value >= goal` comparison and picked a
# colour from the result. With an unsourced goal the transported goal is a
# zero, every forecast trivially "meets" it, and the document painted success
# green over a target that does not exist. `_bl_color` did the same thing by
# defaulting the crowned bottom-line accent to green whenever `_proj_behind`
# was False — which is exactly what an unsourced goal produces.
#
# Suppressing those three variables one at a time would leave the defect
# available to the next call site. The structural rule is that a goal-relative
# comparison is not something a call site may perform: it happens HERE, once,
# and returns a VERDICT rather than a number. A verdict carries its own
# governance state, so there is no way to render an encoding without having
# gone through the state check that produces it.

GOAL_VERDICT_MEETS = "MEETS"
GOAL_VERDICT_BEHIND = "BEHIND"
#: No sourced goal stands behind the comparison, so no verdict exists. This is
#: distinct from MEETS: "we cannot say" is not "we are fine".
GOAL_VERDICT_UNAVAILABLE = "UNAVAILABLE"


def goal_relative_verdict(value, goal, goal_state) -> str:
    """The ONLY sanctioned place a value may be compared against a goal.

    Returns UNAVAILABLE whenever the goal is not SOURCED, so a transported
    zero can never be compared and can never yield a success verdict. Call
    sites branch on the verdict; they never see the operands.
    """
    if not goal_is_sourced(goal_state):
        return GOAL_VERDICT_UNAVAILABLE
    try:
        return (GOAL_VERDICT_MEETS if float(value) >= float(goal)
                else GOAL_VERDICT_BEHIND)
    except (TypeError, ValueError):
        return GOAL_VERDICT_UNAVAILABLE


def goal_verdict_class(verdict: str, *, meets: str, behind: str,
                       unavailable: str = "") -> str:
    """A CSS class chosen by verdict. UNAVAILABLE yields no verdict class."""
    if verdict == GOAL_VERDICT_MEETS:
        return meets
    if verdict == GOAL_VERDICT_BEHIND:
        return behind
    return unavailable


def goal_verdict_color(verdict: str, *, meets: str, behind: str,
                       unavailable: str = GOAL_UNAVAILABLE_COLOR) -> str:
    """A colour chosen by verdict. UNAVAILABLE yields the governed neutral."""
    if verdict == GOAL_VERDICT_MEETS:
        return meets
    if verdict == GOAL_VERDICT_BEHIND:
        return behind
    return unavailable


def _goal_state(goal) -> str:
    """Zero is never an approved goal (CAP-BL-003)."""
    try:
        return GOAL_STATE_SOURCED if float(goal) > 0 else GOAL_STATE_UNSET_SOURCE
    except (TypeError, ValueError):
        return GOAL_STATE_UNSET_SOURCE


def _stamp_goal_states(quarters: dict) -> dict:
    """Attach `goalState` to every month on every return path of the loader."""
    for qcfg in quarters.values():
        for mcfg in (qcfg.get("months") or {}).values():
            mcfg["goalState"] = _goal_state(mcfg.get("goal"))
    return quarters


# ---------------------------------------------------------------------------
# GOAL-CELL GRAMMAR (D-52) — the single authoritative validator.
#
# This exists because the loader previously parsed goal cells with
# `int(float(raw))`, which SILENTLY COERCED values it should have refused:
# `1094923.5` became `1094923`, `1e6` became `1000000`, `-5` became `-5`, and
# `1094923.0` looked canonical. A goal is an approved commitment number; a
# rounded or reinterpreted goal is a fabricated goal, and it would then be
# pinned into the KPI baseline as though it had been authorized.
#
# THE GRAMMAR, stated exactly. A populated goal cell must match
# `^[1-9][0-9]*$` — a plain positive base-10 integer literal:
#   * no sign (`+1`, `-1` rejected: a goal is a positive commitment);
#   * no zero (`0`, `-0` rejected: CAP-BL-003 already reserves 0 for
#     UNSET_SOURCE, so an explicit 0 is ambiguous by construction);
#   * no decimal point, even a trailing `.0` (`1094923.5`, `1094923.0`);
#   * no exponent (`1e6`, `1.094923e6`);
#   * no digit grouping or internal spaces (`1,094,923`, `1 094 923`);
#   * no trailing or leading non-digits (`1094923abc`);
#   * no surrounding whitespace — a "plain integer literal" is the whole cell;
#   * NO LEADING ZEROS (`0001`). Leading zeros are NOT permitted: the CSV
#     contract documents the column only as "integer monthly chart goal", and
#     nothing in it explicitly permits a zero-padded form, so under the
#     "reject unless explicitly permitted" rule they are refused.
#
# An EMPTY cell (`""`) remains valid and means UNSET_SOURCE. A cell that is
# populated with whitespace only (`"   "`) is NOT empty and is REJECTED, so a
# cell cannot be silently emptied by stray spaces.
#
# Nothing here coerces. A malformed populated cell raises and fails the build.
# ---------------------------------------------------------------------------
GOAL_CELL_PATTERN = r"^[1-9][0-9]*$"
_GOAL_CELL_RE = re.compile(GOAL_CELL_PATTERN)
# Period-key grammar, enforced alongside the goal grammar so a malformed or
# duplicated MonthKey cannot quietly land a goal on the wrong month.
MONTH_KEY_PATTERN = r"^[0-9]{4}-(0[1-9]|1[0-2])$"
_MONTH_KEY_RE = re.compile(MONTH_KEY_PATTERN)
GOAL_GRAMMAR_DESCRIPTION = (
    "a plain positive base-10 integer literal matching "
    f"{GOAL_CELL_PATTERN} — no sign, no zero, no decimal point (not even "
    "'.0'), no exponent, no digit grouping, no leading zeros and no "
    "surrounding whitespace; an EMPTY cell means UNSET_SOURCE"
)


class GoalCellGrammarError(ValueError):
    """A populated goal cell violated `GOAL_CELL_PATTERN`.

    Carries the locating fields the operator needs to fix the source row.
    """

    def __init__(self, *, month_key: str, raw: str, reason: str,
                 source: str = "", column: str = "Goal"):
        self.month_key = month_key
        self.raw = raw
        self.reason = reason
        self.source = source
        self.column = column
        super().__init__(
            f"malformed quarterly goal cell — "
            f"MonthKey={month_key or '<missing>'!s} "
            f"column={column} "
            f"raw={raw!r} "
            f"reason={reason}"
            + (f" source={source}" if source else "")
            + f"; expected {GOAL_GRAMMAR_DESCRIPTION}"
        )


def _goal_cell_reason(raw: str) -> str:
    """Name WHY `raw` fails the grammar, for an actionable diagnostic."""
    if raw.strip() == "":
        return "cell is populated with whitespace only (an unset goal must be a truly empty cell)"
    if raw != raw.strip():
        return "value carries surrounding whitespace"
    if raw[:1] in "+-":
        return "value carries a sign; a goal must be a positive unsigned integer"
    if "," in raw or " " in raw:
        return "value uses digit grouping (comma or space separators)"
    if "e" in raw.lower() and any(c.isdigit() for c in raw):
        return "value uses scientific/exponent notation"
    if "." in raw:
        return ("value is a decimal literal; goals are whole charts and are "
                "never rounded or truncated")
    if raw in ("0", "00"):
        return ("explicit zero is not an approved goal; leave the cell EMPTY "
                "to mean UNSET_SOURCE (CAP-BL-003)")
    if raw.isdigit() and raw[0] == "0":
        return "value carries leading zeros, which the CSV contract does not permit"
    if not raw.isdigit():
        return "value contains characters that are not decimal digits"
    return "value does not match the goal-cell grammar"


def parse_goal_cell(raw, *, month_key: str = "", source: str = ""):
    """THE authoritative goal-cell parser. Returns `int` or `None`; never coerces.

    `None` means the cell is empty (UNSET_SOURCE). Any populated cell that does
    not match `GOAL_CELL_PATTERN` raises `GoalCellGrammarError` — it is never
    rounded, re-based, sign-flipped or otherwise reinterpreted.

    Both the production loader and the smoke gate that validates the source
    call this one function, so the grammar cannot drift between them.
    """
    if raw is None:
        return None
    text = str(raw)
    if text == "":
        return None
    if not _GOAL_CELL_RE.match(text):
        raise GoalCellGrammarError(month_key=month_key, raw=text,
                                   reason=_goal_cell_reason(text),
                                   source=source)
    return int(text)


def load_quarterly_goals(path=None) -> dict:
    """O-F: build the QUARTERLY_GOALS dict from Data_Source/Quarterly_Goals.csv.

    CSV contract — columns (header required): `QuarterKey, MonthKey, Label, Goal`
      - QuarterKey: e.g. 2026-Q2
      - MonthKey:   e.g. 2026-04   (YYYY-MM), matching `MONTH_KEY_PATTERN`,
                    appearing exactly once
      - Label:      e.g. April 2026
      - Goal:       `GOAL_CELL_PATTERN` — a plain positive base-10 integer
                    literal, or an EMPTY cell for an un-set month.
                    Leading zeros are NOT permitted; see `parse_goal_cell`.

    D-52 — FAILS LOUDLY, NEVER COERCES. A populated `Goal` cell that violates
    the grammar, a malformed `MonthKey`, or a duplicated `MonthKey` raises
    `GoalCellGrammarError`, which is NOT caught below and therefore fails the
    build with a non-zero exit and a diagnostic naming the MonthKey, the
    column, the offending raw value and the reason. Only an EMPTY goal cell
    falls back to the hardcoded value.

    Returns the same shape as the hardcoded fallback:
      {quarterKey: {"label": ..., "months": {monthKey: {"label":..,"goal":int}}}}

    Falls back to `_FALLBACK_QUARTERLY_GOALS` when the file is missing or
    unreadable, and — for any individual blank/invalid Goal cell — to the
    fallback's value for that month (so a half-filled file never regresses a
    known goal). Validation/visibility is handled by
    `quarterly_goals_dq_warnings()`, called by the orchestrator.
    """
    path = path or paths.QUARTERLY_GOALS_CSV
    if not path.exists():
        return _stamp_goal_states({k: {"label": v["label"], "months": {mk: dict(m) for mk, m in v["months"].items()}}
                for k, v in _FALLBACK_QUARTERLY_GOALS.items()})
    try:
        out: dict = {}
        seen_months: set = set()
        with open(path, newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                qk = (row.get("QuarterKey") or "").strip()
                mk = (row.get("MonthKey") or "").strip()
                if not qk or not mk:
                    continue
                label = (row.get("Label") or mk).strip()
                if mk in seen_months:
                    raise GoalCellGrammarError(
                        month_key=mk, raw=str(row.get("Goal")),
                        reason=("duplicate MonthKey — each month must appear "
                                "exactly once, so a goal cannot be silently "
                                "overwritten by a later row"),
                        column="MonthKey", source=str(path))
                seen_months.add(mk)
                if not _MONTH_KEY_RE.match(mk):
                    raise GoalCellGrammarError(
                        month_key=mk, raw=mk,
                        reason="MonthKey is not a YYYY-MM period key",
                        column="MonthKey", source=str(path))
                # D-52: THE authoritative grammar. Never `int(float(raw))` —
                # that silently coerced decimals, exponents and signs into
                # goals that had never been authorized. A malformed populated
                # cell now RAISES and fails the build.
                goal = parse_goal_cell(row.get("Goal"), month_key=mk,
                                       source=str(path))
                if goal is None:
                    # EMPTY cell only → fall back to the hardcoded value for
                    # this month if known, else 0. A half-filled file never
                    # regresses a known goal; a MALFORMED file never loads.
                    goal = (_FALLBACK_QUARTERLY_GOALS.get(qk, {})
                            .get("months", {}).get(mk, {}).get("goal", 0))
                out.setdefault(qk, {"label": f"{qk[-2:]} {qk[:4]}", "months": {}})
                out[qk]["months"][mk] = {"label": label, "goal": goal}
        return _stamp_goal_states(out or {k: {"label": v["label"], "months": {mk: dict(m) for mk, m in v["months"].items()}}
                       for k, v in _FALLBACK_QUARTERLY_GOALS.items()})
    except (OSError, csv.Error):
        return _stamp_goal_states({k: {"label": v["label"], "months": {mk: dict(m) for mk, m in v["months"].items()}}
                for k, v in _FALLBACK_QUARTERLY_GOALS.items()})


# Live goals: file-based when present, hardcoded fallback otherwise.
QUARTERLY_GOALS = load_quarterly_goals()


def quarterly_goals_dq_warnings(today_str: str) -> list[dict]:
    """O-F data-quality rows for the quarterly-goals source (orchestrator adds
    these to dq_warnings so they surface in the freshness banner + CSV):
      - file missing → INFO (using hardcoded fallback)
      - active-quarter month(s) with zero/blank goal → WARN (goals not set)
    """
    warnings: list[dict] = []
    _qg_name = paths.QUARTERLY_GOALS_CSV.name  # filename via paths SSOT (gate 6.5.D)
    if not paths.QUARTERLY_GOALS_CSV.exists():
        warnings.append({
            "source_file": _qg_name,
            "check": "quarterly_goals_missing",
            "key": "",
            "severity": "INFO",
            "detail": (f"{_qg_name} not found — monthly goals use the hardcoded "
                       f"fallback. Create the file to manage goals as data."),
        })
    try:
        _qk, _qcfg = get_active_quarter(today_str)
        zero_months = [mk for mk, m in _qcfg.get("months", {}).items()
                       if not m.get("goal")]
        if zero_months:
            warnings.append({
                "source_file": _qg_name,
                "check": "quarterly_goals_zero_active",
                "key": _qk,
                "severity": "WARN",
                "detail": (f"active quarter {_qk} has no goal set for "
                           f"{', '.join(sorted(zero_months))} — % vs goal is "
                           f"unreliable until VH populates these in {_qg_name}"),
            })
    except (ValueError, KeyError):
        pass
    return warnings


def get_active_quarter(today_str: str) -> tuple:
    """Return (quarter_key, quarter_config) for the quarter containing today."""
    mk = get_month_key(today_str)
    qk = get_quarter_key(mk)
    qcfg = QUARTERLY_GOALS.get(qk)
    if not qcfg:
        # Fallback: build a stub
        year = mk[:4]
        month = int(mk[5:7])
        q = (month - 1) // 3 + 1
        first_m = (q - 1) * 3 + 1
        qcfg = {
            "label": f"Q{q} {year}",
            "months": {
                f"{year}-{first_m + i:02d}": {"label": f"Month {first_m + i}", "goal": 0}
                for i in range(3)
            },
        }
    return qk, qcfg

# Source CSV + output HTML routed through paths.py (Phase 6.5).
SOURCE_CSV = paths.DAILY_ONSHORE_CSV
OUTPUT_HTML = paths.OUTPUT_HTML


# ============================================================================
# DATA LOADING
# ============================================================================

def _normalize_status_date(s: str) -> str:
    """Coerce a StatusDate cell to ISO YYYY-MM-DD. Upstream CSV switched
    formats from ISO to M/D/YY; absorb both."""
    s = (s or "").strip()
    if not s:
        return s
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return s
    for fmt in ("%m/%d/%y", "%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s


def load_data(csv_path: Path) -> list[dict]:
    """Load CSV into list of dicts with type coercion.

    Coding_Type handling: when Coding_Type is NULL/empty the row defaults to
    FTC (first-time coding). NOTE: an earlier design intended a Review_Case
    fallback instead — that was never implemented; the FTC default is what
    ships and what the mix-adjusted expected-volume pool is built on. If the
    Review_Case fallback is ever wanted, it is a business decision (it
    changes breakdown categories), not a doc fix.

    Rows whose numeric columns fail coercion are dropped, but no longer
    silently: the dropped count is printed and stashed on
    `load_data.last_dropped` for the caller to surface.
    """
    rows = []
    dropped = 0
    with open(csv_path, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                row["Chart_Count"] = float(row.get("Chart_Count", 0) or 0)
                row["Minutes"] = float(row.get("Minutes", 0) or 0)
                row["CPH"] = float(row.get("CPH", 0) or 0)
                row["Avg-Pages"] = float(row.get("Avg-Pages", 0) or 0)
                raw_uc = (row.get("Unique_Coders", "") or "").strip()
                if not raw_uc or raw_uc.upper() == "NULL":
                    row["Unique_Coders"] = 0
                else:
                    try:
                        row["Unique_Coders"] = int(float(raw_uc))
                    except (TypeError, ValueError):
                        row["Unique_Coders"] = 0
                row["StatusDate"] = _normalize_status_date(row.get("StatusDate", ""))
                row["Source"] = row.get("Source", "").strip()
                row["Segment"] = row.get("Segment", "").strip()
                row["Review_Type"] = row.get("Review_Type", "").strip()
                row["Review_Case"] = row.get("Review_Case", "").strip()
                row["ISUHC"] = row.get("ISUHC", "").strip()

                # Coding_Type: if NULL/empty, default to FTC (first-time coding)
                raw_ct = row.get("Coding_Type", "").strip()
                row["_Coding_Type_Raw"] = raw_ct
                if not raw_ct or raw_ct == "NULL":
                    row["Coding_Type"] = "FTC"
                    row["_Coding_Type_Normalization"] = "BLANK_OR_NULL_TO_FTC"
                else:
                    row["Coding_Type"] = raw_ct
                    row["_Coding_Type_Normalization"] = "TRIM_EXACT_SOURCE_LABEL"

                rows.append(row)
            except (ValueError, TypeError):
                dropped += 1
                continue
    load_data.last_dropped = dropped
    if dropped:
        print(f"WARNING: load_data dropped {dropped} malformed row(s) from "
              f"{csv_path.name} (numeric coercion failure) — volume in those "
              f"rows is NOT in the dashboard")
    print(f"Loaded {len(rows)} rows from {repo_relative(csv_path)}")
    return rows


def get_month_key(date_str: str) -> str:
    """'2026-04-11' → '2026-04'"""
    return date_str[:7]


# ============================================================================
# AGGREGATION HELPERS
# ============================================================================

def aggregate_monthly(data: list[dict]) -> dict:
    """Aggregate Chart_Count by month."""
    monthly = defaultdict(float)
    for row in data:
        mk = get_month_key(row["StatusDate"])
        monthly[mk] += row["Chart_Count"]
    return dict(monthly)


def aggregate_daily(data: list[dict]) -> dict:
    """Aggregate Chart_Count by date."""
    daily = defaultdict(float)
    for row in data:
        daily[row["StatusDate"]] += row["Chart_Count"]
    return dict(sorted(daily.items()))


def aggregate_daily_minutes(data: list[dict]) -> dict:
    """Aggregate Minutes by date."""
    daily = defaultdict(float)
    for row in data:
        daily[row["StatusDate"]] += row["Minutes"]
    return dict(sorted(daily.items()))


UHC_CATEGORY_ORDER = {"UHC": 0, "Non-UHC": 1}


def classify_uhc(value) -> str:
    """Return the established binary UHC classification for one source value.

    The production extract serializes its numeric flag as ``1.0`` / ``0.0``;
    fixtures and mapping-era sources also use ``1`` or ``Y``. These are label
    representations of the existing flag, not new business categories. A row
    is UHC only when the flag is explicitly affirmative; every other value is
    Non-UHC, preserving the repository's mutually-exclusive, collectively-
    exhaustive binary contract.
    """
    raw = str(value or "").strip().upper()
    if raw in {"Y", "YES", "TRUE"}:
        return "UHC"
    try:
        return "UHC" if float(raw) == 1.0 else "Non-UHC"
    except (TypeError, ValueError):
        return "Non-UHC"


def aggregate_by_dimension(data: list[dict], dim: str, month_key: str = None) -> dict:
    """Aggregate Chart_Count by a given dimension, optionally filtered to a month."""
    agg = defaultdict(float)
    for row in data:
        if month_key and get_month_key(row["StatusDate"]) != month_key:
            continue
        key = row.get(dim, "Unknown") or "Unknown"
        if dim == "ISUHC":
            key = classify_uhc(key)
        agg[key] += row["Chart_Count"]
    if dim == "ISUHC":
        return dict(sorted(agg.items(), key=lambda item: UHC_CATEGORY_ORDER[item[0]]))
    return dict(sorted(agg.items(), key=lambda x: -x[1]))


def compute_cph_trend(data: list[dict]) -> dict:
    """Compute daily weighted CPH (total charts / total hours)."""
    daily_charts = defaultdict(float)
    daily_minutes = defaultdict(float)
    for row in data:
        d = row["StatusDate"]
        daily_charts[d] += row["Chart_Count"]
        daily_minutes[d] += row["Minutes"]

    trend = {}
    for d in sorted(daily_charts.keys()):
        hours = daily_minutes[d] / 60.0
        trend[d] = round(daily_charts[d] / hours, 2) if hours > 0 else 0
    return trend


def compute_avg_pages_trend(data: list[dict]) -> dict:
    """Compute daily weighted average pages (sum(charts*pages) / sum(charts))."""
    daily_weighted = defaultdict(float)
    daily_charts = defaultdict(float)
    for row in data:
        d = row["StatusDate"]
        daily_weighted[d] += row["Chart_Count"] * row["Avg-Pages"]
        daily_charts[d] += row["Chart_Count"]

    trend = {}
    for d in sorted(daily_weighted.keys()):
        c = daily_charts[d]
        trend[d] = round(daily_weighted[d] / c, 1) if c > 0 else 0
    return trend


def business_day_moving_average(
    items: list[tuple[str, float]], window: int = 7
) -> list[float | None]:
    """Trailing moving average over the previous `window` *business* days.

    `items` is a date-sorted list of ``(date_str, value)`` pairs that covers
    every calendar day (weekends included). Returns one MA value per item:
      - Sat/Sun  -> None  (no MA vertex on weekends)
      - weekday  -> mean of that day's value plus the previous up-to-(window-1)
                    business-day values present in the series. The window
                    expands at the leading edge (mirrors a simple MA's
                    behavior for the first few points).

    Weekend values never enter the averaging pool — only business-day values
    feed the MA. Dates are parsed with the same ISO format used throughout for
    `StatusDate` (see `get_month_key` / `_normalize_status_date`).
    """
    result: list[float | None] = []
    biz_values: list[float] = []  # business-day values seen so far, in order
    for date_str, value in items:
        try:
            weekday = datetime.strptime(date_str, "%Y-%m-%d").weekday()
        except ValueError:
            weekday = 0  # unparseable -> treat as weekday (defensive)
        if weekday >= 5:  # Saturday(5) / Sunday(6)
            result.append(None)
            continue
        biz_values.append(value)
        windowed = biz_values[-window:]
        result.append(sum(windowed) / len(windowed))
    return result


# Historical/Trends period contract. These are observed Monday-Friday feed
# dates, not calendar-aware business days: there is no approved holiday
# calendar, so weekday holidays remain eligible. The terminology is carried
# consistently through the semantic payload, rendered UI, and audit artifact.
TREND_PRIMARY_OBSERVED_WEEKDAYS = 7
TREND_BASELINE_OBSERVED_WEEKDAYS = 60
TREND_CHART_OBSERVED_DATES = 60
HISTORICAL_MIX_TOP_CODING_TYPES = 5
HISTORICAL_MONTHLY_MIX_AUDIT_FIELDS = [
    "Month", "Month_Start", "Month_End", "Latest_Available_Date",
    "Is_Partial_Month", "Mix_Dimension", "Mix_Category", "Category_Rank",
    "Charts", "Monthly_Total_Charts", "Mix_Percentage",
    "Prior_Month_Mix_Percentage", "Mix_Change_Percentage_Points",
    "Included_In_Display", "Display_Group", "Normalization_Method", "DQ_Status",
]
HISTORICAL_TREND_CARD_AUDIT_FIELDS = [
    "Metric", "Card_Label", "Primary_Period", "Comparison_Period",
    "Primary_Value", "Comparison_Value", "Variance",
    "Eligible_Primary_Date_Count", "Eligible_Comparison_Date_Count",
    "Primary_Start_Date", "Primary_End_Date", "Comparison_Start_Date",
    "Comparison_End_Date", "Latest_Date", "Observed_Weekday_Definition",
    "Missing_Date_Treatment", "Partial_Day_Treatment", "DQ_Status",
]
HISTORICAL_YTD_AUDIT_FIELDS = [
    "Project_Year", "Period_Start", "Period_End", "YTD_Charts",
    "YTD_Goal_Charts", "YTD_Chart_Variance", "YTD_Chart_Variance_Pct",
    "YTD_Productive_Minutes", "YTD_Actual_CPH", "YTD_Blended_Goal_CPH",
    "YTD_CPH_Variance", "YTD_Goal_Coverage_Pct", "Goal_Source",
]


def compute_trend_card_context(
    items: list[tuple[str, float]], metric: str, metric_label: str,
) -> dict:
    """Return the explicit trend-card period contract for one daily metric.

    Primary = arithmetic mean over the latest up-to-7 observed weekdays.
    Baseline = arithmetic mean over the latest up-to-60 observed weekdays.
    Variance = primary / baseline - 1. Weekends are excluded; holidays are
    included because the repository has no holiday calendar. Missing dates are
    absent, not zero-filled. Callers provide one already-aggregated value per
    observed date, so duplicate source rows have already been combined by the
    metric's authoritative daily aggregation.
    """
    eligible: list[tuple[str, float]] = []
    invalid_dates = 0
    future_dates = 0
    for date_str, value in sorted(items):
        try:
            parsed = datetime.strptime(date_str, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            invalid_dates += 1
            continue
        if parsed > execution_clock.execution_date():
            future_dates += 1
        if parsed.weekday() < 5:
            eligible.append((date_str, float(value or 0.0)))

    primary_items = eligible[-TREND_PRIMARY_OBSERVED_WEEKDAYS:]
    baseline_items = eligible[-TREND_BASELINE_OBSERVED_WEEKDAYS:]
    primary = (sum(v for _, v in primary_items) / len(primary_items)
               if primary_items else None)
    baseline = (sum(v for _, v in baseline_items) / len(baseline_items)
                if baseline_items else None)
    variance = ((primary / baseline) - 1.0
                if primary is not None and baseline not in (None, 0) else None)
    dq: list[str] = []
    if len(primary_items) < TREND_PRIMARY_OBSERVED_WEEKDAYS:
        dq.append("FEWER_THAN_7_OBSERVED_WEEKDAYS")
    if len(baseline_items) < TREND_BASELINE_OBSERVED_WEEKDAYS:
        dq.append("FEWER_THAN_60_OBSERVED_WEEKDAYS")
    if invalid_dates:
        dq.append("INVALID_DATE_EXCLUDED")
    if future_dates:
        # Kept to preserve the trend's source population; flagged so a future
        # feed date cannot silently redefine the latest period.
        dq.append("FUTURE_DATE_PRESENT")
    if baseline == 0:
        dq.append("ZERO_BASELINE_VARIANCE_UNAVAILABLE")

    return {
        "metric": metric,
        "metricLabel": metric_label,
        "primaryLabel": "Latest 7 observed weekdays",
        "primaryValue": primary,
        "primaryDateCount": len(primary_items),
        "primaryStartDate": primary_items[0][0] if primary_items else None,
        "primaryEndDate": primary_items[-1][0] if primary_items else None,
        "comparisonLabel": "60-observed-weekday baseline",
        "comparisonValue": baseline,
        "comparisonDateCount": len(baseline_items),
        "comparisonStartDate": baseline_items[0][0] if baseline_items else None,
        "comparisonEndDate": baseline_items[-1][0] if baseline_items else None,
        "varianceLabel": "Variance vs 60-observed-weekday baseline",
        "variance": variance,
        "observedWeekdayDefinition": (
            "Observed Monday-Friday feed dates; holidays included because no "
            "approved holiday calendar is available"),
        "missingDateTreatment": "Absent, not zero-filled",
        "partialDayTreatment": "Included; source has no completed-day marker",
        "dqStatus": ";".join(dq) if dq else "PASS",
    }


def _coding_type_mix_label(row: dict) -> tuple[str, str]:
    """Canonical coding-type label + normalization method used by the loader."""
    raw = str(row.get("Coding_Type") or "").strip()
    if not raw or raw.upper() == "NULL":
        return "FTC", "BLANK_OR_NULL_TO_FTC"
    return raw, str(row.get("_Coding_Type_Normalization") or
                    "TRIM_EXACT_SOURCE_LABEL")


def blank_coding_type_default_dq_record(
    data: list[dict], source_file: str = "coding_actuals",
) -> dict | None:
    """Return auditable provenance for source Coding Type values defaulted to FTC.

    The loader preserves the received value and normalization method, so this
    check distinguishes an explicit FTC classification from a blank/null value
    assigned to FTC by the established production-loader contract.
    """
    affected = [
        row for row in data
        if _coding_type_mix_label(row)[1] == "BLANK_OR_NULL_TO_FTC"
    ]
    if not affected:
        return None
    charts = sum(float(row.get("Chart_Count") or 0.0) for row in affected)
    if float(charts).is_integer():
        charts = int(charts)
    months = sorted({get_month_key(str(row.get("StatusDate") or ""))
                     for row in affected})
    months_text = ";".join(months)
    return {
        "source_file": source_file,
        "check": "blank_coding_type_defaulted_to_ftc",
        "key": "Coding_Type:blank->FTC",
        "severity": "WARN",
        "detail": (
            f"{len(affected)} source row(s) / {charts:,} charts across "
            f"{months_text} have blank or null Coding Type and follow the "
            "existing production-loader default of FTC; explicitly classified "
            "FTC records are not distinguishable from defaults without this "
            "preserved provenance"),
        "Check_Name": "blank_coding_type_defaulted_to_ftc",
        "Affected_Rows": len(affected),
        "Affected_Charts": charts,
        "Affected_Months": months_text,
        "Assigned_Value": "FTC",
        "DQ_Status": "WARN",
        "Issue_Type": "DEFAULTED_DIMENSION",
        "Dimension": "Coding_Type",
        "Received_Value": "blank",
        "Recommended_Action": "Validate or populate source Coding Type",
    }


def _month_end(month_key: str) -> date:
    year, month = int(month_key[:4]), int(month_key[5:7])
    next_month = date(year + (month == 12), 1 if month == 12 else month + 1, 1)
    return next_month - timedelta(days=1)


def _previous_month(month_key: str) -> str:
    year, month = int(month_key[:4]), int(month_key[5:7])
    if month == 1:
        return f"{year - 1}-12"
    return f"{year}-{month - 1:02d}"


def compute_historical_monthly_mix(data: list[dict]) -> dict:
    """Build auditable program and coding-type mix over Historical's months.

    The population is deliberately the same unfiltered coding-actuals list and
    authoritative ``Chart_Count`` sum used by ``aggregate_monthly``. Program is
    canonicalized through ``client_pulse.program_bucket_normalization`` from
    the actuals feed's Program_Bucket when present, otherwise Review_Case.
    Coding type uses the loader contract: trim the source label and default a
    blank/NULL to FTC. The top five are ranked once over the full displayed
    period by Chart_Count, with a case-insensitive lexical tie-break.
    """
    # Lazy import avoids the tracker <-> client_pulse import cycle at module load.
    import client_pulse

    monthly_totals: dict[str, float] = defaultdict(float)
    monthly_latest: dict[str, str] = {}
    monthly_program: dict[str, dict[str, float]] = defaultdict(
        lambda: defaultdict(float))
    monthly_coding: dict[str, dict[str, float]] = defaultdict(
        lambda: defaultdict(float))
    program_full: dict[str, float] = defaultdict(float)
    coding_full: dict[str, float] = defaultdict(float)
    program_meta: dict[str, dict] = defaultdict(
        lambda: {"rawValues": set(), "sources": set(), "known": True})
    coding_meta: dict[str, set[str]] = defaultdict(set)
    unknown_program_values: set[str] = set()
    blank_program_charts = 0.0
    blank_coding_type_charts = 0.0
    blank_coding_type_rows = 0
    blank_coding_type_months: set[str] = set()
    monthly_blank_coding_type_charts: dict[str, float] = defaultdict(float)
    monthly_blank_coding_type_rows: dict[str, int] = defaultdict(int)
    future_date_months: set[str] = set()

    for row in data:
        date_str = str(row.get("StatusDate") or "")
        try:
            parsed_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            # This mirrors aggregate_monthly's YYYY-MM prefix behavior for the
            # total while making the DQ limitation explicit in metadata.
            parsed_date = None
        mk = get_month_key(date_str)
        charts = float(row.get("Chart_Count") or 0.0)
        monthly_totals[mk] += charts
        if date_str > monthly_latest.get(mk, ""):
            monthly_latest[mk] = date_str
        if parsed_date and parsed_date > execution_clock.execution_date():
            future_date_months.add(mk)

        raw_program = str(row.get("Program_Bucket") or
                          row.get("Review_Case") or "").strip()
        pnorm = client_pulse.program_bucket_normalization(raw_program)
        program = pnorm["canonical"] or "Unknown program"
        if not raw_program:
            blank_program_charts += charts
        if not pnorm["known"]:
            unknown_program_values.add(raw_program or "(blank)")
        pmeta = program_meta[program]
        pmeta["rawValues"].add(raw_program or "(blank)")
        pmeta["sources"].add(pnorm["source"])
        pmeta["known"] = pmeta["known"] and bool(pnorm["known"])
        monthly_program[mk][program] += charts
        program_full[program] += charts

        coding_type, coding_method = _coding_type_mix_label(row)
        if coding_method == "BLANK_OR_NULL_TO_FTC":
            blank_coding_type_charts += charts
            blank_coding_type_rows += 1
            blank_coding_type_months.add(mk)
            monthly_blank_coding_type_charts[mk] += charts
            monthly_blank_coding_type_rows[mk] += 1
        coding_meta[coding_type].add(coding_method)
        monthly_coding[mk][coding_type] += charts
        coding_full[coding_type] += charts

    months = sorted(monthly_totals)
    program_categories = sorted(
        program_full, key=lambda c: (-program_full[c], c.casefold(), c))
    coding_ranked = sorted(
        coding_full, key=lambda c: (-coding_full[c], c.casefold(), c))
    top_coding = coding_ranked[:HISTORICAL_MIX_TOP_CODING_TYPES]
    other_coding = coding_ranked[HISTORICAL_MIX_TOP_CODING_TYPES:]
    coding_display = list(top_coding) + ["Other coding types"]

    month_meta: list[dict] = []
    last_month = months[-1] if months else None
    for mk in months:
        latest = monthly_latest.get(mk)
        is_partial = bool(
            mk == last_month and latest and latest < _month_end(mk).isoformat())
        month_meta.append({
            "monthKey": mk,
            "label": datetime.strptime(mk, "%Y-%m").strftime("%b %Y"),
            "shortLabel": datetime.strptime(mk, "%Y-%m").strftime("%b"),
            "monthStart": f"{mk}-01",
            "monthEnd": _month_end(mk).isoformat(),
            "latestAvailableDate": latest,
            "isPartial": is_partial,
            "totalCharts": monthly_totals[mk],
            "hasFutureDates": mk in future_date_months,
        })

    def build_rows(categories: list[str], dimension: str) -> list[dict]:
        built: list[dict] = []
        for rank, category in enumerate(categories, 1):
            values: dict[str, dict] = {}
            for idx, mk in enumerate(months):
                if dimension == "PROGRAM":
                    charts = monthly_program[mk].get(category, 0.0)
                    normalization = (
                        "client_pulse.program_bucket_normalization"
                        "(Program_Bucket_or_Review_Case)")
                    known = bool(program_meta[category]["known"])
                elif category == "Other coding types":
                    charts = sum(monthly_coding[mk].get(ct, 0.0)
                                 for ct in other_coding)
                    normalization = "FULL_PERIOD_TOP5_REMAINDER"
                    known = True
                else:
                    charts = monthly_coding[mk].get(category, 0.0)
                    normalization = ";".join(sorted(coding_meta[category]))
                    known = True
                total = monthly_totals[mk]
                mix_pct = charts / total * 100.0 if total else None
                prior_pct = None
                if idx > 0 and months[idx - 1] == _previous_month(mk):
                    prior_pct = values[months[idx - 1]]["mixPercentage"]
                change_pp = (mix_pct - prior_pct
                             if mix_pct is not None and prior_pct is not None
                             else None)
                flags: list[str] = []
                if total == 0:
                    flags.append("ZERO_VOLUME_MONTH")
                if month_meta[idx]["isPartial"]:
                    flags.append("PARTIAL_MONTH")
                if month_meta[idx]["hasFutureDates"]:
                    flags.append("FUTURE_DATE_PRESENT")
                if not known:
                    flags.append("UNKNOWN_OR_BLANK_PROGRAM")
                contains_defaulted_ftc = bool(
                    dimension == "CODING_TYPE"
                    and monthly_blank_coding_type_rows.get(mk)
                    and (category == "FTC" or
                         (category == "Other coding types" and
                          "FTC" in other_coding)))
                if contains_defaulted_ftc:
                    flags.append("BLANK_CODING_TYPE_DEFAULTED_TO_FTC")
                values[mk] = {
                    "charts": charts,
                    "monthlyTotalCharts": total,
                    "mixPercentage": mix_pct,
                    "priorMonthMixPercentage": prior_pct,
                    "mixChangePercentagePoints": change_pp,
                    "normalizationMethod": normalization,
                    "dqStatus": ";".join(flags) if flags else "PASS",
                    "defaultedCodingTypeRows": (
                        monthly_blank_coding_type_rows.get(mk, 0)
                        if contains_defaulted_ftc else 0),
                    "defaultedCodingTypeCharts": (
                        monthly_blank_coding_type_charts.get(mk, 0.0)
                        if contains_defaulted_ftc else 0.0),
                }
            full_charts = (program_full.get(category, 0.0)
                           if dimension == "PROGRAM" else
                           (sum(coding_full.get(ct, 0.0) for ct in other_coding)
                            if category == "Other coding types" else
                            coding_full.get(category, 0.0)))
            built.append({
                "category": category,
                "displayLabel": category.replace("_", " "),
                "rank": rank,
                "fullPeriodCharts": full_charts,
                "values": values,
            })
        return built

    program_rows = build_rows(program_categories, "PROGRAM")
    coding_rows = build_rows(coding_display, "CODING_TYPE")

    reconciliation: list[dict] = []
    for idx, mk in enumerate(months):
        total = monthly_totals[mk]
        pcharts = sum(r["values"][mk]["charts"] for r in program_rows)
        ccharts = sum(r["values"][mk]["charts"] for r in coding_rows)
        ppct = sum((r["values"][mk]["mixPercentage"] or 0.0)
                   for r in program_rows) if total else None
        cpct = sum((r["values"][mk]["mixPercentage"] or 0.0)
                   for r in coding_rows) if total else None
        status = ("PASS" if abs(pcharts - total) < 1e-6
                  and abs(ccharts - total) < 1e-6
                  and (total == 0 or (abs(ppct - 100.0) < 1e-9
                                      and abs(cpct - 100.0) < 1e-9))
                  else "FAIL")
        reconciliation.append({
            "monthKey": mk, "monthlyTotalCharts": total,
            "programCharts": pcharts, "codingTypeCharts": ccharts,
            "programPercentage": ppct, "codingTypePercentage": cpct,
            "isPartial": month_meta[idx]["isPartial"], "status": status,
        })

    audit_rows: list[dict] = []
    for dimension, rows in (("PROGRAM", program_rows),
                            ("CODING_TYPE", coding_rows)):
        for row in rows:
            for meta in month_meta:
                mk = meta["monthKey"]
                value = row["values"][mk]
                audit_rows.append({
                    "Month": meta["label"],
                    "Month_Start": meta["monthStart"],
                    "Month_End": meta["monthEnd"],
                    "Latest_Available_Date": meta["latestAvailableDate"],
                    "Is_Partial_Month": "Y" if meta["isPartial"] else "N",
                    "Mix_Dimension": dimension,
                    "Mix_Category": row["category"],
                    "Category_Rank": row["rank"],
                    "Charts": value["charts"],
                    "Monthly_Total_Charts": value["monthlyTotalCharts"],
                    "Mix_Percentage": value["mixPercentage"],
                    "Prior_Month_Mix_Percentage": value["priorMonthMixPercentage"],
                    "Mix_Change_Percentage_Points": value["mixChangePercentagePoints"],
                    "Included_In_Display": "Y",
                    "Display_Group": ("Top 5" if dimension == "CODING_TYPE"
                                      and row["category"] != "Other coding types"
                                      else row["category"]),
                    "Normalization_Method": value["normalizationMethod"],
                    "DQ_Status": value["dqStatus"],
                })

    return {
        "months": month_meta,
        "programRows": program_rows,
        "codingTypeRows": coding_rows,
        "topCodingTypes": [
            {"codingType": ct, "fullPeriodCharts": coding_full[ct], "rank": i}
            for i, ct in enumerate(top_coding, 1)
        ],
        "otherCodingTypes": other_coding,
        "reconciliation": reconciliation,
        "unknownProgramValues": sorted(unknown_program_values),
        "blankProgramCharts": blank_program_charts,
        "blankCodingTypeChartsDefaultedToFTC": blank_coding_type_charts,
        "blankCodingTypeDefault": {
            "Check_Name": "blank_coding_type_defaulted_to_ftc",
            "Affected_Rows": blank_coding_type_rows,
            "Affected_Charts": blank_coding_type_charts,
            "Affected_Months": ";".join(sorted(blank_coding_type_months)),
            "Assigned_Value": "FTC",
            "DQ_Status": "WARN" if blank_coding_type_rows else "PASS",
            "Issue_Type": "DEFAULTED_DIMENSION",
            "Dimension": "Coding_Type",
            "Received_Value": "blank",
            "Recommended_Action": "Validate or populate source Coding Type",
        },
        "duplicateAttributionCheck": "NOT_AVAILABLE_AGGREGATE_FEED_HAS_NO_CHART_ID",
        "monthlyPopulation": (
            "All loaded coding-actual rows; sum authoritative Chart_Count by "
            "StatusDate month; no Historical-specific exclusions"),
        "programNormalization": (
            "Program_Bucket when present, otherwise Review_Case, through "
            "client_pulse.program_bucket_normalization; unknown nonblank values "
            "remain distinct normalized labels; blank becomes Unknown program"),
        "codingTypeNormalization": (
            "Trim exact source label; blank/NULL defaults to FTC; no other alias map"),
        "auditRows": audit_rows,
    }


def build_trend_card_audit_rows(trends: dict) -> list[dict]:
    """Flatten semantic trend-card payloads for the durable validation CSV."""
    out = []
    for card in trends.get("cards", []):
        out.append({
            "Metric": card.get("metric"),
            "Card_Label": card.get("metricLabel"),
            "Primary_Period": card.get("primaryLabel"),
            "Comparison_Period": card.get("comparisonLabel"),
            "Primary_Value": card.get("primaryValue"),
            "Comparison_Value": card.get("comparisonValue"),
            "Variance": card.get("variance"),
            "Eligible_Primary_Date_Count": card.get("primaryDateCount"),
            "Eligible_Comparison_Date_Count": card.get("comparisonDateCount"),
            "Primary_Start_Date": card.get("primaryStartDate"),
            "Primary_End_Date": card.get("primaryEndDate"),
            "Comparison_Start_Date": card.get("comparisonStartDate"),
            "Comparison_End_Date": card.get("comparisonEndDate"),
            "Latest_Date": card.get("primaryEndDate"),
            "Observed_Weekday_Definition": card.get("observedWeekdayDefinition"),
            "Missing_Date_Treatment": card.get("missingDateTreatment"),
            "Partial_Day_Treatment": card.get("partialDayTreatment"),
            "DQ_Status": card.get("dqStatus"),
        })
    return out


def _write_dict_rows(path: Path, fields: list[str], rows: list[dict]) -> int:
    """Write governed audit rows through the canonical numeric boundary.

    CAP-WP0R-R2 finding 3: every registered numeric field is quantized to its
    declared semantic scale HERE, at the point where a value becomes artifact
    bytes. Arithmetic upstream is untouched, so in-memory reconciliations keep
    their full precision; what changes is that binary noise past the governed
    scale can no longer reach a file and move an artifact digest.
    """
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            canon = canonical_numeric.canonicalize_row(
                Path(path).name, {field: row.get(field, "") for field in fields})
            writer.writerow(canon)
    return len(rows)


def write_historical_monthly_mix_audit(path: Path, historical: dict) -> int:
    rows = ((historical.get("monthlyMix") or {}).get("auditRows") or [])
    return _write_dict_rows(path, HISTORICAL_MONTHLY_MIX_AUDIT_FIELDS, rows)


def write_historical_trend_card_audit(path: Path, trends: dict) -> int:
    rows = build_trend_card_audit_rows(trends)
    return _write_dict_rows(path, HISTORICAL_TREND_CARD_AUDIT_FIELDS, rows)


def write_historical_ytd_audit(path: Path, historical: dict) -> int:
    """Write the exact YTD semantic row consumed by the Historical renderer."""
    summary = historical.get("ytdPerformance") or {}
    row = summary.get("auditRow")
    return _write_dict_rows(
        path, HISTORICAL_YTD_AUDIT_FIELDS, [row] if row else [])


def compute_historical_cph_by_type(data: list[dict]) -> dict:
    """Compute historical CPH per Coding_Type (charts / hours).

    Returns dict: { type_key: { 'charts': N, 'minutes': M, 'cph': C } }
    """
    agg = defaultdict(lambda: {"charts": 0.0, "minutes": 0.0})
    for row in data:
        key = row["Coding_Type"]
        agg[key]["charts"] += row["Chart_Count"]
        agg[key]["minutes"] += row["Minutes"]
    result = {}
    for k, v in agg.items():
        hours = v["minutes"] / 60.0
        result[k] = {
            "charts": v["charts"],
            "minutes": v["minutes"],
            "cph": v["charts"] / hours if hours > 0 else 0,
        }
    return result


def compute_daily_detail(data: list[dict], hist_cph: dict, resolver=None) -> dict:
    """Compute per-day detail: charts, minutes, CPH, avg pages, expected volume,
    plus (Phase 2) FTE columns and CPH Goal blend.

    Expected volume (mix-adjusted goal) = for each row on that day,
    expected_charts = (row_minutes / 60) * historical_cph_for_that_type.

    When `resolver` is supplied, each actuals row's CPH goal is looked up via
    the hierarchical fallback resolver (L0-L5) and aggregated
    Minutes-weighted over RESOLVED exposure only — unresolved rows (no
    L0-L5 goal) stay in charts/minutes/actual CPH but never enter the goal
    blend numerator or denominator. The per-day "display level" is the
    WORST (highest) RESOLVED level seen among positive-Minutes rows that
    day (None when nothing resolved). The match distribution is the
    Minutes-weighted split across three buckets: direct (L0) / partial
    (L1-5) / unresolved, and `goalCoverage` carries the authoritative
    coverage metadata (cph_goals.coverage_meta).
    """
    day_agg = defaultdict(lambda: {
        "charts": 0.0,
        "minutes": 0.0,
        "weighted_pages": 0.0,
        "expected": 0.0,
        "max_unique_coders": 0,
        "goal_min_x_cph": 0.0,
        "goal_minutes": 0.0,
        "unresolved_minutes": 0.0,
        "level_minutes": defaultdict(float),
    })
    for row in data:
        d = row["StatusDate"]
        a = day_agg[d]
        a["charts"] += row["Chart_Count"]
        a["minutes"] += row["Minutes"]
        a["weighted_pages"] += row["Chart_Count"] * row["Avg-Pages"]
        ct = row["Coding_Type"]
        type_cph = hist_cph.get(ct, {}).get("cph", 0)
        hours = row["Minutes"] / 60.0
        a["expected"] += hours * type_cph
        uc = row.get("Unique_Coders", 0) or 0
        if uc > a["max_unique_coders"]:
            a["max_unique_coders"] = uc
        if resolver is not None and row["Minutes"] > 0:
            cph_goal_row, _baseline, level = resolver.lookup(
                row.get("Client", ""),
                row.get("Source", ""),
                row.get("Segment", ""),
                row.get("Review_Case", ""),
                row.get("Coding_Type", ""),
            )
            if level is None:
                # UNRESOLVED: exposure tracked for coverage, excluded from
                # the goal blend (numerator AND denominator).
                a["unresolved_minutes"] += row["Minutes"]
            else:
                a["goal_min_x_cph"] += row["Minutes"] * cph_goal_row
                a["goal_minutes"] += row["Minutes"]
                a["level_minutes"][level] += row["Minutes"]

    result = {}
    for d in sorted(day_agg.keys()):
        a = day_agg[d]
        hours = a["minutes"] / 60.0
        cph = a["charts"] / hours if hours > 0 else 0
        avg_pages = a["weighted_pages"] / a["charts"] if a["charts"] > 0 else 0
        max_uc = a["max_unique_coders"]
        avg_hours_per_fte = (a["minutes"] / max_uc / 60.0) if max_uc > 0 else 0
        avg_charts_per_fte = (a["charts"] / max_uc) if max_uc > 0 else 0

        if resolver is not None and a["minutes"] > 0:
            cph_goal = (a["goal_min_x_cph"] / a["goal_minutes"]
                        if a["goal_minutes"] > 0 else None)
            cph_var_pct = ((cph - cph_goal) / cph_goal) if cph_goal else None
            present_levels = [lv for lv, m in a["level_minutes"].items() if m > 0]
            display_level = max(present_levels) if present_levels else None
            match_dist = _bucket_match_dist(a["level_minutes"],
                                            a["unresolved_minutes"])
            coverage = _coverage_from_levels(a["level_minutes"],
                                             a["unresolved_minutes"])
        else:
            cph_goal = None
            cph_var_pct = None
            display_level = None
            match_dist = None
            coverage = None

        result[d] = {
            "charts": a["charts"],
            "minutes": a["minutes"],
            "cph": round(cph, 2),
            "avgPages": round(avg_pages, 1),
            "expected": round(a["expected"]),
            "uniqueCoders": max_uc,
            "avgHoursPerFte": round(avg_hours_per_fte, 2),
            "avgChartsPerFte": round(avg_charts_per_fte, 2),
            "cphGoal": round(cph_goal, 2) if cph_goal is not None else None,
            "cphVarPct": cph_var_pct,
            "matchLevel": display_level,
            "matchDist": match_dist,
            "goalCoverage": coverage,
        }
    return result


def _bucket_match_dist(level_minutes: dict, unresolved_minutes: float = 0.0,
                       total_minutes: float | None = None) -> dict:
    """3-bucket Minutes-weighted goal-coverage distribution:
    direct (L0) / partial (L1-5 fallback) / unresolved (no L0-L5 goal).

    Phase 2 review locked the badge buckets at three. The former third
    bucket (L6 global fallback) is replaced by unresolved — actual-derived
    goals no longer exist. Weighted by positive productive minutes:
    denominator = resolved level minutes + unresolved minutes (pass
    `total_minutes` only to override, e.g. hours-based QA exposure).
    Returns proportions in [0, 1] summing to 1.0 when exposure exists.
    """
    resolved = sum(level_minutes.values())
    total = total_minutes if total_minutes is not None else resolved + unresolved_minutes
    if total <= 0:
        return {"direct": 0.0, "partial": 0.0, "unresolved": 0.0}
    direct = level_minutes.get(0, 0.0) / total
    partial = sum(level_minutes.get(lv, 0.0) for lv in (1, 2, 3, 4, 5)) / total
    unresolved = unresolved_minutes / total
    return {"direct": direct, "partial": partial, "unresolved": unresolved}


def _coverage_from_levels(level_minutes: dict, unresolved_minutes: float) -> dict:
    """Authoritative coverage metadata (cph_goals.coverage_meta) from a
    per-aggregate resolved-level-minutes map + unresolved minutes."""
    direct_m = level_minutes.get(0, 0.0)
    partial_m = sum(m for lv, m in level_minutes.items() if lv != 0)
    present = [lv for lv, m in level_minutes.items() if m > 0]
    worst = max(present) if present else None
    return cph_goals.coverage_meta(direct_m, partial_m, unresolved_minutes, worst)


def _row_category(row: dict, dim: str):
    """Pull the breakdown-category value off a row, replicating the legacy
    aggregate_by_dimension treatment (ISUHC -> UHC/Non-UHC, missing -> Unknown).
    Returns None when the row should be dropped (only used by Top-5-by-Group
    via a separate helper)."""
    key = row.get(dim, "Unknown") or "Unknown"
    if dim == "ISUHC":
        key = classify_uhc(key)
    return key


def compute_breakdown_metrics(
    data: list[dict],
    dim: str,
    month_key: str | None,
    resolver=None,
) -> dict:
    """Per-category metrics for the breakdown cards.

    When `month_key` is None, ALL rows are included (year-to-date mode);
    otherwise rows are filtered to that single month (current-month cards).

    Alongside the Minutes-weighted 2026 goal blend, this also accumulates the
    Minutes-weighted 2025 baseline blend, emitting `cph_baseline` /
    `var_pct_baseline` per row plus `total_cph_baseline` / `total_var_pct_baseline`
    (used by the YTD CPH breakdowns on the Key Trends tab). These extra keys are
    ignored by the current-month renderer, so its behavior is unchanged.

    Returns:
        {
            "rows": [
                {
                    "category": str,
                    "charts": float,
                    "minutes": float,
                    "cph_actual": float,              # over ALL productive minutes
                    "pct_of_total": float,            # share of charts within card
                    "cph_goal": float | None,         # Minutes-weighted blend over
                                                      # RESOLVED (L0-L5) exposure only;
                                                      # None at zero goal coverage
                    "var": float | None,              # cph_actual - cph_goal (labeled
                                                      # vs resolved exposure when
                                                      # coverage < 100%)
                    "var_pct": float | None,          # var / cph_goal
                    "worst_level": int | None,        # worst RESOLVED level (None when
                                                      # nothing resolved)
                    "match_dist": {...} | None,       # {direct, partial, unresolved}
                    "goal_coverage": {...} | None,    # cph_goals.coverage_meta
                }, ...
            ],
            "card_match_dist": {"direct": ..., "partial": ..., "unresolved": ...} | None,
            "card_goal_coverage": {...} | None,
            "total_charts": float,
        }

    Sort by charts desc (matches legacy aggregate_by_dimension order).
    """
    cat_agg: dict = defaultdict(lambda: {
        "charts": 0.0,
        "minutes": 0.0,
        "goal_min_x_cph": 0.0,
        "goal_minutes": 0.0,
        "unresolved_minutes": 0.0,
        "baseline_min_x_cph": 0.0,
        "baseline_minutes": 0.0,
        "level_minutes": defaultdict(float),
    })
    for row in data:
        if month_key is not None and get_month_key(row["StatusDate"]) != month_key:
            continue
        cat = _row_category(row, dim)
        a = cat_agg[cat]
        a["charts"] += row["Chart_Count"]
        a["minutes"] += row["Minutes"]
        if resolver is not None and row["Minutes"] > 0:
            cph_goal_row, baseline_row, level = resolver.lookup(
                row.get("Client", ""),
                row.get("Source", ""),
                row.get("Segment", ""),
                row.get("Review_Case", ""),
                row.get("Coding_Type", ""),
            )
            if level is None:
                # UNRESOLVED: no L0-L5 goal. Exposure counts toward
                # coverage only — never the goal/baseline blends.
                a["unresolved_minutes"] += row["Minutes"]
            else:
                a["goal_min_x_cph"] += row["Minutes"] * cph_goal_row
                a["goal_minutes"] += row["Minutes"]
                a["baseline_min_x_cph"] += row["Minutes"] * (baseline_row or 0.0)
                # Weight the baseline only over baseline-bearing minutes:
                # rows with baseline_row == 0 (blank Baseline_CPH_2025 cell)
                # add nothing to the numerator and must not sit in the
                # denominator (which would drag cph_baseline down).
                if baseline_row and baseline_row > 0:
                    a["baseline_minutes"] += row["Minutes"]
                a["level_minutes"][level] += row["Minutes"]

    total_charts = sum(a["charts"] for a in cat_agg.values())
    rows_out = []
    card_levels: dict = defaultdict(float)
    card_unresolved = 0.0

    for cat, a in cat_agg.items():
        hours = a["minutes"] / 60.0
        cph_actual = (a["charts"] / hours) if hours > 0 else 0.0
        if resolver is not None and a["minutes"] > 0:
            cph_goal = (a["goal_min_x_cph"] / a["goal_minutes"]
                        if a["goal_minutes"] > 0 else None)
            var = (cph_actual - cph_goal) if cph_goal is not None else None
            var_pct = (var / cph_goal) if cph_goal else None
            cph_baseline = (a["baseline_min_x_cph"] / a["baseline_minutes"]
                            if a["baseline_minutes"] > 0 else None)
            var_pct_baseline = (((cph_actual - cph_baseline) / cph_baseline)
                                if cph_baseline else None)
            # D-35: baseline coverage over ALL productive minutes in the
            # category (independent of goal coverage).
            baseline_coverage = cph_goals.baseline_coverage_meta(
                a["baseline_minutes"], a["minutes"])
            present_levels = [lv for lv, m in a["level_minutes"].items() if m > 0]
            worst_level = max(present_levels) if present_levels else None
            match_dist = _bucket_match_dist(a["level_minutes"],
                                            a["unresolved_minutes"])
            goal_coverage = _coverage_from_levels(a["level_minutes"],
                                                  a["unresolved_minutes"])
            for lv, m in a["level_minutes"].items():
                card_levels[lv] += m
            card_unresolved += a["unresolved_minutes"]
        else:
            cph_goal = var = var_pct = worst_level = match_dist = None
            cph_baseline = var_pct_baseline = None
            goal_coverage = baseline_coverage = None

        rows_out.append({
            "category": cat,
            "charts": a["charts"],
            "minutes": a["minutes"],
            "cph_actual": cph_actual,
            "pct_of_total": (a["charts"] / total_charts) if total_charts > 0 else 0.0,
            "cph_goal": cph_goal,
            "var": var,
            "var_pct": var_pct,
            "cph_baseline": cph_baseline,
            "var_pct_baseline": var_pct_baseline,
            "baseline_coverage": baseline_coverage,
            "worst_level": worst_level,
            "match_dist": match_dist,
            "goal_coverage": goal_coverage,
        })

    if dim == "ISUHC":
        rows_out.sort(key=lambda r: UHC_CATEGORY_ORDER[r["category"]])
    else:
        rows_out.sort(key=lambda r: -r["charts"])

    if resolver is not None and (sum(card_levels.values()) + card_unresolved) > 0:
        card_match_dist = _bucket_match_dist(card_levels, card_unresolved)
        card_goal_coverage = _coverage_from_levels(card_levels, card_unresolved)
    else:
        card_match_dist = None
        card_goal_coverage = None

    total_minutes = sum(a["minutes"] for a in cat_agg.values())
    total_hours = total_minutes / 60.0
    total_cph_actual = (total_charts / total_hours) if total_hours > 0 else 0.0
    if resolver is not None and total_minutes > 0:
        # Blend over RESOLVED exposure only (goal-integrity contract):
        # Σ(goal×min | L0-L5) ÷ Σ(min | L0-L5). None at zero coverage —
        # no substitute is invented.
        total_goal_minutes = sum(a["goal_minutes"] for a in cat_agg.values())
        total_goal_blend = (sum(a["goal_min_x_cph"] for a in cat_agg.values())
                            / total_goal_minutes if total_goal_minutes > 0 else None)
        total_var = ((total_cph_actual - total_goal_blend)
                     if total_goal_blend is not None else None)
        total_var_pct = (total_var / total_goal_blend) if total_goal_blend else None
        total_baseline_minutes = sum(a["baseline_minutes"] for a in cat_agg.values())
        card_baseline_coverage = cph_goals.baseline_coverage_meta(
            total_baseline_minutes, sum(a["minutes"] for a in cat_agg.values()))
        total_baseline_blend = (sum(a["baseline_min_x_cph"] for a in cat_agg.values())
                                / total_baseline_minutes
                                if total_baseline_minutes > 0 else None)
        total_var_pct_baseline = (((total_cph_actual - total_baseline_blend) / total_baseline_blend)
                                  if total_baseline_blend else None)
    else:
        total_goal_blend = total_var = total_var_pct = None
        total_baseline_blend = total_var_pct_baseline = None
        card_baseline_coverage = None

    return {
        "rows": rows_out,
        "card_match_dist": card_match_dist,
        "card_goal_coverage": card_goal_coverage,
        "card_baseline_coverage": card_baseline_coverage,
        "total_charts": total_charts,
        "total_minutes": total_minutes,
        "total_cph_actual": total_cph_actual,
        "total_cph_goal": total_goal_blend,
        "total_var": total_var,
        "total_var_pct": total_var_pct,
        "total_cph_baseline": total_baseline_blend,
        "total_var_pct_baseline": total_var_pct_baseline,
    }


def compute_top5_by_group(
    data: list[dict],
    month_key: str | None,
    resolver=None,
    top_n: int = 5,
) -> dict:
    """Top-N Group breakdown. Empty Group becomes '(Ungrouped)'. Remainder
    rolled into 'Other' so totals reconcile.

    When `month_key` is None, ALL rows are included (year-to-date mode);
    otherwise rows are filtered to that single month (current-month card).

    Each row also carries `client_count` = number of distinct
    StandardizedClient values within that Group (so cards can show how
    concentrated each Group is), plus the Minutes-weighted 2025 baseline blend
    (`cph_baseline` / `var_pct_baseline`) alongside the 2026 goal blend.
    """
    grp_agg: dict = defaultdict(lambda: {
        "charts": 0.0,
        "minutes": 0.0,
        "goal_min_x_cph": 0.0,
        "goal_minutes": 0.0,
        "unresolved_minutes": 0.0,
        "baseline_min_x_cph": 0.0,
        "baseline_minutes": 0.0,
        "level_minutes": defaultdict(float),
        "clients": set(),
    })
    for row in data:
        if month_key is not None and get_month_key(row["StatusDate"]) != month_key:
            continue
        g = (row.get("Group") or "").strip() or "(Ungrouped)"
        a = grp_agg[g]
        a["charts"] += row["Chart_Count"]
        a["minutes"] += row["Minutes"]
        std = (row.get("StandardizedClient") or "").strip()
        if std:
            a["clients"].add(std)
        if resolver is not None and row["Minutes"] > 0:
            cph_goal_row, baseline_row, level = resolver.lookup(
                row.get("Client", ""),
                row.get("Source", ""),
                row.get("Segment", ""),
                row.get("Review_Case", ""),
                row.get("Coding_Type", ""),
            )
            if level is None:
                # UNRESOLVED: coverage exposure only — excluded from the
                # goal/baseline blends (numerator AND denominator).
                a["unresolved_minutes"] += row["Minutes"]
            else:
                a["goal_min_x_cph"] += row["Minutes"] * cph_goal_row
                a["goal_minutes"] += row["Minutes"]
                a["baseline_min_x_cph"] += row["Minutes"] * (baseline_row or 0.0)
                # Baseline weighted only over baseline-bearing minutes (see
                # compute_breakdown_metrics) — zero-baseline rows stay out of
                # the denominator.
                if baseline_row and baseline_row > 0:
                    a["baseline_minutes"] += row["Minutes"]
                a["level_minutes"][level] += row["Minutes"]

    total_charts = sum(a["charts"] for a in grp_agg.values())
    sorted_groups = sorted(grp_agg.items(), key=lambda kv: -kv[1]["charts"])
    top = sorted_groups[:top_n]
    rest = sorted_groups[top_n:]

    def _row(label: str, a: dict) -> dict:
        hours = a["minutes"] / 60.0
        cph_actual = (a["charts"] / hours) if hours > 0 else 0.0
        if resolver is not None and a["minutes"] > 0:
            cph_goal = (a["goal_min_x_cph"] / a["goal_minutes"]
                        if a["goal_minutes"] > 0 else None)
            var = (cph_actual - cph_goal) if cph_goal is not None else None
            var_pct = (var / cph_goal) if cph_goal else None
            cph_baseline = (a["baseline_min_x_cph"] / a["baseline_minutes"]
                            if a["baseline_minutes"] > 0 else None)
            var_pct_baseline = (((cph_actual - cph_baseline) / cph_baseline)
                                if cph_baseline else None)
            # D-35: baseline coverage over ALL productive minutes in the
            # category (independent of goal coverage).
            baseline_coverage = cph_goals.baseline_coverage_meta(
                a["baseline_minutes"], a["minutes"])
            present_levels = [lv for lv, m in a["level_minutes"].items() if m > 0]
            worst_level = max(present_levels) if present_levels else None
            match_dist = _bucket_match_dist(a["level_minutes"],
                                            a["unresolved_minutes"])
            goal_coverage = _coverage_from_levels(a["level_minutes"],
                                                  a["unresolved_minutes"])
        else:
            cph_goal = var = var_pct = worst_level = match_dist = None
            cph_baseline = var_pct_baseline = None
            goal_coverage = baseline_coverage = None
        return {
            "category": label,
            "charts": a["charts"],
            "minutes": a["minutes"],
            "cph_actual": cph_actual,
            "pct_of_total": (a["charts"] / total_charts) if total_charts > 0 else 0.0,
            "cph_goal": cph_goal,
            "var": var,
            "var_pct": var_pct,
            "cph_baseline": cph_baseline,
            "var_pct_baseline": var_pct_baseline,
            "baseline_coverage": baseline_coverage,
            "worst_level": worst_level,
            "match_dist": match_dist,
            "goal_coverage": goal_coverage,
            "client_count": len(a["clients"]),
        }

    rows_out = [_row(g, a) for g, a in top]

    if rest:
        # Aggregate "Other" as a synthetic combined bucket
        other_agg = {
            "charts": sum(a["charts"] for _, a in rest),
            "minutes": sum(a["minutes"] for _, a in rest),
            "goal_min_x_cph": sum(a["goal_min_x_cph"] for _, a in rest),
            "goal_minutes": sum(a["goal_minutes"] for _, a in rest),
            "unresolved_minutes": sum(a["unresolved_minutes"] for _, a in rest),
            "baseline_min_x_cph": sum(a["baseline_min_x_cph"] for _, a in rest),
            "baseline_minutes": sum(a["baseline_minutes"] for _, a in rest),
            "level_minutes": defaultdict(float),
            "clients": set().union(*(a["clients"] for _, a in rest)),
        }
        for _g, a in rest:
            for lv, m in a["level_minutes"].items():
                other_agg["level_minutes"][lv] += m
        rows_out.append(_row("Other", other_agg))

    # Card-level match dist + coverage (resolved levels + unresolved exposure)
    if resolver is not None:
        card_levels: dict = defaultdict(float)
        card_unresolved = 0.0
        for _g, a in sorted_groups:
            for lv, m in a["level_minutes"].items():
                card_levels[lv] += m
            card_unresolved += a["unresolved_minutes"]
        _card_exposure = sum(card_levels.values()) + card_unresolved
        card_match_dist = (_bucket_match_dist(card_levels, card_unresolved)
                           if _card_exposure > 0 else None)
        card_goal_coverage = (_coverage_from_levels(card_levels, card_unresolved)
                              if _card_exposure > 0 else None)
    else:
        card_match_dist = None
        card_goal_coverage = None

    total_minutes = sum(a["minutes"] for _, a in sorted_groups)
    total_hours = total_minutes / 60.0
    total_cph_actual = (total_charts / total_hours) if total_hours > 0 else 0.0
    if resolver is not None and total_minutes > 0:
        # Resolved-exposure-only blend (goal-integrity contract).
        total_goal_minutes = sum(a["goal_minutes"] for _, a in sorted_groups)
        total_goal_blend = (sum(a["goal_min_x_cph"] for _, a in sorted_groups)
                            / total_goal_minutes if total_goal_minutes > 0 else None)
        total_var = ((total_cph_actual - total_goal_blend)
                     if total_goal_blend is not None else None)
        total_var_pct = (total_var / total_goal_blend) if total_goal_blend else None
        total_baseline_minutes = sum(a["baseline_minutes"] for _, a in sorted_groups)
        card_baseline_coverage = cph_goals.baseline_coverage_meta(
            total_baseline_minutes, sum(a["minutes"] for _, a in sorted_groups))
        total_baseline_blend = (sum(a["baseline_min_x_cph"] for _, a in sorted_groups)
                                / total_baseline_minutes
                                if total_baseline_minutes > 0 else None)
        total_var_pct_baseline = (((total_cph_actual - total_baseline_blend) / total_baseline_blend)
                                  if total_baseline_blend else None)
    else:
        total_goal_blend = total_var = total_var_pct = None
        total_baseline_blend = total_var_pct_baseline = None
        card_baseline_coverage = None

    return {
        "rows": rows_out,
        "card_match_dist": card_match_dist,
        "card_goal_coverage": card_goal_coverage,
        "card_baseline_coverage": card_baseline_coverage,
        "total_charts": total_charts,
        "total_minutes": total_minutes,
        "total_cph_actual": total_cph_actual,
        "total_cph_goal": total_goal_blend,
        "total_var": total_var,
        "total_var_pct": total_var_pct,
        "total_cph_baseline": total_baseline_blend,
        "total_var_pct_baseline": total_var_pct_baseline,
        "rest_count": len(rest),
    }


# ============================================================================
# HTML / FORMATTING HELPERS (Phase 2 — hoisted to module-level in Phase 3 so
# qa_production.py can reuse them without duplication. Behavior unchanged.)
# ============================================================================

def fmt(n, decimals: int = 0) -> str:
    """Format number with commas. Returns "—" for None."""
    if n is None:
        return "—"
    if decimals == 0:
        return f"{int(round(n)):,}"
    return f"{n:,.{decimals}f}"


def pct(n, decimals: int = 1) -> str:
    """Format a [0..1] fraction as a percentage string. Returns "—" for None."""
    if n is None:
        return "—"
    return f"{n*100:.{decimals}f}%"


def fmt_cph_baseline(value, bcov) -> str:
    """Render a 2025-baseline cell with D-35 coverage disclosure.

    FULL_BASELINE_COVERAGE  -> plain value
    PARTIAL_BASELINE_COVERAGE -> value + muted (N%) + tooltip
    NO_BASELINE_COVERAGE    -> muted dash, comparison suppressed

    Baseline coverage is INDEPENDENT of goal coverage: a FULL_DIRECT goal
    badge says nothing about whether a 2025 baseline exists."""
    if bcov is not None and bcov.get("hasNoBaselineCoverage"):
        return ('<span class="fb-unresolved" title="No 2025 baseline for this '
                'exposure — comparison unavailable">—</span>')
    if value is None:
        return "—"
    pct = bcov.get("baselineCoveragePct") if bcov else None
    if pct is not None and pct < 1.0:
        return (f'<span class="fb-partial" title="Baseline covers '
                f'{pct*100:.1f}% of productive minutes; the remaining '
                f'{(1-pct)*100:.1f}% has no 2025 baseline and is excluded '
                f'from this comparison">{value:.2f} '
                f'<span class="bl-cov">({pct*100:.0f}%)</span></span>')
    return f"{value:.2f}"


def _coverage_tip(dist, level=None) -> str:
    """Shared tooltip line for goal cells: direct/fallback/unresolved split
    (weighted by productive minutes) + resolved-exposure disclosure."""
    direct = dist.get("direct", 0) * 100
    partial = dist.get("partial", 0) * 100
    unres = dist.get("unresolved", 0) * 100
    tip = (f"Weighted productive minutes: {direct:.0f}% direct · "
           f"{partial:.0f}% fallback · {unres:.0f}% unresolved")
    if level is not None and level > 0:
        tip = f"Worst resolved fallback: L{level}. " + tip
    if unres > 0:
        resolved = 100 - unres
        tip += (f". Goal comparison covers {resolved:.1f}% of productive "
                f"minutes; {unres:.1f}% has no resolvable CPH goal and is "
                f"excluded from the blend")
    return tip


def fmt_cph_goal(value, level, dist) -> str:
    """Render a CPH-Goal cell (goal-integrity contract UI treatment):
        L0 (full direct coverage)   plain
        L1-5 fallback present       dotted underline + tooltip
        unresolved share present    dotted underline + coverage tooltip
        no resolved goal at all     muted dash (.fb-unresolved) + tooltip

    `dist` is the 3-bucket {direct, partial, unresolved} distribution
    weighted by productive minutes. `level` is the worst RESOLVED level
    (None when nothing resolved). Same rules apply on QA cells — the QA
    resolver emits {0, 1, None} and L1 lands in the fallback bucket per
    the locked aggregate rule. The former L6 italic-≈ treatment is
    retired: actual-derived values are never rendered as goals."""
    if value is None or level is None:
        if dist is not None and dist.get("unresolved", 0) > 0:
            return ('<span class="fb-unresolved" title="No CPH goal resolved '
                    'through fallback level L5 — this exposure is excluded '
                    'from goal blends, variance, and status">—</span>')
        return "—"
    unres = dist.get("unresolved", 0) if dist else 0
    if level == 0 and unres <= 0:
        return f"{value:.2f}"
    # Fallback present (L1-5 worst resolved) and/or unresolved share > 0
    if dist:
        tip = _coverage_tip(dist, level)
    else:
        tip = f"Goal derived from L{level} fallback (key relaxed)"
    return f'<span class="fb-partial" title="{tip}">{value:.2f}</span>'


def fmt_var_abs(v) -> str:
    """Signed absolute variance, two decimals. Returns "—" for None."""
    if v is None:
        return "—"
    sign = "+" if v >= 0 else ""
    return f"{sign}{v:.2f}"


def fmt_var_pct_td(vp) -> str:
    """Render a variance% as a full <td> with green/orange/red coloring.
    Returns the td element (not just the value) — used by the daily table."""
    if vp is None:
        return '<td class="dt-val">—</td>'
    if vp >= 0:
        color = "#15A796"
    elif vp >= -0.10:
        color = "#E4780C"
    else:
        color = "#FF612B"
    sign = "+" if vp >= 0 else ""
    return f'<td class="dt-val" style="color:{color};font-weight:600;">{sign}{vp*100:.1f}%</td>'


def var_pct_color(vp) -> str:
    """Return the var% color hex per the locked thresholds:
    >= 0 green · 0 to -10% orange · < -10% red. None → empty string."""
    if vp is None:
        return ""
    if vp >= 0:
        return "#15A796"
    if vp >= -0.10:
        return "#E4780C"
    return "#FF612B"


def match_rate_badge(dist, worst_level: int | None = None) -> str:
    """3-bucket Minutes/Hours-weighted goal-coverage badge for breakdown
    cards: Direct (L0) · Fallback (L1-5) · Unresolved (no L0-L5 goal).
    Returns empty string when no resolver data. Per scope § 556 (LOCKED
    at three buckets; L6 terminology retired by the goal-integrity
    contract — unresolved exposure is excluded from goal blends)."""
    if not dist:
        return ""
    direct = dist.get("direct", 0) * 100
    partial = dist.get("partial", 0) * 100
    unres = dist.get("unresolved", 0) * 100
    tip = "Goal coverage — percentages weighted by productive minutes."
    if worst_level is not None and worst_level > 0:
        tip += f" Worst resolved fallback: L{worst_level}."
    if unres > 0:
        tip += (f" Unresolved exposure ({unres:.1f}%) has no L0-L5 goal and "
                f"is excluded from goal blends/variance/status.")
    return (
        f'<span class="match-rate-badge" title="{tip}">'
        f'<span class="mr-direct">Direct {direct:.0f}%</span>'
        f'<span class="mr-sep">·</span>'
        f'<span class="mr-fallback">Fallback {partial:.0f}%</span>'
        f'<span class="mr-sep">·</span>'
        f'<span class="mr-unresolved">Unresolved {unres:.0f}%</span>'
        f'</span>'
    )


def build_breakdown_rows(bd_data: dict, with_client_count: bool = False) -> str:
    """Build HTML rows for a Phase 2 breakdown panel.

    bd_data shape (from compute_breakdown_metrics / compute_top5_by_group /
    compute_qa_breakdown_metrics):
        {
            "rows": [{"category", "charts", "cph_actual", "cph_goal",
                      "var", "var_pct", "worst_level", "match_dist",
                      "pct_of_total", ["client_count"]}, ...],
            "total_charts", "total_cph_actual", "total_cph_goal",
            "total_var", "total_var_pct"
        }
    """
    rows_data = bd_data.get("rows") or []
    total_charts = bd_data.get("total_charts") or 0
    rows = ""
    for r in rows_data:
        charts = r.get("charts") or 0
        p = (charts / total_charts * 100) if total_charts > 0 else 0
        bar_w = min(100, p)
        cat_cell = (
            f'<div style="font-weight:600;color:#002677;font-size:12px;">{r["category"]}</div>'
        )
        if with_client_count:
            cc = r.get("client_count")
            if cc is not None:
                cat_cell += (
                    f'<div style="font-size:10px;color:#7D7F81;margin-top:2px;">'
                    f'{cc} client{"s" if cc != 1 else ""}</div>'
                )
        cph_actual = r.get("cph_actual") or 0
        goal_cell = fmt_cph_goal(r.get("cph_goal"), r.get("worst_level"), r.get("match_dist"))
        var = r.get("var")
        var_pct = r.get("var_pct")
        var_cell = fmt_var_abs(var) if var is not None else "—"
        if var_pct is None:
            vp_cell = "—"
            vp_color = ""
        else:
            vp_color = var_pct_color(var_pct)
            sign = "+" if var_pct >= 0 else ""
            vp_cell = f'{sign}{var_pct*100:.1f}%'
        rows += f'''<tr>
            <td style="font-size:12px;">{cat_cell}</td>
            <td style="text-align:right;font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:12px;">{fmt(charts)}</td>
            <td style="text-align:right;font-size:12px;">{p:.1f}%</td>
            <td style="width:120px;">
                <div style="background:#D9F6FA;border-radius:4px;height:8px;width:100%;position:relative;">
                    <div style="background:#002677;border-radius:4px;height:8px;width:{canonical_numeric.css_percent(bar_w)}%;"></div>
                </div>
            </td>
            <td style="text-align:right;font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:12px;">{goal_cell}</td>
            <td style="text-align:right;font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:12px;">{cph_actual:.2f}</td>
            <td style="text-align:right;font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:12px;">{var_cell}</td>
            <td style="text-align:right;font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:12px;color:{vp_color};font-weight:600;">{vp_cell}</td>
        </tr>'''
    # Total row (Minutes/Hours-weighted blends across the entire card).
    # Goal-integrity contract: the total goal is a RESOLVED-exposure blend,
    # so the cell always carries the card's coverage provenance (direct /
    # fallback / unresolved split + worst resolved level) instead of
    # rendering a bare number the reader would take as fully direct.
    t_cph_actual = bd_data.get("total_cph_actual") or 0
    t_cph_goal = bd_data.get("total_cph_goal")
    t_var = bd_data.get("total_var")
    t_var_pct = bd_data.get("total_var_pct")
    t_cov = bd_data.get("card_goal_coverage")
    t_dist = bd_data.get("card_match_dist")
    if t_cph_goal is None:
        if t_cov is not None and t_cov.get("hasUnresolved"):
            t_goal_cell = ('<span class="fb-unresolved" title="No CPH goal '
                           'resolved through fallback level L5 for any '
                           'productive minutes — goal comparison unavailable">'
                           '—</span>')
        else:
            t_goal_cell = "—"
    elif t_dist is not None:
        _t_worst = t_cov.get("worstResolvedLevel") if t_cov else None
        _t_tip = "Blend over resolved exposure. " + _coverage_tip(t_dist, _t_worst)
        _t_cls = ("fb-partial" if (t_dist.get("partial", 0) > 0
                                   or t_dist.get("unresolved", 0) > 0) else "")
        _cls_attr = f' class="{_t_cls}"' if _t_cls else ""
        t_goal_cell = f'<span{_cls_attr} title="{_t_tip}">{t_cph_goal:.2f}</span>'
    else:
        t_goal_cell = f"{t_cph_goal:.2f}"
    t_var_cell = fmt_var_abs(t_var) if t_var is not None else "—"
    if t_var_pct is None:
        t_vp_cell = "—"
        t_vp_color = ""
    else:
        t_vp_color = var_pct_color(t_var_pct)
        sign = "+" if t_var_pct >= 0 else ""
        t_vp_cell = f'{sign}{t_var_pct*100:.1f}%'
    rows += f'''<tr style="border-top:2px solid #D9F6FA;background:#FAF8F2;">
        <td style="font-weight:700;color:#002677;font-size:12px;">Total</td>
        <td style="text-align:right;font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-weight:700;font-size:12px;">{fmt(total_charts)}</td>
        <td style="text-align:right;font-weight:700;font-size:12px;">100%</td>
        <td></td>
        <td style="text-align:right;font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-weight:700;font-size:12px;">{t_goal_cell}</td>
        <td style="text-align:right;font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-weight:700;font-size:12px;">{t_cph_actual:.2f}</td>
        <td style="text-align:right;font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-weight:700;font-size:12px;">{t_var_cell}</td>
        <td style="text-align:right;font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-weight:700;font-size:12px;color:{t_vp_color};">{t_vp_cell}</td>
    </tr>'''
    return rows


def breakdown_panel(title: str, bd_data: dict, panel_id: str = "",
                    with_client_count: bool = False, cat_label: str | None = None) -> str:
    """Wrap a Phase 2 breakdown table in the standard card chrome with a
    goal-coverage badge in the header. `cat_label` overrides the column label
    ("Category" / "Group" / etc.)."""
    _cov = bd_data.get("card_goal_coverage")
    badge = match_rate_badge(bd_data.get("card_match_dist"),
                             _cov.get("worstResolvedLevel") if _cov else None)
    if cat_label is None:
        cat_label = "Group" if with_client_count else "Category"
    return f'''
    <div class="breakdown-card">
        <div class="bd-hdr">
            <span>{title}</span>
            {badge}
        </div>
        <table class="bd-table">
            <thead><tr>
                <th style="text-align:left;">{cat_label}</th>
                <th style="text-align:right;">Charts</th>
                <th style="text-align:right;">%</th>
                <th>Distribution</th>
                <th style="text-align:right;">CPH Goal</th>
                <th style="text-align:right;">CPH Actual</th>
                <th style="text-align:right;">Var</th>
                <th style="text-align:right;">Var%</th>
            </tr></thead>
            <tbody>{build_breakdown_rows(bd_data, with_client_count=with_client_count)}</tbody>
        </table>
    </div>'''


def compute_daily_pace(month_key: str, mtd_actual: float, goal: float,
                       today_str: str, goal_state: str | None = None) -> dict:
    """Compute daily required pace, projected total, etc."""
    year, month = int(month_key[:4]), int(month_key[5:7])

    # Days in month
    if month == 12:
        last_day = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        last_day = date(year, month + 1, 1) - timedelta(days=1)

    total_cal_days = last_day.day
    today = (datetime.strptime(today_str, "%Y-%m-%d").date() if today_str
             else execution_clock.execution_date())

    # Count working days (Mon-Fri) in month
    working_days_total = 0
    working_days_elapsed = 0
    first_day = date(year, month, 1)

    for d_offset in range(total_cal_days):
        day = first_day + timedelta(days=d_offset)
        if day.weekday() < 5:  # Mon-Fri
            working_days_total += 1
            if day <= today and get_month_key(day.isoformat()) == month_key:
                working_days_elapsed += 1

    working_days_remaining = max(1, working_days_total - working_days_elapsed)
    remaining = max(0, goal - mtd_actual)
    daily_required = remaining / working_days_remaining if working_days_remaining > 0 else 0

    # Projection based on current daily rate
    daily_rate = mtd_actual / working_days_elapsed if working_days_elapsed > 0 else 0
    projected = daily_rate * working_days_total if daily_rate > 0 else 0

    pct_complete = mtd_actual / goal if goal > 0 else 0
    pct_time = working_days_elapsed / working_days_total if working_days_total > 0 else 0

    # Status
    diff = pct_complete - pct_time
    if diff >= 0.03:
        status_label, status_color = "Ahead", "#15A796"
    elif diff >= -0.02:
        status_label, status_color = "On Track", "#15A796"
    elif diff >= -0.08:
        status_label, status_color = "Monitor", "#E4780C"
    else:
        status_label, status_color = "Behind", "#FF612B"

    # CAP-WP0R-R1 / CAP-BL-003: a pace verdict is a GOAL-DEPENDENT claim. When
    # the goal was never sourced, `diff` above is computed against a zero that
    # means "unknown", so every month collapses to "Behind" — a fabricated
    # verdict. Collapse it to the explicit unavailable state instead. Branches on
    # goalState, never on `goal > 0`.
    _gs = goal_state if goal_state is not None else _goal_state(goal)
    status_label, status_color = goal_status(status_label, status_color, _gs)

    return {
        "goal": goal,
        "goalState": _gs,
        "mtdActual": mtd_actual,
        "remaining": remaining,
        "pctComplete": pct_complete,
        "pctTime": pct_time,
        "workingDaysTotal": working_days_total,
        "workingDaysElapsed": working_days_elapsed,
        "workingDaysRemaining": working_days_remaining,
        "dailyRequired": round(daily_required),
        "dailyRate": round(daily_rate),
        "projected": round(projected),
        "statusLabel": status_label,
        "statusColor": status_color,
    }


def pct_of_goal(value: float, goal: float | None) -> float | None:
    """BG guard (v1.4 Loop E, D-33): percent-of-goal is UNDEFINED when the
    goal is blank/zero — return None (renders '—' via pct()), never divide
    by a fallback. Applies on every surface: monthly cards, hero/bottom
    line, KPI strip, quarter card, Historical/YTD."""
    if not goal or goal <= 0:
        return None
    return (value or 0.0) / goal


def _month_goal(month_key: str) -> float:
    """Monthly volume goal from QUARTERLY_GOALS; 0 = unset (BG: treated as
    'no goal', never a denominator)."""
    for q in QUARTERLY_GOALS.values():
        m = (q.get("months") or {}).get(month_key)
        if m:
            try:
                return float(m.get("goal") or 0)
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def _month_goal_from_config(month_key: str, goals_config: dict) -> float:
    """Testable form of ``_month_goal`` over an explicit monthly-goal source."""
    for quarter in goals_config.values():
        month = (quarter.get("months") or {}).get(month_key)
        if month is None:
            continue
        try:
            return float(month.get("goal") or 0)
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def _calendar_months_through(day: date) -> list[str]:
    return [f"{day.year}-{month:02d}" for month in range(1, day.month + 1)]


def compute_historical_ytd_summary(
    data: list[dict],
    resolver=None,
    goals_config: dict | None = None,
) -> dict:
    """Compute the Historical page's shared calendar-YTD executive summary.

    Period: January 1 through the maximum valid production-feed date. Charts
    and productive minutes use the same unfiltered actuals population as
    ``compute_historical``. Actual CPH is ``Σ charts ÷ (Σ minutes / 60)``.
    Goal CPH and coverage are delegated to the accepted goal-resolution
    contract in ``cph_goals.blend_goal_over_rows``.

    Volume goals come only from the repository's authoritative VH-maintained
    monthly operational source. The latest partial month is time-phased using
    the same Monday-Friday elapsed/total convention as ``compute_daily_pace``.
    A cumulative YTD goal is unavailable when *any* month in the shared YTD
    period has no positive goal; missing months are never silently dropped.
    """
    parsed_rows: list[tuple[date, dict]] = []
    for row in data:
        try:
            parsed_rows.append((
                datetime.strptime(str(row.get("StatusDate") or ""), "%Y-%m-%d").date(),
                row,
            ))
        except (TypeError, ValueError):
            continue
    if not parsed_rows:
        return {}

    period_end = max(day for day, _ in parsed_rows)
    period_start = date(period_end.year, 1, 1)
    ytd_rows = [
        row for day, row in parsed_rows
        if period_start <= day <= period_end
    ]
    charts = sum(float(row.get("Chart_Count") or 0.0) for row in ytd_rows)
    productive_minutes = sum(float(row.get("Minutes") or 0.0) for row in ytd_rows)
    actual_cph = (
        charts / (productive_minutes / 60.0)
        if productive_minutes > 0 else None
    )

    goal_blend = cph_goals.blend_goal_over_rows(ytd_rows, resolver)
    blended_goal_cph = goal_blend.get("blendedGoal")
    coverage = goal_blend.get("coverage") or cph_goals.coverage_meta(0, 0, 0)
    coverage_pct = coverage.get("resolvedPct", 0.0)
    cph_variance = (
        actual_cph - blended_goal_cph
        if actual_cph is not None and blended_goal_cph is not None
        and coverage_pct > 0 else None
    )
    cph_variance_pct = (
        cph_variance / blended_goal_cph
        if cph_variance is not None and blended_goal_cph else None
    )

    monthly_goals = goals_config if goals_config is not None else QUARTERLY_GOALS
    monthly_goal_details: list[dict] = []
    missing_goal_months: list[str] = []
    cumulative_goal = 0.0
    for month_key in _calendar_months_through(period_end):
        monthly_goal = _month_goal_from_config(month_key, monthly_goals)
        if monthly_goal <= 0:
            missing_goal_months.append(month_key)
            monthly_goal_details.append({
                "monthKey": month_key,
                "monthlyGoal": None,
                "elapsedWorkingDayPct": None,
                "expectedThroughFeedDate": None,
            })
            continue
        pace = compute_daily_pace(month_key, 0.0, monthly_goal, period_end.isoformat())
        elapsed_pct = pace["pctTime"]
        expected = monthly_goal * elapsed_pct
        cumulative_goal += expected
        monthly_goal_details.append({
            "monthKey": month_key,
            "monthlyGoal": monthly_goal,
            "elapsedWorkingDayPct": elapsed_pct,
            "expectedThroughFeedDate": expected,
        })

    chart_goal_available = not missing_goal_months
    ytd_goal_charts = cumulative_goal if chart_goal_available else None
    chart_variance = (
        charts - ytd_goal_charts if ytd_goal_charts is not None else None)
    chart_variance_pct = (
        charts / ytd_goal_charts - 1.0 if ytd_goal_charts else None)
    if not chart_goal_available:
        chart_status = "Goal unavailable"
    elif chart_variance > 0:
        chart_status = "Ahead of plan"
    elif chart_variance < 0:
        chart_status = "Behind plan"
    else:
        chart_status = "On plan"

    volume_goal_source = (
        f"{paths.QUARTERLY_GOALS_CSV.name} monthly operational goals")
    if missing_goal_months:
        volume_goal_source += (
            f"; cumulative YTD goal unavailable — unset months: "
            f"{', '.join(missing_goal_months)}")
    elif period_end < _month_end(get_month_key(period_end.isoformat())):
        volume_goal_source += (
            "; latest partial month time-phased by elapsed/total "
            "Monday-Friday working days")
    combined_goal_source = (
        f"{volume_goal_source}; {paths.CPH_GOALS_XLSX.name} L0-L5 resolved "
        "goals for productive-minutes-weighted CPH")

    coverage_status = coverage.get("goalCoverageStatus")
    coverage_label = {
        cph_goals.COVERAGE_FULL_DIRECT: "Full direct coverage",
        cph_goals.COVERAGE_FULL_WITH_FALLBACK: "Full coverage with fallback",
        cph_goals.COVERAGE_PARTIAL: "Partial coverage",
        cph_goals.COVERAGE_NONE: "No goal coverage",
    }.get(coverage_status, "No goal coverage")
    if coverage_pct <= 0:
        coverage_disclosure = (
            "No productive minutes have a resolved CPH goal; comparison suppressed.")
    elif coverage_pct < 1:
        coverage_disclosure = (
            f"CPH comparison covers {coverage_pct * 100:.1f}% of productive "
            "minutes; unresolved exposure is excluded from the goal blend.")
    else:
        coverage_disclosure = (
            f"CPH comparison covers {coverage_pct * 100:.1f}% of productive minutes.")

    summary = {
        "projectYear": str(period_end.year),
        "periodStart": period_start.isoformat(),
        "periodEnd": period_end.isoformat(),
        "charts": charts,
        "productiveMinutes": productive_minutes,
        "actualCPH": actual_cph,
        "blendedGoalCPH": blended_goal_cph,
        "cphVariance": cph_variance,
        "cphVariancePct": cph_variance_pct,
        "goalCoverage": coverage,
        "goalCoveragePct": coverage_pct,
        "goalMatchDist": {
            "direct": coverage.get("directPct", 0.0),
            "partial": coverage.get("partialPct", 0.0),
            "unresolved": coverage.get("unresolvedPct", 0.0),
        },
        "goalCoverageLabel": coverage_label,
        "goalCoverageDisclosure": coverage_disclosure,
        "goalCharts": ytd_goal_charts,
        "chartVariance": chart_variance,
        "chartVariancePct": chart_variance_pct,
        "chartStatus": chart_status,
        "chartGoalAvailable": chart_goal_available,
        "missingChartGoalMonths": missing_goal_months,
        "monthlyGoalDetails": monthly_goal_details,
        "goalSource": combined_goal_source,
        "isPartialLatestMonth": (
            period_end < _month_end(get_month_key(period_end.isoformat()))),
    }
    summary["auditRow"] = {
        "Project_Year": summary["projectYear"],
        "Period_Start": summary["periodStart"],
        "Period_End": summary["periodEnd"],
        "YTD_Charts": charts,
        "YTD_Goal_Charts": ytd_goal_charts,
        "YTD_Chart_Variance": chart_variance,
        "YTD_Chart_Variance_Pct": chart_variance_pct,
        "YTD_Productive_Minutes": productive_minutes,
        "YTD_Actual_CPH": actual_cph,
        "YTD_Blended_Goal_CPH": blended_goal_cph,
        "YTD_CPH_Variance": cph_variance,
        "YTD_Goal_Coverage_Pct": coverage_pct,
        "Goal_Source": combined_goal_source,
    }
    return summary


def compute_historical(data: list[dict], resolver=None,
                       current_month: str | None = None) -> dict:
    """Historical / YTD aggregates (v1.4 Loop E, D-33): month grain over ALL
    data months (the Monthly tab shows only the active quarter) + quarter
    cards + goal-set attainment. NO day-level rows by design. Reuses the
    reconciliation-pinned aggregation primitives (aggregate_monthly /
    compute_breakdown_metrics) read-only."""
    monthly_charts = aggregate_monthly(data)
    monthly_mix = compute_historical_monthly_mix(data)
    mix_month_meta = {m["monthKey"]: m for m in monthly_mix["months"]}
    minutes_by_month: dict[str, float] = defaultdict(float)
    for r in data:
        mk = get_month_key(r["StatusDate"])
        minutes_by_month[mk] += r.get("Minutes", 0) or 0

    months_out: list[dict] = []
    for mk in sorted(monthly_charts):
        charts = monthly_charts[mk]
        minutes = minutes_by_month.get(mk, 0.0)
        hours = minutes / 60.0
        cph = (charts / hours) if hours > 0 else None
        goal = _month_goal(mk)
        cph_goal = None
        goal_dist = None
        goal_coverage = None
        if resolver is not None:
            bd = compute_breakdown_metrics(data, "Source", mk, resolver=resolver)
            # Resolved-exposure blend + authoritative coverage metadata —
            # carried into the month dict so the Historical tab renders
            # provenance instead of a bare number (goal-integrity contract).
            cph_goal = bd.get("total_cph_goal")
            goal_dist = bd.get("card_match_dist")
            goal_coverage = bd.get("card_goal_coverage")
        label = None
        for q in QUARTERLY_GOALS.values():
            m = (q.get("months") or {}).get(mk)
            if m:
                label = m.get("label")
                break
        months_out.append({
            "monthKey": mk,
            "label": label or mk,
            "charts": charts,
            "hours": hours,
            "cph": cph,
            "cphGoal": cph_goal,
            "cphGoalDist": goal_dist,
            "cphGoalCoverage": goal_coverage,
            "goal": goal if goal > 0 else None,          # BG: unset → None
            "attainPct": pct_of_goal(charts, goal),      # BG: None when unset
            "isCurrent": mk == current_month,
            "latestAvailableDate": mix_month_meta.get(mk, {}).get(
                "latestAvailableDate"),
            "isPartial": bool(mix_month_meta.get(mk, {}).get("isPartial")),
        })

    quarters_out: list[dict] = []
    for qk in sorted(QUARTERLY_GOALS):
        q = QUARTERLY_GOALS[qk]
        q_months = sorted((q.get("months") or {}))
        actual = sum(monthly_charts.get(mk, 0) for mk in q_months)
        minutes = sum(minutes_by_month.get(mk, 0.0) for mk in q_months)
        goal_sum = sum(_month_goal(mk) for mk in q_months)
        set_months = sum(1 for mk in q_months if _month_goal(mk) > 0)
        cph = (actual / (minutes / 60.0)) if minutes > 0 else None
        quarters_out.append({
            "quarterKey": qk,
            "label": q.get("label") or qk,
            "actual": actual,
            "goal": goal_sum if goal_sum > 0 else None,  # BG
            "attainPct": pct_of_goal(actual, goal_sum),  # BG
            "cph": cph,
            "goalMonthsSet": set_months,
            "monthCount": len(q_months),
            "hasData": any(mk in monthly_charts for mk in q_months),
        })

    # Goal-set attainment (BG: months without goals are excluded from BOTH
    # sides of the ratio, and the exclusion count is disclosed).
    set_actual = sum(m["charts"] for m in months_out if m["goal"])
    set_goal = sum(m["goal"] for m in months_out if m["goal"])
    unset_months = sum(1 for m in months_out if not m["goal"])
    return {
        "months": months_out,
        "quarters": quarters_out,
        "goalSetAttainPct": pct_of_goal(set_actual, set_goal),
        "goalSetActual": set_actual,
        "goalSetGoal": set_goal if set_goal > 0 else None,
        "unsetGoalMonths": unset_months,
        "dataMonthCount": len(months_out),
        "displayStartMonth": months_out[0]["monthKey"] if months_out else None,
        "displayEndMonth": months_out[-1]["monthKey"] if months_out else None,
        "monthlyMix": monthly_mix,
        "ytdPerformance": compute_historical_ytd_summary(data, resolver),
    }


# ============================================================================
# BUILD DASHBOARD DATA
# ============================================================================

def build_dashboard_data(
    data: list[dict],
    resolver=None,
    qa_coderqa_rows: list[dict] | None = None,
    qa_gamma_rows: list[dict] | None = None,
    qa_inventory: dict | None = None,
    qa_coderqa_inventory: dict | None = None,
    qa_resolver=None,
    commitments: list[dict] | None = None,
    mrm_inventory: dict | None = None,
    mapping: dict | None = None,
    goals_path: Path | None = None,
    filtered_actuals: list[dict] | None = None,
    og_engine: dict | None = None,
    inventory_miss_analysis: dict | None = None,
    # Governed build clock (injected). See `generatedAt` below.
    build_timestamp: str | None = None,
) -> dict:
    """Build the complete data structure for the HTML dashboard.

    `resolver` is the Phase 1 CPH-goal resolver from cph_goals.build_resolver().
    When None, the dashboard renders without CPH-Goal/FTE-derived columns
    (legacy `python3 Onshore_Monthly_Tracker.py` entry point).

    Phase 3 — QA tab inputs:
      `qa_coderqa_rows` — pre-mapped CoderQA rows (qa_production.load_coderqa
                          + client_mapping.apply_mapping)
      `qa_gamma_rows`   — pre-mapped Gamma QA rows (in-scope WorkFunctions only)
      `qa_inventory`    — output of qa_production.load_qa_inventory()
      `qa_resolver`     — cph_goals.build_qa_resolver() result
    When all four are None, the QA tab is hidden — backward compat preserved.

    Phase 4 — Pulse + Key Accounts tab inputs:
      `commitments`     — output of client_pulse.load_commitments()
      `mrm_inventory`   — output of client_pulse.load_mrm_inventory()
                          (already mapping-enriched by orchestrator)
      `mapping`         — Client_Mapping dict from client_mapping.load_mapping()
    When commitments is None, both Pulse and Key Accounts tabs are hidden.

    Phase 5 — Executive Summary tab inputs:
      `goals_path`      — Path to CY26_CPH_Goals.xlsx for mock-data detection
                          (O32 row 5). When None, the mock-data caveat
                          downgrades to OFF and the rest of the Exec Summary
                          renders unaffected.
    The Exec Summary always renders when monthly + quarterly data exist,
    regardless of whether Phase 3/4 inputs are present (Pulse / QA insights
    surface as `cannot_evaluate` in the data-quality sidebar in that case).
    """

    today_str = max(row["StatusDate"] for row in data)
    current_month = get_month_key(today_str)

    # Auto-detect active quarter
    qtr_key, qtr_cfg = get_active_quarter(today_str)
    display_months = sorted(qtr_cfg["months"].keys())

    monthly_totals = aggregate_monthly(data)
    daily_totals = aggregate_daily(data)
    daily_minutes = aggregate_daily_minutes(data)

    # Historical CPH by chart type (for mix-adjusted goals)
    hist_cph = compute_historical_cph_by_type(data)
    # Daily detail (charts, minutes, CPH, avg pages, expected volume + Phase 2
    # FTE columns + CPH Goal blend when resolver is supplied)
    daily_detail = compute_daily_detail(data, hist_cph, resolver=resolver)

    # ---- Monthly goal tracking ----
    months_data = []
    for mk in display_months:
        mcfg = qtr_cfg["months"][mk]
        goal = mcfg["goal"]
        mtd = monthly_totals.get(mk, 0)

        # Get daily data for this month
        month_days = {d: v for d, v in daily_totals.items() if get_month_key(d) == mk}
        sorted_days = sorted(month_days.items())

        # CAP-BL-003: carry the SOURCE state into pace so a goal that was never
        # supplied cannot produce a pace verdict (see compute_daily_pace).
        pace = compute_daily_pace(mk, mtd, goal, today_str,
                                  goal_state=mcfg.get("goalState"))

        # Daily breakdown for the table with enhanced columns
        daily_entries = []
        cumulative = 0
        cumulative_goal = 0
        cumulative_charts_for_cph = 0
        cumulative_minutes_for_cph = 0
        for d, vol in sorted_days:
            cumulative += vol
            dt = datetime.strptime(d, "%Y-%m-%d")
            dd = daily_detail.get(d, {})
            daily_goal = dd.get("expected", 0)  # mix-adjusted expected
            cumulative_goal += daily_goal
            cumulative_charts_for_cph += dd.get("charts", vol)
            cumulative_minutes_for_cph += dd.get("minutes", 0)
            cph_mtd = (cumulative_charts_for_cph / (cumulative_minutes_for_cph / 60.0)
                       if cumulative_minutes_for_cph > 0 else 0)
            daily_entries.append({
                "date": d,
                "dayName": dt.strftime("%a"),
                "dayOfWeek": dt.weekday(),
                "volume": round(vol),
                "cumulative": round(cumulative),
                "dailyGoal": round(daily_goal),
                "cumulativeGoal": round(cumulative_goal),
                "dailyCPH": dd.get("cph", 0),
                "avgPages": dd.get("avgPages", 0),
                "cphMTD": round(cph_mtd, 2),
                "uniqueCoders": dd.get("uniqueCoders", 0),
                "avgHoursPerFte": dd.get("avgHoursPerFte", 0),
                "avgChartsPerFte": dd.get("avgChartsPerFte", 0),
                "cphGoal": dd.get("cphGoal"),
                "cphVarPct": dd.get("cphVarPct"),
                "matchLevel": dd.get("matchLevel"),
                "matchDist": dd.get("matchDist"),
                "goalCoverage": dd.get("goalCoverage"),
            })

        months_data.append({
            "monthKey": mk,
            "label": mcfg["label"],
            "pace": pace,
            "dailyEntries": daily_entries,
        })

    # ---- Breakdowns (current month) — Review_Case instead of Review_Type ----
    # Phase 2: each card now carries CPH Goal / Actual / Var / Var% per row
    # (Minutes-weighted blend) plus a 3-bucket match-rate badge.
    by_coding_type = compute_breakdown_metrics(data, "Coding_Type", current_month, resolver=resolver)
    by_segment = compute_breakdown_metrics(data, "Segment", current_month, resolver=resolver)
    by_source = compute_breakdown_metrics(data, "Source", current_month, resolver=resolver)
    by_uhc = compute_breakdown_metrics(data, "ISUHC", current_month, resolver=resolver)
    by_review_case = compute_breakdown_metrics(data, "Review_Case", current_month, resolver=resolver)
    # Phase 2: new Top-5 card grouped by Layer-2 Group (from client_mapping)
    by_top5_group = compute_top5_by_group(data, current_month, resolver=resolver)

    # ---- YTD CPH breakdowns (Key Trends tab) — whole-year-to-date CPH vs the
    # Minutes-weighted 2026 goal and 2025 baseline blends (month_key=None). ----
    ytd_cph_coding_type = compute_breakdown_metrics(data, "Coding_Type", None, resolver=resolver)
    ytd_cph_segment = compute_breakdown_metrics(data, "Segment", None, resolver=resolver)
    ytd_cph_source = compute_breakdown_metrics(data, "Source", None, resolver=resolver)
    ytd_cph_uhc = compute_breakdown_metrics(data, "ISUHC", None, resolver=resolver)
    ytd_cph_review_case = compute_breakdown_metrics(data, "Review_Case", None, resolver=resolver)
    ytd_cph_top5_group = compute_top5_by_group(data, None, resolver=resolver)

    # ---- Trends ----
    cph_trend = compute_cph_trend(data)
    pages_trend = compute_avg_pages_trend(data)

    # Daily volume + 7-observed-weekday MA over the latest 60 feed dates.
    # Compute the MA before truncating so the first displayed weekday can still
    # use qualifying dates immediately before the visible plot window.
    all_days_sorted = sorted(daily_totals.items())
    all_vol_ma = business_day_moving_average(
        all_days_sorted, TREND_PRIMARY_OBSERVED_WEEKDAYS)
    recent_vol_pairs = list(zip(all_days_sorted, all_vol_ma))[
        -TREND_CHART_OBSERVED_DATES:]
    volume_trend = [
        {"date": d, "volume": round(v), "ma7": (round(m) if m is not None else None)}
        for (d, v), m in recent_vol_pairs
    ]

    # CPH trend (latest 60 observed feed dates).
    cph_items = sorted(cph_trend.items())
    all_cph_ma = business_day_moving_average(
        cph_items, TREND_PRIMARY_OBSERVED_WEEKDAYS)
    recent_cph_pairs = list(zip(cph_items, all_cph_ma))[
        -TREND_CHART_OBSERVED_DATES:]
    cph_trend_data = [
        {"date": d, "cph": v, "ma7": (round(m, 2) if m is not None else None)}
        for (d, v), m in recent_cph_pairs
    ]

    # Pages trend (latest 60 feed dates) + 7-observed-weekday MA overlay.
    pages_items = sorted(pages_trend.items())
    all_pages_ma = business_day_moving_average(
        pages_items, TREND_PRIMARY_OBSERVED_WEEKDAYS)
    recent_pages_pairs = list(zip(pages_items, all_pages_ma))[
        -TREND_CHART_OBSERVED_DATES:]
    pages_trend_data = [
        {"date": d, "pages": v, "ma7": (round(m, 1) if m is not None else None)}
        for (d, v), m in recent_pages_pairs
    ]

    # Explicit context cards. These do not change the underlying CPH/page
    # formulas; they expose the averaging windows and comparison denominator.
    trend_cards = [
        compute_trend_card_context(all_days_sorted, "DAILY_VOLUME", "Daily volume"),
        compute_trend_card_context(cph_items, "DAILY_CPH", "Daily CPH"),
        compute_trend_card_context(pages_items, "PAGE_DENSITY", "Page density"),
    ]

    # ---- YTD summary ----
    ytd_charts = sum(monthly_totals.values())
    ytd_minutes_total = sum(daily_minutes.values())
    ytd_hours = ytd_minutes_total / 60.0
    ytd_cph = round(ytd_charts / ytd_hours, 2) if ytd_hours > 0 else 0

    # ---- Quarter summary ----
    qtr_goal = sum(mcfg["goal"] for mcfg in qtr_cfg["months"].values())
    qtr_actual = sum(monthly_totals.get(mk, 0) for mk in display_months)

    # Quarter minutes/hours for CPH
    qtr_minutes = sum(
        daily_minutes.get(d, 0) for d in daily_minutes if get_month_key(d) in display_months
    )
    qtr_hours = qtr_minutes / 60.0
    qtr_cph = round(qtr_actual / qtr_hours, 2) if qtr_hours > 0 else 0

    # Quarter working days
    today_date = datetime.strptime(today_str, "%Y-%m-%d").date()
    qtr_wd_total = 0
    qtr_wd_elapsed = 0
    for mk in display_months:
        yr, mo = int(mk[:4]), int(mk[5:7])
        if mo == 12:
            last = date(yr + 1, 1, 1) - timedelta(days=1)
        else:
            last = date(yr, mo + 1, 1) - timedelta(days=1)
        for d_off in range(last.day):
            day = date(yr, mo, 1) + timedelta(days=d_off)
            if day.weekday() < 5:
                qtr_wd_total += 1
                if day <= today_date:
                    qtr_wd_elapsed += 1

    qtr_wd_remaining = max(1, qtr_wd_total - qtr_wd_elapsed)
    qtr_remaining = max(0, qtr_goal - qtr_actual)
    qtr_daily_rate = qtr_actual / qtr_wd_elapsed if qtr_wd_elapsed > 0 else 0
    qtr_daily_required = qtr_remaining / qtr_wd_remaining if qtr_wd_remaining > 0 else 0
    qtr_projected = qtr_daily_rate * qtr_wd_total if qtr_daily_rate > 0 else 0
    qtr_pct_complete = qtr_actual / qtr_goal if qtr_goal > 0 else 0
    qtr_pct_time = qtr_wd_elapsed / qtr_wd_total if qtr_wd_total > 0 else 0

    # Quarter status
    qtr_diff = qtr_pct_complete - qtr_pct_time
    if qtr_diff >= 0.03:
        qtr_status_label, qtr_status_color = "Ahead", "#15A796"
    elif qtr_diff >= -0.02:
        qtr_status_label, qtr_status_color = "On Track", "#15A796"
    elif qtr_diff >= -0.08:
        qtr_status_label, qtr_status_color = "Monitor", "#E4780C"
    else:
        qtr_status_label, qtr_status_color = "Behind", "#FF612B"

    # Per-month summary for the quarter card
    qtr_month_summary = []
    for mk in display_months:
        mcfg_m = qtr_cfg["months"][mk]
        m_actual = monthly_totals.get(mk, 0)
        m_goal = mcfg_m["goal"]
        m_pct = m_actual / m_goal if m_goal > 0 else 0
        is_past_month = mk < current_month
        is_current_m = mk == current_month
        qtr_month_summary.append({
            "monthKey": mk,
            "label": mcfg_m["label"],
            "goal": m_goal,
            # CAP-BL-003: additive source state beside the unchanged numeric
            # transport. `goal` stays 0 for an un-set month; `goalState` says
            # WHY it is 0, so a consumer never reads zero as an approved target.
            "goalState": mcfg_m.get("goalState", _goal_state(m_goal)),
            "actual": round(m_actual),
            "pct": m_pct,
            "isPast": is_past_month,
            "isCurrent": is_current_m,
        })

    # CAP-BL-003: the quarter is UNSET_SOURCE unless at least one of its months
    # carries an approved goal. Derived from the month states rather than from
    # the summed zero, so a quarter cannot look "approved at 0".
    qtr_goal_state = (GOAL_STATE_SOURCED
                      if any(m["goalState"] == GOAL_STATE_SOURCED
                             for m in qtr_month_summary)
                      else GOAL_STATE_UNSET_SOURCE)

    # CAP-WP0R-R1 / CAP-BL-003: same rule at quarter grain — no sourced goal
    # means no pace verdict. Q3 previously rendered "Behind" purely because
    # pctComplete (0/0 → 0) trailed pctTime.
    qtr_status_label, qtr_status_color = goal_status(
        qtr_status_label, qtr_status_color, qtr_goal_state)

    quarter_data = {
        "key": qtr_key,
        "label": qtr_cfg["label"],
        "goal": qtr_goal,
        "goalState": qtr_goal_state,
        "actual": round(qtr_actual),
        "remaining": round(qtr_remaining),
        "pctComplete": qtr_pct_complete,
        "pctTime": qtr_pct_time,
        "workingDaysTotal": qtr_wd_total,
        "workingDaysElapsed": qtr_wd_elapsed,
        "workingDaysRemaining": qtr_wd_remaining,
        "dailyRate": round(qtr_daily_rate),
        "dailyRequired": round(qtr_daily_required),
        "projected": round(qtr_projected),
        "statusLabel": qtr_status_label,
        "statusColor": qtr_status_color,
        "cph": qtr_cph,
        "monthSummary": qtr_month_summary,
    }

    result = {
        "metadata": {
            # GOVERNED BUILD CLOCK. This was `datetime.now()`, which made the
            # rendered HTML differ on every minute boundary — a real
            # non-determinism in the production generator that gate 6.5.F was
            # papering over by stripping this field before comparing.
            #
            # Integration: two controls for this field were developed in
            # parallel and BOTH are kept.
            #   * QR injects `build_timestamp` into the renderer, so a caller
            #     can pin the stamp without touching module state. Retained —
            #     it is what makes a direct render() call reproducible.
            #   * CAP made `execution_clock` the single clock for the whole
            #     build (`generated_at_now()` -> `execution_stamp()`), with
            #     gate R1.30 failing any production module that reads the wall
            #     clock directly, and R1.32 asserting only allowlisted fields
            #     move when the clock moves.
            # The injected value still wins when supplied. The FALLBACK is now
            # the one execution clock rather than QR's `today_str`: falling back
            # to the data-derived max StatusDate conflated the generation stamp
            # with `dataThrough`, which is a source-derived field the clock must
            # never move. The orchestrator supplies the full `YYYY-MM-DD HH:MM`
            # stamp, so the footer keeps minute granularity and stays inside
            # execution_clock.HTML_EXECUTION_DERIVED. Neither path reads the
            # wall clock, so 6.5.F stays byte-stable with no normalization.
            "generatedAt": build_timestamp or generated_at_now(),
            # CAP-WP0R-R1 / Correction 2: goal SOURCE STATE at metadata grain,
            # governed by the canonical baseline projection alongside the
            # quarter-grain state. Derived from the active quarter's months, so
            # it can never disagree with quarter.goalState.
            "goalState": qtr_goal_state,
            "dataThrough": today_str,
            "currentMonth": current_month,
            "quarterKey": qtr_key,
            "version": APP_VERSION,
        },
        # Goal-integrity contract: authoritative portfolio-wide goal
        # coverage (cph_goals.coverage_meta over ALL loaded actuals) +
        # the resolved-exposure blended goal — the semantic-payload
        # anchor every surface's coverage figures must reconcile to.
        "goalCoverage": (cph_goals.blend_goal_over_rows(data, resolver)
                         if resolver is not None else None),
        "ytdSummary": {
            "totalCharts": round(ytd_charts),
            "totalHours": round(ytd_hours),
            "avgCPH": ytd_cph,
        },
        "quarter": quarter_data,
        "months": months_data,
        "breakdowns": {
            "currentMonth": current_month,
            "currentMonthLabel": qtr_cfg["months"].get(current_month, {}).get("label", current_month),
            "codingType": by_coding_type,
            "segment": by_segment,
            "source": by_source,
            "uhc": by_uhc,
            "reviewCase": by_review_case,
            "top5Group": by_top5_group,
        },
        "ytdCphBreakdowns": {
            "codingType": ytd_cph_coding_type,
            "segment": ytd_cph_segment,
            "source": ytd_cph_source,
            "uhc": ytd_cph_uhc,
            "reviewCase": ytd_cph_review_case,
            "top5Group": ytd_cph_top5_group,
        },
        "trends": {
            "volume": volume_trend,
            "cph": cph_trend_data,
            "pages": pages_trend_data,
            "cards": trend_cards,
            "chartWindowLabel": "Latest 60 observed feed dates",
        },
        # v1.4 Loop E (D-33) — Historical / YTD: month grain over ALL data
        # months + quarter cards; read-only reuse of pinned aggregates.
        "historical": compute_historical(data, resolver, current_month),
        "qa": _build_qa_block(
            qa_coderqa_rows, qa_gamma_rows, qa_inventory, qa_resolver,
            qtr_cfg, current_month, today_str,
            qa_coderqa_inventory=qa_coderqa_inventory,
        ),
        "pulse": _build_pulse_block(
            commitments, data, mrm_inventory, mapping, resolver, today_str,
            filtered_actuals=filtered_actuals, og_engine=og_engine,
            inventory_miss_analysis=inventory_miss_analysis,
        ),
        "keyAccounts": _build_key_accounts_block(
            commitments, data, mrm_inventory, mapping, resolver, today_str,
        ),
        # Phase 6 (c) — lowercase-key → canonical-value blob driving the
        # filter empty-state hint upgrade. Rendered once on <body> via
        # `data-mapped-clients`. Empty when mapping is None (legacy entry
        # point preserves no-blob behavior).
        "mappedClientsBlob": _build_mapped_clients_blob(mapping),
        # Phase 5 — exec summary built last so it can consume the other blocks.
    }
    # Threading: the execSummary block depends on monthly / quarter / pulse /
    # qa data being assembled above, so build it after the dict is staged.
    current_month_data = next(
        (m for m in months_data if m["monthKey"] == current_month),
        months_data[0] if months_data else None,
    )
    result["execSummary"] = _build_exec_summary_block(
        monthly=current_month_data,
        quarterly=quarter_data,
        pulse_data=result["pulse"],
        qa_data=result["qa"],
        actuals=data,
        commitments=commitments,
        mrm_inventory=mrm_inventory,
        resolver=resolver,
        today_str=today_str,
        goals_path=goals_path,
        og_engine=og_engine,
    )
    # v1.4 Loop D (D-32) — Capacity Needed builds after execSummary so its
    # downstream lanes tie out to the SAME O-G demand numbers the Exec tab
    # publishes (no recompute, no drift).
    result["capacityNeeded"] = _build_capacity_needed_block(
        result["pulse"], result["execSummary"], data, resolver, today_str,
    )
    # CAP-WP1 Track B: the governed Capacity SIGNAL projection. Built from the
    # payload above rather than recomputing anything, so the semantic layer
    # and the existing Capacity Needed tab can never disagree about a number.
    import capacity_producer
    result["capacitySignal"] = capacity_producer.build_capacity_projection(
        result["capacityNeeded"], result)
    # QR-WP4 — Quality Radar semantic model. Independent of every block above:
    # it reads its own governed extract and shares no calculation with the
    # Capacity/Pulse/Exec lanes, so it can neither perturb nor be perturbed by
    # them. Returns None when the QA extract is absent.
    #
    # Integration: the two workstreams each appended their own payload block at
    # this same point, which is why they collided. They are independent by
    # construction — Capacity reads `capacityNeeded` and the payload built
    # above, Quality Radar reads its own governed QA extract — so both are
    # attached and neither is ordered ahead of the other for any semantic
    # reason. Capacity is built first only because it consumes the payload that
    # already exists at this line.
    result["qualityRadar"] = _build_quality_radar_block(today_str)
    # CAP-WP2 Stages 5-6: the calendar-year basis — the §7.5 goal
    # reconciliation, the §7.8 outcome projection as a governed signal, and
    # the §4.2 strip. Built LAST because the strip READS the payload above and
    # derives nothing; it needs that payload complete. The coder gap is handed
    # in from `capacityNeeded` rather than recomputed, so there is exactly one
    # coder number on the page.
    # D-89: the calendar-year block below READS three produced artifacts
    # (attributed actuals, effective starts, and the §7.6 attribution
    # reconciliation). Write them HERE — after the Pulse payload completed
    # the in-memory state they derive from, and before the first render-path
    # read — so a first build in a clean clone can never consume a previous
    # run's files. Single writer: the orchestrator only logs these counts.
    import client_pulse as _cp
    import render_inputs as _ri
    _ri_counts = _ri.write_all(
        actuals=data,
        alloc_rows=_cp._ALLOCATION_LOG,
        start_rows=(((result.get("pulse") or {}).get(
            "startDateReconciliation") or {}).get("rows") or []),
        filtered_actuals=filtered_actuals or [],
        commitment_clients={
            str(c.get("standardizedClient") or "")
            for c in ((result.get("pulse") or {}).get("cards") or [])},
        as_of_date=(result.get("metadata") or {}).get("dataThrough") or "",
    )
    result["renderInputCounts"] = _ri_counts
    result["calendarYear"] = _build_calendar_year_block(result)
    return result


def coder_gap_provenance(cn_coding: list) -> tuple:
    """The binding-lane coder gap and its provenance, read off the Capacity
    Needed lanes (D-105 §C.9, D-112, D-113). Returns `(coder_gap, provenance)`.
    Module-level so the rule is testable on synthetic lanes; the calendar-year
    block is its only production caller."""
    _cn_lanes = [{"lane": ln.get("lane"), "source": ln.get("source"),
                  "gap": ln.get("gap"), "gapLabel": ln.get("gapLabel"),
                  "confidence": ln.get("confidence"),
                  # Carried so the surface can name the withheld state and
                  # publish magnitude-without-verdict. Read, never derived.
                  "gapPartial": ln.get("gapGoalPartial"),
                  "gapBasis": ln.get("gapBasis"),
                  "coverageShare": ln.get("goalCoverageShare"),
                  "unsupportedCharts": ln.get("goalUnsupportedCharts"),
                  "unsupportedTypes": ln.get("goalUnsupportedTypes"),
                  # D-112: dynamic share and the state-aware sentence.
                  "unsupportedShare": ln.get("goalUnsupportedShare"),
                  "partialState": ln.get("partialGapState"),
                  "partialStatement": ln.get("partialGapStatement"),
                  # D-113: lane grain and, for an unresolved lane, WHY.
                  "workFunction": ln.get("workFunction"),
                  "headlineAggregation": ln.get("headlineAggregation"),
                  "availabilityState": ln.get("availabilityState"),
                  "gapReason": (
                      "" if ln.get("gap") is not None
                      or ln.get("gapGoalPartial") is not None
                      else (ln.get("availabilityReason")
                            if ln.get("availabilityState")
                            not in (None, "RESOLVED")
                            else (ln.get("gapBasis") or "")))}
                 for ln in cn_coding]
    _deficits = [ln for ln in _cn_lanes
                 if ln["gap"] is not None and ln["gap"] < 0]
    # Withheld lanes, and among them the ones whose KNOWN partial magnitude is
    # already a deficit. A withheld surplus is still withheld, but it is not
    # evidence of a shortage and must not be headlined as one.
    _withheld = [ln for ln in _cn_lanes
                 if ln["gap"] is None and ln["gapPartial"] is not None]
    _withheld_short = [ln for ln in _withheld if ln["gapPartial"] < 0]
    # Genuinely nothing known — neither a gap nor a partial magnitude.
    _unresolved = [ln["lane"] for ln in _cn_lanes
                   if ln["gap"] is None and ln["gapPartial"] is None]
    _binding = min(_deficits, key=lambda ln: ln["gap"]) if _deficits else None
    coder_gap = abs(_binding["gap"]) if _binding else None
    # The withheld lane to name first: the largest KNOWN partial deficit, by
    # the same binding-lane rule the resolved figure uses. Never a sum.
    _binding_withheld = (min(_withheld_short, key=lambda ln: ln["gapPartial"])
                         if _withheld_short else
                         (_withheld[0] if _withheld else None))
    coder_gap_prov = {
        "key": "capacityNeeded.coding[].gap",
        "rule": ("the binding lane — the largest single coder deficit — "
                 "never a sum across lanes, which would net a surplus on one "
                 "source against a shortage on another and assert a "
                 "fungibility nobody approved"),
        "bindingLane": _binding["source"] if _binding else None,
        "lanes": _cn_lanes,
        "unresolvedLanes": _unresolved,
        "unresolvedLaneReasons": {ln["lane"]: ln["gapReason"] for ln in _cn_lanes
                                  if ln["gap"] is None and ln["gapPartial"] is None},
        # Consumed by `capacity_calendar_year` to set `coderGapWithheld` /
        # `coderGapWithheldReason`. Both fields existed and were never
        # populated, so the withheld state could not fire at all.
        #
        # A MINIMAL PROJECTION, not the lane dicts. Re-listing the full lane
        # would put `confidence` -- which degrades with feed age -- at a THIRD
        # payload address, and R1.32 rightly flagged it: the same clock-driven
        # value appearing at another address is another place it has to be
        # registered, watched and kept honest. Nothing here reads it, so it
        # does not travel. Only the four fields the withheld surface actually
        # renders are carried.
        "withheldLanes": [{"lane": ln["lane"], "source": ln["source"],
                           "gapPartial": ln["gapPartial"],
                           "gapBasis": ln["gapBasis"],
                           "partialState": ln["partialState"],
                           "partialStatement": ln["partialStatement"]}
                          for ln in _withheld],
        "withheldReason": ((_binding_withheld or {}).get("gapBasis") or ""),
        "withheldBindingLane": ((_binding_withheld or {}).get("source")
                                if _binding_withheld else None),
    }
    return coder_gap, coder_gap_prov


def _build_calendar_year_block(result):
    """CAP-WP2 §7.5 / §7.8 / §4.2. Compute-only; returns None on failure.

    The block is optional by construction: the calendar-year surfaces are
    additive, and a build that cannot produce them must still produce the
    dashboard rather than failing whole. Every degradation INSIDE the block is
    a governed Cannot Evaluate; this guard is for the block not existing.
    """
    import capacity_calendar_year as _ccy
    windows = _ccy.build_windows()
    recon = _ccy.goal_reconciliation(windows)
    # "Resource gap today" is already computed by the capacity chain. It is
    # read here, never re-derived — a second derivation is how two coder
    # numbers end up on one page.
    # NOT A SUM. `gap` is `available - needed` per lane, so summing them nets
    # Gamma's +31.9 surplus against MRM's -1,596.4 shortage — which asserts
    # that a coder on one source can be moved to another. Nothing approves
    # that, and it would understate the binding constraint by exactly the
    # surplus. A lane that cannot evaluate would also drop out of the sum
    # silently, making a partial total look like a portfolio total.
    #
    # The card therefore reports the BINDING LANE — the largest single
    # deficit, named — which is also the figure §7.8's own scan target quotes
    # (1,596, MRM's). Every lane travels with it so the reader sees the
    # distribution rather than one number standing in for three.
    # D-105 §C.9. An absent `gap` now has TWO meanings and they are not the
    # same fact:
    #   * WITHHELD — the lane has a real requirement and a known partial
    #     magnitude, but part of its volume is uncosted, so the approved-
    #     productivity gap is deliberately not stated. A gap EXISTS.
    #   * NOT CALCULABLE — there is no supported requirement or no staffing
    #     proxy at all. Nothing is known.
    # `gapGoalPartial` is what separates them: it is populated exactly when
    # the raw gap was computable and then suppressed for incomplete coverage.
    #
    # Collapsing the two is how a withheld figure reads to a leader as a
    # resolved one: the card used to drop the line entirely, so "we declined
    # to quantify this" and "there is no gap" looked identical — a blank.
    _cn_coding = (result.get("capacityNeeded") or {}).get("coding") or []
    coder_gap, coder_gap_prov = coder_gap_provenance(_cn_coding)
    projection = _ccy.outcome_projection(
        windows, reconciliation=recon, coder_gap=coder_gap,
        coder_gap_provenance=coder_gap_prov)
    return {
        "reconciliation": recon,
        "outcome": _ccy.projected_completion_signal(projection, windows),
        "downstream": _ccy.downstream_demand(windows),
        # Audit remaining is measured at its own work-function grain; coder
        # need is READ from the Capacity Needed lane for that work function
        # (D-112), never recomputed here; the gap stays unsupported for
        # staffing reasons. Kept OUT of every CODING headline coder figure.
        "informedAuditLane": _ccy.informed_audit_lane(
            windows, capacity_lanes=_cn_coding),
        "contextStrip": _ccy.demographics_strip(result),
    }


def _build_quality_radar_block(today_str):
    """QR-WP4 hand-off into quality_radar. Compute-only; returns the semantic
    page model or None. `as_of` is passed in, never sampled here, so repeated
    builds against an unchanged extract are byte-identical."""
    import paths as _paths
    if not _paths.QA_PERFORMANCE_CSV.exists():
        return None
    import quality_radar
    loaded = quality_radar.load_result_cells(
        _paths.QA_PERFORMANCE_CSV, as_of=today_str)
    cells = loaded["cells"]
    if not cells:
        return None
    master = quality_radar.build_season_to_date_master(cells)
    mapping = quality_radar.load_client_mapping(_paths.CLIENT_MAPPING_CSV)
    return quality_radar.build_page_model(
        cells, mapping, master, loaded, as_of=today_str,
        exceptions=loaded["exceptions"],
    )


def _build_capacity_needed_block(pulse_data, exec_data, actuals, resolver,
                                 today_str):
    """v1.4 Loop D (D-32) hand-off into capacity_needed. Returns None when
    the pulse (commitments) layer is absent — same conditional pattern as
    the Pulse/KA tabs; legacy entry points unchanged. The caveat staleness
    anchor is the wall-clock date (D-12 parity with the freshness battery)."""
    if not pulse_data:
        return None
    import capacity_needed
    return capacity_needed.build_capacity_needed(
        pulse_data, exec_data, actuals, resolver, today_str,
        calendar_today_str=execution_clock.execution_date_iso(),
    )


def _build_qa_block(
    coderqa_rows, gamma_rows, inventory, qa_resolver,
    qtr_cfg, current_month, today_str,
    qa_coderqa_inventory=None,
):
    """Phase 3 hand-off into qa_production. Returns None when QA inputs are
    not provided (legacy entry point preserves behavior).

    Phase 7: `qa_coderqa_inventory` is the new per-bucket inventory data
    source; merges into the inventory aggregator. Backward-compat default
    is None (legacy entry preserves Gamma-only behavior bit-for-bit)."""
    if (coderqa_rows is None and gamma_rows is None and inventory is None
            and qa_coderqa_inventory is None):
        return None
    import qa_production
    qtr_months = sorted(qtr_cfg["months"].keys())
    return qa_production.build_qa_dashboard_data(
        coderqa_rows or [],
        gamma_rows or [],
        inventory or {"latest_snapshot": None, "rows": [], "snapshot_count": 0},
        qa_resolver,
        qtr_months=qtr_months,
        current_month=current_month,
        today_str=today_str,
        coderqa_inventory=qa_coderqa_inventory,
    )


def _build_pulse_block(commitments, actuals, mrm_inv, mapping, resolver, today_str,
                       filtered_actuals=None, og_engine=None,
                       inventory_miss_analysis=None):
    """Phase 4 hand-off into client_pulse. Returns None when commitments is
    None — keeps Phase 1/2/3 entry points behaviorally unchanged.

    `filtered_actuals` is an optional accumulator the orchestrator threads
    in to capture actuals rows dropped by the season-to-date filter / the
    Project_Year leak fix. Only this path receives the list — KA uses the
    same `build_all_cards` internally and would double-count if both
    paths wrote into the same accumulator.
    """
    if not commitments or not mapping:
        return None
    import client_pulse
    return client_pulse.build_pulse_dashboard_data(
        commitments, actuals,
        mrm_inv or {"latest_snapshot": None, "rows": [], "snapshot_count": 0},
        mapping, resolver, today_str,
        filtered_actuals=filtered_actuals, og_engine=og_engine,
        inventory_miss_analysis=inventory_miss_analysis,
    )


def _build_mapped_clients_blob(mapping):
    """Phase 6 (c) hand-off into client_pulse.build_mapped_clients_blob.
    Returns an empty dict when mapping is None — keeps legacy entry points
    behaviorally unchanged (no `data-mapped-clients` payload)."""
    if not mapping:
        return {}
    import client_pulse
    return client_pulse.build_mapped_clients_blob(mapping)


def _build_key_accounts_block(commitments, actuals, mrm_inv, mapping, resolver, today_str):
    """Phase 4 hand-off into key_accounts. Same gate as Pulse — both share
    inputs, only the selection inside differs."""
    if not commitments or not mapping:
        return None
    import key_accounts
    return key_accounts.build_dashboard_data(
        commitments, actuals,
        mrm_inv or {"latest_snapshot": None, "rows": [], "snapshot_count": 0},
        mapping, resolver, today_str,
    )


def _build_exec_summary_block(
    monthly, quarterly, pulse_data, qa_data, actuals,
    commitments, mrm_inventory, resolver, today_str, goals_path,
    og_engine=None,
):
    """Phase 5 hand-off into exec_summary. The Exec Summary tab renders
    whenever monthly + quarterly are present (the legacy + Phase 1 entry
    points). Pulse / QA / commitments inputs may all be None — those
    insights surface as `cannot_evaluate` in the data-quality sidebar
    rather than failing."""
    if monthly is None or quarterly is None:
        return None
    import exec_summary
    return exec_summary.build_exec_summary_dashboard_data(
        monthly=monthly, quarterly=quarterly,
        pulse_data=pulse_data, qa_data=qa_data,
        actuals=actuals or [],
        mrm_inventory=mrm_inventory,
        resolver=resolver, today_str=today_str,
        # today_str IS max(StatusDate) on this path, so it doubles as the
        # honest "actuals data through" value...
        actuals_data_through=today_str,
        # ...while the caveats get the wall-clock date so the staleness
        # caveat can actually fire when a build runs on old data.
        calendar_today_str=execution_clock.execution_date_iso(),
        goals_path=goals_path,
        og_engine=og_engine,
    )


# ============================================================================
# HTML GENERATION
# ============================================================================

def generate_html(dashboard_data: dict) -> str:
    """Generate self-contained HTML dashboard."""

    meta = dashboard_data["metadata"]
    ytd = dashboard_data["ytdSummary"]
    qtr = dashboard_data["quarter"]
    months = dashboard_data["months"]
    breakdowns = dashboard_data["breakdowns"]
    ytd_cph_bd = dashboard_data.get("ytdCphBreakdowns")
    trends = dashboard_data["trends"]
    qa_data = dashboard_data.get("qa")  # Phase 3 — None when QA inputs absent
    pulse_data = dashboard_data.get("pulse")  # Phase 4 — None when commitments absent
    ka_data = dashboard_data.get("keyAccounts")
    exec_data = dashboard_data.get("execSummary")  # Phase 5 — FIRST tab when present

    # Pre-build QA tab pieces (button / body / css / js). All empty when no QA.
    if qa_data:
        import qa_production
        current_month_label = breakdowns.get("currentMonthLabel", meta["currentMonth"])
        qa_tab_button_html = qa_production.QA_TAB_BUTTON
        qa_tab_body_html = (
            f'<div id="tab-qa-production" class="tab-content">'
            f'{qa_production.render_qa_tab_html(qa_data, current_month_label)}'
            f'</div>'
        )
        qa_css_block = qa_production.QA_CSS
        qa_js_block = qa_production.QA_EXPAND_JS
    else:
        qa_tab_button_html = ""
        qa_tab_body_html = ""
        qa_css_block = ""
        qa_js_block = ""

    # v1.4 Loop D (D-32) — Capacity Needed tab. Conditional like Pulse/KA;
    # renders right after the Executive Summary (gate 5.M: exec stays FIRST).
    # CAP-WP1 Track B: the governed Capacity Signal tab. Rendered from the
    # semantic projection only -- this block performs no capacity arithmetic.
    import capacity_render
    _cap_sig = dashboard_data.get("capacitySignal")
    # D-UX2-a: the Capacity Signal tab is retired and its governed sections
    # render INSIDE `tab-capacity-needed`. There is no second tab button and no
    # second tab body; `cap_sig_tab_button_html` stays defined and empty so the
    # document template keeps its existing slot.
    cap_sig_tab_button_html = ""
    cap_sig_tab_body_html = ""
    # UX-DEF-02: the stylesheet is taken BY REFERENCE from the module that owns
    # the markup, like every other module block. It used to be a hand-copied
    # duplicate maintained here, which made capacity_render.CAPACITY_CSS inert
    # — editing it changed nothing rendered, and the two copies could drift.
    cap_sig_css_block = capacity_render.CAPACITY_CSS if _cap_sig else ""

    cn_data = dashboard_data.get("capacityNeeded")
    if cn_data:
        import capacity_needed
        cn_tab_button_html = capacity_needed.CN_TAB_BUTTON
        # §4.1.2 — the decision card reuses `_levers()` output for the lane the
        # ranking put on top. Looked up by lane name; NOTHING is recomputed
        # here (§1.3). A lane the projection names but the operational table
        # does not carry simply yields no lever block.
        _levers_by_lane = {r["lane"]: r.get("lever", "")
                           for r in (cn_data.get("coding") or [])
                           + (cn_data.get("downstream") or [])}
        _top_scope = ""
        if _cap_sig:
            import capacity_semantics as _cs
            _ranked = _cs.rank_signals(
                [_cs.signal_from_dict(d)
                 for d in (_cap_sig.get("signals") or [])])
            _top_scope = _ranked[0].scope if _ranked else ""
        _lever_text = _levers_by_lane.get(_top_scope, "")
        if _lever_text == "—":
            _lever_text = ""
        _cap_lead, _cap_trail = capacity_render.render_capacity_sections(
            _cap_sig, dashboard_data.get("captureAudit"), _lever_text,
            # U-A2: the build stamp, so the Capacity strip can separate the
            # source horizon from the build. Same value the footer renders.
            meta.get("generatedAt") or "")
        # CAP-WP2 Stages 5-6. Placed AFTER the existing decision card and
        # BEFORE the operational lane tables: the calendar-year sections are
        # the year-end question, which follows the today question and precedes
        # the per-lane detail. `_cap_sig` is untouched — these render from
        # their own payload block and share no arithmetic with it.
        _cy_sections = capacity_render.render_calendar_year_sections(
            dashboard_data.get("calendarYear"))
        # §4 page order: decision card, supporting evidence, lanes, audit.
        cn_tab_body_html = (
            f'<div id="tab-capacity-needed" class="tab-content">'
            f'{_cap_lead}'
            f'{_cy_sections}'
            f'{capacity_needed.render_capacity_tab_html(cn_data)}'
            f'{_cap_trail}'
            f'</div>'
        )
        cn_css_block = (capacity_needed.CN_CSS
                        + capacity_render.CALENDAR_YEAR_CSS)
    else:
        cn_tab_button_html = ""
        cn_tab_body_html = ""
        cn_css_block = ""

    # QR-WP4 — Quality Radar tab. Conditional like Capacity/Pulse/KA: absent
    # entirely when the QA extract is missing, never an empty or zeroed shell.
    # The renderer performs NO metric logic (QR-AC-ENG-01); it formats the
    # semantic model built by quality_radar.build_page_model().
    qr_model = dashboard_data.get("qualityRadar")
    if qr_model:
        import quality_radar_page
        qr_tab_button_html = quality_radar_page.QR_TAB_BUTTON
        qr_tab_body_html = (
            f'<div id="tab-quality-radar" class="tab-content">'
            f'{quality_radar_page.render_quality_radar_html(qr_model)}'
            f'</div>'
        )
        qr_css_block = quality_radar_page.QR_CSS
    else:
        qr_tab_button_html = ""
        qr_tab_body_html = ""
        qr_css_block = ""

    # Phase 4 — Pulse + Key Accounts tabs. Both modules share CSS + JS;
    # the renderer is invoked once per tab. Phase 5.5 adds PULSE_FILTER_JS
    # alongside the existing expand JS so the per-tab filter inputs work.
    if pulse_data is not None or ka_data is not None:
        import client_pulse
        pulse_css_block = client_pulse.PULSE_CSS
        pulse_js_block = client_pulse.PULSE_EXPAND_JS + client_pulse.PULSE_FILTER_JS
    else:
        pulse_css_block = ""
        pulse_js_block = ""

    if pulse_data is not None:
        import client_pulse
        pulse_tab_button_html = client_pulse.PULSE_TAB_BUTTON
        pulse_tab_body_html = (
            f'<div id="tab-client-pulse" class="tab-content">'
            f'{client_pulse.render_pulse_tab_html(pulse_data)}'
            f'</div>'
        )
    else:
        pulse_tab_button_html = ""
        pulse_tab_body_html = ""

    if ka_data is not None:
        import key_accounts
        ka_tab_button_html = key_accounts.TAB_BUTTON
        ka_tab_body_html = (
            f'<div id="tab-key-accounts" class="tab-content">'
            f'{key_accounts.render_tab_html(ka_data)}'
            f'</div>'
        )
    else:
        ka_tab_button_html = ""
        ka_tab_body_html = ""

    # Phase 5 — Exec Summary lands FIRST in the tab order (scope §438 LOCKED).
    # When present, it becomes the active tab on load. Operational tabs
    # (Monthly Goals · Breakdowns · Trends · QA · Pulse · KA) follow.
    if exec_data is not None:
        import exec_summary as _es
        exec_tab_button_html = _es.EXEC_SUMMARY_TAB_BUTTON
        exec_tab_body_html = (
            f'<div id="tab-exec-summary" class="tab-content">'
            f'{_es.render_exec_summary_tab_html(exec_data)}'
            f'</div>'
        )
        exec_css_block = _es.EXEC_SUMMARY_CSS
    else:
        exec_tab_button_html = ""
        exec_tab_body_html = ""
        exec_css_block = ""

    # Phase 6 (c) — embed the lowercase-key → canonical-value blob on <body>.
    # JSON serialization with sort_keys for deterministic output; HTML-attribute
    # quote-escape via html.escape(quote=True). Empty-blob case writes
    # data-mapped-clients="{}" — JS handles that as "no mapped matches" and
    # falls through to the generic empty-state hint.
    import html as _html
    blob = dashboard_data.get("mappedClientsBlob") or {}
    body_attrs = (
        f' data-mapped-clients="{_html.escape(json.dumps(blob, sort_keys=True), quote=True)}"'
    )

    # Data-freshness banner — renders the orchestrator's DQ warning rows at
    # the top of the page. The same rows live in data_quality_warnings.csv;
    # this is presentation of an already-computed signal, nothing more.
    #
    # U-A1. Two DIFFERENT signals share `dqWarnings` and must not share a
    # sentence:
    #   * a FEED FRESHNESS probe — a named feed is older than its threshold;
    #   * a CONTENT defect — a row inside a workbook is malformed.
    # Counting them together was the defect: 215 commitment-CONTENT defects
    # (missing NPI/QA requirement, duplicate rule rows, non-positive volume)
    # were reported to a leader as "217 downstream / QA feeds are past the
    # freshness target", when exactly 2 freshness probes had fired.
    #
    # The second half of the defect was worse and is the reason this branches
    # at all: the reassurance ("this affects QA & Pipeline Health figures
    # only, not the production numbers below") was a STRING CONSTANT emitted
    # whenever any DQ row existed. A stale CODING feed would have left the
    # page asserting production was current. Freshness is now classified by
    # the feed the probe names, so the claim follows the evidence.
    _dqw = dashboard_data.get("dqWarnings") or []
    # A freshness probe is identified by its check name; every one the
    # orchestrator emits ends `_freshness`. A probe added later is therefore
    # counted as freshness by default rather than silently pooled into
    # content — the safe direction for a count a leader reads.
    _fresh = [w for w in _dqw
              if str(w.get("check", "")).lower().endswith("_freshness")]
    _content = [w for w in _dqw
                if not str(w.get("check", "")).lower().endswith("_freshness")]
    # Which feeds carry CODING PRODUCTION. Read from `paths` so no bare data
    # file name is retyped here (gate 6.5.D) and so a renamed feed cannot
    # quietly fall out of the coding class and restore the false reassurance.
    _coding_feeds = {paths.DAILY_ONSHORE_CSV.name, paths.DAILY_GAMMA_CSV.name}
    _coding_stale = [w for w in _fresh
                     if str(w.get("source_file", "")) in _coding_feeds]
    _other_stale = [w for w in _fresh
                    if str(w.get("source_file", "")) not in _coding_feeds]
    if _dqw:
        _dqw_rows = "".join(
            f'<div>• <strong>{_html.escape(str(w.get("source_file", "")))}</strong>'
            f' — {_html.escape(str(w.get("detail", "")))}</div>'
            for w in _fresh
        )
        _nc, _no = len(_coding_stale), len(_other_stale)
        if _nc:
            # Never assert production is current while a coding feed is
            # stale. The figures below are still correct AS OF the date they
            # carry; what is false is that the date is recent.
            _head = "Coding production feeds are past the freshness target."
            _body = (
                f'{_nc} coding production feed{"s" if _nc != 1 else ""} '
                f'past the freshness target — the production numbers below '
                f'end at {meta["dataThrough"]} and are not current.')
            if _no:
                _body += (
                    f' A further {_no} QA / inventory '
                    f'feed{"s" if _no != 1 else ""} '
                    f'{"are" if _no != 1 else "is"} also stale.')
        elif _no:
            # The previously-correct case, kept correct: coding production IS
            # current, and the stale feeds genuinely are downstream only.
            _head = (f'Coding production data is current through '
                     f'{meta["dataThrough"]}.')
            _body = (
                f'{_no} QA / inventory feed{"s" if _no != 1 else ""} '
                f'{"are" if _no != 1 else "is"} past the freshness target — '
                f'this affects QA &amp; Pipeline Health figures only, not the '
                f'production numbers below.')
        else:
            _head = (f'Coding production data is current through '
                     f'{meta["dataThrough"]}.')
            _body = "No feed is past its freshness target."
        # Content defects get their OWN heading and their own count. They are
        # source-derived, not clock-derived, and they say nothing about how
        # recent any feed is.
        _content_block = ""
        if _content:
            _content_rows = "".join(
                f'<div>• <strong>{_html.escape(str(w.get("source_file", "")))}'
                f'</strong> — {_html.escape(str(w.get("detail", "")))}</div>'
                for w in _content
            )
            _content_block = (
                f'<details class="freshness-details"><summary>Data-quality '
                f'notes ({len(_content)}) — source content, not feed '
                f'freshness</summary>{_content_rows}</details>')
        # No freshness probe fired -> no feed detail to open. An empty
        # expander invites a reader to look for evidence that is not there.
        _feed_block = (
            f'<details class="freshness-details"><summary>Feed details'
            f'</summary>{_dqw_rows}</details>' if _fresh else "")
        freshness_banner_html = (
            f'<div class="freshness-banner">'
            f'<strong>{_head}</strong> {_body}'
            f'{_feed_block}'
            f'{_content_block}'
            f'</div>'
        )
    else:
        freshness_banner_html = ""
    # D-36: compact OPERATOR-only maintenance summary (not an exec panel).
    goal_maint_html = goal_remediation.render_summary_panel(
        dashboard_data.get("goalRemediationSummary") or {})

    # Current month data
    current_month_data = None
    for m in months:
        if m["monthKey"] == meta["currentMonth"]:
            current_month_data = m
            break

    if not current_month_data:
        current_month_data = months[0] if months else None

    pace = current_month_data["pace"] if current_month_data else {}

    _bl_month_early = (current_month_data["label"].split()[0]
                       if current_month_data else "This month")
    # Pre-compute conditional KPI classes for projection card.
    # BG guard (D-33): with a blank/zero month goal the projection has no
    # denominator — the pct reads "—", the card stays neutral, and the
    # bottom line says so instead of printing "% of the 0 goal".
    # Round-3 finding 1: the KPI strip is goal-framed end to end, so its
    # state is resolved ONCE here and every card branches on it. Only the
    # month goal state governs the strip — the strip describes the month.
    _kpi_gs = pace.get("goalState")
    _kpi_sourced = goal_is_sourced(_kpi_gs)
    _kpi_goal_label = "Goal" if _kpi_sourced else "goal"
    _kpi_goal_sub = "charts target" if _kpi_sourced else GOAL_UNAVAILABLE_LABEL
    _kpi_pace_label = (f"Required to meet {_bl_month_early} goal" if _kpi_sourced
                       else "Daily pace requirement")
    _kpi_pace_sub = (
        f"charts/day · {pace.get('workingDaysRemaining', 0)} days left"
        if _kpi_sourced
        else f"{GOAL_UNAVAILABLE_LABEL} · {pace.get('workingDaysRemaining', 0)} days left")

    _proj_pct_frac = (pct_of_goal(pace.get("projected", 0), pace.get("goal", 0))
                      if _kpi_sourced else None)
    # Round-4 finding 1: the verdict is produced once, by the governed rule,
    # and every visual below is selected FROM it. Under UNSET_SOURCE the
    # verdict is UNAVAILABLE, so the card loses its accent bar, the value
    # keeps the neutral factual blue and the crowned accent goes grey — the
    # forecast still renders, it simply makes no claim about a goal.
    _proj_verdict = goal_relative_verdict(
        pace.get("projected", 0), pace.get("goal", 0), _kpi_gs)
    _proj_behind = _proj_verdict == GOAL_VERDICT_BEHIND
    proj_kpi_card_class = goal_verdict_class(
        _proj_verdict, meets="teal", behind="red")
    proj_kpi_val_class = goal_verdict_class(
        _proj_verdict, meets="green", behind="red")
    proj_kpi_pct = f"{_proj_pct_frac*100:.1f}%" if _proj_pct_frac is not None else "—"

    # Communication Sprint: crowned bottom-line takeaway — the single primary
    # message a first-time exec should read. Restates the existing month
    # projection (no new KPI, no new calculation) and is given visual primacy
    # so supporting metrics reinforce it rather than compete.
    _bl_month = current_month_data["label"].split()[0] if current_month_data else "This month"
    _bl_color = goal_verdict_color(_proj_verdict,
                                   meets="#15A796", behind="#FF612B")
    if _proj_pct_frac is not None:
        _bl_goal_phrase = (
            f'<strong style="color:{_bl_color};">{proj_kpi_pct} of the '
            f'{fmt(pace.get("goal", 0))} goal</strong>.'
        )
    else:
        _bl_goal_phrase = (
            f'<strong style="color:#7D7F81;">no monthly goal is set yet '
            f'(—)</strong>. Set it in Quarterly_Goals.csv.'
        )
    bottom_line_html = (
        f'<div class="bottom-line" style="border-left-color:{_bl_color};">'
        f'<span class="bottom-line-tag" style="color:{_bl_color};">Bottom line</span>'
        f'{_bl_month} is tracking to finish at <strong>{fmt(pace.get("projected", 0))}</strong> — '
        f'{_bl_goal_phrase}'
        f'</div>'
    ) if pace else ""

    # Phase 2 helpers (fmt, pct, fmt_cph_goal, fmt_var_abs, fmt_var_pct_td,
    # match_rate_badge, build_breakdown_rows, breakdown_panel) are now
    # module-level — see top of file. They are referenced directly by name
    # below; no local rebinding needed.

    # ---- Build month cards ----
    month_cards_html = ""
    for m in months:
        p = m["pace"]
        is_current = m["monthKey"] == meta["currentMonth"]
        is_future = m["monthKey"] > meta["currentMonth"]

        pct_fill = min(100, p["pctComplete"] * 100)
        pct_time_marker = min(100, p["pctTime"] * 100)

        # Daily entries table with enhanced columns
        daily_rows = ""
        if m["dailyEntries"]:
            for entry in m["dailyEntries"]:
                is_weekend = entry["dayOfWeek"] >= 5
                bg = "background:#FAF8F2;" if is_weekend else ""
                dt_display = entry["date"][5:]  # MM-DD
                # Color volume vs goal: green if actual >= expected, orange if below
                vol = entry["volume"]
                dg = entry.get("dailyGoal", 0)
                vol_color = "#15A796" if vol >= dg else "#FF612B" if dg > 0 and vol < dg * 0.85 else "#E4780C"
                vol_style = f"color:{vol_color};font-weight:600;" if dg > 0 else ""
                # FTE-derived cells (Phase 2). max(Unique_Coders) is a
                # lower-bound approximation — header carries "(approx.)".
                uc = entry.get("uniqueCoders", 0) or 0
                hpf = entry.get("avgHoursPerFte", 0) or 0
                cpf = entry.get("avgChartsPerFte", 0) or 0
                hpf_cell = f"{hpf:.2f}" if uc > 0 else "—"
                cpf_cell = f"{cpf:.1f}" if uc > 0 else "—"
                # CPH Goal cell (Phase 2 — locked UI treatment)
                goal_cell = fmt_cph_goal(
                    entry.get("cphGoal"),
                    entry.get("matchLevel"),
                    entry.get("matchDist"),
                )
                # Δ% cell — single column on daily table (Var folded into %)
                vp_html = fmt_var_pct_td(entry.get("cphVarPct"))
                daily_rows += f'''<tr style="{bg}">
                    <td class="dt-label">{entry["dayName"]}</td>
                    <td class="dt-label">{dt_display}</td>
                    <td class="dt-val" style="{vol_style}">{fmt(vol)}</td>
                    <td class="dt-val">{fmt(dg)}</td>
                    <td class="dt-val" style="color:#7D7F81;">{fmt(entry["cumulative"])}</td>
                    <td class="dt-val" style="color:#7D7F81;">{fmt(entry.get("cumulativeGoal", 0))}</td>
                    <td class="dt-val">{hpf_cell}</td>
                    <td class="dt-val">{cpf_cell}</td>
                    <td class="dt-val">{entry.get("dailyCPH", 0):.2f}</td>
                    <td class="dt-val">{goal_cell}</td>
                    {vp_html}
                    <td class="dt-val">{entry.get("avgPages", 0):.1f}</td>
                    <td class="dt-val" style="font-weight:600;">{entry.get("cphMTD", 0):.2f}</td>
                </tr>'''

        # Status badge
        status_bg = p["statusColor"]
        if is_future:
            status_text = "Upcoming"
            status_bg = "#7D7F81"
        else:
            status_text = p["statusLabel"]

        # Projection indicator. BG guard (D-33): no goal → neutral color and
        # a "—" pct (proj_pct stays None; renderers below format via pct()).
        _m_proj_frac = pct_of_goal(p["projected"], p["goal"])
        proj_color = ("#15A796" if p["projected"] >= p["goal"] else "#FF612B") \
            if _m_proj_frac is not None else "#7D7F81"
        proj_pct = (_m_proj_frac * 100) if _m_proj_frac is not None else None

        border_left = f"border-left: 4px solid {status_bg};" if is_current else ""

        month_cards_html += f'''
        <div class="month-card" style="{border_left}">
            <div class="month-hdr">
                <div>
                    <div class="month-title">{m["label"]}</div>
                    <div class="month-sub">Goal: {goal_display(p["goal"], p.get("goalState"), fmt)}{" charts" if goal_is_sourced(p.get("goalState")) else ""}</div>
                </div>
                <div style="display:flex;align-items:center;gap:12px;">
                    <div style="text-align:right;">
                        <div style="font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:22px;font-weight:700;color:#002677;">{pct(pct_of_goal(p["mtdActual"], p["goal"]))}</div>
                        <div style="font-size:10px;color:#7D7F81;">completed</div>
                    </div>
                    <span class="status-badge" style="background:{status_bg};">{status_text}</span>
                </div>
            </div>

            <!-- Progress bar -->
            <div style="padding:12px 20px;">
                <div style="position:relative;height:24px;border-radius:12px;">
                    <div style="position:absolute;inset:0;background:#D9F6FA;border-radius:12px;"></div>
                    <div style="position:absolute;left:0;top:0;bottom:0;width:{canonical_numeric.css_percent(pct_fill)}%;background:{status_bg};border-radius:12px;transition:width 0.5s;"></div>
                    <div style="position:absolute;top:-6px;bottom:-6px;left:{canonical_numeric.css_percent(pct_time_marker)}%;width:3px;background:#002677;border-radius:2px;">
                        <div style="position:absolute;top:-18px;left:50%;transform:translateX(-50%);font-size:9px;color:#002677;font-weight:700;white-space:nowrap;">Today {pct(p["pctTime"])}</div>
                    </div>
                    <div style="position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);font-size:10px;font-weight:600;color:#4B4D4F;background:rgba(255,255,255,0.85);padding:2px 10px;border-radius:10px;white-space:nowrap;">
                        {fmt(p["mtdActual"])} / {goal_display(p["goal"], p.get("goalState"), fmt)}
                    </div>
                </div>
            </div>

            <!-- Stats row -->
            <div class="month-stats">
                <div class="mstat">
                    <div class="mstat-label">MTD Actual</div>
                    <div class="mstat-value" style="color:#15A796;">{fmt(p["mtdActual"])}</div>
                </div>
                <div class="mstat">
                    <div class="mstat-label">Remaining</div>
                    <div class="mstat-value" style="color:#E4780C;">{fmt(p["remaining"])}</div>
                </div>
                <div class="mstat">
                    <div class="mstat-label">Daily Pace Needed</div>
                    <div class="mstat-value" style="color:#FF612B;">{fmt(p["dailyRequired"])}</div>
                </div>
                <div class="mstat">
                    <div class="mstat-label">Current Daily Rate</div>
                    <div class="mstat-value" style="color:#002677;">{fmt(p["dailyRate"])}</div>
                </div>
                <div class="mstat">
                    <div class="mstat-label">Projected Total</div>
                    <div class="mstat-value" style="color:{proj_color};">{fmt(p["projected"])}</div>
                    <div style="font-size:9px;color:#7D7F81;">{f"{proj_pct:.1f}% of goal" if proj_pct is not None else "— (no goal set)"}</div>
                </div>
                <div class="mstat">
                    <div class="mstat-label">Working Days</div>
                    <div class="mstat-value" style="color:#002677;">{p["workingDaysElapsed"]} / {p["workingDaysTotal"]}</div>
                    <div style="font-size:9px;color:#7D7F81;">{p["workingDaysRemaining"]} remaining</div>
                </div>
            </div>

            <!-- Daily entries -->
            DAILY_ENTRIES_PLACEHOLDER
        </div>'''

        # Replace placeholder with actual daily entries
        if daily_rows:
            daily_section = f'''
            <div class="daily-scroll">
                <div style="font-size:11px;font-weight:700;color:#002677;margin-bottom:8px;">Daily Production</div>
                <table class="dt-table">
                    <thead><tr>
                        <th>Day</th><th>Date</th><th>Actual</th><th>Expected</th><th>Cum. Actual</th><th>Cum. Expected</th><th title="max(Unique_Coders) is a lower-bound — same coder appears in multiple buckets per day. Upstream query needs distinct daily coder count.">Avg H/FTE (approx.)</th><th title="max(Unique_Coders) is a lower-bound — same coder appears in multiple buckets per day.">Avg C/FTE (approx.)</th><th>CPH</th><th>CPH Goal</th><th>Δ%</th><th>Avg Pg</th><th>CPH MTD</th>
                    </tr></thead>
                    <tbody>{daily_rows}</tbody>
                </table>
            </div>'''
        else:
            daily_section = ""
        month_cards_html = month_cards_html.replace("DAILY_ENTRIES_PLACEHOLDER", daily_section, 1)

    # ---- Build breakdown panels (uses module-level breakdown_panel) ----
    breakdown_html = ""
    breakdown_html += breakdown_panel(f"Coding Type — {breakdowns['currentMonthLabel']}", breakdowns["codingType"], "coding-type")
    breakdown_html += breakdown_panel(f"Segment — {breakdowns['currentMonthLabel']}", breakdowns["segment"], "segment")
    breakdown_html += breakdown_panel(f"Source — {breakdowns['currentMonthLabel']}", breakdowns["source"], "source")
    breakdown_html += breakdown_panel(f"UHC vs Non-UHC — {breakdowns['currentMonthLabel']}", breakdowns["uhc"], "uhc")
    breakdown_html += breakdown_panel(f"Review Case — {breakdowns['currentMonthLabel']}", breakdowns["reviewCase"], "review-case")
    # Phase 2: Top-5 by Group (with "Other" reconciliation row)
    top5 = breakdowns.get("top5Group") or {}
    rest_count = top5.get("rest_count", 0)
    top5_title = f"Top 5 by Group — {breakdowns['currentMonthLabel']}"
    if rest_count:
        top5_title += f" · {rest_count} group{'s' if rest_count != 1 else ''} rolled into Other"
    breakdown_html += breakdown_panel(top5_title, top5, "top5-group", with_client_count=True)

    # ---- Build Quarter Card HTML ----
    qtr_pct_fill = min(100, qtr["pctComplete"] * 100)
    qtr_time_marker = min(100, qtr["pctTime"] * 100)
    # Round-4 finding 1: this compared the projection against the transported
    # quarter goal with no state check at all, so an unsourced quarter (goal
    # transported as 0) painted the projection success green. The quarter's
    # own goalState now governs the encoding.
    qtr_proj_color = goal_verdict_color(
        goal_relative_verdict(qtr["projected"], qtr["goal"],
                              qtr.get("goalState")),
        meets="#15A796", behind="#FF612B")
    # BG guard (D-33): no quarter goal → '—', never % of 0.
    _q_proj_frac = pct_of_goal(qtr["projected"], qtr["goal"])
    qtr_proj_pct_val = f"{_q_proj_frac*100:.1f}% of goal" if _q_proj_frac is not None else "— (no goal set)"

    # Month mini-bars inside the quarter card
    qtr_month_bars = ""
    for ms in qtr["monthSummary"]:
        # Round-3 finding 1: `pct` is goal-derived. With an unsourced month it
        # is a zero produced from a goal that was never set, and it rendered as
        # a "0%" overlay with a zero goal beneath it. Per month, the overlay is
        # either a real attainment bar or the governed unavailable token — the
        # bar is not drawn at 0 width.
        _ms_sourced = goal_is_sourced(ms.get("goalState"))
        m_pct_fill = min(100, ms["pct"] * 100) if _ms_sourced else 0
        m_pct_text = f"{m_pct_fill:.0f}%" if _ms_sourced else GOAL_UNAVAILABLE_DISPLAY
        m_goal_text = goal_display(ms["goal"], ms.get("goalState"), fmt)
        m_bar_color = ("#15A796" if ms["pct"] >= 1.0
                       else qtr["statusColor"] if ms["isCurrent"] else "#1E82CB")
        if not _ms_sourced:
            m_bar_color = GOAL_UNAVAILABLE_COLOR
        m_label_short = ms["label"].split()[0][:3]  # "Apr", "May", "Jun"
        m_status_dot = ""
        if ms["isCurrent"]:
            m_status_dot = '<span style="display:inline-block;width:6px;height:6px;border-radius:50%;background:#002677;margin-left:4px;"></span>'
        qtr_month_bars += f'''
            <div style="flex:1;">
                <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;">
                    <span style="font-size:10px;font-weight:700;color:#002677;">{m_label_short}{m_status_dot}</span>
                    <span style="font-size:10px;color:#7D7F81;">{m_pct_text}</span>
                </div>
                <div style="background:#D9F6FA;border-radius:4px;height:10px;position:relative;">
                    <div style="background:{m_bar_color};border-radius:4px;height:10px;width:{canonical_numeric.css_percent(m_pct_fill)}%;"></div>
                </div>
                <div style="display:flex;justify-content:space-between;margin-top:3px;">
                    <span style="font-size:9px;color:#7D7F81;">{fmt(ms["actual"])}</span>
                    <span style="font-size:9px;color:#7D7F81;">{m_goal_text}</span>
                </div>
            </div>'''

    quarter_card_html = f'''
    <div style="background:#FFFFFF;border:1px solid #D9F6FA;border-radius:12px;padding:20px 24px;margin-bottom:20px;box-shadow:0 2px 8px rgba(0,0,0,0.04);border-left:4px solid {qtr["statusColor"]};">
        <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-start;gap:12px;margin-bottom:16px;">
            <div>
                <div style="font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:0.8px;color:#7D7F81;margin-bottom:4px;">Quarter Overview</div>
                <div style="font-size:20px;font-weight:700;color:#002677;">{qtr["label"]} Performance</div>
                <div style="font-size:12px;color:#7D7F81;margin-top:2px;">Goal: {goal_display(qtr["goal"], qtr["goalState"], fmt)}{" charts" if goal_is_sourced(qtr["goalState"]) else ""} &nbsp;·&nbsp; {qtr["workingDaysElapsed"]}/{qtr["workingDaysTotal"]} working days</div>
            </div>
            <div style="display:flex;flex-wrap:wrap;align-items:center;gap:16px;">
                <div style="text-align:center;">
                    <div style="font-size:9px;font-weight:600;text-transform:uppercase;color:#7D7F81;">QTD Actual</div>
                    <div style="font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:22px;font-weight:700;color:#15A796;">{fmt(qtr["actual"])}</div>
                </div>
                <div style="text-align:center;">
                    <div style="font-size:9px;font-weight:600;text-transform:uppercase;color:#7D7F81;">Projected</div>
                    <div style="font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:22px;font-weight:700;color:{qtr_proj_color};">{fmt(qtr["projected"])}</div>
                    <div style="font-size:9px;color:#7D7F81;">{qtr_proj_pct_val}</div>
                </div>
                <div style="text-align:center;">
                    <div style="font-size:9px;font-weight:600;text-transform:uppercase;color:#7D7F81;">QTR CPH</div>
                    <div style="font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:22px;font-weight:700;color:#002677;">{qtr["cph"]}</div>
                </div>
                <span class="goal-verdict" style="padding:5px 16px;border-radius:20px;color:white;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.5px;background:{qtr["statusColor"]};">{qtr["statusLabel"]}</span>
            </div>
        </div>

        <!-- Quarter progress bar -->
        <div style="position:relative;height:20px;border-radius:10px;margin-bottom:16px;">
            <div style="position:absolute;inset:0;background:#D9F6FA;border-radius:10px;"></div>
            <div style="position:absolute;left:0;top:0;bottom:0;width:{canonical_numeric.css_percent(qtr_pct_fill)}%;background:{qtr["statusColor"]};border-radius:10px;transition:width 0.5s;"></div>
            <div style="position:absolute;top:-5px;bottom:-5px;left:{canonical_numeric.css_percent(qtr_time_marker)}%;width:3px;background:#002677;border-radius:2px;">
                <div style="position:absolute;top:-16px;left:50%;transform:translateX(-50%);font-size:8px;color:#002677;font-weight:700;white-space:nowrap;">Today</div>
            </div>
            <div style="position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);font-size:9px;font-weight:600;color:#4B4D4F;background:rgba(255,255,255,0.85);padding:1px 10px;border-radius:8px;white-space:nowrap;">
                {fmt(qtr["actual"])} / {goal_display(qtr["goal"], qtr["goalState"], fmt)}
            </div>
        </div>

        <!-- Monthly mini-progress bars -->
        <div style="display:flex;gap:16px;">
            {qtr_month_bars}
        </div>

        <!-- Quarter stats row -->
        <div style="display:flex;gap:0;margin-top:14px;border-top:1px solid #D9F6FA;padding-top:12px;">
            <div style="flex:1;text-align:center;border-right:1px solid #D9F6FA;">
                <div style="font-size:9px;font-weight:600;text-transform:uppercase;color:#7D7F81;">Remaining</div>
                <div style="font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:14px;font-weight:700;color:#E4780C;">{fmt(qtr["remaining"])}</div>
            </div>
            <div style="flex:1;text-align:center;border-right:1px solid #D9F6FA;">
                <div style="font-size:9px;font-weight:600;text-transform:uppercase;color:#7D7F81;">Daily Rate</div>
                <div style="font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:14px;font-weight:700;color:#002677;">{fmt(qtr["dailyRate"])}</div>
            </div>
            <div style="flex:1;text-align:center;">
                <div style="font-size:9px;font-weight:600;text-transform:uppercase;color:#7D7F81;">Days Left</div>
                <div style="font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:14px;font-weight:700;color:#002677;">{qtr["workingDaysRemaining"]}</div>
            </div>
        </div>
    </div>'''

    # ---- Phase 5 active-tab toggle ----
    # When Exec Summary is present, IT is the active tab on load. Monthly
    # Goals drops to inactive. When Exec Summary is None, Monthly stays
    # active (Phase 1-4 default). The Phase 5 specification locks the FIRST-tab
    # placement (scope §438).
    if exec_data is not None:
        exec_tab_button_active_html = (
            '<button class="tab-btn active" onclick="showTab(\'exec-summary\')"'
            ' data-tab="exec-summary">'
            'Executive Summary</button>'
        )
        # Wrap the body in tab-content active-class
        exec_tab_body_active_html = exec_tab_body_html.replace(
            'class="tab-content"', 'class="tab-content active"', 1
        )
        monthly_active_attr = ""
        monthly_content_active_attr = ""
    else:
        exec_tab_button_active_html = ""
        exec_tab_body_active_html = ""
        monthly_active_attr = " active"
        monthly_content_active_attr = " active"

    # ---- Assemble full HTML ----
    html = f'''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Onshore Operations — Monthly Goal Tracker</title>
    <style>
        /* Self-contained by design: no external font fetch. The previous
           Google-Fonts @import silently degraded offline / behind proxies
           and render-blocked online; the system mono stack below keeps the
           tabular-numeral intent with zero network dependency. */

        * {{ box-sizing: border-box; margin: 0; padding: 0; }}

        :root {{
            --bg-primary: #FAF8F2;
            --bg-card: #FFFFFF;
            --bg-tertiary: #F5F3ED;
            --border: #D9F6FA;
            --text-primary: #002677;
            --text-body: #4B4D4F;
            /* was #7D7F81 — 3.78:1 on --bg-primary at 9-13px (WCAG AA fail);
               #5F6163 clears 4.5:1 with no layout impact */
            --text-muted: #5F6163;
            --green: #15A796;
            --orange: #E4780C;
            --red: #FF612B;
            --blue: #1E82CB;
            --uhc-blue: #002677;
        }}

        body {{
            font-family: 'Segoe UI', 'Helvetica Neue', Arial, sans-serif;
            background: var(--bg-primary);
            color: var(--text-body);
            padding: 24px 28px;
            line-height: 1.5;
        }}

        .container {{ max-width: 1400px; margin: 0 auto; }}

        /* Header */
        .header {{
            display: flex; justify-content: space-between; align-items: flex-start;
            margin-bottom: 20px; padding-bottom: 18px;
            border-bottom: 2px solid var(--border);
        }}
        .brand {{ color: var(--red); font-size: 20px; font-weight: 800; margin-bottom: 5px; }}
        .h-title {{ font-size: 24px; font-weight: 700; color: var(--uhc-blue); }}
        .h-sub {{ font-size: 13px; color: var(--text-muted); margin-top: 3px; }}

        /* KPI Strip */
        .kpi-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 20px; }}
        .kpi-card {{
            background: var(--bg-card); border: 1px solid var(--border);
            border-radius: 12px; padding: 16px 18px;
            box-shadow: 0 2px 6px rgba(0,0,0,0.04); position: relative; overflow: hidden;
        }}
        .kpi-card::before {{ content: ''; position: absolute; top: 0; left: 0; right: 0; height: 3px; border-radius: 12px 12px 0 0; }}
        .kpi-card.blue::before {{ background: var(--uhc-blue); }}
        .kpi-card.teal::before {{ background: var(--green); }}
        .kpi-card.orange::before {{ background: var(--orange); }}
        .kpi-card.red::before {{ background: var(--red); }}
        .kpi-step {{ font-size: 10px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.8px; color: var(--text-muted); margin-bottom: 4px; }}
        .kpi-label {{ font-size: 12px; color: var(--text-body); margin-bottom: 6px; }}
        .kpi-value {{ font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; font-size: 26px; font-weight: 700; color: var(--uhc-blue); }}
        .kpi-value.green {{ color: var(--green); }}
        .kpi-value.orange {{ color: var(--orange); }}
        .kpi-value.red {{ color: var(--red); }}
        .kpi-pct {{ font-size: 11px; color: var(--text-muted); margin-top: 3px; }}
        .kpi-pct.green {{ color: var(--green); }}
        .kpi-pct.red {{ color: var(--red); }}
        /* UX-DEF-02: the capacity rules were a hand-copied duplicate here.
           They now come by reference from capacity_render.CAPACITY_CSS,
           injected as {{cap_sig_css_block}} with the other module stylesheets. */

        /* Month Cards */
        .month-card {{
            background: var(--bg-card); border: 1px solid var(--border);
            border-radius: 12px; overflow: hidden;
            box-shadow: 0 2px 6px rgba(0,0,0,0.04);
            margin-bottom: 16px;
        }}
        .month-hdr {{
            padding: 16px 20px; display: flex; justify-content: space-between; align-items: center;
            background: var(--bg-primary); border-bottom: 1px solid var(--border);
        }}
        .month-title {{ font-size: 18px; font-weight: 700; color: var(--uhc-blue); }}
        .month-sub {{ font-size: 12px; color: var(--text-muted); margin-top: 2px; }}
        .status-badge {{
            padding: 4px 14px; border-radius: 20px; color: white;
            font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px;
        }}
        .month-stats {{
            display: grid; grid-template-columns: repeat(6, 1fr); gap: 0;
            border-top: 1px solid var(--border); border-bottom: 1px solid var(--border);
        }}
        .mstat {{
            padding: 12px 16px; text-align: center;
            border-right: 1px solid var(--border);
        }}
        .mstat:last-child {{ border-right: none; }}
        .mstat-label {{ font-size: 10px; color: var(--text-muted); font-weight: 600; text-transform: uppercase; letter-spacing: 0.3px; margin-bottom: 4px; }}
        .mstat-value {{ font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; font-size: 16px; font-weight: 700; }}

        /* Daily scroll table */
        .daily-scroll {{
            padding: 12px 20px; max-height: 260px; overflow-y: auto;
        }}
        .dt-table {{ width: 100%; border-collapse: collapse; font-size: 11px; table-layout: auto; }}
        .dt-table thead th {{
            background: var(--bg-tertiary); color: var(--text-primary);
            font-size: 9px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.4px;
            padding: 6px 8px; text-align: right; border-bottom: 2px solid var(--border);
            position: sticky; top: 0; white-space: nowrap;
        }}
        .dt-table thead th:first-child, .dt-table thead th:nth-child(2) {{ text-align: left; min-width: 40px; }}
        .dt-table tbody tr {{ border-bottom: 1px solid #F0F2F5; }}
        .dt-table tbody tr:hover {{ background: #F8FFFE; }}
        .dt-label {{ padding: 5px 8px; font-weight: 600; font-size: 11px; color: var(--text-primary); text-align: left; }}
        .dt-val {{ padding: 5px 8px; text-align: right; font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; font-size: 11px; white-space: nowrap; }}

        /* Goal-integrity contract — fallback/unresolved UI treatment on
           CPH-Goal cells. Unresolved is a target-coverage condition, not
           poor performance: muted/neutral, never red. */
        .fb-partial {{
            text-decoration: underline dotted;
            text-decoration-color: var(--orange);
            text-underline-offset: 2px; cursor: help;
        }}
        .fb-unresolved {{
            color: var(--text-muted); cursor: help;
        }}

        /* Goal-coverage badge (3-bucket: Direct / Fallback / Unresolved) */
        .match-rate-badge {{
            display: inline-flex; gap: 6px; align-items: center;
            font-size: 9px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.4px;
            padding: 3px 10px; border-radius: 12px;
            background: var(--bg-card); border: 1px solid var(--border);
            cursor: help;
        }}
        .mr-direct {{ color: var(--green); }}
        .mr-fallback {{ color: var(--orange); }}
        .mr-unresolved {{ color: var(--text-muted); }}
        .mr-sep {{ color: var(--text-muted); font-weight: 400; }}

        /* Breakdowns grid — Phase 2: 1-col full-width per Ask 4f */
        .bd-grid {{ display: grid; grid-template-columns: 1fr; gap: 16px; margin-bottom: 20px; }}
        .breakdown-card {{
            background: var(--bg-card); border: 1px solid var(--border);
            border-radius: 12px; overflow: hidden;
            box-shadow: 0 2px 6px rgba(0,0,0,0.04);
        }}
        .bd-hdr {{
            padding: 12px 16px; font-size: 13px; font-weight: 700; color: var(--uhc-blue);
            background: var(--bg-primary); border-bottom: 1px solid var(--border);
            display: flex; justify-content: space-between; align-items: center; gap: 12px;
        }}
        .bd-table {{ width: 100%; border-collapse: collapse; }}
        .bd-table thead th {{
            background: var(--bg-tertiary); font-size: 9px; font-weight: 700; text-transform: uppercase;
            letter-spacing: 0.4px; padding: 7px 12px; color: var(--text-primary);
            border-bottom: 2px solid var(--border); white-space: nowrap;
        }}
        .bd-table tbody td {{ padding: 7px 12px; border-bottom: 1px solid #F0F2F5; }}
        .bd-table tbody tr:hover {{ background: #F8FFFE; }}

        /* Key Trends tab — YTD CPH breakdown accordions */
        .ytd-cph-wrap {{ margin-top: 4px; }}
        .ytd-cph-intro {{ font-size: 11px; color: var(--text-muted); margin-bottom: 14px; line-height: 1.55; }}
        .ytd-cph-details {{
            background: var(--bg-card); border: 1px solid var(--border);
            border-radius: 10px; overflow: hidden; margin-bottom: 10px;
        }}
        .ytd-cph-details > summary {{
            padding: 11px 16px; font-size: 13px; font-weight: 700; color: var(--uhc-blue);
            background: var(--bg-primary); cursor: pointer; list-style: none;
            display: flex; justify-content: space-between; align-items: center; user-select: none;
        }}
        .ytd-cph-details > summary:hover {{ background: var(--bg-tertiary); }}
        .ytd-cph-details > summary::-webkit-details-marker {{ display: none; }}
        .ytd-cph-details > summary::after {{
            content: '+'; font-size: 16px; font-weight: 700; color: var(--text-muted); line-height: 1;
        }}
        .ytd-cph-details[open] > summary {{ border-bottom: 1px solid var(--border); }}
        .ytd-cph-details[open] > summary::after {{ content: '−'; }}

        /* Charts area */
        .chart-section {{
            background: var(--bg-card); border: 1px solid var(--border);
            border-radius: 12px; padding: 20px; margin-bottom: 16px;
            box-shadow: 0 2px 6px rgba(0,0,0,0.04);
        }}
        .chart-title {{
            font-size: 14px; font-weight: 700; color: var(--uhc-blue); margin-bottom: 16px;
        }}

        /* SVG Charts */
        .chart-container {{ width: 100%; overflow-x: auto; }}

        /* Footer */
        .footer {{
            margin-top: 20px; padding: 12px 20px; background: var(--bg-card);
            border-radius: 8px; border: 1px solid var(--border);
            font-size: 11px; color: var(--text-muted); text-align: center;
        }}

        /* Insights */
        .insight {{
            font-size: 11px; padding: 8px 12px; border-radius: 6px;
            display: flex; gap: 8px; align-items: flex-start; line-height: 1.55; margin-bottom: 8px;
        }}
        .insight.warn {{ background: #FFF8EC; color: #7A4A00; border-left: 3px solid var(--orange); }}
        .insight.good {{ background: #E6F7F5; color: #0E7A6E; border-left: 3px solid var(--green); }}
        .insight.info {{ background: #E8F3FB; color: #1558A0; border-left: 3px solid var(--blue); }}

        /* Tabs */
        /* U-4 (Checkpoint C): nine tab buttons wrap at any width instead of
           forcing the document sideways at 800px and below. */
        .tab-bar {{ display: flex; flex-wrap: wrap; gap: 0; margin-bottom: 20px; border-bottom: 2px solid var(--border); }}
        .tab-btn {{
            padding: 10px 20px; border: none; background: none; cursor: pointer;
            font-size: 13px; font-weight: 600; color: var(--text-muted);
            border-bottom: 3px solid transparent; margin-bottom: -2px;
            font-family: inherit; transition: all 0.2s;
        }}
        .tab-btn.active {{ color: var(--uhc-blue); border-bottom-color: var(--uhc-blue); }}
        .tab-btn:hover {{ color: var(--uhc-blue); }}
        /* U-6: a keyboard user can see which tab has focus. */
        .tab-btn:focus-visible {{ outline: 2px solid var(--uhc-blue); outline-offset: -2px; }}
        .tab-content {{ display: none; }}
        .tab-content.active {{ display: block; }}

        @media print {{
            body {{ padding: 12px; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
            .tab-content {{ display: block !important; page-break-inside: avoid; }}
            .daily-scroll {{ max-height: none; }}
            /* navigation chrome has no meaning on paper — but the freshness
               banner is CONTENT (printed numbers carry the same staleness
               the screen does) so it prints, restyled for paper. */
            .tab-bar, .pulse-filter-bar {{ display: none !important; }}
            .freshness-banner {{ background: none; border: 1.5px solid #7A3D00; }}
        }}

        /* Mobile survival kit — the file is opened from email/OneDrive on
           whatever device a leader has. Desktop layout untouched.
           .dt-table is excluded from the display:block scroll treatment so
           its position:sticky thead keeps working inside .daily-scroll;
           the wrapper gets overflow-x instead. */
        @media (max-width: 768px) {{
            body {{ padding: 12px; }}
            .tab-bar {{ flex-wrap: wrap; }}
            .tab-btn {{ padding: 8px 12px; font-size: 12px; }}
            /* U-1/U-3/U-5: tables that already sit in their own scroll
               region (and rely on position:sticky cells inside it) keep
               display:table; the wrapper scrolls instead. */
            table:not(.dt-table):not(.mix-table):not(.pulse-nested-table):not(.og-table):not(.exec-mix-table) {{ display: block; overflow-x: auto; }}
            .daily-scroll {{ overflow-x: auto; }}
            /* UX defect (b): the 4-up KPI strip had no narrow-viewport
               override, so at 375px each track collapsed to ~79px and every
               .kpi-value was clipped mid-number by .kpi-card's overflow:hidden
               ("1,330,876" rendered as "1,33"). A clipped figure is an
               incorrect figure, so the strip drops to 2-up and the value type
               scales down to fit. Presentation only — no value changes. */
            .kpi-grid {{ grid-template-columns: repeat(2, 1fr); gap: 10px; }}
            .kpi-card {{ padding: 14px; }}
            .kpi-value {{ font-size: 20px; }}
        }}

        /* Data-freshness banner (rendered only when the orchestrator's
           data-quality probes fired) */
        .freshness-banner {{
            background: #FFF4E8; border: 1px solid var(--orange);
            border-left: 4px solid var(--orange); border-radius: 6px;
            padding: 10px 14px; margin-bottom: 16px; font-size: 12px;
        }}
        .freshness-banner strong {{ color: #7A3D00; }}
        .freshness-banner div {{ margin-top: 2px; }}
        /* Communication Sprint — collapsible per-feed detail (out of the exec face) */
        .freshness-details {{ margin-top: 6px; }}
        .freshness-details > summary {{
            cursor: pointer; font-size: 11px; font-weight: 600; color: #7A3D00;
            list-style: none;
        }}
        .freshness-details > summary::-webkit-details-marker {{ display: none; }}
        .freshness-details > summary::before {{ content: "▸ "; }}
        .freshness-details[open] > summary::before {{ content: "▾ "; }}
        /* Communication Sprint — crowned bottom-line takeaway */
        .bottom-line {{
            background: #FFFFFF; border: 1px solid #E6E6E6;
            border-left: 5px solid #FF612B; border-radius: 10px;
            padding: 14px 20px; margin-bottom: 20px; font-size: 16px;
            font-weight: 600; color: #2B2D2F; line-height: 1.5;
            box-shadow: 0 2px 8px rgba(0,0,0,0.05);
        }}
        .bottom-line-tag {{
            display: inline-block; font-size: 10px; font-weight: 700;
            text-transform: uppercase; letter-spacing: 0.7px; margin-right: 10px;
        }}
{qa_css_block}
{pulse_css_block}
{exec_css_block}
{cn_css_block}
{cap_sig_css_block}
{qr_css_block}
{HIST_CSS}
{goal_remediation.REMEDIATION_CSS}
    </style>
</head>
<body{body_attrs}>
<div class="container">
    {freshness_banner_html}
    <!-- HEADER -->
    <div class="header">
        <div>
            <div class="brand">Optum</div>
            <div class="h-title">Onshore Operations — Monthly Goal Tracker</div>
            <div class="h-sub">Chart Production &nbsp;|&nbsp; Daily Trend Analysis &nbsp;|&nbsp; Data through {meta["dataThrough"]}</div>
        </div>
        <div style="text-align:right;">
            <div style="font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:0.6px;color:var(--text-muted);margin-bottom:4px;">YTD Production</div>
            <div style="font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:28px;font-weight:700;color:var(--uhc-blue);">{fmt(ytd["totalCharts"])}</div>
            <div style="font-size:11px;color:var(--text-muted);">Avg CPH: {ytd["avgCPH"]}</div>
        </div>
    </div>

    <!-- BOTTOM LINE (Communication Sprint — crowned primary takeaway) -->
    {bottom_line_html}

    <!-- QUARTER CARD -->
    {quarter_card_html}

    <!-- KPI STRIP -->
    <div class="kpi-grid">
        <div class="kpi-card blue">
            <div class="kpi-step">Current Month</div>
            <div class="kpi-label">{current_month_data["label"]} {_kpi_goal_label}</div>
            <div class="kpi-value">{goal_value_html(pace.get("goal", 0), _kpi_gs, fmt)}</div>
            <div class="kpi-pct">{_kpi_goal_sub}</div>
        </div>
        <div class="kpi-card teal">
            <div class="kpi-step">MTD Actual</div>
            <div class="kpi-label">Charts Completed</div>
            <div class="kpi-value green">{fmt(pace.get("mtdActual", 0))}</div>
            <div class="kpi-pct {goal_neutral_class("green", _kpi_gs)}">{goal_attainment_html(pace.get("mtdActual", 0), pace.get("goal", 0), _kpi_gs)}</div>
        </div>
        <div class="kpi-card {goal_neutral_class("orange", _kpi_gs)}">
            <div class="kpi-step">Daily Pace</div>
            <div class="kpi-label">{_kpi_pace_label}</div>
            <div class="kpi-value {goal_neutral_class("orange", _kpi_gs)}">{goal_value_html(pace.get("dailyRequired", 0), _kpi_gs, fmt)}</div>
            <div class="kpi-pct">{_kpi_pace_sub}</div>
        </div>
        <div class="kpi-card {proj_kpi_card_class}">
            <div class="kpi-step">Projection</div>
            <div class="kpi-label">Month-End Forecast</div>
            <div class="kpi-value {proj_kpi_val_class}">{fmt(pace.get("projected", 0))}</div>
            <div class="kpi-pct {proj_kpi_val_class}">{goal_metric_html(proj_kpi_pct, "of goal", _kpi_gs)}</div>
        </div>
    </div>

    <!-- INSIGHTS -->
    <div style="margin-bottom:20px;">
        {_generate_insights(pace, current_month_data)}
    </div>

    <!-- OPERATOR MAINTENANCE (D-36)
         UX defect (a): this panel used to render ABOVE the masthead, making an
         operator queue the page-leading element and the first thing a leader
         read. Moved below the executive strip; content is byte-identical and
         still authored by goal_remediation.render_summary_panel. Position
         change only. -->
    {goal_maint_html}

    <!-- TABS -->
    <div class="tab-bar">
        {exec_tab_button_active_html}
        {cn_tab_button_html}
        {cap_sig_tab_button_html}
        <button class="tab-btn{monthly_active_attr}" onclick="showTab('monthly')" data-tab="monthly">Monthly Goals</button>
        <button class="tab-btn" onclick="showTab('breakdowns')" data-tab="breakdowns">CPH - Current Month</button>
        <button class="tab-btn" onclick="showTab('historical')" data-tab="historical">Historical / Key Trends</button>
        {qa_tab_button_html}
        {pulse_tab_button_html}
        {ka_tab_button_html}
        {qr_tab_button_html}
    </div>

    <!-- TAB: Executive Summary (Phase 5 — FIRST tab when execSummary present) -->
    {exec_tab_body_active_html}

    <!-- TAB: Capacity Needed (v1.4 Loop D — empty when commitments absent) -->
    {cn_tab_body_html}
    {cap_sig_tab_body_html}

    <!-- TAB: Quality Radar (QR-WP4 — absent when QA extract missing) -->
    {qr_tab_body_html}

    <!-- TAB: Monthly Goals -->
    <div id="tab-monthly" class="tab-content{monthly_content_active_attr}">
        {month_cards_html}
    </div>

    <!-- TAB: Breakdowns -->
    <div id="tab-breakdowns" class="tab-content">
        <div class="bd-grid">
            {breakdown_html}
        </div>
    </div>

    <!-- TAB: Historical / Key Trends (D-94, porting D-78.a): the v1.4
         Loop E Historical/YTD body followed by the former Key Trends
         content — observed-weekday trend tiles (D-80 basis), the Daily
         Volume chart, and the six YTD CPH breakdown accordions. The div
         keeps the `historical` id so deep links stay stable; `#trends`
         redirects via _TAB_ALIASES. Presentation and hierarchy only — no
         formula, baseline or methodology change. -->
    <div id="tab-historical" class="tab-content">
        {_generate_historical_tab(
            dashboard_data.get("historical"),
            run_date=(meta.get("generatedAt") or "")[:10],
        )}
        {_generate_trend_charts(trends)}
        {_generate_ytd_cph_breakdowns(ytd_cph_bd)}
    </div>

    <!-- TAB: QA Production (Phase 3 — empty when QA inputs absent) -->
    {qa_tab_body_html}

    <!-- TAB: Client Pulse (Phase 4 — empty when commitments absent) -->
    {pulse_tab_body_html}

    <!-- TAB: Key Accounts (Phase 4 — empty when commitments absent) -->
    {ka_tab_body_html}

    <!-- FOOTER -->
    <div class="footer">
        Generated {meta["generatedAt"]} &nbsp;·&nbsp; Onshore Operations Monthly Goal Tracker v{meta["version"]} &nbsp;·&nbsp; Data through {meta["dataThrough"]}
    </div>

</div>

<script>
function showTab(tabName) {{
    // Looks the target up by id + data-tab instead of relying on the
    // implicit window.event — callable from tab buttons, insight links,
    // and the hash-restore hook alike. Unknown names are a no-op.
    var body = document.getElementById('tab-' + tabName);
    if (!body) return;
    document.querySelectorAll('.tab-content').forEach(el => el.classList.remove('active'));
    document.querySelectorAll('.tab-btn').forEach(el => el.classList.remove('active'));
    body.classList.add('active');
    var btn = document.querySelector('.tab-btn[data-tab="' + tabName + '"]');
    if (btn) btn.classList.add('active');
    _syncTabAria();
    if (history.replaceState) history.replaceState(null, '', '#' + tabName);
}}
// U-6 (Checkpoint C): WAI-ARIA tabs pattern applied at runtime. The button
// MARKUP is pinned by gates (5.M and friends match the literal
// `<button class="tab-btn" onclick="showTab('…')"`), so role / aria-selected /
// aria-controls are set here rather than in the templates. Presentation only.
function _syncTabAria() {{
    var bar = document.querySelector('.tab-bar');
    if (bar) bar.setAttribute('role', 'tablist');
    document.querySelectorAll('.tab-btn').forEach(function (b) {{
        var name = b.getAttribute('data-tab');
        var active = b.classList.contains('active');
        b.setAttribute('role', 'tab');
        b.setAttribute('aria-selected', active ? 'true' : 'false');
        // every tab stays in the Tab order (no roving tabindex): the arrow
        // keys are an addition for keyboard users, not a replacement.
        if (name) b.setAttribute('aria-controls', 'tab-' + name);
        var panel = name ? document.getElementById('tab-' + name) : null;
        if (panel) {{
            panel.setAttribute('role', 'tabpanel');
            if (!panel.hasAttribute('aria-labelledby')) {{
                if (!b.id) b.id = 'tab-btn-' + name;
                panel.setAttribute('aria-labelledby', b.id);
            }}
        }}
    }});
}}
// Roving focus: Left/Right (and Home/End) move between tabs and activate.
document.addEventListener('keydown', function (e) {{
    var t = e.target;
    if (!t || !t.classList || !t.classList.contains('tab-btn')) return;
    var keys = {{ArrowLeft: -1, ArrowRight: 1, Home: 0, End: 0}};
    if (!(e.key in keys)) return;
    var btns = Array.prototype.slice.call(document.querySelectorAll('.tab-btn'));
    var i = btns.indexOf(t);
    if (i < 0) return;
    var j = e.key === 'Home' ? 0 : e.key === 'End' ? btns.length - 1
          : (i + keys[e.key] + btns.length) % btns.length;
    e.preventDefault();
    var name = btns[j].getAttribute('data-tab');
    if (name) showTab(name);
    btns[j].focus();
}});
document.addEventListener('DOMContentLoaded', _syncTabAria);
// Deep link + refresh persistence: tracker.html#qa-production opens that
// tab on load; hashchange covers back/forward and hand-edited hashes.
// D-UX2-a: capacity-signal merged into capacity-needed. A retired tab name
// resolves to its successor instead of silently doing nothing, so links and
// bookmarks written before the merge still land somewhere correct.
var _TAB_ALIASES = {{'capacity-signal': 'capacity-needed',
                     'trends': 'historical'}};
function _showTabFromHash() {{
    var h = (location.hash || '').replace('#', '');
    h = _TAB_ALIASES[h] || h;
    if (h && document.getElementById('tab-' + h)) showTab(h);
}}
document.addEventListener('DOMContentLoaded', _showTabFromHash);
window.addEventListener('hashchange', _showTabFromHash);
{qa_js_block}
{pulse_js_block}
</script>

</body>
</html>'''

    return html


def _generate_insights(pace: dict, month_data: dict) -> str:
    """Generate contextual insight callouts."""
    insights = []

    if not pace:
        return ""

    pct_complete = pace.get("pctComplete", 0)
    pct_time = pace.get("pctTime", 0)
    projected = pace.get("projected", 0)
    goal = pace.get("goal", 0)
    daily_rate = pace.get("dailyRate", 0)
    daily_required = pace.get("dailyRequired", 0)

    # BG guard (D-33): with no monthly goal there is no pace-vs-goal story —
    # say so and stop. (Pre-guard, the "significant gap" branch divided by
    # goal and CRASHED the whole build on an unset-goal month rollover.)
    # Round-3 finding 1: branch on the STATE. The old `goal <= 0` test happened
    # to work for a zero goal but would have published a full pace narrative for
    # a POSITIVE goal marked UNSET_SOURCE — the R1.3b defect class.
    if not goal_is_sourced(pace.get("goalState")) or not goal or goal <= 0:
        insights.append(
            '<div class="insight warn">&#9888; <strong>No monthly goal is '
            'set for this month</strong> — pace insights resume once the '
            'goal is entered in Quarterly_Goals.csv (—).</div>')
        return "\n".join(insights)

    diff = pct_complete - pct_time

    if diff >= 0.03:
        insights.append(f'<div class="insight good">&#9650; Production is <strong>ahead of schedule</strong> — {pct_complete*100:.1f}% complete vs {pct_time*100:.1f}% of working days elapsed. Current daily rate ({daily_rate:,}) exceeds the required pace ({daily_required:,}).</div>')
    elif diff >= -0.02:
        insights.append(f'<div class="insight good">&#9679; Production is <strong>on track</strong> — {pct_complete*100:.1f}% complete vs {pct_time*100:.1f}% of working days elapsed.</div>')
    elif diff >= -0.08:
        gap_pct = abs(diff) * 100
        insights.append(f'<div class="insight warn">&#9888; Production is <strong>{gap_pct:.1f}% below the expected pace</strong>. Daily output needs to increase from {daily_rate:,} to {daily_required:,} charts/day to recover.</div>')
    else:
        shortfall = goal - projected if projected > 0 else goal
        insights.append(f'<div class="insight warn">&#9888; <strong>Significant gap detected.</strong> At current pace, projected month-end is {projected:,} — a shortfall of {shortfall:,} charts ({(shortfall/goal*100):.1f}% below goal). Requires {daily_required:,} charts/day vs current {daily_rate:,}.</div>')

    # Communication Sprint: the redundant "Projection gap" info banner was
    # removed — the gap is already stated by the warn banner above (shortfall +
    # required pace + projected month-end). Only the distinct positive state
    # (projected surplus) gets its own callout.
    if projected >= goal and goal > 0:
        surplus = projected - goal
        insights.append(f'<div class="insight good">&#9650; Projected surplus of {surplus:,} charts above goal. Monitor to sustain momentum.</div>')

    return "\n".join(insights)


def _generate_trend_charts(trends: dict) -> str:
    """Generate SVG-based trend charts."""

    volume_data = trends.get("volume", [])
    cph_data = trends.get("cph", [])
    pages_data = trends.get("pages", [])

    charts_html = ""

    context_cards = ""
    for card in trends.get("cards", []):
        metric = card.get("metric")
        primary = card.get("primaryValue")
        baseline = card.get("comparisonValue")
        variance = card.get("variance")
        if metric == "DAILY_VOLUME":
            primary_text = fmt(primary) if primary is not None else "—"
            baseline_text = fmt(baseline) if baseline is not None else "—"
        elif metric == "PAGE_DENSITY":
            primary_text = f"{primary:.1f}" if primary is not None else "—"
            baseline_text = f"{baseline:.1f}" if baseline is not None else "—"
        else:
            primary_text = f"{primary:.2f}" if primary is not None else "—"
            baseline_text = f"{baseline:.2f}" if baseline is not None else "—"
        variance_text = f"{variance * 100:+.1f}%" if variance is not None else "—"
        variance_class = (" trend-context-up" if variance is not None and variance >= 0
                          else " trend-context-down" if variance is not None else "")
        primary_count = card.get("primaryDateCount", 0)
        comparison_count = card.get("comparisonDateCount", 0)
        primary_label = (
            card["primaryLabel"]
            if primary_count == TREND_PRIMARY_OBSERVED_WEEKDAYS
            else f"Latest {primary_count} available observed weekdays")
        comparison_label = (
            card["comparisonLabel"]
            if comparison_count == TREND_BASELINE_OBSERVED_WEEKDAYS
            else f"{comparison_count}-observed-weekday available baseline")
        tooltip = (
            f"Primary: arithmetic mean across {primary_count} observed Monday-Friday "
            f"dates ({card.get('primaryStartDate') or '—'} through "
            f"{card.get('primaryEndDate') or '—'}). Comparison: arithmetic mean "
            f"across {comparison_count} observed Monday-Friday dates "
            f"({card.get('comparisonStartDate') or '—'} through "
            f"{card.get('comparisonEndDate') or '—'}). Variance = primary ÷ "
            f"comparison − 1. Weekends are excluded; holidays are included. "
            f"Missing dates are absent, not zero-filled. A latest partial day is "
            f"included because the feed has no completed-day marker.")
        import html as _html
        context_cards += f'''
        <div class="trend-context-card" title="{_html.escape(tooltip, quote=True)}">
            <div class="trend-context-metric">{_html.escape(card['metricLabel'])}</div>
            <div class="trend-context-label">{_html.escape(primary_label)}</div>
            <div class="trend-context-value">{primary_text}</div>
            <div class="trend-context-baseline">{_html.escape(comparison_label)}: <strong>{baseline_text}</strong></div>
            <div class="trend-context-variance{variance_class}">Variance vs baseline: {variance_text}</div>
        </div>'''

    if context_cards:
        charts_html += f'''
        <div class="trend-context-wrap" aria-label="Trend averaging context">
            {context_cards}
        </div>
        <div class="trend-method-note">Each primary value uses the latest 7
        observed weekdays; variance compares it with the 60-observed-weekday
        baseline. “Observed weekdays” means Monday–Friday feed dates. Weekends
        are excluded; holidays are included because no approved holiday calendar
        is available; missing dates are not treated as zero. Hover a card for
        exact dates and fallback counts.</div>'''

    # ---- Volume Trend Chart ----
    if volume_data:
        charts_html += _svg_line_chart(
            title="Daily Volume — Latest 60 Observed Feed Dates",
            data=volume_data,
            y_key="volume",
            y2_key="ma7",
            y_label="Charts",
            color1="#1E82CB",
            color2="#002677",
            label1="Daily",
            label2="7-observed-weekday MA",
        )

    # ---- CPH Trend Chart ----
    if cph_data:
        charts_html += _svg_line_chart(
            title="CPH Trend — Latest 60 Observed Feed Dates",
            data=cph_data,
            y_key="cph",
            y2_key="ma7",
            y_label="CPH",
            color1="#15A796",
            color2="#002677",
            label1="Daily CPH",
            label2="7-observed-weekday MA",
        )

    # ---- Pages Trend Chart ----
    if pages_data:
        charts_html += _svg_line_chart(
            title="Average Page Density — Latest 60 Observed Feed Dates",
            data=pages_data,
            y_key="pages",
            y2_key="ma7",
            y_label="Avg Pages",
            color1="#E4780C",
            color2="#002677",
            label1="Avg Pages",
            label2="7-observed-weekday MA",
        )

    return charts_html


def _largest_mix_shift(rows: list[dict], month_key: str) -> dict | None:
    candidates = []
    for row in rows:
        change = row["values"][month_key]["mixChangePercentagePoints"]
        if change is not None:
            candidates.append((abs(change), row["displayLabel"].casefold(),
                               row["displayLabel"], change))
    if not candidates:
        return None
    _, _, label, change = sorted(candidates, key=lambda x: (-x[0], x[1]))[0]
    return {"label": label, "change": change}


def _mix_chart_series(program_rows: list[dict], month_keys: list[str],
                      top_n: int = 4) -> tuple[list[str], dict]:
    """D-95 (porting D-78.c Loop B): the stacked chart's series, derived from
    the SAME `monthlyMix.programRows` the Program Mix matrix renders — one
    derivation, so chart segments tie to matrix rows by construction (MM.1).

    Top-`top_n` buckets by full-displayed-period charts, every other bucket
    folded into one synthetic rollup segment. Provably conservative: each
    (month, bucket) count lands in exactly one segment, so Σ segments ==
    month total in every case (MM.5 pins the rollup path on synthetic data —
    live data has ≤4 buckets). The rollup label can never collide with a
    real bucket literally named "Other". Blanks already carry the standing
    taxonomy's own distinct label upstream ("Unknown program"), so they can
    never be conflated with the rollup either — the branch's "Unspecified"
    PROPERTY, realized through the shared canon (D-95).
    """
    full = {r["displayLabel"]: sum((r["values"][mk]["charts"] or 0)
                                   for mk in month_keys)
            for r in program_rows}
    ranked = sorted(full, key=lambda b: (-full[b], b.lower()))
    top = ranked[:top_n]
    has_rollup = len(ranked) > top_n
    rollup_label = "Other" if "Other" not in set(top) else "Other buckets"
    buckets = list(top) + ([rollup_label] if has_rollup else [])
    per_month: dict[str, dict[str, float]] = {}
    for mk in month_keys:
        seg = {b: 0.0 for b in buckets}
        for r in program_rows:
            v = r["values"][mk]["charts"] or 0
            lbl = r["displayLabel"]
            seg[lbl if lbl in seg else rollup_label] += v
        per_month[mk] = seg
    return buckets, per_month


_MIX_CHART_COLORS = ("#1E82CB", "#15A796", "#8A6D3B", "#7D5BA6", "#5F6163")


def _mix_bucket_color(index: int) -> str:
    return _MIX_CHART_COLORS[index % len(_MIX_CHART_COLORS)]


def _generate_monthly_mix_chart(hist: dict) -> str:
    """D-95 (porting D-78.c): 'Monthly Volume Mix — full year' — one vertical
    bar per displayed month, stacked by canonical Program_Bucket, dashed goal
    marker on goal-set months ONLY (a blank/zero goal draws no marker — never
    a '% of 0'). Self-contained SVG + inline legend; deterministic; segment
    <title> tooltips carry exact volume + share. Sits ABOVE the detail
    matrices per MSG 33."""
    mix = hist.get("monthlyMix") or {}
    mix_months = mix.get("months") or []
    program_rows = mix.get("programRows") or []
    if not mix_months or not program_rows:
        return ""
    month_keys = [m["monthKey"] for m in mix_months]
    buckets, per_month = _mix_chart_series(program_rows, month_keys)
    goal_by_month = {m["monthKey"]: m.get("goal") for m in hist["months"]}
    label_by_month = {m["monthKey"]: m["label"] for m in hist["months"]}

    W, H = 1100, 300
    PAD_L, PAD_R, PAD_T, PAD_B = 62, 24, 34, 46
    plot_w, plot_h = W - PAD_L - PAD_R, H - PAD_T - PAD_B
    n = len(month_keys)
    totals = [sum(per_month[mk].values()) for mk in month_keys]
    goals = [goal_by_month.get(mk) for mk in month_keys]
    y_src = max(totals + [g for g in goals if g] + [0])
    y_max = y_src * 1.15 if y_src > 0 else 100

    def y_pos(v):
        return PAD_T + plot_h - (v / y_max) * plot_h if y_max > 0 else PAD_T + plot_h

    band = plot_w / n
    bar_w = min(70.0, band * 0.58)
    base_y = PAD_T + plot_h
    grid = ""
    for t in range(6):
        val = y_max * t / 5
        yp = y_pos(val)
        lbl = f"{val/1000:.0f}K" if val >= 1000 else f"{val:.0f}"
        grid += (f'<line x1="{PAD_L}" y1="{yp:.1f}" x2="{W-PAD_R}" y2="{yp:.1f}" '
                 f'stroke="#F0F2F5" stroke-width="1"/>'
                 f'<text x="{PAD_L-8}" y="{yp+3:.1f}" text-anchor="end" '
                 f'font-size="9" fill="#7D7F81">{lbl}</text>')
    bars = ""
    for i, mk in enumerate(month_keys):
        cx = PAD_L + band * i + band / 2
        x0 = cx - bar_w / 2
        total = totals[i] or 0
        y_cursor = base_y
        mlabel = label_by_month.get(mk, mk)
        for bi, b in enumerate(buckets):
            val = per_month[mk].get(b, 0) or 0
            if val <= 0:
                continue
            seg_h = (val / y_max) * plot_h
            y_top = y_cursor - seg_h
            pctv = (val / total * 100) if total > 0 else 0
            bars += (f'<rect x="{x0:.1f}" y="{y_top:.1f}" width="{bar_w:.1f}" '
                     f'height="{seg_h:.1f}" fill="{_mix_bucket_color(bi)}">'
                     f'<title>{mlabel} · {b}: {val:,.0f} charts '
                     f'({pctv:.0f}%)</title></rect>')
            y_cursor = y_top
        if total > 0:
            # plain integer under 1000 so an early-month total never
            # mislabels as "0K"
            _tot = f"{total/1000:.0f}K" if total >= 1000 else f"{total:,.0f}"
            bars += (f'<text x="{cx:.1f}" y="{y_cursor-5:.1f}" '
                     f'text-anchor="middle" font-size="9" '
                     f'fill="#5F6163">{_tot}</text>')
        g = goals[i]
        if g:
            gy = y_pos(g)
            bars += (f'<line x1="{x0-5:.1f}" y1="{gy:.1f}" '
                     f'x2="{x0+bar_w+5:.1f}" y2="{gy:.1f}" stroke="#8A6D3B" '
                     f'stroke-width="2.5" stroke-dasharray="5 3" '
                     f'stroke-linecap="round">'
                     f'<title>{mlabel} goal: {g:,.0f}</title></line>')
        bars += (f'<text x="{cx:.1f}" y="{H-6}" text-anchor="middle" '
                 f'font-size="10" fill="#5F6163">{mlabel[:3]}</text>')
    chips = ""
    for bi, b in enumerate(buckets):
        chips += (f'<span style="display:inline-flex;align-items:center;'
                  f'gap:5px;margin-right:14px;font-size:11px;color:#5F6163;">'
                  f'<span style="width:11px;height:11px;border-radius:2px;'
                  f'background:{_mix_bucket_color(bi)};display:inline-block;">'
                  f'</span>{b}</span>')
    chips += ('<span style="display:inline-flex;align-items:center;gap:5px;'
              'font-size:11px;color:#5F6163;"><span style="width:16px;'
              'height:0;border-top:2.5px dashed #8A6D3B;'
              'display:inline-block;"></span>Goal (set months)</span>')
    return f'''
    <div class="chart-section">
        <div class="chart-title">Monthly Volume Mix — full year</div>
        <div class="chart-container">
            <svg viewBox="0 0 {W} {H}" width="100%" preserveAspectRatio="xMidYMid meet" style="max-height:320px;">
                {grid}
                {bars}
            </svg>
        </div>
        <div style="margin:6px 2px 2px;line-height:1.9;">{chips}</div>
    </div>'''


def _render_mix_matrix(title: str, rows: list[dict], months: list[dict],
                       accent: str) -> str:
    """Accessible compact percentage matrix with stable rows and pp deltas."""
    import html as _html
    headers = "".join(
        f'''<th scope="col" title="{_html.escape(m['label'])}{' — partial month through ' + str(m['latestAvailableDate']) if m['isPartial'] else ''}">
            {m['shortLabel']}{'<span class="mix-partial">*</span>' if m['isPartial'] else ''}</th>'''
        for m in months)
    body = ""
    for row in rows:
        cells = ""
        for m in months:
            value = row["values"][m["monthKey"]]
            mix_pct = value["mixPercentage"]
            change = value["mixChangePercentagePoints"]
            pct_text = f"{mix_pct:.1f}%" if mix_pct is not None else "—"
            change_text = f"{change:+.1f} pp" if change is not None else "—"
            change_class = (" mix-up" if change is not None and change > 0
                            else " mix-down" if change is not None and change < 0
                            else "")
            alpha = 0.04 + min(1.0, (mix_pct or 0.0) / 100.0) * 0.25
            tooltip = (
                f"{m['label']}: {row['displayLabel']} = {pct_text} "
                f"({value['charts']:,.0f} of {value['monthlyTotalCharts']:,.0f} charts). "
                + (f"Change vs prior calendar month: {change_text}."
                   if change is not None else "No adjacent prior-month comparison."))
            defaulted_charts = value.get("defaultedCodingTypeCharts") or 0
            if defaulted_charts:
                tooltip += (
                    f" Includes {value.get('defaultedCodingTypeRows', 0):,} "
                    f"source row(s) / {defaulted_charts:,.0f} charts whose blank "
                    "Coding Type follows the production-loader default of FTC; "
                    "these were not explicitly classified FTC records.")
            cells += f'''<td style="--mix-cell:{accent};--mix-alpha:{alpha:.3f};"
                title="{_html.escape(tooltip, quote=True)}">
                <span class="mix-pct">{pct_text}</span>
                <span class="mix-delta{change_class}">{change_text}</span></td>'''
        body += f'''<tr><th scope="row" title="Full-period volume: {row['fullPeriodCharts']:,.0f} charts">
            {_html.escape(row['displayLabel'])}</th>{cells}</tr>'''

    shift_cells = ""
    for m in months:
        shift = _largest_mix_shift(rows, m["monthKey"])
        if shift is None:
            shift_cells += '<td class="mix-shift">—</td>'
        else:
            change_class = "mix-up" if shift["change"] > 0 else "mix-down"
            shift_cells += f'''<td class="mix-shift" title="Largest absolute mix shift versus prior calendar month">
                <span>{_html.escape(shift['label'])}</span>
                <strong class="{change_class}">{shift['change']:+.1f} pp</strong></td>'''

    return f'''
    <section class="mix-panel" aria-label="{_html.escape(title)}">
        <div class="mix-panel-title">{_html.escape(title)}</div>
        <div class="mix-scroll" tabindex="0" aria-label="Scrollable monthly mix table">
            <table class="mix-table">
                <thead><tr><th scope="col">Category</th>{headers}</tr></thead>
                <tbody>{body}</tbody>
                <tfoot><tr><th scope="row">Largest shift</th>{shift_cells}</tr></tfoot>
            </table>
        </div>
    </section>'''


def _generate_historical_ytd_summary(
    summary: dict | None,
    run_date: str | None = None,
) -> str:
    """Render the compact executive volume + efficiency summary."""
    if not summary:
        return ""
    import html as _html

    def signed_number(value, decimals=0) -> str:
        if value is None:
            return "—"
        return f"{value:+,.{decimals}f}"

    def signed_pct(value) -> str:
        if value is None:
            return ""
        return f" ({value:+.1%})"

    coverage = summary.get("goalCoverage") or {}
    coverage_pct = summary.get("goalCoveragePct", 0.0) or 0.0
    goal_cph_html = fmt_cph_goal(
        summary.get("blendedGoalCPH"),
        coverage.get("worstResolvedLevel"),
        summary.get("goalMatchDist"),
    )
    chart_status = summary.get("chartStatus") or "Goal unavailable"
    status_class = {
        "Ahead of plan": "ytd-status-good",
        "On plan": "ytd-status-good",
        "Behind plan": "ytd-status-bad",
        "Goal unavailable": "ytd-status-muted",
    }.get(chart_status, "ytd-status-muted")
    variance_class = (
        "ytd-positive" if (summary.get("chartVariance") or 0) > 0
        else "ytd-negative" if (summary.get("chartVariance") or 0) < 0
        else "")
    cph_variance_class = (
        "ytd-positive" if (summary.get("cphVariance") or 0) > 0
        else "ytd-negative" if (summary.get("cphVariance") or 0) < 0
        else "")
    planning_months = summary.get("monthlyGoalDetails") or []
    available_months = [
        item.get("monthKey") for item in planning_months
        if item.get("monthlyGoal") is not None
    ]
    missing_months = [
        item.get("monthKey") for item in planning_months
        if item.get("monthlyGoal") is None
    ]
    planning_total = len(planning_months)
    planning_available = len(available_months)
    planning_pct = (
        planning_available / planning_total if planning_total else 0.0)

    def month_labels(month_keys: list[str]) -> str:
        labels = []
        for month_key in month_keys:
            try:
                labels.append(datetime.strptime(month_key, "%Y-%m").strftime("%b"))
            except (TypeError, ValueError):
                labels.append(str(month_key or "—"))
        return ", ".join(labels) if labels else "None"

    planning_status = (
        "YTD Chart Goal available"
        if planning_total and planning_available == planning_total
        else "Insufficient planning data · YTD Chart Goal not available"
    )
    period_end = summary.get("periodEnd") or "—"
    try:
        feed_day = datetime.strptime(period_end, "%Y-%m-%d").date()
        execution_day = datetime.strptime(
            run_date or execution_clock.execution_date_iso(), "%Y-%m-%d").date()
        freshness_days = (execution_day - feed_day).days
        latest_available = f"{feed_day.strftime('%b')} {feed_day.day}, {feed_day.year}"
        execution_date = execution_day.isoformat()
        if freshness_days >= 0:
            freshness_text = (
                f"{freshness_days} day{'s' if freshness_days != 1 else ''} old")
        else:
            freshness_text = (
                f"{abs(freshness_days)} day"
                f"{'s' if abs(freshness_days) != 1 else ''} ahead of run date")
    except (TypeError, ValueError):
        latest_available = str(period_end)
        execution_date = str(run_date or "Unavailable")
        freshness_text = "Age unavailable"
    goal_source = str(summary.get("goalSource") or "")
    escaped_goal_source = _html.escape(goal_source, quote=True)
    volume_source = goal_source.split(";")[0]
    comparison_suppressed = coverage_pct <= 0

    return f'''
    <section class="ytd-performance" aria-label="Year-to-date performance summary">
        <div class="ytd-performance-head">
            <div>
                <div class="ytd-performance-title">YTD Performance</div>
                <div class="ytd-performance-sub">Volume answers whether enough charts are being produced; CPH answers whether they are produced efficiently.</div>
            </div>
            <div class="ytd-through">YTD through <strong>{period_end}</strong></div>
        </div>
        <div class="ytd-performance-grid">
            <div class="ytd-performance-block">
                <div class="ytd-block-head">
                    <span>Charts</span>
                    <span class="ytd-status {status_class}">{chart_status}</span>
                </div>
                <div class="ytd-metric-grid">
                    <div><span>Actual</span><strong>{fmt(summary.get("charts"))}</strong></div>
                    <div><span>Goal</span><strong>{fmt(summary.get("goalCharts"))}</strong></div>
                    <div><span>Variance</span><strong class="{variance_class}">{signed_number(summary.get("chartVariance"))}{signed_pct(summary.get("chartVariancePct"))}</strong></div>
                </div>
                <div class="ytd-transparency ytd-planning">
                    <div class="ytd-transparency-head">
                        <span>Planning Coverage</span>
                        <strong>{planning_available} of {planning_total} months ({planning_pct:.0%})</strong>
                    </div>
                    <div class="ytd-month-coverage">
                        <span>Available <strong>{month_labels(available_months)}</strong></span>
                        <span>Missing <strong>{month_labels(missing_months)}</strong></span>
                    </div>
                    <div class="ytd-transparency-note">{planning_status}</div>
                </div>
            </div>
            <div class="ytd-performance-block">
                <div class="ytd-block-head"><span>CPH</span></div>
                <div class="ytd-metric-grid">
                    <div><span>Actual</span><strong>{f"{summary['actualCPH']:.2f}" if summary.get("actualCPH") is not None else "—"}</strong></div>
                    <div><span>Goal</span><strong>{goal_cph_html}</strong></div>
                    <div><span>Variance</span><strong class="{cph_variance_class}">{signed_number(summary.get("cphVariance"), 2) if not comparison_suppressed else "—"}{signed_pct(summary.get("cphVariancePct")) if not comparison_suppressed else ""}</strong></div>
                </div>
                <div class="ytd-transparency">
                    <div class="ytd-transparency-head">
                        <span>Goal Coverage</span>
                        <strong>{coverage_pct:.1%} · {summary.get("goalCoverageLabel")}</strong>
                    </div>
                    <div class="ytd-transparency-note">{summary.get("goalCoverageDisclosure")}</div>
                </div>
            </div>
        </div>
        <div class="ytd-performance-foot">
            <div class="ytd-freshness" title="Dashboard execution date: {execution_date}">
                <span>Data Freshness</span>
                <strong>Latest Available · {latest_available}</strong>
                <em>{freshness_text}</em>
            </div>
            <span class="ytd-goal-source" title="{escaped_goal_source}"><strong>Chart goal source</strong> {volume_source}</span>
        </div>
    </section>'''


def _generate_historical_tab(
    hist: dict | None,
    run_date: str | None = None,
) -> str:
    """Historical / YTD tab body (v1.4 Loop E, D-33): YTD strip → quarter
    cards → month-grain table → two monthly trend charts. NO day-level rows.
    Blank/zero goals render '—' and never enter an attainment denominator."""
    if not hist or not hist.get("months"):
        return '<div style="padding:24px;color:#7D7F81;">No historical data.</div>'
    months = hist["months"]
    quarters = hist["quarters"]
    mix = hist.get("monthlyMix") or {}

    ytd_summary = _generate_historical_ytd_summary(
        hist.get("ytdPerformance"), run_date=run_date)

    q_cards = ""
    for q in quarters:
        q_cards += f'''
        <div class="hist-q{' hist-q-dim' if not q["hasData"] else ''}">
            <div class="hist-q-label">{q["label"]}</div>
            <div class="hist-q-val">{fmt(q["actual"]) if q["hasData"] else "—"}</div>
            <div class="hist-stat-sub">Goal: {fmt(q["goal"]) if q["goal"] else "—"}
                · Attain: {pct(q["attainPct"]) if q["hasData"] else "—"}
                · CPH: {f"{q['cph']:.2f}" if q["cph"] is not None else "—"}</div>
            <div class="hist-stat-sub">{q["goalMonthsSet"]}/{q["monthCount"]} month goals set</div>
        </div>'''

    rows = ""
    for m in months:
        # Goal-integrity contract: the month CPH Goal cell carries its
        # authoritative coverage metadata (direct/fallback/unresolved +
        # worst resolved level) instead of rendering a bare number.
        _cov = m.get("cphGoalCoverage")
        _worst = _cov.get("worstResolvedLevel") if _cov else None
        goal_cell = fmt_cph_goal(m.get("cphGoal"), _worst, m.get("cphGoalDist"))
        partial_marker = '<span class="mix-partial">*</span>' if m.get("isPartial") else ''
        partial_title = (f' title="Partial month through {m.get("latestAvailableDate")}"'
                         if m.get("isPartial") else '')
        rows += f'''<tr{' class="hist-current"' if m["isCurrent"] else ''}>
            <td{partial_title}>{m["label"]}{partial_marker}</td>
            <td>{fmt(m["charts"])}</td>
            <td>{fmt(m["goal"]) if m["goal"] else "—"}</td>
            <td>{pct(m["attainPct"])}</td>
            <td>{fmt(m["hours"])}</td>
            <td>{f"{m['cph']:.2f}" if m["cph"] is not None else "—"}</td>
            <td>{goal_cell}</td>
            <td>{pct((m["cph"] - m["cphGoal"]) / m["cphGoal"]) if (m["cph"] is not None and m["cphGoal"]) else "—"}</td>
        </tr>'''

    range_label = f"{months[0]['monthKey']} to {months[-1]['monthKey']}"
    chart_vol = _svg_line_chart(
        f"Monthly Volume — Displayed Data-Year Months ({range_label})",
        [{"date": m["monthKey"] + ("*" if m.get("isPartial") else ""),
          "v": m["charts"], "g": m["goal"]} for m in months],
        "v", "g", "Charts", "#1E82CB", "#8A6D3B", "Actual", "Goal (set months)")
    chart_cph = _svg_line_chart(
        f"Monthly CPH — Displayed Data-Year Months ({range_label})",
        [{"date": m["monthKey"], "v": (m["cph"] or 0), "g": m["cphGoal"]} for m in months],
        "v", "g", "CPH", "#15A796", "#8A6D3B", "Actual CPH", "Goal blend")

    mix_html = ""
    if mix.get("months"):
        coding_type_dq = mix.get("blankCodingTypeDefault") or {}
        coding_type_dq_note = ""
        if coding_type_dq.get("Affected_Rows"):
            coding_type_dq_note = (
                " Blank Coding Type values follow the existing production-loader "
                f"default of FTC ({coding_type_dq['Affected_Rows']:,} source rows / "
                f"{coding_type_dq['Affected_Charts']:,.0f} charts across "
                f"{coding_type_dq['Affected_Months']}).")
        mix_html = f'''
        <div class="monthly-mix-section">
            {_generate_monthly_mix_chart(hist)}
            <div class="monthly-mix-heading">Monthly Volume Mix — detail (Program &amp; Coding Type)</div>
            <div class="hist-note">Monthly mix percentages use each month’s
            coded Chart_Count as the denominator. Program and coding-type mix
            are calculated independently and each reconciles to the monthly
            volume chart. Cell deltas and “Largest shift” use percentage points,
            not percent change. Top five coding types are ranked once using
            total coded volume across the displayed period; all remaining types
            are grouped as Other.{coding_type_dq_note}</div>
            {_render_mix_matrix("Program Mix by Month", mix['programRows'], mix['months'], "30,130,203")}
            {_render_mix_matrix("Top Coding Type Mix by Month", mix['codingTypeRows'], mix['months'], "21,167,150")}
            <div class="mix-footnote"><span class="mix-partial">*</span> Partial month through the latest available production date.
            Heat intensity supports scanning; the printed percentages are the
            authoritative values. Mix shifts show association, not causation.</div>
        </div>'''

    return f'''
    <h2>Historical / Key Trends</h2>
    <div class="hist-note">Month-grain history across the displayed data-year
    range {range_label} (the
    Monthly Goals tab shows the active quarter only). No day-level rows.
    Blank/zero goals render "—" and are excluded from attainment
    denominators. CPH = Σ charts ÷ (Σ minutes ÷ 60) per month over ALL
    productive minutes; CPH Goal is the minutes-weighted blend over
    RESOLVED (L0-L5) goal exposure only — exposure with no resolvable goal
    is excluded from the blend and disclosed in the cell tooltip.</div>
    {ytd_summary}
    <div style="display:flex;gap:14px;flex-wrap:wrap;margin-bottom:14px;">{q_cards}</div>
    <table class="hist-table"><thead><tr>
        <th>Month</th><th>Charts</th><th>Goal</th><th>% of Goal</th>
        <th>Hours</th><th>CPH</th><th>CPH Goal</th><th>CPH Δ%</th>
    </tr></thead><tbody>{rows}</tbody></table>
    {chart_vol}
    {mix_html}
    {chart_cph}
    '''


HIST_CSS = """
.hist-note { font-size: 12px; color: #63666A; margin: 8px 0 4px; }
.ytd-performance { background:#FFFFFF; border:1px solid #B8E8EF;
  border-radius:12px; box-shadow:0 2px 8px rgba(0,38,119,.06);
  margin:14px 0; overflow:hidden; }
.ytd-performance-head { align-items:flex-start; background:#F4FBFD;
  border-bottom:1px solid #D9F6FA; display:flex; gap:18px;
  justify-content:space-between; padding:14px 16px 12px; }
.ytd-performance-title { color:#002677; font-size:18px; font-weight:700; }
.ytd-performance-sub { color:#5F6163; font-size:11px; line-height:1.4;
  margin-top:2px; max-width:650px; }
.ytd-through { color:#5F6163; font-size:11px; white-space:nowrap; }
.ytd-performance-grid { display:grid; gap:0; grid-template-columns:1fr 1fr; }
.ytd-performance-block { min-width:0; padding:14px 16px; }
.ytd-performance-block + .ytd-performance-block { border-left:1px solid #D9F6FA; }
.ytd-block-head { align-items:center; color:#002677; display:flex;
  font-size:13px; font-weight:700; justify-content:space-between;
  margin-bottom:10px; min-height:22px; }
.ytd-status { border-radius:999px; font-size:9px; font-weight:700;
  letter-spacing:.03em; padding:4px 8px; text-transform:uppercase; }
.ytd-status-good { background:#DDF5F1; color:#0E7A6E; }
.ytd-status-bad { background:#FFE5DD; color:#A83512; }
.ytd-status-muted { background:#EDECE7; color:#63666A; }
.ytd-metric-grid { display:grid; gap:12px; grid-template-columns:repeat(3,minmax(0,1fr)); }
.ytd-metric-grid div { min-width:0; }
.ytd-metric-grid span { color:#7D7F81; display:block; font-size:9px;
  font-weight:700; letter-spacing:.05em; text-transform:uppercase; }
.ytd-metric-grid strong { color:#002677; display:block;
  font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;
  font-size:18px; line-height:1.35; margin-top:2px; white-space:nowrap; }
.ytd-metric-grid strong .fb-partial, .ytd-metric-grid strong .fb-unresolved {
  display:inline; font-size:18px; text-transform:none; }
.ytd-positive { color:#0E7A6E !important; }
.ytd-negative { color:#A83512 !important; }
.ytd-transparency { background:#F8FCFD; border:1px solid #D9F6FA;
  border-radius:8px; margin-top:10px; padding:8px 10px; }
.ytd-transparency-head { align-items:baseline; display:flex; flex-wrap:wrap;
  gap:3px 10px; justify-content:space-between; }
.ytd-transparency-head span { color:#5F6163; font-size:9px; font-weight:700;
  letter-spacing:.05em; text-transform:uppercase; }
.ytd-transparency-head strong { color:#002677; font-size:11px; }
.ytd-month-coverage { color:#63666A; display:flex; flex-wrap:wrap;
  font-size:9px; gap:4px 14px; margin-top:4px; }
.ytd-month-coverage strong { color:#4B4D4F; }
.ytd-transparency-note { color:#63666A; font-size:9px; line-height:1.35;
  margin-top:4px; }
.ytd-performance-foot { align-items:center; border-top:1px solid #D9F6FA;
  color:#5F6163; display:flex; flex-wrap:wrap; font-size:10px; gap:8px 22px;
  justify-content:space-between; padding:9px 16px; }
.ytd-freshness { align-items:center; display:flex; flex-wrap:wrap; gap:5px 9px; }
.ytd-freshness > span { color:#5F6163; font-size:9px; font-weight:700;
  letter-spacing:.05em; text-transform:uppercase; }
.ytd-freshness > strong { color:#002677; font-size:11px; }
.ytd-freshness > em { background:#EDECE7; border-radius:999px; color:#4B4D4F;
  font-size:9px; font-style:normal; font-weight:700; padding:3px 7px; }
.ytd-goal-source { text-align:right; }
.hist-stat { background: #FFFFFF; border: 1px solid #D9F6FA; border-radius: 10px;
  padding: 12px 18px; min-width: 170px; }
.hist-stat-label { font-size: 10px; font-weight: 700; text-transform: uppercase;
  letter-spacing: .06em; color: #7D7F81; }
.hist-stat-val { font-family: ui-monospace,'SF Mono',Menlo,Consolas,monospace;
  font-size: 22px; font-weight: 700; color: #002677; }
.hist-stat-sub { font-size: 11px; color: #7D7F81; }
.hist-q { background: #FFFFFF; border: 1px solid #D9F6FA; border-radius: 10px;
  padding: 12px 18px; min-width: 200px; }
.hist-q-dim { opacity: .55; }
.hist-q-label { font-size: 11px; font-weight: 700; color: #002677; }
.hist-q-val { font-family: ui-monospace,'SF Mono',Menlo,Consolas,monospace;
  font-size: 20px; font-weight: 700; color: #15A796; }
.hist-table { width: 100%; border-collapse: collapse; margin: 10px 0 18px;
  font-size: 13px; }
.hist-table th { text-align: left; padding: 7px 9px; border-bottom: 2px solid #D9D9D6;
  font-size: 11px; text-transform: uppercase; letter-spacing: .04em; color: #63666A; }
.hist-table td { padding: 7px 9px; border-bottom: 1px solid #EDECE7; }
.hist-current { background: #F4FBFD; }
.trend-context-wrap { display: grid; grid-template-columns: repeat(3, minmax(0,1fr));
  gap: 12px; margin: 0 0 10px; }
.trend-context-card { background: #FFFFFF; border: 1px solid #D9F6FA;
  border-radius: 12px; padding: 14px 16px; min-width: 0; cursor: help; }
.trend-context-metric { color: #002677; font-size: 13px; font-weight: 700; }
.trend-context-label { margin-top: 8px; color: #5F6163; font-size: 10px;
  font-weight: 700; letter-spacing: .04em; text-transform: uppercase; }
.trend-context-value { color: #002677; font-family: ui-monospace,'SF Mono',Menlo,Consolas,monospace;
  font-size: 24px; font-weight: 700; line-height: 1.25; }
.trend-context-baseline, .trend-context-variance { color: #5F6163; font-size: 11px;
  margin-top: 3px; }
.trend-context-up { color: #0E7A6E; font-weight: 700; }
.trend-context-down { color: #9A5700; font-weight: 700; }
.trend-method-note { color: #5F6163; font-size: 11px; line-height: 1.5;
  margin: 0 0 14px; }
.monthly-mix-section { margin: 18px 0; min-width: 0; }
.monthly-mix-heading { color: #002677; font-size: 18px; font-weight: 700;
  margin-bottom: 2px; }
.mix-panel { background: #FFFFFF; border: 1px solid #D9F6FA; border-radius: 12px;
  margin: 12px 0; min-width: 0; overflow: hidden; }
.mix-panel-title { color: #002677; font-size: 13px; font-weight: 700;
  padding: 11px 14px; border-bottom: 1px solid #D9F6FA; }
.mix-scroll { max-width: 100%; overflow-x: auto; overscroll-behavior-inline: contain; }
.mix-scroll:focus { outline: 2px solid #1E82CB; outline-offset: -2px; }
.mix-table { border-collapse: separate; border-spacing: 0; min-width: 100%;
  width: max-content; font-size: 11px; }
.mix-table th, .mix-table td { border-right: 1px solid #EDECE7;
  border-bottom: 1px solid #EDECE7; padding: 7px 8px; text-align: center;
  min-width: 76px; vertical-align: middle; }
.mix-table thead th { background: #F5F3ED; color: #4B4D4F; font-size: 10px;
  font-weight: 700; position: sticky; top: 0; z-index: 2; }
.mix-table th:first-child { background: #FFFFFF; color: #002677; left: 0;
  min-width: 155px; max-width: 190px; position: sticky; text-align: left;
  white-space: normal; z-index: 1; }
.mix-table thead th:first-child { background: #F5F3ED; z-index: 3; }
.mix-table td { background-color: rgba(var(--mix-cell),var(--mix-alpha)); }
.mix-pct { color: #002677; display: block; font-family: ui-monospace,'SF Mono',Menlo,Consolas,monospace;
  font-size: 12px; font-weight: 700; }
.mix-delta { color: #5F6163; display: block; font-size: 9px; white-space: nowrap; }
.mix-up { color: #0E7A6E; }
.mix-down { color: #9A5700; }
.mix-table tfoot th, .mix-table tfoot td { background: #FAF8F2; border-bottom: 0;
  font-size: 9px; }
.mix-shift span, .mix-shift strong { display: block; }
.mix-shift span { line-height: 1.2; max-width: 84px; overflow: hidden;
  text-overflow: ellipsis; white-space: nowrap; }
.mix-partial { color: #9A5700; font-weight: 800; margin-left: 1px; }
.mix-footnote { color: #5F6163; font-size: 10px; line-height: 1.5; }
@media (max-width: 900px) {
  .ytd-performance-head { display:block; }
  .ytd-through { margin-top:6px; white-space:normal; }
  .ytd-performance-grid { grid-template-columns:1fr; }
  .ytd-performance-block + .ytd-performance-block { border-left:0;
    border-top:1px solid #D9F6FA; }
  .ytd-performance-foot { align-items:flex-start; flex-direction:column; }
  .ytd-goal-source { text-align:left; }
  .trend-context-wrap { grid-template-columns: 1fr; }
  .mix-table th:first-child { min-width: 135px; }
}
@media (max-width: 520px) {
  .ytd-metric-grid { gap:6px; }
  .ytd-metric-grid strong, .ytd-metric-grid strong .fb-partial,
  .ytd-metric-grid strong .fb-unresolved { font-size:15px; }
  .ytd-transparency-head { align-items:flex-start; flex-direction:column; }
}
@media print {
  .trend-context-wrap { grid-template-columns: repeat(3,1fr); }
  .mix-scroll { overflow: visible; }
  .mix-table { font-size: 8px; width: 100%; }
  .mix-table th, .mix-table td { min-width: 0; padding: 4px 3px; }
  .mix-table th:first-child { min-width: 100px; position: static; }
  .mix-panel { break-inside: avoid; }
}
"""


def _svg_line_chart(title, data, y_key, y2_key, y_label, color1, color2, label1, label2):
    """Build an SVG line chart section."""
    if not data:
        return ""

    W = 1100
    H = 220
    PAD_L, PAD_R, PAD_T, PAD_B = 60, 30, 30, 40
    plot_w = W - PAD_L - PAD_R
    plot_h = H - PAD_T - PAD_B

    n = len(data)
    y_vals = [d[y_key] for d in data]
    # Secondary series (e.g. the business-day MA) may be None on weekends —
    # keep the None so the polyline can break instead of dropping to zero.
    y2_vals = [d.get(y2_key) for d in data] if y2_key else []

    all_vals = [v for v in (y_vals + y2_vals) if v is not None]
    y_min = 0
    y_max = max(all_vals) * 1.15 if all_vals and max(all_vals) > 0 else 100

    def x_pos(i):
        return PAD_L + (i / max(1, n - 1)) * plot_w

    def y_pos(v):
        return PAD_T + plot_h - ((v - y_min) / max(1, y_max - y_min)) * plot_h

    # Build path for primary line
    points1 = " ".join(f"{x_pos(i):.1f},{y_pos(v):.1f}" for i, v in enumerate(y_vals))

    # Area fill
    area_points = f"{x_pos(0):.1f},{PAD_T + plot_h:.1f} " + points1 + f" {x_pos(n-1):.1f},{PAD_T + plot_h:.1f}"

    # Build path for secondary line. None values (e.g. weekend MA points) break
    # the polyline into contiguous runs so there is no vertex on those days and
    # nothing is connected straight through the gap. A run of a single point is
    # drawn as a dot so an isolated business day is never silently dropped.
    path2 = ""
    if y2_vals:
        segments: list[list[tuple[float, float]]] = []
        current: list[tuple[float, float]] = []
        for i, v in enumerate(y2_vals):
            if v is None:
                if current:
                    segments.append(current)
                    current = []
            else:
                current.append((x_pos(i), y_pos(v)))
        if current:
            segments.append(current)
        parts = []
        for seg in segments:
            if len(seg) == 1:
                cx, cy = seg[0]
                parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="1.8" fill="{color2}"/>')
            else:
                pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in seg)
                parts.append(
                    f'<polyline points="{pts}" fill="none" stroke="{color2}" '
                    f'stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>'
                )
        path2 = "".join(parts)

    # X-axis labels (show ~8 evenly spaced)
    x_labels = ""
    step = max(1, n // 8)
    for i in range(0, n, step):
        d = data[i]["date"]
        label = d[5:]  # MM-DD
        x_labels += f'<text x="{x_pos(i):.1f}" y="{H - 5}" text-anchor="middle" font-size="9" fill="#7D7F81">{label}</text>'

    # Y-axis labels
    y_labels = ""
    num_ticks = 5
    for t in range(num_ticks + 1):
        val = y_min + (y_max - y_min) * t / num_ticks
        yp = y_pos(val)
        if val >= 1000:
            lbl = f"{val/1000:.0f}K"
        else:
            lbl = f"{val:.1f}"
        y_labels += f'<text x="{PAD_L - 8}" y="{yp + 3:.1f}" text-anchor="end" font-size="9" fill="#7D7F81">{lbl}</text>'
        y_labels += f'<line x1="{PAD_L}" y1="{yp:.1f}" x2="{W - PAD_R}" y2="{yp:.1f}" stroke="#F0F2F5" stroke-width="1"/>'

    # Legend — positioned above the plot area to avoid overlapping x-axis labels
    leg_y = 12
    legend = f'''
        <rect x="{PAD_L}" y="{leg_y - 2}" width="10" height="3" rx="1" fill="{color1}"/>
        <text x="{PAD_L + 14}" y="{leg_y + 2}" font-size="9" fill="#7D7F81">{label1}</text>
    '''
    if label2 and color2:
        legend += f'''
            <rect x="{PAD_L + 80}" y="{leg_y - 2}" width="10" height="3" rx="1" fill="{color2}"/>
            <text x="{PAD_L + 94}" y="{leg_y + 2}" font-size="9" fill="#7D7F81">{label2}</text>
        '''

    return f'''
    <div class="chart-section">
        <div class="chart-title">{title}</div>
        <div class="chart-container">
            <svg viewBox="0 0 {W} {H}" width="100%" preserveAspectRatio="xMidYMid meet" style="max-height:260px;">
                {y_labels}
                <polygon points="{area_points}" fill="{color1}" opacity="0.08"/>
                <polyline points="{points1}" fill="none" stroke="{color1}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" opacity="0.6"/>
                {path2}
                {x_labels}
                {legend}
            </svg>
        </div>
    </div>'''


# ============================================================================
# KEY TRENDS TAB — YTD CPH BREAKDOWNS
# ============================================================================

_YTD_CPH_NUM_STYLE = "text-align:right;font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;font-size:12px;"


def _ytd_cph_num_cell(v, is_total: bool = False, blank_if_zero: bool = False,
                      inner_html: str | None = None) -> str:
    """Render a CPH value cell (2 decimals). '—' when None — or when 0 and
    `blank_if_zero` (goal/baseline blends with no underlying data).
    `inner_html` overrides the cell content (goal-integrity contract: goal
    cells carry fmt_cph_goal provenance markup instead of a bare number)."""
    weight = "700" if is_total else "400"
    if inner_html is not None:
        return f'<td style="{_YTD_CPH_NUM_STYLE}font-weight:{weight};">{inner_html}</td>'
    if v is None or (blank_if_zero and v == 0):
        return f'<td style="{_YTD_CPH_NUM_STYLE}font-weight:{weight};">—</td>'
    return f'<td style="{_YTD_CPH_NUM_STYLE}font-weight:{weight};">{v:.2f}</td>'


def _ytd_cph_pct_cell(vp, is_total: bool = False) -> str:
    """Render a signed, colored % cell using the shared var_pct_color thresholds
    (>=0 green · 0..-10% orange · <-10% red). '—' when None (goal/baseline
    blend was 0/None, so the ratio is undefined)."""
    weight = "700" if is_total else "600"
    if vp is None:
        return f'<td style="{_YTD_CPH_NUM_STYLE}font-weight:{weight};">—</td>'
    color = var_pct_color(vp)
    sign = "+" if vp >= 0 else ""
    return f'<td style="{_YTD_CPH_NUM_STYLE}color:{color};font-weight:{weight};">{sign}{vp*100:.1f}%</td>'


def _ytd_cph_row(category, cph_ytd, cph_goal, cph_baseline,
                 var_pct_goal, var_pct_baseline, is_total: bool = False,
                 goal_level=None, goal_dist=None, baseline_cov=None) -> str:
    """One row: category label + the 5 metric columns (YTD / Goal / Baseline /
    %vsGoal / %vsBaseline). `goal_level`/`goal_dist` carry the authoritative
    provenance for the goal cell (worst resolved level + direct/fallback/
    unresolved split) — goal-integrity contract."""
    if is_total:
        tr_open = '<tr style="border-top:2px solid #D9F6FA;background:#FAF8F2;">'
        cat_cell = f'<td style="font-weight:700;color:#002677;font-size:12px;">{category}</td>'
    else:
        tr_open = '<tr>'
        cat_cell = f'<td style="font-weight:600;color:#002677;font-size:12px;">{category}</td>'
    goal_html = (fmt_cph_goal(cph_goal, goal_level, goal_dist)
                 if goal_dist is not None else None)
    # D-35: baseline cell carries its own coverage disclosure.
    baseline_html = (fmt_cph_baseline(cph_baseline, baseline_cov)
                     if baseline_cov is not None else None)
    if baseline_cov is not None and baseline_cov.get("hasNoBaselineCoverage"):
        var_pct_baseline = None
    return (
        f'{tr_open}{cat_cell}'
        f'{_ytd_cph_num_cell(cph_ytd, is_total)}'
        f'{_ytd_cph_num_cell(cph_goal, is_total, blank_if_zero=True, inner_html=goal_html)}'
        f'{_ytd_cph_num_cell(cph_baseline, is_total, blank_if_zero=True, inner_html=baseline_html)}'
        f'{_ytd_cph_pct_cell(var_pct_goal, is_total)}'
        f'{_ytd_cph_pct_cell(var_pct_baseline, is_total)}'
        f'</tr>'
    )


def _ytd_cph_section(title: str, bd: dict, cat_label: str) -> str:
    """One collapsed <details> section wrapping a YTD CPH breakdown table.
    Rows keep upstream order (charts desc; Top-5 keeps 'Other' last)."""
    rows_data = bd.get("rows") or []
    body_rows = "".join(
        _ytd_cph_row(
            r.get("category", ""), r.get("cph_actual"), r.get("cph_goal"),
            r.get("cph_baseline"), r.get("var_pct"), r.get("var_pct_baseline"),
            goal_level=r.get("worst_level"), goal_dist=r.get("match_dist"),
            baseline_cov=r.get("baseline_coverage"),
        )
        for r in rows_data
    )
    _t_cov = bd.get("card_goal_coverage")
    total_row = _ytd_cph_row(
        "Total", bd.get("total_cph_actual"), bd.get("total_cph_goal"),
        bd.get("total_cph_baseline"), bd.get("total_var_pct"),
        bd.get("total_var_pct_baseline"), is_total=True,
        goal_level=_t_cov.get("worstResolvedLevel") if _t_cov else None,
        goal_dist=bd.get("card_match_dist"),
        baseline_cov=bd.get("card_baseline_coverage"),
    )
    return f'''
    <details class="ytd-cph-details">
        <summary>{title}</summary>
        <table class="bd-table">
            <thead><tr>
                <th style="text-align:left;">{cat_label}</th>
                <th style="text-align:right;">2026 YTD</th>
                <th style="text-align:right;">2026 Goal</th>
                <th style="text-align:right;">2025 Baseline</th>
                <th style="text-align:right;">% YTD vs Goal</th>
                <th style="text-align:right;">% YTD vs Baseline</th>
            </tr></thead>
            <tbody>{body_rows}{total_row}</tbody>
        </table>
    </details>'''


def _generate_ytd_cph_breakdowns(ytd_cph: dict | None) -> str:
    """Render the Key Trends tab's YTD CPH breakdown accordions — one collapsed
    <details> per dimension. Returns '' when there is no data (e.g. the legacy
    entry point runs without a resolver)."""
    if not ytd_cph:
        return ""
    sections = [
        ("Coding Type", ytd_cph.get("codingType"), "Category"),
        ("Segment", ytd_cph.get("segment"), "Category"),
        ("Source", ytd_cph.get("source"), "Category"),
        ("UHC vs Non-UHC", ytd_cph.get("uhc"), "Category"),
        ("Review Case", ytd_cph.get("reviewCase"), "Category"),
        ("Top 5 Group", ytd_cph.get("top5Group"), "Group"),
    ]
    body = ""
    for title, bd, cat_label in sections:
        if not bd or not bd.get("rows"):
            continue
        body += _ytd_cph_section(title, bd, cat_label)
    if not body:
        return ""
    return f'''
    <div class="chart-section ytd-cph-wrap">
        <div class="chart-title">CPH Breakdown — Year to Date</div>
        <div class="ytd-cph-intro">
            Year-to-date CPH (charts &divide; hours) per category vs the Minutes-weighted 2026 goal
            and 2025 baseline blends. Goal blends cover RESOLVED (L0-L5) goal exposure only —
            exposure with no resolvable goal is excluded and disclosed in the goal-cell tooltip;
            a muted &mdash; means no goal coverage at all.
            Positive % = beating goal / improving on last year.
            Sections are collapsed — click a header to expand.
        </div>
        {body}
    </div>'''


# ============================================================================
# ENTRY POINTS
# ============================================================================

def run(
    rows: list[dict] | None = None,
    source_csv: Path | None = None,
    output_html: Path | None = None,
    resolver=None,
    qa_coderqa_rows: list[dict] | None = None,
    qa_gamma_rows: list[dict] | None = None,
    qa_inventory: dict | None = None,
    qa_coderqa_inventory: dict | None = None,
    qa_resolver=None,
    commitments: list[dict] | None = None,
    mrm_inventory: dict | None = None,
    mapping: dict | None = None,
    goals_path: Path | None = None,
    filtered_actuals: list[dict] | None = None,
    dq_warnings: list[dict] | None = None,
    goal_remediation_summary: dict | None = None,
    og_engine: dict | None = None,
    inventory_miss_analysis: dict | None = None,
    # Governed build clock (injected). See `generatedAt` below.
    build_timestamp: str | None = None,
) -> dict:
    """Build the dashboard and write HTML.

    `dq_warnings`: the orchestrator's data-quality/freshness warning rows
    (same dicts written to data_quality_warnings.csv). When non-empty they
    render as a banner at the top of the page so staleness is impossible
    to miss. Default None — legacy entry points render no banner.

    If `rows` is None, loads from `source_csv` (defaults to SOURCE_CSV). When
    the orchestrator hands in pre-mapped rows, this skips the disk read and
    uses them directly.

    `resolver` (Phase 2): when supplied, daily-table CPH Goal column and the
    breakdown CPH Goal/Var/Var% columns are populated. The legacy entry point
    (running this script directly) does NOT pass a resolver, so those columns
    render as "—".

    `qa_*` (Phase 3): when supplied, the QA Production tab is rendered. All
    four kwargs default to None — legacy + Phase 1 + Phase 2 entry points
    behave unchanged. The orchestrator wires these.

    `commitments`, `mrm_inventory`, `mapping` (Phase 4): when supplied, the
    Client Pulse + Key Accounts tabs render. Mapping required to compute
    Is_Key_Account / Group at runtime.

    Returns the in-memory dashboard data dict (for reconciliation tests).
    """
    if rows is None:
        src = Path(source_csv) if source_csv else SOURCE_CSV
        if not src.exists():
            raise FileNotFoundError(f"Source CSV not found: {src}")
        rows = load_data(src)
    if not rows:
        raise ValueError("No data loaded.")

    out = Path(output_html) if output_html else OUTPUT_HTML
    print(f"Date range: {min(r['StatusDate'] for r in rows)} → {max(r['StatusDate'] for r in rows)}")
    print(f"Total rows: {len(rows)}")

    dashboard = build_dashboard_data(
        rows, resolver=resolver,
        qa_coderqa_rows=qa_coderqa_rows,
        qa_gamma_rows=qa_gamma_rows,
        qa_inventory=qa_inventory,
        qa_coderqa_inventory=qa_coderqa_inventory,
        qa_resolver=qa_resolver,
        commitments=commitments,
        mrm_inventory=mrm_inventory,
        mapping=mapping,
        goals_path=goals_path,
        filtered_actuals=filtered_actuals,
        og_engine=og_engine,
        inventory_miss_analysis=inventory_miss_analysis,
        build_timestamp=build_timestamp,
    )
    # Render-only channel — deliberately NOT part of the reconciliation
    # aggregate set (it is operational metadata, not a KPI).
    # O-G source/work-type validation runs while Pulse is built because only
    # that layer retains exact commitment-row provenance. Surface those rows in
    # the same rendered DQ channel; the orchestrator writes the identical rows
    # to data_quality_warnings.csv after render.
    og_dq = ((dashboard.get("pulse") or {}).get("ogDQWarnings") or [])
    dashboard["dqWarnings"] = list(dq_warnings or []) + list(og_dq)
    # D-36: operator remediation summary — render-only metadata, never part
    # of the reconciliation aggregate set.
    dashboard["goalRemediationSummary"] = goal_remediation_summary
    html = generate_html(dashboard)
    out.write_text(html, encoding="utf-8")
    print(f"HTML dashboard written to: {repo_relative(out)}")
    return dashboard


def main():
    print("=" * 60)
    print("Onshore Operations — Monthly Goal Tracker v1.0")
    print("=" * 60)
    try:
        run()
    except (FileNotFoundError, ValueError) as e:
        print(f"ERROR: {e}")
        return
    print("Done.")


if __name__ == "__main__":
    main()
