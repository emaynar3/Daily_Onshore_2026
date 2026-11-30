"""Quality Radar page renderer — the five bands of D-75 (IA scope §3).

**This module performs NO metric logic** — acceptance gate QR-AC-ENG-01. It
formats the semantic result object produced by
`quality_radar.build_target_model()` and nothing else. There is no target,
gap, floor, direction or ranking calculation anywhere in this file; if a
number appears on the page, it was computed in `quality_radar.py` and can be
reconciled to a governed artifact.

The module does not IMPORT `quality_radar`, and that is the gate rather than a
preference: a renderer that can reach the engine's constants can also reach
its functions. Everything it needs to state a refusal in the floor's own terms
— `belowPositionFloor`, `positionFloor`, `directionFloor` — travels ON the view
it is rendering.

Publication boundary: there is no attention chip, no severity, no owner and no
health verdict here. Not merely unused — ABSENT, so the page cannot express a
state no decision has authorized. What replaced them is the operating target
(D-75): a scope carrying a registry entry gets a verdict, and a scope carrying
none gets `no target` in words and never inherits one.

Accessibility (IA §3): colour NEVER acts alone. Every banded cell states its
own rate and gap as text, every unmet floor states the floor rather than
leaving a blank that would read as zero, and the provisional month is marked
in words as well as in shading.
"""
from __future__ import annotations

import re

QR_TAB_BUTTON = ('<button class="tab-btn" onclick="showTab(\'quality-radar\')"'
                 ' data-tab="quality-radar">Quality Radar</button>')

