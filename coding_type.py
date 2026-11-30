"""Canonical Coding Type → Work Function mapping. Fail-closed, allowlisted.

WHY THIS MODULE EXISTS
----------------------
The commitment workbook's column named `Work_Function` does not carry a work
function. It carries the committed CODING TYPE — `FTC`, `SLR`, `2TARGET`,
`Informed_Audit`, `Encounter wise by Dx`, and twenty more. The actuals feed
carries the same dimension under its real name, `Coding_Type`. Before this
module the ingestion path resolved the mismatch by keeping only the six rows
whose cell happened to read `Coding` and stamping every surviving row
`Work_Function = "Coding"` — which discarded ~16.8M charts of committed volume
and asserted a work function that had never been derived from anything.

The two dimensions are now separated and only one of them is authored:

    Coding_Type    the SOURCE value, authored per commitment row and per
                   actuals row. Canonical. Never invented.
    Work_Function  DERIVED from Coding_Type by the allowlist below, in one
                   place, so no caller re-derives it and no two callers can
                   disagree.

FAIL CLOSED. `work_function_for` never defaults to `Coding`. An unknown or
blank value returns `WORK_FUNCTION_UNMAPPED` with a reason code, and the
caller is expected to publish a DQ warning (`dq_warning`) and to refuse
attribution rather than guess. Guessing is how audit production ends up in a
coding lane, which is the exact defect this dimension exists to prevent.

THE ALLOWLIST IS THE COMMITMENT WORKBOOK'S OWN VOCABULARY. The 23 canonical
values below are the authored coding types in `Onshore_Commitments_v2.xlsx`
(sheet `Commitments`) and in `Daily_Onshore_2026.csv`, after the two declared
aliases resolve — the two sources author 24 RAW labels, of which `Coding` is
an alias spelling of `FTC` (see ALIASES). Only `Informed_Audit` is a distinct
work function; the other 22 are coding work. That classification is
evidence-based per lane (Gamma is the only source whose commitments carry more
than one work function, and its raw types — `Coding`, `SV`, `Informed_Audit` —
each reconcile to their own commitment windows), not an inference applied to
unseen values: a value that is not on the list is UNMAPPED, full stop.

ALIASES. A source may spell an authored coding type under a second label. An
alias is NOT a comparison convenience: the aliased spelling is removed from
the canonical allowlist entirely, so it cannot survive as a second canonical
type beside its target anywhere in the model — not in goals, not in remaining
volume, not in inventory, not in the UX. The raw spelling is preserved for
lineage by every caller that stores `codingTypeRaw`. Aliases are kept in their
own map so "this is the same type under another name" never gets confused with
"this type belongs to that work function".

  `SLR_OS` -> `2TARGET`  VH ruling 2026-08-23. It occurs only in
                         `Open_Inventory_MRM.csv`, where it is the same
                         committed type the workbook authors as `2TARGET`.

  `Coding`  -> `FTC`     VH ruling 2026-08-24. `Coding` is authored on 6
                         commitment rows and 298 actuals rows and is the same
                         first-time-coding work the workbook authors as `FTC`
                         elsewhere. It is therefore NOT a canonical type: it
                         is normalized to `FTC` at every ingestion boundary
                         (commitments, actuals-before-CPH-resolution,
                         inventory, and the CPH goal sheet), so no separate
                         `Coding` goal, lane or remaining-volume bucket can
                         exist. Canonical type count is 23, not 24.
"""
from __future__ import annotations

#: Work function returned when a coding type is not on the allowlist.
#: An explicit STATE, never a default lane — see module docstring.
WORK_FUNCTION_UNMAPPED = "UNMAPPED"

WORK_FUNCTION_CODING = "Coding"
WORK_FUNCTION_INFORMED_AUDIT = "Informed_Audit"

#: Reason codes carried alongside an unmapped result.
REASON_MAPPED = "mapped"
REASON_BLANK = "blank_coding_type"
REASON_UNKNOWN = "unknown_coding_type"
REASON_ALIASED = "aliased_coding_type"

