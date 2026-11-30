"""CAP-WP1 Track B — the live Capacity producer.

Program_ID=CAP · Work_Package_ID=CAP-WP1 · Track=B
Specification: CAP-WP1_CAPACITY_SIGNAL_ARCHITECTURE.md §2-3

Transforms the CURRENT repository capacity payload into the canonical
semantic model. It hand-codes no demonstration values: every observation is
built from `capacity_needed.build_capacity_needed()` output, which in turn
reads the governed sources.

The single most important behaviour here is what happens when a lane cannot
be evaluated. The existing payload signals that with `confidence ==
"Cannot Evaluate"` and `None` values. Those become `NOT_CALCULABLE`
observations carrying **no number at all** -- not zero, not a placeholder --
so nothing downstream can compare against them or rank them as healthy. That
is CAP-M0 finding 1's lesson applied to capacity: an absent measure must not
be representable as a comfortable one.

Source mapping (specification §3)
---------------------------------
| Semantic field | Repository source | Calculation | State behaviour |
|---|---|---|---|
| REQUIRED_PRODUCTION | Pulse commitments − season-to-date | `volumeRemaining` | MISSING when absent |
| AVAILABLE capacity | Gamma/daily staffing proxy | `available` (FTE) | MISSING when proxy unusable |
| required capacity | demand ÷ working days ÷ (CPH × hours) | `neededDeadlineTrue*` / `neededYearEnd*` | NOT_CALCULABLE when CPH unknown |
| CURRENT_RESIDUAL | available − needed | `gap` (FTE) | NOT_CALCULABLE when either side absent |
| goal state | `Quarterly_Goals.csv` via dashboard | `quarter.goalState` | UNSET_SOURCE honoured |
| freshness | feed max date vs governed clock | `stalenessDays` | drives evidence only |
| coverage | resolved-goal exposure share | `cphPlanCoveragePct` | drives coverage disclosure |
"""
from __future__ import annotations

from datetime import date

import paths
import execution_clock
import capacity_needed as cn_needed
import capacity_semantics as cs
import canonical_numeric as cn

PRODUCER_CONTRACT_VERSION = "CAP-PROD-1.0"

#: The existing payload's own "cannot evaluate" token.
CANNOT_EVALUATE = "Cannot Evaluate"

#: Lane capacity is expressed in coders (FTE); demand in charts.
UNIT_FTE = "coders"
UNIT_CHARTS = "charts"


def _prov(source: str, *, source_date=None, population=None, period=None,
          method=None, authority=None, final=True, basis="observed",
          scenario=cs.BASELINE) -> cs.Provenance:
    return cs.Provenance(source=source, source_date=source_date,
                         population=population, period=period, method=method,
                         authority=authority, final=final,
                         scenario_scope=scenario, basis=basis)


def _obs(name, kind, value, unit, prov, *, unusable_state=cs.MISSING,
         semantic_type=cn.FRACTIONAL_COUNT) -> cs.CapacityObservation:
    """Build an observation, mapping absence to an explicit unusable state.

    `unusable_state` lets a caller distinguish "the source did not supply
    this" (MISSING) from "the inputs exist but the result is undefined"
    (NOT_CALCULABLE). Collapsing those two would tell an executive to chase
    a data feed when the real problem is an undefined calculation.
    """
    if value is None:
        return cs.CapacityObservation(name=name, kind=kind, value=None,
                                      state=unusable_state, unit=unit,
                                      provenance=prov,
                                      semantic_type=semantic_type)
    return cs.observation(name, kind, float(value), unit, prov,
                          semantic_type=semantic_type)


