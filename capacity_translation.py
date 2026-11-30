"""CAP-WP1 Track B — executive translation.

Program_ID=CAP · Work_Package_ID=CAP-WP1 · Track=B
Specification: CAP-WP1_CAPACITY_SIGNAL_ARCHITECTURE.md §18, §20

English is produced FROM structured signals. Nothing here computes a
capacity fact, and nothing upstream stores a sentence. That direction is the
whole point: if a phrase could be authored independently of the evidence, it
could survive the evidence changing.

Two rules govern the vocabulary:

  1. No internal token reaches Tier 1. `UNSET_SOURCE` is not an executive
     word; "No approved volume goal is available for this period" is.

  2. "On track", "ahead", "behind", "healthy", "at risk", "surplus" and
     "shortfall" are CLAIMS. Each is emitted only where the structured
     evidence permits it, and the emitter refuses otherwise -- a conditional
     surplus is never called a surplus.
"""
from __future__ import annotations

import capacity_semantics as cs
import canonical_numeric as cn

#: Words that assert a verdict. Guarded so a future edit cannot slip one into
#: a state that does not support it; the rendering suite asserts the guard.
VERDICT_WORDS = ("on track", "ahead", "behind", "healthy", "at risk",
                 "surplus", "shortfall")


def _vol(value: float | None, unit: str = "charts") -> str:
    if value is None:
        return "an amount that cannot currently be calculated"
    return f"{abs(value):,.0f} {unit}"


def observation_phrase(obs: cs.CapacityObservation) -> str:
    """State a measure, or state precisely why there isn't one."""
    if obs.state == cs.MISSING:
        return f"{obs.name} has not been supplied"
    if obs.state == cs.UNSET:
        return f"{obs.name} has never been set"
    if obs.state == cs.UNSOURCED:
        return f"{obs.name} carries no approved source"
    if obs.state == cs.NOT_APPLICABLE:
        return f"{obs.name} does not apply to this scope"
    if obs.state == cs.NOT_CALCULABLE:
        return f"{obs.name} cannot be calculated from the available inputs"
    text = f"{obs.name} is {_vol(obs.value, obs.unit)}"
    if obs.state == cs.PROVISIONAL:
        through = obs.provenance.source_date or "the latest observed date"
        text += f", provisional through {through}"
    return text


def readiness_phrase(readiness: cs.Readiness) -> str | None:
    """Name the institutional blocker in the executive's own terms."""
    gaps = readiness.missing()
    if not gaps:
        return None
    return readiness_phrase_for(gaps[0])


def readiness_phrase_for(first: str) -> str:
    """The executive phrasing for ONE named readiness gap.

    Split out of `readiness_phrase` so a caller that has already chosen which
    gap to disclose (see `disclosure_clause`) reuses the same vocabulary table
    instead of authoring a second one that could drift from it.
    """
    return {
        "no approved volume goal":
            "No approved volume goal is available for this period",
        "scenario not approved":
            "A scenario adjustment in this projection is not yet approved",
        "recovery not authorized":
            "Projected balance depends on an adjustment that is not yet "
            "authorized",
        "no named owner": "No owner is recorded for this scope",
        "no defined action": "No agreed action is defined for this condition",
        "no governed materiality threshold":
            "No agreed threshold defines when this requires action",
    }.get(first, first)


#: Readiness gap that CAP-UX-2 retires from the executive surface.
#:
#: D-UX2-b removed the required-action clause from `bottom_line`, and D-UX2-d
#: removed the OWNER token cell; §4.7 moved CAP-U-02 to the governed backend.
#: The ownership DIMENSION is therefore off the page entirely -- but the
#: readiness clause reached it by a second route: every lane's readiness is
#: missing an owner, so `binding_constraint` returns "no named owner" and the
#: clause narrated the same governed absence the action clause had just stopped
#: narrating. Production rendered "No owner is recorded for this scope." while
#: the inverted CR.7g/CS.10h passed, because their fixtures set
#: `Readiness(owner="Ops")` -- readiness.missing() was empty, so the clause they
#: were meant to guard never ran in the test at all.
#:
#: The record stays complete: `binding_constraint` is UNCHANGED, still carries
#: "no named owner", and still reaches the payload, the governed audit and
#: CAP-U-02. Only the executive sentence stops repeating it.
_OWNERSHIP_GAP = "no named owner"


