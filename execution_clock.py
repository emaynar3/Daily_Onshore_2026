"""The single execution clock (CAP-WP0R-R1 / independent re-review finding 6).

Every execution-derived date and time in the build comes from HERE. No
production module may call `datetime.now()`, `date.today()` or any other
wall-clock primitive directly; gate `R1.30` enforces that by scanning the
production sources.

Why one clock
-------------
Before this module the build sampled the wall clock in nine independent places
(`Onshore_Monthly_Tracker` ×6, `orchestrator` ×1, `capacity_needed` ×2,
`exec_summary` ×1). Three consequences followed, all of them real:

  1. A build crossing midnight could stamp one artifact with today and the next
     with tomorrow, so a single "execution" had no single date.
  2. The determinism gate could only freeze ONE of those samples
     (`GENERATED_AT_OVERRIDE`, the HTML footer), so it was blind to every other
     execution-derived value — freshness labels, executive-summary date
     language, the Quality Radar `asOf`, the Quality Radar CSV
     effective/created/updated stamps.
  3. Nothing distinguished an execution-derived date from a SOURCE-derived date,
     so no gate could assert "only the clock moved".

Contract
--------
* An execution has exactly one clock. In an un-frozen process the wall clock is
  sampled ONCE, on first read, and latched for the life of the process. Repeat
  reads therefore cannot disagree with each other.
* The clock is injectable in-process (`set_execution_clock` / `frozen`) and
  out-of-process (the `CAP_EXECUTION_CLOCK` environment variable), so a
  determinism harness can pin it without editing production code.
* The allowlists below (`PAYLOAD_EXECUTION_DERIVED`,
  `ARTIFACT_EXECUTION_DERIVED`, `HTML_EXECUTION_DERIVED`) declare exactly which
  fields the clock is ALLOWED to move, and `PROTECTED_KPI_FIELDS` /
  `SOURCE_DERIVED_DATE_FIELDS` declare what it must never move. Gate `R1.32`
  re-runs the whole build on three different execution dates and fails on any
  change outside the allowlist.

Accepted stamp formats: ``YYYY-MM-DD HH:MM:SS``, ``YYYY-MM-DD HH:MM``,
``YYYY-MM-DDTHH:MM[:SS]`` and bare ``YYYY-MM-DD`` (midnight).
"""
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from datetime import date, datetime

import paths

#: Environment variable that pins the clock for an entire process. Used by the
#: cross-process determinism harness, which cannot reach module state.
ENV_VAR = "CAP_EXECUTION_CLOCK"

#: The rendered generation stamp format (metadata.generatedAt and the HTML
#: footer). Minute granularity — seconds were never displayed.
STAMP_FORMAT = "%Y-%m-%d %H:%M"

_ACCEPTED_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d",
)

# Explicit injection (in-process call or CAP_EXECUTION_CLOCK). None = not frozen.
_FROZEN: datetime | None = None
# Wall-clock sample, taken once per process so one execution has one clock.
_LATCHED: datetime | None = None