# --------------------------------------------------------------------------
# Evidence and readiness from live signals
# --------------------------------------------------------------------------
def lane_evidence(row: dict, *, reconciled: bool | None = True) -> cs.Evidence:
    """Evidential strength from the lane's own freshness and coverage."""
    coverage = row.get("cphPlanCoveragePct")
    if coverage is None:
        # Downstream lanes carry no plan-coverage measure; their basis is
        # empirical throughput over the feed-aligned window, which is full
        # coverage of the population they claim to describe.
        coverage = 1.0 if row.get("kind") == "downstream" else None
    return cs.Evidence(
        freshness_days=row.get("stalenessDays"),
        coverage_pct=coverage,
        sources_agree=None if row.get("proxySane") is None
        else bool(row.get("proxySane")),
        reconciled=reconciled,
        population_sufficient=row.get("proxySane"),
    )


def lane_readiness(goal_sourced: bool) -> cs.Readiness:
    """Institutional readiness.

    Every field here is deliberately conservative and traceable to
    CAP-CAP-1.0 §28: no owner is recorded anywhere in the repository
    (CAP-U-02), and no governed materiality threshold exists (CAP-U-01). Both
    are reported as absent rather than guessed.
    """
    return cs.Readiness(
        goal_approved=goal_sourced,
        scenario_approved=True,        # no scenario adjustments are in force
        recovery_authorized=True,      # no recovery is being counted
        owner=None,                    # CAP-U-02: none recorded
        action_defined=True,
        threshold_defined=False,       # CAP-U-01: none approved
    )


# --------------------------------------------------------------------------
# Observations from a lane row
# --------------------------------------------------------------------------
def lane_observations(row: dict, as_of: str, clock_date: date) -> dict:
    """The canonical observations for one capacity lane."""
    lane = row.get("lane") or "(unnamed lane)"
    kind = row.get("kind")
    # N-A4. This used to read
    #     source_date = (clock_date - timedelta(days=stale)).isoformat()
    # which manufactured a SOURCE date out of an EXECUTION date. The two are
    # different facts (the standing principle), and the reconstruction is only
    # ever accidentally right: `stalenessDays` is computed against the
    # CALENDAR today while `clock_date` is the governed execution clock, so
    # any divergence between them silently moved the provenance date off the
    # day the evidence actually covers. The producer now carries the lane's
    # real feed maximum, which `capacity_needed` already observed.
    source_date = row.get("feedMaxDate") or None

    demand_prov = _prov(
        paths.COMMITMENTS_XLSX.name, source_date=source_date,
        population=(f"{lane} · coding types: "
                    + ", ".join(t.get("codingType") or "—"
                                for t in (row.get("codingTypeLanes") or []))
                    if row.get("codingTypeLanes") else lane),
        period="remaining season",
        method="committed onshore volume minus season-to-date",
        authority="Operations", final=True, basis="observed")
    capacity_prov = _prov(
        row.get("proxySource") or "staffing proxy", source_date=source_date,
        population=lane, period=row.get("basisWindow"),
        method="daily staffed-coder proxy",
        authority="Operations", final=True, basis="inferred")
    required_prov = _prov(
        "derived", source_date=source_date, population=lane,
        period=row.get("basisWindow"),
        method=("Sum over coding types of (type remaining / type CPH); "
                "hours summed, then converted to coders. No blended lane "
                "rate is used as an input."),
        authority="Operations", final=True, basis="forecast")

    # A lane the payload cannot evaluate yields NOT_CALCULABLE, never zero.
    unusable = (cs.NOT_CALCULABLE if row.get("confidence") == CANNOT_EVALUATE
                else cs.MISSING)

    needed = (row.get("neededDeadlineTrueCurrent")
              if kind != "downstream" else row.get("neededYearEndCurrent"))

    # Wave 3: the coding-type composition of the lane travels with the lane,
    # so a downstream consumer can see WHAT the demand is made of without
    # re-deriving it. Work function is the lane's own dimension (the staffing
    # proxy is a coding-coder count, so an audit lane is a different lane).
    type_lanes = row.get("codingTypeLanes") or []
    return {
        "lane": lane,
        "workFunction": row.get("workFunction"),
        "codingTypes": [t.get("codingType") for t in type_lanes],
        "codingTypeCount": len(type_lanes),
        "requiredHoursCurrent": row.get("requiredHoursCurrent"),
        "unsupportedRemainingCharts": row.get("unsupportedRemainingCharts"),
        "demand": _obs(f"Remaining committed volume ({lane})",
                       "REQUIRED_PRODUCTION", row.get("volumeRemaining"),
                       UNIT_CHARTS, demand_prov, unusable_state=unusable),
        "capacity": _obs(f"Effective capacity ({lane})", "AVAILABLE",
                         row.get("available"), UNIT_FTE, capacity_prov,
                         unusable_state=unusable),
        "required": _obs(f"Required capacity ({lane})", "MODELED",
                         needed, UNIT_FTE, required_prov,
                         unusable_state=unusable),
        "residual": _obs(f"Capacity residual ({lane})", "CURRENT_RESIDUAL",
                         row.get("gap"), UNIT_FTE, required_prov,
                         unusable_state=unusable,
                         semantic_type=cn.RESIDUAL),
        "row": row,
    }


