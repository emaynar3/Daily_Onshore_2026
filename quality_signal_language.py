"""QR-WP4.1 — internal state to executive language.

Program: QR · Work package: QR-WP4.1 · Rule version: QR-WP4.1-1.0

Wording is DERIVED here from the structured fields in `quality_signal_model`.
It is never the source of truth, so a gate asserts on structure and this module
can be reworded without silently changing a governed meaning.

Four rules govern every string:

L1  Translate the CONSEQUENCE, not the state. `NO_AUTHORIZED_JUDGMENT_RULE`
    does not mean "no authorized judgment rule" to a reader; it means *we can
    measure this and tell you the difference, but no rule says whether it
    matters.*
L2  Name the BLOCKER, not the block. "Cannot evaluate" tells the reader they
    are stuck. "No rule defines when a difference matters" tells them what
    would unblock it and who owns that.
L3  Prefer the concrete noun. "330,549 reviewed units" beats "sufficient
    sample".
L4  Grammar encodes epistemic status: observations are declarative past tense,
    interpretations carry explicit hedges, actions are imperative.

`INSUFFICIENT_EVIDENCE` is deliberately absent from every executive string. It
remains a legitimate INTERNAL state and appears verbatim in Tier 3. What it may
never do is appear as the executive explanation beside a large denominator,
because the reader can see the denominator and the sentence is then visibly
false.
"""
from __future__ import annotations

import quality_signal_model as M

# Internal tokens that must never reach a Tier 1 surface.
BANNED_IN_TIER1 = (
    "INSUFFICIENT_EVIDENCE", "BENCHMARK_UNRESOLVED",
    "SOURCE_DISAGREEMENT", "GOAL_UNSET", "DEGRADED_CONFIDENCE",
    "PROHIBITED_CONCLUSION", "NO_AUTHORIZED_JUDGMENT_RULE",
    "CURRENT_BELOW_SEASON_TO_DATE", "CURRENT_ABOVE_SEASON_TO_DATE",
    "SEASON_TO_DATE_NOT_COMPARABLE", "SCOPE_IS_SEASON_TO_DATE",
    "NOT_COMPARABLE", "PENDING_QR_D01_D02",
    "NOT_CLASSIFIED_PENDING_QR_D08", "ELIGIBLE_UNCONFIRMED",
    "NOT_ASSIGNABLE", "UNKNOWN", "WATCH", "NOT_IN_EXTRACT",
)

# One binding-constraint sentence per reason code. Specific, not generic:
# specificity is what makes the statement actionable, because it names the
# thing that would unblock it.
CONSTRAINT_SENTENCE = {
    "NO_AUTHORIZED_JUDGMENT_RULE":
        "No authorized rule says how large a difference from Season to Date "
        "has to be before it matters, so this one is reported, not judged.",
    "SEASON_TO_DATE_NOT_COMPARABLE":
        "Season to Date is not available for the whole of this population, so "
        "no difference is shown.",
    "SCOPE_IS_SEASON_TO_DATE":
        "This figure covers the whole season, so it already is the "
        "Season-to-Date result; there is nothing to compare it against.",
    "PENDING_QR_D01_D02":
        "The metric definitions are not yet authorized.",
    "CURRENT_BELOW_SEASON_TO_DATE":
        "This is a difference from the season average, not a verdict.",
    "CURRENT_ABOVE_SEASON_TO_DATE":
        "This is a difference from the season average, not a verdict.",
    "NOT_CLASSIFIED_PENDING_QR_D08":
        "Period-over-period movement cannot be classified yet.",
    "OWNER_UNASSIGNED":
        "No owner has been assigned for this metric yet.",
    "SMALL_POPULATION":
        "Too few reviewed units to distinguish this from normal variation.",
    "PROVISIONAL_PERIOD":
        "Based on partial data; the latest period is still provisional.",
    "SOURCE_DISAGREEMENT":
        "Two sources report different values; reconciliation is in progress.",
}

BENCHMARK_PHRASE = {
    M.BENCH_CONTRACTUAL_TARGET: "the contracted target",
    M.BENCH_GOVERNED_STANDARD: "the approved standard",
    M.BENCH_HISTORICAL_BASELINE: "Season to Date",
    M.BENCH_STATISTICAL_EXPECTATION: "the statistically expected range",
    M.BENCH_SOURCE_REFERENCE: "the source benchmark",
    M.BENCH_PLANNING_ASSUMPTION: "the planning assumption",
    M.BENCH_ASPIRATIONAL_GOAL: "the stated ambition",
}

