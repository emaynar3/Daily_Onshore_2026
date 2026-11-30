"""CPH goal lookup with hierarchical fallback — L0-L5 only.

Phase 3.3 (LOCKED 2026-04-28): the resolver normalizes Client via
`Client_Mapping.csv` on BOTH sides at lookup time. Match key is
`StandardizedClient × Source × Segment × Review_Case × Coding_Type`.
At L0 only, raw-exact match is preferred over standardized-collapsed
(preserves variant precision when goals carry it). L1+ use
StandardizedClient with averaging across collapsed rows. The Phase 1
raw-Client lookup approach is deprecated — see `Phase3_3_Status.md`.

When `mapping=None` is passed to `build_resolver`, the resolver behaves
exactly as Phase 1 (raw-only, no normalization). This preserves the
synthetic-fixture tests in `_smoke_test.py`.

Each lookup returns `(cph_goal, baseline_cph, match_level)` by default;
pass `return_subtype=True` to receive `(cph_goal, baseline_cph,
match_level, match_subtype)` where `match_subtype ∈ {"raw_exact",
"standardized_collapsed"}` — surfaces ops-side drift in metrics output
without affecting the UI fallback treatment (scope §551-554).

Match levels (goal-integrity contract, 2026-07-24):
  0  direct match on full 5-tuple (raw-exact preferred, else standardized-collapsed)
  1  drop Coding_Type           -> avg over (StandardizedClient, Source, Segment, Review_Case)
  2  drop Coding_Type, Review_Case -> avg over (StandardizedClient, Source, Segment)
  3  drop Client                -> avg over (Source, Segment, Review_Case, Coding_Type)
  4  drop Client, Coding_Type   -> avg over (Source, Segment, Review_Case)
  5  drop Client, Coding_Type, Review_Case -> avg over (Source, Segment)

L0-L5 are the ONLY valid goal-resolution levels. When no L0-L5 row
matches, the lookup is UNRESOLVED: `lookup()` returns `(None, None,
None)` and `resolve()` returns `matchStatus="UNRESOLVED"` /
`isResolved=False`. The former L6 "global fallback" (portfolio actual
CPH — Σ charts ÷ Σ productive hours) is actual-derived performance,
NOT an independent business target, and is never returned as a goal.
It survives only as a clearly-named diagnostic
(`compute_portfolio_actual_cph`, `CphResolver.portfolio_actual_cph`).

Levels 1-5 average the GOAL across whatever rows match. Baseline_CPH_2025
is averaged over BASELINE-BEARING members only (D-35): a blank/invalid/
non-positive baseline is missing, not zero, and is excluded from both the
numerator and the member count — a blank must never dilute a fallback
baseline (which would understate it and OVERSTATE improvement-vs-baseline).
A bucket with no baseline-bearing member yields baseline None, never 0.0.

Unresolved exposure stays in actual CPH / production totals but is
EXCLUDED from goal blends, variance, attainment, RAG status, and any
goal-derived capacity — see `blend_goal_over_rows` / `coverage_meta`.
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Iterable

import coding_type
import paths

try:
    from openpyxl import load_workbook
except ImportError as e:
    raise ImportError(
        "openpyxl is required to read CY26_CPH_Goals.xlsx. Install via: pip install openpyxl"
    ) from e

GOALS_FILE_DEFAULT = paths.CPH_GOALS_XLSX
SHEET_CODER = "Coder_CPH_Goals"
SHEET_QA = "QA_CPH_Goals"

# CAP-WP0R-R1 / independent re-review finding 2: the columns each
# PRODUCTION-consumed sheet must carry. The loaders below enforce these, and
# the capture manifest derives its lineage key columns from the same
# constants, so the governed lineage and the loader can never disagree about
# what the build reads.
CODER_REQUIRED_COLS = ("Client", "Source", "Segment", "Review_Case",
                       "Coding_Type", "CPH_Goal_2026")
QA_REQUIRED_COLS = ("QA_Bucket", "Review_Type", "CPH_Goal_2026")

# Indexes by progressively shorter key tuples. Level i indexes the buckets
# averaged at fallback step i (i in 1..5).
_KEY_FIELDS_BY_LEVEL: dict[int, tuple[str, ...]] = {
    0: ("Client", "Source", "Segment", "Review_Case", "Coding_Type"),
    1: ("Client", "Source", "Segment", "Review_Case"),
    2: ("Client", "Source", "Segment"),
    3: ("Source", "Segment", "Review_Case", "Coding_Type"),
    4: ("Source", "Segment", "Review_Case"),
    5: ("Source", "Segment"),
}

# Authoritative match-status vocabulary (goal-integrity contract).
# DIRECT = L0 · PARTIAL = L1-L5 fallback · UNRESOLVED = no L0-L5 match.
MATCH_STATUS_DIRECT = "DIRECT"
MATCH_STATUS_PARTIAL = "PARTIAL"
MATCH_STATUS_UNRESOLVED = "UNRESOLVED"

# Aggregate goal-coverage states (see coverage_meta()).
COVERAGE_FULL_DIRECT = "FULL_DIRECT"
COVERAGE_FULL_WITH_FALLBACK = "FULL_WITH_FALLBACK"
COVERAGE_PARTIAL = "PARTIAL_COVERAGE"
COVERAGE_NONE = "NO_COVERAGE"

# Aggregate BASELINE-coverage states (D-35) — deliberately a SEPARATE
# vocabulary from goal coverage. Goal coverage describes goal-resolution
# provenance (direct vs fallback vs unresolved); baseline coverage describes
# whether a 2025 baseline VALUE exists for the exposure. A grain can be
# FULL_DIRECT on goals and still have almost no baseline, so the goal badge
# must never be read as a baseline guarantee. Baseline coverage is NOT
# labelled direct/fallback: resolution level and baseline availability are
# independent concepts.
BASELINE_COVERAGE_FULL = "FULL_BASELINE_COVERAGE"
BASELINE_COVERAGE_PARTIAL = "PARTIAL_BASELINE_COVERAGE"
BASELINE_COVERAGE_NONE = "NO_BASELINE_COVERAGE"

# QA resolver levels (separate from the coder hierarchy; the QA goals
# sheet is a flat 2D table, so only two resolvable levels exist. A miss
# past L1 is UNRESOLVED — the old level-6 global QA fallback was
# actual-derived and is no longer returned as a goal).
QA_MATCH_LEVEL_DIRECT = 0    # (QA_Bucket, Review_Type) direct match
QA_MATCH_LEVEL_BUCKET = 1    # drop Review_Type — average per QA_Bucket


def load_goals(path: str | Path, sheet: str = SHEET_CODER) -> list[dict]:
    """Read the Coder_CPH_Goals sheet. Returns list of dicts, one per row.

    Cells are stripped to strings except CPH_Goal_2026 / Baseline_CPH_2025
    which are coerced to float (None -> 0.0). Rows missing CPH_Goal_2026 are
    skipped.
    """
    path = Path(path)
    wb = load_workbook(path, data_only=True, read_only=True)
    if sheet not in wb.sheetnames:
        raise ValueError(f"Sheet '{sheet}' not found in {path}; have {wb.sheetnames}")
    ws = wb[sheet]

    rows_iter = ws.iter_rows(values_only=True)
    header = next(rows_iter)
    if header is None:
        return []
    header = [str(h or "").strip() for h in header]

    missing = set(CODER_REQUIRED_COLS) - set(header)
    if missing:
        raise ValueError(f"{path}:{sheet} missing required columns: {missing}")

    out: list[dict] = []
    for raw_row in rows_iter:
        if raw_row is None:
            continue
        rec = dict(zip(header, raw_row))
        cph_goal = rec.get("CPH_Goal_2026")
        if cph_goal is None or cph_goal == "":
            continue
        try:
            cph_goal = float(cph_goal)
        except (TypeError, ValueError):
            continue
        # D-35: missing baseline stays explicitly None (never 0.0) so it can
        # be excluded from fallback averages instead of diluting them.
        baseline = rec.get("Baseline_CPH_2025")
        baseline = float(baseline) if _is_valid_baseline(baseline) else None
        # Coding_Type is canonicalized through the ONE central alias map at
        # this ingestion boundary (D-104): a goal authored under an aliased
        # spelling indexes under its canonical target, so goal resolution can
        # never see two canonical types for one body of work. Raw spelling is
        # preserved for lineage; unknown labels pass through unchanged and
        # simply never match, exactly as before.
        _ct_raw = str(rec.get("Coding_Type") or "").strip()
        out.append({
            "Client": str(rec.get("Client") or "").strip(),
            "Source": str(rec.get("Source") or "").strip(),
            "Segment": str(rec.get("Segment") or "").strip(),
            "Review_Case": str(rec.get("Review_Case") or "").strip(),
            "Coding_Type": coding_type.normalize_coding_type(_ct_raw),
            "Coding_Type_Raw": _ct_raw,
            "CPH_Goal_2026": cph_goal,
            "Baseline_CPH_2025": baseline,
        })
    wb.close()
    return out


def compute_portfolio_actual_cph(rows: Iterable[dict]) -> float:
    """Minutes-weighted portfolio ACTUAL CPH from coding actuals.

    DIAGNOSTIC ONLY — this is realized performance (Σ charts ÷ Σ productive
    hours), not a business target. It was formerly returned as the L6 goal
    fallback; it must never populate cphGoal/cphPlan, goal variance,
    attainment, goal status, or goal-derived capacity.

    Returns 0.0 if no rows have positive Minutes.
    """
    charts = 0.0
    minutes = 0.0
    for r in rows:
        charts += r.get("Chart_Count", 0) or 0
        minutes += r.get("Minutes", 0) or 0
    if minutes <= 0:
        return 0.0
    return charts / (minutes / 60.0)


def _avg(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


# ---------------------------------------------------------------------------
# Baseline missingness (D-35). A missing Baseline_CPH_2025 is represented
# EXPLICITLY as None — never coerced to 0.0 — so "no baseline" can never be
# confused with a measured rate of zero, and so a blank can never be averaged
# in as a numeric zero (which would deflate a fallback bucket's baseline and
# OVERSTATE improvement-vs-baseline).
#
# Workbook contract, validated 2026-07-28 against CY26_CPH_Goals.xlsx:
# of 352 goal-bearing rows, 248 carry a positive baseline and 104 are
# blank/None — there is NO explicit 0.0 baseline in the sheet. A CPH of zero
# is not a meaningful production rate, so zero is treated as missing. That
# policy lives in this ONE predicate: if a true zero baseline ever becomes
# legitimate, change `_is_valid_baseline` alone.
# ---------------------------------------------------------------------------
def _is_valid_baseline(value) -> bool:
    """True when `value` is a usable 2025 baseline rate. Blank/None,
    non-numeric, non-finite, negative and zero are all MISSING."""
    if value is None:
        return False
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    if v != v or v in (float("inf"), float("-inf")):   # NaN / ±inf
        return False
    return v > 0


def _avg_baseline(values: list) -> float | None:
    """Average of the VALID baselines among a fallback bucket's members.

    Blank / invalid / non-finite / non-positive members are excluded from
    BOTH the numerator and the member-count denominator (D-35). Returns
    None — never 0.0 — when the bucket has no baseline-bearing member, so
    downstream coverage accounting can tell 'no baseline here' from 'a
    baseline that happens to be small'."""
    valid = [float(v) for v in values if _is_valid_baseline(v)]
    return (sum(valid) / len(valid)) if valid else None


