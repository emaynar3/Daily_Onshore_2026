"""Quality Radar — source foundation and canonical metrics (QR-WP1).

Implements sections B, C and O of
`QUALITY_RADAR_EXECUTIVE_SEMANTIC_ARCHITECTURE.md`.

Governing rules this module enforces, in the architecture's own terms:

- The canonical atomic input is the **validated source result cell**:
  `Source x Coding Type x Client x Project Year x Segment x Review Type x
  Reporting Month`. Every published number aggregates counts from these cells.
- **No row percentage participates in an aggregate** (QR-INV-09). The source
  `% Accuracy` / `% Completeness` fields are reconciliation references only.
- **Accuracy and Completeness are independent facts** (QR-INV-10). Each carries
  its own eligible population, denominator, standard and support state. One
  metric being unavailable never suppresses or contaminates the other. The live
  PARAMOUNT PY2025 IOA cell proves this: its Accuracy denominator is 0 while its
  Completeness is independently evaluable at 0.0000.
- **Missing evidence is not zero.** A zero denominator yields an explicit
  support state, never a 0% or 100% rate.
- Counts are exact integers; no intermediate percentage rounding. Rendered
  values never feed downstream calculation.

Policy position (architecture section Q): QR-D01 and QR-D02 — approval of the
two component formulas — are `Pending validation`. This module therefore marks
its metric outputs with an explicit authorization state rather than asserting
them as approved business facts. The arithmetic is implemented and fully
reconciled; only the *business* authorization is outstanding, exactly as the
architecture requires.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
from collections import Counter, defaultdict
from pathlib import Path

import paths

# --------------------------------------------------------------------------
# Canonical grain and vocabulary
# --------------------------------------------------------------------------

# Section C — canonical atomic input grain. Order is the deterministic sort key
# for every artifact this module emits.
CANONICAL_KEY_FIELDS = (
    "Source", "Coding_Type", "Client", "Project_Year",
    "Segment", "Review_Type", "Month",
)

# External source column names. `STD` is the SOURCE's abbreviation for
# **Season to Date**; it is retained here only because the external schema uses
# it. Nothing downstream of the translation boundary may carry this spelling.
SRC_STD_ACCURACY = "STD % Accuracy"
SRC_STD_COMPLETENESS = "STD % Completeness"

# The documented external -> internal mapping, asserted by the semantic tests.
SEASON_TO_DATE_TRANSLATION = {
    SRC_STD_ACCURACY: "season_to_date_accuracy",
    SRC_STD_COMPLETENESS: "season_to_date_completeness",
}

# The grain at which the source computes its season-to-date figures, confirmed
# empirically against the pinned extract (64/64 groups exact, both metrics).
SEASON_TO_DATE_SOURCE_GRAIN = ("Client", "Source")

# The `STD %` columns are NOT required. They are ignored by contract (decision
# 10) and season to date is derived from components, so demanding them made an
# ignored column load-bearing: dropping them upstream returned zero cells under
# a P0 `missing_required_field` and emptied twelve artifacts. They are still
# RECONCILED against the derivation while the source carries them --
# `verify_season_to_date_translation` -- and their eventual absence is a
# non-event, which is what decision 10 always said it would be.
# `% Accuracy` / `% Completeness` are NOT required either, for the same reason
# as the STD columns: they are RECONCILIATION REFERENCES, never inputs. Every
# published rate is recomputed from the four counts (QR-INV-09), so a rate
# column that disappears upstream costs the build nothing. While they are
# present QR-INV-04 still checks them against the recomputation; when they are
# absent there is simply nothing to cross-check, which is a smaller claim
# honestly made rather than a failed one.
#
# The GRAIN columns stay required. `Coding_Type` and `Project_Year` are part of
# the canonical key, and in the live extract dropping them collides 92 and 14
# rows respectively onto keys already in use -- QR-INV-01 would block them as
# duplicates rather than merge them, which is correct and is why this must fail
# loudly at the schema instead of quietly at the cell.
REQUIRED_SOURCE_FIELDS = CANONICAL_KEY_FIELDS + (
    "Total_Valid", "Total_Accuracy_Den", "Total_Missed", "Total_Completeness_Den",
)


METRIC_ACCURACY = "Accuracy"
METRIC_COMPLETENESS = "Completeness"
METRICS = (METRIC_ACCURACY, METRIC_COMPLETENESS)


# ==========================================================================
# THE ADAPTER — the only code that knows the extract's column names (D-75)
# ==========================================================================
#
# Everything downstream reads a CANONICAL RECORD. The extract's shape is an
# upstream decision that changes on its own schedule, so the build targets the
# canonical record and this one function absorbs the difference. The extract as
# it stands today and the extract after the pending rebuild both normalize here
# with no change below this line.
#
# `_OPTIONAL` columns are read WHEN PRESENT and degrade to a stated default when
# absent -- never inferred, never fabricated.

#: raw column -> canonical field. THE column-name boundary.
SOURCE_COLUMN_MAP = {
    "Source":                   "qa_method",
    "Client":                   "client",
    "Segment":                  "segment",
    "Review_Type":              "review_type",
    "Coding_Type":              "coding_type",
    "Month":                    "month",
    "Vendor":                   "vendor",
    "Project_Year":             "project_year",
    "Total_Valid":              "valid",
    "Total_Accuracy_Den":       "accuracy_den",
    "Total_Missed":             "missed",
    "Total_Completeness_Den":   "completeness_den",
}

CANONICAL_RECORD_FIELDS = (
    "qa_method", "client", "segment", "review_type", "coding_type", "month",
    "vendor", "project_year", "valid", "accuracy_den", "missed",
    "completeness_den",
)

#: Absent or unparseable -> the build FAILS LOUDLY. No default, no coercion.
ADAPTER_REQUIRED_COLUMNS = (
    "Source", "Client", "Segment", "Review_Type", "Month",
    "Total_Valid", "Total_Accuracy_Den", "Total_Missed", "Total_Completeness_Den",
)

#: Read when present, defaulted (never inferred) when absent.
ADAPTER_OPTIONAL_COLUMNS = ("Coding_Type", "Vendor", "Project_Year")

# Vendor is DEGRADED, never fabricated. With no `Vendor` column the extract
# cannot say who performed the review, so no vendor filter is applied and the
# page must not claim MRM coverage. Inferring it from Source, Coding_Type or
# client name would be a guess presented as provenance.
VENDOR_UNKNOWN = "UNKNOWN"

# The single project-year value carried when the source has no `Project_Year`
# column. Every rule below holds unchanged: one cohort trivially shares itself,
# so direction is publishable and no comparison can straddle a boundary.
PROJECT_YEAR_UNKNOWN = "UNKNOWN"

# `STD % ...` is IGNORED BY CONTRACT, present or not (decision 10). Season-to-
# date is always derived from components at the scope being rendered, so these
# columns are never read. Their presence is recorded in the run manifest as an
# informational note, which makes the eventual upstream removal a visible
# non-event rather than a silent one.
IGNORED_SOURCE_COLUMNS = (SRC_STD_ACCURACY, SRC_STD_COMPLETENESS)


class SourceContractError(ValueError):
    """The extract does not satisfy the canonical source contract."""


def adapt_row(raw: dict, *, row_number: int, source: str) -> dict:
    """Normalize ONE raw extract row into a canonical record.

    Fails loudly on a missing or unparseable required column: a QA rate built on
    a silently-zeroed denominator is worse than no rate at all.
    """
    missing = [c for c in ADAPTER_REQUIRED_COLUMNS if c not in raw]
    if missing:
        raise SourceContractError(
            f"{source} row {row_number}: required column(s) {missing} absent. "
            f"The canonical record cannot be built and no figure derived from "
            f"it may be published.")

    record = {}
    for column in ("Source", "Client", "Segment", "Review_Type", "Month"):
        value = (raw.get(column) or "").strip()
        if not value:
            raise SourceContractError(
                f"{source} row {row_number}: required column {column!r} is "
                f"empty; the grain is not identifiable")
        record[SOURCE_COLUMN_MAP[column]] = value

    for column in ("Total_Valid", "Total_Accuracy_Den", "Total_Missed",
                   "Total_Completeness_Den"):
        parsed, reason = _parse_int(raw.get(column))
        if parsed is None:
            raise SourceContractError(
                f"{source} row {row_number}: required column {column!r} carries "
                f"{raw.get(column)!r} ({reason}), which is not a whole count")
        record[SOURCE_COLUMN_MAP[column]] = parsed

    record["coding_type"] = (raw.get("Coding_Type") or "").strip()
    # Degrade, do not fabricate.
    record["vendor"] = (raw.get("Vendor") or "").strip() or VENDOR_UNKNOWN
    record["project_year"] = ((raw.get("Project_Year") or "").strip()
                              or PROJECT_YEAR_UNKNOWN)
    return record


def vendor_identified(records) -> bool:
    """True when the source names a vendor for at least one record.

    Drives the page's vendor statement. When this is False the figures cover the
    WHOLE extract and no MRM claim may be made -- see decision 16.
    """
    return any(r["vendor"] != VENDOR_UNKNOWN for r in records)


def observed_values(records, field: str) -> list:
    """Every distinct value of `field`, sorted deterministically.

    Domains are DERIVED, never hardcoded (decision 17), so a new segment,
    vendor or QA method appears on the page with no code change -- displayed,
    never dropped, never silently zero.
    """
    return sorted({r[field] for r in records if r.get(field) not in (None, "")})


# ==========================================================================
# THE TARGET REGISTRY (D-75)
# ==========================================================================
#
# A LOOKUP, not a constant. A scope with no matching entry carries NO target and
# NO verdict: it renders its rate, denominator and movement as information only,
# explicitly labelled as having no target. It never inherits 95. That is how
# MCAID (85%, informational first) and Episource arrive later without a rewrite,
# and adding one is a decision record rather than a code edit.
#
# `None` in a key position is a WILDCARD. Entries are matched most-specific
# first, so a later narrow entry always beats a broad one.

TARGET_BASIS_OPERATIONAL = "OPERATIONAL"
TARGET_AUTHORITY_EXEC_SPONSOR = "Executive Sponsor"

#: (metric, segment, vendor, qa_method) -> target
TARGET_REGISTRY = (
    {
        "metric": METRIC_ACCURACY,
        "segment": "MCARE", "vendor": None, "qa_method": None,
        "target": 0.95,
        "basis": TARGET_BASIS_OPERATIONAL,
        "authority": TARGET_AUTHORITY_EXEC_SPONSOR,
        "effective_from": "2026-01-01", "effective_to": None,
        "decision": "D-75",
    },
    {
        "metric": METRIC_COMPLETENESS,
        "segment": "MCARE", "vendor": None, "qa_method": None,
        "target": 0.95,
        "basis": TARGET_BASIS_OPERATIONAL,
        "authority": TARGET_AUTHORITY_EXEC_SPONSOR,
        "effective_from": "2026-01-01", "effective_to": None,
        "decision": "D-75",
    },
    # D-90 (2026-08-05): the D-87 scope expansion put MCAID and ACA — 73% of
    # denominator volume — on the page with no governing target. These are
    # VH's standing operational goals (Executive Sponsor), effective-dated to
    # match MCARE so every displayed month has a governing target. MCAID
    # completeness is 90%, not 95%; everything else shares the MCARE 95%.
    {
        "metric": METRIC_ACCURACY,
        "segment": "MCAID", "vendor": None, "qa_method": None,
        "target": 0.95,
        "basis": TARGET_BASIS_OPERATIONAL,
        "authority": TARGET_AUTHORITY_EXEC_SPONSOR,
        "effective_from": "2026-01-01", "effective_to": None,
        "decision": "D-90",
    },
    {
        "metric": METRIC_COMPLETENESS,
        "segment": "MCAID", "vendor": None, "qa_method": None,
        "target": 0.90,
        "basis": TARGET_BASIS_OPERATIONAL,
        "authority": TARGET_AUTHORITY_EXEC_SPONSOR,
        "effective_from": "2026-01-01", "effective_to": None,
        "decision": "D-90",
    },
    {
        "metric": METRIC_ACCURACY,
        "segment": "ACA", "vendor": None, "qa_method": None,
        "target": 0.95,
        "basis": TARGET_BASIS_OPERATIONAL,
        "authority": TARGET_AUTHORITY_EXEC_SPONSOR,
        "effective_from": "2026-01-01", "effective_to": None,
        "decision": "D-90",
    },
    {
        "metric": METRIC_COMPLETENESS,
        "segment": "ACA", "vendor": None, "qa_method": None,
        "target": 0.95,
        "basis": TARGET_BASIS_OPERATIONAL,
        "authority": TARGET_AUTHORITY_EXEC_SPONSOR,
        "effective_from": "2026-01-01", "effective_to": None,
        "decision": "D-90",
    },
)


def resolve_target(metric: str, *, segment, vendor, qa_method, as_of: str):
    """The registry entry governing this scope, or None when none does.

    None means NO TARGET AND NO VERDICT -- the caller must render the scope as
    information only. It must never substitute a default.
    """
    matches = []
    for entry in TARGET_REGISTRY:
        if entry["metric"] != metric:
            continue
        if entry["effective_from"] and as_of < entry["effective_from"]:
            continue
        if entry["effective_to"] and as_of > entry["effective_to"]:
            continue
        specificity = 0
        for key, value in (("segment", segment), ("vendor", vendor),
                           ("qa_method", qa_method)):
            if entry[key] is None:
                continue            # wildcard: matches anything, adds no weight
            if entry[key] != value:
                break
            specificity += 1
        else:
            matches.append((specificity, entry))
    if not matches:
        return None
    # Most specific wins; ties are impossible to order meaningfully, so a tie is
    # a registry defect rather than something to resolve silently.
    best = max(m[0] for m in matches)
    tied = [e for s, e in matches if s == best]
    if len(tied) > 1:
        raise SourceContractError(
            f"target registry is ambiguous for metric={metric!r} "
            f"segment={segment!r} vendor={vendor!r} qa_method={qa_method!r}: "
            f"{len(tied)} entries match at equal specificity")
    return tied[0]


# ==========================================================================
# THE SCOPE ENGINE — position, direction, shortfall (D-75)
# ==========================================================================
#
# Three layers, deliberately separate (decision 4):
#   target        -> the verdict
#   season-to-date-> the season context
#   month-over-month -> the direction
#
# A scope that fails a floor is rendered with the floor stated, never blank and
# never zero. Absence is a fact about our evidence, not about their quality.

#: Season denominator below which no rate is published (decision 5).
POSITION_FLOOR_UNITS = 200

#: Closed months required before any movement claim (decision 6). Roughly ten
#: reviews per business day, so a month under the floor is a staffing artefact
#: rather than a quality signal.
DIRECTION_FLOOR_MONTHS = 3

#: A crossing must HOLD this many consecutive closed months (decision 13).
#: Without it the lead insight rewrites itself most months with nothing having
#: changed -- OptumHealth's accuracy oscillates across the target three times.
CROSSING_HOLD_MONTHS = 2

FLOOR_BELOW_POSITION = "BELOW_POSITION_FLOOR"
FLOOR_BELOW_DIRECTION = "BELOW_DIRECTION_FLOOR"
DIRECTION_SPANS_PROJECT_YEARS = "SPANS_PROJECT_YEARS"


def metric_components(record: dict, metric: str) -> tuple:
    """(numerator, denominator) for `metric` on ONE canonical record.

    Completeness passes are DERIVED as denominator - missed; the extract does
    not carry a completeness numerator of its own.
    """
    if metric == METRIC_ACCURACY:
        return record["valid"], record["accuracy_den"]
    if metric == METRIC_COMPLETENESS:
        return (record["completeness_den"] - record["missed"],
                record["completeness_den"])
    raise ValueError(f"unknown metric {metric!r}")


def season_to_date(records, metric: str) -> dict:
    """Denominator-weighted season-to-date over `records`.

    ALWAYS derived from components at the scope being rendered (decision 10).
    Never an average of monthly percentages -- that would weight a 40-unit month
    equally with a 40,000-unit one -- and never read from the source's `STD %`
    columns, which are ignored by contract whether present or not.
    """
    numerator = denominator = 0
    for record in records:
        n, d = metric_components(record, metric)
        numerator += n
        denominator += d
    return {
        "numerator": numerator,
        "denominator": denominator,
        # A zero denominator is UNAVAILABLE, never a zero rate.
        "rate": (numerator / denominator) if denominator else None,
        "evaluable": denominator > 0,
    }


def units_short(target: float, numerator: int, denominator: int) -> int:
    """Reviewed units by which a scope falls short of `target`.

    THE RANKING KEY (decision 7) -- not percentage gap, because a 0.5 pp gap on
    100,000 units is a larger operational problem than a 9 pp gap on 200.

    Clamped at zero per scope, so an above-target scope never offsets a
    below-target one. Group shortfalls therefore EXCEED the enterprise figure
    (1,252 vs 1,071 accuracy units); that is correct and intentional, and must
    be stated wherever both appear or it reads as a reconciliation failure.
    """
    if denominator <= 0:
        return 0
    required = math.ceil(target * denominator)
    return max(0, required - numerator)


def closed_months(records, provisional=None) -> list:
    """Observed months excluding the PROVISIONAL one.

    The provisional month is excluded from every verdict and movement claim; it
    still renders in the monthly series, drawn hollow.

    With no `provisional` given, the LATEST observed month is taken to be it --
    the right rule when the caller holds the whole extract. A caller that has
    already removed the provisional month names it instead, so this does not go
    on to drop a second and genuinely closed month.
    """
    months = sorted({r["month"] for r in records})
    if provisional is None:
        return months[:-1] if months else []
    return [m for m in months if m != provisional]


def eligible_months(records, metric: str, *, months=None,
                    provisional=None) -> list:
    """Closed months whose OWN denominator clears the position floor.

    A month under the floor cannot contribute to a movement claim even when the
    season total clears it -- decision 6 floors each month independently.
    """
    by_month = {}
    for record in records:
        by_month.setdefault(record["month"], []).append(record)
    universe = (months if months is not None
                else closed_months(records, provisional))
    out = []
    for month in universe:
        rows = by_month.get(month, [])
        if not rows:
            continue
        if season_to_date(rows, metric)["denominator"] >= POSITION_FLOOR_UNITS:
            out.append(month)
    return out


def direction_cohort(records, metric: str, *, provisional=None):
    """The project year a movement claim may describe, or None.

    Position may span project years -- it is a true statement about the units
    actually reviewed. DIRECTION may not (decision 9): when a scope's population
    is substituted from one cohort to the next mid-season, the blended rate moves
    for reasons that are not quality, so a comparison across the boundary
    measures the substitution rather than the work.

    Where a scope qualifies in MORE THAN ONE project year -- today Aetna and UHC
    each do -- exactly one direction is published: the year holding that scope's
    most recent eligible month, labelled with the cohort it describes. Never two
    arrows for one scope, and never a merge of them.

    Guarding the CLAIM rather than filtering the DATA is what makes this hold
    whatever season structure a segment turns out to have.
    """
    by_year = {}
    for record in records:
        by_year.setdefault(record["project_year"], []).append(record)

    qualifying = {}
    for year, rows in by_year.items():
        months = eligible_months(rows, metric, provisional=provisional)
        if len(months) >= DIRECTION_FLOOR_MONTHS:
            qualifying[year] = months
    if not qualifying:
        return None
    # Most recent eligible month wins; the year label travels with the claim.
    return max(qualifying, key=lambda y: (qualifying[y][-1], y))


def monthly_series(records, metric: str, project_year=None) -> list:
    """Per-month components for `metric`, ascending, one project year if given."""
    rows = [r for r in records
            if project_year is None or r["project_year"] == project_year]
    by_month = {}
    for record in rows:
        by_month.setdefault(record["month"], []).append(record)
    return [dict(month=month, **season_to_date(by_month[month], metric))
            for month in sorted(by_month)]


#: Gap bands for the client-group matrix (band 2). Colour encodes the BANDED
#: gap, never a binary breach: almost every group is below 95, so a two-state
#: encoding would carry no information at all. Every cell also states its rate
#: and gap as text, so colour is never the sole encoding.
GAP_BANDS = (
    ("at_or_above", 0.0),
    ("within_1pp", 0.01),
    ("gap_1_to_3pp", 0.03),
    ("gap_over_3pp", None),
)


def gap_band(rate, target) -> str:
    """Which GAP_BANDS bucket `rate` falls in relative to `target`."""
    if rate is None or target is None:
        return ""
    shortfall = target - rate
    if shortfall <= 0:
        return "at_or_above"
    for name, ceiling in GAP_BANDS[1:]:
        if ceiling is None or shortfall <= ceiling:
            return name
    return "gap_over_3pp"


def scope_view(records, metric, *, segment, vendor, qa_method, as_of,
               provisional_month=None) -> dict:
    """Everything publishable about one scope for one metric.

    The floors decide what may be SAID, and each refusal is returned as an
    explicit state so the renderer can state the absence rather than leaving a
    blank that reads as zero.

    The view also CARRIES the floors it was judged against (`positionFloor`,
    `directionFloor`) and the decision they produced (`belowPositionFloor`).
    That is what lets the renderer state a refusal in the floor's own terms
    without importing this module: under QR-AC-ENG-01 a renderer that can reach
    the engine's constants can also reach its functions.
    """
    entry = resolve_target(metric, segment=segment, vendor=vendor,
                           qa_method=qa_method, as_of=as_of)
    target = entry["target"] if entry else None
    # EVERY verdict below is computed on closed months. Dropping the record
    # here rather than at each call site is what makes the exclusion total:
    # position, gap, shortfall, band, eligibility and direction all see the
    # same population, and the page's claim that the provisional month is
    # excluded from every verdict is true of all of them.
    if provisional_month:
        records = [r for r in records if r["month"] != provisional_month]
    std = season_to_date(records, metric)

    view = {
        "metric": metric,
        "numerator": std["numerator"],
        "denominator": std["denominator"],
        "rate": std["rate"],
        "target": target,
        "targetEntry": entry,
        "hasTarget": entry is not None,
        "gapPp": None,
        "unitsShort": None,
        "band": "",
        "positionState": "",
        "belowPositionFloor": False,
        "positionFloor": POSITION_FLOOR_UNITS,
        "directionFloor": DIRECTION_FLOOR_MONTHS,
        "eligibleMonthCount": 0,
        "direction": None,
        "directionState": "",
        "cohort": None,
        "series": [],
        "crossings": [],
    }

    # ---- POSITION ---------------------------------------------------------
    if std["denominator"] < POSITION_FLOOR_UNITS:
        # Below the floor there is no rate at all -- not a low rate, no rate.
        view["positionState"] = FLOOR_BELOW_POSITION
        view["belowPositionFloor"] = True
        view["rate"] = None
        return view
    if target is not None:
        view["gapPp"] = (std["rate"] - target) * 100
        view["unitsShort"] = units_short(target, std["numerator"],
                                         std["denominator"])
        view["band"] = gap_band(std["rate"], target)

    # ---- DIRECTION --------------------------------------------------------
    cohort = direction_cohort(records, metric,
                              provisional=provisional_month)
    if cohort is None:
        # Either too few eligible months, or no SINGLE project year reaches the
        # floor. Both are treated identically: no direction, and said so.
        view["directionState"] = FLOOR_BELOW_DIRECTION
        view["eligibleMonthCount"] = len(
            eligible_months(records, metric, provisional=provisional_month))
        return view

    view["cohort"] = cohort
    months = eligible_months(
        [r for r in records if r["project_year"] == cohort], metric,
        provisional=provisional_month)
    series = [row for row in monthly_series(records, metric, cohort)
              if row["month"] in months]
    view["series"] = series
    view["eligibleMonthCount"] = len(months)
    if len(series) >= 2 and series[0]["rate"] is not None:
        view["direction"] = (series[-1]["rate"] - series[0]["rate"]) * 100
    if target is not None:
        view["crossings"] = target_crossings(series, target)
    return view


#: Plot box for a monthly series, in SVG user units. Held here rather than in
#: the renderer because the AXIS is a claim about the data: a y-range chosen to
#: flatter or exaggerate a movement is an editorial decision, and the renderer
#: is not allowed to make one.
PLOT_WIDTH = 520.0
PLOT_HEIGHT = 120.0
PLOT_LEFT = 34.0
#: The last point sits INSIDE the box, not on its edge: a label centred on the
#: right edge is clipped by the viewBox, which silently truncated `07` to `0`.
PLOT_RIGHT = 506.0
PLOT_TOP = 10.0
PLOT_BOTTOM = 98.0
#: Gridline spacing, in RATE units (5 percentage points).
PLOT_GRID_STEP = 0.05


def series_plot(points: list) -> dict:
    """SVG-space geometry for a monthly series. Arithmetic, no markup.

    The y-axis is NICE-ROUNDED outward to whole 5 pp gridlines and always spans
    at least one full step, so a flat series cannot render as a dramatic
    zig-zag against an axis fitted tightly to its own noise.

    Every coordinate is rounded to two decimals: the renderer emits these
    verbatim, and an unrounded binary float would put ~17 digits of
    process-dependent noise into a governed artifact.
    """
    rated = [p for p in points if p["rate"] is not None]
    if not rated:
        return {"points": [], "gridlines": [], "width": PLOT_WIDTH,
                "height": PLOT_HEIGHT, "empty": True}

    lo = min(p["rate"] for p in rated)
    hi = max(p["rate"] for p in rated)
    floor_ = math.floor(lo / PLOT_GRID_STEP) * PLOT_GRID_STEP
    ceil_ = math.ceil(hi / PLOT_GRID_STEP) * PLOT_GRID_STEP
    if ceil_ - floor_ < PLOT_GRID_STEP:
        ceil_ = floor_ + PLOT_GRID_STEP
    span = ceil_ - floor_

    def _y(rate):
        return round(PLOT_BOTTOM - (rate - floor_) / span
                     * (PLOT_BOTTOM - PLOT_TOP), 2)

    step = ((PLOT_RIGHT - PLOT_LEFT) / (len(points) - 1)
            if len(points) > 1 else 0.0)
    plotted = []
    for index, point in enumerate(points):
        plotted.append({
            "month": point["month"],
            "label": point["month"][-2:],
            "rate": point["rate"],
            "denominator": point["denominator"],
            "provisional": point["provisional"],
            "x": round(PLOT_LEFT + index * step, 2),
            "y": _y(point["rate"]) if point["rate"] is not None else None,
        })
    gridlines = []
    value = floor_
    while value <= ceil_ + 1e-9:
        gridlines.append({"rate": round(value, 4), "y": _y(value)})
        value += PLOT_GRID_STEP
    return {"points": plotted, "gridlines": gridlines, "width": PLOT_WIDTH,
            "height": PLOT_HEIGHT, "left": PLOT_LEFT, "right": PLOT_RIGHT,
            "empty": False}


def method_flag(metrics: dict) -> str:
    """A short factual qualifier for a band-1 tile group, or "".

    Two MEASURED facts joined, never a verdict: where the scope stands against
    its target, and which way it has moved. It is composed HERE rather than in
    the renderer because deciding that a scope deserves a qualifier is a
    judgment about the figures, and QR-AC-ENG-01 puts every such judgment
    upstream of formatting.

    The permitted vocabulary is deliberately tiny and contains no health word:
    "improving" describes the sign of a published movement, not a prognosis,
    and it is only ever said where a direction cleared its floor.
    """
    accuracy = metrics[METRIC_ACCURACY]
    if not accuracy["hasTarget"] or accuracy["gapPp"] is None:
        return ""
    side = "below target" if accuracy["gapPp"] < 0 else "at or above target"
    direction = accuracy["direction"]
    if direction is None:
        return side
    if direction > 0:
        return f"{side}, improving"
    if direction < 0:
        return f"{side}, widening" if accuracy["gapPp"] < 0 else side
    return side


#: Band 4 rule ranks. Lower fires first; at most MAX_INSIGHTS are published.
INSIGHT_CROSSING = 10
INSIGHT_GAP_REDUCTION = 20
INSIGHT_GAP_INCREASE = 21
INSIGHT_AT_TARGET_CONCENTRATION = 30
INSIGHT_VOLUME_ANOMALY = 40
MAX_INSIGHTS = 3


def _monotonic(values) -> bool:
    """True when `values` only ever rises. A ramp is onboarding, not an anomaly."""
    return all(b >= a for a, b in zip(values, values[1:]))


def build_insights(band2, records) -> dict:
    """Band 4. Deterministic, rule-generated. NO generative prose.

    Each observation states a measured fact and the next observation that would
    confirm or contradict it. No cause, no instruction, no routing assignment --
    routing is a link to the downstream QA report, nothing more.
    """
    ranked = []
    for entry in band2:
        # The scope label carries the METHOD, because band 2 is keyed on
        # (group, method) and two observations for one group would otherwise
        # read as the same claim made twice.
        group = f'{entry["group"]} ({entry["scopeLabel"]})'

        for metric, view in entry["metrics"].items():
            exposure = view["denominator"] or 0

            # Rule 10 -- a crossing that HELD. Ties break on exposure.
            for crossing in view["crossings"]:
                ranked.append({
                    "rank": INSIGHT_CROSSING, "group": group, "metric": metric,
                    "kind": "crossing", "month": crossing["month"],
                    "direction": crossing["direction"],
                    "gapPp": view["gapPp"], "exposure": exposure,
                    "confirms": (
                        f"whether {group} holds this side of target through "
                        f"the next closed month"),
                })

            # Rules 20/21 -- largest movement in the gap, either direction. The
            # RESIDUAL gap always travels with a reduction, so closing ground
            # is never mistaken for arriving.
            if view["direction"] is None:
                continue
            ranked.append({
                "rank": (INSIGHT_GAP_REDUCTION if view["direction"] >= 0
                         else INSIGHT_GAP_INCREASE),
                "group": group, "metric": metric,
                "kind": "movement", "movePp": view["direction"],
                "gapPp": view["gapPp"], "exposure": exposure,
                "cohort": view["cohort"],
                "confirms": (
                    f"whether the next closed month continues the move or "
                    f"returns {group} toward its season position"),
            })

    # Rule 21 is SUPPRESSED where that scope already carries a crossing: the
    # crossing is the stronger statement about the same movement, and printing
    # both spends two of three slots saying one thing.
    crossed = {(i["group"], i["metric"]) for i in ranked if i["kind"] == "crossing"}
    ranked = [i for i in ranked
              if not (i["rank"] == INSIGHT_GAP_INCREASE
                      and (i["group"], i["metric"]) in crossed)]

    # Keep the single largest movement per direction, so one volatile group
    # cannot occupy the whole band.
    best = {}
    for insight in ranked:
        if insight["kind"] == "crossing":
            best[("crossing", insight["group"], insight["metric"])] = insight
            continue
        key = ("movement", insight["rank"])
        if (key not in best
                or abs(insight["movePp"]) > abs(best[key]["movePp"])):
            best[key] = insight

    published = sorted(
        best.values(),
        key=lambda i: (i["rank"], -abs(i.get("movePp") or 0), -i["exposure"],
                       i["group"], i["metric"]))[:MAX_INSIGHTS]

    # ---- the two portfolio notes -----------------------------------------
    total_den = season_to_date(records, METRIC_ACCURACY)["denominator"]
    clearing = [e for e in band2
                if all(v["hasTarget"] and v["unitsShort"] == 0
                       for v in e["metrics"].values())]
    clearing_units = sum(e["metrics"][METRIC_ACCURACY]["denominator"]
                         for e in clearing)

    anomalies = []
    for entry in band2:
        series = entry["metrics"][METRIC_ACCURACY]["series"]
        dens = [row["denominator"] for row in series]
        if len(dens) < 2 or _monotonic(dens):
            continue                    # a ramp is onboarding, not an anomaly
        if any(b < a * 0.5 for a, b in zip(dens, dens[1:])):
            anomalies.append(entry["group"])

    return {
        "observations": published,
        "atTargetConcentration": {
            "rank": INSIGHT_AT_TARGET_CONCENTRATION,
            "groupCount": len(clearing),
            "units": clearing_units,
            "share": (clearing_units / total_den) if total_den else None,
            "groups": sorted(e["group"] for e in clearing),
        },
        "volumeAnomaly": {
            "rank": INSIGHT_VOLUME_ANOMALY,
            "groupCount": len(anomalies),
            "groups": sorted(anomalies),
        },
    }


def read_dimension_exceptions(path=None) -> list:
    """The dimensional/mapping exception rows PREVIOUSLY WRITTEN to disk.

    RETAINED FOR TOOLS AND TESTS ONLY. The page must NOT be built from this.

    The orchestrator renders the dashboard before it writes this artifact, so a
    page built from the file publishes the PREVIOUS run's exceptions, and a
    first build on a clean checkout publishes none at all -- silently, because
    an absent file returns an empty list. That dropped QR-DIM-0001's
    QUALIFY_STANDARDIZED_CLIENT_DISCLOSURE, which is a publication OBLIGATION:
    the HEALTHNET ambiguity must be disclosed beside the figures it qualifies
    and must not be independently resolved (QR-D12). An obligation that
    disappears when the file is missing is not being met, it is being skipped.

    `build_page_model` now computes the exceptions in-memory and passes them
    into the target model, so the page and the artifact come from ONE
    computation and cannot disagree.
    """
    path = Path(path or paths.QUALITY_DIMENSION_EXCEPTIONS_CSV)
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def build_target_model(records, mapping, *, as_of, snapshot_id="",
                       mapping_hash="", dimension_exceptions=None) -> dict:
    """The five-band Phase 1 model. Arithmetic and states only, no formatting.

    Band order and vocabulary follow the agreed information architecture; the
    renderer is a formatter over this and invents nothing.

    EVERY VERDICT IS COMPUTED ON CLOSED MONTHS. The IA scope is "current
    season, closed months" and band 5 states that the provisional month is
    excluded; if the position kept summing it, the page's own sentence would be
    false and a verdict could move on a month that is still being written. The
    provisional month is not discarded -- it is drawn hollow in the band-3
    monthly series, which is the one place it is honest to show it.
    """
    vendor_known = vendor_identified(records)
    vendors = observed_values(records, "vendor")
    methods = observed_values(records, "qa_method")
    segments = observed_values(records, "segment")
    project_years = observed_values(records, "project_year")

    months = sorted({r["month"] for r in records})
    provisional = months[-1] if months else ""
    closed = [r for r in records if r["month"] != provisional]

    def _scope(rows, *, segment, vendor, qa_method):
        """Every published scope is IDENTIFIED by the registry's own key.

        The registry is keyed on metric x segment x vendor x qa_method, so a
        scope must name all four or it cannot be looked up. This previously
        guessed -- `segments[0] if len(segments) == 1 else None` -- which
        worked only while the extract carried exactly one segment. The moment
        MCAID and ACA arrived it resolved to None, matched no entry, and the
        ENTIRE verdict layer switched off silently: every scope rendered "no
        target" while band 1 blended MCARE 94.46% with MCAID 84.28% into an
        87.25% headline describing neither population.
        """
        return {
            metric: scope_view(
                rows, metric, segment=segment, vendor=vendor,
                qa_method=qa_method, as_of=as_of,
                provisional_month=provisional)
            for metric in METRICS
        }

    def _scope_key(record):
        return (record["segment"], record["vendor"], record["qa_method"])

    def _scope_label(key):
        """`MCARE · Blind Review`, with the vendor named only when it varies.

        A constant vendor on every row is not information; repeating it in
        every heading would only crowd out the two dimensions that do vary.
        """
        segment, vendor, method = key
        parts = [segment, display_source(method)]
        if len(vendors) > 1:
            parts.insert(1, vendor)
        return " · ".join(parts)

    # ---- BAND 1: against target ------------------------------------------
    # One tile per (method, metric). The populations are NEVER combined into a
    # single rate: a blended figure describes neither, and the rule is general
    # rather than specific to these two methods.
    scope_rows = {}
    for record in records:
        scope_rows.setdefault(_scope_key(record), []).append(record)
    band1 = [{"scopeKey": key, "segment": key[0], "vendor": key[1],
              "qaMethod": key[2], "display": _scope_label(key),
              "methodDisplay": display_source(key[2]),
              "metrics": _scope(rows, segment=key[0], vendor=key[1],
                                qa_method=key[2])}
             for key, rows in scope_rows.items()]
    # Largest reviewed population first. DERIVED, so a third method slots in by
    # its own volume with no code change -- an alphabetical order would put a
    # 9,454-unit method above a 321,095-unit one and read as a ranking.
    band1.sort(key=lambda b: (-b["metrics"][METRIC_ACCURACY]["denominator"],
                              b["scopeKey"]))
    _measured = sum(b["metrics"][METRIC_ACCURACY]["denominator"] for b in band1)
    for entry in band1:
        view = entry["metrics"][METRIC_ACCURACY]
        entry["denominator"] = view["denominator"]
        entry["volumeShare"] = (view["denominator"] / _measured
                                if _measured else None)
        entry["flag"] = method_flag(entry["metrics"])

    # ---- BAND 2: where the gap is ----------------------------------------
    # Keyed on (client group, QA METHOD), not on client group alone.
    #
    # Decision 3 says Blind Review and AIER are never combined into a single
    # rate AT ANY LEVEL, and a group rate spanning both is exactly that
    # combination -- three groups today (Humana, OptumHealth, UHC) carry work
    # under both methods, and a single row for them would publish a blend that
    # describes neither, one band below where the page says it never does.
    #
    # A group that uses one method still gets one row; the method column simply
    # names which one, which is information the reader did not have before.
    groups = {}
    for record in records:
        key = (resolve_client(record["client"], mapping)["group"],
               *_scope_key(record))
        groups.setdefault(key, []).append(record)
    band2, below_floor = [], []
    for (name, segment, vendor, method), rows in groups.items():
        metrics = _scope(rows, segment=segment, vendor=vendor,
                         qa_method=method)
        entry = {"group": name, "segment": segment, "vendor": vendor,
                 "qaMethod": method,
                 "scopeLabel": _scope_label((segment, vendor, method)),
                 "methodDisplay": display_source(method), "metrics": metrics,
                 "denominator": metrics[METRIC_ACCURACY]["denominator"]}
        if metrics[METRIC_ACCURACY]["belowPositionFloor"]:
            below_floor.append(entry)
        else:
            band2.append(entry)
    # THE RANKING KEY: units short, descending. Not percentage gap.
    # THE RANKING KEY: units short, descending. A scope with NO target has no
    # shortfall to rank on, so it sorts after every scope that does -- it is
    # information, not a position in a queue.
    band2.sort(key=lambda e: (-(e["metrics"][METRIC_ACCURACY]["unitsShort"] or 0),
                              e["group"], e["segment"], e["qaMethod"]))
    below_floor.sort(key=lambda e: (-e["denominator"], e["group"],
                                    e["segment"], e["qaMethod"]))
    # The volume bar's length, as a fraction of the LARGEST ranked population.
    # Computed here so the renderer never chooses a scale: a bar whose length
    # the formatter picked is a magnitude nobody governed.
    _widest = max((e["denominator"] for e in band2), default=0)
    for entry in band2:
        entry["volumeShareOfMax"] = (entry["denominator"] / _widest
                                     if _widest else None)

    # ---- BAND 3: where to act (diagnostic, NO verdict) -------------------
    # Keyed on (review type, QA method) for the same reason as band 2: IOA and
    # PHY are both worked under both methods, and a merged review-type rate
    # would reintroduce the blend decision 3 forbids.
    review_types = observed_values(records, "review_type")
    # The denominator every share on this page is taken against. Closed months,
    # matching the scopes it normalizes -- a share of a population that
    # includes the provisional month would not sum to 1 across the bands.
    total_den = season_to_date(closed, METRIC_ACCURACY)["denominator"]
    band3 = []
    review_scopes = {}
    for record in records:
        review_scopes.setdefault(
            (record["review_type"], *_scope_key(record)), []).append(record)
    for (review_type, segment, vendor, method), rows in review_scopes.items():
        metrics = _scope(rows, segment=segment, vendor=vendor,
                         qa_method=method)
        den = metrics[METRIC_ACCURACY]["denominator"]
        band3.append({"reviewType": review_type, "segment": segment,
                      "vendor": vendor, "qaMethod": method,
                      "scopeLabel": _scope_label((segment, vendor, method)),
                      "methodDisplay": display_source(method),
                      "metrics": metrics,
                      "share": (den / total_den) if total_den else None})
    band3.sort(key=lambda e: (-(e["share"] or 0), e["reviewType"],
                              e["segment"], e["qaMethod"]))

    # ---- BAND 3 companion: each method by month --------------------------
    # One series per QA METHOD, DERIVED (decision 17), so a third method draws
    # its own line with no code change. The methods are never merged here for
    # the same reason band 1 never merges them.
    #
    # The provisional month is DRAWN and marked, not hidden: it is excluded
    # from every verdict and movement claim, and omitting it entirely would
    # leave the reader to wonder whether the season had simply stopped.
    #
    # ONE SERIES PER (METHOD, METRIC). Accuracy and Completeness are
    # independent facts (QR-INV-10, D-47) and each draws its OWN line from its
    # OWN components: the Completeness series is Sum(den - missed) / Sum(den)
    # per month, never an average of monthly percentages and never blended
    # with Accuracy. The target and `hasTarget` are resolved PER METRIC, from
    # the same registry entry the scope's tile used (D-75, D-90): a segment
    # with no Completeness entry carries none here either.
    #
    # The Accuracy entries come FIRST and are unchanged in shape and order;
    # the Completeness entries are appended after them, so every consumer that
    # iterates the list sees the same Accuracy series it always did.
    def _metric_series(entry, metric):
        rows = scope_rows[entry["scopeKey"]]
        view = entry["metrics"][metric]
        series = {
            "qaMethod": entry["qaMethod"],
            "segment": entry["segment"],
            "display": entry["display"],
            "metric": metric,
            "target": view["target"],
            "hasTarget": view["hasTarget"],
            "points": [
                {**point,
                 "provisional": point["month"] == provisional,
                 "gapPp": ((point["rate"] - view["target"]) * 100
                           if point["rate"] is not None
                           and view["target"] is not None else None)}
                for point in monthly_series(rows, metric)],
        }
        series["plot"] = series_plot(series["points"])
        return series

    method_series = [_metric_series(entry, METRIC_ACCURACY) for entry in band1]
    method_series += [_metric_series(entry, METRIC_COMPLETENESS)
                      for entry in band1]

    # ---- BAND 5: what this does not cover --------------------------------
    band5 = {
        "belowFloor": below_floor,
        "belowFloorUnits": sum(e["denominator"] for e in below_floor),
        "volumeShare": (sum(e["denominator"] for e in below_floor) / total_den
                        if total_den else None),
        "positionFloor": POSITION_FLOOR_UNITS,
        "directionFloor": DIRECTION_FLOOR_MONTHS,
        "provisionalMonth": provisional,
        "segmentsPresent": segments,
        "vendorIdentified": vendor_known,
        "vendors": vendors,
        "projectYears": project_years,
    }

    return {
        "asOf": as_of,
        "band1": band1,
        "band2": band2,
        "band3": band3,
        "methodSeries": method_series,
        # The comparator is named in ONE place (QR-D53). "STD" in the source
        # report is Season to Date -- a measurement, never a standard -- and
        # the page must say the words wherever it shows the abbreviation.
        "comparatorLabel": COMPARATOR_LABEL,
        "ignoredColumnNote": (
            f"{COMPARATOR_LABEL} is what the source report abbreviates as "
            f"“STD”; it is a measurement taken from these same reviews, never "
            f"a standard, so it is always derived here and these columns are "
            f"never read"),
        "band4": build_insights(band2, records),
        "band5": band5,
        "methods": methods,
        "recordCount": len(records),
        "projectYearMix": [
            {"projectYear": year,
             "denominator": season_to_date(
                 [r for r in closed if r["project_year"] == year],
                 METRIC_ACCURACY)["denominator"],
             "share": (season_to_date(
                 [r for r in closed if r["project_year"] == year],
                 METRIC_ACCURACY)["denominator"] / total_den)
             if total_den else None}
            for year in project_years],
        "audit": {
            "snapshotId": snapshot_id,
            "mappingHash": mapping_hash,
            "ignoredColumnsPresent": ignored_columns_present(),
            # Supplied by the caller from the SAME computation that writes
            # the artifact. Never read back off disk: the dashboard is
            # rendered before that artifact is written, so a page built from
            # the file publishes the previous run's evidence and a first build
            # publishes none.
            "dimensionExceptions": [dict(r) for r in
                                    (dimension_exceptions or [])],
            "targetRegistry": [dict(e) for e in TARGET_REGISTRY],
        },
    }


def load_canonical_records(path=None) -> list:
    """Every row of the extract as a canonical record, in file order."""
    path = Path(path or paths.QA_PERFORMANCE_CSV)
    with open(path, newline="", encoding="utf-8-sig") as handle:
        return [adapt_row(raw, row_number=i + 2, source=path.name)
                for i, raw in enumerate(csv.DictReader(handle))]


def ignored_columns_present(path=None) -> list:
    """Which `STD %` columns the extract still carries.

    Recorded in the run manifest as an informational note so their eventual
    upstream removal is a VISIBLE non-event rather than a silent one. Nothing
    reads their values -- this only reports their presence.
    """
    path = Path(path or paths.QA_PERFORMANCE_CSV)
    with open(path, newline="", encoding="utf-8-sig") as handle:
        header = next(csv.reader(handle), [])
    return [c for c in IGNORED_SOURCE_COLUMNS if c in header]


def target_crossings(series, target: float) -> list:
    """Months where the gap to `target` changed sign AND held.

    A crossing is credited only once the new side is sustained for
    CROSSING_HOLD_MONTHS consecutive closed months, so an oscillation that
    straddles the target is suppressed rather than reported as news.
    """
    graded = [(row["month"], (row["rate"] - target))
              for row in series if row["rate"] is not None]
    out = []
    for i in range(1, len(graded)):
        before, after = graded[i - 1][1], graded[i][1]
        if (before >= 0) == (after >= 0):
            continue
        held = graded[i:i + CROSSING_HOLD_MONTHS]
        if len(held) < CROSSING_HOLD_MONTHS:
            continue                        # not yet sustained; say nothing
        if all((gap >= 0) == (after >= 0) for _, gap in held):
            out.append({
                "month": graded[i][0],
                "direction": "above" if after >= 0 else "below",
                "gap": after,
            })
    return out


# Section C — support states. A cell with no eligible units is NOT a zero rate.
STATE_ELIGIBLE = "ELIGIBLE"
STATE_NO_ACCURACY_UNITS = "NO_ELIGIBLE_ACCURACY_UNITS"
STATE_NO_COMPLETENESS_UNITS = "NO_ELIGIBLE_COMPLETENESS_UNITS"
STATE_BLOCKED = "BLOCKED"

# Section T.8 — the restricted MVP may not publish an approved-fact claim until
# QR-D01/QR-D02 close. Metric outputs carry this until the register is signed.
AUTHORIZATION_PENDING = "PENDING_QR_D01_D02"
AUTHORIZATION_APPROVED = "APPROVED"

# Section C — default reconciliation tolerance for a four-decimal source rate.
RECONCILIATION_TOLERANCE = 0.00005
_FP_EPS = 1e-12

# Section B — `Blind_Review` is the raw value; "Blind Review" is a display
# label only. Alias contract required by QR-D13; codes stay canonical.
SOURCE_DISPLAY_ALIASES = {
    "Blind_Review": "Blind Review",
    "AIER": "AIER",
}

# Section O severities.
SEV_P0 = "P0"
SEV_P1 = "P1"
SEV_P2 = "P2"
SEV_P3 = "P3"

# Section O — formal exception schema.
EXCEPTION_FIELDS = (
    "Exception_ID", "Run_ID", "Input_Snapshot_ID",
    "Affected_Metric_or_Contract", "Affected_Grain_Type", "Affected_Grain_Key",
    "Period", "Project_Year",
    "Exception_Type", "Severity", "Reason_Code", "Reason_Detail",
    "Affected_Numerator", "Affected_Denominator", "Business_Exposure",
    "Publication_Impact",
    "Data_Owner", "Semantic_Owner", "Resolution_Owner",
    "Approval_Status", "Approved_By",
    "Effective_Date", "Expiry_Date",
    "Resolution_Status", "Resolution_Detail", "Resolved_At",
    "Created_At", "Last_Updated_At",
)

METRIC_RECONCILIATION_FIELDS = (
    "Scope_Type", "Scope_Key", "Metric",
    "Numerator", "Denominator", "Rate",
    "Eligible_Cells", "Excluded_Cells", "Excluded_Denominator",
    "Authorization_State", "Support_State",
)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def file_sha256(path: str | Path) -> str:
    """Hash-pin an input snapshot (section N run manifest)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_int(raw: str | None):
    """Return (value, reason). Non-integer or negative is a blocking fact."""
    text = (raw or "").strip()
    if text == "":
        return None, "missing"
    try:
        value = int(text)
    except (TypeError, ValueError):
        try:
            as_float = float(text)
        except (TypeError, ValueError):
            return None, "non_numeric"
        if not float(as_float).is_integer():
            return None, "non_integer"
        value = int(as_float)
    if value < 0:
        return None, "negative"
    return value, None


