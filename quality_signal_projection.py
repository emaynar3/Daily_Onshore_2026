"""QR-WP4.1 — audience projections: Tier 1 glance, Tier 2 understand, Tier 3 audit.

Program: QR · Work package: QR-WP4.1 · Rule version: QR-WP4.1-1.0

Three projections of the SAME signal objects. Tier 3 is not a reduced view of
Tier 1 — it is the engineering truth, preserved verbatim. Nothing removed from
Tier 1 is deleted here; it is relocated.

Accessibility: semantic HTML, no meaning carried by colour alone (every state
carries its word), readable without styling, deterministic output.
"""
from __future__ import annotations

import html
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import quality_signal_model as M  # noqa: E402
import quality_signal_language as L  # noqa: E402


def _esc(text) -> str:
    return html.escape(str(text), quote=True)


# --------------------------------------------------------------------------
# TIER 1 — GLANCE
# --------------------------------------------------------------------------
def tier1_projection(signals, *, as_of: str) -> dict:
    """Ranked, capped, structured. Language is rendered from fields."""
    eligible = [s for s in signals if s.tier1_eligible()]
    ranked = sorted(eligible, key=M.rank_key)
    shown = ranked[:M.TIER1_MAX_SIGNALS]
    suppressed = ranked[M.TIER1_MAX_SIGNALS:]

    all_clear = not shown
    return {
        "as_of": as_of,
        "all_clear": all_clear,
        "all_clear_text": L.ALL_CLEAR if all_clear else "",
        "bottom_line": _bottom_line(shown),
        "signals": [
            {
                "signal_id": s.signal_id,
                "metric": s.metric,
                "class": s.signal_class,
                "severity": s.severity(),
                "binding_constraint": s.binding_constraint(),
                "action": s.permitted_action(),
                "owner_assigned": s.action.owner_assigned(),
                # Clock-free. Freshness is composed by the renderer from the
                # model's own asOf, so the projection stays invariant to it.
                "lines": L.tier1_lines_core(s),
                "provisional_period": s.evidence.provisional_period,
            }
            for s in shown
        ],
        "suppressed_count": len(suppressed),
        # Ranking honesty: when nothing has an assignable severity the order is
        # NOT a severity order, and saying so is part of the contract.
        "severity_ranking_degenerate": M.severity_ranking_is_degenerate(shown),
        "ranking_note": (
            "No signal has an authorized judgment rule, so this list is "
            "ordered by persistence, confidence and magnitude — not by "
            "severity." if M.severity_ranking_is_degenerate(shown) else ""),
    }


def _bottom_line(shown) -> str:
    """One sentence. Affirmative when nothing needs attention."""
    if not shown:
        return L.ALL_CLEAR
    unclassifiable = [s for s in shown
                      if s.severity() == M.SEVERITY_NOT_ASSIGNABLE]
    if len(unclassifiable) == len(shown):
        metrics = ", ".join(sorted(s.metric for s in shown))
        return (f"{metrics} are measured, and each month's result is "
                f"compared with Season to Date in percentage points. Season "
                f"to Date is a record of the season so far, not a target, so "
                f"no rule yet says whether a difference matters.")
    worst = shown[0]
    return (f"{worst.metric} is the most consequential open signal "
            f"({worst.severity().lower()}).")


# --------------------------------------------------------------------------
# TIER 2 — UNDERSTAND
# --------------------------------------------------------------------------
def tier2_projection(signal) -> dict:
    """Why we believe it, and what would change the verdict. Readable without
    knowing a single internal enum."""
    b, e, r = signal.benchmark, signal.evidence, signal.readiness
    would_change = []
    if not r.materiality_standard_exists:
        would_change.append(
            "Authorizing a rule for when a difference from Season to Date "
            "matters would let us say whether this one does.")
    if not r.benchmark_approved:
        would_change.append(
            "Season to Date is a measured record of the season so far, not a "
            "target. Approving a separate target would be needed before any "
            "difference could be called a shortfall.")
    if not r.owner_assigned:
        would_change.append(
            "Assigning an owner would make an operational response possible.")
    if not r.definitions_authorized:
        would_change.append(
            "Authorizing the metric definitions would remove the remaining "
            "definitional caveat.")
    if e.provisional_period:
        would_change.append(
            f"Closing {e.provisional_period} would make the latest period "
            f"final.")
    return {
        "signal_id": signal.signal_id,
        "metric": signal.metric,
        "evidence": {
            "strength": e.band,
            "population": e.population,
            "plain": _evidence_plain(e),
            "period_state": e.period_state,
            "provisional_period": e.provisional_period,
            "visible_groups": e.visible_groups,
            "total_groups": e.total_groups,
            "hidden_population": e.hidden_population,
        },
        "readiness": {
            "band": r.band,
            "plain": _readiness_plain(r),
            "benchmark_approved": r.benchmark_approved,
            "materiality_standard_exists": r.materiality_standard_exists,
            "definitions_authorized": r.definitions_authorized,
            "owner_assigned": r.owner_assigned,
        },
        "benchmark": {
            "type": b.type,
            "is_target": b.is_target(),
            "maturity": b.maturity,
            "value": b.value,
            "authority": b.authority,
            "applicable_period": b.applicable_period,
            "comparability_established": b.comparability_established,
            "permitted_interpretation": b.permitted_interpretation,
            "action_ceiling": b.action_ceiling(),
            "plain": (f"This is {L.NOT_A_TARGET_NOTE}. "
                      f"{b.permitted_interpretation}") if not b.is_target()
                     else b.permitted_interpretation,
        },
        "persistence": {
            "periods_observed": signal.persistence.periods_observed,
            "direction": signal.persistence.direction,
            "blocked_by": signal.persistence.classification_blocked_by,
            "excluded_periods": list(signal.persistence.excluded_periods),
            "plain": (
                "Period-over-period movement is not classified yet, so no "
                "trend is claimed." if not
                signal.persistence.direction_publishable()
                else f"Direction over {signal.persistence.periods_observed} "
                     f"closed periods: {signal.persistence.direction}."),
        },
        "materiality": {
            "difference": signal.materiality.arithmetic_difference,
            "severity": signal.severity(),
            "blocked_by": list(signal.materiality.blocked_by),
            "plain": ("Severity cannot be assigned because "
                      + ", ".join(_humanise(c) for c in
                                  signal.materiality.blocked_by) + ".")
            if signal.severity() == M.SEVERITY_NOT_ASSIGNABLE else "",
        },
        "action": {
            "verb": signal.permitted_action(),
            "requested_verb": signal.action.verb,
            "capped_by_maturity": signal.permitted_action() != signal.action.verb,
            "owner": signal.action.owner or "not yet assigned",
            "rationale": signal.action.rationale,
            "governance_followup": signal.action.governance_followup,
        },
        "what_would_change_the_verdict": would_change,
    }


