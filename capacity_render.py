"""CAP-WP1 Track B — Tier 1 / Tier 2 / Tier 3 rendering.

Program_ID=CAP · Work_Package_ID=CAP-WP1 · Track=B
Specification: CAP-WP1_CAPACITY_SIGNAL_ARCHITECTURE.md §15-17, §18-21

Every string and every visual treatment is a PROJECTION of a structured
signal. This module performs no capacity arithmetic: if a number appears
here it was computed in `capacity_producer` and carried in a
`CapacityObservation` that knows its own state.

Accessibility is a contract, not a polish pass:
  - state is carried in TEXT as well as colour, so a monochrome or
    screen-reader reading loses nothing;
  - the disclosure controls are real <details>/<summary>, keyboard-operable
    without any script;
  - headings nest in order and tables carry scoped headers.
"""
from __future__ import annotations

import html as _html
from decimal import Decimal, ROUND_HALF_EVEN

import canonical_numeric as cn
import capacity_semantics as cs
import capacity_translation as ct

# --------------------------------------------------------------------------
# Executive state (specification §8 of the brief)
# --------------------------------------------------------------------------
ACTION_REQUIRED = "ACTION_REQUIRED"
ATTENTION_REQUIRED = "ATTENTION_REQUIRED"
DEPENDENT = "DEPENDENT"
EVIDENCE_LIMITED = "EVIDENCE_LIMITED"
READINESS_LIMITED = "READINESS_LIMITED"
ALL_CLEAR_STATE = "ALL_CLEAR"

EXECUTIVE_STATES = (ACTION_REQUIRED, ATTENTION_REQUIRED, DEPENDENT,
                    EVIDENCE_LIMITED, READINESS_LIMITED, ALL_CLEAR_STATE)

#: Human label per state. The label is what a screen reader announces, so it
#: must stand alone without the accompanying colour.
#:
#: U-A6. These labels used to read "Action required" / "Attention required" /
#: "No action required". Each of those is a SEVERITY VERDICT, and this page
#: says three lines below the chip that no rule authorizes one: the binding
#: constraint narrates "No agreed threshold defines when this requires action"
#: (`capacity_translation.py`) and Tier 2 states that a governed materiality
#: threshold "would allow these residuals to be classified rather than only
#: reported". The surface therefore asserted a conclusion and denied having
#: the authority to assert it, in the same view, and a reader could not tell
#: which half to believe.
#:
#: Severity is not assignable without an approved materiality rule, so the
#: label now reports the MAGNITUDE CONDITION and names the missing rule
#: instead of ranking it. The residual value sits immediately below the chip,
#: so the quantity stays the prominent read.
#:
#: "No action required" was the worse of the two directions: it is a verdict
#: of SAFETY drawn from the same absent rule, and absence of measurement is
#: not evidence of stability. It becomes a statement about what was observed.
#:
#: The three factual states are untouched — they describe a condition of the
#: evidence, not a ranking of consequence, and were never verdicts.
#:
#: This removes an unsupported conclusion. It does not create a threshold,
#: imply one, or rule on what a threshold should be.
STATE_LABEL = {
    ACTION_REQUIRED: "Capacity gap reported — no action threshold agreed",
    ATTENTION_REQUIRED: "Capacity gap projected — no action threshold agreed",
    DEPENDENT: "Depends on an unapproved adjustment",
    EVIDENCE_LIMITED: "Evidence limited",
    READINESS_LIMITED: "Readiness limited",
    ALL_CLEAR_STATE: "No capacity gap reported",
}
#: Colour is a SECOND channel only. Nothing is encoded by colour alone.
#:
#: U-A6, second half. The three de-ranked states used to be painted #FF612B
#: (alarm red) and #15A796 (success green). Once their LABELS stopped ranking
#: severity, colour became the only channel still ranking it — so the chip
#: would have re-asserted with hue exactly the conclusion the words had just
#: withdrawn, and the two channels would have disagreed inside one component.
#: Neutralizing the hue REMOVES an unsupported ordering; it does not create,
#: imply or rule on a materiality threshold. No information is lost: the
#: magnitude renders immediately below the chip and the label states the
#: condition.
#:
#: So the three measured-but-unclassified states share ONE informational tone
#: and are deliberately indistinguishable from one another by colour —
#: "capacity gap reported" and "no capacity gap reported" must not be rankable
#: by hue when no rule ranks them. The three evidence-condition states keep a
#: neutral grey, which distinguishes "measurement is limited" from "measured,
#: unclassified" WITHOUT ordering either against the other.
#:
#: Both tones are AA-legible for the 12px bold `.cap-sig-state` chip on its
#: #FFFFFF card (WCAG 1.4.3 small text, 4.5:1): #002677 = 13.60:1,
#: #63666A = 5.77:1. The previous palette failed at every state — #FF612B and
#: #15A796 at 3.00:1, #7D7F81 at 4.02:1. Contrast is fixed HERE, in the
#: governed value, rather than in the stylesheet, because `.cap-sig-state`
#: must never carry a colour rule that could select a hue by meaning.
STATE_COLOR = {
    ACTION_REQUIRED: "#002677",
    ATTENTION_REQUIRED: "#002677",
    DEPENDENT: "#63666A",
    EVIDENCE_LIMITED: "#63666A",
    READINESS_LIMITED: "#63666A",
    ALL_CLEAR_STATE: "#002677",
}

# D-UX2-a: the `capacity-signal` tab is retired. `capacity-needed` is the single
# Capacity surface, and these sections render INTO it, so this module no longer
# owns a tab button or a tab body. The old deep link `#capacity-signal` is kept
# alive by an alias in the document's hash router rather than by a second tab.


def executive_state(signals: list[cs.CapacitySignal]) -> str:
    """The single governed state for the whole tab.

    ALL_CLEAR is returned only when the top-ranked signal IS an all-clear and
    nothing else outranks it -- so a constrained segment or an unapproved
    dependency mechanically prevents it, rather than relying on a reviewer to
    notice.
    """
    if not signals:
        return EVIDENCE_LIMITED
    top = cs.rank_signals(signals)[0]

    if top.signal_class == cs.ALL_CLEAR:
        # Specification §17: an all-clear requires the readiness conditions to
        # be met, not merely a comfortable residual. A lane-level ALL_CLEAR is
        # a statement about CAPACITY; the tab-level all-clear is a statement
        # about the whole governed picture, and with no approved goal that
        # picture is incomplete. Downgrading here rather than at the lane
        # keeps the capacity fact intact while refusing the broader claim.
        if top.readiness.level() == cs.NOT_READY:
            return READINESS_LIMITED
        return ALL_CLEAR_STATE
    dep = top.scenario_dependency
    if dep is not None and not dep.approved:
        return DEPENDENT
    if top.signal_class in (cs.CURRENT_SHORTFALL, cs.RECONCILIATION_GAP,
                            cs.STRUCTURAL_IMBALANCE):
        return ACTION_REQUIRED
    if top.signal_class in (cs.PROJECTED_SHORTFALL, cs.THRESHOLD_APPROACH):
        return ATTENTION_REQUIRED
    if top.signal_class == cs.RECOVERY_DEPENDENCY:
        return DEPENDENT
    if top.signal_class == cs.GOAL_READINESS_GAP:
        return READINESS_LIMITED
    if top.readiness.missing():
        return READINESS_LIMITED
    return EVIDENCE_LIMITED


def _esc(text) -> str:
    return _html.escape(str(text if text is not None else ""), quote=True)