def _parse_rate(raw: str | None):
    """Source percentage field. Blank is legitimately absent, not zero."""
    text = (raw or "").strip()
    if text == "":
        return None, None
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None, "non_numeric"
    if value < 0.0 or value > 1.0:
        return None, "out_of_range"
    return value, None


def display_source(code: str) -> str:
    """Display label for a raw Source code (section B alias contract)."""
    return SOURCE_DISPLAY_ALIASES.get(code, code)


def cell_key(row: dict) -> tuple:
    return tuple((row.get(f) or "").strip() for f in CANONICAL_KEY_FIELDS)


def key_text(key: tuple) -> str:
    """Stable flat rendering of a canonical key for artifacts."""
    return "|".join(key)


# --------------------------------------------------------------------------
# Ingestion and validation (QR-WP1)
# --------------------------------------------------------------------------

def _new_exception(seq, run_id, snapshot_id, *, contract, grain_type, grain_key,
                   period, project_year, exc_type, severity, reason_code,
                   detail, numerator="", denominator="", publication_impact,
                   as_of):
    return {
        "Exception_ID": f"QR-EXC-{seq:04d}",
        "Run_ID": run_id,
        "Input_Snapshot_ID": snapshot_id,
        "Affected_Metric_or_Contract": contract,
        "Affected_Grain_Type": grain_type,
        "Affected_Grain_Key": grain_key,
        "Period": period,
        "Project_Year": project_year,
        "Exception_Type": exc_type,
        "Severity": severity,
        "Reason_Code": reason_code,
        "Reason_Detail": detail,
        "Affected_Numerator": numerator,
        "Affected_Denominator": denominator,
        # Section O: business exposure uses the affected metric denominator.
        # Never an invented financial figure.
        "Business_Exposure": denominator,
        "Publication_Impact": publication_impact,
        "Data_Owner": "QA source-system/data owner",
        "Semantic_Owner": "QA semantic owner",
        "Resolution_Owner": "QA semantic owner",
        "Approval_Status": "OPEN",
        "Approved_By": "",
        "Effective_Date": as_of,
        "Expiry_Date": "",
        "Resolution_Status": "OPEN",
        "Resolution_Detail": "",
        "Resolved_At": "",
        "Created_At": as_of,
        "Last_Updated_At": as_of,
    }