QR_CSS = """
.qr-bar { background:#F4F6F8; border-left:4px solid #005EB8; padding:10px 14px;
  margin:10px 0 16px; font-size:12.5px; color:#4B4D4F; }
.qr-bar b { color:#1F2933; }
/* ---- Phase 1 target model (D-75) ------------------------------------- */
.qr-band { margin:26px 0 6px; }
/* Section headings read as LABELS, not titles: the figures are the content,
   and a heavy heading competes with them for the first glance. */
.qr-band-h { margin:0 0 8px; font-size:11px; font-weight:600; color:#898781;
  text-transform:uppercase; letter-spacing:.09em; }
.qr-band-sub { font-size:12.5px; color:#52514E; margin:0 0 12px; }
.qr-tiles { display:grid; grid-template-columns:repeat(2,minmax(0,1fr));
  gap:14px; margin:10px 0 6px; }
.qr-tilegroup { border:1px solid rgba(11,11,11,.10); border-radius:8px;
  padding:14px 16px; background:#FFFFFF; }
.qr-tilegroup h4 { margin:0 0 2px; font-size:13px; font-weight:600;
  color:#1F2933; }
.qr-tile-sub { font-size:11.5px; color:#898781; margin-bottom:12px; }
.qr-flag { display:inline-block; font-size:10.5px; background:#F2F2F0;
  color:#4B4D4F; border:1px solid #D9D9D6; border-radius:3px; padding:1px 6px;
  vertical-align:2px; margin-left:6px; font-weight:600; }
.qr-tilerow { display:grid; grid-template-columns:1fr 1fr; gap:14px; }
.qr-tile { min-width:0; }
.qr-tile-label { display:block; font-size:11px; color:#52514E;
  margin-bottom:3px; }
.qr-tile-rate { display:block; font-size:27px; line-height:1.05;
  letter-spacing:-.02em; color:#1F2933; font-variant-numeric:tabular-nums; }
.qr-tile-meta { display:block; font-size:11.5px; color:#52514E; margin-top:4px;
  font-variant-numeric:tabular-nums; }
/* Banded gap, never a binary breach. Colour is REINFORCEMENT only: every
   banded cell also states its rate and its gap as text, so a monochrome or
   screen-reader reading loses nothing. `at or above` is deliberately BLUE and
   not green -- a green would read as a health verdict, which no decision
   authorizes, and the below-target ramp is single-hue and
   lightness-monotonic. */
/* Text colour flips ONCE, at the darkest step, and the flip point is chosen
   by contrast ratio rather than by eye: white on #CF6152 measures 3.87:1 and
   fails WCAG AA, while near-black on it measures 4.88:1; on #9E2B20 the two
   swap (2.54:1 dark, 7.44:1 white). Gate TGT.8f recomputes all four. */
.qr-b-at   { background:#E8F1FD; }
.qr-b-1    { background:#E5A09A; color:#111111; }
.qr-b-13   { background:#CF6152; color:#111111; }
.qr-b-3    { background:#9E2B20; color:#FFFFFF; }
.qr-cell-r { display:block; font-size:12.5px;
  font-variant-numeric:tabular-nums; }
.qr-cell-g { display:block; font-size:11px; color:#52514E;
  white-space:nowrap; font-variant-numeric:tabular-nums; }
.qr-b-at .qr-cell-g { color:#184F95; }
.qr-b-1 .qr-cell-g, .qr-b-13 .qr-cell-g { color:#111111; }
.qr-b-3 .qr-cell-g { color:#FFFFFF; }
.qr-vol { width:130px; }
.qr-vol i { display:block; height:7px; background:#2A78D6;
  border-radius:0 3px 3px 0; margin-bottom:2px; }
.qr-vol span { font-size:11px; color:#898781;
  font-variant-numeric:tabular-nums; }
.qr-sh { text-align:right; width:64px; color:#52514E; font-size:12px;
  font-variant-numeric:tabular-nums; }
/* Direction carries its ARROW and its signed number, and both directions take
   the SAME colour. The glyph states which way; nothing states whether that is
   good, because no rule authorizes that reading. */
.qr-dir { text-align:right; width:86px; white-space:nowrap; color:#1F2933;
  font-size:11.5px; font-variant-numeric:tabular-nums; }
.qr-dir-note { display:block; font-size:10.5px; color:#898781; }
.qr-gapbar { display:inline-block; height:8px; background:#CF6152;
  border-radius:0 3px 3px 0; vertical-align:middle; }
.qr-rtb { width:140px; }
.qr-legend { display:flex; flex-wrap:wrap; gap:14px; align-items:center;
  font-size:11px; color:#52514E; margin:9px 0 0; }
.qr-legend i { display:inline-block; width:13px; height:13px; border-radius:3px;
  vertical-align:-2px; margin-right:5px; border:1px solid rgba(11,11,11,.08); }
.qr-nofloor { color:#898781; font-style:italic; }
.qr-note { font-size:12px; color:#52514E; margin:8px 0 0; }
.qr-two { display:grid; grid-template-columns:1.15fr .85fr; gap:26px;
  align-items:start; }
.qr-chart-h { font-size:11px; color:#52514E; margin:0 0 4px; }
.qr-grid { stroke:#E1E0D9; stroke-width:1; }
.qr-ax { fill:#898781; font-size:10px; }
.qr-ln { fill:none; stroke:#2A78D6; stroke-width:2; stroke-linecap:round;
  stroke-linejoin:round; }
.qr-ln-p { stroke-dasharray:3 3; opacity:.55; }
.qr-pt { fill:#2A78D6; stroke:#FFFFFF; stroke-width:2; }
.qr-pt-prov { fill:#FFFFFF; stroke:#2A78D6; }
/* Completeness draws its OWN line in a second hue. The two hues identify two
   separate metrics and nothing else: neither is the gap ramp's red nor a
   green, so no line reads as the better or worse of the pair. The
   provisional point keeps the hollow-on-dashed marking in the line's own
   hue. */
.qr-ln-c { stroke:#7B5EA7; }
.qr-pt-c { fill:#7B5EA7; }
.qr-pt-c.qr-pt-prov { fill:#FFFFFF; stroke:#7B5EA7; }
.qr-lg-a { background:#2A78D6; }
.qr-lg-c { background:#7B5EA7; }
/* Observations are CARDS, so three ranked facts read as three facts rather
   than as a list the eye runs down. The accent is the dashboard's own keyline
   blue and is identical on every card: an accent that varied with the sign
   would be a verdict. */
.qr-insgrid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr));
  gap:14px; margin-top:4px; }
.qr-ins { border:1px solid rgba(11,11,11,.10); border-left:3px solid #005EB8;
  border-radius:6px; padding:11px 13px; }
.qr-ins h4 { margin:0 0 5px; font-size:12.5px; line-height:1.3; color:#1F2933;
  font-weight:600; }
.qr-ins p { margin:0; font-size:12px; color:#52514E; line-height:1.45; }
.qr-confirm { display:block; margin-top:7px; color:#898781; font-size:11.5px; }
.qr-audit { margin:22px 0 6px; font-size:12px; }
.qr-audit summary { cursor:pointer; font-weight:600; color:#1F2933; }
.qr-audit summary:focus { outline:2px solid #005EB8; outline-offset:2px; }
.qr-audit-body { margin-top:8px; color:#52514E; }
.qr-audit-body code { font-size:11.5px; }
/* ONE neutral style for every signed difference, in BOTH directions. There is
   deliberately no positive or negative variant to reach for: a
   favourable/adverse reading must arrive already decided on the governed
   model, never be re-derived here from the sign. */
.qr-gap { color:inherit; font-weight:600; white-space:nowrap;
  font-variant-numeric:tabular-nums; }
.qr-table { width:100%; border-collapse:collapse; font-size:12.5px;
  margin:6px 0 4px; font-variant-numeric:tabular-nums; }
.qr-table th { text-align:left; padding:5px 8px; border-bottom:1px solid #C3C2B7;
  font-size:10.5px; text-transform:uppercase; letter-spacing:.05em;
  color:#898781; font-weight:600; }
.qr-table td { padding:5px 8px; border-top:1px solid #E1E0D9;
  vertical-align:middle; }
.qr-table thead tr:first-child th { border-top:0; }
.qr-num { text-align:right; white-space:nowrap; }
.qr-table td:first-child { white-space:nowrap; }
.qr-absent { color:#898781; font-style:italic; white-space:nowrap; }
@media (max-width:900px) { .qr-tiles { grid-template-columns:1fr; }
  .qr-two { grid-template-columns:1fr; }
  .qr-insgrid { grid-template-columns:1fr; } }
@media print { .qr-audit[open] { break-inside:avoid; } }
"""