def disclosure_clause(sig: cs.CapacitySignal) -> str | None:
    """The one confidence limit the bottom line discloses, or None.

    Deliberately NOT `sig.binding_constraint`. That property puts readiness
    ahead of evidence and ownership first within readiness, which is correct
    for the governed record and wrong for a surface that no longer carries
    ownership: it would mask a WEAK evidence grade behind an absence the page
    deliberately stopped stating.
    """
    for gap in sig.readiness.missing():
        if gap != _OWNERSHIP_GAP:
            return readiness_phrase_for(gap)
    strength = sig.evidence.strength()
    if strength in (cs.WEAK, cs.INSUFFICIENT):
        return f"Confidence is limited: evidential strength is {strength}"
    return None


def signal_sentence(sig: cs.CapacitySignal) -> str:
    """One governed sentence per signal class.

    The unit is taken from the OBSERVATION, never defaulted. A capacity
    residual is measured in coders and a demand position in charts; a
    sentence that borrows the wrong noun states a quantity that does not
    exist, which is the same class of error as borrowing the wrong number.
    """
    scope = sig.scope
    var = sig.variance
    unit = sig.observation.unit
    horizon = (f" beginning {sig.constraint_date}" if sig.constraint_date
               else (f" within {sig.horizon_days} working days"
                     if sig.horizon_days is not None else ""))

    if sig.signal_class == cs.CURRENT_SHORTFALL:
        return (f"{scope}: modeled demand exceeds effective capacity by "
                f"{_vol(var, unit)} now")

    if sig.signal_class == cs.PROJECTED_SHORTFALL:
        return (f"{scope}: modeled demand is projected to exceed effective "
                f"capacity by {_vol(var, unit)}{horizon}")

    if sig.signal_class == cs.THRESHOLD_APPROACH:
        return (f"{scope}: capacity remains positive but is expected to reach "
                f"zero{horizon}")

    if sig.signal_class == cs.RECOVERY_DEPENDENCY:
        dep = sig.scenario_dependency
        if dep is not None and not dep.approved:
            return (f"{scope}: the plan closes only if {dep.scenario_id} "
                    f"delivers {_vol(dep.affected_volume)}, and that "
                    f"adjustment is not yet authorized")
        return (f"{scope}: the plan closes only if the approved recovery "
                f"delivers {_vol(var, unit)}")

    if sig.signal_class == cs.STRUCTURAL_IMBALANCE:
        return (f"{scope}: capacity is sufficient in aggregate but not in "
                f"every required segment")

    if sig.signal_class == cs.GOAL_READINESS_GAP:
        return (f"{scope}: volume is measurable, but no approved volume goal "
                f"is available for this period, so no target comparison is "
                f"shown")

    if sig.signal_class == cs.FORECAST_UNCERTAINTY:
        return (f"{scope}: the demand or capacity model has a material "
                f"limitation, so the projection is indicative only")

    if sig.signal_class == cs.RECONCILIATION_GAP:
        return (f"{scope}: demand and capacity inputs do not currently "
                f"reconcile")

    if sig.signal_class == cs.COVERAGE_BLIND_SPOT:
        return (f"{scope}: this capacity conclusion excludes part of the "
                f"required scope")

    if sig.signal_class == cs.ALL_CLEAR:
        return (f"{scope}: capacity exceeds modeled demand by {_vol(var, unit)}"
                f"{horizon or ''}, with no condition requiring executive "
                f"action")

    return f"{scope}: {sig.signal_class}"