class CphResolver:
    """Resolves CPH goal + baseline via direct lookup + hierarchical fallback.

    Phase 3.3 (LOCKED): normalizes Client via Client_Mapping at lookup
    time. L0 has raw-exact preference; L1+ use StandardizedClient with
    averaging. When `mapping=None` is passed to the constructor, the
    resolver behaves exactly as Phase 1 (raw-only) — preserved for
    synthetic-fixture tests.

    Goal-integrity contract: resolution stops at L5. A miss past L5 is
    UNRESOLVED — `lookup()` returns `(None, None, None)`; callers must
    exclude that exposure from goal blends/variance/status while keeping
    it in actual production metrics. `portfolio_actual_cph` is retained
    on the instance as DIAGNOSTIC context only (never returned as a goal).
    """

    def __init__(self, goals: list[dict], portfolio_actual_cph: float = 0.0,
                 mapping: dict | None = None):
        # Diagnostic only — actual-derived portfolio CPH (former L6 value).
        self.portfolio_actual_cph = portfolio_actual_cph
        # mapping is a {raw_client: {"standardized": str, ...}} dict per
        # client_mapping.load_mapping. None / {} → no normalization.
        self._mapping = mapping or {}

        # Pre-stamp each goal row with its StandardizedClient (or fall
        # back to raw when unmapped). Internal-only field; never leaks
        # back to callers since the mutation happens on copies.
        enriched: list[dict] = []
        for g in goals:
            raw = g.get("Client", "")
            entry = self._mapping.get(raw)
            std = entry["standardized"] if (entry and entry.get("standardized")) else raw
            enriched.append({**g, "_StandardizedClient": std})

        # L0 raw-exact index — preserves variant precision when goals
        # carry a row keyed by the actuals' exact raw Client.
        # First-write-wins on duplicates (same as Phase 1 behavior).
        self._raw_exact_l0: dict[tuple, tuple[float, float]] = {}
        for g in enriched:
            key = tuple(g[f] for f in _KEY_FIELDS_BY_LEVEL[0])
            self._raw_exact_l0.setdefault(
                key, (g["CPH_Goal_2026"], g["Baseline_CPH_2025"])
            )

        # L0 / L1 / L2 standardized-collapsed indexes (Client-bearing
        # levels). Same key tuples as Phase 1, with `Client` substituted
        # by `_StandardizedClient`. Lookup averages across collapsed rows.
        self._std_indexes: dict[int, dict[tuple, list[tuple[float, float]]]] = {}
        for level in (0, 1, 2):
            fields = _KEY_FIELDS_BY_LEVEL[level]
            idx: dict[tuple, list[tuple[float, float]]] = defaultdict(list)
            for g in enriched:
                key = tuple(
                    g["_StandardizedClient"] if f == "Client" else g[f]
                    for f in fields
                )
                idx[key].append((g["CPH_Goal_2026"], g["Baseline_CPH_2025"]))
            self._std_indexes[level] = dict(idx)

        # L3 / L4 / L5 — Client-free; same as Phase 1, no normalization needed.
        self._noclient_indexes: dict[int, dict[tuple, list[tuple[float, float]]]] = {}
        for level in (3, 4, 5):
            fields = _KEY_FIELDS_BY_LEVEL[level]
            idx2: dict[tuple, list[tuple[float, float]]] = defaultdict(list)
            for g in enriched:
                key = tuple(g[f] for f in fields)
                idx2[key].append((g["CPH_Goal_2026"], g["Baseline_CPH_2025"]))
            self._noclient_indexes[level] = dict(idx2)

    def _normalize_client(self, raw: str) -> str:
        entry = self._mapping.get(raw)
        return entry["standardized"] if (entry and entry.get("standardized")) else raw

    def lookup_at_level(
        self,
        level: int,
        client: str,
        source: str,
        segment: str,
        review_case: str,
        coding_type: str,
    ) -> tuple[float | None, float | None]:
        """Resolve at EXACTLY ONE level. Returns `(goal, baseline)` or
        `(None, None)` — it never walks to another level.

        `lookup` implements the generic waterfall, which is correct for
        display but wrong for type-level planning: it returns the FIRST hit,
        so an L1 average across coding types wins over the L3 goal for the
        actual type. This primitive lets `resolve_type_goal_strict` try L0 and
        then L3 without L1/L2 intercepting — the live regression case being
        Banner Health / Episource / MCARE / Chart_Review /
        `Encounter wise by Dx`, which has a real L3 type goal that the generic
        waterfall shadows with an L1.

        Same averaging semantics as `lookup` at each level: L0 prefers the
        raw-exact row, then averages the standardized-collapsed bucket.
        """
        if level == 0:
            rec = self._raw_exact_l0.get(
                (client, source, segment, review_case, coding_type))
            if rec is not None:
                return rec[0], rec[1]
            std_client = self._normalize_client(client)
            bucket = self._std_indexes[0].get(
                (std_client, source, segment, review_case, coding_type))
        elif level in (1, 2):
            std_client = self._normalize_client(client)
            fields = _KEY_FIELDS_BY_LEVEL[level]
            bucket = self._std_indexes[level].get(tuple(
                std_client if f == "Client" else
                source if f == "Source" else
                segment if f == "Segment" else
                review_case if f == "Review_Case" else
                coding_type
                for f in fields
            ))
        elif level in (3, 4, 5):
            fields = _KEY_FIELDS_BY_LEVEL[level]
            bucket = self._noclient_indexes[level].get(tuple(
                source if f == "Source" else
                segment if f == "Segment" else
                review_case if f == "Review_Case" else
                coding_type
                for f in fields
            ))
        else:
            raise ValueError(f"lookup_at_level: unknown level {level!r}")

        if not bucket:
            return None, None
        return _avg([b[0] for b in bucket]), _avg_baseline([b[1] for b in bucket])

    def lookup(
        self,
        client: str,
        source: str,
        segment: str,
        review_case: str,
        coding_type: str,
        return_subtype: bool = False,
    ):
        """Return `(cph_goal, baseline_cph, match_level)` by default.

        With `return_subtype=True`, returns
        `(cph_goal, baseline_cph, match_level, match_subtype)` where
        `match_subtype ∈ {"raw_exact", "standardized_collapsed"}`.
        Subtype is informational — surfaces in metrics, not UI.

        UNRESOLVED (no L0-L5 match) returns `(None, None, None)` — or
        `(None, None, None, None)` with `return_subtype=True`. No zero,
        average, or portfolio-actual default is ever substituted.
        """
        std_client = self._normalize_client(client)
        full_raw = (client, source, segment, review_case, coding_type)
        full_std = (std_client, source, segment, review_case, coding_type)

        # ---- L0 step 1: raw-exact preference ----
        rec = self._raw_exact_l0.get(full_raw)
        if rec is not None:
            cph, base = rec
            if return_subtype:
                return cph, base, 0, "raw_exact"
            return cph, base, 0

        # ---- L0 step 2: standardized-collapsed ----
        bucket = self._std_indexes[0].get(full_std)
        if bucket:
            cph = _avg([b[0] for b in bucket])
            base = _avg_baseline([b[1] for b in bucket])
            if return_subtype:
                return cph, base, 0, "standardized_collapsed"
            return cph, base, 0

        # ---- L1, L2: standardized averaging ----
        for level in (1, 2):
            fields = _KEY_FIELDS_BY_LEVEL[level]
            key = tuple(
                std_client if f == "Client" else
                source if f == "Source" else
                segment if f == "Segment" else
                review_case if f == "Review_Case" else
                coding_type
                for f in fields
            )
            bucket = self._std_indexes[level].get(key)
            if bucket:
                cph = _avg([b[0] for b in bucket])
                base = _avg_baseline([b[1] for b in bucket])
                if return_subtype:
                    return cph, base, level, "standardized_collapsed"
                return cph, base, level

        # ---- L3, L4, L5: client-free ----
        for level in (3, 4, 5):
            fields = _KEY_FIELDS_BY_LEVEL[level]
            key = tuple(
                source if f == "Source" else
                segment if f == "Segment" else
                review_case if f == "Review_Case" else
                coding_type
                for f in fields
            )
            bucket = self._noclient_indexes[level].get(key)
            if bucket:
                cph = _avg([b[0] for b in bucket])
                base = _avg_baseline([b[1] for b in bucket])
                if return_subtype:
                    return cph, base, level, "standardized_collapsed"
                return cph, base, level

        # ---- No L0-L5 match: UNRESOLVED (never the portfolio actual) ----
        if return_subtype:
            return None, None, None, None
        return None, None, None

    def resolve(
        self,
        client: str,
        source: str,
        segment: str,
        review_case: str,
        coding_type: str,
    ) -> dict:
        """Authoritative dict-shaped resolution result.

        Resolved:   {"goal": float, "baseline": float, "matchLevel": 0-5,
                     "matchStatus": "DIRECT"|"PARTIAL",
                     "matchSource": grain label, "matchSubtype": str,
                     "isResolved": True}
        Unresolved: {"goal": None, "baseline": None, "matchLevel": None,
                     "matchStatus": "UNRESOLVED", "matchSource": None,
                     "matchSubtype": None, "isResolved": False}
        """
        goal, baseline, level, subtype = self.lookup(
            client, source, segment, review_case, coding_type,
            return_subtype=True,
        )
        if level is None:
            return {
                "goal": None, "baseline": None, "matchLevel": None,
                "matchStatus": MATCH_STATUS_UNRESOLVED,
                "matchSource": None, "matchSubtype": None,
                "isResolved": False,
            }
        return {
            "goal": goal, "baseline": baseline, "matchLevel": level,
            "matchStatus": (MATCH_STATUS_DIRECT if level == 0
                            else MATCH_STATUS_PARTIAL),
            "matchSource": match_level_label(level),
            "matchSubtype": subtype,
            "isResolved": True,
        }