def _esc(text) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _pct(value, places: int = 2) -> str:
    return "—" if value is None else f"{value * 100:.{places}f}%"


def _pp_delta(pp_value, places: int = 2) -> str:
    """A difference ALREADY EXPRESSED IN PERCENTAGE POINTS, rendered NEUTRALLY.

    The model carries `deltaPP` in percentage points, so this must not
    multiply by 100 again. The unit is written out because a bare signed
    number beside a percentage reads as a percent change, which this is not:
    93.84% against 93.88% is -0.04 pp, not -0.04%.

    This function performs no classification. An earlier version coloured a
    positive difference green and a negative one red, which is a
    favourable/adverse verdict the renderer has no authority to make: the
    comparator is Season to Date, a descriptive historical measure computed
    from these same reviews, so the sign establishes nothing about good or bad
    performance — in any season roughly half the periods must fall below the
    season average. Both directions use the single neutral `.qr-gap` style;
    only the signed number differs. Any future favourable/adverse
    classification must arrive already decided on the governed semantic model,
    under an authorized decision — never be re-derived here from the sign.

    Very small non-zero differences are rendered truthfully. At two decimals a
    0.0017 pp difference reads `+0.00 pp`, which an executive would reasonably
    take as "exactly equal". It is not, so a value that rounds to zero without
    being zero renders as `<+0.01 pp` / `<−0.01 pp`. That is DISPLAY ROUNDING,
    not an authorized materiality tolerance.
    """
    if pp_value is None:
        return "—"
    smallest = 10 ** -places
    if pp_value == 0:
        # Exactly equal. No sign, because there is no direction.
        body = f"{0:.{places}f} pp"
    elif abs(pp_value) < smallest:
        sign = "+" if pp_value > 0 else "−"
        body = f"&lt;{sign}{smallest:.{places}f} pp"
    else:
        # U+2212 MINUS, matching the small-value branch, so the two forms are
        # typographically consistent rather than mixing hyphen and minus.
        body = f"{pp_value:+.{places}f} pp".replace("-", "−")
    return f'<span class="qr-gap">{body}</span>'


def _plain_pp(pp_value, places: int = 2) -> str:
    """The signed percentage-point value as TEXT, with no wrapper.

    `_pp_delta` returns a styled span; a table cell that carries its own
    styling needs the number alone. Both go through the same formatting rules,
    so a value can never read differently in the two places.
    """
    rendered = _pp_delta(pp_value, places)
    return re.sub(r"<[^>]+>", "", rendered)


def _n(value) -> str:
    return "—" if value is None else f"{value:,}"


_BAND_CLASS = {
    "at_or_above": "qr-b-at", "within_1pp": "qr-b-1",
    "gap_1_to_3pp": "qr-b-13", "gap_over_3pp": "qr-b-3",
}


def _heat_cell(view: dict) -> str:
    """One band-2 matrix cell: rate over gap, shaded by the size of the gap.

    Colour is never the sole encoding, and a scope under the position floor
    states the floor rather than rendering a blank that would read as zero.
    """
    if view["belowPositionFloor"]:
        return (f'<td class="qr-nofloor">no rate — under '
                f'{view["positionFloor"]} units</td>')
    if not view["hasTarget"]:
        return (f'<td>{_pct(view["rate"])}'
                f'<span class="qr-cell-g qr-nofloor">no target</span></td>')
    cls = _BAND_CLASS.get(view["band"], "")
    title = (f'{_pct(view["rate"])} · {_plain_pp(view["gapPp"])} vs '
             f'{_pct(view["target"], 0)} target · '
             f'{_n(view["unitsShort"])} units short')
    return (f'<td class="{cls}" title="{_esc(title)}">'
            f'<span class="qr-cell-r">{_pct(view["rate"])}</span>'
            f'<span class="qr-cell-g">{_plain_pp(view["gapPp"])}</span></td>')