# --------------------------------------------------------------------------
# Demand bridge from live data (specification §4 of the brief)
# --------------------------------------------------------------------------
def demand_bridge(lanes: list[dict]) -> cs.Bridge:
    """Committed volume reconciled to remaining demand.

    Kept SEPARATE from the capacity residual: one is a volume ledger in
    charts, the other is a staffing comparison in coders. Conflating them is
    the specific error §4 of the brief forbids.
    """
    total_remaining = 0.0
    calculable = True
    for obs in lanes:
        d = obs["demand"]
        if not d.comparable:
            calculable = False
            break
        total_remaining += float(d.value)

    prov = _prov(paths.COMMITMENTS_XLSX.name,
                 method="sum of lane remaining committed volume",
                 authority="Operations", final=True)
    opening = (cs.observation("Remaining committed volume", "BACKLOG",
                              total_remaining, UNIT_CHARTS, prov)
               if calculable
               else cs.CapacityObservation(
                   name="Remaining committed volume", kind="BACKLOG",
                   value=None, state=cs.NOT_CALCULABLE, unit=UNIT_CHARTS,
                   provenance=prov))
    # No governed scope, scenario or exclusion adjustments are in force in
    # the current data. The bridge is therefore the opening position with an
    # empty, EXPLICIT adjustment set rather than an implied one.
    return cs.Bridge(name="Demand bridge", opening=opening, terms=[])


# --------------------------------------------------------------------------
# Signal production (specification §6 of the brief)
# --------------------------------------------------------------------------
def lane_signal(obs: dict, goal_sourced: bool, horizon_days: int | None,
                constraint_date: str | None) -> cs.CapacitySignal:
    """One governed signal per lane, chosen by the lane's actual state."""
    row = obs["row"]
    lane = obs["lane"]
    residual, capacity, required = obs["residual"], obs["capacity"], obs["required"]
    evidence = lane_evidence(row)
    readiness = lane_readiness(goal_sourced)
    prov = residual.provenance

    variance, variance_state = cs.variance_between(capacity, required)

    # A lane that cannot be evaluated produces an UNCERTAINTY signal -- never
    # an all-clear, and never a shortfall it cannot substantiate.
    if not residual.comparable:
        return cs.CapacitySignal(
            signal_class=cs.FORECAST_UNCERTAINTY, scope=lane,
            observation=residual, reference=required, variance=None,
            variance_state=residual.state, horizon_days=horizon_days,
            constraint_date=None, persistence_days=None, evidence=evidence,
            readiness=readiness, action=cs.RESOLVE_DATA, owner=None,
            impact=None, provenance=prov)

    value = float(residual.value)
    if value < 0:
        # Capacity is short against the deadline-true requirement NOW.
        return cs.CapacitySignal(
            signal_class=cs.CURRENT_SHORTFALL, scope=lane,
            observation=residual, reference=required, variance=value,
            variance_state=variance_state, horizon_days=0,
            constraint_date=constraint_date, persistence_days=None,
            evidence=evidence, readiness=readiness, action=cs.ADD_CAPACITY,
            owner=None, impact=None, provenance=prov)

    # Positive residual. It is only ALL_CLEAR if the evidence supports the
    # claim; otherwise it is a bounded uncertainty rather than good news.
    if evidence.strength() in (cs.WEAK, cs.INSUFFICIENT):
        return cs.CapacitySignal(
            signal_class=cs.FORECAST_UNCERTAINTY, scope=lane,
            observation=residual, reference=required, variance=value,
            variance_state=variance_state, horizon_days=horizon_days,
            constraint_date=None, persistence_days=None, evidence=evidence,
            readiness=readiness, action=cs.RESOLVE_DATA, owner=None,
            impact=None, provenance=prov)

    return cs.CapacitySignal(
        signal_class=cs.ALL_CLEAR, scope=lane, observation=residual,
        reference=required, variance=value, variance_state=variance_state,
        horizon_days=horizon_days, constraint_date=None,
        persistence_days=None, evidence=evidence, readiness=readiness,
        action=cs.NONE_REQUIRED, owner=None, impact=None, provenance=prov)