def display_number(canonical: str) -> str:
    """D-UX2-c — the executive rendering of a governed canonical figure.

    `-1702.301532` becomes `−1,702`. Three properties, each deliberate:

    * **Half-even**, the governed rounding mode (NC.6c'). VH has accepted the
      consequence: a `1596.38` gap displays as `1,596`, rounded DOWN. A display
      that rounded the other way would be a second, kinder set of books.
    * **Whole units.** Six decimal places of a coder count is precision the
      measurement does not have -- the capacity input is a daily-maximum proxy.
    * **Locale-independent.** `,` grouping is fixed by the format spec, not by
      the environment's locale, so gate 6.5.F2 byte-stability holds.

    Sign convention, applied uniformly (§5.2): a minus sign for negatives and
    nothing for non-negatives. Never the word "shortfall" -- CN.7 bans it.
    """
    value = Decimal(canonical).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN)
    return f"{'−' if value < 0 else ''}{abs(value):,}"


def num_span(canonical: str) -> str:
    """The one display form for a governed figure anywhere in the Capacity tab.

    Formatted glyph visible, canonical string carried beside it in
    `data-canonical` -- moved, not dropped. Every displayed numeric on the tab
    goes through here, which is what makes the §5 guarantee assertable as a
    property of the rendered document rather than of a list of call sites.

    Markup is byte-identical for every cell ON PURPOSE. Gate NC.8a matches
    `<span class="cap-num" data-canonical="...">...</span>` exactly; a second
    class or a trailing attribute on the audit-tier cells would slip them out
    of that regex and leave them unchecked -- swapping a visible defect for an
    invisible one.
    """
    return (f'<span class="cap-num" data-canonical="{_esc(canonical)}">'
            f'{_esc(display_number(canonical))}</span>')


def _obs_cell(obs_dict: dict, *, governed: bool = False) -> str:
    """A measure, or the governed reason there is no measure.

    §5.1 asks where the boundary sits between a GOVERNED NUMERIC CELL and an
    EXECUTIVE DISPLAY CELL. It is NOT inside this renderer, and the `governed`
    flag drawing it here was the defect:

      * A governed numeric cell is an ARTIFACT cell -- a CSV field on disk,
        canonical, enforced by NC.4a/NC.4b, which iterate GOVERNED_ARTIFACTS
        and never read the HTML at all.
      * An executive display cell is an HTML cell -- formatted glyph plus its
        `data-canonical` twin, enforced by NC.8a and by the §5 tab-wide
        guarantee gate.

    Drawing it inside the HTML instead put 31 raw multi-decimal figures on the
    surface a leader actually reads -- the lane comparison table and the demand
    bridge among them -- while `1,596 coders` sat formatted inches above. The
    audit tier's need is that the exact produced value be PRESENT, diffable and
    machine-readable; `data-canonical` satisfies that without printing
    `2203248.047189` at a human.

    `governed` is retained as an accepted no-op so no caller silently changes
    meaning, and so the flag's disappearance is a deliberate later edit rather
    than an accident of this one.
    """
    canonical = obs_dict.get("canonical") or ""
    state = obs_dict.get("state")
    if not canonical:
        return f'<span class="cap-absent">{_esc(_STATE_TEXT.get(state, state))}</span>'
    unit = f' <span class="cap-unit">{_esc(obs_dict.get("unit"))}</span>'
    return f'{num_span(canonical)}{unit}'


_STATE_TEXT = {
    cs.MISSING: "not supplied",
    cs.UNSET: "never set",
    cs.UNSOURCED: "no approved source",
    cs.NOT_APPLICABLE: "not applicable",
    cs.NOT_CALCULABLE: "cannot be calculated",
}

#: The rules that predate CAP-UX-1. `Onshore_Monthly_Tracker` head-injects a
#: byte-identical copy of these into the document stylesheet, so this constant
#: is a MIRROR, not the live source -- see `CAPACITY_ZONE_CSS` below for why
#: that distinction is load-bearing.
_CAPACITY_BASE_CSS = """
        .cap-sig-state { display:inline-block; padding:4px 10px; border-radius:12px;
                         font-size:12px; font-weight:700; border:1px solid currentColor; }
        .cap-bottom-line { border-left:4px solid; padding:12px 16px; margin:14px 0;
                           background:var(--card, #fff); border-radius:6px; }
        .cap-absent { color:#7D7F81; font-style:italic; }
        .cap-unit { color:#7D7F81; font-size:11px; }
        /* D-UX2-c. An executive display cell. Tabular figures so a column of
           them aligns on the digit rather than on the glyph width; the
           governed canonical string travels with it in data-canonical. */
        .cap-num { font-variant-numeric:tabular-nums; }
        .cap-sig-table { width:100%; border-collapse:collapse; margin:10px 0; }
        .cap-sig-table th, .cap-sig-table td { text-align:left; padding:6px 8px;
                           border-bottom:1px solid #E5E5E6; font-size:13px; }
        .cap-tier details { margin:8px 0; }
        .cap-tier summary { cursor:pointer; font-weight:600; padding:4px 0; }
        .cap-tier summary:focus { outline:2px solid #002677; outline-offset:2px; }
        /* UX-DEF-01. Five table captions carry the visually-hidden class and
           nothing defined it, so all five rendered as visible centred body
           text above their tables — strings written to be invisible,
           duplicating the heading immediately above them. The captions
           themselves are required by CR.6c and give five tables a real
           accessible name, so the fix is to define the rule, never to delete
           them. Removed from view, kept in the accessibility tree. */
        .sr-only { position:absolute; width:1px; height:1px; margin:-1px;
                   padding:0; overflow:hidden; clip:rect(0 0 0 0);
                   white-space:nowrap; border:0; }
"""