def _short_cell(view: dict) -> str:
    """Units short, the ranking key, stated per metric beside its own rate."""
    if view["belowPositionFloor"] or not view["hasTarget"]:
        return '<td class="qr-sh qr-nofloor">—</td>'
    return f'<td class="qr-sh">{_n(view["unitsShort"])}</td>'


def _volume_cell(entry: dict) -> str:
    """Reviewed units, as a bar AND as the number it represents.

    The bar carries no text of its own and its length arrives already decided
    on the model, so the renderer never picks the scale.
    """
    share = entry["volumeShareOfMax"] or 0.0
    return (f'<td class="qr-vol">'
            f'<i style="width:{share * 100:.1f}%"></i>'
            f'<span>{_n(entry["denominator"])}</span></td>')


def _direction_cell(view: dict) -> str:
    """Movement, or an explicit `n/N mo` marker. Never blank.

    BOTH directions take the same colour. The arrow states which way and the
    signed number states how far; nothing states whether that is good, because
    no authorized rule says so.
    """
    if view["direction"] is None:
        return (f'<td class="qr-dir qr-nofloor">—'
                f'<span class="qr-dir-note">{view["eligibleMonthCount"]}/'
                f'{view["directionFloor"]} mo</span></td>')
    arrow = "&#9650;" if view["direction"] > 0 else (
        "&#9660;" if view["direction"] < 0 else "&#9644;")
    return (f'<td class="qr-dir">{arrow} {_plain_pp(view["direction"])}'
            f'<span class="qr-dir-note">PY{_esc(view["cohort"])}</span></td>')


def _band1(band1: list, vendor_note: str, comparator: str) -> str:
    groups = []
    for entry in band1:
        tiles = []
        for metric in ("Accuracy", "Completeness"):
            view = entry["metrics"][metric]
            # `meta` is MARKUP, because `_pp_delta` returns a styled span. It
            # must never be escaped: doing so printed the span's own tags to
            # the reader as literal text. Text destined for `meta` is escaped
            # where it is composed, not at the end.
            if view["belowPositionFloor"]:
                meta = _esc(f'no rate — under {view["positionFloor"]} units')
                rate = "—"
            else:
                rate = _pct(view["rate"])
                meta = (f'{_pp_delta(view["gapPp"])} vs target · '
                        f'{_n(view["unitsShort"])} units short'
                        if view["hasTarget"] else _esc("no target set"))
            tiles.append(
                f'<div class="qr-tile"><span class="qr-tile-label">'
                f'{_esc(metric)}</span><span class="qr-tile-rate">{rate}</span>'
                f'<span class="qr-tile-meta">{meta}</span></div>')
        flag = (f'<span class="qr-flag">{_esc(entry["flag"])}</span>'
                if entry["flag"] else "")
        share = (f' · {entry["volumeShare"] * 100:.1f}% of measured volume'
                 if entry["volumeShare"] is not None else "")
        groups.append(
            f'<div class="qr-tilegroup"><h4>{_esc(entry["display"])}{flag}</h4>'
            f'<div class="qr-tile-sub">{_n(entry["denominator"])} reviewed '
            f'units{_esc(share)}</div>'
            f'<div class="qr-tilerow">{"".join(tiles)}</div></div>')
    return (
        f'<section class="qr-band"><h3 class="qr-band-h">1 · Against target'
        f'</h3><p class="qr-band-sub">{_esc(comparator)} against the operating '
        f'target. {_esc(vendor_note)}</p>'
        f'<div class="qr-tiles">{"".join(groups)}</div>'
        f'<p class="qr-note">These populations are measured separately and are '
        f'never combined into a single rate — a blended figure would describe '
        f'neither.</p></section>')


#: The colour key for band 2. Drawn from the same table the cells are shaded
#: from, so a legend can never drift from what it explains.
_BAND_LEGEND = (("qr-b-at", "at or above"), ("qr-b-1", "within 1 pp"),
                ("qr-b-13", "1–3 pp below"), ("qr-b-3", "more than 3 pp below"))


def _legend_lead(target_label: str) -> str:
    """Band-2 legend lead-in. Names the shared operating rate when there is
    one; otherwise says the targets differ rather than naming a null."""
    if target_label:
        return f'Gap to the {_esc(target_label)} target:'
    return "Gap to each population's operating target:"