# Why the comparator is not a target. Season to Date is a MEASURE of what has
# already happened this season, computed from these same reviews — so it is
# descriptive, and nothing is owed against it.
NOT_A_TARGET_NOTE = ("a measure of the season so far, not a target")

ACTION_PHRASE = {
    M.ACTION_NO_ACTION: "No action required.",
    M.ACTION_MONITOR: "Monitor.",
    M.ACTION_INVESTIGATE: "Investigate.",
    M.ACTION_ESCALATE: "Escalate.",
    M.ACTION_AWAIT_EVIDENCE: "Wait for more evidence.",
    M.ACTION_ADVANCE_GOVERNANCE: "Progress the outstanding governance decision.",
}

ALL_CLEAR = "No quality signals require executive attention this period."


def fmt_count(n) -> int | str:
    return f"{n:,}" if isinstance(n, int) else n


def fmt_rate(value) -> str:
    return f"{value * 100:.1f}%"


def fmt_pp(value) -> str:
    """Percentage points, truthful about very small differences.

    A gap of 0.0017 pp must not render as '+0.00 pp': that reads as exactly
    zero, which is a different claim from 'smaller than we display'.
    """
    if value is None:
        return "not available"
    pp = value * 100
    if pp == 0:
        return "0.00 pp"
    if abs(pp) < 0.01:
        # DISPLAY ROUNDING, not a tolerance. The direction is preserved.
        return ("below by less than 0.01 pp" if pp < 0
                else "above by less than 0.01 pp")
    return f"{abs(pp):.2f} pp {'below' if pp < 0 else 'above'}"


def observation_sentence(signal) -> str:
    """L4: declarative, past tense, no interpretation."""
    return (f"{signal.metric} is {fmt_rate(signal.observation_value)} across "
            f"{fmt_count(signal.evidence.population)} reviewed units "
            f"({signal.observation_period}).")


def reference_sentence(signal) -> str:
    """State the comparator and the difference — or say why there is none.

    A missing difference is never rendered as a zero difference. At enterprise
    scope the figure spans the whole season and therefore IS the Season-to-Date
    result, so the honest sentence says exactly that rather than printing the
    regrouping residue that the previous release published as a signal.
    """
    b = signal.benchmark
    if b.should_hide():
        return ("No comparison is available for this metric, so none is "
                "shown.")
    phrase = BENCHMARK_PHRASE.get(b.type, "the reference")
    difference = signal.materiality.arithmetic_difference

    if difference is None:
        if "SCOPE_IS_SEASON_TO_DATE" in signal.reason_codes:
            return (f"This figure covers the whole season, so it is the "
                    f"{phrase} result. A month-by-month comparison against "
                    f"{phrase} is shown below.")
        return (f"No {phrase} comparison is available for this population.")

    period = f" for {b.applicable_period}" if b.applicable_period else ""
    line = f"Compared with {phrase}{period}: {fmt_pp(difference)}."
    if not b.is_target():
        line += f" {phrase} is {NOT_A_TARGET_NOTE}."
    return line


def constraint_sentence(signal) -> str:
    """The ONE sentence naming the binding constraint, in plain language.

    Silence is the strongest confidence statement available: when nothing is
    limiting the claim, no qualifier is emitted at all. Adding "high
    confidence" everywhere would devalue the concept.
    """
    constraint = signal.binding_constraint()
    if constraint == M.CONSTRAINT_NONE:
        return ""
    for code in signal.reason_codes:
        if code in CONSTRAINT_SENTENCE:
            return CONSTRAINT_SENTENCE[code]
    if constraint == M.CONSTRAINT_EVIDENCE:
        return CONSTRAINT_SENTENCE["SMALL_POPULATION"]
    return CONSTRAINT_SENTENCE["NO_AUTHORIZED_JUDGMENT_RULE"]


def severity_sentence(signal) -> str:
    """A governed refusal to classify is a real statement, not an omission."""
    if signal.severity() == M.SEVERITY_NOT_ASSIGNABLE:
        return ("Season to Date is a historical measure, not a target, so no "
                "severity is assigned to a difference from it.")
    return f"Assessed as {signal.severity().lower()}."