def build_resolver(goals: list[dict], portfolio_actual_cph: float = 0.0,
                   mapping: dict | None = None) -> CphResolver:
    """Phase 3.3: optional `mapping` (from `client_mapping.load_mapping`)
    enables Client normalization on both sides at lookup. When None,
    the resolver behaves as Phase 1 (raw-only, no normalization).

    `portfolio_actual_cph` is stored as a DIAGNOSTIC attribute only —
    it no longer participates in resolution (the former L6 fallback).
    """
    return CphResolver(goals, portfolio_actual_cph, mapping=mapping)


def match_level_label(level: int | None) -> str:
    if level is None:
        return "UNRESOLVED"
    return {
        0: "DIRECT",
        1: "FALLBACK_DROP_CT",
        2: "FALLBACK_DROP_CT_RC",
        3: "FALLBACK_DROP_CLIENT",
        4: "FALLBACK_DROP_CLIENT_CT",
        5: "FALLBACK_DROP_CLIENT_CT_RC",
    }.get(level, f"LEVEL_{level}")


#: Match levels whose key still contains `Coding_Type` — L0 (direct) and L3
#: (drops Client, keeps the type). Every other level averages ACROSS coding
#: types, so the goal it returns is not a goal for any one type.
TYPE_PRESERVING_MATCH_LEVELS = frozenset({0, 3})