def _band2(band2: list, target_label: str) -> str:
    """`target_label` is the single operating rate every population in this
    band is measured against, already formatted — or an EMPTY STRING when the
    populations do not share one rate.

    UX defect (c): the caller used to hand this an em-dash produced by
    `_pct(None, 0)`, which rendered the sentence "Gap to the — target:". A
    null must never be interpolated into prose; where no single rate exists
    the sentence is rewritten to say so instead of naming a rate that is not
    there. No threshold, band or computed value changes.
    """
    rows = []
    for entry in band2:
        acc, comp = entry["metrics"]["Accuracy"], entry["metrics"]["Completeness"]
        rows.append(
            f'<tr><td>{_esc(entry["group"])}</td>'
            f'<td class="qr-absent">{_esc(entry["segment"])}</td>'
            f'<td class="qr-absent">{_esc(entry["methodDisplay"])}</td>'
            f'{_volume_cell(entry)}'
            f'{_heat_cell(acc)}{_short_cell(acc)}{_direction_cell(acc)}'
            f'{_heat_cell(comp)}{_short_cell(comp)}{_direction_cell(comp)}'
            f'</tr>')
    legend = "".join(
        f'<span><i class="{cls}"></i>{_esc(label)}</span>'
        for cls, label in _BAND_LEGEND)
    return (
        f'<section class="qr-band"><h3 class="qr-band-h">2 · Where the gap is '
        f'— client groups by units short of target</h3>'
        f'<p class="qr-band-sub">Ranked by reviewed units short of target, not '
        f'by percentage gap. Shading bands the size of the gap; every cell '
        f'states its own rate and gap. A group worked under both QA methods '
        f'appears once per method — the two are never merged into one rate.</p>'
        f'<table class="qr-table"><thead><tr><th>Client group</th>'
        f'<th>Segment</th><th>QA method</th><th>Reviewed units</th>'
        f'<th>Accuracy</th><th class="qr-num">Short</th>'
        f'<th class="qr-num">Move</th>'
        f'<th>Completeness</th><th class="qr-num">Short</th>'
        f'<th class="qr-num">Move</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
        f'<div class="qr-legend"><span>{_legend_lead(target_label)}</span>'
        f'{legend}</div>'
        f'<p class="qr-note">A wide gap on a small population moves fewer '
        f'units than a narrow gap on a large one, which is why the ranking is '
        f'by units and not by percentage. Direction needs three closed months '
        f'of at least 200 reviewed units each.</p></section>')


def _series_chart(entry: dict) -> str:
    """One (method, metric) monthly series as a single line. Geometry from the
    model.

    Closed months are drawn solid, the provisional month hollow and on a dashed
    segment, so it is visible without being read as settled.

    A month the model carries with NO rate (`rate` None, so `y` None) is an
    explicit absence, never a coordinate: it is left out of every polyline,
    which breaks the line into a gap on either side of it, and it is labelled
    in words at its own x position ("no units": the denominator holds no
    reviewed units, which is why there is no rate — a wording chosen so the
    page never says a month was "not measured", a phrase INT.10 reserves
    against Season to Date). Emitting the point would put the literal
    text `None` into an SVG attribute, which is invalid markup that a browser
    silently drops -- and a silently dropped month reads as a month that never
    happened.

    Accuracy and Completeness each arrive as their own entry and draw their
    own line (the model never blends them); the metric names itself in the
    heading, the aria-label, the line style and every tooltip.
    """
    plot = entry["plot"]
    display, metric = entry["display"], entry["metric"]
    heading = (f'<p class="qr-chart-h">{_esc(display)} '
               f'{_esc(metric.lower())} by month</p>')
    if plot["empty"]:
        return (f'{heading}'
                f'<p class="qr-nofloor">No month carries an eligible rate.</p>')
    is_comp = metric == "Completeness"
    ln_cls = "qr-ln qr-ln-c" if is_comp else "qr-ln"
    pt_cls = "qr-pt qr-pt-c" if is_comp else "qr-pt"
    closed = [p for p in plot["points"] if not p["provisional"]]
    prov = [p for p in plot["points"] if p["provisional"]]
    grid = "".join(
        f'<line x1="{plot["left"]}" y1="{g["y"]}" x2="{plot["right"]}" '
        f'y2="{g["y"]}" class="qr-grid"/>'
        f'<text x="{plot["left"] - 6}" y="{g["y"] + 3}" class="qr-ax" '
        f'text-anchor="end">{g["rate"] * 100:.0f}%</text>'
        for g in plot["gridlines"])
    # Runs of consecutive RATED closed points. A None point ends the run, so
    # the solid line is drawn in pieces with a gap where nothing was measured.
    def _xy(p):
        return f'{p["x"]},{p["y"]}'

    runs, run = [], []
    for p in closed:
        if p["y"] is None:
            if run:
                runs.append(run)
            run = []
        else:
            run.append(p)
    if run:
        runs.append(run)
    line = "".join(
        f'<polyline class="{ln_cls}" points="'
        f'{" ".join(_xy(p) for p in r)}"/>'
        for r in runs if len(r) > 1)
    # The dashed segment joins the LAST closed point to the provisional one
    # only when both carry a rate; a segment to or from an unmeasured month
    # would draw a movement nobody measured.
    if (prov and closed and prov[0]["y"] is not None
            and closed[-1]["y"] is not None):
        line += (f'<polyline class="{ln_cls} qr-ln-p" points="'
                 f'{closed[-1]["x"]},{closed[-1]["y"]} '
                 f'{prov[0]["x"]},{prov[0]["y"]}"/>')

    def _state(p):
        return "provisional" if p["provisional"] else "closed"

    dots = []
    for p in plot["points"]:
        if p["y"] is None:
            # Explicit absence, in words, at the month's own position; the
            # tooltip repeats it. No circle, no coordinate, no `None`.
            dots.append(
                f'<text x="{p["x"]}" y="{plot["gridlines"][0]["y"] - 4}" '
                f'class="qr-ax" text-anchor="middle">no units'
                f'<title>{_esc(metric)} · {_esc(display)} · '
                f'{_esc(p["month"])} · no reviewed units · '
                f'n={p["denominator"]:,} · {_state(p)}</title></text>')
            continue
        dots.append(
            f'<circle cx="{p["x"]}" cy="{p["y"]}" r="3.5" '
            f'class="{pt_cls}{" qr-pt-prov" if p["provisional"] else ""}">'
            f'<title>{_esc(metric)} · {_esc(display)} · {_esc(p["month"])} · '
            f'{_pct(p["rate"])} · n={p["denominator"]:,} · {_state(p)}'
            f'</title></circle>')
    labels = "".join(
        f'<text x="{p["x"]}" y="{plot["height"] - 7}" class="qr-ax" '
        f'text-anchor="middle">{_esc(p["label"])}</text>'
        for p in plot["points"])
    return (
        f'{heading}'
        f'<svg viewBox="0 0 {plot["width"]:.0f} {plot["height"]:.0f}" '
        f'width="100%" height="{plot["height"]:.0f}" role="img" '
        f'aria-label="{_esc(display)} {_esc(metric.lower())} '
        f'by reporting month">{grid}{line}{"".join(dots)}{labels}</svg>')