#: CAP-UX-1 — the approved zone, card and chip presentation rules.
#:
#: Emitted by `render_tier1()` rather than added to the document stylesheet,
#: because the stylesheet copy of `_CAPACITY_BASE_CSS` is maintained inside
#: `Onshore_Monthly_Tracker`, which this change is not authorized to touch.
#: Emitting only the NEW rules keeps a single definition of each rule in the
#: document: the base rules stay where they already live, the zone rules live
#: here, and nothing is duplicated for the cascade to arbitrate. That the
#: module-level stylesheet is not the injected one is a pre-existing defect,
#: recorded for separate correction; it is not created or widened here.
#:
#: Every colour is an existing dashboard token: #002677 headings, #FF612B
#: action, #15A796 clear, card #FFFFFF on #D9F6FA at 12px radius. Nothing here
#: encodes a state -- the state words are in the markup, and these rules only
#: change size, surface, order of attention and emphasis.
CAPACITY_ZONE_CSS = """
        .cap-zone { display:flex; align-items:baseline; gap:10px; margin:20px 0 8px;
                    padding-left:8px; border-left:3px solid #002677; font-size:11px;
                    font-weight:700; text-transform:uppercase; letter-spacing:.08em;
                    color:#002677; }
        .cap-zone-note { margin-left:auto; font-size:11px; font-weight:400;
                    letter-spacing:0; text-transform:none; color:#7D7F81; }
        .cap-decision { background:#FFFFFF; border:1px solid #D9F6FA;
                    border-left:4px solid #7D7F81; border-radius:12px;
                    box-shadow:0 2px 6px rgba(0,0,0,0.04); padding:18px 20px; }
        .cap-decision-grid { display:grid; gap:20px;
                    grid-template-columns:minmax(0,7fr) minmax(0,9fr); }
        .cap-gap { border-right:1px solid #E5E5E6; padding-right:18px; }
        .cap-gap-k, .cap-cell-k, .cap-compare-k { display:block; font-size:10px;
                    font-weight:700; text-transform:uppercase; letter-spacing:.07em;
                    color:#7D7F81; margin:10px 0 2px; }
        .cap-gap-v { font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;
                    font-size:38px; font-weight:700; line-height:1.05;
                    color:#002677; margin:0; word-break:break-word; }
        .cap-gap-v .cap-unit { font-size:13px; }
        .cap-gap-note { font-size:11px; color:#7D7F81; margin:8px 0 0; }
        .cap-compare-h { display:block; font-size:10px; font-weight:700;
                    text-transform:uppercase; letter-spacing:.07em; color:#7D7F81;
                    margin-bottom:10px; }
        .cap-bar-row { display:grid; align-items:center; gap:10px; margin:6px 0;
                    grid-template-columns:minmax(88px,auto) minmax(0,1fr) minmax(120px,auto); }
        .cap-bar-k { font-size:12px; font-weight:600; color:#1F2933; }
        .cap-bar-track { display:block; height:12px; background:#F2F2F0;
                    border-radius:6px; overflow:hidden; }
        .cap-bar-fill { display:block; height:12px; border-radius:6px; }
        .cap-bar-req { background:#FF612B; }
        .cap-bar-cap { background:#005EB8; }
        .cap-bar-v { font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace;
                    font-size:12.5px; color:#1F2933; text-align:right; }
        .cap-compare-note { font-size:11px; color:#7D7F81; margin:10px 0 0; }
        .cap-action { margin-top:16px; padding-top:14px;
                    border-top:1px solid #E5E5E6; }
        .cap-action-h { font-size:16px; font-weight:700; color:#002677;
                    margin-left:8px; }
        .cap-chip { display:inline-block; margin:8px 6px 0 0; padding:3px 10px;
                    border:1px solid #D9D9D6; border-radius:11px; background:#FAFAF8;
                    font-size:11px; color:#4B4D4F; }
        .cap-chip-lead { background:#FF612B; border-color:#FF612B; color:#FFFFFF;
                    font-weight:700; text-transform:uppercase; letter-spacing:.05em;
                    margin-top:0; }
        .cap-decision .cap-bottom-line { border:1px solid #E5E5E6; border-left:4px solid;
                    background:#FAFAF8; font-size:13px; margin:14px 0 0; }
        /* §4.1.2. The arithmetic levers, promoted out of 12px grey at the
           bottom of the lane table onto the decision card. Sized between the
           bottom line and a note: it is a restatement of the same gap, not a
           second conclusion competing with it. */
        .cap-levers { margin:10px 0 0; font-size:13px; color:#4B4D4F;
                    line-height:1.5; }
        .cap-levers strong { color:#002677; }
        /* D-UX2-d left FRESHNESS as the only cell in this strip; the state
           chip is now the sole carrier of evidence and readiness. A four-column
           template would have stranded it in the first quarter of a wide empty
           box, so the grid follows its contents. */
        .cap-strip { display:grid; gap:0; margin:12px 0 4px; border:1px solid #D9F6FA;
                    border-radius:12px; background:#FFFFFF; overflow:hidden;
                    grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); }
        .cap-cell { padding:10px 14px; border-right:1px solid #E5E5E6; }
        .cap-cell:last-child { border-right:0; }
        .cap-cell-k { margin:0 0 3px; }
        .cap-cell-v { font-size:13px; font-weight:600; color:#1F2933; }
        .cap-evidence { background:#F5F3ED; border:1px solid #E5E5E6;
                    border-radius:12px; padding:4px 16px 12px; }
        .cap-evidence .cap-sig-table { background:#FFFFFF; }
        .cap-tier h3 { font-size:12px; text-transform:uppercase; letter-spacing:.05em;
                    color:#63666A; margin:16px 0 4px; }
        .cap-note { font-size:11.5px; color:#7D7F81; margin:8px 0 0; }
        #capacity-tier2, #capacity-tier3 { background:#F0EEE7; border:1px solid #E5E5E6;
                    border-radius:12px; padding:2px 16px 10px; margin:10px 0; }
        /* §6: one <h2> in the merged tab, so these section headings are h3. */
        #capacity-tier2 h3, #capacity-tier3 h3 { font-size:11px; font-weight:700;
                    text-transform:uppercase; letter-spacing:.08em; color:#63666A; }
        @media (max-width:900px) {
          .cap-decision-grid { grid-template-columns:1fr; }
          .cap-gap { border-right:0; border-bottom:1px solid #E5E5E6;
                     padding-right:0; padding-bottom:14px; }
        }
"""

#: The module's whole stylesheet: the rules that were already governed, plus
#: the CAP-UX-1 zone rules.
CAPACITY_CSS = _CAPACITY_BASE_CSS + CAPACITY_ZONE_CSS


def _bar(obs: dict, peak: float, fill_class: str) -> str:
    """A governed measure drawn in proportion to the largest one beside it.

    The bar is DECORATION: it is `aria-hidden`, it carries no number, and the
    governed canonical string always sits next to it. The width is a visual
    proportion of two values the producer already computed -- no ratio is
    published, stored or compared, and nothing downstream reads it. It is
    bounded by the governed CSS-percentage helper so a presentation magnitude
    can never reintroduce unrestricted binary precision into the artifact.
    """
    value = obs.get("value")
    share = 0.0
    if peak and value is not None and value > 0:
        share = min(value / peak, 1.0) * 100.0
    return (f'<span class="cap-bar-track" aria-hidden="true">'
            f'<i class="cap-bar-fill {fill_class}" '
            f'style="width:{cn.css_percent(share)}%"></i></span>')


def _compare_block(lane: dict | None, scope: str) -> str:
    """Modelled demand against effective capacity, for one governed lane.

    Both sides are the lane's own observations in the SAME unit -- required
    capacity is the modelled demand expressed in coders, which is why it can
    sit beside effective capacity at all. Charts are never placed beside
    coders here; the demand bridge, which is in charts, stays in Tier 2.
    """
    if not lane:
        return ""
    required = lane.get("required") or {}
    capacity = lane.get("capacity") or {}
    if not (required.get("canonical") and capacity.get("canonical")):
        return ""
    peak = max(required.get("value") or 0.0, capacity.get("value") or 0.0)
    residual = lane.get("residual") or {}
    return f"""
            <div class="cap-compare">
              <span class="cap-compare-h">Modelled demand versus effective
                capacity — {_esc(scope)}</span>
              <div class="cap-bar-row">
                <span class="cap-bar-k">Required capacity</span>
                {_bar(required, peak, "cap-bar-req")}
                <span class="cap-bar-v">{_obs_cell(required)}</span>
              </div>
              <div class="cap-bar-row">
                <span class="cap-bar-k">Effective capacity</span>
                {_bar(capacity, peak, "cap-bar-cap")}
                <span class="cap-bar-v">{_obs_cell(capacity)}</span>
              </div>
              <p class="cap-compare-note">Residual for this lane:
                {_obs_cell(residual)}. The bars show the two governed measures
                in proportion; every number is the governed value, unrounded.</p>
            </div>"""