def load_result_cells(path: str | Path | None = None, *, as_of: str,
                      run_id: str = "QR-RUN"):
    """Load and validate the QA extract into canonical result cells.

    `as_of` is supplied by the caller and stamped into artifacts; this function
    never reads the wall clock, so repeated runs are byte-identical.

    Returns a mapping with `cells`, `exceptions`, `snapshot_id`, `field_names`,
    and `raw_row_count`.
    """
    src = Path(path) if path is not None else paths.QA_PERFORMANCE_CSV
    snapshot_id = file_sha256(src)

    with open(src, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        field_names = list(reader.fieldnames or [])
        rows = list(reader)

    exceptions: list[dict] = []
    seq = 0

    def raise_exc(**kw):
        nonlocal seq
        seq += 1
        exceptions.append(_new_exception(seq, run_id, snapshot_id,
                                         as_of=as_of, **kw))

    missing_fields = [f for f in REQUIRED_SOURCE_FIELDS if f not in field_names]
    if missing_fields:
        raise_exc(contract="schema", grain_type="source_file",
                  grain_key=src.name, period="", project_year="",
                  exc_type="SCHEMA", severity=SEV_P0,
                  reason_code="missing_required_field",
                  detail=f"absent: {sorted(missing_fields)}",
                  publication_impact="BLOCK_ALL")
        return {"cells": [], "exceptions": exceptions, "snapshot_id": snapshot_id,
                "field_names": field_names, "raw_row_count": len(rows),
                "rows": rows}

    # QR-INV-01 — row identity. Duplicates block the affected grain; never
    # first-row-wins silently (section O).
    key_counts = Counter(cell_key(r) for r in rows)
    duplicate_keys = {k for k, n in key_counts.items() if n > 1}
    for key in sorted(duplicate_keys):
        raise_exc(contract="row_identity", grain_type="result_cell",
                  grain_key=key_text(key), period=key[6], project_year=key[3],
                  exc_type="DUPLICATE", severity=SEV_P0,
                  reason_code="duplicate_candidate_key",
                  detail=f"{key_counts[key]} rows share the candidate key; an "
                         f"authoritative Batch/Result ID is required before "
                         f"aggregation (QR-INV-01)",
                  publication_impact="BLOCK_GRAIN")

    cells = []
    for row in rows:
        key = cell_key(row)
        period = key[6]
        project_year = key[3]
        blocked = key in duplicate_keys

        valid, valid_err = _parse_int(row.get("Total_Valid"))
        acc_den, acc_den_err = _parse_int(row.get("Total_Accuracy_Den"))
        missed, missed_err = _parse_int(row.get("Total_Missed"))
        comp_den, comp_den_err = _parse_int(row.get("Total_Completeness_Den"))
        src_acc, src_acc_err = _parse_rate(row.get("% Accuracy"))
        src_comp, src_comp_err = _parse_rate(row.get("% Completeness"))
        # ---- EXTERNAL SCHEMA TRANSLATION BOUNDARY (QR-D53) --------------
        # In the QA source report `STD` abbreviates **Season to Date**, NOT
        # "Standard". These columns carry the source's own accumulated
        # season-to-date performance, repeated on every row of a
        # (Client, Source) group. They are measurements, not targets:
        #
        #   "STD % Accuracy"     -> season_to_date_accuracy
        #   "STD % Completeness" -> season_to_date_completeness
        #
        # Verified against the pinned extract: for all 64 (Client, Source)
        # groups, `STD % Accuracy` equals Sum(Total_Valid)/Sum(Total_Accuracy_Den)
        # across every month, and `STD % Completeness` equals
        # 1 - Sum(Total_Missed)/Sum(Total_Completeness_Den). A value that is a
        # function of the observed outcomes cannot be a target, a threshold or
        # an approved standard — see `verify_season_to_date_translation`.
        std_acc, _ = _parse_rate(row.get(SRC_STD_ACCURACY))
        std_comp, _ = _parse_rate(row.get(SRC_STD_COMPLETENESS))

        # ---- Accuracy eligibility (independent of Completeness) ----
        acc_state = STATE_ELIGIBLE
        acc_reason = ""
        if blocked:
            acc_state, acc_reason = STATE_BLOCKED, "duplicate_candidate_key"
        elif valid is None or acc_den is None:
            acc_state = STATE_BLOCKED
            acc_reason = f"component_invalid:{valid_err or acc_den_err}"
            raise_exc(contract=METRIC_ACCURACY, grain_type="result_cell",
                      grain_key=key_text(key), period=period,
                      project_year=project_year, exc_type="COMPONENT",
                      severity=SEV_P0, reason_code=acc_reason,
                      detail="Accuracy components are missing or not "
                             "non-negative integers; cell blocked",
                      publication_impact="BLOCK_METRIC_CELL")
        elif valid > acc_den:
            acc_state, acc_reason = STATE_BLOCKED, "numerator_exceeds_denominator"
            raise_exc(contract=METRIC_ACCURACY, grain_type="result_cell",
                      grain_key=key_text(key), period=period,
                      project_year=project_year, exc_type="IMPOSSIBLE_COUNT",
                      severity=SEV_P0, reason_code=acc_reason,
                      detail=f"Total_Valid {valid} exceeds Total_Accuracy_Den "
                             f"{acc_den}",
                      numerator=valid, denominator=acc_den,
                      publication_impact="BLOCK_METRIC_CELL")
        elif acc_den == 0:
            # Section C: never renders 0%; retained in exception/coverage counts.
            acc_state, acc_reason = STATE_NO_ACCURACY_UNITS, "zero_denominator"
            raise_exc(contract=METRIC_ACCURACY, grain_type="result_cell",
                      grain_key=key_text(key), period=period,
                      project_year=project_year, exc_type="NO_ELIGIBLE_UNITS",
                      severity=SEV_P2, reason_code=acc_reason,
                      detail="zero Accuracy denominator; no rate, gap, trend or "
                             "breach for this metric cell. Completeness is "
                             "evaluated independently",
                      numerator=valid if valid is not None else "",
                      denominator=0,
                      publication_impact="NO_RATE_FOR_CELL")

        # ---- Completeness eligibility (independent of Accuracy) ----
        comp_state = STATE_ELIGIBLE
        comp_reason = ""
        comp_pass = None
        if blocked:
            comp_state, comp_reason = STATE_BLOCKED, "duplicate_candidate_key"
        elif missed is None or comp_den is None:
            comp_state = STATE_BLOCKED
            comp_reason = f"component_invalid:{missed_err or comp_den_err}"
            raise_exc(contract=METRIC_COMPLETENESS, grain_type="result_cell",
                      grain_key=key_text(key), period=period,
                      project_year=project_year, exc_type="COMPONENT",
                      severity=SEV_P0, reason_code=comp_reason,
                      detail="Completeness components are missing or not "
                             "non-negative integers; cell blocked. Never infer "
                             "no misses from blank",
                      publication_impact="BLOCK_METRIC_CELL")
        elif missed > comp_den:
            comp_state, comp_reason = STATE_BLOCKED, "missed_exceeds_denominator"
            raise_exc(contract=METRIC_COMPLETENESS, grain_type="result_cell",
                      grain_key=key_text(key), period=period,
                      project_year=project_year, exc_type="IMPOSSIBLE_COUNT",
                      severity=SEV_P0, reason_code=comp_reason,
                      detail=f"Total_Missed {missed} exceeds "
                             f"Total_Completeness_Den {comp_den}",
                      numerator=missed, denominator=comp_den,
                      publication_impact="BLOCK_METRIC_CELL")
        elif comp_den == 0:
            comp_state, comp_reason = STATE_NO_COMPLETENESS_UNITS, "zero_denominator"
            raise_exc(contract=METRIC_COMPLETENESS, grain_type="result_cell",
                      grain_key=key_text(key), period=period,
                      project_year=project_year, exc_type="NO_ELIGIBLE_UNITS",
                      severity=SEV_P2, reason_code=comp_reason,
                      detail="zero Completeness denominator; no rate, gap, trend "
                             "or breach for this metric cell",
                      numerator=missed if missed is not None else "",
                      denominator=0,
                      publication_impact="NO_RATE_FOR_CELL")
        else:
            # Section C: derived pass count. Total_Missed remains observed fact.
            comp_pass = comp_den - missed

        # ---- Source-percentage reconciliation (reference field only) ----
        if src_acc_err:
            raise_exc(contract=METRIC_ACCURACY, grain_type="result_cell",
                      grain_key=key_text(key), period=period,
                      project_year=project_year, exc_type="INTEGRITY",
                      severity=SEV_P0, reason_code=f"source_rate_{src_acc_err}",
                      detail="source % Accuracy is not a rate in [0,1]",
                      publication_impact="BLOCK_METRIC_CELL")
        if src_comp_err:
            raise_exc(contract=METRIC_COMPLETENESS, grain_type="result_cell",
                      grain_key=key_text(key), period=period,
                      project_year=project_year, exc_type="INTEGRITY",
                      severity=SEV_P0, reason_code=f"source_rate_{src_comp_err}",
                      detail="source % Completeness is not a rate in [0,1]",
                      publication_impact="BLOCK_METRIC_CELL")

        if acc_state == STATE_ELIGIBLE and src_acc is not None:
            recomputed = valid / acc_den
            if abs(round(recomputed, 4) - src_acc) > RECONCILIATION_TOLERANCE + _FP_EPS:
                raise_exc(contract=METRIC_ACCURACY, grain_type="result_cell",
                          grain_key=key_text(key), period=period,
                          project_year=project_year, exc_type="RECONCILIATION",
                          severity=SEV_P1, reason_code="component_rate_mismatch",
                          detail=f"components give {recomputed:.6f}; source "
                                 f"reports {src_acc:.4f} (QR-INV-04)",
                          numerator=valid, denominator=acc_den,
                          publication_impact="QUALIFY_CELL")
        elif acc_state == STATE_ELIGIBLE and src_acc is None:
            # Section O: components valid and denominator > 0 -> recompute and
            # flag the missing source reference. Not a blocking condition.
            raise_exc(contract=METRIC_ACCURACY, grain_type="result_cell",
                      grain_key=key_text(key), period=period,
                      project_year=project_year, exc_type="SOURCE_REFERENCE",
                      severity=SEV_P3, reason_code="source_rate_absent",
                      detail="source % Accuracy blank while approved components "
                             "are valid; canonical result unaffected",
                      numerator=valid, denominator=acc_den,
                      publication_impact="NONE")

        if comp_state == STATE_ELIGIBLE and src_comp is not None:
            recomputed = comp_pass / comp_den
            if abs(round(recomputed, 4) - src_comp) > RECONCILIATION_TOLERANCE + _FP_EPS:
                raise_exc(contract=METRIC_COMPLETENESS, grain_type="result_cell",
                          grain_key=key_text(key), period=period,
                          project_year=project_year, exc_type="RECONCILIATION",
                          severity=SEV_P1, reason_code="component_rate_mismatch",
                          detail=f"components give {recomputed:.6f}; source "
                                 f"reports {src_comp:.4f} (QR-INV-04)",
                          numerator=comp_pass, denominator=comp_den,
                          publication_impact="QUALIFY_CELL")

        cells.append({
            "key": key,
            "keyText": key_text(key),
            "source": key[0], "codingType": key[1], "client": key[2],
            "projectYear": key[3], "segment": key[4], "reviewType": key[5],
            "month": key[6],
            "accuracy": {
                "numerator": valid, "denominator": acc_den,
                "state": acc_state, "reason": acc_reason,
                "sourceRate": src_acc, "seasonToDate": std_acc,
            },
            "completeness": {
                "numerator": comp_pass, "denominator": comp_den,
                "missed": missed, "state": comp_state, "reason": comp_reason,
                "sourceRate": src_comp, "seasonToDate": std_comp,
            },
        })

    cells.sort(key=lambda c: c["key"])
    exceptions.sort(key=lambda e: (e["Severity"], e["Affected_Metric_or_Contract"],
                                   e["Affected_Grain_Key"], e["Reason_Code"]))
    # Re-number after the deterministic sort so IDs are stable across runs.
    for i, exc in enumerate(exceptions, start=1):
        exc["Exception_ID"] = f"QR-EXC-{i:04d}"

    return {"cells": cells, "exceptions": exceptions, "snapshot_id": snapshot_id,
            "field_names": field_names, "raw_row_count": len(rows),
            # Raw rows are retained so `verify_season_to_date_translation` can
            # prove the STD -> Season-to-Date mapping from the source itself.
            "rows": rows}


# --------------------------------------------------------------------------
# Canonical metric aggregation (section C)
# --------------------------------------------------------------------------

def metric_view(cell: dict, metric: str) -> dict:
    return cell["accuracy"] if metric == METRIC_ACCURACY else cell["completeness"]


def aggregate_metric(cells, metric: str, *, authorized: bool = False) -> dict:
    """Count-weighted aggregation over ELIGIBLE cells only (QR-INV-02/03/09).

    Never consumes a source percentage. Never borrows the other metric's
    denominator (QR-INV-10). Ineligible cells are counted and their denominator
    reported so coverage reconciles exactly rather than silently shrinking.
    """
    numerator = denominator = 0
    eligible = excluded = 0
    excluded_den = 0
    for cell in cells:
        view = metric_view(cell, metric)
        if view["state"] == STATE_ELIGIBLE:
            numerator += view["numerator"]
            denominator += view["denominator"]
            eligible += 1
        else:
            excluded += 1
            if view["denominator"]:
                excluded_den += view["denominator"]
    rate = (numerator / denominator) if denominator > 0 else None
    if denominator > 0:
        support = STATE_ELIGIBLE
    elif metric == METRIC_ACCURACY:
        support = STATE_NO_ACCURACY_UNITS
    else:
        support = STATE_NO_COMPLETENESS_UNITS
    return {
        "metric": metric,
        "numerator": numerator,
        "denominator": denominator,
        "rate": rate,
        "eligibleCells": eligible,
        "excludedCells": excluded,
        "excludedDenominator": excluded_den,
        "supportState": support,
        "authorizationState": (AUTHORIZATION_APPROVED if authorized
                               else AUTHORIZATION_PENDING),
    }


def aggregate_by(cells, metric: str, dimension: str, *,
                 authorized: bool = False) -> dict:
    """Partition aggregation. Keys sort deterministically (QR-INV-05)."""
    buckets: dict[str, list] = defaultdict(list)
    for cell in cells:
        buckets[cell[dimension]].append(cell)
    return {k: aggregate_metric(v, metric, authorized=authorized)
            for k, v in sorted(buckets.items())}


# --------------------------------------------------------------------------
# Source profile (section B / QR-WP1 artifact)
# --------------------------------------------------------------------------

DIMENSION_FIELDS = ("source", "codingType", "client", "projectYear",
                    "segment", "reviewType", "month")


def build_source_profile(loaded: dict, *, as_of: str) -> dict:
    """Deterministic structural profile of the extract (section B)."""
    cells = loaded["cells"]
    profile = {
        "asOf": as_of,
        "inputSnapshotSha256": loaded["snapshot_id"],
        "rawRowCount": loaded["raw_row_count"],
        "resultCellCount": len(cells),
        "fieldCount": len(loaded["field_names"]),
        "fieldNames": loaded["field_names"],
        "canonicalKeyFields": list(CANONICAL_KEY_FIELDS),
        "candidateKeyUnique": loaded["raw_row_count"] == len({c["keyText"] for c in cells}),
        "dimensions": {},
        "metrics": {},
        "supportStates": {},
        "exceptionCountsBySeverity": dict(
            sorted(Counter(e["Severity"] for e in loaded["exceptions"]).items())),
    }
    for dim in DIMENSION_FIELDS:
        counts = Counter(c[dim] for c in cells)
        profile["dimensions"][dim] = {
            "distinctValues": len(counts),
            "valueCounts": dict(sorted(counts.items())),
        }
    for metric in METRICS:
        agg = aggregate_metric(cells, metric)
        states = Counter(metric_view(c, metric)["state"] for c in cells)
        profile["metrics"][metric] = {
            "numerator": agg["numerator"],
            "denominator": agg["denominator"],
            "rate": agg["rate"],
            "eligibleCells": agg["eligibleCells"],
            "excludedCells": agg["excludedCells"],
            "authorizationState": agg["authorizationState"],
        }
        profile["supportStates"][metric] = dict(sorted(states.items()))
    # Section B — Source/Coding Type functional-dependency diagnostic (QR-D13).
    # Published as evidence; it does NOT collapse the two dimensions.
    pairs = defaultdict(set)
    for cell in cells:
        pairs[cell["source"]].add(cell["codingType"])
    profile["sourceCodingTypeObservedCombinations"] = {
        k: sorted(v) for k, v in sorted(pairs.items())
    }
    profile["sourceCodingTypeIsFunctional"] = all(
        len(v) == 1 for v in pairs.values())
    return profile


# --------------------------------------------------------------------------
# Artifact writers (section N — deterministic, unrounded, totally sorted)
# --------------------------------------------------------------------------

def write_source_profile(path, profile: dict) -> int:
    with open(path, "w", encoding="utf-8", newline="") as f:
        json.dump(profile, f, indent=2, sort_keys=True)
        f.write("\n")
    return profile["resultCellCount"]


def write_exceptions(path, exceptions: list[dict]) -> int:
    """Always (re)writes so a cleared exception state leaves no stale rows."""
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(EXCEPTION_FIELDS))
        w.writeheader()
        for row in exceptions:
            w.writerow({k: row.get(k, "") for k in EXCEPTION_FIELDS})
    return len(exceptions)


