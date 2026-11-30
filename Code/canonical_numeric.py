"""CAP-WP0R-R2 — the governed numeric and serialization contract.

Program_ID=CAP · Work_Package_ID=CAP-WP0R-R2 · Milestone=CAP-M0
Independent review round 4, finding 3.

The defect
----------
Governed artifacts serialized unrestricted binary floating-point
representations:

    Eligible_Base_Volume   58329.21620608704
    YTD_Actual_CPH         3.6305288161681104
    Rule_Value             0.0016135560292490757

Those digits are not business facts. Past roughly the fifteenth significant
digit they are an artefact of how a particular build accumulated a sum, and
they move when the summation order, the vectorised reduction blocking or the
platform's floating-point behaviour changes. The independent review
regenerated the tagged capture in two clean clones and got a different
artifact digest for exactly this reason; the same procedure in this
repository's governed environment reproduced the tagged identity, which is
what an environment-sensitive defect looks like from the inside.

The contract
------------
1. CANONICAL VALUES. Equivalent business values serialize identically in
   every supported environment. A perturbation below the governed semantic
   precision quantizes away and cannot change artifact bytes.
2. NO FALSE NORMALIZATION. A perturbation that crosses a quantization
   boundary is a real semantic difference: it changes the bytes and it
   changes the identity. Nothing here hides a genuine change.
3. QUANTIZE AT THE BOUNDARY, NOT BEFORE. Arithmetic is untouched. Every
   in-memory reconciliation, including the 1e-9 equality checks in the bridge
   suites, still runs on full-precision floats. Quantization happens where a
   value becomes ARTIFACT BYTES and nowhere else.

Precision authority
-------------------
Scales are derived from the repository's own contracts, not from the digits
the current build happens to emit:

  WHOLE_COUNT       0   years, row identifiers, date counts -- already
                        integral; emitted without a decimal point
  FRACTIONAL_COUNT  6   charts and minutes. The governed reconciliation
                        tolerance throughout the suites is 1e-6, and the
                        capacity residual contract is literally the string
                        "0.000000". Display precision for charts is whole
                        numbers, so six places is far finer than anything
                        shown and exactly as fine as anything reconciled.
  RATE              6   charts per hour. Displayed at 2dp (`fmt_cph_*`);
                        six places preserves four orders of magnitude more
                        than any surface shows.
  PERCENTAGE        6   stored as a 0..1 fraction, displayed at 1dp.
  RATIO            12   dimensionless conversion ratios, which are small
                        (~1e-3) and are MULTIPLIED BY LARGE VOLUMES. Six
                        places would discard real precision here, so the
                        ratio scale is set by the magnitude of the operand
                        rather than by the display.
  RESIDUAL          6   reconciliation residuals; same authority as
                        FRACTIONAL_COUNT.

Where the repository established no precision the narrowest scale that
preserves existing materially meaningful behaviour was chosen and recorded as
a bounded implementation decision -- see DECISIONS.md D-53.

Conversion
----------
`Decimal(float)` is EXACT: it yields the precise binary value, not a decimal
approximation of it. Quantizing that exact value with ROUND_HALF_EVEN is the
one controlled conversion path. `repr()` is never used, so no shortest-
roundtrip artefact reaches an artifact. Formatting is done through Decimal,
never through locale-aware conversion.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN, localcontext

import paths

#: Bumped when a scale, a rounding mode or the conversion path changes --
#: that is a governed change to what the artifacts MEAN, so it is bound into
#: the capture identity.
NUMERIC_CONTRACT_VERSION = "CAP-NUM-1.0"
#: Bumped when the byte-level serialization rules change (ordering, newline,
#: quoting, null representation) without changing any value's meaning.
SERIALIZATION_CONTRACT_VERSION = "CAP-SER-1.0"

# --------------------------------------------------------------------------
# Semantic types
# --------------------------------------------------------------------------
WHOLE_COUNT = "WHOLE_COUNT"
FRACTIONAL_COUNT = "FRACTIONAL_COUNT"
RATE = "RATE"
PERCENTAGE = "PERCENTAGE"
RATIO = "RATIO"
RESIDUAL = "RESIDUAL"
#: Rendered for a human and never compared or reconciled. Display-only values
#: are formatted by the renderer, not by this module; they are listed so the
#: inventory can state that a field was CONSIDERED and classified.
DISPLAY_ONLY = "DISPLAY_ONLY"

#: scale = digits after the decimal point in the serialized form.
SCALES = {
    WHOLE_COUNT: 0,
    FRACTIONAL_COUNT: 6,
    RATE: 6,
    PERCENTAGE: 6,
    RATIO: 12,
    RESIDUAL: 6,
}

SEMANTIC_TYPES = tuple(SCALES) + (DISPLAY_ONLY,)

#: One rounding mode everywhere. Half-even is symmetric, so a long column of
#: quantized values carries no directional bias into a reconciliation.
ROUNDING = ROUND_HALF_EVEN

#: The governed representation of "no value". Distinct from a governed zero:
#: an empty cell means the measure does not apply or was never sourced, and
#: it must never be serialized as 0.
NULL_REPR = ""


class CanonicalNumericError(ValueError):
    """A value could not be canonicalized under its declared semantic type."""


def quantum(semantic_type: str) -> Decimal:
    """The quantization step for a semantic type."""
    try:
        scale = SCALES[semantic_type]
    except KeyError:
        raise CanonicalNumericError(
            f"{semantic_type!r} has no governed scale") from None
    return Decimal(1).scaleb(-scale)


def to_decimal(value, semantic_type: str) -> Decimal | None:
    """Exact conversion, then quantization. The only sanctioned path.

    Returns None for a governed absence, which serializes to NULL_REPR.
    """
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            exact = Decimal(text)
        except Exception:
            raise CanonicalNumericError(
                f"{value!r} is not a number ({semantic_type})") from None
    elif isinstance(value, bool):
        # A bool is not a measure. Catch it rather than silently writing 1/0.
        raise CanonicalNumericError(
            f"boolean {value!r} declared as {semantic_type}")
    elif isinstance(value, int):
        exact = Decimal(value)
    elif isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise CanonicalNumericError(
                f"non-finite {value!r} declared as {semantic_type}")
        # EXACT: the precise binary value, not a decimal approximation of it.
        exact = Decimal(value)
    elif isinstance(value, Decimal):
        exact = value
    else:
        raise CanonicalNumericError(
            f"{type(value).__name__} cannot be a {semantic_type}")

    with localcontext() as ctx:
        # Wide enough that quantizing an exact binary expansion never trips
        # the context's own precision limit.
        ctx.prec = 60
        out = exact.quantize(quantum(semantic_type), rounding=ROUNDING)

    # Negative zero is a floating-point artefact, never a business value.
    if out.is_zero():
        out = Decimal(0).quantize(quantum(semantic_type), rounding=ROUNDING)
    return out


def serialize(value, semantic_type: str) -> str:
    """The canonical text for a value: fixed scale, no exponent, no locale."""
    if semantic_type == DISPLAY_ONLY:
        raise CanonicalNumericError(
            "DISPLAY_ONLY values are formatted by the renderer, never "
            "serialized into a governed artifact")
    # A governed TEXT sentinel in a numeric column -- e.g. the reconciliation
    # summary's "not surfaced" -- states that the measure has no value, which
    # is a different claim from zero and from absent. It is text, so it is
    # carried through as text rather than coerced into a number.
    #
    # A sentinel must contain NO DIGITS. Merely "does not parse as a Decimal"
    # is too weak: "58329,216206" is a locale-formatted NUMBER, it does not
    # parse, and treating it as a sentinel would wave a non-canonical number
    # straight through the boundary. Requiring the absence of digits makes a
    # locale separator a hard error, which is what it is.
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if not any(ch.isdigit() for ch in text):
            return value
        try:
            Decimal(text)
        except Exception:
            raise CanonicalNumericError(
                f"{value!r} carries digits but is not a canonical number "
                f"({semantic_type}) — locale separator or corrupted cell"
            ) from None

    dec = to_decimal(value, semantic_type)
    if dec is None:
        return NULL_REPR
    # `f` never produces exponent notation, so magnitude cannot change the
    # shape of the output.
    text = format(dec, "f")
    if text.startswith("-0") and Decimal(text).is_zero():
        text = text[1:]
    return text


# --------------------------------------------------------------------------
# The governed field inventory
# --------------------------------------------------------------------------
# This registry IS the inventory required by finding 3, kept executable so it
# cannot drift from the code the way a table in a document would. Every
# identity-bearing numeric field in the five affected artifacts is classified;
# a numeric column that is NOT listed fails the inventory-completeness gate,
# so a new column cannot quietly start emitting raw floats.
#
# Fields carrying identifiers (Commitment_Row_ID) or calendar years
# (Project_Year) are WHOLE_COUNT: integral, and emitted without a decimal
# point so an identifier never acquires one.
ARTIFACT_FIELD_TYPES: dict[str, dict[str, str]] = {
    paths.DOWNSTREAM_DEMAND_RECONCILIATION_CSV.name: {
        "Project_Year": WHOLE_COUNT,
        "Commitment_Row_ID": WHOLE_COUNT,
        "Eligible_Base_Volume": FRACTIONAL_COUNT,
        "Rule_Value": RATIO,
        "Old_Denominator": FRACTIONAL_COUNT,
        "New_Denominator": FRACTIONAL_COUNT,
        "Old_Demand": FRACTIONAL_COUNT,
        "New_Demand": FRACTIONAL_COUNT,
        "Demand_Change": RESIDUAL,
    },
    paths.DOWNSTREAM_DEMAND_RECONCILIATION_SUMMARY_CSV.name: {
        "Before": FRACTIONAL_COUNT,
        "After": FRACTIONAL_COUNT,
        "Change": RESIDUAL,
    },
    paths.HISTORICAL_TREND_CARD_VALIDATION_CSV.name: {
        "Primary_Value": RATE,
        "Comparison_Value": RATE,
        # Relative change (primary/comparison - 1), not a difference: the
        # DAILY_VOLUME row reads 42775.29 vs 52641.22 with Variance
        # -0.187418. Same scale as RESIDUAL, so the bytes are identical
        # either way; the classification is corrected so the inventory
        # states what the field actually is.
        "Variance": PERCENTAGE,
        "Eligible_Primary_Date_Count": WHOLE_COUNT,
        "Eligible_Comparison_Date_Count": WHOLE_COUNT,
    },
    paths.HISTORICAL_YTD_VALIDATION_CSV.name: {
        "Project_Year": WHOLE_COUNT,
        "YTD_Charts": FRACTIONAL_COUNT,
        "YTD_Goal_Charts": FRACTIONAL_COUNT,
        "YTD_Chart_Variance": RESIDUAL,
        "YTD_Chart_Variance_Pct": PERCENTAGE,
        "YTD_Productive_Minutes": FRACTIONAL_COUNT,
        "YTD_Actual_CPH": RATE,
        "YTD_Blended_Goal_CPH": RATE,
        "YTD_CPH_Variance": RESIDUAL,
        "YTD_Goal_Coverage_Pct": PERCENTAGE,
    },
}


#: CSS percentage magnitudes (bar widths, time markers). Presentation only --
#: nothing reconciles against them -- but they are still BYTES in a governed
#: artifact, and emitting them as raw floats put values like
#: `width:44.38557608717627%` into the document, where binary noise moves the
#: artifact digest. Four decimals is far below the resolution of any display
#: and is stable under the arithmetic that produces it.
CSS_PERCENT_SCALE = 4


def css_percent(value) -> str:
    """A CSS percentage magnitude at governed display precision (no '%')."""
    if value is None:
        return "0"
    with localcontext() as ctx:
        ctx.prec = 60
        dec = Decimal(value if not isinstance(value, float) else value)
        out = dec.quantize(Decimal(1).scaleb(-CSS_PERCENT_SCALE),
                           rounding=ROUNDING)
    if out.is_zero():
        out = Decimal(0).quantize(Decimal(1).scaleb(-CSS_PERCENT_SCALE))
    return format(out, "f")


def field_type(artifact: str, field: str) -> str | None:
    """The declared semantic type, or None if the field is not registered."""
    return (ARTIFACT_FIELD_TYPES.get(artifact) or {}).get(field)


def canonicalize_row(artifact: str, row: dict) -> dict:
    """A row with every registered numeric field in canonical form.

    Unregistered fields pass through untouched: this module governs numbers,
    not text. The inventory-completeness gate is what proves no NUMERIC field
    is unregistered.
    """
    types = ARTIFACT_FIELD_TYPES.get(artifact) or {}
    if not types:
        return row
    out = dict(row)
    for name, stype in types.items():
        if name in out:
            out[name] = serialize(out[name], stype)
    return out


def is_canonical(text: str, semantic_type: str) -> bool:
    """Whether `text` is already the canonical form of its own value."""
    if text == NULL_REPR:
        return True
    try:
        return serialize(text, semantic_type) == text
    except CanonicalNumericError:
        return False


# --------------------------------------------------------------------------
# Machine-value payloads embedded in HTML
# --------------------------------------------------------------------------
# The Client Pulse cards carry a `data-source-totals` JSON blob that the
# dropdown JS reads to swap Commitment / MTD / Completed / Pace %. It is a
# MACHINE value, not display text, and it was serialized straight from binary
# floats -- 236 raw reprs in the document, including `"completed":
# 402685.9999999999`, which is a chart count carrying binary noise.
#
# Quantizing to the semantic scale and converting back to float means
# `json.dumps` emits the shortest representation of a double that is itself
# identical in every environment, so the bytes are stable without changing
# the payload's type from number to string (which would alter the JS
# arithmetic that consumes it).
SOURCE_TOTAL_FIELD_TYPES = {
    "commitment": FRACTIONAL_COUNT,
    "completed": FRACTIONAL_COUNT,
    "mtd": FRACTIONAL_COUNT,
    "pacePct": PERCENTAGE,
}


def canonical_number(value, semantic_type: str):
    """A quantized value as a JSON number, preserving int-ness."""
    dec = to_decimal(value, semantic_type)
    if dec is None:
        return None
    if SCALES[semantic_type] == 0:
        return int(dec)
    return float(dec)


def canonicalize_source_totals(totals: dict) -> dict:
    """Canonicalize the embedded per-source totals payload."""
    out = {}
    for source, entry in (totals or {}).items():
        if not isinstance(entry, dict):
            out[source] = entry
            continue
        canon = dict(entry)
        for field, stype in SOURCE_TOTAL_FIELD_TYPES.items():
            if field in canon:
                canon[field] = canonical_number(canon[field], stype)
        out[source] = canon
    return out