def _band3(band3: list, method_series: list) -> str:
    widest = max((-(e["metrics"]["Accuracy"]["gapPp"] or 0) for e in band3),
                 default=0)
    rows = []
    for entry in band3:
        acc = entry["metrics"]["Accuracy"]
        comp = entry["metrics"]["Completeness"]
        shortfall = -(acc["gapPp"] or 0)
        width = (shortfall / widest * 100) if widest > 0 else 0
        rows.append(
            f'<tr><td>{_esc(entry["reviewType"])}</td>'
            f'<td class="qr-absent">{_esc(entry["segment"])}</td>'
            f'<td class="qr-absent">{_esc(entry["methodDisplay"])}</td>'
            f'<td class="qr-num">{_pct(acc["rate"])}</td>'
            f'<td class="qr-num">{_plain_pp(acc["gapPp"])}</td>'
            f'<td class="qr-num">{_pct(comp["rate"])}</td>'
            f'<td class="qr-num">{_plain_pp(comp["gapPp"])}</td>'
            f'<td class="qr-rtb"><span class="qr-gapbar" '
            f'style="width:{max(width, 0):.1f}%"></span></td>'
            f'<td class="qr-num">{entry["share"] * 100:.1f}%</td></tr>')
    charts = "".join(_series_chart(s) for s in method_series)
    return (
        f'<section class="qr-band"><h3 class="qr-band-h">3 · Where to act — '
        f'review type</h3><p class="qr-band-sub">Diagnostic. Review type '
        f'carries no verdict of its own; the target applies at enterprise, '
        f'method and client-group level only. Split by QA method, which is '
        f'never merged.</p>'
        f'<div class="qr-two"><div>'
        f'<table class="qr-table"><thead><tr><th>Review type</th>'
        f'<th>Segment</th><th>QA method</th><th class="qr-num">Accuracy</th>'
        f'<th class="qr-num">Gap</th><th class="qr-num">Completeness</th>'
        f'<th class="qr-num">Gap</th><th>Accuracy gap</th>'
        f'<th class="qr-num">Share</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
        f'<p class="qr-note">Bar length compares the accuracy gap across '
        f'review types; it carries no number of its own and repeats the '
        f'figure beside it.</p></div>'
        f'<div>{charts}'
        f'<div class="qr-legend"><span><i class="qr-lg-a"></i>Accuracy</span>'
        f'<span><i class="qr-lg-c"></i>Completeness</span>'
        f'<span>two independent metrics, each on its own chart, never '
        f'combined</span></div>'
        f'<p class="qr-note">Closed months solid; the '
        f'provisional month is hollow and on a dashed segment. A month with '
        f'no reviewed units in its denominator is labelled “no units” and '
        f'leaves a gap in the line.</p></div>'
        f'</div></section>')