#: The ONLY match levels a TYPE-LEVEL PLANNING number may be built on, in the
#: order they are tried. L0 is the exact key; L3 drops Client but retains
#: Source × Segment × Review_Case × Coding_Type. Everything else averages
#: ACROSS coding types, so it is not a rate for the type being planned.
STRICT_TYPE_PLANNING_LEVELS: tuple[int, ...] = (0, 3)

#: Provenance stamped on a number the strict resolver refused to underwrite.
#: Rendered verbatim where an existing surface still needs the generic figure.
TYPE_DROPPED_PROVENANCE = "TYPE_DROPPED / unsupported for type-level planning"

#: Reasons a strict resolution can fail.
STRICT_UNSUPPORTED_NO_GOAL = "no_type_goal_at_L0_or_L3"


def resolve_type_goal_strict(resolver, client, source, segment,
                             review_case, coding_type) -> dict:
    """The ONE strict type-goal contract for capacity and goal-rate DOH.

    Tries L0 (exact) and then L3 (drop Client, retain
    Source × Segment × Review_Case × Coding_Type) — and NOTHING ELSE. A goal
    reached by dropping `Coding_Type` (L1/L2/L4/L5) is an average across types;
    using it to cost one type's demand would attribute another type's
    productivity to this one and make an incomplete requirement look complete.

    `review_case` MUST be the commitment row's RAW AUTHORED `Program_Bucket`
    cell. The goal sheet's `Review_Case` vocabulary
    ({Chart_Review, IOA, HCR, Housecalls, RADV}) IS that column — it is not the
    workbook's `Review_Type` column, and it is not the canonicalized bucket.
    `client_pulse.program_bucket_normalization` collapses `HCR -> Chart_Review`
    and upper-cases `Housecalls -> HOUSECALLS`; keying off it silently borrows
    Chart_Review goals for 48 MRM rows and loses 3 more, costing 1,329,741
    charts of coverage. Measured coverage by key choice: raw `Program_Bucket`
    99.75% · canonicalized bucket 91.84% · `Review_Type` 33.10%.

    Returns a dict — never raises, never substitutes a number:
      goal          float, or None when unsupported
      baseline      float, or None
      matchLevel    0 or 3, or None
      matchSource   grain label, or None
      isSupported   True only when a type-preserving goal was found
      provenance    human-readable basis, or TYPE_DROPPED_PROVENANCE
      reason        "" when supported, else STRICT_UNSUPPORTED_*
      genericLevel  the level the GENERIC resolver would have returned, for
                    disclosure — this is what the strict rule refused, and it
                    is reported so a reader can see that a number existed and
                    was deliberately not used. Never a value to fall back on.
    """
    generic_level = None
    if resolver is not None:
        _g, _b, generic_level = resolver.lookup(
            client, source, segment, review_case, coding_type)

    if resolver is not None:
        for level in STRICT_TYPE_PLANNING_LEVELS:
            goal, baseline = resolver.lookup_at_level(
                level, client, source, segment, review_case, coding_type)
            if goal is not None:
                grain = " × ".join(_KEY_FIELDS_BY_LEVEL[level])
                return {
                    "goal": goal, "baseline": baseline,
                    "matchLevel": level,
                    "matchSource": grain,
                    "isSupported": True,
                    "provenance": f"{match_level_label(level)} ({grain})",
                    "reason": "",
                    "genericLevel": generic_level,
                }
    return {
        "goal": None, "baseline": None, "matchLevel": None,
        "matchSource": None, "isSupported": False,
        "provenance": TYPE_DROPPED_PROVENANCE,
        "reason": STRICT_UNSUPPORTED_NO_GOAL,
        "genericLevel": generic_level,
    }