def parse_stamp(value: str | datetime | date) -> datetime:
    """Parse an injected clock value. Raises on an unusable value.

    A silently-ignored bad stamp would let a determinism run fall back to the
    wall clock and still report success, so this refuses rather than defaults.
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    text = str(value).strip()
    for fmt in _ACCEPTED_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError(
        f"{ENV_VAR}: unparseable execution clock {value!r}; expected one of "
        f"{', '.join(_ACCEPTED_FORMATS)}")


def _env_clock() -> datetime | None:
    raw = os.environ.get(ENV_VAR, "").strip()
    return parse_stamp(raw) if raw else None


def set_execution_clock(value: str | datetime | date | None) -> None:
    """Freeze the execution clock (None releases it back to the wall clock)."""
    global _FROZEN
    _FROZEN = None if value is None else parse_stamp(value)


def clear_execution_clock() -> None:
    """Release the frozen clock. The process latch is left intact."""
    set_execution_clock(None)


def reset_latch() -> None:
    """Drop the process wall-clock latch so the next read re-samples.

    Only for tests that deliberately exercise re-sampling; production never
    calls this, because an execution must not change its own clock mid-run.
    """
    global _LATCHED
    _LATCHED = None


def is_frozen() -> bool:
    return _FROZEN is not None


@contextmanager
def frozen(value: str | datetime | date):
    """Run a block under a pinned execution clock, restoring the prior state."""
    global _FROZEN
    previous = _FROZEN
    _FROZEN = parse_stamp(value)
    try:
        yield _FROZEN
    finally:
        _FROZEN = previous


def execution_now() -> datetime:
    """The one execution timestamp for this run."""
    global _LATCHED
    if _FROZEN is not None:
        return _FROZEN
    if _LATCHED is None:
        _LATCHED = _env_clock() or datetime.now()
    return _LATCHED


def execution_date() -> date:
    """The one execution DATE for this run."""
    return execution_now().date()


def execution_date_iso() -> str:
    """The one execution date as ``YYYY-MM-DD``."""
    return execution_date().isoformat()


def execution_stamp() -> str:
    """The rendered generation stamp, ``YYYY-MM-DD HH:MM``."""
    return execution_now().strftime(STAMP_FORMAT)


# Pin the environment override at import so a subprocess run is frozen from its
# very first read, including reads that happen during module import.
_FROZEN = _env_clock()


# --------------------------------------------------------------------------
# Governed generated artifacts and the execution-derived allowlist
# --------------------------------------------------------------------------
# GOVERNED_ARTIFACTS is the closed set of build outputs the determinism
# contract covers. It is derived from `paths` rather than hand-listed, so a new
# ROOT-parented output constant is governed the moment it is declared and
# cannot quietly escape the contract.
#
# Capture-governance artifacts are excluded on purpose: they are written only by
# an explicit `_baseline_capture_v3.py --write` re-pin, never by `run()`, so a
# build never produces them and comparing them would compare stale files. They
# are NOT unexamined: the capture manifest records the execution stamp in
# `Execution_Timestamp`, which is deliberately kept OUT of the Capture_ID
# preimage, and gates R1.22b and R1.32f prove the capture identity does not move
# when only the execution clock moves.
_NOT_BUILD_OUTPUTS = frozenset({
    "BASELINE_CAPTURE_MANIFEST_JSON",
    "BASELINE_CAPTURE_LEDGER_JSON",
    "CAP_KEY_ACCOUNT_MOVEMENT_CSV",
    "CAP_WP1_RECOVERY_FIXTURES_JSON",
    "CAP_VALIDATION_LOG",
    "CAP_GOVERNANCE_TRUTH_JSON",
})

# Inputs, documentation and directories live under ROOT too; only true build
# outputs belong to the determinism contract.
_STRUCTURAL = frozenset({"ROOT", "CODE_DIR", "DATA_DIR", "README_MD",
                         "BASELINE_CAPTURES_DIR"})


def governed_artifacts() -> list:
    """Every ROOT-parented generated artifact the determinism contract covers."""
    out = []
    for name in sorted(dir(paths)):
        if name.startswith("_") or name in _STRUCTURAL or name in _NOT_BUILD_OUTPUTS:
            continue
        value = getattr(paths, name)
        if not hasattr(value, "parent") or value.parent != paths.ROOT:
            continue
        if value.is_dir():
            continue
        out.append(value)
    return out


# --------------------------------------------------------------------------
# The execution-derived ALLOWLIST (independent re-review finding 6)
# --------------------------------------------------------------------------
# Comparison model. Every artifact and the dashboard payload are reduced to a
# flat map of FIELD ADDRESSES:
#
#   dict member                      parent.key
#   list member, keyed list          parent{key-value}.key
#   list member, positional list     parent[N].key   (compared as parent[].key)
#   CSV row                          file.csv{key-value}.Column
#
# A keyed address is stable under insertion, so a row that appears or vanishes
# shows up as exactly that address appearing or vanishing rather than shifting
# every later row. That is what makes a field-level allowlist meaningful here:
# the freshness battery ADDS rows on a stale-feed day, and a positional diff
# would report the whole tail as changed.
#
# Everything below is an address regex (fullmatch). If a field moves when ONLY
# the execution clock moved and its address is not listed here, gate R1.32
# fails: an execution date has leaked into a value that must be source-derived.

#: Lists whose members carry a stable identity, and the field(s) that form it.
PAYLOAD_LIST_KEYS: dict[str, tuple[str, ...]] = {
    "dqWarnings": ("source_file", "check"),
    # `id` is the caveat TRIGGER number (1..6), fixed per trigger in
    # exec_summary.evaluate_caveats — not an ordinal, so it is a real key.
    "execSummary.caveats": ("id",),
}

#: Dashboard-payload addresses the execution clock is allowed to move.
PAYLOAD_EXECUTION_DERIVED: tuple[str, ...] = (
    # The generation stamp itself.
    r"metadata\.generatedAt",
    # The calendar anchor the staleness layer measures against.
    r"capacityNeeded\.calendarTodayStr",
    # Feed AGE and the confidence that is a pure function of age. The snapshot
    # dates these ages are measured FROM are source-derived and are proven
    # unchanged by SOURCE_DERIVED_DATE_FIELDS below.
    r"capacityNeeded\.(coding|downstream)\[\]\.(stalenessDays|confidence)",
    r"(execSummary\.downstreamDemand|pulse\.ogDemandSummary)\.feedStalenessDays",
    # O-G queue verdicts degrade to Cannot Evaluate on a stale feed, so the
    # verdict, its reason, its confidence and the band shares all move with age.
    r"(execSummary\.downstreamDemand|pulse\.ogDemandSummary)\.verdict\."
    r"(verdict|reason|confidence|worstStream|evaluableShare)",
    r"(execSummary\.downstreamDemand|pulse\.ogDemandSummary)\.verdict\."
    r"bandShareByOpenQueue\..+",
    r"(execSummary\.downstreamDemand|pulse\.ogDemandSummary)\.verdict\.streams\."
    r"[^.]+\.(verdict|reason|confidence|stalenessDays|avgAge|pctOver20)",
    r"pulse\.(ogDemandComponents|ogTransparency)\[\]\.(verdict|verdictReason)",
    # Staleness caveats 1 (inventory age) and 2 (actuals age) fire off the
    # calendar anchor. Caveats 3-6 are source-derived and are NOT listed.
    r"execSummary\.caveats\{[12]\}\.(id|severity|text)",
    # The feed-freshness battery: these six checks compare a source date to the
    # execution date, so their rows appear, vanish and change with the clock.
    # Every other dqWarnings check is source-derived and is NOT listed.
    r"dqWarnings\{[^|]*\|(actuals_freshness|gamma_actuals_freshness"
    r"|coderqa_actuals_freshness|mrm_inventory_freshness"
    r"|gamma_inventory_freshness|CoderQA_inventory_freshness)\}\..+",
    # Future-date DQ flags: "this feed contains dates later than now" is a
    # statement about the execution date, not about the data. The measured
    # values these flags annotate are protected KPIs and cannot move.
    r"historical\.monthlyMix\.auditRows\[\]\.DQ_Status",
    r"historical\.monthlyMix\.(codingType|program)Rows\[\]\.values\."
    r"\d{4}-\d{2}\.dqStatus",
    r"historical\.monthlyMix\.months\[\]\.hasFutureDates",
    r"trends\.cards\[\]\.dqStatus",
    # CAP-WP1 Track B. The Capacity signal projection measures FEED AGE
    # against the execution clock, so a clock move legitimately changes:
    #   asOf                the calendar anchor the projection reports
    #   *.provenance.source_date  a snapshot date reconstructed as
    #                       (clock - stalenessDays); the staleness itself is
    #                       already allowlisted above
    #   evidence.freshness_days / strength   age, and the strength that is a
    #                       pure function of age
    #   signalClass / action / scope / sentence-bearing fields   a lane whose
    #                       evidence weakens with age moves from ALL_CLEAR to
    #                       FORECAST_UNCERTAINTY, which is the contract
    #                       working: an ageing feed must not keep asserting
    #                       an all-clear
    # The capacity VALUES themselves (residual, demand, capacity, required)
    # are source-derived and are deliberately NOT listed, so a clock move that
    # shifted a governed capacity number would still fail this gate.
    r"capacitySignal\.asOf",
    r"capacitySignal\.lanes\[\]\.[^.]+\.provenance\.source_date",
    r"capacitySignal\.aggregateResidual\.provenance\.source_date",
    r"capacitySignal\.demandBridge\..*provenance\.source_date",
    r"capacitySignal\.signals\[\]\.evidence\.(freshness_days|strength)",
    r"capacitySignal\.signals\[\]\.provenance\.source_date",
    r"capacitySignal\.signals\[\]\.observation\.provenance\.source_date",
    r"capacitySignal\.signals\[\]\.(signalClass|action|scope|horizonDays)",
    # CAP-WP2 Stages 5-6 — the calendar-year block. The SAME distinction is
    # drawn here and for the same reason: what moves with the clock is FEED
    # AGE and everything that is a pure function of it. Anything a leader
    # would quote as a business fact is source-derived and is deliberately
    # NOT listed, so a clock move that shifted one still fails R1.32.
    #
    #   feedStalenessDays / feedConfidence   age, and the governed feed
    #                       lexicon's grading of it (capacity_needed, D-12)
    #   evidence.freshness_days / strength   the same age on the signal
    #   horizonDays         days from the feed date to 31 Dec
    #   degradationReasons / state / observation.state   a projection that
    #                       goes stale must STOP publishing a number. At a
    #                       +51-day clock the feed passes the governed
    #                       staleness band and the card degrades to Cannot
    #                       Evaluate — which is the contract working, not a
    #                       number moving.
    #   projectedCharts / varianceVsGoal / volumeAtRisk / seasonality /
    #   requiredPerWorkingDayToGoal / paceIncreaseRequired
    #                       these VANISH (become null) on degradation. They
    #                       are listed because their ABSENCE is clock-driven;
    #                       R1.32c independently proves the 614 protected KPI
    #                       fields do not move, and none of these is one.
    r"calendarYear\.outcome\.projection\."
    r"(state|feedStalenessDays|feedConfidence|degradationReasons\[\]"
    r"|projectedCharts|varianceVsGoal|varianceVsGoalPct|volumeAtRisk"
    r"|requiredPerWorkingDayToGoal|paceIncreaseRequired)",
    r"calendarYear\.outcome\.projection\.seasonality.*",
    r"calendarYear\.outcome\.signal\.evidence\.(freshness_days|strength"
    r"|notes(\[\])?)",
    # The rate's DQ status carries FUTURE_DATE_PRESENT, which is a statement
    # about the execution date and not about the data — the same treatment
    # `trends.cards[].dqStatus` already has.
    r"calendarYear\.outcome\.projection\.rate\.dqStatus",
    # The per-lane confidences quoted on the coder-gap provenance are the
    # SAME values already allowlisted at `capacityNeeded.coding[].confidence`,
    # read rather than recomputed. They are listed at this second address for
    # the same reason and no other.
    r"calendarYear\.outcome\.projection\.coderGapProvenance\.lanes\[\]\."
    r"confidence",
    r"calendarYear\.outcome\.signal\.(horizonDays|action|variance"
    r"|varianceCanonical|varianceState|bindingConstraint)",
    r"calendarYear\.outcome\.signal\.observation\.(state|value|canonical)",
    r"calendarYear\.outcome\.signal\.observation\.provenance\.method",
    r"calendarYear\.outcome\.signal\.provenance\.method",
    # The context strip READS the payload, so any allowlisted field it mirrors
    # arrives here too. It derives nothing of its own — that is the strip's
    # whole contract — so these are the same fields already registered above,
    # observed at a second address.
    r"calendarYear\.contextStrip\.components\[\]\.valuesByPath\..*",
    r"capacitySignal\.signals\[\]\.(variance|varianceCanonical|varianceState)",
    r"capacitySignal\.signals\[\]\.(bindingConstraint|impact|owner)",
    r"capacitySignal\.signals\[\]\.observation\..+",
    r"capacitySignal\.signals\[\]\.(readiness|reference|constraintDate)\..*",
    r"capacitySignal\.signals\[\]",
    r"capacitySignal\.horizonWorkingDays",
    r"capacitySignal\.coverage\..+",
    r"capacitySignal\.structurallyConstrained.*",
    r"capacitySignal\.signals\[\]\.evidence\..+",
    r"capacitySignal\.signals\[\]\.provenance\..+",
    r"capacitySignal\.signals\[\]\.scenarioDependency.*",
    r"capacitySignal\.signals\[\]\.reference.*",
)

#: Protected KPIs. These are the published business numbers; the execution
#: clock must NEVER move one. Gate R1.32 asserts this directly instead of
#: relying on the allowlist to be complete by omission.
PROTECTED_KPI_FIELDS: tuple[str, ...] = (
    r"ytdSummary\.(totalCharts|totalHours|avgCPH)",
    r"quarter\.(key|goal|goalState|actual|cph)",
    r"quarter\.monthSummary\[\]\.(monthKey|label|goal|actual|pct|isPast|isCurrent)",
    r"months\[\]\.monthKey",
    r"months\[\]\.pace\."
    r"(mtdActual|goal|goalState|projected|remaining|pctComplete|dailyRate)",
    r"months\[\]\.dailyEntries\[\]\.(date|volume|cumulative|dailyCPH|cphMTD)",
    r"historical\.(goalSetActual|goalSetGoal|goalSetAttainPct|dataMonthCount)",
    r"historical\.monthlyMix\.months\[\]\.totalCharts",
    r"historical\.monthlyMix\.auditRows\[\]\."
    r"(Charts|Monthly_Total_Charts|Mix_Percentage)",
    r"historical\.monthlyMix\.(codingType|program)Rows\[\]\.values\."
    r"\d{4}-\d{2}\.(charts|monthlyTotalCharts|mixPercentage)",
)

#: Source-derived dates. Each is a fact about the DATA and must be identical
#: under any execution clock. `dataThrough` in particular is the value the
#: rendered footer prints next to the generation stamp.
SOURCE_DERIVED_DATE_FIELDS: tuple[str, ...] = (
    r"metadata\.(dataThrough|currentMonth|quarterKey)",
    r"historical\.(displayStartMonth|displayEndMonth)",
    r"historical\.monthlyMix\.months\[\]\."
    r"(monthStart|monthEnd|latestAvailableDate)",
    r"historical\.monthlyMix\.auditRows\[\]\."
    r"(Month_Start|Month_End|Latest_Available_Date)",
    r"(execSummary\.downstreamDemand|pulse\.ogDemandSummary)\.feedSnapshot",
    r"(execSummary\.downstreamDemand|pulse\.ogDemandSummary)\.verdict\."
    r"streams\.[^.]+\.snapshot",
    r"pulse\.(ogDemandComponents|ogTransparency)\[\]\.feedMax",
    r"(pulse|keyAccounts)\.metadata\.inventorySnapshot",
    r"pulse\.inventoryExpectations\.snapshot\.date",
    r"qa\.inventory\.(snapshotDate|coderqaSnapshotDate)",
)

#: Per-artifact key columns for CSV comparison. An artifact without an entry is
#: compared positionally, which is correct for artifacts whose row membership
#: is fixed.
# Keys are derived from the governed `paths` constants, never re-typed as
# literals: the row-key contract cannot drift from the artifact it describes,
# and no bare artifact path enters this module (smoke gate 6.5.D).
CSV_ROW_KEYS: dict[str, tuple[str, ...]] = {
    paths.DATA_QUALITY_WARNINGS.name: ("source_file", "check"),
    paths.QUALITY_EXCEPTIONS_CSV.name: ("Exception_ID",),
    paths.QUALITY_DIMENSION_EXCEPTIONS_CSV.name: ("Exception_ID",),
    paths.HISTORICAL_MONTHLY_MIX_CSV.name: ("Month", "Mix_Dimension",
                                            "Mix_Category"),
    paths.HISTORICAL_TREND_CARD_VALIDATION_CSV.name: ("Metric",),
}

#: Generated-artifact addresses the execution clock is allowed to move.
ARTIFACT_EXECUTION_DERIVED: tuple[str, ...] = (
    # Quality Radar as-of stamp and the effective/created/updated dates it
    # drives. The QA snapshot hash and every measured value are NOT listed.
    r"quality_source_profile\.json\.asOf",
    r"quality_(exceptions|dimension_exceptions)\.csv\{[^}]*\}\."
    r"(Effective_Date|Created_At|Last_Updated_At)",
    # Feed-freshness battery rows (same six checks as the payload).
    r"data_quality_warnings\.csv\{[^|]*\|(actuals_freshness"
    r"|gamma_actuals_freshness|coderqa_actuals_freshness"
    r"|mrm_inventory_freshness|gamma_inventory_freshness"
    r"|CoderQA_inventory_freshness)\}\..+",
    # Future-date DQ flags in the analysis exports.
    r"historical_monthly_mix\.csv\{[^}]*\}\.DQ_Status",
    r"historical_trend_card_validation\.csv\{[^}]*\}\.DQ_Status",
)

#: Rendered-HTML text nodes the execution clock is allowed to move. The HTML is
#: compared as an ordered sequence of visible text nodes; every node that is
#: added, removed or changed must match one of these. Nothing is stripped or
#: normalised away first, so an unlisted change cannot hide.
# The feed names the freshness battery can name in a detail line, taken from the
# governed constants so no bare artifact path is re-typed here (gate 6.5.D) and
# only a REAL feed name is accepted — an arbitrary comma-separated-values
# file name appearing in the render would not be allowlisted.
_FEED_FILE_NAMES = "|".join(re.escape(p.name) for p in (
    paths.DAILY_ONSHORE_CSV, paths.DAILY_GAMMA_CSV, paths.DAILY_CODERQA_CSV,
    paths.INVENTORY_MRM_CSV, paths.INVENTORY_GAMMA_CSV,
    paths.INVENTORY_CODERQA_CSV, paths.QUARTERLY_GOALS_CSV,
))

HTML_EXECUTION_DERIVED: tuple[str, ...] = (
    # CAP-WP1 Track B — the Capacity Signal tab. Its freshness line, evidence
    # strength and the signal wording that follows from ageing evidence all
    # move with the clock BY DESIGN: a feed that ages must stop asserting an
    # all-clear. The capacity NUMBERS (residual, demand, capacity, required)
    # are source-derived and are deliberately not listed, so a clock move that
    # shifted a governed capacity figure would still fail R1.32e.
    # U-A2 removed the node that stood here: `Data as of <date> (final).`
    # Its presence in THIS list was the defect in miniature — the Capacity
    # strip's date was declared execution-derived because it genuinely was
    # the execution date, rendered to a leader as the data's as-of date.
    #
    # The strip now renders `Data through <projection asOf>` beside a
    # separate `Generated <build stamp>` cell. The build stamp is matched by
    # the `Generated ...` pattern below. `Data through ...` is deliberately
    # NOT declared here, for the same reason the footer's copy of it is not:
    # once N-A4 lands the real feed maximum, that value is SOURCE-derived and
    # must not move with the clock. Leaving it undeclared is what makes this
    # registry enforce N-A4 rather than merely tolerate it.
    r"(STRONG|ADEQUATE|WEAK|INSUFFICIENT)",
    r"(READY|PARTIALLY_READY|NOT_READY)",
    r".*: evidence (STRONG|ADEQUATE|WEAK|INSUFFICIENT), readiness "
    r"(READY|PARTIALLY_READY|NOT_READY).*",
    r".*: the demand or capacity model has a material limitation.*",
    r".*: capacity exceeds modeled demand by .*",
    r".*: modeled demand (exceeds|is projected to exceed) effective capacity.*",
    r".*: volume is measurable, but no approved volume goal.*",
    r"(resolve the underlying data gap|add capacity to this lane"
    r"|set the volume goal for this period|none required"
    r"|reallocate capacity between lanes)",
    r"(Portfolio volume|[A-Za-z&% ]+ (coders|resources))",
    r"(Action required|Attention required|Evidence limited|Readiness limited"
    r"|No action required|Depends on an unapproved adjustment)",
    r"(no approved volume goal|no governed materiality threshold"
    r"|no named owner|evidential strength is (WEAK|INSUFFICIENT)|none)",
    r"Bottom line\.",
    r"(No capacity issue currently requires executive action.*"
    r"|Capacity cannot be assessed.*|.*owner not assigned.*)",
    r"(No segment is constrained on the available data\."
    r"|No segment-level capacity conclusion is available for this scope\."
    r"|Constrained segments: .*)",
    r"Covers .*",
    # Tier 3 audit-table cells. The class, the value state, the evidence and
    # readiness levels and the derivation label all follow from feed age. The
    # audit table is sorted by SCOPE, not by rank, so its row order does not
    # move; only these cells do.
    r"(CURRENT_SHORTFALL|PROJECTED_SHORTFALL|THRESHOLD_APPROACH"
    r"|RECOVERY_DEPENDENCY|STRUCTURAL_IMBALANCE|GOAL_READINESS_GAP"
    r"|FORECAST_UNCERTAINTY|RECONCILIATION_GAP|COVERAGE_BLIND_SPOT"
    r"|ALL_CLEAR)",
    r"(OBSERVED|PROVISIONAL|ZERO|MISSING|UNSET|UNSOURCED|NOT_APPLICABLE"
    r"|NOT_CALCULABLE)",
    r"(derived|remaining demand / working days / \(CPH x hours per day\))",
    # CAP-WP2 §7.8 — the outcome card. Its whole body appears and disappears
    # with the projection's state: at a stale clock the card degrades to
    # Cannot Evaluate and every sentence below is replaced by the refusal and
    # its reasons. The card's NUMBERS are source-derived; what the clock moves
    # is whether they are published at all.
    # The generation stamp, in the footer AND (U-A2) in the Capacity strip's
    # Build cell. `Data through <date>` sits in the same footer line and is
    # source-derived, so it is deliberately NOT matched here.
    #
    # R1.32e: the trailing text is OPTIONAL. The footer stamp carries a
    # suffix and matched; the strip renders a BARE `Generated <ts>` and did
    # not, because the pattern required a space plus something after it. This
    # is not a loosening -- the literal `Generated ` and the full timestamp
    # shape are still anchored, and fullmatch still applies. It only stops
    # the registry from depending on a suffix that was never part of what
    # made the node a build stamp.
    r"Generated \d{4}-\d{2}-\d{2} \d{2}:\d{2}.*",
    # Feed-freshness battery: the count, the per-feed detail lines and the
    # bullet/file-name nodes that only exist when a feed is past its target.
    #
    # U-A1 re-declaration. The banner now BRANCHES on which feed classes are
    # stale, so both the headline and the body move with the clock: far
    # enough forward and a coding feed crosses its threshold, at which point
    # the page must stop claiming production is current. Both sides of that
    # branch are declared here, which is what makes the flip an authorized
    # clock effect rather than an unregistered copy change.
    r"Coding production (data is current through \d{4}-\d{2}-\d{2}"
    r"|feeds are past the freshness target)\.",
    r"\d+ (coding production|QA / inventory) feeds? "
    r".*past the freshness target.*",
    r"No feed is past its freshness target\.",
    # The disclosure's own label. U-A1 made the Feed details expander
    # CONDITIONAL -- it is omitted when no freshness probe fired, so an empty
    # expander never invites a reader to look for evidence that is not there.
    # That makes its presence clock-derived: push the clock far enough and
    # feeds cross their thresholds and the section appears. The label is a
    # static string; what moves is whether it exists.
    r"Feed details",
    r"— latest .* is \d+ days old vs run date \d{4}-\d{2}-\d{2} "
    r"\(threshold \d+ days\)",
    r"•",
    rf"({_FEED_FILE_NAMES})",
    # Staleness caveats 1 and 2.
    r"Confidence Caveats \(\d+\)",
    r"• Inventory data \d+ days old .*",
    r"• Daily actuals through \d{4}-\d{2}-\d{2} .*",
    # Measured feed age wherever it is rendered.
    r"\(we do not rate downstream health on stale data; the queue feed is "
    r"\d+ days old\)\.",
    r"\d+ days old \(snapshot \d{4}-\d{2}-\d{2}\)\.",
    r"\d+ days? (old|ahead of run date)",
    # O-G pipeline health. Past the 45-day gray threshold the verdict degrades
    # to Cannot Evaluate and the scored block is REPLACED by the stale-feed
    # safeguard explanation, so both the verdict labels and the explanation copy
    # move with the clock. Every literal below is pinned: a copy change fails
    # this gate and must be re-declared, which is the intended behaviour.
    r"(PercentQA|N&U): (snapshot .* is dated after run date .*"
    r"|inventory feed \d+d stale .*)",
    r"worst-of streams → (PercentQA|N&U): open queue .*",
    r"E2E cascade health: .* \(.*\)\.",
    r"(On Track|On track|on track|Cannot Evaluate|Tight|At risk|At Risk)",
    r"(Not scored yet|not scored yet — by design)",
    r"Pipeline health: intentionally not scored \(safeguard\)",
    r"A deliberate Trust-First safeguard, not a missing metric — we decline to "
    r"rate downstream health on stale data rather than show a misleading "
    r"score\.",
    r"Stale feed:",
    r"downstream QA queue \(open-inventory snapshot\)\.",
    r"How stale:",
    r"Refresh needed:",
    r"a queue snapshot within 45 days\.",
    r"Once fresh:",
    r"pipeline health scores On track / Tight / At risk from the open queue "
    r"aging\.",
    r"\.",                                              # bare full stop node
    r"(High|Medium|Low)",                                # confidence chips
)


#: HTML REGIONS whose very PRESENCE is execution-derived, declared by the id on
#: their `<section>`.
#:
#: WHY A REGION AND NOT A LIST OF NODES. `HTML_EXECUTION_DERIVED` matches text
#: nodes by content, which can say "this wording may change" but cannot say
#: "this node is published at one clock and absent at another, and its VALUE is
#: source-derived either way". The §7.8 outcome card is exactly that: it
#: degrades WHOLESALE to Cannot Evaluate once the feed passes the governed
#: staleness band, so every sentence and figure in it appears and disappears
#: with the clock while none of the figures is itself clock-derived.
#:
#: Registering the numbers as node patterns would have been the easy route and
#: is the wrong one — `14,333,119` and `1,596` would then be allowlisted
#: ANYWHERE in the document, so a genuine clock-driven move of a governed
#: capacity figure elsewhere would pass unnoticed. A region declaration is
#: strictly narrower: this one section is exempt from node-level comparison,
#: every other section stays fully checked, and the exemption is visible here
#: rather than buried in a regex that happens to match a number.
#:
#: NOT LISTED, deliberately: the §7.5 reconciliation card (`cap-cy-recon-h`),
#: the downstream lanes (`cap-cy-down-h`), the Informed_Audit lane
#: (`cap-cy-ia-h`) and the §4.2 strip (`cap-cy-strip-h`). None of those depends
#: on the execution clock, so a clock move that touched any of them must still
#: fail R1.32e — which is the property this whole register exists to keep.
HTML_EXECUTION_DERIVED_REGIONS: tuple[str, ...] = (
    "cap-cy-out-h",          # CAP-WP2 §7.8 — the outcome card
)