# --------------------------------------------------------------------------
# Tier 1 — executive glance
# --------------------------------------------------------------------------
def render_tier1(projection: dict, lever_text: str = "",
                 build_date: str = "") -> str:
    """CAP-UX-2 §4.1 + §4.3 — the executive decision card, then the evidence.

    Zone 1 is one decision card: the executive state, the crowned capacity
    gap, the demand-versus-capacity comparison for the lane the ranking put
    on top, the arithmetic levers for that lane, and the bottom line quoted
    verbatim. Zone 2 recesses the supporting evidence.

    Nothing is composed here. Every sentence, number, unit and state word
    below is the string the producer or the translation layer supplied; the
    only transforms are HTML escaping, underscore-to-space on machine tokens,
    and a bar width.

    `lever_text` is `capacity_needed._levers()` output for the top-ranked
    lane, passed in rather than recomputed (§1.3, §4.1.2). It is a pure
    arithmetic restatement of the same gap on the CURRENT-PACE basis -- not a
    recommendation, and neither option is approved or preferred (D-19).

    CAP-UX-2 removals, all of them presentational: the required-action chip,
    the owner chip, the binding-constraint chip (D-UX2-b), the
    EVIDENCE/READINESS/OWNER token cells (D-UX2-d -- the executive state chip
    is their sole surviving carrier), the "approved volume goal: Available"
    fragment and its evidence row (Stage 1 gate §4: noise now that the state
    is always Available), and the Required action / Owner / Binding constraint
    columns from the ranked table (§4.3).

    U-A2 supersedes the note that stood here. The FRESHNESS cell used to
    render `ct.freshness_sentence(asOf)` as "Data as of 2026-08-24 (final)."
    That was the BUILD date, labelled *final*, sitting inches from the same
    tab's "trailing 20 business days through 2026-08-20" and a footer reading
    "Generated 2026-08-24 09:48 · Data through 2026-08-20" -- three date
    semantics at equal visual weight, with the one a leader reads first being
    the one that describes the machine rather than the data.

    The old note argued the cell had to stay BECAUSE the two measures differ.
    That is exactly backwards: a difference a reader cannot see is not a
    disclosure. The strip now carries BOTH, each labelled for what it is, in
    the footer's vocabulary -- "Data through" for the source horizon,
    "Generated" for the build. Same two facts, no longer interchangeable at a
    glance.

    `projection["asOf"]` is rendered as supplied. Whether it carries the real
    feed maximum or a reconstruction is the producer's contract (N-A4), not
    this renderer's -- this layer's job is to stop MISLABELLING it.
    """
    signals = [cs.signal_from_dict(d) for d in (projection.get("signals") or [])]
    state = executive_state(signals)
    ranked = cs.rank_signals(signals)[:5]          # ceiling of five (§7)
    color = STATE_COLOR[state]
    label = STATE_LABEL[state]
    top = ranked[0] if ranked else None

    rows = ""
    for sig in ranked:
        rows += (
            "<tr>"
            f"<td>{_esc(ct.signal_sentence(sig))}</td>"
            f"<td>{_esc(sig.scope)}</td>"
            "</tr>")

    cov = projection.get("coverage") or {}
    coverage_text = ct.coverage_sentence(cov.get("included") or [],
                                         cov.get("excluded") or [])
    # U-A2. Two dates, two labels, the footer's vocabulary. `asOf` absent
    # renders the governed refusal rather than a blank or a guess.
    # U-A2. Both phrases come from the translation layer, like every other
    # sentence on this tab -- the renderer composes nothing (UX.3c). It only
    # decides that there are now TWO cells where there was one.
    source_text = ct.source_horizon_phrase(projection.get("asOf"), build_date)
    # Absent a build stamp the cell is OMITTED rather than rendered empty: an
    # unlabelled blank beside a date invites the reader to pair them.
    build_cell = (
        f'<div class="cap-cell"><span class="cap-cell-k">Build</span>'
        f'<span class="cap-cell-v" id="cap-build">'
        f'{_esc(ct.build_stamp_phrase(build_date))}</span></div>'
        if build_date else "")
    agg = projection.get("aggregateResidual") or {}

    # The lane the ranking already chose. This is a LOOKUP by the scope the
    # top-ranked signal carries -- the renderer picks nothing.
    lanes = {l.get("lane"): l for l in (projection.get("lanes") or [])}
    compare = _compare_block(lanes.get(top.scope) if top else None,
                             top.scope if top else "")

    # §4.1.2. Reused verbatim from `capacity_needed._levers()`; the renderer
    # computes no part of it. Absent (no lane match, or a lane with no lever)
    # it renders nothing rather than a placeholder.
    levers_block = (
        f'<p class="cap-levers" id="cap-levers">'
        f'<strong>{_esc(top.scope) if top else ""}</strong> — '
        f'{_esc(lever_text)}</p>' if lever_text else "")

    return f"""
        <section class="cap-tier" id="capacity-tier1" aria-labelledby="cap-t1-h">
          <h2 id="cap-t1-h">Capacity</h2>
          <p class="cap-zone">Executive decision
            <span class="cap-zone-note">One governed state · one capacity
              gap</span></p>
          <div class="cap-decision" style="border-left-color:{color};">
            <div class="cap-decision-grid">
              <div class="cap-gap">
                <span class="cap-sig-state" style="color:{color};"
                      id="cap-exec-state"
                      data-exec-state="{_esc(state)}">{_esc(label)}</span>
                <span class="cap-gap-k">Aggregate capacity residual</span>
                <p class="cap-gap-v">{_obs_cell(agg)}</p>
                <p class="cap-gap-note">Horizon
                  {_esc(projection.get('horizonWorkingDays'))} working days</p>
              </div>
              {compare}
            </div>
            <div class="cap-action">
              <div>
                <span class="cap-chip">Scope: {_esc(top.scope) if top else 'none'}</span>
              </div>
              {levers_block}
              <div class="cap-bottom-line" style="border-left-color:{color};"
                   id="cap-bottom-line">
                <strong>Bottom line.</strong> {_esc(ct.bottom_line(signals))}
              </div>
            </div>
          </div>
          <div class="cap-strip">
            <div class="cap-cell"><span class="cap-cell-k">Source data</span>
              <span class="cap-cell-v" id="cap-freshness">{_esc(source_text)}</span></div>
            {build_cell}
          </div>
          <p class="cap-zone">Supporting evidence
            <span class="cap-zone-note">Governed per-lane values · never
              summed into a new total</span></p>
          <div class="cap-evidence">
            <h3>Key capacity position</h3>
            <table class="cap-sig-table" id="cap-key-position">
              <caption class="sr-only">Aggregate capacity position</caption>
              <tbody>
                <tr><th scope="row">Aggregate capacity residual</th>
                    <td>{_obs_cell(agg)}</td></tr>
                <tr><th scope="row">Horizon</th>
                    <td>{_esc(projection.get('horizonWorkingDays'))} working days</td></tr>
              </tbody>
            </table>
            <h3>Ranked capacity signals</h3>
            <table class="cap-sig-table" id="cap-ranked-signals">
              <caption class="sr-only">Up to five ranked capacity signals</caption>
              <thead><tr>
                <th scope="col">Signal</th><th scope="col">Scope</th>
              </tr></thead>
              <tbody>{rows}</tbody>
            </table>
            <h3>Coverage</h3>
            <p class="cap-note" id="cap-coverage">{_esc(coverage_text)}</p>
          </div>
        </section>"""