def build_metric_reconciliation(cells, *, authorized: bool = False) -> list[dict]:
    """Enterprise total plus every supported partition (QR-INV-05).

    Each partition must sum back to the same scoped metric total; the smoke
    suite asserts that rather than trusting it.
    """
    rows = []
    for metric in METRICS:
        total = aggregate_metric(cells, metric, authorized=authorized)
        rows.append({
            "Scope_Type": "ENTERPRISE", "Scope_Key": "ALL", "Metric": metric,
            "Numerator": total["numerator"], "Denominator": total["denominator"],
            "Rate": "" if total["rate"] is None else repr(total["rate"]),
            "Eligible_Cells": total["eligibleCells"],
            "Excluded_Cells": total["excludedCells"],
            "Excluded_Denominator": total["excludedDenominator"],
            "Authorization_State": total["authorizationState"],
            "Support_State": total["supportState"],
        })
        for dim in DIMENSION_FIELDS:
            for key, agg in aggregate_by(cells, metric, dim,
                                         authorized=authorized).items():
                rows.append({
                    "Scope_Type": dim, "Scope_Key": key, "Metric": metric,
                    "Numerator": agg["numerator"],
                    "Denominator": agg["denominator"],
                    "Rate": "" if agg["rate"] is None else repr(agg["rate"]),
                    "Eligible_Cells": agg["eligibleCells"],
                    "Excluded_Cells": agg["excludedCells"],
                    "Excluded_Denominator": agg["excludedDenominator"],
                    "Authorization_State": agg["authorizationState"],
                    "Support_State": agg["supportState"],
                })
    rows.sort(key=lambda r: (r["Metric"], r["Scope_Type"], r["Scope_Key"]))
    return rows


def write_metric_reconciliation(path, rows: list[dict]) -> int:
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(METRIC_RECONCILIATION_FIELDS))
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in METRIC_RECONCILIATION_FIELDS})
    return len(rows)


# --------------------------------------------------------------------------
# Standards and benchmark gap (QR-WP2 / architecture section D)
# --------------------------------------------------------------------------