def action_sentence(signal) -> str:
    verb = ACTION_PHRASE.get(signal.permitted_action(), "Monitor.")
    owner = (signal.action.owner if signal.action.owner_assigned()
             else "Owner: not yet assigned.")
    parts = [verb]
    if signal.action.governance_followup:
        parts.append(signal.action.governance_followup)
    parts.append(owner if not signal.action.owner_assigned()
                 else f"Owner: {owner}.")
    return " ".join(parts)


def coverage_sentence(signal) -> str:
    e = signal.evidence
    if not e.total_groups or e.visible_groups >= e.total_groups:
        return ""
    return (f"Covers {e.visible_groups} of {e.total_groups} client groups. "
            f"{fmt_count(e.hidden_population)} reviewed units sit outside the "
            f"visible group set and are included in the enterprise figure but "
            f"not in the per-group view.")


def freshness_sentence(signal, as_of: str) -> str:
    line = f"As of {as_of}."
    if signal.evidence.provisional_period:
        line += (f" {signal.evidence.provisional_period} is provisional and "
                 f"may still change.")
    return line


def tier1_lines_core(signal) -> list:
    """Tier 1 lines EXCLUDING freshness — every one clock-invariant.

    Freshness is the only Tier 1 sentence that depends on the execution clock,
    and it is presentational: `as_of` is provenance, not analysis. Keeping it
    out of the projection is what lets the executive model satisfy QR.39's
    invariance contract — moving `as_of` 73 years may not change a single
    analytical field. The renderer composes the freshness line at render time
    from the model's own `asOf` and the data-derived provisional period.
    """
    lines = [observation_sentence(signal), reference_sentence(signal),
             severity_sentence(signal)]
    constraint = constraint_sentence(signal)
    if constraint:
        lines.append(constraint)
    lines.append(action_sentence(signal))
    coverage = coverage_sentence(signal)
    if coverage:
        lines.append(coverage)
    return [ln for ln in lines if ln]


def tier1_lines(signal, as_of: str) -> list:
    """The complete Tier 1 projection for one signal, in order."""
    lines = [observation_sentence(signal), reference_sentence(signal),
             severity_sentence(signal)]
    constraint = constraint_sentence(signal)
    if constraint:
        lines.append(constraint)
    lines.append(action_sentence(signal))
    coverage = coverage_sentence(signal)
    if coverage:
        lines.append(coverage)
    lines.append(freshness_sentence(signal, as_of))
    return [ln for ln in lines if ln]


def contains_banned_token(text: str) -> list:
    """Internal tokens that leaked into an executive surface."""
    found = []
    upper = text.upper()
    for token in BANNED_IN_TIER1:
        # Word-ish containment: these are SCREAMING_SNAKE tokens, so a raw
        # substring hit is the leak we care about.
        if token in upper and token.replace("_", " ") not in upper:
            found.append(token)
        elif token in text:
            found.append(token)
    return sorted(set(found))


def contradiction_check(signal, text: str) -> list:
    """The flagship contradiction, made structurally impossible.

    'Insufficient evidence' beside 330,549 reviewed units is the defect this
    work exists to remove. The rule is not "never say insufficient" — it is
    that an EVIDENCE-shaped explanation may not be given when the evidence is
    strong and the real constraint is READINESS.
    """
    problems = []
    lowered = text.lower()
    evidence_language = ("insufficient evidence", "not enough data",
                         "too few reviewed units", "insufficient data")
    if signal.evidence.band == M.EVIDENCE_STRONG:
        for phrase in evidence_language:
            if phrase in lowered:
                problems.append(
                    f"evidence-limited language {phrase!r} used while evidence "
                    f"is {signal.evidence.band} on "
                    f"{signal.evidence.population:,} units; the binding "
                    f"constraint is {signal.binding_constraint()}")
    # Remove every NEGATED mention before looking for the word. Saying
    # "not a target" is the disclosure this rule exists to require, so it must
    # not itself trip the rule. Only an AFFIRMATIVE use is a defect.
    stripped = lowered.replace(NOT_A_TARGET_NOTE.lower(), "")
    for negation in ("is not a target", "not a target", "is not one",
                     "no approved target", "an approved target"):
        stripped = stripped.replace(negation, "")
    if not signal.benchmark.is_target() and "target" in stripped:
        problems.append(
            f"the word 'target' used for a {signal.benchmark.type} comparator, "
            f"which has no defined consequence for missing it")
    for word in M.PROHIBITED_VOCABULARY:
        if word.lower() in lowered:
            problems.append(f"prohibited vocabulary {word!r}")
    return problems