# --------------------------------------------------------------------------
# Tier 2 — explanation
# --------------------------------------------------------------------------
def render_tier2(projection: dict) -> str:
    signals = [cs.signal_from_dict(d) for d in (projection.get("signals") or [])]
    lane_rows = ""
    for lane in projection.get("lanes") or []:
        lane_rows += (
            "<tr>"
            f"<th scope=\"row\">{_esc(lane.get('lane'))}</th>"
            f"<td>{_obs_cell(lane.get('demand') or {}, governed=True)}</td>"
            f"<td>{_obs_cell(lane.get('capacity') or {}, governed=True)}</td>"
            f"<td>{_obs_cell(lane.get('required') or {}, governed=True)}</td>"
            f"<td>{_obs_cell(lane.get('residual') or {}, governed=True)}</td>"
            "</tr>")

    bridge = projection.get("demandBridge") or {}
    constrained = projection.get("structurallyConstrained") or []
    seg_text = (f"Constrained segments: {', '.join(constrained)}."
                if constrained else
                ("No segment is constrained on the available data."
                 if (projection.get("coverage") or {}).get("segmentationAvailable")
                 else "No segment-level capacity conclusion is available for "
                      "this scope."))

    return f"""
        <section class="cap-tier" id="capacity-tier2" aria-labelledby="cap-t2-h">
          <h3 id="cap-t2-h">Governed lane values</h3>
          <details id="cap-tier2-detail">
            <summary>Demand, capacity and residual by lane</summary>
            <table class="cap-sig-table" id="cap-lane-table">
              <caption class="sr-only">Demand, capacity, requirement and
                residual for each capacity lane</caption>
              <thead><tr>
                <th scope="col">Lane</th>
                <th scope="col">Remaining demand</th>
                <th scope="col">Effective capacity</th>
                <th scope="col">Required capacity</th>
                <th scope="col">Residual</th>
              </tr></thead>
              <tbody>{lane_rows}</tbody>
            </table>
            <h4>Demand bridge</h4>
            <p id="cap-demand-bridge">Opening remaining committed volume:
              {_obs_cell(bridge.get('opening') or {}, governed=True)}.
              No governed scope, scenario or exclusion adjustment is currently
              in force, so the ending position equals the opening position.</p>
            <h4>Segment balance</h4>
            <p id="cap-segments">{_esc(seg_text)}</p>
            <h4>What would allow a verdict</h4>
            <p id="cap-what-changes">A governed materiality threshold would
              allow these residuals to be classified rather than only
              reported.</p>
          </details>
        </section>"""


# --------------------------------------------------------------------------
# Tier 3 — governed audit
# --------------------------------------------------------------------------
def render_tier3(projection: dict, audit: dict | None = None) -> str:
    audit = audit or {}
    sig_rows = ""
    # Deterministic ORDER, independent of rank. Tier 1 ranks by consequence
    # because an executive needs the worst thing first; the audit tier sorts
    # by scope so the same lane is always on the same row. Rank-ordering here
    # made the row sequence move whenever a lane's class changed with feed
    # age, which is churn in a governed artifact for no audit benefit.
    for sig in sorted(projection.get("signals") or [],
                      key=lambda s: (s.get("scope") or "",
                                     s.get("signalClass") or "")):
        prov = sig.get("provenance") or {}
        # §4.6: Signal class, Readiness and Source columns are removed from the
        # PAGE. Every one of them is still produced, still captured, and still
        # in the JSON payload and the governed artifacts -- `signalClass` in
        # particular is what carries CN.7's banned word `shortfall`, which is a
        # correct machine token and a wrong executive one.
        sig_rows += (
            "<tr>"
            f"<td>{_esc(sig.get('scope'))}</td>"
            f"<td>{_esc(sig.get('observation', {}).get('state'))}</td>"
            # Formatted with its canonical twin, like every other displayed
            # numeric on this tab (§5). The audit tier needs the exact produced
            # value PRESENT and diffable, which `data-canonical` gives it; it
            # never needed it printed as `-138.316921` at a reader.
            f"<td>{num_span(sig['varianceCanonical']) if sig.get('varianceCanonical') else _esc(sig.get('varianceCanonical'))}</td>"
            f"<td>{_esc(sig.get('evidence', {}).get('strength'))}</td>"
            f"<td>{_esc(prov.get('method'))}</td>"
            "</tr>")

    return f"""
        <section class="cap-tier" id="capacity-tier3" aria-labelledby="cap-t3-h">
          <h3 id="cap-t3-h">Governed audit</h3>
          <details id="cap-tier3-detail">
            <summary>Full signal provenance</summary>
            <table class="cap-sig-table" id="cap-audit-signals">
              <caption class="sr-only">Every produced capacity signal with its
                state, evidence and provenance</caption>
              <thead><tr>
                <th scope="col">Scope</th>
                <th scope="col">Value state</th><th scope="col">Variance</th>
                <th scope="col">Evidence</th><th scope="col">Method</th>
              </tr></thead>
              <tbody>{sig_rows}</tbody>
            </table>
          </details>
        </section>"""


def render_capacity_sections(projection: dict | None,
                             audit: dict | None = None,
                             lever_text: str = "",
                             build_date: str = "") -> tuple[str, str]:
    """CAP-UX-2 §4 — the governed sections, for the merged Capacity tab.

    Returns `(lead, trail)`. `lead` is the executive decision card plus the
    supporting evidence (§4.1, §4.3); `trail` is the governed lane values and
    the governed audit (§4.4's canonical half, §4.6). The caller renders the
    operational lane tables BETWEEN them, which is what produces §4's page
    order: decision, evidence, lanes, audit.

    Returns two empty strings when no projection exists -- the same
    conditional pattern the tab already had, never an empty shell.

    D-UX2-a: this module no longer emits a tab wrapper. There is one Capacity
    tab and `capacity_needed` owns its body.
    """
    if not projection:
        return "", ""
    return (f'{render_tier1(projection, lever_text, build_date)}',
            f'{render_tier2(projection)}{render_tier3(projection, audit)}')


# ==========================================================================
# CAP-WP2 Stages 5-6 — the calendar-year surfaces
# ==========================================================================
# THE SAME RULES AS EVERY OTHER SECTION ON THIS TAB. Nothing is composed here:
# every sentence, direction word, question and reason below is the string the
# calendar-year producer supplied, and every number goes through `num_span` so
# the §5 governed-numeric guarantee stays a property of the document rather
# than of a list of call sites. The only transforms are HTML escaping and a
# canonical serialization of an already-computed float.
CALENDAR_YEAR_CSS = """
        .cap-cy-card { border:1px solid #E5E5E6; border-radius:8px;
                       padding:14px 16px; margin:14px 0;
                       background:var(--card, #fff); }
        .cap-cy-card h4 { margin:0 0 4px 0; font-size:15px; }
        .cap-cy-question { color:#4B4D4F; font-size:12px; font-style:italic;
                           margin:0 0 10px 0; }
        .cap-cy-headline { font-size:20px; font-weight:700; margin:6px 0; }
        .cap-cy-basis { color:#4B4D4F; font-size:12px; margin:4px 0 10px 0; }
        .cap-cy-note { color:#4B4D4F; font-size:12px; margin:8px 0 0 0;
                       border-left:3px solid #E5E5E6; padding-left:10px; }
        .cap-cy-refusal { border-left:3px solid #FF612B; padding-left:10px;
                          margin:10px 0 0 0; font-size:12px; color:#4B4D4F; }
        .cap-cy-absent { color:#7D7F81; font-style:italic; }
"""


def _cy_num(value, semantic=cn.FRACTIONAL_COUNT) -> str:
    """A calendar-year figure, or the governed absence. Never a bare zero."""
    if value is None:
        return '<span class="cap-cy-absent">Cannot Evaluate</span>'
    return num_span(cn.serialize(float(value), semantic))


