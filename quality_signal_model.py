"""QR-WP4.1 — the structured signal model.

Program: QR · Work package: QR-WP4.1 · Rule version: QR-WP4.1-1.0

This module defines WHAT a signal is. It contains no wording, no HTML and no
presentation logic: language belongs to `quality_signal_language.py`, which
renders FROM these fields. Raw English is never the source of truth, so a test
can assert on structure without parsing prose, and wording can change without
silently altering a governed meaning.

The central design decision
---------------------------
**Evidential strength and institutional readiness are orthogonal and are never
collapsed into one state.**

The Quality Radar once reported `INSUFFICIENT_EVIDENCE` for Accuracy while
displaying 330,549 reviewed units. Both halves are internally correct and the
combination is false as English: there is nothing insufficient about 330,549
units. The two facts being merged are

    can the data support an observation?      -> EVIDENCE      (STRONG)
    may the governed framework classify it?   -> READINESS     (NOT_READY)

Reporting that as "insufficient evidence" tells a reader that reality is
uncertain when in fact only the paperwork is incomplete — and the reader can
see the denominator, so the interface contradicts itself in public. Every
executive projection here therefore names the BINDING CONSTRAINT: the axis
that is actually limiting the claim.

QR-D53 narrowed what "readiness" means. The first fix described the missing
piece as an unapproved *standard*, because the source's `STD` columns were
read as "Standard". `STD` abbreviates **Season to Date**: the comparator is a
measurement, fully defined, and no standard is pending on its account. What
remains genuinely outstanding is only that no authorized rule converts a
difference of any size into a judgment.

Nothing in this module recomputes measurement. Every value originates in the
governed evidence artifacts and is carried through unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict

PROGRAM_ID = "QR"
WORK_PACKAGE_ID = "QR-WP4.1"
RULE_VERSION = "QR-WP4.1-1.0"

# --------------------------------------------------------------------------
# EVIDENTIAL STRENGTH — can the data support the observation?
# --------------------------------------------------------------------------
EVIDENCE_STRONG = "STRONG"
EVIDENCE_MODERATE = "MODERATE"
EVIDENCE_LIMITED = "LIMITED"
EVIDENCE_NONE = "NONE"
EVIDENCE_BANDS = (EVIDENCE_STRONG, EVIDENCE_MODERATE, EVIDENCE_LIMITED,
                  EVIDENCE_NONE)

# --------------------------------------------------------------------------
# INSTITUTIONAL READINESS — may the governed framework classify or act?
# --------------------------------------------------------------------------
READINESS_READY = "READY"
READINESS_PARTIAL = "PARTIAL"
READINESS_NOT_READY = "NOT_READY"
READINESS_BANDS = (READINESS_READY, READINESS_PARTIAL, READINESS_NOT_READY)

# Which axis is actually limiting the claim.
CONSTRAINT_NONE = "NONE"
CONSTRAINT_EVIDENCE = "EVIDENCE"
CONSTRAINT_READINESS = "READINESS"
CONSTRAINT_BOTH = "BOTH"

# --------------------------------------------------------------------------
# BENCHMARK TAXONOMY. `target` is reserved for a comparator whose miss has a
# DEFINED CONSEQUENCE. Everything else is a reference, and calling a reference
# a target is the most common way a dashboard overclaims.
# --------------------------------------------------------------------------
BENCH_CONTRACTUAL_TARGET = "CONTRACTUAL_TARGET"
BENCH_GOVERNED_STANDARD = "GOVERNED_STANDARD"
BENCH_HISTORICAL_BASELINE = "HISTORICAL_BASELINE"
BENCH_STATISTICAL_EXPECTATION = "STATISTICAL_EXPECTATION"
BENCH_SOURCE_REFERENCE = "SOURCE_REFERENCE"
BENCH_PLANNING_ASSUMPTION = "PLANNING_ASSUMPTION"
BENCH_ASPIRATIONAL_GOAL = "ASPIRATIONAL_GOAL"
BENCHMARK_TYPES = (
    BENCH_CONTRACTUAL_TARGET, BENCH_GOVERNED_STANDARD,
    BENCH_HISTORICAL_BASELINE, BENCH_STATISTICAL_EXPECTATION,
    BENCH_SOURCE_REFERENCE, BENCH_PLANNING_ASSUMPTION,
    BENCH_ASPIRATIONAL_GOAL,
)
# Only these may ever be described with the word "target".
BENCHMARK_TYPES_THAT_ARE_TARGETS = (BENCH_CONTRACTUAL_TARGET,
                                    BENCH_GOVERNED_STANDARD)

MATURITY_PROPOSED = "PROPOSED"
MATURITY_PROVISIONAL = "PROVISIONAL"
MATURITY_APPROVED = "APPROVED"
MATURITY_ESTABLISHED = "ESTABLISHED"
MATURITY_UNDER_REVISION = "UNDER_REVISION"
MATURITY_RETIRED = "RETIRED"

# --------------------------------------------------------------------------
# ACTIONS. Maturity caps how assertive a signal may be: governance state is a
# DIAL on assertiveness, not a blocker that emits an error message.
# --------------------------------------------------------------------------
ACTION_NO_ACTION = "NO_ACTION"
ACTION_MONITOR = "MONITOR"
ACTION_INVESTIGATE = "INVESTIGATE"
ACTION_ESCALATE = "ESCALATE"
ACTION_AWAIT_EVIDENCE = "AWAIT_EVIDENCE"
ACTION_ADVANCE_GOVERNANCE = "ADVANCE_GOVERNANCE"

_ACTION_RANK = {
    ACTION_NO_ACTION: 0, ACTION_AWAIT_EVIDENCE: 1, ACTION_MONITOR: 2,
    ACTION_INVESTIGATE: 3, ACTION_ESCALATE: 4,
}

ACTION_CEILING_BY_MATURITY = {
    MATURITY_PROPOSED: ACTION_NO_ACTION,
    MATURITY_PROVISIONAL: ACTION_MONITOR,
    MATURITY_APPROVED: ACTION_INVESTIGATE,
    MATURITY_ESTABLISHED: ACTION_ESCALATE,
    MATURITY_UNDER_REVISION: ACTION_MONITOR,
    MATURITY_RETIRED: ACTION_NO_ACTION,
}

# --------------------------------------------------------------------------
# SEVERITY. Defined, and NOT ASSIGNABLE while no materiality standard is
# approved. `NOT_ASSIGNABLE` is a governed refusal to classify — a real
# statement — not a missing value.
# --------------------------------------------------------------------------
SEVERITY_CRITICAL = "CRITICAL"
SEVERITY_SIGNIFICANT = "SIGNIFICANT"
SEVERITY_NOTABLE = "NOTABLE"
SEVERITY_CONTEXTUAL = "CONTEXTUAL"
SEVERITY_NOT_ASSIGNABLE = "NOT_ASSIGNABLE"
ASSIGNABLE_SEVERITIES = (SEVERITY_CRITICAL, SEVERITY_SIGNIFICANT,
                         SEVERITY_NOTABLE, SEVERITY_CONTEXTUAL)

# Signal classes — not every signal is a threshold breach.
CLASS_DEVIATION = "DEVIATION"
CLASS_TREND = "TREND"
CLASS_THRESHOLD_APPROACH = "THRESHOLD_APPROACH"
CLASS_STRUCTURAL = "STRUCTURAL"
CLASS_BLIND_SPOT = "BLIND_SPOT"
SIGNAL_CLASSES = (CLASS_DEVIATION, CLASS_TREND, CLASS_THRESHOLD_APPROACH,
                  CLASS_STRUCTURAL, CLASS_BLIND_SPOT)

# Presentation tiers.
TIER_GLANCE = "TIER_1_GLANCE"
TIER_UNDERSTAND = "TIER_2_UNDERSTAND"
TIER_AUDIT = "TIER_3_AUDIT"
TIER_OPERATIONAL = "OPERATIONAL"     # blind spots: an owner's work item

TIER1_MAX_SIGNALS = 5

# Vocabulary that may never appear in a published surface (QR.28 boundary,
# carried forward unchanged).
PROHIBITED_VOCABULARY = ("HEALTHY", "ALERT", "CRITICAL", "PERSISTENT",
                         "RECOVERING", "RECOVERED", "SYSTEMIC")


@dataclass(frozen=True)
class EvidenceState:
    """Can the data support the observation? Nothing about permission."""
    band: str
    population: int
    completeness_ratio: float | None = None
    period_state: str = ""
    provisional_period: str = ""
    hidden_population: int = 0
    visible_groups: int = 0
    total_groups: int = 0
    source_agreement: str = "RECONCILED"
    notes: tuple = ()

    def limiting(self) -> bool:
        return self.band in (EVIDENCE_LIMITED, EVIDENCE_NONE)


@dataclass(frozen=True)
class BenchmarkState:
    """A comparator, and the authority to interpret it."""
    type: str
    maturity: str
    value: float | None
    origin: str
    covered_population: str
    applicable_period: str
    authority: str
    comparability_established: bool
    permitted_interpretation: str
    standard_type_raw: str = ""

    def is_target(self) -> bool:
        """Only a comparator whose miss has a defined consequence."""
        return self.type in BENCHMARK_TYPES_THAT_ARE_TARGETS

    def action_ceiling(self) -> str:
        return ACTION_CEILING_BY_MATURITY.get(self.maturity, ACTION_NO_ACTION)

    def should_hide(self) -> bool:
        """Hide when showing it would mislead more than it informs."""
        return (not self.comparability_established
                and self.maturity == MATURITY_PROPOSED)


@dataclass(frozen=True)
class PersistenceState:
    periods_observed: int
    direction: str = "NOT_CLASSIFIED"
    classification_blocked_by: str = ""
    excluded_periods: tuple = ()

    def direction_publishable(self) -> bool:
        return (self.periods_observed >= 3 and not self.classification_blocked_by
                and self.direction != "NOT_CLASSIFIED")


@dataclass(frozen=True)
class MaterialityState:
    """The gated cascade. Statistical evidence informs CONFIDENCE; business
    consequence determines SEVERITY. Reversing those is what makes a dashboard
    simultaneously noisy and uninformative."""
    arithmetic_difference: float | None
    practical_standard_exists: bool
    operational_lever_exists: bool
    consequence_defined: bool
    severity: str = SEVERITY_NOT_ASSIGNABLE
    blocked_by: tuple = ()

    def severity_assignable(self) -> bool:
        return self.practical_standard_exists and self.consequence_defined


@dataclass(frozen=True)
class ReadinessState:
    """May the governed framework classify or act? Nothing about the data."""
    band: str
    benchmark_approved: bool
    materiality_standard_exists: bool
    definitions_authorized: bool
    owner_assigned: bool
    blocking_reason_codes: tuple = ()

    def limiting(self) -> bool:
        return self.band in (READINESS_PARTIAL, READINESS_NOT_READY)


@dataclass(frozen=True)
class ActionState:
    verb: str
    owner: str = ""
    due: str = ""
    rationale: str = ""
    governance_followup: str = ""

    def owner_assigned(self) -> bool:
        return bool(self.owner)


@dataclass(frozen=True)
class QualitySignal:
    """One complete signal. Stable identity within the Quality Radar."""
    signal_id: str
    metric: str
    signal_class: str
    observation_value: float
    observation_unit: str
    observation_period: str
    evidence: EvidenceState
    benchmark: BenchmarkState
    persistence: PersistenceState
    materiality: MaterialityState
    readiness: ReadinessState
    action: ActionState
    internal_states: tuple = ()
    reason_codes: tuple = ()
    provenance: dict = field(default_factory=dict)
    tier: str = TIER_GLANCE

    # -- the binding constraint --------------------------------------------
    def binding_constraint(self) -> str:
        ev, rd = self.evidence.limiting(), self.readiness.limiting()
        if ev and rd:
            return CONSTRAINT_BOTH
        if ev:
            return CONSTRAINT_EVIDENCE
        if rd:
            return CONSTRAINT_READINESS
        return CONSTRAINT_NONE

    def permitted_action(self) -> str:
        """The action, capped by benchmark maturity. Governance is a dial."""
        ceiling = self.benchmark.action_ceiling()
        if _ACTION_RANK.get(self.action.verb, 0) > _ACTION_RANK.get(ceiling, 0):
            return ceiling
        return self.action.verb

    def severity(self) -> str:
        if not self.materiality.severity_assignable():
            return SEVERITY_NOT_ASSIGNABLE
        return self.materiality.severity

    def tier1_eligible(self) -> bool:
        """Blind spots are an owner's work item, not executive content."""
        return self.signal_class != CLASS_BLIND_SPOT

    def to_dict(self) -> dict:
        return asdict(self)


def rank_key(signal: QualitySignal) -> tuple:
    """consequence severity -> time to consequence -> persistence ->
    confidence -> magnitude. Magnitude ranks LAST, deliberately: ranking by
    magnitude surfaces large irrelevant swings above small critical ones."""
    sev_rank = {SEVERITY_CRITICAL: 0, SEVERITY_SIGNIFICANT: 1,
                SEVERITY_NOTABLE: 2, SEVERITY_CONTEXTUAL: 3,
                SEVERITY_NOT_ASSIGNABLE: 4}
    return (
        sev_rank.get(signal.severity(), 5),
        0 if signal.signal_class == CLASS_THRESHOLD_APPROACH else 1,
        -signal.persistence.periods_observed,
        0 if signal.binding_constraint() == CONSTRAINT_NONE else 1,
        -abs(signal.materiality.arithmetic_difference or 0.0),
        signal.metric,
    )


def severity_ranking_is_degenerate(signals) -> bool:
    """True when NO signal has an assignable severity, so the ranking has
    fallen through to persistence/confidence/magnitude. This must be DISCLOSED
    rather than presented as a severity ranking."""
    return all(s.severity() == SEVERITY_NOT_ASSIGNABLE for s in signals)