def match_level_preserves_coding_type(level: int | None) -> bool:
    """True when a goal resolved at `level` is still type-specific.

    A goal reached by dropping `Coding_Type` remains publishable as a number
    with its provenance shown, but it cannot underwrite a type-level
    performance verdict — that would attribute an average across types to one
    type. UNRESOLVED (None) is not type-preserving either.
    """
    return level in TYPE_PRESERVING_MATCH_LEVELS


def classify_match_level(level: int | None) -> str:
    """Bucket a match level into the authoritative coverage vocabulary:
    'direct' (L0) · 'partial' (L1-L5) · 'unresolved' (None)."""
    if level is None:
        return "unresolved"
    return "direct" if level == 0 else "partial"


# ============================================================================
# QA goal loader + resolver (Phase 3)
# ============================================================================
# The QA_CPH_Goals sheet is a flat 2D table at (QA_Bucket × Review_Type)
# granularity — no client / source / segment dimensions exist. So a separate
# loader + resolver pair lives here. The resolver emits the same level
# vocabulary the coder resolver uses (0 direct · 1 partial · None
# unresolved), so the UI treatment (plain · dotted · muted dash) and the
# Direct/Fallback/Unresolved badge work unchanged on QA cells.
#
# Levels:
#   0  direct match on (QA_Bucket, Review_Type)
#   1  drop Review_Type — average across all Review_Types in that QA_Bucket
#      (UI treats this as the partial-match bucket per the locked rule)
#   —  UNRESOLVED: no goal row for the bucket at all. The former level-6
#      "global QA fallback" was Hours-weighted ACTUAL QA CPH — realized
#      performance, not a target — and is no longer returned as a goal.
#      It survives only as the compute_portfolio_actual_qa_cph diagnostic.