def display_rate(canonical: str) -> str:
    """The executive rendering of a governed RATE.

    Two decimals, half-even, locale-independent — the same three properties as
    `display_number`, at the precision a rate is measured to. A CPH is not a
    count: `display_number` would render 3.63 as 4, which is a different
    number wearing a display convention.
    """
    value = Decimal(canonical).quantize(Decimal("0.01"),
                                        rounding=ROUND_HALF_EVEN)
    return f"{'−' if value < 0 else ''}{abs(value):,.2f}"


def _cy_rate(value) -> str:
    """A rate, at the precision it was measured. `display_number` is whole
    units by design (a coder count has no decimals); a 3.63 CPH rounded to 4
    would be a different number wearing a display convention."""
    if value is None:
        return '<span class="cap-cy-absent">Cannot Evaluate</span>'
    canonical = cn.serialize(float(value), cn.RATE)
    # `data-semantic` is ADDITIVE and declares which formatter governs this
    # cell. The class and `data-canonical` are unchanged, so the cell stays
    # inside NC.8a/NC.8c's regexes and stays checked — it is checked against
    # the RATE formatter instead of the whole-unit one. Exempting it with a
    # second class would have swapped a visible defect for an invisible one.
    return (f'<span class="cap-num" data-canonical="{_esc(canonical)}" '
            f'data-semantic="{cn.RATE}">'
            f'{_esc(display_rate(canonical))}</span>')


def _cy_pct(value) -> str:
    if value is None:
        return '<span class="cap-cy-absent">Cannot Evaluate</span>'
    return f'{_esc(f"{value:.1%}")}'


def render_calendar_year_reconciliation(recon: dict | None) -> str:
    """§7.5 — the goal-versus-commitment reconciliation card.

    Refuses to render on the producer's own verdict rather than on a test
    performed here: §7.6's gate ("the card may not render while
    `commitment_allocation_reconciliation.csv` reports Status != PASS") is
    decided in the payload, and this function reads that decision. A renderer
    that re-evaluated the condition could disagree with the payload about
    whether it was met.

    BOTH bases render. Neither is picked for the reader, and each carries the
    question it answers, because the two numbers have the same name and
    different meanings (V5 / §7.1).
    """
    if not recon:
        return ""
    if not recon.get("renderable"):
        blockers = "".join(f"<li>{_esc(b)}</li>"
                           for b in recon.get("renderBlockers") or [])
        return (
            '<section class="cap-cy-card" aria-labelledby="cap-cy-recon-h">'
            '<h4 id="cap-cy-recon-h">Goal against committed volume</h4>'
            '<p class="cap-cy-absent">Cannot Evaluate — this card does not '
            'render while its inputs are unreconciled.</p>'
            f'<ul class="cap-cy-note">{blockers}</ul>'
            '</section>')
    rows = []
    for key in ("codingOnly", "codingPlusInformedAudit"):
        b = recon["bases"][key]
        rows.append(
            f'<tr><th scope="row">{_esc(b["question"])}</th>'
            f'<td>{_cy_num(b["approvedGoal"])}</td>'
            f'<td>{_cy_num(b["commitmentBackedVolume"])}</td>'
            f'<td>{_cy_num(b["unbackedGap"])}</td>'
            f'<td>{_cy_pct(b["unbackedGapPct"])}</td>'
            f'<td>{_esc(b["gapDirectionPlain"])}</td></tr>')
    refusal = recon["unbackedGapAttribution"]
    attr = recon["attribution"]
    return (
        '<section class="cap-cy-card" aria-labelledby="cap-cy-recon-h">'
        '<h4 id="cap-cy-recon-h">Goal against committed volume</h4>'
        '<p class="cap-cy-question">Two bases, both published. Each answers a '
        'different question and they are expected to differ.</p>'
        '<table class="cap-sig-table">'
        '<caption class="sr-only">Approved calendar-year goal against '
        'commitment-backed volume, on both bases</caption>'
        '<thead><tr><th scope="col">Basis — the question it answers</th>'
        '<th scope="col">Approved goal</th>'
        '<th scope="col">Commitment-backed</th>'
        '<th scope="col">Unbacked gap</th><th scope="col">Share</th>'
        '<th scope="col">Direction</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
        f'<p class="cap-cy-note">{_esc(recon["bidirectionalNote"])}</p>'
        f'<p class="cap-cy-refusal"><strong>The unbacked gap is not '
        f'attributable to a source.</strong> {_esc(refusal["rule"])} '
        f'Reportable: {_esc(refusal["mayReport"])}. Not reportable: '
        f'{_esc(refusal["mayNotReport"])}. Changing that requires '
        f'{_esc(refusal["requiresApproval"])}, which does not exist.</p>'
        f'<p class="cap-cy-note">Actuals attribution: '
        f'{_cy_num(attr["unattributedCharts"])} charts '
        f'({_cy_pct(attr["unattributedShare"])}) are not attributed to any '
        f'commitment window, so every window\'s remaining volume — and every '
        f'capacity figure derived from it — is inflated by up to that amount. '
        f'{_cy_pct(attr["directlyMatchedShare"])} is directly matched and '
        f'{_cy_pct(attr["pooledAllocatedShare"])} is pooled.</p>'
        f'<p class="cap-cy-basis">Commitments prorated to '
        f'31 Dec {_esc(recon["prorationAssumption"])}.</p>'
        '</section>')