def bottom_line(signals: list[cs.CapacitySignal]) -> str:
    """One sentence: whether capacity needs attention, where, when, and what.

    Deliberately built from the TOP-RANKED signal rather than from a summary
    statistic, so the headline cannot disagree with the list beneath it.
    """
    if not signals:
        return ("Capacity cannot be assessed: no governed capacity signal "
                "could be produced from the current sources.")

    ranked = cs.rank_signals(signals)
    top = ranked[0]

    if top.signal_class == cs.ALL_CLEAR:
        return ("No capacity issue currently requires executive action, on "
                "the governed data available.")

    sentence = signal_sentence(top)
    parts = [sentence[0].upper() + sentence[1:] + "."]

    dep = top.scenario_dependency
    if dep is not None and not dep.approved:
        parts.append("This conclusion depends on an adjustment that is not "
                     "yet authorized.")

    clause = disclosure_clause(top)
    if clause:
        parts.append(clause + ".")

    # D-UX2-b: the required-action clause is retired. It named an owner on
    # every render because no lane has one, so the sentence spent its most
    # prominent position restating a governed absence. What replaced it is not
    # a softer ownership claim -- it is NO ownership claim at all, which is
    # what the inverted CR.7g and CS.10h now assert. The gap statement and the
    # confidence clause above carry everything the sentence still asserts, and
    # the arithmetic levers (capacity_needed._levers) carry the alternative to
    # "add people" on the decision card itself.
    #
    # Nothing here consults top.owner. That is deliberate: a sentence that
    # cannot read the field cannot accidentally claim something about it.

    return " ".join(parts)


ACTION_TEXT = {
    cs.ADD_CAPACITY: "add capacity to this lane",
    cs.REALLOCATE_CAPACITY: "reallocate capacity between lanes",
    cs.EXTEND_DEADLINE: "renegotiate the affected deadline",
    cs.REDUCE_SCOPE: "reduce committed scope",
    cs.AUTHORIZE_RECOVERY: "authorize or decline the pending recovery",
    cs.SET_GOAL: "set the volume goal for this period",
    cs.RESOLVE_DATA: "resolve the underlying data gap",
    cs.INVESTIGATE_RECONCILIATION: "investigate the reconciliation break",
    cs.DISCLOSE_COVERAGE: "confirm the excluded scope is acceptable",
    cs.NONE_REQUIRED: "none required",
}


def coverage_sentence(included: list[str], excluded: list[str]) -> str:
    """Say what the conclusion covers, and what it does not."""
    inc = ", ".join(included) if included else "no scope"
    if not excluded:
        return f"Covers {inc}. No scope is excluded."
    return (f"Covers {inc}. This conclusion excludes "
            f"{', '.join(excluded)}.")


def freshness_sentence(as_of: str | None, provisional: bool) -> str:
    """SUPERSEDED for the Capacity strip by `source_horizon_phrase()` /
    `build_stamp_phrase()` (U-A2). Retained because it is still the governed
    sentence anywhere a single combined as-of stamp is the right answer, and
    because deleting it would silently change any caller not audited here.

    Why it stopped being right on the Capacity strip: `as_of` there is the
    EXECUTION date, and this sentence renders it to a leader as the date the
    DATA runs through — with `(final)` attached, which reads as a guarantee
    about the data rather than about the run.
    """
    if as_of is None:
        return "Data as-of date is not recorded."
    state = "provisional" if provisional else "final"
    return f"Data as of {as_of} ({state})."


def source_horizon_phrase(as_of: str | None, build_date: str | None) -> str:
    """The date the SOURCE data runs through, in the footer's vocabulary.

    U-A2. Two dates describe a dashboard and they are not interchangeable:
    how recent the DATA is, and when the PAGE was built. The Capacity strip
    used to render the second under a label that read like the first.

    `as_of` is asserted as a data horizon only when it can be one. A value
    equal to the build date cannot be told apart HERE from the execution
    clock, so it is reported as unrecorded rather than published as a
    horizon. That is the conservative direction deliberately: a genuinely
    same-day feed loses a little precision in its label, where the opposite
    error states a data horizon that is simply wrong. Once the producer
    carries the real feed maximum (N-A4) the guard stops firing on its own.
    """
    if not as_of:
        return "Source data date is not recorded"
    if build_date and str(as_of)[:10] == str(build_date)[:10]:
        return "Source data date not separately recorded"
    return f"Data through {as_of}"


def build_stamp_phrase(build_date: str | None) -> str:
    """When the page was generated — the footer's wording, so the two
    surfaces cannot drift into describing the same fact differently."""
    if not build_date:
        return "Build date is not recorded"
    return f"Generated {str(build_date)[:16]}"