def _band4(band4: dict) -> str:
    cards = []
    for obs in band4["observations"]:
        if obs["kind"] == "crossing":
            head = (f'{_esc(obs["group"])} moved {_esc(obs["direction"])} '
                    f'target on {_esc(obs["metric"].lower())}')
            body = (f'At {_esc(obs["month"])}, held two consecutive closed '
                    f'months. {_n(obs["exposure"])} reviewed units.')
        else:
            head = (f'{_esc(obs["group"])} moved {_plain_pp(obs["movePp"])} '
                    f'on {_esc(obs["metric"].lower())}')
            body = (f'Across PY{_esc(obs["cohort"])}; residual gap '
                    f'{_plain_pp(obs["gapPp"])}. {_n(obs["exposure"])} '
                    f'reviewed units.')
        cards.append(
            f'<div class="qr-ins"><h4>{head}</h4><p>{body}'
            f'<span class="qr-confirm">Next: {_esc(obs["confirms"])}.</span>'
            f'</p></div>')
    if not cards:
        cards.append('<div class="qr-ins"><h4>No observation met its rule '
                     'this run</h4><p>Stated rather than filled.</p></div>')
    at = band4["atTargetConcentration"]
    an = band4["volumeAnomaly"]
    share = f'{at["share"] * 100:.1f}%' if at["share"] is not None else "—"
    return (
        f'<section class="qr-band"><h3 class="qr-band-h">4 · What changed — '
        f'ranked observations</h3><p class="qr-band-sub">Rule-generated from '
        f'the figures above. Each states a measured fact and the observation '
        f'that would confirm or contradict it.</p>'
        f'<div class="qr-insgrid">{"".join(cards)}</div>'
        f'<p class="qr-note">{at["groupCount"]} scope(s) clear both targets, '
        f'together {_n(at["units"])} reviewed units ({share} of volume). '
        f'{an["groupCount"]} scope(s) show inconsistent review volume across '
        f'closed months; steadily rising volume is excluded, so onboarding '
        f'does not read as instability.</p></section>')


def _band5(band5: dict) -> str:
    below = band5["belowFloor"]
    share = (f'{band5["volumeShare"] * 100:.2f}%'
             if band5["volumeShare"] is not None else "—")
    vendor = (
        f'Vendor is not identified in the source, so these figures cover the '
        f'whole extract and make no claim about which vendor performed the '
        f'review.' if not band5["vendorIdentified"] else
        f'Vendor scope: {_esc(", ".join(band5["vendors"]))}.')
    return (
        f'<section class="qr-band"><h3 class="qr-band-h">5 · What this does '
        f'not cover</h3>'
        f'<p class="qr-note">{len(below)} client group(s) sit below the '
        f'{band5["positionFloor"]}-unit season floor and carry no rate at all '
        f'— {_n(band5["belowFloorUnits"])} reviewed units, {share} of volume. '
        f'A group below the floor is absent from the ranking, not at zero.</p>'
        f'<p class="qr-note">Segments present in this extract: '
        f'{_esc(", ".join(band5["segmentsPresent"]))}. Any segment not listed '
        f'is absent from the source, which is not the same as measuring zero.'
        f'</p>'
        f'<p class="qr-note">{vendor}</p>'
        f'<p class="qr-note">{_esc(band5["provisionalMonth"])} is provisional '
        f'and is excluded from every verdict and movement claim.</p>'
        f'</section>')