def render_calendar_year_outcome(outcome: dict | None) -> str:
    """§7.8 — the outcome card. Five-second scan, or Cannot Evaluate.

    Degradation is total by construction: the producer returns no number when
    any input fails, so there is no branch here that could render one with a
    caveat attached.
    """
    if not outcome:
        return ""
    p = outcome["projection"]
    resolved = p["state"] == "RESOLVED"
    head = ('<section class="cap-cy-card" aria-labelledby="cap-cy-out-h">'
            '<h4 id="cap-cy-out-h">Where CY2026 finishes</h4>'
            f'<p class="cap-cy-question">{_esc(outcome["question"])}</p>')
    if not resolved:
        reasons = "".join(f"<li>{_esc(r.replace('_', ' ').lower())}</li>"
                          for r in p["degradationReasons"])
        return (head +
                '<p class="cap-cy-absent">Cannot Evaluate — no projection is '
                'published while any of the following holds.</p>'
                f'<ul class="cap-cy-note">{reasons}</ul></section>')
    # The gap is published as a MAGNITUDE with the lane named. `gap` is
    # `available − needed`, so the governed value is negative for a shortage;
    # "Resource gap today: −1,596 coders" reads as a double negative and the
    # sign is doing work a word should do.
    prov = p.get("coderGapProvenance") or {}

    # Per-lane distribution. THREE states, never two: a stated gap, a gap we
    # decline to quantify, and nothing known. The middle one publishes its
    # known magnitude beside the words that refuse the verdict -- the same
    # magnitude-without-verdict pattern the capacity state labels already use.
    def _lane_bit(ln: dict) -> str:
        if ln.get("gap") is not None:
            return (f'{_esc(ln["lane"])} '
                    f'{_esc(f"{ln['gap']:+,.0f}")} ({_esc(ln["gapLabel"])})')
        if ln.get("gapPartial") is not None:
            # D-112: state-aware. A costed shortage is a lower bound; a costed
            # surplus is capacity over the costed portion only.
            _pp = ln["gapPartial"]
            _known = (f"at least {abs(_pp):,.0f} short on the costed portion"
                      if _pp < 0 else
                      f"{_pp:,.0f} spare over the costed portion only")
            return (f'{_esc(ln["lane"])} '
                    f'<span class="cap-cy-absent">not quantified</span> '
                    f'({_esc(_known)})')
        _why = ln.get("gapReason") or ""
        return (f'{_esc(ln["lane"])} '
                f'<span class="cap-cy-absent">Cannot Evaluate</span>'
                + (f' ({_esc(_why)})' if _why else ""))

    _lanes_text = " · ".join(_lane_bit(ln) for ln in prov.get("lanes") or [])
    _basis_line = (
        f'<p class="cap-cy-basis">The binding lane, not a portfolio total: '
        f'{_esc(prov.get("rule") or "")}. Per lane — {_lanes_text}.</p>')

    if p["coderGap"] is not None:
        gap_line = (
            f'<p class="cap-cy-headline">Resource gap today: '
            f'{_cy_num(p["coderGap"])} coders short on '
            f'{_esc(prov.get("bindingLane") or "the binding lane")}.</p>'
            + _basis_line)
    elif p.get("coderGapWithheld"):
        # D-105 §C.9. The line used to DISAPPEAR here, which is the failure
        # this branch exists to prevent: a reader who sees no gap line
        # concludes there is no gap, when the truth is that we declined to
        # state one. `gapCurrent` is deliberately NOT used to fill the space
        # -- substituting the execution scenario for the structural one is
        # the opposite of the ruling.
        _wl = prov.get("withheldLanes") or []
        _named = prov.get("withheldBindingLane") or "the affected lane"
        _wln = next((ln for ln in _wl if ln.get("source") == _named), None)
        # D-112: the lane's own state-aware sentence — "at least N short"
        # only for a costed shortage; a costed surplus is never called a
        # surplus. Read off the payload, never composed here.
        _known = ((" " + _esc(_wln["partialStatement"]))
                  if _wln and _wln.get("partialStatement") else "")
        gap_line = (
            f'<p class="cap-cy-headline">Resource gap today: '
            f'<span class="cap-cy-absent">not quantified</span> on '
            f'{_esc(_named)}.</p>'
            f'<p class="cap-cy-basis">A gap exists; this card declines to '
            f'size it. {_esc(prov.get("withheldReason") or "")}{_known}</p>'
            + _basis_line)
    else:
        gap_line = ''
    season = p["seasonality"]
    return (
        head + gap_line +
        f'<p class="cap-cy-headline">At the observed rate we finish CY2026 at '
        f'{_cy_num(p["projectedCharts"])} charts against a '
        f'{_cy_num(p["approvedGoal"])} goal.</p>'
        f'<p class="cap-cy-headline">{_esc(p["volumeAtRiskLabel"])}: '
        f'{_cy_num(p["volumeAtRisk"])} charts.</p>'
        f'<p class="cap-cy-basis">Basis: {_esc(p["basisLabel"])} — '
        f'{_cy_num(p["rate"]["ratePerWorkingDay"])} charts per working day '
        f'over {_esc(p["rate"]["observedWeekdayCount"])} observed weekdays '
        f'({_esc(p["rate"]["windowStart"])} to '
        f'{_esc(p["rate"]["windowEnd"])}), applied to '
        f'{_esc(p["workingDaysRemaining"])} remaining working days. '
        f'{_esc(p["rate"]["note"])}</p>'
        f'<p class="cap-cy-note">{_esc(outcome["twoCardNote"])} That card '
        f'answers: {_esc(outcome["reconciliationQuestion"])}</p>'
        f'<p class="cap-cy-note">{_esc(season["note"])} The heaviest WHOLE '
        f'month remaining is {_esc(season["peakMonthKey"])} at '
        f'{_cy_num(season["peakRequiredPerWorkingDay"])} charts per working '
        f'day, against the {_cy_num(p["rate"]["ratePerWorkingDay"])} '
        f'observed.</p>'
        # The current month is reported SEPARATELY and labelled. It is
        # excluded from the ranking because its denominator has nearly run
        # out, which is not the same fact as concentration — and excluding it
        # silently would be the other half of the same error.
        + (f'<p class="cap-cy-note">{_esc(season["currentMonthNote"])}</p>'
           if season.get("currentMonthNote") else '')
        + '</section>')


def render_context_strip(strip: dict | None) -> str:
    """§4.2 — the context strip. Reads the payload; derives nothing.

    A component whose value is not on the payload renders as ABSENT WITH ITS
    REASON. That is the point of the strip rather than an omission from it: a
    blank would read as "nothing to report", and what is actually true is
    "this is not computed anywhere, and here is what it would take".
    """
    if not strip:
        return ""
    items = []
    for c in strip["components"]:
        if c["valuesByPath"]:
            # The semantic comes from the PRODUCER. A rate renders with the
            # precision it was measured at; a count renders whole.
            sem = c.get("semanticsByPath") or {}
            vals = " · ".join(
                f'{_esc(path)} = ' + (
                    _cy_rate(v) if sem.get(path) == "RATE"
                    else _cy_num(v) if isinstance(v, (int, float))
                    and not isinstance(v, bool)
                    else '<span class="cap-cy-absent">present</span>')
                for path, v in c["valuesByPath"].items())
        else:
            vals = '<span class="cap-cy-absent">not on the payload</span>'
        questions = "".join(
            f'<li>{_esc(k)} — {_esc(v)}</li>'
            for k, v in (c.get("questions") or {}).items())
        items.append(
            f'<tr><th scope="row">{_esc(c["label"])}</th>'
            f'<td>{_esc(c["status"].replace("_", " ").lower())}</td>'
            f'<td>{vals}</td>'
            f'<td>{_esc(c["reason"])}'
            + (f'<ul class="cap-cy-note">{questions}</ul>' if questions else '')
            + '</td></tr>')
    return (
        '<section class="cap-cy-card" aria-labelledby="cap-cy-strip-h">'
        '<h4 id="cap-cy-strip-h">Context</h4>'
        f'<p class="cap-cy-question">{_esc(strip["rule"])}</p>'
        '<table class="cap-sig-table">'
        '<caption class="sr-only">Context strip components, their status and '
        'the payload paths they read</caption>'
        '<thead><tr><th scope="col">Component</th><th scope="col">Status</th>'
        '<th scope="col">Values read</th><th scope="col">Note</th></tr>'
        f'</thead><tbody>{"".join(items)}</tbody></table>'
        '</section>')