def _humanise(code: str) -> str:
    return {
        "NO_AUTHORIZED_JUDGMENT_RULE": "no rule defines when a difference matters",
        "NO_OPERATIONAL_OWNER": "no owner is assigned",
        "NO_DEFINED_CONSEQUENCE": "missing a Season-to-Date difference has no defined consequence",
    }.get(code, code.replace("_", " ").lower())


def _evidence_plain(e) -> str:
    if e.band == M.EVIDENCE_STRONG:
        return (f"Measured across {e.population:,} reviewed units — a large "
                f"and reliable population.")
    if e.band == M.EVIDENCE_MODERATE:
        return f"Measured across {e.population:,} reviewed units."
    if e.band == M.EVIDENCE_NONE:
        return "No reviewed units are available for this metric."
    return (f"Only {e.population:,} reviewed units — too few to distinguish "
            f"this from normal variation.")


def _readiness_plain(r) -> str:
    if r.band == M.READINESS_READY:
        return "The governed framework permits classifying this difference."
    missing = []
    if not r.benchmark_approved:
        missing.append("an approved target (Season to Date is not one)")
    if not r.materiality_standard_exists:
        missing.append("a rule for when a difference matters")
    if not r.definitions_authorized:
        missing.append("authorized metric definitions")
    if not r.owner_assigned:
        missing.append("an assigned owner")
    return ("The governed framework does not yet permit classifying this "
            "difference: " + ", ".join(missing) + " " +
            ("are" if len(missing) > 1 else "is") + " missing.")


# --------------------------------------------------------------------------
# TIER 3 — AUDIT. Engineering truth, verbatim. Nothing softened.
# --------------------------------------------------------------------------
def tier3_projection(signal) -> dict:
    return {
        "signal_id": signal.signal_id,
        "metric": signal.metric,
        "internal_states": list(signal.internal_states),
        "reason_codes": list(signal.reason_codes),
        "evidence_state": signal.evidence.__dict__,
        "benchmark_state": signal.benchmark.__dict__,
        "persistence_state": signal.persistence.__dict__,
        "materiality_state": signal.materiality.__dict__,
        "readiness_state": signal.readiness.__dict__,
        "action_state": signal.action.__dict__,
        "binding_constraint": signal.binding_constraint(),
        "severity": signal.severity(),
        "permitted_action": signal.permitted_action(),
        "provenance": dict(signal.provenance),
    }


# --------------------------------------------------------------------------
# RENDERING. Semantic HTML, deterministic, no colour-only meaning.
# --------------------------------------------------------------------------
def render_tier1_html(projection: dict) -> str:
    parts = ['<section class="qr-signals" aria-label="Quality signals">']
    parts.append(f'<p class="qr-bottom-line"><strong>Bottom line:</strong> '
                 f'{_esc(projection["bottom_line"])}</p>')
    if projection["all_clear"]:
        parts.append(f'<p class="qr-all-clear">'
                     f'{_esc(projection["all_clear_text"])}</p>')
    if projection["ranking_note"]:
        parts.append(f'<p class="qr-ranking-note">'
                     f'{_esc(projection["ranking_note"])}</p>')
    for sig in projection["signals"]:
        parts.append('<article class="qr-signal">')
        parts.append(f'<h4>{_esc(sig["metric"])}</h4>')
        # State carries its WORD, never colour alone.
        parts.append(f'<p class="qr-state-chip">Severity: '
                     f'{_esc(sig["severity"].replace("_", " ").lower())}</p>')
        for line in sig["lines"]:
            parts.append(f'<p>{_esc(line)}</p>')
        parts.append('</article>')
    parts.append('</section>')
    return "\n".join(parts)