# Section D — the grain at which the source's Season-to-Date figures are
# carried. Confirmed against the pinned extract: 125 keys, ZERO carrying more
# than one Season-to-Date pair, because the source computes the figure at
# (Client, Source) and repeats it across the finer key. The resolver treats any
# future disagreement within a key as a blocking condition rather than picking
# a winner — two different season-to-date values for one key would mean the
# extract is internally inconsistent.
SEASON_TO_DATE_KEY_FIELDS = ("client", "source", "segment", "reviewType",
                             "codingType")

# What the comparator IS. Not "UNKNOWN", and not pending: the source defines it
# and this module has verified the definition arithmetically. It is a
# descriptive historical measure, which is precisely why it is NOT a target.
COMPARATOR_TYPE_SEASON_TO_DATE = "SEASON_TO_DATE"
COMPARATOR_LABEL = "Season to Date"

# Season-to-Date resolution status per cell.
STD_RESOLVED = "RESOLVED"
STD_UNRESOLVED = "UNRESOLVED_SEASON_TO_DATE"
STD_CONFLICTING = "CONFLICTING_SEASON_TO_DATE"

# Comparison states. These describe the DIRECTION of an objective difference
# between a current-period measurement and the Season-to-Date measurement.
# There is deliberately no favourable/adverse variant: Season to Date is a
# historical baseline, not a threshold, so the sign of a delta carries no
# governed verdict and may never produce Watch, Concern or Healthy.
CMP_ABOVE = "ABOVE_SEASON_TO_DATE"
CMP_BELOW = "BELOW_SEASON_TO_DATE"
CMP_IN_LINE = "IN_LINE_WITH_SEASON_TO_DATE"
CMP_NOT_COMPARABLE = "NOT_COMPARABLE"

# Why a comparison is unavailable. Each is a real, distinct condition.
NC_NO_ELIGIBLE_UNITS = "NO_ELIGIBLE_UNITS"
NC_NO_SEASON_TO_DATE = "NO_SEASON_TO_DATE_VALUE"
NC_PARTIAL_SEASON_TO_DATE = "PARTIAL_SEASON_TO_DATE_COVERAGE"
NC_CONFLICTING_SEASON_TO_DATE = "CONFLICTING_SEASON_TO_DATE"
# QR-D53 — the self-comparison guard. A population that spans the WHOLE season
# already IS the season-to-date figure, so subtracting the source's
# season-to-date value from it compares a number with itself and yields only
# regrouping residue. Publishing that residue as a finding is the defect this
# guard exists to prevent; such a scope reports its value with NO delta.
NC_SELF_COMPARISON = "SCOPE_IS_SEASON_TO_DATE"

# `IN_LINE` is a DISPLAY-ROUNDING statement, not a business tolerance. A
# difference is "in line" only when it is smaller than the smallest difference
# the surface renders (0.01 pp). No materiality tolerance is authorized and
# none is invented here.
DISPLAY_ROUNDING_PP = 0.01
IN_LINE_THRESHOLD = DISPLAY_ROUNDING_PP / 100.0   # in rate units
# Exact-equality tolerance, for floating-point safety only.
EXACT_EQUALITY_TOLERANCE = 1e-12

SEASON_TO_DATE_RESOLUTION_FIELDS = (
    "Season_To_Date_ID", "Metric", "Season_To_Date_Key",
    "Season_To_Date_Value", "Comparator_Type", "Resolution_Status",
    "Cell_Count", "Eligible_Denominator",
)

SEASON_TO_DATE_COVERAGE_FIELDS = (
    "Scope_Type", "Scope_Key", "Metric",
    "Eligible_Denominator", "Resolved_Denominator", "Unresolved_Denominator",
    "Coverage_Ratio", "Current_Period_Rate", "Season_To_Date_Rate",
    "Delta_PP", "Comparison_State", "Not_Comparable_Reason",
    "Comparator_Type", "Authorization_State",
)


def season_to_date_key(cell: dict) -> tuple:
    return tuple(cell[f] for f in SEASON_TO_DATE_KEY_FIELDS)


def build_season_to_date_master(cells) -> dict:
    """Derive the snapshot-pinned Season-to-Date reference from row values.

    DERIVED from the components at the Season-to-Date grain, never read from
    the source's `STD %` columns.

    D-53 established what those columns MEAN by proving them equal to this
    derivation for all 64 (Client, Source) groups. D-75 decision 10 then made
    the derivation authoritative: season to date is always computed from
    components at the scope being rendered, and the `STD %` columns are ignored
    by contract, present or not. Reading them here contradicted that and made
    an ignored column load-bearing -- removing it upstream returned zero cells
    and emptied twelve artifacts under a P0 `missing_required_field`.

    These are MEASUREMENTS, not an approved master and not targets. A conflict
    can no longer arise from the source disagreeing with itself, because there
    is now one arithmetic answer per key; the CONFLICTING state is retained
    because the contract (QR-INV-07) still forbids resolving one by first-wins
    or by averaging, and `verify_season_to_date_translation` still reconciles
    the carried columns against this derivation for as long as they are
    present.
    """
    # Accumulated at SEASON_TO_DATE_SOURCE_GRAIN -- (Client, Source) -- which
    # is the grain the source computed its own STD at and therefore the grain
    # the comparator MEANS. Deriving at the finer master key would silently
    # redefine the comparator: 190 of 250 keys would move, because a value the
    # source repeated across every review type would become per-review-type.
    # This retirement changes where the number comes from, not what it is.
    grain_index = {f: SEASON_TO_DATE_KEY_FIELDS.index(f)
                   for f in ("client", "source")}
    totals: dict[tuple, list] = defaultdict(lambda: [0, 0])
    observed: set[tuple] = set()
    for cell in cells:
        key = season_to_date_key(cell)
        observed.add(key)
        coarse = tuple(key[grain_index[f]] for f in ("client", "source"))
        for metric in METRICS:
            view = metric_view(cell, metric)
            # Only ELIGIBLE cells contribute. A blocked cell (duplicate key,
            # invalid component) is excluded from the season the same way it is
            # excluded from every other aggregate.
            if view["state"] != STATE_ELIGIBLE:
                continue
            numerator, denominator = view["numerator"], view["denominator"]
            if numerator is None or denominator is None:
                continue
            bucket = totals[(metric, coarse)]
            bucket[0] += numerator
            bucket[1] += denominator

    master = {}
    for key in observed:
        coarse = tuple(key[grain_index[f]] for f in ("client", "source"))
        for metric in METRICS:
            numerator, denominator = totals.get((metric, coarse), (0, 0))
            # A zero denominator is UNRESOLVED, never a zero rate: the key is
            # simply absent from the master, which `resolve_season_to_date`
            # already reports as STD_UNRESOLVED.
            if denominator <= 0:
                continue
            master[(metric, key)] = {
                "value": numerator / denominator,
                "status": STD_RESOLVED,
                "conflicting": (),
            }
    return master


def resolve_season_to_date(cell: dict, metric: str, master: dict) -> dict:
    """Resolve one Season-to-Date value for a cell, or an unresolved state."""
    key = season_to_date_key(cell)
    entry = master.get((metric, key))
    if entry is None:
        return {"value": None, "status": STD_UNRESOLVED,
                "seasonToDateId": "", "conflicting": ()}
    return {
        "value": entry["value"],
        "status": entry["status"],
        "seasonToDateId": _season_to_date_id(metric, key),
        "conflicting": entry["conflicting"],
    }


def _season_to_date_id(metric: str, key: tuple) -> str:
    """Stable, content-derived ID. Deterministic across runs."""
    digest = hashlib.sha256(("|".join((metric,) + key)).encode("utf-8")).hexdigest()
    return f"QR-STD-{digest[:12]}"


def verify_season_to_date_translation(rows) -> list[dict]:
    """Prove `STD` means Season to Date, from the source rows themselves.

    For each (Client, Source) group this recomputes the season aggregate from
    the raw components and compares it with the value the source carries in
    `STD % Accuracy` / `STD % Completeness`:

        season_to_date_accuracy     = Sum(Total_Valid) / Sum(Total_Accuracy_Den)
        season_to_date_completeness = 1 - Sum(Total_Missed)
                                        / Sum(Total_Completeness_Den)

    Both hold exactly for every group in the pinned extract. This is the
    non-circularity evidence for QR-D53: a quantity that is a FUNCTION of the
    observed outcomes cannot be a target, a threshold or an approved standard,
    so no severity may ever be derived from a comparison against it.

    Returns one row per (group, metric) with the recomputed and carried values.
    """
    groups: dict[tuple, list] = defaultdict(list)
    for row in rows:
        groups[(row.get("Client", ""), row.get("Source", ""))].append(row)

    out = []
    for (client, source), grp in sorted(groups.items()):
        def _agg(num_f, den_f, invert):
            num = den = 0
            for r in grp:
                n, n_err = _parse_int(r.get(num_f))
                d, d_err = _parse_int(r.get(den_f))
                if n is None or d is None:
                    continue
                num += n
                den += d
            if den == 0:
                return None
            return (1 - num / den) if invert else (num / den)

        for metric, carried_field, num_f, den_f, invert in (
            (METRIC_ACCURACY, SRC_STD_ACCURACY,
             "Total_Valid", "Total_Accuracy_Den", False),
            (METRIC_COMPLETENESS, SRC_STD_COMPLETENESS,
             "Total_Missed", "Total_Completeness_Den", True),
        ):
            recomputed = _agg(num_f, den_f, invert)
            carried, _ = _parse_rate(grp[0].get(carried_field))
            agrees = (recomputed is not None and carried is not None
                      and abs(round(recomputed, 4) - carried)
                      <= RECONCILIATION_TOLERANCE + _FP_EPS)
            out.append({
                "Client": client,
                "Source": source,
                "Metric": metric,
                "Source_Column": carried_field,
                "Internal_Name": SEASON_TO_DATE_TRANSLATION[carried_field],
                "Carried_Value": "" if carried is None else repr(carried),
                "Recomputed_Season_Aggregate": ("" if recomputed is None
                                                else repr(recomputed)),
                "Agrees": "Y" if agrees else "N",
                "Row_Count": len(grp),
            })
    return out


SEASON_TO_DATE_TRANSLATION_FIELDS = (
    "Client", "Source", "Metric", "Source_Column", "Internal_Name",
    "Carried_Value", "Recomputed_Season_Aggregate", "Agrees", "Row_Count",
)


def compare_to_season_to_date(cells, metric: str, master: dict, *,
                              season_months=None,
                              authorized: bool = False) -> dict:
    """Current-period measurement vs Season-to-Date measurement (QR-D53).

    Both sides are MEASUREMENTS. The result is an objective difference in
    PERCENTAGE POINTS and a direction; it is never a verdict, a severity or a
    target attainment. Nothing here may emit Watch, Concern or Healthy.

        Current-period rate P   = Sum x_i / Sum n_i        (this population)
        Season-to-Date rate S   = Sum (std_i * n_i) / Sum n_i
        delta (rate units)      = P - S
        delta_pp                = delta * 100

    `S` is denominator-weighted, NOT an arithmetic average of row percentages
    (QR-INV-09). Cells whose Season-to-Date value does not resolve are never
    silently dropped: their denominator is reported separately so
    resolved + unresolved == eligible exactly (QR-INV-08).

    THE SELF-COMPARISON GUARD. `season_months` is the full set of months in the
    snapshot. When this population spans all of them it already IS the
    season-to-date aggregate, so P - S measures nothing but regrouping residue
    (the source computes Season to Date at (Client, Source); reweighting it by
    this population's denominators moves it by a fraction of a basis point).
    Such a scope is NOT_COMPARABLE and publishes its rate with NO delta. This
    is why the enterprise pulse and the all-season client cards state a value
    and stay silent about difference, while month rows carry a real one.
    """
    numerator = denominator = 0
    resolved_den = unresolved_den = 0
    weighted_std = 0.0
    conflicting = False
    contributing_ids = set()
    covered_months = set()

    for cell in cells:
        view = metric_view(cell, metric)
        if view["state"] != STATE_ELIGIBLE:
            continue
        n_i = view["denominator"]
        numerator += view["numerator"]
        denominator += n_i
        covered_months.add(cell["month"])
        res = resolve_season_to_date(cell, metric, master)
        if res["status"] == STD_RESOLVED and res["value"] is not None:
            resolved_den += n_i
            weighted_std += res["value"] * n_i
            contributing_ids.add(res["seasonToDateId"])
        else:
            unresolved_den += n_i
            if res["status"] == STD_CONFLICTING:
                conflicting = True

    # QR-INV-08 — coverage must reconcile exactly, by construction.
    assert resolved_den + unresolved_den == denominator, (
        "QR-INV-08 Season-to-Date coverage does not reconcile")

    current = (numerator / denominator) if denominator > 0 else None
    season = (weighted_std / resolved_den) if resolved_den > 0 else None

    # Comparability, in strict precedence order. Every branch is a real,
    # distinct condition — never a fabricated zero delta.
    scope_is_season = bool(season_months) and covered_months == set(season_months)
    if denominator == 0:
        state, delta, reason = CMP_NOT_COMPARABLE, None, NC_NO_ELIGIBLE_UNITS
    elif conflicting:
        state, delta, reason = (CMP_NOT_COMPARABLE, None,
                                NC_CONFLICTING_SEASON_TO_DATE)
    elif resolved_den == 0:
        state, delta, reason = CMP_NOT_COMPARABLE, None, NC_NO_SEASON_TO_DATE
    elif unresolved_den > 0:
        state, delta, reason = (CMP_NOT_COMPARABLE, None,
                                NC_PARTIAL_SEASON_TO_DATE)
    elif scope_is_season:
        state, delta, reason = CMP_NOT_COMPARABLE, None, NC_SELF_COMPARISON
    else:
        delta = current - season
        reason = ""
        if abs(delta) <= EXACT_EQUALITY_TOLERANCE:
            state = CMP_IN_LINE
        elif abs(delta) < IN_LINE_THRESHOLD:
            # Smaller than the surface can render. Direction is PRESERVED in
            # `deltaPP`; only the state word rounds.
            state = CMP_IN_LINE
        elif delta > 0:
            state = CMP_ABOVE
        else:
            state = CMP_BELOW

    return {
        "metric": metric,
        "numerator": numerator,
        "denominator": denominator,
        "currentRate": current,
        "resolvedDenominator": resolved_den,
        "unresolvedDenominator": unresolved_den,
        "coverageRatio": (resolved_den / denominator) if denominator > 0 else None,
        "seasonToDateRate": season,
        "delta": delta,
        "deltaPP": (None if delta is None else delta * 100.0),
        "comparisonState": state,
        "notComparableReason": reason,
        "scopeIsSeasonToDate": scope_is_season,
        "coveredMonths": tuple(sorted(covered_months)),
        "comparatorType": COMPARATOR_TYPE_SEASON_TO_DATE,
        "contributingSeasonToDateIds": tuple(sorted(contributing_ids)),
        "authorizationState": (AUTHORIZATION_APPROVED if authorized
                               else AUTHORIZATION_PENDING),
    }


def compare_by(cells, metric: str, dimension: str, master: dict, *,
               season_months=None, authorized: bool = False) -> dict:
    buckets: dict[str, list] = defaultdict(list)
    for cell in cells:
        buckets[cell[dimension]].append(cell)
    return {k: compare_to_season_to_date(v, metric, master,
                                         season_months=season_months,
                                         authorized=authorized)
            for k, v in sorted(buckets.items())}


def build_season_to_date_resolution(cells, master: dict) -> list[dict]:
    """One row per (metric, key) — the auditable Season-to-Date ledger.

    `Expected_Successes` is deliberately GONE. It existed only to express
    "how many successes an approved standard would require", which is
    meaningless for a descriptive historical measure — and circular, since the
    Season-to-Date value is itself computed from these same successes.
    """
    grouped: dict[tuple, dict] = {}
    for cell in cells:
        key = season_to_date_key(cell)
        for metric in METRICS:
            view = metric_view(cell, metric)
            entry = grouped.setdefault((metric, key), {"cells": 0, "den": 0})
            entry["cells"] += 1
            if view["state"] != STATE_ELIGIBLE:
                continue
            entry["den"] += view["denominator"]

    rows = []
    for (metric, key), agg in grouped.items():
        res = master.get((metric, key))
        status = res["status"] if res else STD_UNRESOLVED
        value = res["value"] if res else None
        rows.append({
            "Season_To_Date_ID": _season_to_date_id(metric, key),
            "Metric": metric,
            "Season_To_Date_Key": "|".join(key),
            "Season_To_Date_Value": "" if value is None else repr(value),
            "Comparator_Type": COMPARATOR_TYPE_SEASON_TO_DATE,
            "Resolution_Status": status,
            "Cell_Count": agg["cells"],
            "Eligible_Denominator": agg["den"],
        })
    rows.sort(key=lambda r: (r["Metric"], r["Season_To_Date_Key"]))
    return rows