def render_downstream_lanes(down: dict | None) -> str:
    """§7.4 — both bases where both exist, observed alone where they do not."""
    if not down:
        return ""
    rows = []
    for stream in ("PercentQA", "NPI", "N&U"):
        lane = down["lanes"][stream]
        contracted = (f'{_esc(f"{lane["contractedRate"]:.1%}")}'
                      if lane["contractedRate"] is not None
                      else '<span class="cap-cy-absent">no contracted '
                           'counterpart</span>')
        # Where a CONTRACT exists, the observed rate beside it is scoped to
        # the same mature cohorts as the drift. Showing the blended 1.9%
        # beside a 10% contract is the misread itself — it says an 80%
        # compliance failure that is not happening. Where no contract exists
        # (NPI, N&U) there is nothing to mis-compare against, and the
        # portfolio conversion is the figure that sizes demand.
        if lane["observedStatus"] != "RESOLVED":
            observed = '<span class="cap-cy-absent">Cannot Evaluate</span>'
        elif lane["contractedRate"] is not None:
            observed = (
                f'{_cy_pct(lane["rateDriftObservedRatio"])}'
                f'<br><span class="cap-unit">on '
                f'{_esc(", ".join(lane["rateDriftCohortScope"]))}</span>'
                if lane.get("rateDriftObservedRatio") is not None
                else '<span class="cap-cy-absent">Cannot Evaluate</span>')
        else:
            observed = _cy_pct(lane["observedRatio"])
        # Drift renders ONLY on the cohorts mature enough to support it, and
        # names them. A blended cross-cohort drift is a numerator and a
        # denominator from different populations; published to a leader,
        # PercentQA's blend read as an 80% compliance failure that is not
        # happening.
        if lane["rateDrift"] is not None:
            drift = (f'{_esc(f"{lane["rateDrift"]:+.1%}")}'
                     f'<br><span class="cap-unit">on '
                     f'{_esc(", ".join(lane["rateDriftCohortScope"]))}'
                     f'</span>')
        elif lane.get("rateDriftReason"):
            drift = ('<span class="cap-cy-absent">Cannot Evaluate</span>')
        else:
            drift = '<span class="cap-cy-absent">—</span>'
        # DEMAND, sized on the mature cohorts or not published at all. It was
        # previously computed from the cross-cohort blend and never rendered,
        # so the figure existed on the payload with nobody able to see it was
        # wrong. Now it is shown with the cohorts it rests on.
        if lane.get("observedDemand") is not None:
            demand = (f'{_cy_num(lane["observedDemand"])}'
                      f'<br><span class="cap-unit">at '
                      f'{_cy_pct(lane["observedDemandRatio"])} on '
                      f'{_esc(", ".join(lane["observedDemandScope"]))}'
                      f'</span>')
        else:
            demand = '<span class="cap-cy-absent">Cannot Evaluate</span>'
        rows.append(
            f'<tr><th scope="row">{_esc(stream)}</th>'
            f'<td>{observed}</td><td>{contracted}</td><td>{drift}</td>'
            f'<td>{demand}</td>'
            f'<td>{_esc(lane["note"] or lane.get("observedDemandReason") or "")}'
            f'</td></tr>')
    return (
        '<section class="cap-cy-card" aria-labelledby="cap-cy-down-h">'
        '<h4 id="cap-cy-down-h">Downstream conversion — observed and '
        'contracted</h4>'
        '<p class="cap-cy-question">Rate against rate is the comparison that '
        'is like-for-like. The two demand figures sit on different bases and '
        'are not each other\'s alternative.</p>'
        '<table class="cap-sig-table">'
        '<caption class="sr-only">Downstream conversion ratios, observed '
        'against contracted, per stream</caption>'
        '<thead><tr><th scope="col">Stream</th><th scope="col">Observed</th>'
        '<th scope="col">Contracted</th><th scope="col">Drift</th>'
        '<th scope="col">Demand on prorated coding</th>'
        '<th scope="col">Note</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
        f'<p class="cap-cy-note">{_esc(down["observedRatioDisclosure"])}</p>'
        + _cohort_maturity_block(down)
        + '</section>')


def _cohort_maturity_block(down: dict) -> str:
    """Per-cohort conversion with maturity stated, for every stream.

    Published because the aggregate is the thing that misleads: PercentQA's
    mature 2025 cohort runs at 10.2% against a 10% contract while the 2026
    cohort reads 0.07% because downstream QA lags coding. One blended number
    hides both facts and asserts a third that is false.
    """
    rows = []
    for stream in ("PercentQA", "NPI", "N&U"):
        lane = down["lanes"].get(stream) or {}
        for c in lane.get("cohorts") or []:
            rows.append(
                f'<tr><th scope="row">{_esc(stream)}</th>'
                f'<td>{_esc(c["programBucket"])} {_esc(c["projectYear"])}</td>'
                f'<td>{_cy_num(c["numerator"])}</td>'
                f'<td>{_cy_num(c["denominator"])}</td>'
                f'<td>{_cy_pct(c["ratio"])}</td>'
                f'<td>{_esc(c["maturity"].replace("_", " ").lower())}</td>'
                f'<td>{_esc(c["driftMeaning"] or "")}</td></tr>')
    if not rows:
        return ''
    return (
        '<table class="cap-sig-table">'
        '<caption class="sr-only">Downstream conversion by cohort, with each '
        'cohort\'s maturity</caption>'
        '<thead><tr><th scope="col">Stream</th><th scope="col">Cohort</th>'
        '<th scope="col">Downstream</th><th scope="col">Coding</th>'
        '<th scope="col">Conversion</th><th scope="col">Maturity</th>'
        '<th scope="col">Note</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
        f'<p class="cap-cy-refusal">'
        f'{_esc(down["lanes"]["PercentQA"]["blendedDriftRefusal"])}</p>')


def render_informed_audit_lane(lane: dict | None) -> str:
    """Render measured audit remaining, its coder-need state, its own
    staffing proxy state and its capacity-gap state (D-112 / D-113)."""
    if not lane:
        return ""
    if lane.get("codersNeededState") == "RESOLVED" and lane.get("codersNeeded") is not None:
        need = f'{_cy_num(lane["codersNeeded"])} <span class="cap-cy-note">(at the approved goal rate)</span>'
    else:
        need = '<span class="cap-cy-absent">Cannot Evaluate</span>'
    if lane.get("availableCoders") is not None:
        avail = f'{_cy_num(lane["availableCoders"])} <span class="cap-cy-note">({_esc(lane.get("availabilityLabel") or "")})</span>'
    else:
        avail = '<span class="cap-cy-absent">Cannot Evaluate</span>'
    if lane.get("capacityGapState") == "RESOLVED" and lane.get("capacityGap") is not None:
        _g = lane["capacityGap"]
        gap = (f'{_cy_num(abs(_g))} coders {"short" if _g < 0 else "spare"} '
               f'<span class="cap-cy-note">(independent lane; never netted '
               f'against Coding)</span>')
    else:
        gap = '<span class="cap-cy-absent">Cannot Evaluate</span>'
    return (
        '<section class="cap-cy-card" aria-labelledby="cap-cy-ia-h">'
        '<h4 id="cap-cy-ia-h">Informed_Audit</h4>'
        f'<p>Committed volume: {_cy_num(lane["proratedCommitment"])} charts '
        f'across {_esc(lane["windows"])} window(s) '
        f'({_esc(", ".join(lane["clients"]))}).</p>'
        '<p>Remaining volume to code: '
        f'{_cy_num(lane["toCode"])}. '
        f'Coders needed: {need}.</p>'
        f'<p class="cap-cy-refusal">{_esc(lane["reason"])}</p>'
        f'<p>Active capacity: {avail}.</p>'
        + (f'<p class="cap-cy-refusal">{_esc(lane["availabilityReason"])}</p>'
           if lane.get("availabilityReason") else "")
        + f'<p>Capacity gap: {gap}.</p>'
        f'<p class="cap-cy-refusal">{_esc(lane.get("capacityGapReason") or "")}</p>'
        '<p class="cap-cy-note">This lane is excluded from every headline '
        'coding coder figure on this page and is never netted against the '
        'Coding lane; a resolved deficit stands as its own lane.</p>'
        '</section>')


def render_calendar_year_sections(cy_block: dict | None) -> str:
    """Every CAP-WP2 calendar-year surface, in reading order.

    Outcome first: it is the five-second scan. Then what the year is measured
    against, then the lanes, then the context that qualifies all three.
    """
    if not cy_block:
        return ""
    return (render_calendar_year_outcome(cy_block.get("outcome"))
            + render_informed_audit_lane(cy_block.get("informedAuditLane"))
            + render_calendar_year_reconciliation(
                cy_block.get("reconciliation"))
            + render_downstream_lanes(cy_block.get("downstream"))
            + render_context_strip(cy_block.get("contextStrip")))
