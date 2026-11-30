"""CAP-WP1 Track B — the canonical Capacity semantic model.

Program_ID=CAP · Work_Package_ID=CAP-WP1 · Track=B
Specification: CAP-WP1_CAPACITY_SIGNAL_ARCHITECTURE.md (CAP-CAP-1.0)

Why this module exists
----------------------
The Capacity tab computed correct quantities and then asked a renderer to
mean something with them. That is the shape of defect CAP-M0 finding 1 was:
a value and its interpretation produced in different places, so the
interpretation could drift from what the value could actually support.

Here the SEMANTIC layer is the source of truth. A signal is a structured
object carrying observation, reference, variance, horizon, materiality, the
binding constraint on acting, an action, an impact and provenance. English is
rendered FROM it. No rendered string is ever the semantic source of truth.

The three separations that carry the design
-------------------------------------------
1. VALUE STATE vs VALUE. `ZERO`, `MISSING`, `UNSET`, `UNSOURCED`,
   `NOT_APPLICABLE`, `NOT_CALCULABLE` and `PROVISIONAL` are distinct states.
   A zero is a governed value only when a source says zero. A transport
   default can never reach an executive comparison -- the same rule CAP-M0
   established for goals, generalized to every capacity measure.

2. EVIDENCE vs READINESS. "We cannot tell" and "nobody has approved a target"
   are different problems with different owners. Collapsing them into one
   confidence score tells an executive to go fix the data when the actual
   blocker is a decision nobody has made.

3. MAGNITUDE vs MATERIALITY. Severity follows consequence and time to
   constraint before size. A small shortfall tomorrow outranks a larger one
   next quarter, and an aggregate surplus concealing a constrained segment is
   not healthy.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import date

import canonical_numeric as cn

CAPACITY_CONTRACT_VERSION = "CAP-CAP-1.0"


# --------------------------------------------------------------------------
# Value states (specification §21)
# --------------------------------------------------------------------------
ZERO = "ZERO"                        # the source states zero
MISSING = "MISSING"                  # expected, not supplied
UNSET = "UNSET"                      # a slot exists, never populated
UNSOURCED = "UNSOURCED"              # a number exists but no authority backs it
NOT_APPLICABLE = "NOT_APPLICABLE"    # the measure does not apply here
NOT_CALCULABLE = "NOT_CALCULABLE"    # inputs present, result undefined
PROVISIONAL = "PROVISIONAL"          # real, but not final
OBSERVED = "OBSERVED"                # a governed, final value

VALUE_STATES = (ZERO, MISSING, UNSET, UNSOURCED, NOT_APPLICABLE,
                NOT_CALCULABLE, PROVISIONAL, OBSERVED)

#: States that may take part in a comparison. Everything else is a claim the
#: data cannot support, so arithmetic on it is refused rather than defaulted.
COMPARABLE_STATES = (ZERO, PROVISIONAL, OBSERVED)


# --------------------------------------------------------------------------
# Semantic kinds (specification §3-5)
# --------------------------------------------------------------------------
DEMAND_KINDS = (
    "ACTUAL_COMPLETED", "CURRENT_INVENTORY", "FORECAST_DEMAND",
    "DOWNSTREAM_DEMAND", "REQUIRED_PRODUCTION", "BACKLOG", "CARRIED_DEMAND",
    "PLANNED_DEMAND", "SCENARIO_DEMAND",
)
CAPACITY_KINDS = (
    "PRODUCTIVE", "SCHEDULED", "EFFECTIVE", "AVAILABLE", "AFTER_SHRINKAGE",
    "RECOVERABLE", "NON_RECOVERABLE", "MODELED", "COMMITTED",
)
GAP_KINDS = (
    "CURRENT_RESIDUAL", "PROJECTED_RESIDUAL", "CUMULATIVE_GAP",
    "DAILY_RUN_RATE_GAP", "GOAL_RELATIVE_GAP", "DEMAND_CAPACITY_MISMATCH",
    "SCENARIO_DELTA",
)

# Scenario scope (specification §7)
BASELINE = "BASELINE"
PLAN = "PLAN"
OPERATIONAL_ADJUSTMENT = "OPERATIONAL_ADJUSTMENT"
APPROVED_RECOVERY = "APPROVED_RECOVERY"
EXCLUDED_SCOPE = "EXCLUDED_SCOPE"
SCENARIO_ADDITION = "SCENARIO_ADDITION"
SCENARIO_REMOVAL = "SCENARIO_REMOVAL"
SCENARIO_SCOPES = (BASELINE, PLAN, OPERATIONAL_ADJUSTMENT, APPROVED_RECOVERY,
                   EXCLUDED_SCOPE, SCENARIO_ADDITION, SCENARIO_REMOVAL)
#: Anything other than the baseline must justify itself.
REASON_REQUIRED_SCOPES = tuple(s for s in SCENARIO_SCOPES if s != BASELINE)


class CapacitySemanticError(ValueError):
    """A capacity object was constructed in a state the contract forbids."""


# --------------------------------------------------------------------------
# Provenance
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Provenance:
    """Where a value came from and what may be claimed about it."""
    source: str
    source_date: str | None = None
    population: str | None = None
    period: str | None = None
    method: str | None = None
    authority: str | None = None
    final: bool = False
    scenario_scope: str = BASELINE
    basis: str = "observed"           # observed | planned | forecast | inferred

    def as_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------
# The measured value
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class CapacityObservation:
    """A number that knows what it is, and when it may not be used.

    `value` is None for every state outside COMPARABLE_STATES. That is
    deliberate: an absent measure has no number, so no downstream arithmetic
    can silently treat it as zero.
    """
    name: str
    kind: str
    value: float | None
    state: str
    unit: str
    provenance: Provenance
    semantic_type: str = cn.FRACTIONAL_COUNT

    def __post_init__(self):
        if self.state not in VALUE_STATES:
            raise CapacitySemanticError(f"unknown value state {self.state!r}")
        if self.state not in COMPARABLE_STATES and self.value is not None:
            raise CapacitySemanticError(
                f"{self.name}: state {self.state} carries a value "
                f"({self.value!r}); an unusable measure must not carry a "
                f"number that later arithmetic could default to zero")
        if self.state in COMPARABLE_STATES and self.value is None:
            raise CapacitySemanticError(
                f"{self.name}: state {self.state} requires a value")

    @property
    def comparable(self) -> bool:
        return self.state in COMPARABLE_STATES

    def canonical(self) -> str:
        """The governed serialization, or the empty governed absence."""
        if not self.comparable:
            return cn.NULL_REPR
        return cn.serialize(self.value, self.semantic_type)

    def as_dict(self) -> dict:
        return {"name": self.name, "kind": self.kind, "state": self.state,
                "unit": self.unit, "value": self.value,
                "canonical": self.canonical(),
                "provenance": self.provenance.as_dict()}


def observation(name, kind, value, unit, provenance, *,
                state=None, semantic_type=cn.FRACTIONAL_COUNT
                ) -> CapacityObservation:
    """Build an observation, inferring the state only when it is unambiguous.

    A `None` value becomes MISSING, never 0. A real 0 becomes ZERO, which is
    comparable -- the source said zero and that is a fact.
    """
    if state is None:
        if value is None:
            state = MISSING
        elif not provenance.final:
            state = PROVISIONAL
        elif float(value) == 0.0:
            state = ZERO
        else:
            state = OBSERVED
    return CapacityObservation(name=name, kind=kind, value=value, state=state,
                               unit=unit, provenance=provenance,
                               semantic_type=semantic_type)


# --------------------------------------------------------------------------
# Scenario adjustments (specification §7, D-51)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class ScenarioAdjustment:
    """A deliberate departure from the baseline. It must justify itself."""
    scenario_id: str
    scope: str
    reason: str | None
    authority: str | None
    period: str | None
    affected_volume: float | None
    reversible: bool
    included_in_projection: bool
    approved: bool = False

    def __post_init__(self):
        if self.scope not in SCENARIO_SCOPES:
            raise CapacitySemanticError(f"unknown scenario scope {self.scope!r}")
        # D-51: missing, empty or blank reasons are refused, as are empty
        # scopes. RCF-26/27/28 are the governing fixtures.
        if self.scope in REASON_REQUIRED_SCOPES:
            if self.reason is None or not str(self.reason).strip():
                raise CapacitySemanticError(
                    f"{self.scenario_id}: scope {self.scope} requires an "
                    f"exclusion/adjustment reason (D-51)")
            if self.authority is None or not str(self.authority).strip():
                raise CapacitySemanticError(
                    f"{self.scenario_id}: scope {self.scope} requires a "
                    f"named authority; an unauthorized adjustment must not "
                    f"be silently included")
        # An unapproved recovery may be REPRESENTED, never counted.
        if (self.scope == APPROVED_RECOVERY and self.included_in_projection
                and not self.approved):
            raise CapacitySemanticError(
                f"{self.scenario_id}: an unapproved recovery cannot be "
                f"included in the executive projection")

    def as_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------
# Bridges (specification §14 of the assignment brief)
# --------------------------------------------------------------------------
@dataclass
class BridgeTerm:
    term: str
    sign: int                       # +1 or -1
    observation: CapacityObservation
    reason: str | None = None

    def signed_value(self) -> float | None:
        if not self.observation.comparable:
            return None
        return self.sign * float(self.observation.value)


@dataclass
class Bridge:
    """A reconciliation that reports whether it actually closes.

    A bridge containing a non-comparable term does NOT silently drop it and
    report a clean residual -- it reports NOT_CALCULABLE, because a total
    computed over an unknown is not a total.
    """
    name: str
    opening: CapacityObservation
    terms: list[BridgeTerm] = field(default_factory=list)
    tolerance: float = 1e-6

    def closing(self) -> tuple[float | None, str]:
        if not self.opening.comparable:
            return None, NOT_CALCULABLE
        total = float(self.opening.value)
        for t in self.terms:
            sv = t.signed_value()
            if sv is None:
                return None, NOT_CALCULABLE
            total += sv
        return total, OBSERVED

    def reconciles(self, expected: float | None) -> bool | None:
        value, state = self.closing()
        if value is None or expected is None:
            return None
        return abs(value - expected) <= self.tolerance

    def as_dict(self) -> dict:
        value, state = self.closing()
        return {
            "name": self.name,
            "opening": self.opening.as_dict(),
            "terms": [{"term": t.term, "sign": t.sign, "reason": t.reason,
                       "observation": t.observation.as_dict()}
                      for t in self.terms],
            "closing": value, "closingState": state,
            "closingCanonical": (cn.serialize(value, cn.FRACTIONAL_COUNT)
                                 if value is not None else cn.NULL_REPR),
        }


# --------------------------------------------------------------------------
# Evidence and readiness -- deliberately separate (specification §10-11)
# --------------------------------------------------------------------------
STRONG, ADEQUATE, WEAK, INSUFFICIENT = (
    "STRONG", "ADEQUATE", "WEAK", "INSUFFICIENT")
READY, PARTIALLY_READY, NOT_READY = "READY", "PARTIALLY_READY", "NOT_READY"


@dataclass(frozen=True)
class Evidence:
    """Can the DATA support the observation?"""
    freshness_days: int | None = None
    coverage_pct: float | None = None
    sources_agree: bool | None = None
    reconciled: bool | None = None
    population_sufficient: bool | None = None
    notes: tuple = ()

    def strength(self) -> str:
        if self.reconciled is False:
            return INSUFFICIENT
        if self.coverage_pct is None or self.freshness_days is None:
            return WEAK
        if self.coverage_pct < 0.5:
            return INSUFFICIENT
        if self.freshness_days > 10 or self.coverage_pct < 0.8:
            return WEAK
        if self.sources_agree is False:
            return WEAK
        if self.freshness_days <= 3 and self.coverage_pct >= 0.95:
            return STRONG
        return ADEQUATE

    def as_dict(self) -> dict:
        d = asdict(self)
        d["strength"] = self.strength()
        return d


@dataclass(frozen=True)
class Readiness:
    """Can the ORGANIZATION classify or act on the observation?"""
    goal_approved: bool = False
    scenario_approved: bool = True
    recovery_authorized: bool = True
    owner: str | None = None
    action_defined: bool = True
    threshold_defined: bool = False

    def missing(self) -> tuple:
        gaps = []
        if not self.goal_approved:
            gaps.append("no approved volume goal")
        if not self.scenario_approved:
            gaps.append("scenario not approved")
        if not self.recovery_authorized:
            gaps.append("recovery not authorized")
        if not self.owner:
            gaps.append("no named owner")
        if not self.action_defined:
            gaps.append("no defined action")
        if not self.threshold_defined:
            gaps.append("no governed materiality threshold")
        return tuple(gaps)

    def level(self) -> str:
        gaps = self.missing()
        if not gaps:
            return READY
        blocking = {"no approved volume goal", "scenario not approved",
                    "recovery not authorized"}
        return NOT_READY if blocking.intersection(gaps) else PARTIALLY_READY

    def as_dict(self) -> dict:
        d = asdict(self)
        d["level"] = self.level()
        d["missing"] = list(self.missing())
        return d


# --------------------------------------------------------------------------
# Signals (specification §12)
# --------------------------------------------------------------------------
CURRENT_SHORTFALL = "CURRENT_SHORTFALL"
PROJECTED_SHORTFALL = "PROJECTED_SHORTFALL"
THRESHOLD_APPROACH = "THRESHOLD_APPROACH"
RECOVERY_DEPENDENCY = "RECOVERY_DEPENDENCY"
STRUCTURAL_IMBALANCE = "STRUCTURAL_IMBALANCE"
GOAL_READINESS_GAP = "GOAL_READINESS_GAP"
FORECAST_UNCERTAINTY = "FORECAST_UNCERTAINTY"
RECONCILIATION_GAP = "RECONCILIATION_GAP"
COVERAGE_BLIND_SPOT = "COVERAGE_BLIND_SPOT"
ALL_CLEAR = "ALL_CLEAR"
#: CAP-WP2 §7.8 — where the calendar year FINISHES at the observed rate.
#:
#: A class, not a renderer string. §7.8 asks for a projected-completion signal
#: carrying value state, evidence grade, readiness and provenance, and the
#: reason it must be a signal rather than formatted text is that a projected
#: year-end total is the single most quotable number the dashboard produces:
#: it travels without its caveat unless the caveat is structural. As a signal
#: it cannot exist without an Evidence grade and a Readiness level, it
#: degrades to Cannot Evaluate through the same machinery as every other
#: claim, and it ranks against its peers instead of sitting above them.
#:
#: DISTINCT FROM `PROJECTED_SHORTFALL`. This one states the OUTCOME; that one
#: asserts the outcome misses. The outcome exists whether or not it misses.
PROJECTED_COMPLETION = "PROJECTED_COMPLETION"

SIGNAL_CLASSES = (
    CURRENT_SHORTFALL, PROJECTED_SHORTFALL, PROJECTED_COMPLETION,
    THRESHOLD_APPROACH, RECOVERY_DEPENDENCY, STRUCTURAL_IMBALANCE,
    GOAL_READINESS_GAP, FORECAST_UNCERTAINTY, RECONCILIATION_GAP,
    COVERAGE_BLIND_SPOT, ALL_CLEAR,
)

#: Consequence weight -- the FIRST ranking key (specification §13). This
#: encodes "what does it cost to be wrong", not "how big is the number".
CONSEQUENCE_WEIGHT = {
    CURRENT_SHORTFALL: 100,      # commitments are being missed now
    RECONCILIATION_GAP: 95,      # the numbers do not agree; nothing else is safe
    STRUCTURAL_IMBALANCE: 90,    # aggregate health is concealing a constraint
    PROJECTED_SHORTFALL: 80,
    # Below PROJECTED_SHORTFALL on purpose. Stating where the year lands is
    # less consequential to be wrong about than asserting it lands short:
    # the assertion is what a leader acts on.
    PROJECTED_COMPLETION: 75,
    RECOVERY_DEPENDENCY: 70,     # the plan closes only on an unapproved event
    THRESHOLD_APPROACH: 60,
    COVERAGE_BLIND_SPOT: 50,     # a conclusion drawn over incomplete scope
    FORECAST_UNCERTAINTY: 40,
    GOAL_READINESS_GAP: 30,      # measurable, but nothing to measure against
    ALL_CLEAR: 0,
}

# Actions (specification §24)
ADD_CAPACITY = "ADD_CAPACITY"
REALLOCATE_CAPACITY = "REALLOCATE_CAPACITY"
EXTEND_DEADLINE = "EXTEND_DEADLINE"
REDUCE_SCOPE = "REDUCE_SCOPE"
AUTHORIZE_RECOVERY = "AUTHORIZE_RECOVERY"
SET_GOAL = "SET_GOAL"
RESOLVE_DATA = "RESOLVE_DATA"
INVESTIGATE_RECONCILIATION = "INVESTIGATE_RECONCILIATION"
DISCLOSE_COVERAGE = "DISCLOSE_COVERAGE"
NONE_REQUIRED = "NONE_REQUIRED"

OWNER_NOT_ASSIGNED = "OWNER_NOT_ASSIGNED"


@dataclass
class CapacitySignal:
    """One governed executive claim.

    Every field answers a question an executive will ask, and the object
    cannot be constructed without answering them. `impact` is optional
    precisely because an unsupportable impact must be absent rather than
    estimated.
    """
    signal_class: str
    scope: str                       # the lane/group/segment it concerns
    observation: CapacityObservation
    reference: CapacityObservation | None
    variance: float | None
    variance_state: str
    horizon_days: int | None
    constraint_date: str | None
    persistence_days: int | None
    evidence: Evidence
    readiness: Readiness
    action: str
    owner: str | None
    impact: str | None
    provenance: Provenance
    scenario_dependency: ScenarioAdjustment | None = None

    def __post_init__(self):
        if self.signal_class not in SIGNAL_CLASSES:
            raise CapacitySemanticError(
                f"unknown signal class {self.signal_class!r}")
        if self.signal_class == ALL_CLEAR:
            # An all-clear is a CLAIM. It requires evidence, or it is just
            # the absence of a computation dressed as good news.
            if self.evidence.strength() in (WEAK, INSUFFICIENT):
                raise CapacitySemanticError(
                    "ALL_CLEAR requires governed evidence; evidence strength "
                    f"is {self.evidence.strength()}")

    @property
    def binding_constraint(self) -> str | None:
        """The ONE thing stopping a confident conclusion.

        Readiness is checked first on purpose: when no goal has been approved,
        the honest answer is "nobody set a target", not "the data is weak".
        """
        gaps = self.readiness.missing()
        if gaps:
            return gaps[0]
        strength = self.evidence.strength()
        if strength in (WEAK, INSUFFICIENT):
            return f"evidential strength is {strength}"
        return None

    def rank_key(self) -> tuple:
        """Specification §13 precedence, as a sort key (descending)."""
        consequence = CONSEQUENCE_WEIGHT.get(self.signal_class, 0)
        # Sooner is more severe; unknown horizon sorts after known ones.
        horizon = -(self.horizon_days if self.horizon_days is not None else 10**6)
        residual = abs(self.variance) if self.variance is not None else 0.0
        persistence = self.persistence_days or 0
        strength_rank = {STRONG: 3, ADEQUATE: 2, WEAK: 1,
                         INSUFFICIENT: 0}[self.evidence.strength()]
        return (consequence, horizon, residual, persistence, strength_rank)

    def as_dict(self) -> dict:
        return {
            "signalClass": self.signal_class,
            "scope": self.scope,
            "observation": self.observation.as_dict(),
            "reference": (self.reference.as_dict() if self.reference else None),
            "variance": self.variance,
            "varianceCanonical": (cn.serialize(self.variance, cn.RESIDUAL)
                                  if self.variance is not None
                                  else cn.NULL_REPR),
            "varianceState": self.variance_state,
            "horizonDays": self.horizon_days,
            "constraintDate": self.constraint_date,
            "persistenceDays": self.persistence_days,
            "evidence": self.evidence.as_dict(),
            "readiness": self.readiness.as_dict(),
            "bindingConstraint": self.binding_constraint,
            "action": self.action,
            "owner": self.owner or OWNER_NOT_ASSIGNED,
            "impact": self.impact,
            "provenance": self.provenance.as_dict(),
            "scenarioDependency": (self.scenario_dependency.as_dict()
                                   if self.scenario_dependency else None),
        }


def rank_signals(signals: list[CapacitySignal]) -> list[CapacitySignal]:
    """Consequence and horizon before size (specification §13)."""
    return sorted(signals, key=lambda s: s.rank_key(), reverse=True)


def variance_between(observed: CapacityObservation,
                     reference: CapacityObservation | None
                     ) -> tuple[float | None, str]:
    """A difference, or an explicit reason there is none.

    This is the capacity analogue of `goal_relative_verdict`: the comparison
    happens HERE, and refuses rather than defaulting when either side cannot
    take part.
    """
    if reference is None:
        return None, NOT_APPLICABLE
    if not observed.comparable:
        return None, observed.state
    if not reference.comparable:
        return None, reference.state
    return float(observed.value) - float(reference.value), OBSERVED


def detect_structural_imbalance(aggregate: CapacityObservation,
                                segments: list[tuple[str, CapacityObservation]]
                                ) -> list[str]:
    """Segments in deficit while the aggregate is not (specification §22).

    Returns the constrained segment names. A non-empty result means the
    aggregate MUST NOT be reported as healthy, however comfortable it looks.
    """
    if not aggregate.comparable or float(aggregate.value) < 0:
        return []
    return [name for name, obs in segments
            if obs.comparable and float(obs.value) < 0]


def signal_from_dict(d: dict) -> CapacitySignal:
    """Rebuild a signal from its serialized form.

    The producer emits dicts so the dashboard payload stays JSON-clean; the
    renderer needs objects so translation can ask structural questions rather
    than parse strings. This is the one sanctioned bridge between the two.
    """
    obs_d = d.get("observation") or {}
    prov_d = (obs_d.get("provenance") or {})
    prov = Provenance(**{k: prov_d.get(k) for k in
                         ("source", "source_date", "population", "period",
                          "method", "authority", "final", "scenario_scope",
                          "basis") if prov_d.get(k) is not None})
    obs = CapacityObservation(
        name=obs_d.get("name", ""), kind=obs_d.get("kind", ""),
        value=obs_d.get("value"), state=obs_d.get("state", MISSING),
        unit=obs_d.get("unit", ""), provenance=prov)
    ev_d = d.get("evidence") or {}
    ev = Evidence(**{k: ev_d.get(k) for k in
                     ("freshness_days", "coverage_pct", "sources_agree",
                      "reconciled", "population_sufficient")})
    rd_d = d.get("readiness") or {}
    rd = Readiness(**{k: rd_d.get(k) for k in
                      ("goal_approved", "scenario_approved",
                       "recovery_authorized", "owner", "action_defined",
                       "threshold_defined") if rd_d.get(k) is not None})
    dep_d = d.get("scenarioDependency")
    dep = ScenarioAdjustment(**dep_d) if dep_d else None
    owner = d.get("owner")
    return CapacitySignal(
        signal_class=d.get("signalClass"), scope=d.get("scope", ""),
        observation=obs, reference=None, variance=d.get("variance"),
        variance_state=d.get("varianceState", NOT_APPLICABLE),
        horizon_days=d.get("horizonDays"),
        constraint_date=d.get("constraintDate"),
        persistence_days=d.get("persistenceDays"), evidence=ev, readiness=rd,
        action=d.get("action", NONE_REQUIRED),
        owner=None if owner == OWNER_NOT_ASSIGNED else owner,
        impact=d.get("impact"), provenance=prov, scenario_dependency=dep)