def load_qa_goals(path: str | Path, sheet: str = SHEET_QA) -> list[dict]:
    """Read the QA_CPH_Goals sheet. Returns list of dicts, one per row.

    Required columns: QA_Bucket, Review_Type, CPH_Goal_2026.
    Optional: Baseline_CPH_2025 (defaults 0.0 if missing/blank).
    Rows missing a parseable CPH_Goal_2026 are skipped.
    """
    path = Path(path)
    wb = load_workbook(path, data_only=True, read_only=True)
    if sheet not in wb.sheetnames:
        raise ValueError(f"Sheet '{sheet}' not found in {path}; have {wb.sheetnames}")
    ws = wb[sheet]

    rows_iter = ws.iter_rows(values_only=True)
    header = next(rows_iter)
    if header is None:
        return []
    header = [str(h or "").strip() for h in header]

    missing = set(QA_REQUIRED_COLS) - set(header)
    if missing:
        raise ValueError(f"{path}:{sheet} missing required columns: {missing}")

    out: list[dict] = []
    for raw_row in rows_iter:
        if raw_row is None:
            continue
        rec = dict(zip(header, raw_row))
        cph_goal = rec.get("CPH_Goal_2026")
        if cph_goal is None or cph_goal == "":
            continue
        try:
            cph_goal = float(cph_goal)
        except (TypeError, ValueError):
            continue
        # D-35: same explicit-missingness rule as the coder sheet.
        baseline = rec.get("Baseline_CPH_2025")
        baseline = float(baseline) if _is_valid_baseline(baseline) else None
        out.append({
            "QA_Bucket": str(rec.get("QA_Bucket") or "").strip(),
            "Review_Type": str(rec.get("Review_Type") or "").strip(),
            "CPH_Goal_2026": cph_goal,
            "Baseline_CPH_2025": baseline,
        })
    wb.close()
    return out


def compute_portfolio_actual_qa_cph(rows: Iterable[dict]) -> float:
    """Hours-weighted portfolio ACTUAL QA CPH across in-scope QA actuals.

    DIAGNOSTIC ONLY — realized QA performance, not a target (former QA
    level-6 fallback; never returned as a goal).

    Each row is expected to carry a `_qa_hours` field set by the QA loader
    (Hours for CoderQA · Slice_Prod_Hours for Gamma — already unified on the
    way in). Falls back to 0.0 when no usable rows.
    """
    charts = 0.0
    hours = 0.0
    for r in rows:
        h = r.get("_qa_hours", 0) or 0
        if h <= 0:
            continue
        charts += r.get("Chart_Count", 0) or 0
        hours += h
    if hours <= 0:
        return 0.0
    return charts / hours


class QaCphResolver:
    """QA goal lookup at (QA_Bucket × Review_Type) with one fallback step.

    A miss past the bucket average is UNRESOLVED — `lookup()` returns
    `(None, None, None)`. `portfolio_actual_qa_cph` is diagnostic only.
    """

    def __init__(self, qa_goals: list[dict], portfolio_actual_qa_cph: float = 0.0):
        # Diagnostic only — actual-derived QA CPH (former level-6 value).
        self.portfolio_actual_qa_cph = portfolio_actual_qa_cph
        self._direct: dict[tuple, tuple[float, float]] = {}
        bucket_acc: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for g in qa_goals:
            key = (g["QA_Bucket"], g["Review_Type"])
            # First-write wins for direct lookup; duplicates would imply a
            # malformed sheet — log-noise problem, not a runtime crash.
            self._direct.setdefault(key, (g["CPH_Goal_2026"], g["Baseline_CPH_2025"]))
            bucket_acc[g["QA_Bucket"]].append((g["CPH_Goal_2026"], g["Baseline_CPH_2025"]))
        self._bucket_avg: dict[str, tuple[float, float]] = {
            b: (_avg([v[0] for v in vs]), _avg_baseline([v[1] for v in vs]))
            for b, vs in bucket_acc.items()
        }

    def lookup(self, qa_bucket: str, review_type: str):
        """Return (cph_goal, baseline_cph, match_level) — level in {0, 1}.
        UNRESOLVED (no goal row for the bucket) returns (None, None, None)."""
        direct = self._direct.get((qa_bucket, review_type))
        if direct is not None:
            return direct[0], direct[1], QA_MATCH_LEVEL_DIRECT
        bucket = self._bucket_avg.get(qa_bucket)
        if bucket is not None:
            return bucket[0], bucket[1], QA_MATCH_LEVEL_BUCKET
        return None, None, None


def build_qa_resolver(qa_goals: list[dict],
                      portfolio_actual_qa_cph: float = 0.0) -> QaCphResolver:
    return QaCphResolver(qa_goals, portfolio_actual_qa_cph)


def qa_match_level_label(level: int | None) -> str:
    if level is None:
        return "UNRESOLVED"
    return {
        0: "DIRECT",
        1: "FALLBACK_DROP_REVIEW_TYPE",
    }.get(level, f"LEVEL_{level}")


# ---------------------------------------------------------------------------
# Goal-integrity contract (supersedes D-31's L6-share warning): the shared
# goal-coverage vocabulary every aggregation must use. Simple-average
# resolver fallbacks (L1-L5) are ACCEPTED (DECISIONS D-04/D-31) but must
# never present as silent precision; UNRESOLVED exposure (no L0-L5 goal)
# is excluded from every goal blend/variance/status and surfaced as a DQ
# warning whenever it exceeds zero.
# Percentages here are FRACTIONS in [0, 1], weighted by productive
# minutes (never row counts); renderers format them as percents.
# ---------------------------------------------------------------------------
# Escalation threshold for MATERIAL unresolved exposure. Any unresolved
# share > 0 already warns; above this it escalates (severity ERROR).
UNRESOLVED_SHARE_ESCALATE_THRESHOLD = 0.05