def build_season_to_date_coverage(cells, master: dict, *,
                            authorized: bool = False) -> list[dict]:
    """Enterprise + every supported partition, with the Season-to-Date delta.

    `Margin_Above`, `Deficit_Rate`, `Deficit_Equivalents` and
    `Expected_Successes` are deliberately GONE: each expressed a shortfall
    against a required level, and Season to Date requires nothing. What remains
    is the current-period rate, the Season-to-Date rate, and their difference
    in percentage points.
    """
    def _row(scope_type, scope_key, cmp_):
        return {
            "Scope_Type": scope_type,
            "Scope_Key": scope_key,
            "Metric": cmp_["metric"],
            "Eligible_Denominator": cmp_["denominator"],
            "Resolved_Denominator": cmp_["resolvedDenominator"],
            "Unresolved_Denominator": cmp_["unresolvedDenominator"],
            "Coverage_Ratio": ("" if cmp_["coverageRatio"] is None
                               else repr(cmp_["coverageRatio"])),
            "Current_Period_Rate": ("" if cmp_["currentRate"] is None
                                    else repr(cmp_["currentRate"])),
            "Season_To_Date_Rate": ("" if cmp_["seasonToDateRate"] is None
                                    else repr(cmp_["seasonToDateRate"])),
            "Delta_PP": ("" if cmp_["deltaPP"] is None
                         else repr(cmp_["deltaPP"])),
            "Comparison_State": cmp_["comparisonState"],
            "Not_Comparable_Reason": cmp_["notComparableReason"],
            "Comparator_Type": cmp_["comparatorType"],
            "Authorization_State": cmp_["authorizationState"],
        }

    season_months = sorted({c["month"] for c in cells})
    rows = []
    for metric in METRICS:
        rows.append(_row("ENTERPRISE", "ALL",
                         compare_to_season_to_date(
                             cells, metric, master,
                             season_months=season_months,
                             authorized=authorized)))
        for dim in DIMENSION_FIELDS:
            for key, cmp_ in compare_by(cells, metric, dim, master,
                                        season_months=season_months,
                                        authorized=authorized).items():
                rows.append(_row(dim, key, cmp_))
    rows.sort(key=lambda r: (r["Metric"], r["Scope_Type"], r["Scope_Key"]))
    return rows


def write_season_to_date_resolution(path, rows: list[dict]) -> int:
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(SEASON_TO_DATE_RESOLUTION_FIELDS))
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in SEASON_TO_DATE_RESOLUTION_FIELDS})
    return len(rows)


def write_season_to_date_coverage(path, rows: list[dict]) -> int:
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(SEASON_TO_DATE_COVERAGE_FIELDS))
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in SEASON_TO_DATE_COVERAGE_FIELDS})
    return len(rows)


# --------------------------------------------------------------------------
# Dimensional model, support states and client group (QR-WP3 / sections H, I)
# --------------------------------------------------------------------------

RULE_VERSION_WP3 = "QR-WP3-1.0"
PROGRAM_ID = "QR"
WORK_PACKAGE_WP3 = "QR-WP3"

# Section H — unknown values are RETAINED and named, never merged into a known
# value and never dropped from conservation totals.
UNKNOWN_SOURCE = "UNKNOWN_SOURCE"
UNKNOWN_SEGMENT = "UNKNOWN_SEGMENT"
UNKNOWN_REVIEW_TYPE = "UNKNOWN_REVIEW_TYPE"
UNKNOWN_CODING_TYPE = "UNKNOWN_CODING_TYPE"
UNKNOWN_PROJECT_YEAR = "UNKNOWN_PROJECT_YEAR"
UNKNOWN_MONTH = "UNKNOWN_MONTH"
UNMAPPED_CLIENT = "UNMAPPED_CLIENT"

# Section H support states for a combination that does not appear.
SUPPORT_OBSERVED = "OBSERVED"
SUPPORT_NOT_IN_EXTRACT = "NOT_IN_EXTRACT"
SUPPORT_STRUCTURALLY_UNSUPPORTED = "STRUCTURALLY_UNSUPPORTED"
SUPPORT_FILTERED_OUT = "FILTERED_OUT"
SUPPORT_ZERO_ELIGIBLE_DENOMINATOR = "ZERO_ELIGIBLE_DENOMINATOR"

# Policy-pending reason codes (restricted-MVP vocabulary).
REASON_SUPPORT_CONTRACT_PENDING = "SUPPORT_CONTRACT_PENDING"
REASON_MAPPING_TEMPORALITY_PENDING = "MAPPING_TEMPORALITY_PENDING"
REASON_PERIOD_POLICY_PENDING = "PERIOD_POLICY_PENDING"

# Section H — canonical code separate from display label. Raw value is always
# preserved in lineage; the code is what downstream logic keys on.
SOURCE_CODES = {"AIER": "AIER", "Blind_Review": "BLIND_REVIEW"}
CODING_TYPE_CODES = {
    "Coding: AI Enabled HCC Coding: 1AIER": "AIER_HCC",
    "Blind Coding": "BLIND_CODING",
    "Recode": "RECODE",
    "PAF Reject": "PAF_REJECT",
    "Open Suspects": "OPEN_SUSPECTS",
}
REVIEW_TYPE_CODES = {"HCR": "HCR", "IOA": "IOA", "PHY": "PHY"}
SEGMENT_CODES = {"MCARE": "MCARE", "MCAID": "MCAID", "ACA": "ACA"}

# Segments the ARCHITECTURE supports. Absence from the extract is
# NOT_IN_EXTRACT — never zero, Healthy, neutral or N/A (QR-INV-21).
ARCHITECTURALLY_SUPPORTED_SEGMENTS = ("MCARE", "MCAID", "ACA")

DIMENSION_SPECS = (
    # (dimension, cell field, code table, unknown token)
    ("Source", "source", SOURCE_CODES, UNKNOWN_SOURCE),
    ("Segment", "segment", SEGMENT_CODES, UNKNOWN_SEGMENT),
    ("Review_Type", "reviewType", REVIEW_TYPE_CODES, UNKNOWN_REVIEW_TYPE),
    ("Coding_Type", "codingType", CODING_TYPE_CODES, UNKNOWN_CODING_TYPE),
    ("Project_Year", "projectYear", None, UNKNOWN_PROJECT_YEAR),
    ("Month", "month", None, UNKNOWN_MONTH),
)

DIMENSION_CATALOG_FIELDS = (
    "Program_ID", "Work_Package_ID", "Rule_Version", "Input_Snapshot_ID",
    "Source_Hash", "Dimension", "Raw_Value", "Canonical_Code", "Display_Label",
    "Support_State", "Cell_Count",
    "Accuracy_Numerator", "Accuracy_Denominator",
    "Completeness_Numerator", "Completeness_Denominator",
    "Exception_Reason",
)

OBSERVED_COMBINATION_FIELDS = (
    "Program_ID", "Work_Package_ID", "Rule_Version", "Input_Snapshot_ID",
    "Source_Hash", "Combination_Key",
    "Source_Code", "Segment_Code", "Review_Type_Code", "Coding_Type_Code",
    "Support_State", "Cell_Count",
    "Accuracy_Denominator", "Completeness_Denominator", "Exception_Reason",
)

CLIENT_MAPPING_RESOLUTION_FIELDS = (
    "Program_ID", "Work_Package_ID", "Rule_Version", "Input_Snapshot_ID",
    "Source_Hash", "Mapping_Hash", "Raw_Client", "Resolved_Client",
    "Client_Group", "Mapping_Method", "Mapping_Status", "Is_Key_Account",
    "Ambiguity_Flag", "Ambiguous_Candidates", "Cell_Count",
    "Accuracy_Numerator", "Accuracy_Denominator",
    "Completeness_Numerator", "Completeness_Denominator", "Exception_Reason",
)

CLIENT_GROUP_RECONCILIATION_FIELDS = (
    "Program_ID", "Work_Package_ID", "Rule_Version", "Input_Snapshot_ID",
    "Source_Hash", "Mapping_Hash", "Scope_Type", "Client_Group", "Metric",
    "Numerator", "Denominator", "Rate", "Client_Count", "Cell_Count",
    "Single_Client_Group", "Mapping_Confidence_Cap", "Support_State",
    "Authorization_State", "Exception_Reason",
)

DIMENSION_EXCEPTION_FIELDS = (
    "Program_ID", "Work_Package_ID", "Rule_Version", "Exception_ID",
    "Input_Snapshot_ID", "Source_Hash", "Mapping_Hash",
    "Dimension", "Raw_Value", "Exception_Type", "Severity", "Reason_Code",
    "Reason_Detail", "Affected_Cells",
    "Affected_Accuracy_Denominator", "Affected_Completeness_Denominator",
    "Publication_Impact", "Resolution_Owner", "Resolution_Status",
)


def canonical_dimension(raw: str, codes, unknown_token: str):
    """(canonical_code, is_known). Blank/unknown is named, never merged."""
    text = (raw or "").strip()
    if text == "":
        return unknown_token, False
    if codes is None:
        return text, True
    if text in codes:
        return codes[text], True
    # A value the code table does not know is retained verbatim under an
    # explicit unknown marker so it stays in conservation totals.
    return f"{unknown_token}:{text}", False


def display_dimension(dimension: str, raw: str) -> str:
    """Display label. Source is the only dimension with an approved alias."""
    if dimension == "Source":
        return display_source(raw)
    return raw


# ---- Client mapping (section I) ----

def load_client_mapping(path):
    """Load the interim, hash-pinned client mapping snapshot.

    Section I: exact raw value first. A RawClient carrying more than one
    Group is a BLOCKING conflict — it is retained as ambiguous and never
    resolved first-wins. Normalized aliases are computed for DISCLOSURE only
    and may resolve only when exactly one approved Client ID results.
    """
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    exact: dict[str, list] = defaultdict(list)
    for row in rows:
        exact[(row.get("RawClient") or "").strip()].append(row)

    resolved = {}
    conflicts = {}
    for raw, matches in exact.items():
        groups = {(m.get("Group") or "").strip() for m in matches}
        stds = {(m.get("StandardizedClient") or "").strip() for m in matches}
        if len(matches) == 1 or (len(groups) == 1 and len(stds) == 1):
            m = matches[0]
            resolved[raw] = {
                "standardizedClient": (m.get("StandardizedClient") or "").strip(),
                "group": (m.get("Group") or "").strip(),
                "isKeyAccount": (m.get("Is_Key_Account") or "").strip(),
                "status": (m.get("Status") or "").strip(),
            }
        else:
            conflicts[raw] = {
                "groups": tuple(sorted(groups)),
                "standardizedClients": tuple(sorted(stds)),
                "rowCount": len(matches),
            }

    normalized: dict[str, set] = defaultdict(set)
    for raw, entry in resolved.items():
        normalized[_norm_client(raw)].add(
            (entry["standardizedClient"], entry["group"]))

    return {
        "rows": rows,
        "exact": resolved,
        "conflicts": conflicts,
        "normalized": {k: tuple(sorted(v)) for k, v in normalized.items()},
        "hash": file_sha256(path),
    }


def _norm_client(value: str) -> str:
    return "".join(ch for ch in (value or "").upper() if ch.isalnum())


def resolve_client(raw: str, mapping: dict) -> dict:
    """Exact-match-first client resolution (section I rules 1-2).

    Never uses a normalized alias that yields more than one candidate. An
    unresolved client stays in enterprise totals as UNMAPPED_CLIENT.
    """
    text = (raw or "").strip()
    if text in mapping["conflicts"]:
        conflict = mapping["conflicts"][text]
        return {
            "resolvedClient": UNMAPPED_CLIENT, "group": UNMAPPED_CLIENT,
            "method": "EXACT", "status": "CONFLICTING_MAPPING",
            "isKeyAccount": "", "ambiguity": "GROUP_CONFLICT",
            "candidates": conflict["groups"],
        }
    if text in mapping["exact"]:
        entry = mapping["exact"][text]
        # Disclosure only: does the NORMALIZED form of this raw value collide
        # with another standardized spelling? The exact match still wins; the
        # ambiguity is surfaced, never silently resolved.
        siblings = mapping["normalized"].get(_norm_client(text), ())
        ambiguity, candidates = "", ()
        if len(siblings) > 1:
            groups = {g for _, g in siblings}
            ambiguity = ("STANDARDIZED_CLIENT_AMBIGUOUS" if len(groups) == 1
                         else "GROUP_AMBIGUOUS")
            candidates = tuple(f"{s}|{g}" for s, g in siblings)
        return {
            "resolvedClient": entry["standardizedClient"],
            "group": entry["group"], "method": "EXACT", "status": "MAPPED",
            "isKeyAccount": entry["isKeyAccount"],
            "ambiguity": ambiguity, "candidates": candidates,
        }
    # No exact match. A normalized alias resolves ONLY if exactly one
    # candidate results (section I rule 2).
    siblings = mapping["normalized"].get(_norm_client(text), ())
    if len(siblings) == 1:
        std, group = siblings[0]
        return {"resolvedClient": std, "group": group,
                "method": "NORMALIZED_UNIQUE", "status": "MAPPED",
                "isKeyAccount": "", "ambiguity": "", "candidates": ()}
    if len(siblings) > 1:
        return {"resolvedClient": UNMAPPED_CLIENT, "group": UNMAPPED_CLIENT,
                "method": "NORMALIZED_AMBIGUOUS", "status": "UNMAPPED",
                "isKeyAccount": "", "ambiguity": "NORMALIZED_AMBIGUOUS",
                "candidates": tuple(f"{s}|{g}" for s, g in siblings)}
    return {"resolvedClient": UNMAPPED_CLIENT, "group": UNMAPPED_CLIENT,
            "method": "NONE", "status": "UNMAPPED", "isKeyAccount": "",
            "ambiguity": "", "candidates": ()}


# ---- Project Year (section H policy) ----

def project_year_profile(cells) -> dict:
    """Latest active PY, All-PY roll-up and denominator shares.

    QR-D06 is unapproved, so trend/lifecycle stay stratified by default. This
    publishes the SHARES a reader needs to see a cohort mix change for what it
    is, rather than drawing one unqualified line across cohorts.
    """
    years = sorted({c["projectYear"] for c in cells})
    per_year = {}
    for metric in METRICS:
        total = aggregate_metric(cells, metric)
        for year in years:
            agg = aggregate_metric([c for c in cells
                                    if c["projectYear"] == year], metric)
            per_year[(metric, year)] = {
                "numerator": agg["numerator"], "denominator": agg["denominator"],
                "rate": agg["rate"],
                "denominatorShare": ((agg["denominator"] / total["denominator"])
                                     if total["denominator"] else None),
            }
    return {
        "projectYears": years,
        "latestActive": years[-1] if years else None,
        "perYear": per_year,
        "trendPolicy": "STRATIFIED_BY_DEFAULT",
        "policyReason": REASON_PERIOD_POLICY_PENDING,
    }


# ---- QR-WP3 artifact builders ----

def _lineage(loaded: dict, mapping: dict | None = None) -> dict:
    base = {
        "Program_ID": PROGRAM_ID,
        "Work_Package_ID": WORK_PACKAGE_WP3,
        "Rule_Version": RULE_VERSION_WP3,
        "Input_Snapshot_ID": loaded["snapshot_id"],
        "Source_Hash": loaded["snapshot_id"],
    }
    if mapping is not None:
        base["Mapping_Hash"] = mapping["hash"]
    return base


def _metric_counts(cells) -> dict:
    """Per-metric eligible counts for a cell population (metric-independent)."""
    out = {}
    for metric in METRICS:
        agg = aggregate_metric(cells, metric)
        out[metric] = (agg["numerator"], agg["denominator"])
    return out


def build_dimension_catalog(cells, loaded: dict) -> list[dict]:
    """Every dimension value with its canonical code and support state.

    Architecturally-supported segments absent from the extract are emitted
    with SUPPORT_NOT_IN_EXTRACT and NO counts — never a zero row that a
    reader could mistake for measured performance (QR-INV-21).
    """
    lin = _lineage(loaded)
    rows = []
    for dimension, field, codes, unknown in DIMENSION_SPECS:
        buckets: dict[str, list] = defaultdict(list)
        for cell in cells:
            buckets[cell[field]].append(cell)
        for raw, group_cells in sorted(buckets.items()):
            code, known = canonical_dimension(raw, codes, unknown)
            counts = _metric_counts(group_cells)
            acc_n, acc_d = counts[METRIC_ACCURACY]
            comp_n, comp_d = counts[METRIC_COMPLETENESS]
            support = SUPPORT_OBSERVED
            reason = ""
            if not known:
                reason = f"unknown_{dimension.lower()}_value"
            if acc_d == 0 and comp_d == 0:
                support = SUPPORT_ZERO_ELIGIBLE_DENOMINATOR
            rows.append({
                **lin, "Dimension": dimension, "Raw_Value": raw,
                "Canonical_Code": code,
                "Display_Label": display_dimension(dimension, raw),
                "Support_State": support, "Cell_Count": len(group_cells),
                "Accuracy_Numerator": acc_n, "Accuracy_Denominator": acc_d,
                "Completeness_Numerator": comp_n,
                "Completeness_Denominator": comp_d,
                "Exception_Reason": reason,
            })
        # Segment is the one dimension with an architecturally-declared value
        # set, so absence is meaningful and must be published.
        if dimension == "Segment":
            observed = {c["segment"] for c in cells}
            for seg in ARCHITECTURALLY_SUPPORTED_SEGMENTS:
                if seg in observed:
                    continue
                rows.append({
                    **lin, "Dimension": dimension, "Raw_Value": "",
                    "Canonical_Code": SEGMENT_CODES[seg], "Display_Label": seg,
                    "Support_State": SUPPORT_NOT_IN_EXTRACT, "Cell_Count": 0,
                    # Deliberately BLANK, not 0 — a blank cannot be summed or
                    # read as measured zero performance.
                    "Accuracy_Numerator": "", "Accuracy_Denominator": "",
                    "Completeness_Numerator": "", "Completeness_Denominator": "",
                    "Exception_Reason": REASON_SUPPORT_CONTRACT_PENDING,
                })
    rows.sort(key=lambda r: (r["Dimension"], r["Support_State"],
                             r["Canonical_Code"], r["Raw_Value"]))
    return rows