#: The authored coding-type vocabulary → derived work function.
#: Ordered as (audit lane first, then coding) purely for readability; lookup
#: is by key so iteration order is never load-bearing.
CODING_TYPE_TO_WORK_FUNCTION: dict[str, str] = {
    # ---- the one non-coding work function in the authored vocabulary ----
    "Informed_Audit": WORK_FUNCTION_INFORMED_AUDIT,

    # ---- Gamma ----
    # NOTE: the raw Gamma label `Coding` is NOT here — it is an alias of
    # `FTC` (see CODING_TYPE_ALIASES), so it is not a canonical type.
    "SV": WORK_FUNCTION_CODING,

    # ---- MRM ----
    "FTC": WORK_FUNCTION_CODING,
    "SLR": WORK_FUNCTION_CODING,
    "CV": WORK_FUNCTION_CODING,
    "1AIER": WORK_FUNCTION_CODING,
    "2AIER": WORK_FUNCTION_CODING,
    "3AIER": WORK_FUNCTION_CODING,
    "2TARGET": WORK_FUNCTION_CODING,
    "3TARGET": WORK_FUNCTION_CODING,
    "2BLIND": WORK_FUNCTION_CODING,

    # ---- Episource ----
    "Encounter wise by Dx": WORK_FUNCTION_CODING,
    "Year wise by Dx": WORK_FUNCTION_CODING,
    "Year wise by Category": WORK_FUNCTION_CODING,
    "DataQ": WORK_FUNCTION_CODING,
    "L1 ATT": WORK_FUNCTION_CODING,
    "L1 BH": WORK_FUNCTION_CODING,
    "L1 CR EMR": WORK_FUNCTION_CODING,
    "L1 CR EMR- eCW": WORK_FUNCTION_CODING,
    "L1 CR NLP- PCP": WORK_FUNCTION_CODING,
    "L1 CR NLP- SPC": WORK_FUNCTION_CODING,
    "L1 CR NLP- HOS": WORK_FUNCTION_CODING,
    "L1 CR NLP- Digital": WORK_FUNCTION_CODING,
}

#: Source spelling -> authored coding type. An alias is the SAME TYPE under
#: another name; it is not a work-function rule and must never be used to
#: bridge two different types. Every value on the right MUST be a key of
#: CODING_TYPE_TO_WORK_FUNCTION (asserted at import).
#:
#: An alias key MUST NOT also be a key of CODING_TYPE_TO_WORK_FUNCTION —
#: otherwise the same work would exist as two canonical types. Asserted at
#: import, below.
#:
#: SLR_OS: VH ruling 2026-08-23. It occurs only in Open_Inventory_MRM.csv,
#: where it is the same committed type the workbook authors as `2TARGET`.
#: Coding: VH ruling 2026-08-24. Authored on commitment and actuals rows; it
#: is first-time coding, i.e. `FTC`. Removed from the canonical allowlist so
#: it cannot survive as a second canonical type beside FTC.
CODING_TYPE_ALIASES: dict[str, str] = {
    "SLR_OS": "2TARGET",
    "Coding": "FTC",
}

#: Case/whitespace-insensitive lookup index. The canonical label returned is
#: always the authored spelling from CODING_TYPE_TO_WORK_FUNCTION.
_CANON_INDEX: dict[str, str] = {}
for _ct in CODING_TYPE_TO_WORK_FUNCTION:
    _CANON_INDEX[" ".join(_ct.split()).casefold()] = _ct
_ALIAS_INDEX: dict[str, str] = {}
for _alias, _target in CODING_TYPE_ALIASES.items():
    assert _target in CODING_TYPE_TO_WORK_FUNCTION, (
        f"coding-type alias {_alias!r} targets {_target!r}, which is not an "
        f"authored coding type")
    assert _alias not in CODING_TYPE_TO_WORK_FUNCTION, (
        f"coding-type alias {_alias!r} is ALSO on the canonical allowlist; an "
        f"aliased spelling must not survive as a second canonical type beside "
        f"{_target!r}")
    _ALIAS_INDEX[" ".join(_alias.split()).casefold()] = _target


