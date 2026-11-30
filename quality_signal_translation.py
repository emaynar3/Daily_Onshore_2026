"""QR-WP4.1 — the translation layer: governed evidence -> signals.

Program: QR · Work package: QR-WP4.1 · Rule version: QR-WP4.1-1.0

This is the layer that did not previously exist. The evidence engine's internal
state model was being used directly as the executive information model, which
is why internal machine states reached the reader.

The layer READS the governed evidence artifacts and PRODUCES structured
signals. It never recomputes a metric, a denominator, a benchmark value, a
period maturity or an authorization state — every one of those is carried
through unchanged, and Tier 3 exposes them verbatim.

Determinism: signals are derived only from artifact contents and the governed
clock. No wall-clock sampling, no dict-order dependence (every collection is
explicitly sorted).
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import paths  # noqa: E402
import quality_signal_model as M  # noqa: E402

# Reason codes that block classification (READINESS), as opposed to codes that
# limit the data (EVIDENCE). Keeping these lists apart IS the two-axis model.
READINESS_BLOCKING_CODES = (
    # No approved rule turns a difference into a judgment. Genuine, and
    # independent of what the comparator is.
    "NO_AUTHORIZED_JUDGMENT_RULE",
    # The comparison itself is unavailable at this scope.
    "SEASON_TO_DATE_NOT_COMPARABLE",
)
# Codes that are PLAIN OBSERVATIONS. They record a true fact about direction
# and must never block, escalate or otherwise drive a state (QR-D53).
OBSERVATIONAL_CODES = (
    "CURRENT_BELOW_SEASON_TO_DATE",
    "CURRENT_ABOVE_SEASON_TO_DATE",
    "SCOPE_IS_SEASON_TO_DATE",
)
EVIDENCE_LIMITING_CODES = (
    "SOURCE_DISAGREEMENT",
)

# Evidence banding. Deliberately conservative and explicit: the point of the
# model is that 330,549 units are STRONG, and that must not depend on a subtle
# heuristic that could drift.
STRONG_POPULATION = 10_000
MODERATE_POPULATION = 1_000


def _read_csv(path: Path) -> list:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def classify_evidence(population: int, *, completeness_ratio=None,
                      provisional_period="", hidden_population=0,
                      visible_groups=0, total_groups=0,
                      period_state="", source_agreement="RECONCILED",
                      reason_codes=()) -> M.EvidenceState:
    """Evidence band from the DATA alone. Governance never enters here."""
    if population <= 0:
        band = M.EVIDENCE_NONE
    elif any(c in EVIDENCE_LIMITING_CODES for c in reason_codes):
        band = M.EVIDENCE_LIMITED
    elif population >= STRONG_POPULATION:
        band = M.EVIDENCE_STRONG
    elif population >= MODERATE_POPULATION:
        band = M.EVIDENCE_MODERATE
    else:
        band = M.EVIDENCE_LIMITED
    return M.EvidenceState(
        band=band, population=population,
        completeness_ratio=completeness_ratio,
        period_state=period_state,
        provisional_period=provisional_period,
        hidden_population=hidden_population,
        visible_groups=visible_groups, total_groups=total_groups,
        source_agreement=source_agreement,
    )


def classify_benchmark(standard_type_raw: str, value, *, origin: str,
                       covered_population: str, applicable_period: str,
                       authority: str) -> M.BenchmarkState:
    """Type a comparator honestly.

    `SEASON_TO_DATE` is the live case (QR-D53). The comparator is the source's
    own accumulated season-to-date measurement. Its meaning is DEFINED and
    verified — season_to_date_accuracy is Sum(Total_Valid)/Sum(Total_Accuracy_Den)
    across the season — so comparability IS established and nothing about it is
    pending.

    It is nonetheless emphatically NOT a target: it is a HISTORICAL_BASELINE,
    excluded from `BENCHMARK_TYPES_THAT_ARE_TARGETS`, and being below one's own
    season average carries no consequence and no severity. Maturity stays
    PROVISIONAL so the action ceiling remains MONITOR: the comparator is sound,
    but no authorized rule converts a difference into an instruction.
    """
    raw = (standard_type_raw or "").strip().upper()
    if raw in ("", "UNKNOWN", "SEASON_TO_DATE"):
        return M.BenchmarkState(
            type=M.BENCH_HISTORICAL_BASELINE,
            maturity=M.MATURITY_PROVISIONAL,
            value=value, origin=origin,
            covered_population=covered_population,
            applicable_period=applicable_period,
            authority=authority,
            # The two sides are the SAME measurement over different spans, in
            # the same units, from the same source. They are comparable.
            comparability_established=True,
            permitted_interpretation=(
                "Report the difference in percentage points. Season to Date "
                "is a historical measure, not a target: do not classify "
                "severity, and do not read the sign of the difference as good "
                "or bad performance."),
            standard_type_raw=standard_type_raw or "SEASON_TO_DATE",
        )
    if raw in ("CONTRACTUAL", "CONTRACT"):
        bench_type, maturity = M.BENCH_CONTRACTUAL_TARGET, M.MATURITY_ESTABLISHED
    elif raw in ("GOVERNED", "APPROVED_STANDARD"):
        bench_type, maturity = M.BENCH_GOVERNED_STANDARD, M.MATURITY_APPROVED
    elif raw in ("HISTORICAL", "BASELINE"):
        bench_type, maturity = M.BENCH_HISTORICAL_BASELINE, M.MATURITY_APPROVED
    else:
        bench_type, maturity = M.BENCH_SOURCE_REFERENCE, M.MATURITY_PROVISIONAL
    return M.BenchmarkState(
        type=bench_type, maturity=maturity, value=value, origin=origin,
        covered_population=covered_population,
        applicable_period=applicable_period, authority=authority,
        comparability_established=bench_type in
        M.BENCHMARK_TYPES_THAT_ARE_TARGETS,
        permitted_interpretation="Classify against the approved standard."
        if bench_type in M.BENCHMARK_TYPES_THAT_ARE_TARGETS
        else "Report the difference; do not classify severity.",
        standard_type_raw=standard_type_raw,
    )


def classify_readiness(*, benchmark: M.BenchmarkState, reason_codes,
                       authorization_state: str,
                       owner_assigned: bool) -> M.ReadinessState:
    """Readiness from GOVERNANCE alone. Population never enters here."""
    blocking = tuple(sorted(c for c in reason_codes
                            if c in READINESS_BLOCKING_CODES))
    benchmark_approved = benchmark.maturity in (
        M.MATURITY_APPROVED, M.MATURITY_ESTABLISHED)
    materiality_exists = "NO_AUTHORIZED_JUDGMENT_RULE" not in reason_codes
    definitions_authorized = not (authorization_state or "").upper().startswith(
        "PENDING")
    ready_count = sum([benchmark_approved, materiality_exists,
                       definitions_authorized, owner_assigned])
    if ready_count == 4:
        band = M.READINESS_READY
    elif ready_count == 0:
        band = M.READINESS_NOT_READY
    else:
        band = M.READINESS_PARTIAL
    # A missing materiality standard alone is disqualifying: without it no
    # difference can be classified at all, whatever else is in place.
    if not materiality_exists or not benchmark_approved:
        band = M.READINESS_NOT_READY
    return M.ReadinessState(
        band=band, benchmark_approved=benchmark_approved,
        materiality_standard_exists=materiality_exists,
        definitions_authorized=definitions_authorized,
        owner_assigned=owner_assigned,
        blocking_reason_codes=blocking,
    )


def build_materiality(gap, readiness: M.ReadinessState) -> M.MaterialityState:
    """The gated cascade.

    Practical and consequential materiality are UNRESOLVED governed decisions,
    so severity is NOT_ASSIGNABLE. That is a governed refusal to classify — a
    real, reportable statement — and it must never be silently rendered as
    'no problem'.
    """
    blocked = []
    if not readiness.materiality_standard_exists:
        blocked.append("NO_AUTHORIZED_JUDGMENT_RULE")
    if not readiness.owner_assigned:
        blocked.append("NO_OPERATIONAL_OWNER")
    if not readiness.benchmark_approved:
        blocked.append("NO_DEFINED_CONSEQUENCE")
    return M.MaterialityState(
        arithmetic_difference=gap,
        practical_standard_exists=readiness.materiality_standard_exists,
        operational_lever_exists=readiness.owner_assigned,
        consequence_defined=readiness.benchmark_approved,
        severity=M.SEVERITY_NOT_ASSIGNABLE,
        blocked_by=tuple(sorted(blocked)),
    )


def _enterprise_rows(metric: str) -> dict:
    for row in _read_csv(paths.QUALITY_METRIC_RECONCILIATION_CSV):
        if row.get("Scope_Type") == "ENTERPRISE" and row.get("Metric") == metric:
            return row
    return {}


def _maturity_rows(metric: str) -> list:
    return sorted(
        (r for r in _read_csv(paths.QUALITY_PERIOD_MATURITY_CSV)
         if r.get("Metric") == metric),
        key=lambda r: r.get("Month", ""))


def _comparator_type(metric: str) -> str:
    """The observed Comparator_Type across the coverage artifact."""
    types = sorted({r.get("Comparator_Type", "")
                    for r in _read_csv(paths.QUALITY_STANDARD_COVERAGE_CSV)
                    if r.get("Metric") == metric})
    if not types:
        return "SEASON_TO_DATE"
    return types[0] if len(types) == 1 else "MIXED"


def build_signal(metric: str, *, attention_state: str,
                 visible_groups: int, total_groups: int,
                 hidden_population: int, as_of: str) -> M.QualitySignal:
    """One complete signal for `metric`, from governed artifacts only."""
    ent = _enterprise_rows(metric)
    months = _maturity_rows(metric)
    closed = [m for m in months if m.get("Period_State") != "PROVISIONAL"]
    provisional_months = [m for m in months
                          if m.get("Period_State") == "PROVISIONAL"]

    # THE COMPARISON IS SCOPED TO THE LATEST CLOSED MONTH.
    #
    # An earlier version of this function used months[-1], which is the
    # PROVISIONAL month — the one QR.30 excludes from official movement. That
    # would have published a provisional comparison as the executive headline
    # while a separate line told the reader the same month was provisional.
    # The benchmark, its gap and its reason codes all come from the latest
    # CLOSED month, and the reference sentence names that period so the reader
    # is never left to assume it matches the enterprise figure's scope.
    latest = closed[-1] if closed else {}

    population = int(float(ent.get("Denominator") or 0))
    observed = float(ent.get("Rate") or 0.0)
    authorization_state = ent.get("Authorization_State", "")

    reason_codes = tuple(sorted(
        c for c in (latest.get("Reason_Codes", "") or "").split(";") if c))
    provisional = provisional_months[-1]["Month"] if provisional_months else ""

    benchmark = classify_benchmark(
        _comparator_type(metric),
        float(latest["Season_To_Date_Rate"]) if latest.get("Season_To_Date_Rate")
        else None,
        origin=paths.QUALITY_PERIOD_MATURITY_CSV.name,
        covered_population=f"{population} reviewed units (enterprise)",
        applicable_period=latest.get("Month", ""),
        authority="source extract; no governance body has approved it",
    )
    evidence = classify_evidence(
        population,
        provisional_period=provisional,
        hidden_population=hidden_population,
        visible_groups=visible_groups, total_groups=total_groups,
        period_state=latest.get("Period_State", ""),
        reason_codes=reason_codes,
    )
    readiness = classify_readiness(
        benchmark=benchmark, reason_codes=reason_codes,
        authorization_state=authorization_state,
        owner_assigned=False,          # no owner exists in any governed artifact
    )
    # Delta_PP is in PERCENTAGE POINTS in the artifact; the signal model
    # carries rate units, so convert rather than mixing the two.
    gap = (float(latest["Delta_PP"]) / 100.0 if latest.get("Delta_PP")
           else None)
    materiality = build_materiality(gap, readiness)

    persistence = M.PersistenceState(
        periods_observed=len(closed),
        direction="NOT_CLASSIFIED",
        classification_blocked_by="QR-D08",
        excluded_periods=(provisional,) if provisional else (),
    )
    action = M.ActionState(
        verb=M.ACTION_MONITOR,
        owner="",                       # never invented
        rationale=("Both values are measured; no authorized rule says "
                   "whether the difference matters."),
        governance_followup=("Authorize a rule that defines when a "
                             "difference requires action (QR-D01/QR-D02)."),
    )
    return M.QualitySignal(
        signal_id=f"QR-{metric.upper()}-ENTERPRISE",
        metric=metric,
        signal_class=M.CLASS_DEVIATION,
        observation_value=observed,
        observation_unit="rate",
        observation_period=(f"{closed[0]['Month']}–{closed[-1]['Month']} "
                            f"closed periods" if closed else "no closed period"),
        evidence=evidence, benchmark=benchmark, persistence=persistence,
        materiality=materiality, readiness=readiness, action=action,
        internal_states=(attention_state, latest.get("Period_State", ""),
                         authorization_state,
                         latest.get("Benchmark_State", "")),
        reason_codes=reason_codes,
        provenance={
            "Program_ID": M.PROGRAM_ID,
            "Work_Package_ID": M.WORK_PACKAGE_ID,
            "Rule_Version": M.RULE_VERSION,
            "Input_Snapshot_ID": latest.get("Input_Snapshot_ID", ""),
            "Source_Artifacts": sorted([
                paths.QUALITY_METRIC_RECONCILIATION_CSV.name,
                paths.QUALITY_PERIOD_MATURITY_CSV.name,
                paths.QUALITY_STANDARD_COVERAGE_CSV.name,
            ]),
            "As_Of": as_of,
        },
        tier=M.TIER_GLANCE,
    )


def build_signals_from_model(model: dict) -> list:
    """Signals from the IN-MEMORY page model (QR-WP4.2 integration path).

    Production builds signals from the semantic model the engine has already
    computed, not by re-reading the CSV artifacts. Three reasons:

    * the artifacts are being WRITTEN by the same run, so reading them back
      would make rendering depend on file-write ordering;
    * the model is the governed source the page already renders, so signals and
      cards cannot diverge; and
    * the pulse gap is ENTERPRISE-scoped, matching the enterprise rate and
      denominator exactly. The CSV path had to borrow a single month's gap,
      which mixed scopes.

    Nothing is recomputed here. Every number is carried through from the model.
    """
    groups = model.get("clientGroups") or {}
    period = model.get("period") or {}
    provisional = period.get("provisionalMonth", "") or ""
    signals = []
    for metric in sorted(model.get("pulse") or {}):
        m = model["pulse"][metric]
        reason_codes = tuple(sorted(m.get("reasons") or ()))
        population = int(m.get("denominator") or 0)

        benchmark = classify_benchmark(
            model.get("comparatorType", "SEASON_TO_DATE"),
            m.get("seasonToDateRate"),
            origin=model.get("comparatorLabel", "Season to Date"),
            covered_population=f"{population} reviewed units (enterprise)",
            # NO single month is named at enterprise scope: the enterprise
            # figure spans the whole season, so it IS the season-to-date rate
            # and carries no delta at all (the self-comparison guard). The
            # month-scoped comparison lives in `headline` / `period`.
            applicable_period="",
            authority="source extract; no governance body has approved it",
        )
        evidence = classify_evidence(
            population,
            provisional_period=provisional,
            hidden_population=int(groups.get("hiddenDenominator") or 0),
            visible_groups=len(groups.get("shown") or ()),
            total_groups=int(groups.get("totalGroups") or 0),
            period_state=period.get("latestMonthState", ""),
            reason_codes=reason_codes,
        )
        readiness = classify_readiness(
            benchmark=benchmark, reason_codes=reason_codes,
            authorization_state=model.get("authorizationState", ""),
            owner_assigned=False,
        )
        # Enterprise scope is a self-comparison, so there is no difference to
        # carry. The headline month-vs-Season-to-Date delta is rendered from
        # `model["headline"]`, not from this enterprise signal.
        materiality = build_materiality(m.get("delta"), readiness)
        persistence = M.PersistenceState(
            periods_observed=len(period.get("series", {}).get(metric, ())),
            direction="NOT_CLASSIFIED",
            classification_blocked_by=period.get("movementPolicy", "QR-D08"),
            excluded_periods=(provisional,) if provisional else (),
        )
        action = M.ActionState(
            verb=M.ACTION_MONITOR, owner="",
            rationale=("Both values are measured; no authorized rule says "
                       "whether the difference matters."),
            governance_followup=("Authorize a rule that defines when a "
                                 "difference requires action (QR-D01/QR-D02)."),
        )
        signals.append(M.QualitySignal(
            signal_id=f"QR-{metric.upper()}-ENTERPRISE",
            metric=metric, signal_class=M.CLASS_DEVIATION,
            observation_value=m.get("currentRate") or 0.0,
            observation_unit="rate",
            observation_period=_observation_period(period),
            evidence=evidence, benchmark=benchmark, persistence=persistence,
            materiality=materiality, readiness=readiness, action=action,
            # The FOUR governed states are carried verbatim into Tier 3, so
            # the audit surface shows evidence sufficiency and governance
            # readiness as the separate facts the engine now records rather
            # than as one collapsed label.
            internal_states=(m.get("attention", ""),
                             f"Evidence_State={m.get('evidenceState', '')}",
                             f"Governance_Readiness={m.get('governanceReadiness', '')}",
                             f"Severity_State={m.get('severityState', '')}",
                             f"Trend_State={m.get('trendState', '')}",
                             model.get("authorizationState", ""),
                             model.get("comparatorType", "")),
            reason_codes=reason_codes,
            provenance={
                "Program_ID": M.PROGRAM_ID,
                "Work_Package_ID": M.WORK_PACKAGE_ID,
                "Rule_Version": M.RULE_VERSION,
                "Input_Snapshot_ID": model.get("inputSnapshotId", ""),
                "Mapping_Hash": model.get("mappingHash", ""),
                "Source": "build_page_model (in-memory semantic model)",
            },
            tier=M.TIER_GLANCE,
        ))
    return signals


def _observation_period(period: dict) -> str:
    """What the enterprise figure ACTUALLY covers.

    The enterprise pulse denominator is the sum across EVERY month, including
    the provisional one (330,549 for Accuracy; the closed months alone total
    290,913). Describing it as "closed periods" would therefore have been
    false, and would have understated the population by 39,636 units while
    appearing more conservative. The range is stated as it is, and the
    provisional month's inclusion is disclosed with the freshness line.
    """
    months = sorted(period.get("months") or ())
    if months:
        return (f"{months[0]}–{months[-1]}" if months[0] != months[-1]
                else months[0])
    latest = period.get("latestMonth", "")
    return f"through {latest}" if latest else "period not stated"


def build_blind_spots(signals) -> list:
    """Gaps in the instrument. These are an OWNER's work items, not executive
    content: rendering them as broken tiles teaches a reader to ignore the
    surface. They are routed to the operational projection and remain fully
    visible in Tier 3."""
    out = []
    for s in signals:
        for code in s.materiality.blocked_by:
            out.append(M.QualitySignal(
                signal_id=f"QR-BLINDSPOT-{s.metric.upper()}-{code}",
                metric=s.metric, signal_class=M.CLASS_BLIND_SPOT,
                observation_value=0.0, observation_unit="none",
                observation_period=s.observation_period,
                evidence=s.evidence, benchmark=s.benchmark,
                persistence=s.persistence, materiality=s.materiality,
                readiness=s.readiness,
                action=M.ActionState(
                    verb=M.ACTION_ADVANCE_GOVERNANCE,
                    rationale=f"{code} blocks classification for {s.metric}."),
                internal_states=(code,), reason_codes=(code,),
                provenance=dict(s.provenance), tier=M.TIER_OPERATIONAL))
    return sorted(out, key=lambda x: x.signal_id)