def build_observed_combination_catalog(cells, loaded: dict) -> list[dict]:
    """Observed Source x Segment x Review Type x Coding Type combinations.

    Section H: absence from ONE extract is NOT_IN_EXTRACT. Only an
    authoritative dimensional support contract may declare
    STRUCTURALLY_UNSUPPORTED, and no such contract exists — so this function
    never emits that state.
    """
    lin = _lineage(loaded)
    buckets: dict[tuple, list] = defaultdict(list)
    for cell in cells:
        buckets[(cell["source"], cell["segment"], cell["reviewType"],
                 cell["codingType"])].append(cell)

    observed_keys = set(buckets)
    sources = sorted({c["source"] for c in cells})
    segments = sorted({c["segment"] for c in cells})
    reviews = sorted({c["reviewType"] for c in cells})
    codings = sorted({c["codingType"] for c in cells})

    rows = []
    for key in sorted(observed_keys):
        group_cells = buckets[key]
        counts = _metric_counts(group_cells)
        acc_d = counts[METRIC_ACCURACY][1]
        comp_d = counts[METRIC_COMPLETENESS][1]
        support = (SUPPORT_ZERO_ELIGIBLE_DENOMINATOR
                   if acc_d == 0 and comp_d == 0 else SUPPORT_OBSERVED)
        rows.append({
            **lin, "Combination_Key": "|".join(key),
            "Source_Code": canonical_dimension(key[0], SOURCE_CODES,
                                               UNKNOWN_SOURCE)[0],
            "Segment_Code": canonical_dimension(key[1], SEGMENT_CODES,
                                                UNKNOWN_SEGMENT)[0],
            "Review_Type_Code": canonical_dimension(key[2], REVIEW_TYPE_CODES,
                                                    UNKNOWN_REVIEW_TYPE)[0],
            "Coding_Type_Code": canonical_dimension(key[3], CODING_TYPE_CODES,
                                                    UNKNOWN_CODING_TYPE)[0],
            "Support_State": support, "Cell_Count": len(group_cells),
            "Accuracy_Denominator": acc_d, "Completeness_Denominator": comp_d,
            "Exception_Reason": "",
        })
    # Every combination the observed vocabulary could form but that does not
    # appear. This is the anti-fabrication record: it proves the grid is NOT
    # a Cartesian product and names why each hole is a hole.
    for src in sources:
        for seg in segments:
            for rev in reviews:
                for cod in codings:
                    key = (src, seg, rev, cod)
                    if key in observed_keys:
                        continue
                    rows.append({
                        **lin, "Combination_Key": "|".join(key),
                        "Source_Code": canonical_dimension(
                            src, SOURCE_CODES, UNKNOWN_SOURCE)[0],
                        "Segment_Code": canonical_dimension(
                            seg, SEGMENT_CODES, UNKNOWN_SEGMENT)[0],
                        "Review_Type_Code": canonical_dimension(
                            rev, REVIEW_TYPE_CODES, UNKNOWN_REVIEW_TYPE)[0],
                        "Coding_Type_Code": canonical_dimension(
                            cod, CODING_TYPE_CODES, UNKNOWN_CODING_TYPE)[0],
                        "Support_State": SUPPORT_NOT_IN_EXTRACT,
                        "Cell_Count": 0,
                        "Accuracy_Denominator": "",
                        "Completeness_Denominator": "",
                        "Exception_Reason": REASON_SUPPORT_CONTRACT_PENDING,
                    })
    rows.sort(key=lambda r: (r["Support_State"], r["Combination_Key"]))
    return rows


def build_client_mapping_resolution(cells, mapping: dict,
                                    loaded: dict) -> list[dict]:
    """One row per raw QA client with its resolution evidence."""
    lin = _lineage(loaded, mapping)
    buckets: dict[str, list] = defaultdict(list)
    for cell in cells:
        buckets[cell["client"]].append(cell)

    rows = []
    for raw, group_cells in sorted(buckets.items()):
        res = resolve_client(raw, mapping)
        counts = _metric_counts(group_cells)
        acc_n, acc_d = counts[METRIC_ACCURACY]
        comp_n, comp_d = counts[METRIC_COMPLETENESS]
        rows.append({
            **lin, "Raw_Client": raw,
            "Resolved_Client": res["resolvedClient"],
            "Client_Group": res["group"], "Mapping_Method": res["method"],
            "Mapping_Status": res["status"],
            "Is_Key_Account": res["isKeyAccount"],
            "Ambiguity_Flag": res["ambiguity"],
            "Ambiguous_Candidates": ";".join(res["candidates"]),
            "Cell_Count": len(group_cells),
            "Accuracy_Numerator": acc_n, "Accuracy_Denominator": acc_d,
            "Completeness_Numerator": comp_n,
            "Completeness_Denominator": comp_d,
            "Exception_Reason": (REASON_MAPPING_TEMPORALITY_PENDING
                                 if res["status"] == "MAPPED" else
                                 res["ambiguity"] or res["status"]),
        })
    rows.sort(key=lambda r: r["Raw_Client"])
    return rows


def build_client_group_reconciliation(cells, mapping: dict, loaded: dict,
                                      *, authorized: bool = False) -> list[dict]:
    """Group aggregates + the mapped/unmapped/enterprise conservation proof.

    Each cell contributes to EXACTLY ONE group via dict lookup, so the mapping
    can never multiply counts (QR-INV-11). Mapped + unmapped == enterprise is
    emitted as explicit rows so QR-INV-06 is auditable, not asserted.
    """
    lin = _lineage(loaded, mapping)
    by_group: dict[str, list] = defaultdict(list)
    clients_per_group: dict[str, set] = defaultdict(set)
    for cell in cells:
        res = resolve_client(cell["client"], mapping)
        key = res["group"] if res["status"] == "MAPPED" else UNMAPPED_CLIENT
        by_group[key].append(cell)
        clients_per_group[key].add(cell["client"])

    rows = []

    def _emit(scope_type, group_key, group_cells):
        for metric in METRICS:
            agg = aggregate_metric(group_cells, metric, authorized=authorized)
            n_clients = len(clients_per_group.get(group_key, set()))
            rows.append({
                **lin, "Scope_Type": scope_type, "Client_Group": group_key,
                "Metric": metric, "Numerator": agg["numerator"],
                "Denominator": agg["denominator"],
                "Rate": "" if agg["rate"] is None else repr(agg["rate"]),
                "Client_Count": n_clients if scope_type == "GROUP" else "",
                "Cell_Count": len(group_cells),
                "Single_Client_Group": ("Y" if scope_type == "GROUP"
                                        and n_clients == 1 else
                                        "N" if scope_type == "GROUP" else ""),
                # Section I: interim snapshot mapping caps group confidence at
                # Moderate until ownership and effective dating are approved.
                "Mapping_Confidence_Cap": ("MODERATE" if scope_type == "GROUP"
                                           else ""),
                "Support_State": agg["supportState"],
                "Authorization_State": agg["authorizationState"],
                "Exception_Reason": (REASON_MAPPING_TEMPORALITY_PENDING
                                     if scope_type == "GROUP" else ""),
            })

    for group_key in sorted(k for k in by_group if k != UNMAPPED_CLIENT):
        _emit("GROUP", group_key, by_group[group_key])
    _emit("UNMAPPED", UNMAPPED_CLIENT, by_group.get(UNMAPPED_CLIENT, []))
    mapped_cells = [c for k, v in by_group.items() if k != UNMAPPED_CLIENT
                    for c in v]
    _emit("MAPPED_TOTAL", "ALL_MAPPED", mapped_cells)
    _emit("ENTERPRISE", "ALL", cells)

    rows.sort(key=lambda r: (r["Scope_Type"], r["Client_Group"], r["Metric"]))
    return rows


def build_dimension_exceptions(cells, mapping: dict, loaded: dict) -> list[dict]:
    """Dimensional + mapping exceptions, deterministically identified."""
    lin = _lineage(loaded, mapping)
    found = []

    for dimension, field, codes, unknown in DIMENSION_SPECS:
        buckets: dict[str, list] = defaultdict(list)
        for cell in cells:
            buckets[cell[field]].append(cell)
        for raw, group_cells in sorted(buckets.items()):
            _, known = canonical_dimension(raw, codes, unknown)
            if known:
                continue
            counts = _metric_counts(group_cells)
            found.append({
                "Dimension": dimension, "Raw_Value": raw,
                "Exception_Type": "UNKNOWN_DIMENSION_VALUE", "Severity": SEV_P1,
                "Reason_Code": f"unknown_{dimension.lower()}_value",
                "Reason_Detail": (
                    f"{dimension} value {raw!r} is not in the governed code "
                    f"table; retained in conservation totals and excluded from "
                    f"named-slice claims"),
                "Affected_Cells": len(group_cells),
                "Affected_Accuracy_Denominator": counts[METRIC_ACCURACY][1],
                "Affected_Completeness_Denominator":
                    counts[METRIC_COMPLETENESS][1],
                "Publication_Impact": "BLOCK_NAMED_SLICE_CLAIM",
                "Resolution_Owner": "QA semantic owner",
            })

    # Mapping-file conflicts are recorded even when no QA client touches them:
    # a mapping that cannot resolve is a governance defect regardless of
    # whether today's extract happens to exercise it.
    qa_clients = {c["client"] for c in cells}
    for raw, conflict in sorted(mapping["conflicts"].items()):
        touched = raw in qa_clients
        affected = [c for c in cells if c["client"] == raw]
        counts = _metric_counts(affected)
        found.append({
            "Dimension": "Client_Group", "Raw_Value": raw,
            "Exception_Type": "OVERLAPPING_GROUP_MAPPING",
            "Severity": SEV_P0 if touched else SEV_P2,
            "Reason_Code": "duplicate_mapping_rows_conflicting_group",
            "Reason_Detail": (
                f"RawClient {raw!r} resolves to {conflict['rowCount']} mapping "
                f"rows with groups {list(conflict['groups'])}; blocking "
                f"conflict, never resolved first-wins. "
                f"{'AFFECTS the current QA extract' if touched else 'Not present in the current QA extract'}"),
            "Affected_Cells": len(affected),
            "Affected_Accuracy_Denominator": counts[METRIC_ACCURACY][1],
            "Affected_Completeness_Denominator": counts[METRIC_COMPLETENESS][1],
            "Publication_Impact": ("BLOCK_GROUP_CLAIM" if touched
                                   else "NONE_CURRENT_EXTRACT"),
            "Resolution_Owner": "Client mapping owner",
        })

    for raw in sorted(qa_clients):
        res = resolve_client(raw, mapping)
        if not res["ambiguity"]:
            continue
        affected = [c for c in cells if c["client"] == raw]
        counts = _metric_counts(affected)
        found.append({
            "Dimension": "Client", "Raw_Value": raw,
            "Exception_Type": res["ambiguity"], "Severity": SEV_P2,
            "Reason_Code": "normalized_alias_ambiguous",
            "Reason_Detail": (
                f"{raw!r} exact-matches one approved row, but its normalized "
                f"form collides with {list(res['candidates'])}. The exact "
                f"match stands; the ambiguity is DISCLOSED and must not be "
                f"independently resolved (QR-D12)"),
            "Affected_Cells": len(affected),
            "Affected_Accuracy_Denominator": counts[METRIC_ACCURACY][1],
            "Affected_Completeness_Denominator": counts[METRIC_COMPLETENESS][1],
            "Publication_Impact": ("QUALIFY_STANDARDIZED_CLIENT_DISCLOSURE"
                                   if res["ambiguity"]
                                   == "STANDARDIZED_CLIENT_AMBIGUOUS"
                                   else "BLOCK_GROUP_CLAIM"),
            "Resolution_Owner": "Client mapping owner",
        })

    found.sort(key=lambda r: (r["Severity"], r["Dimension"], r["Raw_Value"],
                              r["Exception_Type"]))
    rows = []
    for i, item in enumerate(found, start=1):
        rows.append({**lin, "Exception_ID": f"QR-DIM-{i:04d}",
                     **item, "Resolution_Status": "OPEN"})
    return rows


def _write_rows(path, fields, rows) -> int:
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(fields))
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in fields})
    return len(rows)


def write_dimension_catalog(path, rows) -> int:
    return _write_rows(path, DIMENSION_CATALOG_FIELDS, rows)


def write_observed_combination_catalog(path, rows) -> int:
    return _write_rows(path, OBSERVED_COMBINATION_FIELDS, rows)


def write_client_mapping_resolution(path, rows) -> int:
    return _write_rows(path, CLIENT_MAPPING_RESOLUTION_FIELDS, rows)


def write_client_group_reconciliation(path, rows) -> int:
    return _write_rows(path, CLIENT_GROUP_RECONCILIATION_FIELDS, rows)


def write_dimension_exceptions(path, rows) -> int:
    return _write_rows(path, DIMENSION_EXCEPTION_FIELDS, rows)


# --------------------------------------------------------------------------
# Period series and executive page model (QR-WP4 / sections E, F, L, M)
# --------------------------------------------------------------------------

RULE_VERSION_WP4 = "QR-WP4-1.0"
WORK_PACKAGE_WP4 = "QR-WP4"

# Section E — period maturity. QR-D05 (what declares a month closed, and the
# freshness SLA) is PENDING, so no month can be asserted CLOSED. The latest
# observed month is treated as PROVISIONAL and is excluded from any official
# movement claim; earlier months are ELIGIBLE_UNCONFIRMED — eligible for
# display, but their close state is unconfirmed rather than certified.
PERIOD_PROVISIONAL = "PROVISIONAL"
PERIOD_ELIGIBLE_UNCONFIRMED = "ELIGIBLE_UNCONFIRMED"

# Restricted-MVP attention vocabulary (architecture T.8). Healthy, Alert,
# Critical, and every lifecycle overlay are DELIBERATELY ABSENT: their policy
# gates (QR-D07/D08/D10/D11) are unresolved. Gate QR.28 fails the build if a
# forbidden word ever reaches an artifact.
ATTENTION_WATCH = "WATCH"
ATTENTION_INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
ATTENTION_DATA_UNAVAILABLE = "DATA_UNAVAILABLE"
# Evidence is present and the metric was measured; what is missing is the
# The ordinary state of a result that HAS been measured (QR-D53).
#
# This replaces `MEASURED_STANDARD_PENDING`. That label was coined on the
# premise that the source's `STD` columns were an unapproved *Standard* whose
# approval was outstanding — so a measured result was said to be waiting for
# something. `STD` means **Season to Date**, and no standard is pending merely
# because the source supplies season-to-date measurements. Nothing is awaited;
# the result is simply measured, and the comparison beside it says how it sits
# against Season to Date.
ATTENTION_MEASURED = "MEASURED"

# ---------------------------------------------------------------------------
# FOUR INDEPENDENT STATES (semantic correction).
#
# The previous model collapsed four unrelated questions into one `attention`
# value, and used INSUFFICIENT_EVIDENCE as the catch-all for "everything else".
# That produced the contradiction the release surfaced: `Insufficient evidence`
# beside `n=330,549`, while the Tier 2 explanation called the same population
# large and reliable. The evidence was never the problem.
#
# These four are answered separately and may never be substituted for one
# another:
#
#   Evidence_State       is the measurement supported by data?
#   Governance_Readiness may the governed framework interpret it?
#   Severity_State       may a severity be assigned?
#   Trend_State          may movement be classified?
# ---------------------------------------------------------------------------
EVIDENCE_SUFFICIENT = "SUFFICIENT"
EVIDENCE_LIMITED = "LIMITED"
EVIDENCE_UNAVAILABLE = "UNAVAILABLE"

READINESS_READY = "READY"
READINESS_PENDING = "PENDING"

SEVERITY_ASSIGNABLE = "ASSIGNABLE"
SEVERITY_NOT_ASSIGNABLE = "NOT_ASSIGNABLE"

TREND_CLASSIFIED = "CLASSIFIED"
TREND_NOT_CLASSIFIED = "NOT_CLASSIFIED"

# Authorized reasons to call for attention. DELIBERATELY EMPTY.
#
# The only rule previously in force was "observed below the source benchmark".
# Under QR-D53 that rule is not merely unapproved, it is INVALID: the
# comparator is Season to Date, a descriptive historical measure computed from
# these same observations. Being below one's own season average is arithmetic,
# not a concern — in any season roughly half of all periods must be. Emitting
# Watch from the sign of a Season-to-Date delta would manufacture alarm from
# ordinary variation.
#
# No watch rule is created by this remediation. The branch is retained so a
# genuinely authorized rule can be added later without reopening the state
# model.
AUTHORIZED_WATCH_RULES: tuple = ()
PERMITTED_ATTENTION_STATES = (ATTENTION_WATCH, ATTENTION_INSUFFICIENT_EVIDENCE,
                              ATTENTION_MEASURED,
                              ATTENTION_DATA_UNAVAILABLE)

# No approved rule converts a difference into a judgment. This is a REAL and
# independent governance gap: it is true of any comparator, and it is NOT a
# consequence of the STD misreading. Retained, reworded.
REASON_NO_AUTHORIZED_JUDGMENT_RULE = "NO_AUTHORIZED_JUDGMENT_RULE"
REASON_NO_ELIGIBLE_UNITS = "NO_ELIGIBLE_UNITS"
# Plain observations. They record WHAT IS TRUE and may never drive state.
REASON_BELOW_SEASON_TO_DATE = "CURRENT_BELOW_SEASON_TO_DATE"
REASON_ABOVE_SEASON_TO_DATE = "CURRENT_ABOVE_SEASON_TO_DATE"
REASON_NOT_COMPARABLE = "SEASON_TO_DATE_NOT_COMPARABLE"
# The scope already IS the season, so no comparison is offered.
REASON_SCOPE_IS_SEASON_TO_DATE = "SCOPE_IS_SEASON_TO_DATE"

PERIOD_MATURITY_FIELDS = (
    "Program_ID", "Work_Package_ID", "Rule_Version", "Input_Snapshot_ID",
    "Source_Hash", "Month", "Period_State", "Metric",
    "Numerator", "Denominator", "Current_Period_Rate",
    "Season_To_Date_Rate", "Delta_PP", "Comparison_State",
    "Not_Comparable_Reason", "Cell_Count", "Attention_State", "Reason_Codes",
    "Official_Movement_Eligible", "Authorization_State",
)