def normalize_coding_type(value) -> str:
    """Canonical coding-type label for a raw source value. Blank stays blank.

    Whitespace is trimmed/collapsed, an allowlisted value is returned in its
    AUTHORED spelling (so two spellings never split a grain), and a declared
    alias resolves to the type it names. Anything else is returned as-is —
    never re-spelled — so an unknown label stays unknown and fails closed.
    """
    if value is None:
        return ""
    norm = " ".join(str(value).split())
    if not norm:
        return ""
    key = norm.casefold()
    return _CANON_INDEX.get(key) or _ALIAS_INDEX.get(key) or norm


def comparison_key(value) -> str:
    """The key on which an actuals/inventory coding type is compared to a
    commitment coding type: the canonical label, case-folded. Aliases resolve
    first, so `SLR_OS` and `2TARGET` compare equal."""
    return normalize_coding_type(value).casefold()


def work_function_for(coding_type) -> dict:
    """Resolve one coding type. Always returns a dict; never raises.

    Keys:
      codingTypeRaw   the value exactly as supplied (str-coerced, untrimmed)
      codingType      canonical label ("" when blank); an allowlisted value
                      is returned in its authored spelling and a declared
                      alias in its target's spelling, so two spellings never
                      split a grain
      workFunction    derived work function, or WORK_FUNCTION_UNMAPPED
      mapped          True only when workFunction is a real work function
      reason          REASON_* code (REASON_ALIASED when an alias resolved)
      detail          human-readable explanation for a DQ row ("" when mapped)
    """
    raw = "" if coding_type is None else str(coding_type)
    trimmed = " ".join(raw.split())
    if not trimmed:
        return {
            "codingTypeRaw": raw, "codingType": "",
            "workFunction": WORK_FUNCTION_UNMAPPED, "mapped": False,
            "reason": REASON_BLANK,
            "detail": ("Coding_Type is blank; no work function can be derived "
                       "and the row cannot attribute to a committed type"),
        }
    key = trimmed.casefold()
    canon = _CANON_INDEX.get(key)
    if canon is not None:
        return {
            "codingTypeRaw": raw, "codingType": canon,
            "workFunction": CODING_TYPE_TO_WORK_FUNCTION[canon],
            "mapped": True, "reason": REASON_MAPPED, "detail": "",
        }
    aliased = _ALIAS_INDEX.get(key)
    if aliased is not None:
        return {
            "codingTypeRaw": raw, "codingType": aliased,
            "workFunction": CODING_TYPE_TO_WORK_FUNCTION[aliased],
            "mapped": True, "reason": REASON_ALIASED, "detail": "",
        }
    norm = trimmed
    return {
        "codingTypeRaw": raw, "codingType": norm,
        "workFunction": WORK_FUNCTION_UNMAPPED, "mapped": False,
        "reason": REASON_UNKNOWN,
        "detail": (f"Coding_Type {norm!r} is not in the authorized coding-type "
                   f"allowlist; its work function is undeclared, so no "
                   f"attribution lane is opened for it"),
    }


def is_compatible(actual_coding_type, commitment_coding_type) -> bool:
    """True when production of `actual_coding_type` may attribute to a
    commitment authored as `commitment_coding_type`.

    Compatibility requires the SAME coding type AND the same derived work
    function, and both sides must be mapped. Two unmapped values are never
    compatible with each other — an undeclared lane stays closed even when
    both sides spell the same unknown label.
    """
    a = work_function_for(actual_coding_type)
    c = work_function_for(commitment_coding_type)
    if not (a["mapped"] and c["mapped"]):
        return False
    return (a["codingType"] == c["codingType"]
            and a["workFunction"] == c["workFunction"])


def dq_warning(source_file: str, key: str, resolved: dict,
               severity: str = "WARN") -> dict:
    """Build the `dq_warnings` row for an unmapped coding type.

    Shape matches the existing data_quality_warnings.csv contract
    (source_file / check / key / severity / detail).
    """
    return {
        "source_file": source_file,
        "check": "coding_type_unmapped",
        "key": key,
        "severity": severity,
        "detail": resolved.get("detail", ""),
    }