def build_capacity_projection(capacity_data: dict | None,
                              dashboard: dict | None = None) -> dict | None:
    """The full governed Capacity projection: model, bridges, signals, tiers.

    Returns None when the underlying Capacity payload is absent, matching the
    existing conditional-tab pattern.
    """
    if not capacity_data:
        return None

    rows = list(capacity_data.get("coding") or []) + \
        list(capacity_data.get("downstream") or [])
    if not rows:
        return None

    # N-A4. `asOf` is the SOURCE DATA-THROUGH date, not the run date. It used
    # to fall back to `calendarTodayStr`/`todayStr` — both execution facts —
    # so on any day the feeds lagged the build the page dated the evidence to
    # a day it did not cover, and the freshness cell could not distinguish
    # "data through today" from "built today". It now carries the real feed
    # maximum that `capacity_needed` observed. It stays None when no lane had
    # a usable feed date, so the surface renders its governed refusal rather
    # than silently substituting the build date.
    as_of = capacity_data.get("sourceDataMaxDate")
    try:
        clock_date = date.fromisoformat(capacity_data.get("todayStr"))
    except (TypeError, ValueError):
        # R1.30: `execution_clock` is the ONLY permitted reader of the wall
        # clock. A direct date.today() here would be a second, ungoverned
        # clock -- exactly the defect round-2 finding 6 closed.
        clock_date = execution_clock.execution_date()

    quarter = ((dashboard or {}).get("quarter") or {})
    goal_state = quarter.get("goalState")
    goal_sourced = goal_state == "SOURCED"

    horizon = capacity_data.get("workingDaysToYearEnd")

    lanes = [lane_observations(r, as_of, clock_date) for r in rows]
    signals = [lane_signal(o, goal_sourced, horizon, None) for o in lanes]

    # ---- structural imbalance (specification §14 of the brief) ----
    # D-113: a dedicated (non-coding) work-function lane is never netted
    # against the coding lane of its Source in any summed total. It keeps
    # its own residual and signal, and is named as excluded from the
    # aggregate conclusion rather than folded into it.
    dedicated = [o["lane"] for o in lanes
                 if o["row"].get("headlineAggregation")
                 == cn_needed.HEADLINE_DEDICATED_LANE]
    comparable = [(o["lane"], o["residual"]) for o in lanes
                  if o["residual"].comparable and o["lane"] not in dedicated]
    total = sum(float(r.value) for _, r in comparable) if comparable else None
    agg_prov = _prov("derived", method="sum of lane residuals",
                     authority="Operations", final=True)
    aggregate = (cs.observation("Aggregate capacity residual",
                                "CURRENT_RESIDUAL", total, UNIT_FTE, agg_prov,
                                semantic_type=cn.RESIDUAL)
                 if total is not None
                 else cs.CapacityObservation(
                     name="Aggregate capacity residual",
                     kind="CURRENT_RESIDUAL", value=None,
                     state=cs.NOT_CALCULABLE, unit=UNIT_FTE,
                     provenance=agg_prov, semantic_type=cn.RESIDUAL))

    constrained = cs.detect_structural_imbalance(aggregate, comparable)
    if constrained:
        signals.append(cs.CapacitySignal(
            signal_class=cs.STRUCTURAL_IMBALANCE,
            scope=", ".join(constrained), observation=aggregate,
            reference=None, variance=total, variance_state=cs.OBSERVED,
            horizon_days=0, constraint_date=None, persistence_days=None,
            evidence=cs.Evidence(freshness_days=0, coverage_pct=1.0,
                                 reconciled=True, sources_agree=True),
            readiness=lane_readiness(goal_sourced),
            action=cs.REALLOCATE_CAPACITY, owner=None, impact=None,
            provenance=agg_prov))

    # ---- goal readiness (CAP-M0 goal contract, specification §12) ----
    if not goal_sourced:
        # N-A4 follow-through: this provenance describes the GOALS workbook,
        # and the build observes no date for that file. It used to carry the
        # run date, which was already a different fact; carrying the coding
        # feed's maximum instead would be no better — it would date the goal
        # evidence to a feed it does not come from. Degrade, do not fabricate:
        # no observed date means no claimed date.
        vol_prov = _prov(paths.QUARTERLY_GOALS_CSV.name, source_date=None,
                         period=quarter.get("label") or "current quarter",
                         method="governed goal state",
                         authority="Goal owner", final=True)
        signals.append(cs.CapacitySignal(
            signal_class=cs.GOAL_READINESS_GAP, scope="Portfolio volume",
            observation=cs.CapacityObservation(
                name="Approved volume goal", kind="PLANNED_DEMAND",
                value=None, state=cs.UNSOURCED, unit=UNIT_CHARTS,
                provenance=vol_prov),
            reference=None, variance=None, variance_state=cs.NOT_APPLICABLE,
            horizon_days=None, constraint_date=None, persistence_days=None,
            evidence=cs.Evidence(freshness_days=0, coverage_pct=1.0,
                                 reconciled=True, sources_agree=True),
            readiness=cs.Readiness(goal_approved=False, owner=None,
                                   threshold_defined=False),
            action=cs.SET_GOAL, owner=None, impact=None,
            provenance=vol_prov))

    # ---- coverage ----
    included = [o["lane"] for o in lanes]
    excluded = [o["lane"] for o in lanes
                if not o["residual"].comparable or o["lane"] in dedicated]

    return {
        "contractVersion": cs.CAPACITY_CONTRACT_VERSION,
        "producerVersion": PRODUCER_CONTRACT_VERSION,
        "asOf": as_of,
        "goalState": goal_state,
        "horizonWorkingDays": horizon,
        "lanes": [{k: v.as_dict() for k, v in o.items()
                   if isinstance(v, cs.CapacityObservation)} | {"lane": o["lane"]}
                  for o in lanes],
        "aggregateResidual": aggregate.as_dict(),
        "demandBridge": demand_bridge(lanes).as_dict(),
        "structurallyConstrained": constrained,
        # Serializable dicts ONLY. Live objects in the payload would break
        # JSON capture and the field-level projection diff; the render layer
        # rebuilds what it needs via cs.signal_from_dict().
        "signals": [s.as_dict() for s in cs.rank_signals(signals)],
        "coverage": {"included": included, "excluded": excluded,
                     "dedicatedNotNetted": dedicated,
                     "segmentationAvailable": bool(comparable)},
        "methodLine": capacity_data.get("methodLine"),
    }