def baseline_coverage_meta(baseline_minutes: float,
                           total_minutes: float) -> dict:
    """Authoritative BASELINE-coverage metadata (D-35).

    `baseline_minutes` = productive minutes whose resolution produced a
    VALID (positive, finite) 2025 baseline — the exact denominator every
    blendedBaseline uses. `total_minutes` = all positive productive
    minutes in the aggregate (the same exposure actual CPH is computed
    over), so the percentage answers "how much of what I am looking at
    actually has a baseline behind it".

    Deliberately independent of goal coverage: a FULL_DIRECT goal grain
    can still be NO_BASELINE_COVERAGE.
    """
    b = max(0.0, baseline_minutes or 0.0)
    t = max(0.0, total_minutes or 0.0)
    pct = (b / t) if t > 0 else 0.0
    if b <= 0:
        status = BASELINE_COVERAGE_NONE
    elif t > 0 and b >= t:
        status = BASELINE_COVERAGE_FULL
    else:
        status = BASELINE_COVERAGE_PARTIAL
    return {
        "baselineProductiveMinutes": b,
        "totalProductiveMinutes": t,
        "baselineCoveragePct": pct,
        "baselineCoverageStatus": status,
        "hasPartialBaselineCoverage": status == BASELINE_COVERAGE_PARTIAL,
        "hasNoBaselineCoverage": status == BASELINE_COVERAGE_NONE,
    }


def coverage_meta(direct_minutes: float, partial_minutes: float,
                  unresolved_minutes: float,
                  worst_resolved_level: int | None = None) -> dict:
    """Authoritative goal-coverage metadata from minutes split by match
    class. Single source of truth — renderers must consume this rather
    than rebuilding the arithmetic.

    Invariants (exact by construction):
      total = direct + partial + unresolved
      resolved = direct + partial
    """
    direct = max(0.0, direct_minutes or 0.0)
    partial = max(0.0, partial_minutes or 0.0)
    unresolved = max(0.0, unresolved_minutes or 0.0)
    resolved = direct + partial
    total = resolved + unresolved

    def _pct(x: float) -> float:
        return (x / total) if total > 0 else 0.0

    if resolved <= 0:
        status = COVERAGE_NONE
    elif unresolved > 0:
        status = COVERAGE_PARTIAL
    elif partial > 0:
        status = COVERAGE_FULL_WITH_FALLBACK
    else:
        status = COVERAGE_FULL_DIRECT

    return {
        "totalProductiveMinutes": total,
        "resolvedProductiveMinutes": resolved,
        "directProductiveMinutes": direct,
        "partialProductiveMinutes": partial,
        "unresolvedProductiveMinutes": unresolved,
        "resolvedPct": _pct(resolved),
        "directPct": _pct(direct),
        "partialPct": _pct(partial),
        "unresolvedPct": _pct(unresolved),
        "worstResolvedLevel": worst_resolved_level,
        "hasUnresolved": unresolved > 0,
        "goalCoverageStatus": status,
    }


def blend_goal_over_rows(rows: list[dict], resolver,
                         minutes_key: str = "Minutes") -> dict:
    """Minutes-weighted blended CPH goal over RESOLVED exposure only.

        blendedGoal     = Σ(goal × minutes | L0-L5) ÷ Σ(minutes | L0-L5)

        blendedBaseline = Σ(baseline × minutes | L0-L5 AND baseline > 0)
                          ÷ Σ(minutes           | L0-L5 AND baseline > 0)

    Unresolved rows contribute to coverage metadata but never to the
    numerator or denominator; zero resolved exposure → blendedGoal None
    (no substitute is invented). Rows with non-positive minutes are
    excluded entirely (same exposure basis as every actual-CPH blend).

    Goal and baseline resolution are NOT coextensive: `load_goals` drops
    rows with no parseable CPH_Goal_2026 but KEEPS rows whose blank
    Baseline_CPH_2025 coerces to 0.0 (29.5% of the live goal table). So
    the baseline blend carries its OWN denominator — baseline-bearing
    minutes only. Weighting it over the goal denominator would let
    zero-baseline minutes sit in the divisor contributing nothing to the
    numerator, deflating the baseline and OVERSTATING improvement-vs-
    baseline. This mirrors the locked fix already in
    compute_breakdown_metrics / compute_top5_by_group /
    _resolve_grain_cph / _compute_cph_vs_baseline_pct.
    (The reverse case — baseline present, goal absent — is structurally
    impossible: load_goals skips any row without a parseable goal.)
    """
    direct_m = partial_m = unresolved_m = 0.0
    goal_x_m = base_x_m = 0.0
    baseline_m = 0.0
    worst: int | None = None
    level_minutes: dict[int, float] = {}
    if resolver is not None:
        for r in rows:
            m = r.get(minutes_key, 0) or 0
            if m <= 0:
                continue
            g, b, lvl = resolver.lookup(
                r.get("Client", ""), r.get("Source", ""), r.get("Segment", ""),
                r.get("Review_Case", ""), r.get("Coding_Type", ""),
            )
            if lvl is None:
                unresolved_m += m
                continue
            if lvl == 0:
                direct_m += m
            else:
                partial_m += m
            level_minutes[lvl] = level_minutes.get(lvl, 0.0) + m
            goal_x_m += m * g
            # Baseline weighted ONLY over baseline-bearing minutes (see
            # docstring): a blank/zero Baseline_CPH_2025 adds nothing to the
            # numerator and must not sit in the denominator.
            if b and b > 0:
                base_x_m += m * b
                baseline_m += m
            if worst is None or lvl > worst:
                worst = lvl
    else:
        # No resolver at all — everything is unresolved exposure.
        unresolved_m = sum((r.get(minutes_key, 0) or 0) for r in rows
                           if (r.get(minutes_key, 0) or 0) > 0)

    cov = coverage_meta(direct_m, partial_m, unresolved_m, worst)
    resolved_m = cov["resolvedProductiveMinutes"]
    return {
        "blendedGoal": (goal_x_m / resolved_m) if resolved_m > 0 else None,
        "blendedBaseline": (base_x_m / baseline_m) if baseline_m > 0 else None,
        "weightedGoalSum": goal_x_m,
        "weightedBaselineSum": base_x_m,
        # Baseline exposure is disclosed separately from goal exposure —
        # the two denominators legitimately differ.
        "baselineProductiveMinutes": baseline_m,
        "baselineCoveragePct": ((baseline_m / cov["totalProductiveMinutes"])
                                if cov["totalProductiveMinutes"] > 0 else 0.0),
        # D-35 authoritative baseline-coverage block (separate vocabulary
        # from goal coverage — see baseline_coverage_meta).
        "baselineCoverage": baseline_coverage_meta(
            baseline_m, cov["totalProductiveMinutes"]),
        "levelMinutes": level_minutes,
        "coverage": cov,
    }