def _audit(target: dict) -> str:
    audit = target["audit"]
    registry = "".join(
        f'<li>{_esc(e["metric"])} · segment '
        f'{_esc(e["segment"] or "any")} · vendor {_esc(e["vendor"] or "any")} '
        f'· method {_esc(e["qa_method"] or "any")} — '
        f'{e["target"] * 100:.0f}%, {_esc(e["basis"])}, '
        f'authority {_esc(e["authority"])}, {_esc(e["decision"])}, effective '
        f'{_esc(e["effective_from"])}</li>'
        for e in audit["targetRegistry"])
    exceptions = "".join(
        f'<li><code>{_esc(r.get("Exception_ID", ""))}</code> '
        f'{_esc(r.get("Dimension", ""))} '
        f'<b>{_esc(r.get("Raw_Value", ""))}</b> — '
        f'{_esc(r.get("Reason_Detail", ""))} '
        f'(publication impact {_esc(r.get("Publication_Impact", ""))})</li>'
        for r in audit["dimensionExceptions"])
    ignored = (", ".join(audit["ignoredColumnsPresent"])
               or "none present in this extract")
    mix = " · ".join(
        f'PY{_esc(e["projectYear"])} {e["share"] * 100:.1f}%'
        for e in target["projectYearMix"] if e["share"] is not None)
    return (
        f'<details class="qr-audit"><summary>Audit — lineage, target '
        f'authority, exceptions and absence states</summary>'
        f'<div class="qr-audit-body">'
        f'<p><b>Lineage.</b> {target["recordCount"]:,} canonical records · '
        f'extract <code>{_esc(audit["snapshotId"][:12])}…</code> · mapping '
        f'<code>{_esc(audit["mappingHash"][:12])}…</code> · as of '
        f'{_esc(target["asOf"])}.</p>'
        f'<p><b>Method.</b> Every rate is denominator-weighted from counts; no '
        f'percentage is ever averaged. {_esc(target["comparatorLabel"])} is '
        f'derived at the scope being rendered. Accuracy and Completeness are '
        f'independent facts on different populations and are never '
        f'combined.</p>'
        f'<p><b>Project-year mix.</b> {mix}. Position may span project years; '
        f'a movement claim is published only where the compared months share '
        f'one, and where a scope qualifies in two the year holding its most '
        f'recent eligible month is used and labelled.</p>'
        f'<p><b>Shortfall does not sum.</b> Units short are clamped at zero '
        f'per scope, so above-target groups never offset below-target ones and '
        f'the group total legitimately exceeds the enterprise figure.</p>'
        f'<p><b>Operating target.</b></p><ul>{registry}</ul>'
        f'<p><b>Dimensional exceptions.</b></p><ul>{exceptions}</ul>'
        f'<p><b>Ignored source columns.</b> {_esc(ignored)}. '
        f'{_esc(target["ignoredColumnNote"])}.</p>'
        f'</div></details>')


def render_quality_radar_html(model: dict) -> str:
    """Render the page from the semantic model. Formatting only."""
    # ------------------------------------------------------------------
    # PHASE 1 (D-75). The page is the five bands and one collapsed audit.
    #
    # An operating target removes the reason the old page existed. With no
    # approved target the tab could only describe its own inability to judge,
    # and roughly 1,100 of its 1,595 words did exactly that. Those words are
    # not hidden here, they are NO LONGER TRUE: the target does the work the
    # ceremony used to do.
    #
    # DELETED, each because its precondition is gone rather than because it
    # became inconvenient:
    #   * the "Restricted preview" strip — the conditions it described have
    #     closed;
    #   * both "Why we say this about…" disclosures — they existed to explain
    #     an unassignable verdict, and the verdict is now assignable;
    #   * `Owner: not yet assigned` — no owner, no due date, no routing
    #     assignment is published at all (decision 8);
    #   * the blended enterprise rate — it described neither population;
    #   * the PENDING_QR_D01_D02 chips and the 53 `Measured` states —
    #     superseded by an actual verdict;
    #   * the portfolio "worse of the two" line — both metrics are shown, so
    #     the max of them adds nothing.
    #
    # RELOCATED, not lost: lineage, hashes, target authority, the invariant
    # and method notes, the dimensional exceptions and every absence state now
    # sit inside the audit disclosure.
    target = model["target"]
    band5 = target["band5"]
    # The legend names the target it is a key to, taken from the model rather
    # than written here: a legend that hardcoded 95% would keep saying it after
    # the registry moved.
    _targets = {v["target"] for b in target["band1"]
                for v in b["metrics"].values() if v["target"] is not None}
    _target_rate = _targets.pop() if len(_targets) == 1 else None
    vendor_note = (
        "Vendor is not identified in the source, so this covers the whole "
        "extract." if not band5["vendorIdentified"]
        else f'Vendor scope: {", ".join(band5["vendors"])}.')

    head = (
        f'<div class="qr-bar">'
        f'<b>Quality Radar</b> — coding quality against the operating target. '
        f'Data through <b>{_esc(band5["provisionalMonth"])}</b>, which is '
        f'provisional and is excluded from every verdict and movement claim. '
        f'The target is an <b>operating</b> target, not a contractual one.'
        f'</div>')

    return (
        f'{head}'
        f'{_band1(target["band1"], vendor_note, target["comparatorLabel"])}'
        f'{_band2(target["band2"], _pct(_target_rate, 0) if _target_rate is not None else "")}'
        f'{_band3(target["band3"], target["methodSeries"])}'
        f'{_band4(target["band4"])}'
        f'{_band5(band5)}'
        f'{_audit(target)}'
    )