def attention_state(bm: dict) -> dict:
    """Restricted-MVP attention for one comparison result (architecture T.8).

    SEMANTIC CORRECTION (QR-D53). Two defects have been removed here in turn.

    First, this function answered four unrelated questions with one value and
    used INSUFFICIENT_EVIDENCE as the catch-all, producing `Insufficient
    evidence` beside `n=330,549`. The evidence was never the problem.

    Second — corrected now — the replacement label said the STANDARD was
    pending. It is not: `STD` in the source means **Season to Date**, so the
    comparator is a measurement the source already supplies, fully defined.
    Nothing is pending about it. A measured result is simply MEASURED.

    What remains genuinely outstanding is narrower and unrelated to `STD`: no
    approved rule converts a difference of any size into a judgment. That is
    carried as a reason code, not as a qualifier on the measurement.

    Returns the four states independently, plus the visible `attention`:

    - No eligible denominator -> evidence UNAVAILABLE, DATA_UNAVAILABLE.
    - Measured over eligible units -> evidence SUFFICIENT, visible MEASURED.
    - WATCH requires an AUTHORIZED watch rule. Sitting below Season to Date is
      NOT one — it is ordinary variation around one's own season average, and
      is recorded as an observation without driving the state.
    """
    # (a) EVIDENCE — a statement about the DATA only. Governance never enters.
    #
    # No approved minimum-denominator or evidence-quality policy exists
    # (QR-D07 unresolved), so evidence sufficiency is NOT inferred from sample
    # SIZE — inventing a threshold here would be an unauthorized rule. What is
    # governed is whether eligible units existed and the metric was measured
    # over them. `SUFFICIENT` therefore asserts MEASURABILITY, not statistical
    # adequacy, and the absence of an approved adequacy policy is carried as a
    # governance-readiness item rather than smuggled into the evidence label.
    if bm["denominator"] == 0:
        return {
            "attention": ATTENTION_DATA_UNAVAILABLE,
            "reasons": (REASON_NO_ELIGIBLE_UNITS,),
            "evidenceState": EVIDENCE_UNAVAILABLE,
            "governanceReadiness": READINESS_PENDING,
            "severityState": SEVERITY_NOT_ASSIGNABLE,
            "trendState": TREND_NOT_CLASSIFIED,
        }
    evidence_state = EVIDENCE_SUFFICIENT

    # (b) GOVERNANCE READINESS — a statement about US only. Population never
    #     enters. The one genuine gap is that no approved rule turns a
    #     difference into a judgment; the comparator itself is NOT in question.
    reasons = [REASON_NO_AUTHORIZED_JUDGMENT_RULE]
    if bm["comparisonState"] == CMP_NOT_COMPARABLE:
        if bm["notComparableReason"] == NC_SELF_COMPARISON:
            reasons.append(REASON_SCOPE_IS_SEASON_TO_DATE)
        else:
            reasons.append(REASON_NOT_COMPARABLE)
    elif bm["comparisonState"] == CMP_BELOW:
        # A true observation, recorded as such. It does NOT justify calling for
        # attention: half of all periods sit below their own season average.
        reasons.append(REASON_BELOW_SEASON_TO_DATE)
    elif bm["comparisonState"] == CMP_ABOVE:
        # Recorded symmetrically. Above Season to Date is equally not a verdict.
        reasons.append(REASON_ABOVE_SEASON_TO_DATE)
    readiness = READINESS_PENDING          # no authorized judgment rule
    severity_state = SEVERITY_NOT_ASSIGNABLE
    trend_state = TREND_NOT_CLASSIFIED     # QR-D08 unresolved

    # (c) VISIBLE STATE — derived from the four, never substituting one for
    #     another. Watch requires an AUTHORIZED rule; there is none, and the
    #     SIGN of a Season-to-Date delta may never stand in for one.
    if AUTHORIZED_WATCH_RULES:
        attention = ATTENTION_WATCH
    elif evidence_state == EVIDENCE_LIMITED:
        attention = ATTENTION_INSUFFICIENT_EVIDENCE
    else:
        attention = ATTENTION_MEASURED

    return {
        "attention": attention,
        "reasons": tuple(dict.fromkeys(reasons)),
        "evidenceState": evidence_state,
        "governanceReadiness": readiness,
        "severityState": severity_state,
        "trendState": trend_state,
    }


def build_period_series(cells, master: dict) -> dict:
    """Per-month current rate, Season-to-Date rate and delta, per metric.

    A SINGLE MONTH is the scope at which the current-vs-Season-to-Date
    comparison is genuinely defined: the month is a proper part of the season,
    so the two sides are different quantities. (Any scope spanning the whole
    season is caught by the self-comparison guard in
    `compare_to_season_to_date` and reports no delta.)

    The latest observed month is PROVISIONAL (QR-D05 pending) and carries
    `officialMovementEligible = False`. No movement is classified anywhere in
    this function: `IMPROVING` / `DECLINING` need the practical thresholds and
    evidence test of QR-D08, which are unresolved.
    """
    months = sorted({c["month"] for c in cells})
    latest = months[-1] if months else None
    series = {}
    for metric in METRICS:
        points = []
        for month in months:
            month_cells = [c for c in cells if c["month"] == month]
            # `season_months` is NOT passed: a single month is by construction
            # a proper subset of the season, so the guard cannot apply.
            cmp_ = compare_to_season_to_date(month_cells, metric, master)
            state = (PERIOD_PROVISIONAL if month == latest
                     else PERIOD_ELIGIBLE_UNCONFIRMED)
            att = attention_state(cmp_)
            points.append({
                "month": month, "periodState": state,
                "cellCount": len(month_cells),
                "numerator": cmp_["numerator"],
                "denominator": cmp_["denominator"],
                "currentRate": cmp_["currentRate"],
                "seasonToDateRate": cmp_["seasonToDateRate"],
                "delta": cmp_["delta"],
                "deltaPP": cmp_["deltaPP"],
                "comparisonState": cmp_["comparisonState"],
                "notComparableReason": cmp_["notComparableReason"],
                "attention": att["attention"], "reasons": att["reasons"],
                "officialMovementEligible": state != PERIOD_PROVISIONAL,
                "authorizationState": cmp_["authorizationState"],
            })
        series[metric] = points
    closed = [m for m in months if m != latest]
    return {"months": months, "latestMonth": latest,
            "latestClosedMonth": closed[-1] if closed else None,
            "provisionalMonth": latest, "series": series,
            "movementPolicy": "NOT_CLASSIFIED_PENDING_QR_D08"}


def build_period_maturity_rows(cells, master: dict, loaded: dict) -> list[dict]:
    ps = build_period_series(cells, master)
    lin = {"Program_ID": PROGRAM_ID, "Work_Package_ID": WORK_PACKAGE_WP4,
           "Rule_Version": RULE_VERSION_WP4,
           "Input_Snapshot_ID": loaded["snapshot_id"],
           "Source_Hash": loaded["snapshot_id"]}
    rows = []
    for metric, points in ps["series"].items():
        for p in points:
            rows.append({
                **lin, "Month": p["month"], "Period_State": p["periodState"],
                "Metric": metric, "Numerator": p["numerator"],
                "Denominator": p["denominator"],
                "Current_Period_Rate": ("" if p["currentRate"] is None
                                        else repr(p["currentRate"])),
                "Season_To_Date_Rate": ("" if p["seasonToDateRate"] is None
                                        else repr(p["seasonToDateRate"])),
                "Delta_PP": ("" if p["deltaPP"] is None
                             else repr(p["deltaPP"])),
                "Comparison_State": p["comparisonState"],
                "Not_Comparable_Reason": p["notComparableReason"],
                "Cell_Count": p["cellCount"],
                "Attention_State": p["attention"],
                "Reason_Codes": ";".join(p["reasons"]),
                "Official_Movement_Eligible": ("Y" if p["officialMovementEligible"]
                                               else "N"),
                "Authorization_State": p["authorizationState"],
            })
    rows.sort(key=lambda r: (r["Metric"], r["Month"]))
    return rows


def write_period_maturity(path, rows) -> int:
    return _write_rows(path, PERIOD_MATURITY_FIELDS, rows)


def _slice_rows(cells, master, dimension, *, display=None):
    """Per-value measurement + attention for one dimension (the 'where to look'
    strip). Sorted deterministically by canonical value.

    These slices span every month, so each one already IS a season-to-date
    figure for its dimension value. The self-comparison guard therefore
    suppresses their deltas: the strip reports WHERE the volume and the rates
    are, not a manufactured difference against themselves.
    """
    season_months = sorted({c["month"] for c in cells})
    buckets: dict[str, list] = defaultdict(list)
    for cell in cells:
        buckets[cell[dimension]].append(cell)
    out = []
    for value in sorted(buckets):
        group_cells = buckets[value]
        entry = {"value": value,
                 "display": display(value) if display else value,
                 "metrics": {}}
        for metric in METRICS:
            cmp_ = compare_to_season_to_date(group_cells, metric, master,
                                             season_months=season_months)
            att = attention_state(cmp_)
            entry["metrics"][metric] = {**cmp_, **att}
        out.append(entry)
    return out


def build_page_model(cells, mapping: dict, master: dict, loaded: dict, *,
                     as_of: str, exceptions=None) -> dict:
    """The complete semantic result object the Quality Radar page renders.

    Everything the page displays is computed HERE. The renderer formats this
    object and performs no metric, benchmark, trend, attention or confidence
    logic of its own (acceptance gate QR-AC-ENG-01).
    """
    exceptions = list(exceptions or [])
    period = build_period_series(cells, master)

    # --- Layer 2: Executive Quality Pulse (two independent metric cards) ---
    #
    # THE ENTERPRISE FIGURE SPANS EVERY MONTH, so it already IS the enterprise
    # Season-to-Date rate. The self-comparison guard therefore returns
    # NOT_COMPARABLE / SCOPE_IS_SEASON_TO_DATE and the card publishes no delta.
    #
    # This corrects a real published defect. The prior release compared the
    # all-months enterprise rate (0.938841 Accuracy) against a denominator-
    # reweighted blend of the source's own season-to-date values (0.938825) and
    # printed the +0.0017 pp residue as an executive signal. That number was
    # not a performance difference; it was the arithmetic of regrouping the
    # same observations. The genuine comparison is carried at MONTH scope, in
    # `period`, and the headline names the latest CLOSED month.
    pulse = {}
    for metric in METRICS:
        cmp_ = compare_to_season_to_date(cells, metric, master,
                                         season_months=period["months"])
        att = attention_state(cmp_)
        pulse[metric] = {**cmp_, **att}

    # The headline comparison: latest CLOSED month vs Season to Date. The
    # provisional month is excluded from the official comparison (QR.30), and
    # the enterprise season-to-date rate is carried alongside so the reader
    # sees both quantities and their difference.
    headline = {}
    _closed_month = period.get("latestClosedMonth")
    for metric in METRICS:
        point = next((p for p in period["series"][metric]
                      if p["month"] == _closed_month), None)
        headline[metric] = {
            "month": _closed_month or "",
            "currentRate": point["currentRate"] if point else None,
            "seasonToDateRate": (point["seasonToDateRate"] if point
                                 else pulse[metric]["seasonToDateRate"]),
            "deltaPP": point["deltaPP"] if point else None,
            "comparisonState": (point["comparisonState"] if point
                                else CMP_NOT_COMPARABLE),
            "notComparableReason": (point["notComparableReason"] if point
                                    else NC_NO_ELIGIBLE_UNITS),
            "denominator": point["denominator"] if point else 0,
            "seasonDenominator": pulse[metric]["denominator"],
            "seasonRate": pulse[metric]["currentRate"],
        }

    # Portfolio label: the WORSE authorized state, with BOTH components always
    # named. Never an average, never a composite score (QR-INV-10).
    # Ordering is by how much the state LIMITS interpretation, not by how bad
    # performance is — none of these is a performance verdict. Data unavailable
    # limits most; a measured result limits least.
    order = {ATTENTION_DATA_UNAVAILABLE: 3, ATTENTION_WATCH: 2,
             ATTENTION_INSUFFICIENT_EVIDENCE: 1,
             ATTENTION_MEASURED: 0}
    worst = max(PERMITTED_ATTENTION_STATES,
                key=lambda s: order[s] if any(
                    pulse[m]["attention"] == s for m in METRICS) else -1)
    portfolio = {
        "attention": worst,
        "components": {m: pulse[m]["attention"] for m in METRICS},
        "isComposite": False,
    }

    # --- Layer 3: "where to look" strip ---
    strip = {
        "Source": _slice_rows(cells, master, "source", display=display_source),
        "Segment": _slice_rows(cells, master, "segment"),
        "Review_Type": _slice_rows(cells, master, "reviewType"),
    }
    observed_segments = {c["segment"] for c in cells}
    strip_absent_segments = [s for s in ARCHITECTURALLY_SUPPORTED_SEGMENTS
                             if s not in observed_segments]

    # --- Layer 6: Client Group risk surface (section M contract) ---
    by_group: dict[str, list] = defaultdict(list)
    clients_per_group: dict[str, set] = defaultdict(set)
    for cell in cells:
        res = resolve_client(cell["client"], mapping)
        key = res["group"] if res["status"] == "MAPPED" else UNMAPPED_CLIENT
        by_group[key].append(cell)
        clients_per_group[key].add(cell["client"])

    groups = []
    for name in sorted(by_group):
        gcells = by_group[name]
        entry = {"group": name, "clientCount": len(clients_per_group[name]),
                 "cellCount": len(gcells),
                 "singleClient": len(clients_per_group[name]) == 1,
                 "mappingConfidenceCap": "MODERATE",
                 "isUnmapped": name == UNMAPPED_CLIENT, "metrics": {}}
        for metric in METRICS:
            cmp_ = compare_to_season_to_date(gcells, metric, master,
                                             season_months=period["months"])
            att = attention_state(cmp_)
            entry["metrics"][metric] = {**cmp_, **att}
        groups.append(entry)

    # Section M ranking: attention severity, then denominator, then canonical
    # Group ID. The former "worst deficit equivalents" rank key is GONE — it
    # measured a shortfall against a required level, and Season to Date
    # requires nothing. Ranking by it would have ordered the executive surface
    # by an artefact of the STD misreading. Population is the honest
    # tie-breaker: it says where the most reviewed work sits.
    def _rank(g):
        sev = max(order[g["metrics"][m]["attention"]] for m in METRICS)
        max_den = max(g["metrics"][m]["denominator"] for m in METRICS)
        return (-sev, -max_den, g["group"])

    groups.sort(key=_rank)
    max_rows = 12
    shown, hidden = groups[:max_rows], groups[max_rows:]
    hidden_den = sum(max(g["metrics"][m]["denominator"] for m in METRICS)
                     for g in hidden)
    shown_den = sum(max(g["metrics"][m]["denominator"] for m in METRICS)
                    for g in shown)

    p0 = [e for e in exceptions if e.get("Severity") == SEV_P0]
    model = {
        "programId": PROGRAM_ID, "workPackageId": WORK_PACKAGE_WP4,
        "ruleVersion": RULE_VERSION_WP4, "asOf": as_of,
        "inputSnapshotId": loaded["snapshot_id"],
        "mappingHash": mapping["hash"],
        "resultCellCount": len(cells),
        "comparatorType": COMPARATOR_TYPE_SEASON_TO_DATE,
        "comparatorLabel": COMPARATOR_LABEL,
        "seasonToDateTranslation": dict(SEASON_TO_DATE_TRANSLATION),
        "authorizationState": AUTHORIZATION_PENDING,
        "permittedAttentionStates": list(PERMITTED_ATTENTION_STATES),
        "pulse": pulse, "headline": headline, "portfolio": portfolio,
        "period": period,
        "strip": strip, "absentSegments": strip_absent_segments,
        "clientGroups": {
            "shown": shown, "hiddenCount": len(hidden),
            "hiddenDenominator": hidden_den, "shownDenominator": shown_den,
            "totalGroups": len(groups), "maxRows": max_rows,
        },
        "projectYear": project_year_profile(cells),
        "exceptionCount": len(exceptions),
        "blockingExceptionCount": len(p0),
        "policyPending": ["QR-D0%d" % i for i in range(1, 10)] +
                         ["QR-D%d" % i for i in range(10, 19)],
    }
    # QR-WP4.2 — the executive projections. Built HERE, upstream of the
    # renderer, from the model that has just been assembled. The renderer only
    # formats them and must never import the translation layer: that would let
    # a renderer classify evidence, readiness or severity, which is exactly the
    # boundary QR-AC-ENG-01 exists to hold.
    model["executive"] = _executive_projections(model)
    # D-75 — the Phase 1 target model, built from CANONICAL RECORDS rather than
    # from the model above. The two paths are deliberately independent: the
    # target verdict must not inherit any assumption of the legacy comparator
    # layer, and building it from the adapter keeps the extract's column names
    # in exactly one place.
    model["target"] = build_target_model(
        load_canonical_records(), mapping, as_of=as_of,
        snapshot_id=loaded.get("inputSnapshotId", ""),
        mapping_hash=(mapping or {}).get("hash", ""),
        # Computed here, from the same inputs the artifact writer uses, so the
        # published disclosure and the published artifact are one computation.
        dimension_exceptions=build_dimension_exceptions(cells, mapping, loaded))
    return model


def _executive_projections(model: dict) -> dict:
    """Tier 1 / Tier 2 / Tier 3 projections for a completed page model."""
    import quality_signal_translation as _t
    import quality_signal_projection as _p
    signals = _t.build_signals_from_model(model)
    blind_spots = _t.build_blind_spots(signals)
    return {
        # Clock-free by contract (QR.39): as_of is provenance, not
        # analysis, and must not reach the analytical model.
        "tier1": _p.tier1_projection(signals, as_of=""),
        "tier2": [_p.tier2_projection(s) for s in signals],
        "tier3": [_p.tier3_projection(s) for s in signals],
        "operational": [_p.tier3_projection(b) for b in blind_spots],
        "signalCount": len(signals),
        "blindSpotCount": len(blind_spots),
    }