GOAL_MATCH_REPORT_FIELDS = [
    "Reporting_Date", "Month", "Quarter",
    "Client_Raw", "Client_Standardized",
    "Source", "Segment", "Review_Case", "Coding_Type",
    "Actual_Charts", "Productive_Minutes", "Actual_CPH",
    "Resolved_CPH_Goal", "Match_Status", "Match_Level", "Match_Source",
    "Classification", "Weighted_Goal_Contribution",
    "Included_In_Goal_Blend", "Exclusion_Reason",
]


def build_goal_match_rows(rows: list[dict], resolver) -> list[dict]:
    """Authoritative row-level goal-match export (goal_match_report.csv).

    One output row per actuals row. Governance: only client/grain fields
    already present on the aggregate actuals feed — no coder-level
    identifiers. Weighted_Goal_Contribution = goal × productive minutes
    for blend-included rows (the exact numerator term every aggregate
    blend sums); rows excluded from the blend carry an explicit
    Exclusion_Reason (`unresolved_goal` / `non_positive_minutes`).
    """
    out: list[dict] = []
    for r in rows:
        m = r.get("Minutes", 0) or 0
        d = (r.get("StatusDate") or "").strip()
        month = d[:7]
        try:
            quarter = f"{d[:4]}-Q{(int(d[5:7]) + 2) // 3}" if len(d) >= 7 else ""
        except ValueError:
            quarter = ""
        charts = r.get("Chart_Count", 0) or 0
        actual_cph = (charts / (m / 60.0)) if m > 0 else None
        res = (resolver.resolve(
            r.get("Client", ""), r.get("Source", ""), r.get("Segment", ""),
            r.get("Review_Case", ""), r.get("Coding_Type", ""))
            if resolver is not None else {
                "goal": None, "matchLevel": None,
                "matchStatus": MATCH_STATUS_UNRESOLVED,
                "matchSource": None, "isResolved": False})
        included = bool(res["isResolved"]) and m > 0
        if included:
            exclusion = ""
        elif m <= 0:
            exclusion = "non_positive_minutes"
        else:
            exclusion = "unresolved_goal"
        out.append({
            "Reporting_Date": d,
            "Month": month,
            "Quarter": quarter,
            "Client_Raw": r.get("Client", ""),
            "Client_Standardized": r.get("StandardizedClient", "") or r.get("Client", ""),
            "Source": r.get("Source", ""),
            "Segment": r.get("Segment", ""),
            "Review_Case": r.get("Review_Case", ""),
            "Coding_Type": r.get("Coding_Type", ""),
            "Actual_Charts": charts,
            "Productive_Minutes": m,
            "Actual_CPH": (round(actual_cph, 4) if actual_cph is not None else ""),
            "Resolved_CPH_Goal": (round(res["goal"], 4)
                                  if res["goal"] is not None else ""),
            "Match_Status": res["matchStatus"],
            "Match_Level": (res["matchLevel"]
                            if res["matchLevel"] is not None else ""),
            "Match_Source": res["matchSource"] or "",
            "Classification": classify_match_level(res["matchLevel"]),
            "Weighted_Goal_Contribution": (round(res["goal"] * m, 4)
                                           if included else ""),
            "Included_In_Goal_Blend": "Y" if included else "N",
            "Exclusion_Reason": exclusion,
        })
    return out


def unresolved_goal_report(rows: list[dict], resolver) -> dict:
    """Row-level unresolved-goal provenance for the orchestrator's DQ
    monitoring (replaces the retired L6-share warning). Minutes-weighted;
    always computed, regardless of threshold."""
    total_m = unresolved_m = direct_m = partial_m = 0.0
    n_rows = 0
    clients: set[str] = set()
    worst: int | None = None
    for r in rows:
        m = r.get("Minutes", 0) or 0
        if m <= 0:
            continue
        lvl = None
        if resolver is not None:
            _g, _b, lvl = resolver.lookup(
                r.get("Client", ""), r.get("Source", ""), r.get("Segment", ""),
                r.get("Review_Case", ""), r.get("Coding_Type", ""),
            )
        total_m += m
        if lvl is None:
            unresolved_m += m
            n_rows += 1
            clients.add((r.get("StandardizedClient") or r.get("Client") or "").strip()
                        or "<blank>")
        else:
            if lvl == 0:
                direct_m += m
            else:
                partial_m += m
            if worst is None or lvl > worst:
                worst = lvl
    return {
        "totalMinutes": total_m,
        "unresolvedMinutes": unresolved_m,
        "unresolvedPct": (unresolved_m / total_m) if total_m > 0 else 0.0,
        "unresolvedRowCount": n_rows,
        "impactedClients": sorted(clients),
        "worstResolvedLevel": worst,
        "directPct": (direct_m / total_m) if total_m > 0 else 0.0,
        "partialPct": (partial_m / total_m) if total_m > 0 else 0.0,
    }
