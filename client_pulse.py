"""Client Pulse + Key Accounts (Phase 4).

Sources (loaded by orchestrator and handed in pre-mapped):
  - Onshore_Commitments_v2.xlsx     → 15-col rebuilt commitments (scope §314-372)
  - Open_Inventory_MRM.csv          → coding inventory (latest snapshot, Onshore)
  - Daily_Onshore_2026.csv          → coding actuals (already used by Phase 1)
  - Client_Mapping.csv              → Is_Key_Account flag for Key Accounts selection

Two tabs share the same card structure (per scope §286 LOCKED). Only selection
logic differs:
  - Client Pulse:  At Risk + Behind always shown; fill remainder with top-N
                   Monitor by exposure; hard cap 12 cards (scope §288-294).
  - Key Accounts:  every client whose Group is flagged Is_Key_Account=Y in
                   Client_Mapping.csv. Always shown regardless of status.

`key_accounts.py` imports the shared helpers from this module and applies its
own selection. The two modules are split because the specification explicitly asks for
two modules; the substance (computation + rendering + CSS) lives here.

Locked scope decisions wired in:
  - Status × Inventory two badges (approach b — never collapsed): §301-306.
  - 5-tier status thresholds: §581-593.
  - Inventory Health 4-tier (DOH-driven): §602-608.
  - DOH at (Client × Segment × Program_Bucket); rollup = worst sub-row state.
  - Live ratio window selection (season age): §612-621.
  - "Awaiting Actuals" state for commitments that join to zero actuals: §358-365.
  - Pulse hard cap = 12: §294 / O25.
  - Card scope = card-per-client with nested Segment × Program_Bucket rows: O22.
  - Sort default = status-worst-first; same-tier sorted by
    Volume_Commitment × |diff| descending: §593.
  - 6.5h/day staffing reference (per VH 2026-04-26): card sub-rows surface QA
    capacity gaps without caveat — same constant used in QA tab.
  - % Improvement vs Baseline (Ask 2.B unparked): displayed on each nested row
    as (CPH_actual - Baseline_CPH_2025) / Baseline_CPH_2025.

This module exports:
  Loaders:        load_commitments, load_mrm_inventory
  Computation:    build_pulse_dashboard_data, build_key_accounts_dashboard_data
                  + helpers (status_for_diff, inventory_health_for_doh,
                  REVIEW_TYPE_TO_PROGRAM_BUCKET (the program-bucket rollup map),
                  live_ratio_window, compute_live_ratio,
                  select_pulse_cards, select_key_accounts_cards)
  Rendering:      PULSE_CSS, PULSE_TAB_BUTTON, KEY_ACCOUNTS_TAB_BUTTON,
                  PULSE_EXPAND_JS, render_pulse_tab_html,
                  render_key_accounts_tab_html
"""
from __future__ import annotations

import csv
import html as _html
import json
import math
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import canonical_numeric
from pathlib import Path

import Onshore_Monthly_Tracker as tracker
import business_days
import client_mapping
import coding_type as coding_type_map
import commitment_ids
import cph_goals

try:
    from openpyxl import load_workbook
except ImportError as e:
    raise ImportError(
        "openpyxl is required to read Onshore_Commitments_v2.xlsx. "
        "Install via: pip install openpyxl"
    ) from e


# ============================================================================
# CONSTANTS
# ============================================================================

CAPACITY_HOURS_PER_DAY = 6.5  # parity with qa_production (scope locked 2026-04-26)
PULSE_CARD_CAP = 12           # scope §294 / O25 LOCKED
SPARKLINE_DAYS = 7            # scope §663

# Trailing window, in BUSINESS days, for Client Pulse observed throughput —
# the DOH denominator and the card sparkline. Named because the label the page
# renders ("last 7 business days") and the window the code builds must move
# together; see `_seven_biz_days_back` and N-A1.
DOH_WINDOW_BDAYS = 7

# Per-season grain split: two commitment windows at the same
# (Source, Segment, Program_Bucket, Project_Year) whose Start AND Completion
# dates are each within this many days are treated as one season (almost
# certainly data dupes — e.g. a deadline keyed 2027-01-17 in one row and
# 2027-01-18 in another). Confirmed against the real Commitments file:
# the only genuine multi-season grain (OptumCare MCARE Chart_Review 2026)
# differs by 57 days at the start, well outside this tolerance, while the
# UHC C-S / UHC M-R / Centene dupes differ by ≤ 1 day. (Part A.)
SEASON_COLLAPSE_TOLERANCE_DAYS = 2

# Informational log of near-duplicate season windows collapsed during the
# most recent `build_all_cards` run (Part A). Populated by `_build_card` →
# `_canonical_season_windows`; cleared at the start of `build_all_cards`.
# Surfaced by the orchestrator (NOT routed to data_quality_warnings.csv, so
# the DQ-count gate stays stable — these are dedup notices, not warnings).
_SEASON_COLLAPSE_LOG: list[str] = []

# D-28 (v1.4 Loop A): the same-start window merge (D-20) is RETIRED. Windows
# are Review_Type-grained and deadlines stay distinct; what the merge papered
# over (program-level actuals that cannot be re-split by Review_Type) is now
# handled explicitly by the two-lane attribution in
# `_aggregate_actuals_to_grain` (measured-RT lane + pooled pro-rata lane,
# D-29). Two explicit display-aggregation rules remain, both logged to
# `_WINDOW_AGGREGATION_LOG`:
#   samewindow_multi_rawclient — >1 raw commitment row (distinct raw Client
#       and/or file row) shares one calculation window after client
#       standardization (e.g. Elevance + Elevance Host OOA, identical
#       window); volumes sum, Commitment_Row_ID provenance retained.
#   same_rt_neardup_collapse   — the ≤2d near-dup collapse, now narrowed to
#       windows of the SAME Review_Type (cross-RT windows never collapse).
# Cleared at the start of `build_all_cards`; surfaced by the orchestrator.
_WINDOW_AGGREGATION_LOG: list[dict] = []

# D-29 allocation provenance: one entry per (client, window) with measured /
# allocated / late-tail charts, the pro-rata vs earliest-deadline-first
# (EDF) shadow status, and the split-sensitive flag. Written to
# commitment_allocation.csv by the orchestrator. Cleared per build.
_ALLOCATION_LOG: list[dict] = []

# D-42 (O-L): per-(client, seg, pb) inventory-DOH provenance. Proves the
# numerator and the throughput denominator are measured at the SAME ownership
# grain, and records what the pre-D-42 single-owner-window denominator would
# have produced so the correction is auditable rather than asserted. Written
# to inventory_doh_validation.csv by the orchestrator. Cleared per build.
_INVENTORY_DOH_LOG: list[dict] = []
#: D5 — cards whose Coding Type queues are shared across parent windows.
_TYPE_INVENTORY_SHARE_LOG: list[dict] = []

#: Inventory rows whose authored `Source` has no lane in the actuals /
#: commitment vocabulary (today: `AIE`, 626,156 open units). Published as an
#: explicit unresolved state — never mapped onto MRM, never dropped, and never
#: allowed to suppress the MRM rows that resolve correctly beside them.
_INVENTORY_UNRESOLVED_SOURCE_LOG: list[dict] = []

#: Authored inventory grains that matched no commitment child. Real open work
#: with nothing committed against it — reported, never absorbed by a
#: neighbouring queue and never silently dropped.
_INVENTORY_UNOWNED_LOG: list[dict] = []
INVENTORY_DOH_FIELDS = [
    "Inventory_Ownership_Key", "Inventory_Numerator_Grain",
    "Client", "Source", "Segment", "Program_Bucket",
    "Throughput_Window_Count", "Throughput_Row_Count",
    "Combined_Throughput", "Owner_Window_Throughput", "Business_Days",
    # D-44 artifact grain safety: `Inventory_Units` is populated ONLY on the
    # CANONICAL row for an ownership key, so summing the column can never
    # over-count a shared program numerator. Evidence rows carry the same
    # value in `Evidence_Inventory_Units`, which is deliberately a DIFFERENT
    # column name so it cannot be aggregated by accident.
    "Row_Role", "Canonical_Source",
    "Inventory_Units", "Evidence_Inventory_Units",
    "Calculated_DOH", "Previous_Fragmented_DOH",
    "Difference", "Calculated_State", "Previous_Fragmented_State",
    "Owner_Window", "Ownership_Status",
    # Wave 3: the parent numerator is proved to be the Σ of the type-grain
    # numerators, and the parent DOH is proved to be RECOMPUTED from the
    # parent numerator over the parent's own combined throughput — never an
    # average of the child DOHs. Averaging ratios across types would weight
    # a 200-chart type the same as a 200,000-chart one.
    "Type_Grain_Inventory_Units", "Type_Grain_Coding_Types",
    "Type_Grain_Reconciles", "Parent_DOH_Derivation",
    # §D conservation (D-105.10). Populated ONLY on `CONSERVATION` rows and
    # deliberately a column of its own: `Inventory_Units` is bound by OL.17
    # to sum to the authoritative program total across every row, so putting
    # a reconciliation total there would break the very invariant these rows
    # exist to evidence.
    "Reconciliation_Units",
]
# D-44 row roles. CANONICAL rows are the authoritative inventory record for an
# ownership key — exactly one per key. EVIDENCE rows carry per-Source
# throughput detail for the ambiguous case and never restate the numerator in
# a summable column.
#: §D feed-conservation rows. A THIRD role, distinct from CANONICAL and
#: EVIDENCE, so every existing gate that filters on either is unaffected and
#: no aggregate over the inventory columns can pick these up.
DOH_ROW_CONSERVATION = "CONSERVATION"

DOH_ROW_CANONICAL = "CANONICAL"
DOH_ROW_EVIDENCE = "EVIDENCE"
# Ownership statuses. The numerator grain is PROVEN from the feed itself
# (`_index_inventory_by_grain` sums to (StandardizedClient, Segment,
# Program_Bucket) and carries no window dimension), so program-level ownership
# is never a guess. The remaining honest-unknown is Source.
DOH_OWNERSHIP_PROGRAM = "PROGRAM_LEVEL_NUMERATOR"
DOH_OWNERSHIP_SINGLE = "SINGLE_WINDOW_NUMERATOR"
DOH_OWNERSHIP_SOURCE_AMBIGUOUS = "AMBIGUOUS_SOURCE_SPLIT_SUPPRESSED"

# ---------------------------------------------------------------------------
# §D — inventory ownership at the feed's AUTHORED grain (D-105)
# ---------------------------------------------------------------------------
#: Sources the inventory feed can speak about: `INVENTORY_REACHABLE_SOURCES`.
#: It is DEFINED beside `SOURCE_CANONICAL` below and derived from it (D-111),
#: because the two were once maintained independently and diverged: this
#: constant was pinned to `{"MRM"}` on the observation that the 2026-08
#: snapshot of `Open_Inventory_MRM.csv` authored only `MRM` and `AIE`, so the
#: first production snapshot that authored `Episource` rows raised an
#: `inventory_source_unresolved` warning against a Source the actuals and
#: commitment feeds have always carried. A commitment whose Source is not in
#: the governed vocabulary is UNREACHABLE by this feed — which is a different
#: statement from "has no queue", and must render as such rather than as zero.

#: Inventory `Source` values with no counterpart in the actuals/commitment
#: vocabulary. VH has not approved a mapping, and inventing `AIE -> MRM` would
#: silently move 626,156 units into a lane that did not produce them. They are
#: preserved as an explicit unresolved state and reported; crucially this must
#: NOT block the MRM rows that resolve perfectly well beside them.
INVENTORY_SOURCE_UNRESOLVED = "UNRESOLVED_INVENTORY_SOURCE"

#: (canonical Program_Bucket, inventory Review_Type) -> the commitment
#: Review_Type codes that may own that queue.
#:
#: WHY A TABLE AND NOT A MAPPING FUNCTION. The two vocabularies are not two
#: spellings of one thing. Inventory tags every Chart_Review row as `PHY` or
#: `HCR`; commitments carry `CR` (generic, untagged chart review — the pooled
#: lane) alongside a specific `PHY`. So `PHY` inventory legitimately belongs to
#: EITHER a `CR` commitment child or a `PHY` one, and that is an ownership
#: ruling, not a rename. `HCR` is deliberately its own entry: it is a distinct
#: Review_Type on both sides and must never be blended into the CR child — on
#: the live Elevance witness that is 323 units that would otherwise contaminate
#: a 28,885-unit queue.
#:
#: A (bucket, review type) pair absent from this table is UNOWNED — reported,
#: never quietly attached to whichever child happens to be nearby.
INVENTORY_OWNERSHIP_BRIDGE: dict[tuple[str, str], tuple[str, ...]] = {
    ("Chart_Review", "PHY"):        ("CR", "PHY"),
    ("Chart_Review", "HCR"):        ("HCR",),
    ("IOA", "IOA"):                 ("IOA",),
    ("HOUSECALLS", "Housecalls"):   ("Housecalls",),
    ("RADV", "RADV"):               ("RADV",),
}

#: Ownership outcomes carried on a type child.
INV_OWN_MATCHED = "MATCHED_AUTHORED_GRAIN"
INV_OWN_UNOWNED_GRAIN = "UNOWNED_INVENTORY_GRAIN"
INV_OWN_SOURCE_UNREACHABLE = "SOURCE_NOT_IN_INVENTORY_FEED"
INV_OWN_NOT_ELECTED = "NOT_THE_ELECTED_ACTIVE_OWNER"

#: At-goal DOH refusal state. CPH alone supplies no calendar-day denominator:
#: without recent productive HOURS for the type there is nothing to hold
#: constant, and substituting 6.5 h for one coder would publish single-coder
#: workdays under the name of operational days-on-hand.
DOH_CANNOT_EVALUATE_NO_HOURS = "Cannot evaluate — no recent productive hours"
DOH_OWNERSHIP_NO_INVENTORY = "NO_INVENTORY_RECORD"
DOH_OWNERSHIP_NO_THROUGHPUT = "NO_ELIGIBLE_THROUGHPUT"

# Schedule-lifecycle status labels (Part B). Independent of the pace-badge
# STATUS_* tiers above; rendered in the new "Status" column. Missing /
# unparseable window dates render SCHEDULE_UNKNOWN ("—").
SCHEDULE_NOT_STARTED = "Not Started"
SCHEDULE_IN_PROGRESS = "In Progress"
SCHEDULE_COMPLETED   = "Completed"
SCHEDULE_UNKNOWN     = "—"

# Evidence-based project-start contract. The commitment date remains a
# planning reference; it is never proof that production began.
START_SOURCE_ACTUAL = "ACTUAL_PRODUCTION"
START_SOURCE_COMMITMENT = "COMMITMENT_FALLBACK"
START_SOURCE_UNAVAILABLE = "NO_START_DATE_AVAILABLE"
PROJECT_START_STARTED = "STARTED"
PROJECT_START_NOT_STARTED = "NOT_STARTED"

# Optional row-classification fields are absent from the current daily CSV,
# but some upstream extracts/tests carry them. Positive charts/minutes alone
# must not allow a subtotal, plan, forecast, goal, or placeholder row to prove
# an operational start.
_PRODUCTION_RECORD_TYPE_FIELDS = (
    "Record_Type", "RecordType", "Row_Type", "RowType", "Data_Type",
    "Activity_Type", "ActivityType",
)
_NON_PRODUCTION_RECORD_TYPES = {
    "subtotal", "total", "placeholder", "forecast", "goal", "goalonly",
    "planned", "plan", "commitment", "nonproduction",
}

# Deliberately NOT the pace STATUS_COLOR palette (scope: "do not reuse the
# pace STATUS_COLOR palette to avoid visual confusion"). Neutral grey /
# blue / green lifecycle chips.
SCHEDULE_STATUS_COLOR: dict[str, str] = {
    SCHEDULE_NOT_STARTED: "#6B7280",  # slate grey — not yet open (distinct from
                                      # the pace "Awaiting Actuals" #7D7F81 grey)
    SCHEDULE_IN_PROGRESS: "#2F6FED",  # blue  — open, season running
    SCHEDULE_COMPLETED:   "#3F8F4F",  # green — past deadline
    SCHEDULE_UNKNOWN:     "#B6B8BA",  # light grey — undated
}

# Expansion-row schedule-band ordering (readability refinement, 2026-06-22).
# Leadership reads active work first; finished seasons sink to the bottom so
# they don't dominate the view. Within each band the LOCKED Decision-9 order
# (Source → pace-status-worst → exposure) is preserved unchanged. Refines
# scope §593 / O20 / Phase-8 Decision 9 (which had no schedule-status term) —
# pending VH ratification.
SCHEDULE_BAND_RANK: dict[str, int] = {
    SCHEDULE_IN_PROGRESS: 0,   # active — needs attention now
    SCHEDULE_NOT_STARTED: 1,   # upcoming
    SCHEDULE_UNKNOWN:     2,   # undated / awaiting
    SCHEDULE_COMPLETED:   3,   # finished — historical, sinks to bottom
}

# Authoritative Program_Bucket vocabulary and Review_Type rollup (scope
# §332-340 LOCKED). This is intentionally the ONE alias table for commitments,
# coding actuals, inventory, O-G, and Inventory Misses. The normalized-key
# entries make casing/whitespace harmless; the two legacy exact-spelling entries
# preserve compatibility for callers that still use `.get()` directly.
#
# Deliberate non-aliases:
#   * CR is a generic actuals Review_Type allocation marker, not a program.
#   * PAF is a workflow/Program value observed beside Program_Bucket=IOA.
#   * RACCR is explicitly distinct from RADV (O33).
#   * ACARADV / MARADVRET / HOUSECALL have no approved repository contract.
PROGRAM_BUCKET_CANONICAL_MAP: dict[str, str] = {
    "PHY":          "Chart_Review",
    "HCR":          "Chart_Review",
    "CHART_REVIEW": "Chart_Review",
    "CHARTREVIEW":  "Chart_Review",
    "Chart_Review": "Chart_Review",  # legacy exact lookup compatibility
    "IOA":          "IOA",
    "RADV":         "RADV",
    "RACCR":        "RACCR",
    "HOUSECALLS":   "HOUSECALLS",
    "Housecalls":   "HOUSECALLS",    # legacy exact lookup compatibility
    "SV":           "SV",
}

# Backward-compatible public name used across the existing codebase. It aliases
# the authoritative object above; it is not a second mapping.
REVIEW_TYPE_TO_PROGRAM_BUCKET = PROGRAM_BUCKET_CANONICAL_MAP


def program_bucket_normalization(value) -> dict:
    """Return canonical Program_Bucket plus auditable normalization metadata.

    Unknown nonblank values are normalized only for casing/whitespace
    (`" new program "` -> `"NEW_PROGRAM"`) and are never collapsed into a
    known program. Callers can use `known=False` to surface DQ without risking
    false cross-program matches.
    """
    raw = "" if value is None else str(value).strip()
    if not raw:
        return {
            "raw": "", "normalized_key": "", "canonical": "",
            "known": False, "source": "blank",
        }
    normalized_key = "_".join(raw.upper().split())
    canonical = PROGRAM_BUCKET_CANONICAL_MAP.get(normalized_key)
    if canonical is None:
        return {
            "raw": raw, "normalized_key": normalized_key,
            "canonical": normalized_key, "known": False,
            "source": "unknown_normalized",
        }
    canonical_key = "_".join(canonical.upper().split())
    return {
        "raw": raw, "normalized_key": normalized_key,
        "canonical": canonical, "known": True,
        "source": ("canonical" if normalized_key == canonical_key
                   else "known_alias"),
    }


def _canon_program_bucket(value) -> str:
    """Canonical Program_Bucket string; see `program_bucket_normalization`."""
    return program_bucket_normalization(value)["canonical"]

# Open_Inventory_MRM.csv carries the business-language Review_Type
# ("Physician" / "Hospital"). Translate to commitments' code-level
# vocabulary so the (Client × Segment × Program_Bucket) join lines up.
INVENTORY_REVIEW_TYPE_TO_CODE: dict[str, str] = {
    "Physician": "PHY",
    "Hospital":  "HCR",
    "IOA":        "IOA",
    "Housecalls": "HOUSECALLS",
    "RADV":       "RADV",
}

# D-29 (v1.4 Loop A): canonical Review_Type vocabulary for ACTUALS rows.
# Maps an actuals row's Review_Type tag onto the commitments vocabulary
# {PHY, HCR, IOA, RADV, HOUSECALLS}. A value of None means the row is
# UNTAGGED at the Review_Type grain ("CR" = generic Chart Review, ~81% of
# Chart_Review-bucket volume) — it cannot be measured to a single
# Review_Type window and enters the pooled pro-rata allocation lane.
# Unknown/blank tags also resolve to None (pooled) via .get().
# Gamma / inventory business vocabulary (Physician/Hospital) included so
# every feed converges on one canon.
ACTUALS_REVIEW_TYPE_CANON: dict[str, str | None] = {
    "PHY":         "PHY",
    "HCR":         "HCR",
    "IOA":         "IOA",
    "RADV":        "RADV",
    "HOUSECALLS":  "HOUSECALLS",
    "Housecalls":  "HOUSECALLS",
    "Physician":   "PHY",
    "Hospital":    "HCR",
    "CR":          None,  # generic Chart Review — pooled lane
}

# 5-tier status thresholds (scope §581-593 LOCKED).
# diff = pace_pct − time_pct; projected_total = volume_completed ×
# (working_days_total / working_days_elapsed). At Risk also fires when
# projected_total < 0.85 × commitment.
STATUS_AT_RISK_DIFF       = -0.20
STATUS_BEHIND_DIFF        = -0.10
STATUS_MONITOR_DIFF       = -0.03
STATUS_AHEAD_DIFF         =  0.05
STATUS_AT_RISK_PROJECTED  =  0.85

STATUS_AT_RISK   = "At Risk"
STATUS_BEHIND    = "Behind"
STATUS_MONITOR   = "Monitor"
STATUS_ON_TRACK  = "On Track"
STATUS_AHEAD     = "Ahead"
STATUS_AWAITING  = "Awaiting Actuals"
# D-30 (v1.4 Loop B): a window past its deadline with the committed volume
# fully delivered is DONE, not "Ahead" — pace-vs-time is meaningless once
# both are complete. Nested-row (window) grain only; card/group ladders are
# untouched (they aggregate in-flight + finished windows). Under-delivered
# past-deadline windows stay on the honest pace ladder.
STATUS_COMPLETED = "Completed"

STATUS_COLOR: dict[str, str] = {
    STATUS_AT_RISK:   "#7A1F0E",  # dark red
    STATUS_BEHIND:    "#FF612B",  # red
    STATUS_MONITOR:   "#E4780C",  # orange
    STATUS_ON_TRACK:  "#15A796",  # green
    STATUS_AHEAD:     "#0E7A6E",  # dark green
    STATUS_AWAITING:  "#7D7F81",  # neutral grey
    STATUS_COMPLETED: "#566B73",  # slate blue-grey — neutral "done", deliberately
                                  # NOT the schedule chip's green (#3F8F4F) so the
                                  # palettes stay disjoint (gate 11.C)
}

# Sort rank: lower = worst-first. Drives card ordering on both tabs.
STATUS_SORT_RANK: dict[str, int] = {
    STATUS_AT_RISK:   0,
    STATUS_BEHIND:    1,
    STATUS_MONITOR:   2,
    STATUS_ON_TRACK:  3,
    STATUS_AHEAD:     4,
    STATUS_AWAITING:  5,  # no signal to act on
    STATUS_COMPLETED: 6,  # D-30: done — nothing to act on, sinks last
}

# Phase 5.5 P3 — chip severity for "sub-clients flagged" worst-of-chip.
# Distinct from STATUS_SORT_RANK because the chip cares about CONCERN level,
# not operational sort priority. Awaiting Actuals sits between On Track and
# Monitor (mild concern — the absence of data is a yellow flag, not a red one).
# Ahead and On Track share severity 0 so a Group=Ahead with sub=On Track
# does NOT fire a chip — both are positive states.
# A sub fires the chip when CHIP_SEVERITY[sub] > CHIP_SEVERITY[group].
CHIP_SEVERITY: dict[str, int] = {
    STATUS_COMPLETED: 0,  # D-30: delivered in full — zero concern
    STATUS_AHEAD:    0,
    STATUS_ON_TRACK: 0,
    STATUS_AWAITING: 1,
    STATUS_MONITOR:  2,
    STATUS_BEHIND:   3,
    STATUS_AT_RISK:  4,
}

# Inventory Health 4-tier (scope §602-608 LOCKED).
INV_HEALTHY    = "Healthy"
INV_TIGHT      = "Tight"
INV_EMPTY      = "Empty"
INV_EXCESSIVE  = "Excessive"
INV_NA         = "N/A"  # no inventory data at this grain

INV_COLOR: dict[str, str] = {
    INV_HEALTHY:    "#15A796",  # green
    INV_TIGHT:      "#E4780C",  # orange
    INV_EMPTY:      "#FF612B",  # red
    INV_EXCESSIVE:  "#E4B300",  # yellow (warning, not critical)
    INV_NA:         "#7D7F81",  # neutral grey
}

# Worst-first ordering for card-level rollup (scope §610 LOCKED):
#   Empty > Tight > Excessive > Healthy   (Empty wins at the rollup)
INV_ROLLUP_RANK: dict[str, int] = {
    INV_EMPTY:     0,
    INV_TIGHT:     1,
    INV_EXCESSIVE: 2,
    INV_HEALTHY:   3,
    INV_NA:        4,
}

# Phase 8 — Source dimension on Pulse + Key Accounts.
#
# Canonical Source set is exactly {MRM, Gamma, Episource}. Drift halts gate
# 8.A — never silently extend. `SOURCE_SORT_RANK` is the Biz-oriented order
# Episource → MRM → Gamma (VH 2026-04-27); applies to within-card expansion
# row sorting (primary key, then existing pace-worst-first within Source).
# `SOURCE_COLOR` chip palette adopted after collision check vs status +
# inventory + Awaiting badges:
#   - MRM blue (#1E82CB) reuses the existing --blue var; distinct from all
#     status / inventory badges
#   - Episource purple (#7B3FBE) avoids the collision the original
#     Episource=green proposal had with Ahead / On Track / Healthy
#   - Gamma cyan (#00B5D8) clearly distinct from green / blue / purple
#   - MULTI charcoal (#4B4D4F, the existing --text-body var) distinct from
#     #7D7F81 (Awaiting Actuals + N/A inventory grey) so MULTI doesn't read
#     as a "no data" signal
SOURCE_CANONICAL = ("MRM", "Gamma", "Episource")
#: §D / D-111 — the ONE governed Source contract for inventory ownership.
#: Every consumer that decides whether an inventory row's `Source` resolves —
#: the `inventory_source_unresolved` DQ probe in `load_mrm_inventory`, the
#: authored-grain index (`_index_inventory_authored`), commitment-child
#: ownership (`inventory_owner_keys`), the source-split suppression in
#: `_build_nested_row` and the canonical-Source election in `_build_card` —
#: reads THIS set and nothing else. It is derived from `SOURCE_CANONICAL`, the
#: same vocabulary gate 8.A binds the live actuals and commitment Sources to,
#: so "no counterpart in the actuals/commitment source vocabulary" is a
#: statement about that vocabulary rather than about a second allowlist. A
#: Source outside it (`AIE`, a blank, an unknown spelling) is held as
#: `INVENTORY_SOURCE_UNRESOLVED`: never aliased, never dropped, never allowed
#: to suppress the rows that resolve. Admitting a new Source is a decision
#: record that widens `SOURCE_CANONICAL`, not an edit here.
INVENTORY_REACHABLE_SOURCES = frozenset(SOURCE_CANONICAL)
SOURCE_FILTER_OPTIONS = ("All sources", "MRM", "Episource", "Gamma")
SOURCE_SORT_RANK: dict[str, int] = {
    "Episource": 0,
    "MRM":       1,
    "Gamma":     2,
}
SOURCE_COLOR: dict[str, str] = {
    "MRM":       "#1E82CB",   # blue — reuses existing --blue
    "Episource": "#7B3FBE",   # purple — distinct from all status/inventory
    "Gamma":     "#00B5D8",   # cyan
}
SOURCE_MULTI_LABEL = "MULTI"
SOURCE_MULTI_COLOR = "#4B4D4F"  # charcoal — distinct from #7D7F81 (Awaiting / N/A)
SOURCE_INVENTORY_NA_TOOLTIP = "Inventory not Source-attributed in current data"

# D-30 (v1.4 Loop B): the open-inventory feed carries no trusted Review_Type
# grain, so the owner window's Review_Type sibling rows display ONE shared
# program-level inventory/DOH value. This tooltip marks the repeat.
# D-42: the sharing scope widened from "Review Type rows of this window" to
# every window that drains the same program-level queue, because the DOH
# denominator now combines their throughput. The tooltip states the scope that
# is actually being measured.
SHARED_INVENTORY_TOOLTIP_D42 = (
    "Program-level inventory — one open queue shared across every Review Type "
    "and season window in this Segment × Program (the feed has no Review Type, "
    "season or deadline split). Days on Hand divides that shared queue by the "
    "COMBINED throughput of all of them.")
SHARED_INVENTORY_TOOLTIP = ("Program-level inventory — one open queue shared "
                            "across the Review Type rows of this window "
                            "(feed has no Review Type split)")

# D5 — the SAME contract one grain down. The inventory feed has no season,
# Review Type or deadline split at Coding Type grain either, so ONE type
# queue is shared by every parent window carrying that (Segment ×
# Program_Bucket × Coding Type). Before this, each of those windows displayed
# the whole queue as its own: one 47,436-unit 2TARGET queue appeared on four
# parent rows, and the page summed to 3,717,049 units against a feed total of
# 1,338,102 — a 2.96x overstatement of exactly the number a leader reads to
# judge whether a queue is under control.
#
# The remedy is D-42's own, applied at the type grain rather than a second
# invented one: elect ONE canonical child per type-inventory grain, mark it
# shared, and have its siblings say the queue is shown elsewhere. A reader
# then learns one convention across both grains.
SHARED_TYPE_INVENTORY_TOOLTIP = (
    "Coding Type inventory — one open queue shared across every season and "
    "Review Type window carrying this Segment × Program × Coding Type (the "
    "feed has no season, Review Type or deadline split). Shown once here so "
    "the queue is represented exactly once on the page; Days on Hand divides "
    "it by this row's own throughput.")
TYPE_INVENTORY_ELSEWHERE_TOOLTIP = (
    "This Coding Type's open queue is one shared queue, displayed on the "
    "most-active window for this Segment × Program × Coding Type so it is "
    "counted exactly once. Repeating it here would multiply the same queue "
    "across sibling windows.")

#: `typeInventoryBasis` values. Each names WHY a child shows what it shows.
TYPE_INV_BASIS_GRAIN      = "coding_type_grain"
TYPE_INV_BASIS_NO_FEED    = "no_coding_type_dimension_in_feed"
TYPE_INV_BASIS_NO_OPEN    = "no_open_inventory_at_this_type"
TYPE_INV_BASIS_ELSEWHERE  = "shared_queue_displayed_on_owner_row"

# Live ratio window selection (scope §616-619 LOCKED).
LIVE_RATIO_WINDOWS = ("season-to-date", "trailing-30", "90-day-rolling")

# Phase 6 (b) — early-season suffix on the Forecast (Status) badge. Trigger is
# portfolio-level commitment-weighted age; when below threshold, every Forecast
# badge on Pulse + KA Group + KA expansion sub-rows gets the suffix appended,
# EXCEPT Awaiting Actuals (no Forecast meaningful when no actuals — suffix is
# misleading). Threshold mirrors the Phase 5 O32 season-age caveat (Decision #4).
EARLY_SEASON_AGE_THRESHOLD = 0.20             # strict less-than fires the suffix
EARLY_SEASON_FORECAST_SUFFIX = " · early-season ±10%"


def compute_commitment_weighted_age(cards: list[dict] | None) -> float | None:
    """Phase 6 (b) helper — commitment-weighted average of
    `workingDaysElapsed / workingDaysTotal` across pulse cards, weighted by
    `commitmentOnshore`.

    Phase 5 Decision #4 motivated this: commitments span 10-month windows
    ending Q1 2027, so the volatility caveat is about commitment-season age,
    not current-month progression. The same fraction drives both the Phase 5
    O32 caveat and the Phase 6 (b) Forecast-badge suffix.

    Returns None when no cards have positive commitment + working days
    (caller decides fallback). The exec_summary callsite falls back to
    current-month progression for legacy entry points.
    """
    weighted_num = 0.0
    weighted_den = 0.0
    for c in cards or []:
        wt_total = c.get("workingDaysTotal", 0) or 0
        wt_elap = c.get("workingDaysElapsed", 0) or 0
        wt = c.get("commitmentOnshore", 0) or 0
        if wt_total > 0 and wt > 0:
            weighted_num += wt * (wt_elap / wt_total)
            weighted_den += wt
    if weighted_den > 0:
        return weighted_num / weighted_den
    return None


def build_mapped_clients_blob(mapping: dict | None) -> dict[str, str]:
    """Phase 6 (c) — return the lowercase-key → canonical-value mapping
    consumed by the empty-state hint JS.

    Refinement 1: blob covers `StandardizedClient ∪ Group`, deduped, lowercase.
    The existing filter matches StandardizedClient OR Group per Phase 5.5's
    `data-filter-key`; the blob mirrors that union so the hint doesn't
    mis-fire on Group queries.

    Refinement 2: each key (lowercase) maps to the CANONICAL capitalization
    so the hint can render `'Atrius Health'` instead of echoing the user's
    `'atrius health'` lowercase input.

    On collision (two distinct StandardizedClient/Group sources collapse to
    the same lowercase key — e.g., a Group named "Aetna" and a Standardized
    Client also named "Aetna"), the first-wins policy is fine because both
    map to the same canonical capitalization in current data. Singleton
    Groups appear once.

    Mapping = output of `client_mapping.load_mapping(...)`. When None,
    returns an empty dict (legacy entry point preserves no-blob behavior).
    """
    blob: dict[str, str] = {}
    if not mapping:
        return blob
    for entry in mapping.values():
        for canonical in (entry.get("standardized") or "", entry.get("group") or ""):
            canonical = (canonical or "").strip()
            if not canonical:
                continue
            key = canonical.lower()
            if key not in blob:
                blob[key] = canonical
    return blob


def early_season_suffix_for_status(
    status: str, season_age_pct: float | None
) -> str:
    """Phase 6 (b) — return the Forecast-badge suffix when the portfolio is in
    early-season volatility AND the badge label carries projection meaning.

    Awaiting Actuals returns "" (no Forecast meaningful when no actuals;
    suffix would mislead). Completed likewise returns "" (D-30: a finished
    window has no projection to qualify). All other 5-tier statuses (At Risk /
    Behind / Monitor / On Track / Ahead) get the suffix when
    `season_age_pct < EARLY_SEASON_AGE_THRESHOLD`. Strict less-than:
    exactly 0.20 returns "".
    """
    if status in (STATUS_AWAITING, STATUS_COMPLETED):
        return ""
    if season_age_pct is None:
        return ""
    if season_age_pct >= EARLY_SEASON_AGE_THRESHOLD:
        return ""
    return EARLY_SEASON_FORECAST_SUFFIX


# ============================================================================
# LOADERS
# ============================================================================

# CAP-WP0R-R1 / independent re-review finding 2: the PRODUCTION-consumed
# sheet, named once. The capture manifest derives its lineage contract from
# this constant and from COMMITMENT_REQUIRED_COLS below rather than restating
# a sheet assumption, so the governed lineage cannot describe a sheet the
# build never reads.
COMMITMENTS_SHEET = "Commitments"

COMMITMENT_REQUIRED_COLS = (
    "Volume_Source", "Client", "Segment", "Program_Bucket", "Review_Type",
    "Work_Function", "Project_Year", "Volume_Commitment", "Pct_Onshore",
    "Start_Date", "Completion_Deadline", "QA_Type", "PercentQA_Pct",
    "NPI_Flag", "Notes",
)


# Excel serial-date support (Part D). When a Commitments date cell is
# text/number formatted, openpyxl hands back the raw 1900-system serial
# instead of a datetime — confirmed bug: Centene MCARE Chart_Review shipped
# Start_Date "46235" / deadline "46387" (→ 2026-08-01 / 2026-12-31). The
# 1900 date system's historical leap-year bug means day 0 = 1899-12-30.
# We only convert serials in a plausible date range so a stray small integer
# is never silently read as a 1900s date.
_EXCEL_EPOCH = date(1899, 12, 30)
_EXCEL_SERIAL_MIN = 20000   # 1954-10-03 — below this is not a plausible date serial
_EXCEL_SERIAL_MAX = 80000   # 2119-09-25 — above this is not a plausible date serial


def _excel_serial_to_iso(value) -> str | None:
    """Convert an Excel 1900-system serial (int/float, or all-digit string)
    to ISO YYYY-MM-DD. Returns None when the value is not a plausible serial
    (out of range or non-numeric)."""
    try:
        days = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    if not (_EXCEL_SERIAL_MIN <= days <= _EXCEL_SERIAL_MAX):
        return None
    try:
        return (_EXCEL_EPOCH + timedelta(days=days)).strftime("%Y-%m-%d")
    except (OverflowError, ValueError):
        return None


def _to_iso(d) -> str | None:
    """Coerce a datetime/date/str/Excel-serial to ISO YYYY-MM-DD.

    Returns None on parse failure (the caller — `load_commitments` — logs a
    DQ warning for a non-empty value that fails to convert; an empty cell is
    a legitimate "no date" and yields None silently). Part D added Excel
    serial-number handling on top of the prior datetime/date/string paths.
    """
    if d is None or d == "":
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d")
    if isinstance(d, date):
        return d.strftime("%Y-%m-%d")
    # Numeric serial (cell stored as a number).
    if isinstance(d, (int, float)) and not isinstance(d, bool):
        return _excel_serial_to_iso(d)
    s = str(d).strip()
    if not s:
        return None
    # All-digit (optionally one decimal point) string → text-formatted serial.
    if s.replace(".", "", 1).isdigit():
        return _excel_serial_to_iso(s)
    # Fall back to the tolerant M/D/YY · ISO parser. It echoes its input
    # unchanged when it cannot parse, so a non-ISO echo means "unparseable".
    norm = tracker._normalize_status_date(s)
    if norm and len(norm) == 10 and norm[4] == "-" and norm[7] == "-":
        return norm
    return None


def parse_commitment_percentage(value) -> dict:
    """Parse a reference percentage into a 0..1 fraction with provenance.

    The live commitments workbook uses decimal fractions (0.25 = 25%). This
    parser also accepts whole-number and percent-string forms for source-DQ
    resilience. `Pct_Onshore` remains display-only under D-02 and never scales
    `Volume_Commitment`.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return {"value": None, "valid": False, "source": "missing",
                "error": "missing percentage"}
    raw = str(value).strip()
    has_pct = raw.endswith("%")
    numeric_text = raw[:-1].strip() if has_pct else raw
    try:
        numeric = float(numeric_text)
    except (TypeError, ValueError):
        return {"value": None, "valid": False, "source": "malformed",
                "error": f"malformed percentage {value!r}"}
    if not math.isfinite(numeric):
        return {"value": None, "valid": False, "source": "malformed",
                "error": f"non-finite percentage {value!r}"}
    if has_pct:
        fraction, source = numeric / 100.0, "percent_string"
    elif 0 <= numeric <= 1:
        fraction, source = numeric, "decimal_fraction"
    elif 1 < numeric <= 100:
        fraction, source = numeric / 100.0, "whole_number"
    else:
        return {"value": None, "valid": False, "source": "out_of_range",
                "error": f"percentage {value!r} is outside 0..100%"}
    if not 0 <= fraction <= 1:
        return {"value": None, "valid": False, "source": "out_of_range",
                "error": f"percentage {value!r} is outside 0..100%"}
    return {"value": fraction, "valid": True, "source": source, "error": ""}


def load_commitments(
    path: str | Path,
    sheet: str = COMMITMENTS_SHEET,
    dq_warnings: list[dict] | None = None,
) -> list[dict]:
    """Read Onshore_Commitments_v2.xlsx Commitments sheet.

    EVERY row with a non-blank Client is loaded. There is no work-function
    filter: the source column named `Work_Function` does not carry a work
    function, it carries the committed CODING TYPE (`FTC`, `SLR`, `2TARGET`,
    `Informed_Audit`, `Encounter wise by Dx`, …). Filtering it to the literal
    string "Coding" kept 6 of 382 rows and discarded ~16.8M charts of
    committed volume; stamping the survivors `Work_Function = "Coding"`
    asserted a work function that had never been derived. Both are retired.

    Each row therefore carries THREE fields where it used to carry one:

      Coding_Type       canonical committed coding type (the source cell,
                        normalized through `coding_type.normalize_coding_type`
                        — authored spelling, aliases resolved)
      Coding_Type_Raw   the source cell verbatim, for lineage
      Work_Function     DERIVED centrally via `coding_type.work_function_for`;
                        `UNMAPPED` (never a silent "Coding") when the value is
                        blank or off the allowlist, with a DQ warning row

    QA / NPI still flow as DERIVED demand from these commitments; they do not
    have their own commitment rows.

    Pre-stamps each row with `_program_bucket_canon` (rollup of Review_Type
    via the shared `program_bucket_normalization` contract — used for the (Client × Segment ×
    Program_Bucket) nested-row grouping). The raw Program_Bucket field from
    the file is preserved as-is for diagnostics; in the current dataset they
    agree, but the canonical rollup is the source of truth.

    Onshore-volume convention (current): `Volume_Commitment` is keyed as the
    ONSHORE commitment directly — upstream inputs are onshore-only — so
    `_volume_onshore` equals `Volume_Commitment` with no scaling. `Pct_Onshore`
    is still parsed and stored on the row but is now informational/reference
    only (it no longer discounts the commitment). All downstream onshore
    aggregates (`commitmentOnshore`, pace %, status, projection, exposure)
    therefore reflect the raw onshore `Volume_Commitment`.
    """
    path = Path(path)
    wb = load_workbook(path, data_only=True, read_only=True)
    if sheet not in wb.sheetnames:
        raise ValueError(f"Sheet '{sheet}' not found in {path}; have {wb.sheetnames}")
    ws = wb[sheet]
    iter_rows = ws.iter_rows(values_only=True)
    header_row = next(iter_rows)
    header = [str(h or "").strip() for h in header_row]

    missing = set(COMMITMENT_REQUIRED_COLS) - set(header)
    if missing:
        raise ValueError(f"{path}:{sheet} missing required columns: {missing}")

    rows: list[dict] = []
    # D-28: Commitment_Row_ID — the workbook's own Row_ID column (see
    # commitment_ids), so deleting or re-sorting rows never renumbers the
    # commitments below them. Carried through window aggregation + allocation
    # provenance so no two source rows can ever collapse into one calculation
    # identity silently (CG.0). Blank / duplicate Row_IDs get a fallback ID and
    # a DQ warning.
    id_assigner = commitment_ids.CommitmentIdAssigner()
    for _sheet_row_idx, raw_row in enumerate(iter_rows, start=2):
        if raw_row is None:
            continue
        rec = dict(zip(header, raw_row))
        client = (str(rec.get("Client") or "").strip())
        if not client:
            continue
        _commitment_id = id_assigner.assign(
            rec.get(commitment_ids.ROW_ID_COLUMN), _sheet_row_idx)
        # The source `Work_Function` cell IS the committed coding type.
        ct_raw = rec.get("Work_Function")
        ct = coding_type_map.work_function_for(ct_raw)
        if not ct["mapped"] and dq_warnings is not None:
            dq_warnings.append(coding_type_map.dq_warning(
                Path(path).name,
                f"row {_sheet_row_idx} · {client} · "
                f"{(str(ct_raw or '').strip() or '(blank)')}",
                ct,
            ))
        volume_raw = rec.get("Volume_Commitment")
        try:
            volume = float(volume_raw or 0)
            volume_valid = math.isfinite(volume)
        except (TypeError, ValueError):
            volume = 0.0
            volume_valid = False
        if not volume_valid:
            volume = 0.0
            if dq_warnings is not None:
                dq_warnings.append({
                    "source_file": Path(path).name,
                    "check": "commitment_volume_invalid",
                    "key": f"row {_sheet_row_idx} · {client}",
                    "severity": "WARN",
                    "detail": f"Volume_Commitment={volume_raw!r} is not a finite number; "
                              "the row cannot create an inventory expectation",
                })
        pct_onshore_raw = rec.get("Pct_Onshore")
        pct_parse = parse_commitment_percentage(pct_onshore_raw)
        pct_onshore = pct_parse["value"] if pct_parse["valid"] else 0.0
        # Missing display-only percentages are aggregated once by the Inventory
        # Miss DQ analysis. Loader-level rows are reserved for malformed or
        # out-of-range nonblank values so the freshness banner is not flooded.
        if (not pct_parse["valid"] and pct_onshore_raw not in (None, "")
                and dq_warnings is not None):
            dq_warnings.append({
                "source_file": Path(path).name,
                "check": "commitment_percentage_invalid",
                "key": f"row {_sheet_row_idx} · {client}",
                "severity": "WARN",
                "detail": f"Pct_Onshore={pct_onshore_raw!r}: {pct_parse['error']}; "
                          "display metadata only under D-02",
            })
        # PercentQA_Pct uses the same authoritative percentage parser as every
        # other commitment percentage.  Keep raw/parse provenance so blank,
        # explicit zero, malformed, and out-of-range values remain distinct in
        # the downstream-demand DQ layer (never silently coerced or inherited).
        pct_qa_raw = rec.get("PercentQA_Pct")
        pct_qa_parse = parse_commitment_percentage(pct_qa_raw)
        pct_qa = pct_qa_parse["value"] if pct_qa_parse["valid"] else None
        if (not pct_qa_parse["valid"] and pct_qa_raw not in (None, "")
                and dq_warnings is not None):
            dq_warnings.append({
                "source_file": Path(path).name,
                "check": "commitment_percentqa_invalid",
                "key": f"row {_sheet_row_idx} · {client}",
                "severity": "WARN",
                "detail": f"PercentQA_Pct={pct_qa_raw!r}: "
                          f"{pct_qa_parse['error']}; downstream QA demand is "
                          "unresolved for this exact source row",
            })
        try:
            project_year = int(rec.get("Project_Year") or 0)
        except (TypeError, ValueError):
            project_year = 0
        review_type = (str(rec.get("Review_Type") or "").strip())
        program_bucket_raw = (str(rec.get("Program_Bucket") or "").strip())
        rt_norm = program_bucket_normalization(review_type)
        pb_norm = program_bucket_normalization(program_bucket_raw)
        if rt_norm["known"]:
            program_norm = rt_norm
            program_normalization_basis = "Review_Type"
        else:
            program_norm = pb_norm
            program_normalization_basis = "Program_Bucket"
        program_bucket_canon = program_norm["canonical"]

        # Part D: parse the season-window dates, logging any non-empty value
        # that fails to convert (e.g. a corrupt Excel serial) to the DQ
        # report instead of crashing or fabricating a bad season window.
        def _commit_date(field: str) -> str | None:
            raw_val = rec.get(field)
            iso = _to_iso(raw_val)
            if iso is None and raw_val not in (None, "") and dq_warnings is not None:
                dq_warnings.append({
                    "source_file": Path(path).name,
                    "check": "commitment_date_unparseable",
                    "key": f"{client} · {review_type or program_bucket_raw} · {field}",
                    "severity": "WARN",
                    "detail": f"{field}={raw_val!r} could not be parsed to a date "
                              f"(season window dropped → undated)",
                })
            return iso
        start_iso = _commit_date("Start_Date")
        deadline_iso = _commit_date("Completion_Deadline")
        # Phase 8: alias Volume_Source → Source so commitments and actuals
        # share a single canonical field. Both kept on the row dict for back-
        # compat (any caller reading `Volume_Source` still works); downstream
        # row-grain aggregation reads `Source`.
        source_canon = (str(rec.get("Volume_Source") or "").strip())
        npi_flag_raw = (str(rec.get("NPI_Flag") or "").strip())
        rows.append({
            "_row_id":               _commitment_id,
            "Volume_Source":         source_canon,
            "Source":                source_canon,
            "Client":                client,                       # raw — mapping at runtime
            "Segment":               (str(rec.get("Segment") or "").strip()),
            "Program_Bucket":        program_bucket_raw,
            "Review_Type":           review_type,
            # Canonical committed coding type + its centrally derived work
            # function. `Work_Function` is DERIVED, never authored, and is
            # `UNMAPPED` rather than "Coding" when the type is undeclared.
            "Coding_Type":           ct["codingType"],
            "Coding_Type_Raw":       ct["codingTypeRaw"],
            "Work_Function":         ct["workFunction"],
            "Project_Year":          project_year,
            "Volume_Commitment":     volume,
            "Pct_Onshore":           pct_onshore,
            "Start_Date":            start_iso,
            "Completion_Deadline":   deadline_iso,
            "QA_Type":               (str(rec.get("QA_Type") or "").strip()),
            "PercentQA_Pct":         pct_qa,
            # Backward-compatible normalized value plus the raw value.  The
            # downstream component engine reads the raw field so a blank is a
            # missing rule, not an implicit "N".
            "NPI_Flag":              (npi_flag_raw.upper() or "N"),
            "Notes":                 (str(rec.get("Notes") or "").strip()),
            "_program_bucket_canon": program_bucket_canon,
            "_program_normalization_known": program_norm["known"],
            "_program_normalization_source": program_norm["source"],
            "_program_normalization_basis": program_normalization_basis,
            "_volume_commitment_raw": volume_raw,
            "_volume_commitment_valid": volume_valid,
            "_pct_onshore_raw": pct_onshore_raw,
            "_pct_onshore_valid": pct_parse["valid"],
            "_pct_onshore_source": pct_parse["source"],
            "_percentqa_raw":       pct_qa_raw,
            "_percentqa_valid":     pct_qa_parse["valid"],
            "_percentqa_source":    pct_qa_parse["source"],
            "_percentqa_error":     pct_qa_parse["error"],
            "_npi_flag_raw":        npi_flag_raw,
            # Lineage for the coding-type derivation (mirrors the pct/volume
            # provenance pattern): the raw cell, whether it mapped, and why.
            "_work_function_raw":   ct["codingTypeRaw"],
            "_coding_type_mapped":  ct["mapped"],
            "_coding_type_reason":  ct["reason"],
            # Convention change (data entry): Volume_Commitment is now keyed as
            # the ONSHORE commitment directly — all upstream inputs are onshore-
            # only. Pct_Onshore is retained on the row as a reference/display
            # value only and must NOT scale the commitment.
            # (Was: volume * pct_onshore, which double-discounted an already-
            # onshore number.)
            "_volume_onshore":       volume,
        })
    wb.close()
    if dq_warnings is not None:
        dq_warnings.extend(commitment_ids.dq_warnings(
            id_assigner.issues, Path(path).name))
    return rows


#: The SLA threshold every downstream "20d" label is written against. The
#: feed carries `SLA_Days` per row; while it equals this, the wording is
#: truthful. If it ever differs, `load_mrm_inventory` raises a DQ warning and
#: publishes the observed value so no label can quietly change meaning.
INVENTORY_EXPECTED_SLA_DAYS = 20


def load_mrm_inventory(path: str | Path,
                       dq_warnings: list[dict] | None = None) -> dict:
    """Load Open_Inventory_MRM.csv. Returns {latest_snapshot, rows, snapshot_count}.

    Only the latest SnapshotDate is retained; only Eligibility=='Onshore' rows
    survive (Phase 4 = onshore-only — scope §449). Each row is enriched with
    `_review_type_code` (translated from business-language to commitments
    vocabulary via INVENTORY_REVIEW_TYPE_TO_CODE) for joining to commitments,
    and with the canonical `Coding_Type` / derived `Work_Function` from the
    central mapping (Wave 1) so the inventory speaks the same type vocabulary
    as the commitments and the actuals.

    Aging comes back as `Total_Under_SLA` / `Total_AtOrOver_SLA` with the
    per-row `SLA_Days` threshold, plus `sla_days` / `sla_days_uniform` /
    `sla_days_observed` on the result. `sla_days` is the single observed
    threshold when the feed is uniform and None otherwise — a caller that
    writes a threshold into prose MUST read it rather than assume 20.
    """
    path = Path(path)
    raw: list[dict] = []
    snapshots: set[str] = set()
    invalid_snapshot_count = 0
    sla_values: set[int] = set()
    sla_unresolved: set[str] = set()
    with open(path, "r", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            snapshot_raw = (r.get("SnapshotDate") or "").strip()
            sd = _to_iso(snapshot_raw)
            if not sd:
                if snapshot_raw:
                    invalid_snapshot_count += 1
                continue
            snapshots.add(sd)
            elig = (r.get("Eligibility") or "").strip()
            if elig != "Onshore":
                continue
            try:
                total_open = float(r.get("Total_Open_BC") or 0)
            except (TypeError, ValueError):
                total_open = 0.0
            try:
                avg_age = float(r.get("Avg_DaysOld") or 0)
            except (TypeError, ValueError):
                avg_age = 0.0
            # The 2026-08 refresh renamed the aging split from the
            # threshold-in-the-name form (`Total_Under_20d` /
            # `Total_Over_20d`) to an SLA-relative form
            # (`Total_Under_SLA` / `Total_AtOrOver_SLA`) and added a per-row
            # `SLA_Days`. Reading the retired names returned 0.0 for every
            # row, which published "0% aged" against a real 65%. The SLA
            # threshold is now read from the feed and CHECKED, never assumed:
            # the "20d" wording downstream is only truthful while SLA_Days is
            # 20, so a differing value raises a DQ warning instead of being
            # silently relabelled.
            try:
                under_sla = float(r.get("Total_Under_SLA") or 0)
                over_sla = float(r.get("Total_AtOrOver_SLA") or 0)
            except (TypeError, ValueError):
                under_sla = over_sla = 0.0
            sla_raw = (r.get("SLA_Days") or "").strip()
            try:
                sla_days = int(float(sla_raw)) if sla_raw else None
            except (TypeError, ValueError):
                sla_days = None
            if sla_days is None:
                sla_unresolved.add(sla_raw or "(blank)")
            else:
                sla_values.add(sla_days)
            review_type = (r.get("Review_Type") or "").strip()
            program_bucket_raw = (r.get("Program_Bucket") or "").strip()
            program_norm = program_bucket_normalization(program_bucket_raw)
            program_basis = "Program_Bucket"
            if not program_bucket_raw:
                review_code = INVENTORY_REVIEW_TYPE_TO_CODE.get(review_type, review_type)
                program_norm = program_bucket_normalization(review_code)
                program_basis = "Review_Type"
            _inv_ct = coding_type_map.work_function_for(r.get("Coding_Type"))
            raw.append({
                "SnapshotDate":     sd,
                "Source":           (r.get("Source") or "").strip(),
                "Project_Year":     (r.get("Project_Year") or "").strip(),
                "Segment":          (r.get("BusinessSegment") or "").strip(),
                "Client":           (r.get("Client") or "").strip(),
                "Program":          (r.get("Program") or "").strip(),
                "Review_Type":      review_type,
                # Wave 1: the inventory feed authors the same Coding_Type
                # dimension, so it is canonicalized through the ONE central
                # mapping here too — this is where the `SLR_OS` → `2TARGET`
                # alias lands. Raw spelling preserved for lineage. The
                # inventory INDEX is still (client, segment, program bucket);
                # carrying the field does not change ownership or DOH.
                "Coding_Type":      _inv_ct["codingType"],
                "Coding_Type_Raw":  _inv_ct["codingTypeRaw"],
                "Work_Function":    _inv_ct["workFunction"],
                "_coding_type_mapped": _inv_ct["mapped"],
                "Program_Bucket":   program_norm["canonical"],
                "_program_bucket_raw": program_bucket_raw,
                "_program_normalization_known": program_norm["known"],
                "_program_normalization_source": program_norm["source"],
                "_program_normalization_basis": program_basis,
                "Eligibility":      elig,
                "Total_Open":       total_open,
                "Avg_DaysOld":      avg_age,
                # SLA-relative names, matching the feed. The threshold lives
                # in `SLA_Days`, never in the field name.
                "Total_Under_SLA":  under_sla,
                "Total_AtOrOver_SLA": over_sla,
                "SLA_Days":         sla_days,
                "_review_type_code": INVENTORY_REVIEW_TYPE_TO_CODE.get(review_type, review_type),
            })
    # FAIL CLOSED on the SLA threshold. Every downstream aging label is
    # written as "20 days"; that wording is only true while the feed says 20.
    # A varying or unreadable threshold is reported, never absorbed.
    sla_uniform = len(sla_values) == 1 and not sla_unresolved
    sla_days = next(iter(sla_values)) if sla_uniform else None
    if dq_warnings is not None and (
            not sla_uniform or sla_days != INVENTORY_EXPECTED_SLA_DAYS):
        observed = ", ".join(
            sorted(str(v) for v in sla_values) + sorted(sla_unresolved))
        dq_warnings.append({
            "source_file": Path(path).name,
            "check": "inventory_sla_threshold_unexpected",
            "key": f"{Path(path).name} · SLA_Days",
            "severity": "WARN",
            "detail": (
                f"SLA_Days observed as [{observed or '(none)'}] but every "
                f"published aging label is written against "
                f"{INVENTORY_EXPECTED_SLA_DAYS} days. The aging split is "
                f"reported at the feed's own threshold; the '"
                f"{INVENTORY_EXPECTED_SLA_DAYS}d' wording must not be reused "
                f"until this is reconciled."),
        })

    sla_meta = {
        "sla_days": sla_days,
        "sla_days_uniform": sla_uniform,
        "sla_days_observed": sorted(sla_values),
        "sla_days_expected": INVENTORY_EXPECTED_SLA_DAYS,
    }
    if not snapshots:
        return {"latest_snapshot": None, "rows": [], "snapshot_count": 0,
                "snapshot_resolution_source": "unresolved",
                "invalid_snapshot_count": invalid_snapshot_count, **sla_meta}
    latest = max(snapshots)
    rows = [r for r in raw if r["SnapshotDate"] == latest]
    # §D.3 — unresolved inventory Source, raised at the INGESTION boundary
    # where every other source defect on this feed is raised. `AIE` carries
    # 626,156 open units and has no lane in the actuals/commitment source
    # vocabulary. Aliasing it to MRM would move real work into a lane that did
    # not produce it; dropping it would make it vanish. It is reported here,
    # once, with its magnitude — and it does not gate any MRM row.
    if dq_warnings is not None:
        _unres: dict[str, float] = defaultdict(float)
        for _r in rows:
            _s = (_r.get("Source") or "").strip()
            if _s not in INVENTORY_REACHABLE_SOURCES:
                _unres[_s or "(blank)"] += _r.get("Total_Open") or 0.0
        for _s in sorted(_unres):
            dq_warnings.append({
                "source_file": Path(path).name,
                "check": "inventory_source_unresolved",
                "key": f"Source={_s}",
                "severity": "WARN",
                "detail": (
                    f"Inventory Source {_s!r} carries {_unres[_s]:,.0f} open "
                    f"unit(s) and has no counterpart in the actuals/commitment "
                    f"source vocabulary. No mapping is approved, so these rows "
                    f"are held as an explicit unresolved-source state: they are "
                    f"never attributed to another Source, never dropped from "
                    f"conservation, and never allowed to suppress the rows that "
                    f"do resolve."),
            })

    return {"latest_snapshot": latest, "rows": rows,
            "snapshot_count": len(snapshots),
            "snapshot_resolution_source": "maximum_valid_inventory_record_date",
            "invalid_snapshot_count": invalid_snapshot_count, **sla_meta}


# ============================================================================
# COMPUTATION HELPERS
# ============================================================================

def _working_days_in_range(start: date, end_inclusive: date) -> int:
    """Count Mon-Fri days from start through end_inclusive.

    Delegates to the ONE business-day calendar (`business_days`). Kept as a
    module-level name because `capacity_needed` and
    `commitment_allocation_audit` import/call it by this name."""
    return business_days.business_days_in_range(start, end_inclusive)


def _parse_iso(s: str | date | datetime | None) -> date | None:
    """Parse a source date to a timezone-free calendar date.

    Client Pulse compares calendar dates only. Datetime values are reduced to
    their date component without timezone conversion, preventing an offset
    from moving production to an adjacent reporting day.
    """
    if isinstance(s, datetime):
        return s.date()
    if isinstance(s, date):
        return s
    if s is None:
        return None
    raw = str(s).strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except (ValueError, TypeError):
            continue
    return None


def _date_iso(value) -> str | None:
    parsed = _parse_iso(value)
    return parsed.isoformat() if parsed else None


def _positive_number(value) -> bool:
    try:
        return float(value or 0) > 0
    except (TypeError, ValueError):
        return False


def is_valid_actual_production(row: dict) -> bool:
    """Shared Client Pulse contract for rows that may establish a start date.

    The daily feed's production totals count Chart_Count, while CPH exposure
    requires positive productive Minutes. Start evidence uses the stricter
    intersection: a valid reporting date AND Chart_Count > 0 AND Minutes > 0.
    This prevents zero/minute-only/chart-only placeholders from starting a
    project while staying aligned with both established actuals semantics.
    """
    if _parse_iso(row.get("StatusDate")) is None:
        return False
    if not _positive_number(row.get("Chart_Count")):
        return False
    if not _positive_number(row.get("Minutes")):
        return False

    for field in _PRODUCTION_RECORD_TYPE_FIELDS:
        raw = row.get(field)
        if raw is None:
            continue
        marker = "".join(ch for ch in str(raw).strip().casefold()
                         if ch.isalnum())
        if marker in _NON_PRODUCTION_RECORD_TYPES:
            return False
    for field in ("Is_Actual", "IsActual", "Actual_Flag", "ActualFlag"):
        if field in row and str(row.get(field) or "").strip().casefold() in {
                "0", "n", "no", "false"}:
            return False
    return True


def _resolve_start_model(
    planned_start,
    actual_start,
) -> dict:
    """Return the authoritative planned/actual/effective start model."""
    planned = _date_iso(planned_start)
    actual = _date_iso(actual_start)
    if actual:
        source = START_SOURCE_ACTUAL
        effective = actual
        has_actual = True
        project_status = PROJECT_START_STARTED
    elif planned:
        source = START_SOURCE_COMMITMENT
        effective = planned
        has_actual = False
        project_status = PROJECT_START_NOT_STARTED
    else:
        source = START_SOURCE_UNAVAILABLE
        effective = None
        has_actual = False
        project_status = PROJECT_START_NOT_STARTED
    p_date, a_date = _parse_iso(planned), _parse_iso(actual)
    return {
        "plannedStartDate": planned,
        "actualStartDate": actual,
        "effectiveStartDate": effective,
        "startDateSource": source,
        "hasActualProduction": has_actual,
        "projectStartStatus": project_status,
        # Calendar-day schedule variance; operational age below remains on the
        # dashboard's established business-day basis.
        "startDelayDays": ((a_date - p_date).days
                           if a_date is not None and p_date is not None else None),
    }


def status_for_diff(diff: float, projected_total: float, commitment: float) -> str:
    """5-tier status (scope §581-593). At Risk also fires when projected
    underperforms by >15% even if pace looks OK so far."""
    if commitment > 0 and projected_total < STATUS_AT_RISK_PROJECTED * commitment:
        return STATUS_AT_RISK
    if diff < STATUS_AT_RISK_DIFF:
        return STATUS_AT_RISK
    if diff < STATUS_BEHIND_DIFF:
        return STATUS_BEHIND
    if diff < STATUS_MONITOR_DIFF:
        return STATUS_MONITOR
    if diff < STATUS_AHEAD_DIFF:
        return STATUS_ON_TRACK
    return STATUS_AHEAD


def inventory_health_for_doh(doh: float | None, open_inventory: float) -> str:
    """4-tier Inventory Health (scope §602-608). DOH is the primary driver;
    `open_inventory < threshold` (treated as ≤ 0) also forces Empty even if
    DOH happens to be undefined upward. Returns INV_NA when DOH is None
    (no inventory record at this grain)."""
    if doh is None:
        return INV_NA
    if open_inventory <= 0:
        return INV_EMPTY
    if doh < 3:
        return INV_EMPTY
    if doh < 7:
        return INV_TIGHT
    if doh > 30:
        return INV_EXCESSIVE
    return INV_HEALTHY


def inventory_owner_rank_key(win: tuple, today_iso: str) -> tuple:
    """Ranking key that elects the ONE window which shows a (source, seg,
    pb)'s program-level inventory. Highest key wins (D-38 / O-J).

    `win` is the Review_Type-less window identity `(project_year,
    start_date, completion_deadline)`. The ordering reads "most active
    season first": still open beats closed, then the later Project_Year,
    then the later Start_Date, then the later Completion_Deadline.

    CONTRACT — this key MUST be a TOTAL order over any window set: every
    component of `win` participates, so two DISTINCT windows can never
    produce the same key. Before D-38 the key stopped at `start`, leaving
    `deadline` out; windows differing only by deadline tied, and the
    caller's `max()` over an unordered set then resolved the tie by
    PYTHONHASHSEED — flipping a rendered inventory badge and DOH between
    runs. Design-locked by smoke gate 6.5.F3 (injectivity, which imports
    THIS function) and 6.5.F2 (cross-seed artifact stability).

    Adding a component that is not part of the window identity (volume,
    commitment size, …) would be a semantic change to which season owns
    the inventory, not a determinism fix — see O-L.
    """
    py, start, deadline = win
    is_open = 1 if (deadline is not None and deadline >= today_iso) else 0
    return (is_open, py, start or "", deadline or "")


def worst_inventory_health(states: list[str]) -> str:
    """Roll up sub-row inventory states to a card-level state. Empty > Tight
    > Excessive > Healthy (worst-first; scope §610). N/A is treated as
    'no signal' — only returned when ALL sub-rows are N/A."""
    if not states:
        return INV_NA
    actionable = [s for s in states if s != INV_NA]
    if not actionable:
        return INV_NA
    return min(actionable, key=lambda s: INV_ROLLUP_RANK.get(s, 99))


def live_ratio_window(season_age_days: int) -> str:
    """Pick the live-ratio rolling window per season age (scope §616-619)."""
    if season_age_days < 0:
        season_age_days = 0
    if season_age_days <= 30:
        return "season-to-date"
    if season_age_days <= 60:
        return "trailing-30"
    return "90-day-rolling"


def compute_live_ratio(
    coding_charts_done: float,
    coding_charts_open: float,
    qa_charts_done: float,
    qa_charts_open: float,
) -> float:
    """live_ratio = (QA done + open) / (Coding done + open) — scope §614.

    Returns 0.0 when the denominator is zero (no coding signal yet — caller
    should mark this with the season-age tooltip rather than rendering a
    derived QA target).
    """
    denom = coding_charts_done + coding_charts_open
    if denom <= 0:
        return 0.0
    numer = qa_charts_done + qa_charts_open
    return numer / denom


# ============================================================================
# CARD COMPUTATION
# ============================================================================

def _index_actuals_and_start_evidence_by_client(
    actuals: list[dict],
) -> tuple[dict[str, list[dict]], dict[str, list[tuple[dict, str]]]]:
    """Normalize/index actuals once for both production and start evidence.

    The full row index preserves existing production aggregation. The second
    index contains only qualifying start-evidence rows paired with normalized
    ISO calendar dates. Across the card build each actual row is scanned once,
    not once per Client Pulse card.
    """
    by_client: dict[str, list[dict]] = defaultdict(list)
    evidence_by_client: dict[str, list[tuple[dict, str]]] = defaultdict(list)
    for r in actuals:
        std = (r.get("StandardizedClient") or r.get("Client") or "").strip()
        if not std:
            continue
        by_client[std].append(r)
        if is_valid_actual_production(r):
            evidence_by_client[std].append((r, _date_iso(r.get("StatusDate"))))
    return by_client, evidence_by_client


def _index_actuals_by_client(actuals: list[dict]) -> dict[str, list[dict]]:
    """Compatibility wrapper returning the existing full-row index."""
    return _index_actuals_and_start_evidence_by_client(actuals)[0]


def _window_distance_days(window: tuple, production_date_iso: str) -> int:
    """Calendar distance from a production date to a planned season window."""
    prod = _parse_iso(production_date_iso)
    start, deadline = _parse_iso(window[0]), _parse_iso(window[1])
    if prod is None:
        return 10**9
    if start is not None and prod < start:
        return (start - prod).days
    if deadline is not None and prod > deadline:
        return (prod - deadline).days
    if start is None and deadline is None:
        return 10**9
    return 0


def _nearest_season_windows(
    windows: list[tuple], production_date_iso: str,
) -> list[tuple]:
    """Select one nearest date-window, retaining Review_Type siblings.

    This is used only when production is outside every planned window. The
    lookup never broadens past the exact client/source/segment/program/year
    grain. Review_Type siblings sharing the chosen dates stay together so an
    untagged pooled row follows the established pooled-allocation hierarchy.
    """
    if not windows:
        return []
    by_dates: dict[tuple, list[tuple]] = defaultdict(list)
    for w in windows:
        by_dates[(w[0], w[1])].append(w)
    prod = _parse_iso(production_date_iso)

    def _rank(item: tuple) -> tuple:
        (start, deadline), _siblings = item
        dist = _window_distance_days((start, deadline, ""), production_date_iso)
        s_date = _parse_iso(start)
        # For equal distance, pre-season evidence chooses the earliest
        # upcoming window; post-season evidence chooses the latest prior one.
        if prod is not None and s_date is not None and prod < s_date:
            tie = s_date.toordinal()
        else:
            tie = -(s_date.toordinal() if s_date is not None else -1)
        return (dist, tie, start or "", deadline or "")

    _dates, siblings = min(by_dates.items(), key=_rank)
    return sorted(siblings, key=lambda w: (w[2] or ""))


def _start_evidence_targets(
    windows: list[tuple], production_date_iso: str, actual_review_type: str,
    actual_coding_type: str = "",
) -> tuple[list[tuple], str]:
    """Resolve one qualifying actual row through the existing lane hierarchy.

    The candidate set is FIRST narrowed to windows of the row's own committed
    Coding Type (Wave 1): start evidence for an SLR window may only come from
    SLR production. Within that type, tagged actuals prefer the exact
    Review_Type lane and generic/untagged rows remain pooled across containing
    sibling windows. The sole extension is nearest-season matching when a
    valid production row falls outside every planned date window; this
    supplies start evidence only and does not change production
    attribution/totals.
    """
    ct_key = coding_type_map.comparison_key(actual_coding_type)
    ct_canon = coding_type_map.normalize_coding_type(actual_coding_type)
    windows = [w for w in windows
               if coding_type_map.comparison_key(w[3]) == ct_key]
    real_windows = [w for w in windows
                    if not (w[0] is None and w[1] is None)]
    if not real_windows:
        return [(None, None, "", ct_canon)], "ACTUAL_ONLY_GRAIN"
    containing = [w for w in real_windows
                  if _window_contains(w, production_date_iso)]
    rt = ACTUALS_REVIEW_TYPE_CANON.get((actual_review_type or "").strip())
    if rt is not None:
        matching = [w for w in real_windows if w[2] == rt]
        exact_containing = [w for w in matching
                            if _window_contains(w, production_date_iso)]
        if exact_containing:
            return [max(exact_containing, key=lambda w: (w[0] or ""))], \
                "EXACT_REVIEW_TYPE_CONTAINING"
        if matching and containing:
            started = [w for w in matching
                       if (w[0] or "") <= production_date_iso]
            chosen = max(started or matching,
                         key=lambda w: (w[0] or "", w[1] or ""))
            return [chosen], "EXISTING_LATE_TAIL_REVIEW_TYPE"
        if matching:
            return _nearest_season_windows(matching, production_date_iso), \
                "NEAREST_SEASON_EXACT_REVIEW_TYPE"
        if containing:
            return containing, "POOLED_CONTAINING_REVIEW_TYPE_UNMATCHED"
    elif containing:
        return containing, "POOLED_CONTAINING_UNTAGGED"

    return _nearest_season_windows(real_windows, production_date_iso), \
        "NEAREST_SEASON_POOLED_OUTSIDE_WINDOW"


def _build_actual_start_lookup(
    qualifying_rows: list[tuple[dict, str]],
    windows_by_grain: dict[tuple, list[tuple]],
) -> dict[tuple, dict]:
    """Minimum qualifying production date per authoritative 8-part grain.

    Key (within one StandardizedClient card):
      Source, Segment, Program_Bucket, Project_Year,
      planned Start_Date, Completion_Deadline, Review_Type, Coding_Type.
    """
    lookup: dict[tuple, dict] = {}
    for row, production_date_iso in qualifying_rows:
        pb = _canon_program_bucket(row.get("Review_Case") or "")
        if not pb:
            continue
        try:
            project_year = int(row.get("Project_Year"))
        except (TypeError, ValueError):
            continue
        base = ((row.get("Source") or "").strip(), row.get("Segment") or "",
                pb, project_year)
        targets, rule = _start_evidence_targets(
            windows_by_grain.get(base, []), production_date_iso,
            row.get("Review_Type") or "",
            row.get("Coding_Type") or "",
        )
        for window in targets:
            key = base + window
            current = lookup.get(key)
            if current is None:
                lookup[key] = {
                    "date": production_date_iso,
                    "matchRules": {rule},
                    "qualifyingRowCount": 1,
                }
            elif production_date_iso < current["date"]:
                current["date"] = production_date_iso
                current["matchRules"] = {rule}
                current["qualifyingRowCount"] += 1
            elif production_date_iso == current["date"]:
                current["matchRules"].add(rule)
                current["qualifyingRowCount"] += 1
            else:
                current["qualifyingRowCount"] += 1
    for evidence in lookup.values():
        evidence["matchRule"] = ";".join(sorted(evidence.pop("matchRules")))
    return lookup


# ============================================================================
# WAVE 2 — CODING TYPE MIX
# ============================================================================
# A parent window's pace answers "are we delivering the committed volume?".
# A coding-type child answers a DIFFERENT question: "is the volume we
# delivered the volume we planned to deliver, by type?". Those are not the
# same claim, so they must never share a vocabulary, a palette or a column
# header — a reader must not be able to mistake one for the other.
#
# The child's ONLY verdict is mix. There is deliberately NO pace verdict at
# type grain: a second pace badge on the same window would be two answers to
# one question.
#
# The comparison is fact-to-fact. The planned share is the authored
# commitment split; the actual share is the attributed split. Neither is an
# invented target. The BANDS below are thresholds on the deviation and are
# authorized for Wave 2 as reviewable constants, not derived from data.
MIX_OVER        = "Over-weighted"
MIX_TO_PLAN     = "To plan"
MIX_UNDER       = "Under-weighted"
MIX_ZERO        = "Zero production"
MIX_UNMEASURED  = "Unmeasured"

#: Deliberately DISJOINT from every other vocabulary rendered in this table —
#: pace (At Risk / Behind / Monitor / On Track / Ahead / Awaiting Actuals /
#: Completed), schedule (Not Started / In Progress / Completed) and inventory
#: (Healthy / Tight / Empty / Excessive / N/A) — with no shared word.
MIX_LABELS = (MIX_OVER, MIX_TO_PLAN, MIX_UNDER, MIX_ZERO, MIX_UNMEASURED)

#: Outline chips, not filled pills. Colour is carried by text + border only
#: (`currentColor`), which keeps the mix chip visually separable from the
#: four filled palettes already in use and sidesteps palette exhaustion.
#: Contrast-checked against white at 9px (AA needs 4.5:1 at this size):
#: over 7.10 · to-plan 8.49 · under 5.02 · zero/unmeasured 5.77. These are
#: DIRECTIONAL descriptions, not a severity ranking — over- and
#: under-weighted are equally "off plan" and neither is worse.
MIX_COLOR: dict[str, str] = {
    MIX_OVER:       "#6D28D9",
    MIX_TO_PLAN:    "#4B4D4F",
    MIX_UNDER:      "#B45309",
    MIX_ZERO:       "#63666A",
    MIX_UNMEASURED: "#63666A",
}

#: The parent mix chip's single tone. Deliberately ONE colour: the chip
#: reports a magnitude, and no approved materiality rule exists to rank one
#: magnitude as worse than another. Same rule now in force on
#: `capacity_render.STATE_COLOR`.
MIX_PARENT_CHIP_COLOR = "#63666A"

#: |actual share − planned share| at or below this reads as "To plan".
MIX_TO_PLAN_TOLERANCE = 0.05

#: Parent-level mix states. The measure is total variation distance —
#: ½·Σ|actual share − planned share| across the parent's types — which is
#: the share of delivered volume that sits in a different type than planned.
#: It is arithmetic, not a score: no weighting, no blending, no model.
MIX_STATE_ON_PLAN         = "ON_PLAN"
MIX_STATE_WATCH           = "MIX_WATCH"
MIX_STATE_RISK            = "MIX_RISK"
MIX_STATE_CANNOT_EVALUATE = "CANNOT_EVALUATE"
MIX_STATE_WATCH_THRESHOLD = 0.05
MIX_STATE_RISK_THRESHOLD  = 0.15

#: VH ruling (Wave 2): the computed states above stay in the payload — they
#: are what the brief asked for and what the gates bind to — but NOTHING
#: RENDERS A SEVERITY TIER. D-39 establishes total-variation distance and the
#: 0.15 value for coding-type composition, but it governs an advisory
#: calibration queue with, in its own words, no dashboard number behind it;
#: it authorizes DETECTING a shift, not RANKING one on an executive surface.
#: The 0.05 tier had no basis at all. So the parent chip publishes the
#: MAGNITUDE and no verdict — the same treatment `ACTION_REQUIRED` received
#: on the Capacity tab. One line to reverse if a materiality rule is ever
#: approved.
MIX_STATE_RENDERS_SEVERITY = False

#: What the parent chip says. Rendered BESIDE the pace badge, never instead
#: of it — a parent's pace status is never replaced by its worst child.
MIX_PARENT_CHIP_PREFIX = "Mix differs from plan"


def mix_parent_chip_label(deviation: float | None) -> str:
    """'Mix differs from plan — 23%'. Magnitude only, no tier."""
    if deviation is None:
        return f"{MIX_PARENT_CHIP_PREFIX} — unmeasured"
    return f"{MIX_PARENT_CHIP_PREFIX} — {deviation*100:.0f}%"


CODING_TYPE_MIX_FIELDS = [
    "Level", "Key", "Client", "Source", "Segment", "Program_Bucket",
    "Project_Year", "Start_Date", "Completion_Deadline", "Review_Type",
    "Coding_Type", "Work_Function",
    "Planned_Charts", "Planned_Share", "Actual_Charts", "Actual_Share",
    "Share_Delta", "Remaining_Charts", "Excess_Charts",
    "Unplanned_Type_Charts", "Mix_State", "Goal_Provenance",
    "Parent_Mix_State", "Parent_Mix_Deviation", "Note",
]


def build_coding_type_mix(
    cards: list[dict], filtered_actuals: list[dict] | None = None,
) -> list[dict]:
    """The compact planned-vs-delivered Coding Type mix result.

    Four levels, all read off the cards' own parent/child rows so nothing is
    recomputed a second way:

      TYPE            one row per (window × coding type)
      WINDOW          one row per parent window — Σ of its types
      PORTFOLIO_TYPE  one row per coding type across the whole book, with
                      that type's UNPLANNED production (delivered volume
                      whose type has no compatible commitment at the grain)
      PORTFOLIO       one row — the whole book

    Shares are denominator-weighted from the charts themselves. A share with
    no denominator is left BLANK, never 0: "we did not measure this" and
    "this is zero" are different statements. `Remaining` is floored per type
    before it is summed, so surplus in a fast type never cancels outstanding
    demand in a slow one, and the surplus is published separately as
    `Excess_Charts`.

    No verdict beyond the mix state is emitted, and no severity is ranked:
    there is no approved materiality rule for a mix deviation.
    """
    def _share(part: float, whole: float):
        return (part / whole) if whole > 0 else None

    unplanned: dict[str, float] = defaultdict(float)
    for row in filtered_actuals or []:
        if row.get("Reason") != "no_commitment_for_grain":
            continue
        ct = coding_type_map.normalize_coding_type(row.get("Coding_Type"))
        unplanned[ct or "(blank)"] += float(row.get("Chart_Count") or 0)

    rows: list[dict] = []
    by_type: dict[str, dict] = {}
    tot_plan = tot_act = tot_rem = tot_exc = 0.0

    for card in cards:
        client = card.get("standardizedClient") or ""
        for parent in card.get("nestedRows") or []:
            children = parent.get("codingTypeChildren") or []
            p_plan = sum(c.get("typeCommittedOnshore") or 0.0 for c in children)
            p_act = sum(c.get("typeAttributedCharts") or 0.0 for c in children)
            p_rem = sum(c.get("typeRemainingCharts") or 0.0 for c in children)
            p_exc = sum(c.get("typeExcessCharts") or 0.0 for c in children)
            window = "|".join(str(parent.get(k) or "") for k in (
                "source", "segment", "programBucket", "projectYear",
                "startDate", "completionDeadline", "reviewType"))
            base = {
                "Client": client, "Source": parent.get("source") or "",
                "Segment": parent.get("segment") or "",
                "Program_Bucket": parent.get("programBucket") or "",
                "Project_Year": parent.get("projectYear") or "",
                "Start_Date": parent.get("startDate") or "",
                "Completion_Deadline": parent.get("completionDeadline") or "",
                "Review_Type": parent.get("reviewType") or "",
                "Parent_Mix_State": parent.get("mixState") or "",
                "Parent_Mix_Deviation": _round6(parent.get("mixDeviation")),
            }
            for child in children:
                ct = str(child.get("codingType") or "")
                plan = child.get("typeCommittedOnshore") or 0.0
                act = child.get("typeAttributedCharts") or 0.0
                rows.append({
                    **base, "Level": "TYPE",
                    "Key": f"{client}|{window}|{ct}",
                    "Coding_Type": ct,
                    "Work_Function": child.get("workFunction") or "",
                    "Planned_Charts": _round6(plan),
                    "Planned_Share": _round6(child.get("plannedMixShare")),
                    "Actual_Charts": _round6(act),
                    "Actual_Share": _round6(child.get("actualMixShare")),
                    "Share_Delta": _round6(child.get("mixShareDelta")),
                    "Remaining_Charts": _round6(child.get("typeRemainingCharts")),
                    "Excess_Charts": _round6(child.get("typeExcessCharts")),
                    "Unplanned_Type_Charts": "",
                    "Mix_State": child.get("mixState") or "",
                    "Goal_Provenance": child.get("goalProvenance") or "",
                    "Note": "; ".join(child.get("mixCaveats") or []),
                })
                agg = by_type.setdefault(ct, {
                    "plan": 0.0, "act": 0.0, "rem": 0.0, "exc": 0.0,
                    "wf": child.get("workFunction") or ""})
                agg["plan"] += plan
                agg["act"] += act
                agg["rem"] += child.get("typeRemainingCharts") or 0.0
                agg["exc"] += child.get("typeExcessCharts") or 0.0

            rows.append({
                **base, "Level": "WINDOW", "Key": f"{client}|{window}",
                "Coding_Type": "", "Work_Function": "",
                "Planned_Charts": _round6(p_plan), "Planned_Share": "",
                "Actual_Charts": _round6(p_act), "Actual_Share": "",
                "Share_Delta": "", "Remaining_Charts": _round6(p_rem),
                "Excess_Charts": _round6(p_exc), "Unplanned_Type_Charts": "",
                "Mix_State": "", "Goal_Provenance": "",
                "Note": (f"Rollup of {len(children)} coding type(s); "
                         f"remaining floored per type before summing"),
            })
            tot_plan += p_plan
            tot_act += p_act
            tot_rem += p_rem
            tot_exc += p_exc

    blank = {k: "" for k in (
        "Client", "Source", "Segment", "Program_Bucket", "Project_Year",
        "Start_Date", "Completion_Deadline", "Review_Type",
        "Parent_Mix_State", "Parent_Mix_Deviation")}
    for ct in sorted(set(by_type) | set(unplanned)):
        agg = by_type.get(ct, {"plan": 0.0, "act": 0.0, "rem": 0.0,
                               "exc": 0.0, "wf": ""})
        p_share = _share(agg["plan"], tot_plan)
        a_share = _share(agg["act"], tot_act)
        rows.append({
            **blank, "Level": "PORTFOLIO_TYPE", "Key": ct,
            "Coding_Type": ct,
            "Work_Function": agg["wf"] or coding_type_map.work_function_for(
                ct)["workFunction"],
            "Planned_Charts": _round6(agg["plan"]),
            "Planned_Share": _round6(p_share),
            "Actual_Charts": _round6(agg["act"]),
            "Actual_Share": _round6(a_share),
            "Share_Delta": _round6(
                None if (p_share is None or a_share is None)
                else a_share - p_share),
            "Remaining_Charts": _round6(agg["rem"]),
            "Excess_Charts": _round6(agg["exc"]),
            "Unplanned_Type_Charts": _round6(unplanned.get(ct, 0.0)),
            "Mix_State": "", "Goal_Provenance": "",
            "Note": ("Delivered production of this type with no compatible "
                     "commitment at its grain is reported in "
                     "Unplanned_Type_Charts; it stays in production totals "
                     "and is not counted as committed delivery."),
        })

    rows.append({
        **blank, "Level": "PORTFOLIO", "Key": "ALL",
        "Coding_Type": "", "Work_Function": "",
        "Planned_Charts": _round6(tot_plan), "Planned_Share": "",
        "Actual_Charts": _round6(tot_act), "Actual_Share": "",
        "Share_Delta": "", "Remaining_Charts": _round6(tot_rem),
        "Excess_Charts": _round6(tot_exc),
        "Unplanned_Type_Charts": _round6(sum(unplanned.values())),
        "Mix_State": "", "Goal_Provenance": "",
        "Note": ("Σ over windows. Portfolio remaining is Σ of per-type "
                 "floored remaining, which exceeds max(planned − actual, 0) "
                 "by exactly Excess_Charts."),
    })
    return rows


def _round6(value):
    return "" if value is None else round(float(value), 6)


def _inventory_standardized_client(row: dict, mapping: dict) -> str:
    """Return the governed client key for an inventory row.

    Inventory normally keeps strict raw-client mapping semantics.  Housecalls
    is the one approved exception: it is a programme tracked by Segment and is
    intentionally rolled to the synthetic ``Housecalls`` client across every
    feed.  The orchestrator has already applied that rollup before this module
    indexes inventory, but direct callers (including the governed tests) pass
    loader output.  Resolve the exception here as well, then prefer any
    already-enriched ``StandardizedClient`` so an index cannot silently undo
    upstream standardization.
    """
    pb = str(row.get("Program_Bucket") or "").strip().casefold()
    rc = str(
        row.get("Review_Case") or row.get("Review_Type") or ""
    ).strip().casefold()
    if pb == "housecalls" or rc == "housecalls":
        return client_mapping.HOUSECALLS_ROLLUP_CLIENT

    enriched = str(row.get("StandardizedClient") or "").strip()
    if enriched:
        return enriched

    raw = str(row.get("Client") or "").strip()
    entry = mapping.get(raw) if mapping else None
    return (entry["standardized"]
            if entry and entry.get("standardized") else raw)


def _index_inventory_by_grain_and_type(
    inv_rows: list[dict], mapping: dict,
) -> dict[tuple, dict]:
    """{(StandardizedClient, Segment, Program_Bucket, Coding_Type): {...}}.

    The TYPE-grain companion to `_index_inventory_by_grain`. Only feeds that
    actually author a coding type contribute: MRM does, so its children carry
    a real queue. Gamma has no coding-type column and Episource has no
    inventory feed at all, so those children have NO entry here and must
    render an explicit unmeasured state — never the parent's number repeated,
    never a zero.
    """
    out: dict[tuple, dict] = defaultdict(lambda: {"open": 0.0, "weighted_age": 0.0,
                                                  "row_count": 0})
    for r in inv_rows:
        ct = (r.get("Coding_Type") or "").strip()
        if not ct or not r.get("_coding_type_mapped", True):
            continue
        std = _inventory_standardized_client(r, mapping)
        if not std:
            continue
        key = (std, r.get("Segment", ""),
               _canon_program_bucket(r.get("Program_Bucket", "")), ct)
        bucket = out[key]
        bucket["open"]         += r["Total_Open"]
        bucket["weighted_age"] += r["Total_Open"] * r["Avg_DaysOld"]
        bucket["row_count"]    += 1
    return dict(out)


def _index_inventory_authored(
    inv_rows: list[dict], mapping: dict,
) -> tuple[dict[tuple, dict], list[dict]]:
    """Index the inventory feed at the grain it ACTUALLY AUTHORS (§D.1).

    Key: `(StandardizedClient, Source, Project_Year, Segment, Program_Bucket,
    Review_Type, Coding_Type)`.

    THE DEFECT THIS REPLACES. `_index_inventory_by_grain_and_type` keys on
    `(client, segment, bucket, coding_type)` — dropping Source, Project Year
    and Review Type — because when it was written the feed carried none of
    them. It carries all three now. Dropping Source is what forced
    `_build_card` to suppress an entire queue as `AMBIGUOUS_SOURCE_SPLIT`
    whenever a client held commitments under more than one Source: Elevance
    MCARE Chart Review has Episource, Gamma AND MRM commitments, so its
    29,208-unit MRM queue rendered N/A even though the feed says plainly which
    Source owns it. Dropping Review Type is what let 323 HCR units roll into a
    28,885-unit CR queue.

    Returns `(index, unresolved_rows)`. Rows whose `Source` is not a lane the
    rest of the model knows are NOT indexed and NOT dropped — they come back
    as `unresolved_rows` for an explicit DQ state. Refusing to guess `AIE` is
    the point; so is not letting that refusal block the MRM rows beside it.
    """
    out: dict[tuple, dict] = defaultdict(lambda: {"open": 0.0, "weighted_age": 0.0,
                                                  "row_count": 0})
    unresolved: list[dict] = []
    for r in inv_rows:
        src = (r.get("Source") or "").strip()
        std = _inventory_standardized_client(r, mapping)
        if not std:
            continue
        if src not in INVENTORY_REACHABLE_SOURCES:
            unresolved.append({
                "client": std, "source": src or "(blank)",
                "segment": r.get("Segment", ""),
                "programBucket": _canon_program_bucket(r.get("Program_Bucket", "")),
                "reviewType": (r.get("Review_Type") or "").strip(),
                "codingType": (r.get("Coding_Type") or "").strip(),
                "openUnits": r.get("Total_Open") or 0.0,
                "state": INVENTORY_SOURCE_UNRESOLVED,
            })
            continue
        ct = (r.get("Coding_Type") or "").strip()
        if not ct or not r.get("_coding_type_mapped", True):
            continue
        key = (std, src, str(r.get("Project_Year") or "").strip(),
               r.get("Segment", ""),
               _canon_program_bucket(r.get("Program_Bucket", "")),
               (r.get("Review_Type") or "").strip(), ct)
        bucket = out[key]
        bucket["open"]         += r["Total_Open"]
        bucket["weighted_age"] += r["Total_Open"] * r["Avg_DaysOld"]
        bucket["row_count"]    += 1
    return dict(out), unresolved


def inventory_owner_keys(child: dict) -> list[tuple]:
    """The authored-grain inventory keys a commitment child may own (§D.2).

    A child owns a queue only where the ownership BRIDGE says its Review_Type
    may take that (bucket, inventory review type) pair — see
    `INVENTORY_OWNERSHIP_BRIDGE`. Returns [] when the child's Source cannot
    appear in the feed at all, or when no bridge entry admits it; the caller
    renders the specific reason rather than a zero.
    """
    src = (child.get("source") or "").strip()
    if src not in INVENTORY_REACHABLE_SOURCES:
        return []
    pb = (child.get("programBucket") or "").strip()
    rt = (child.get("reviewType") or "").strip()
    ct = str(child.get("codingType") or "")
    py = str(child.get("projectYear") or "").strip()
    seg = (child.get("segment") or "").strip()
    keys = []
    for (b_pb, b_inv_rt), accepted in INVENTORY_OWNERSHIP_BRIDGE.items():
        if b_pb == pb and rt in accepted:
            keys.append((child.get("_stdClient") or "", src, py, seg,
                         pb, b_inv_rt, ct))
    return keys


def _child_sort_key(child: dict) -> tuple:
    """Total order over a parent's children: committed volume descending,
    then canonical coding type ascending. Total by construction — two
    children of one parent cannot share a coding type — so the rendered
    order cannot depend on iteration order (gate 6.5.F2)."""
    return (-(child.get("commitmentOnshore") or 0.0),
            str(child.get("codingType") or ""))


def _mix_state_for(deviation: float | None, child_count: int) -> str:
    if deviation is None:
        return MIX_STATE_CANNOT_EVALUATE
    if child_count <= 1:
        return MIX_STATE_ON_PLAN
    if deviation > MIX_STATE_RISK_THRESHOLD:
        return MIX_STATE_RISK
    if deviation > MIX_STATE_WATCH_THRESHOLD:
        return MIX_STATE_WATCH
    return MIX_STATE_ON_PLAN


def _attach_coding_type_children(
    parent: dict,
    children: list[dict],
    standardized_client: str,
    today: date,
    type_inventory_idx: dict[tuple, dict] | None = None,
    authored_inventory_idx: dict[tuple, dict] | None = None,
) -> dict:
    """Attach the coding-type drilldown to one parent window row.

    Adds, per child: committed / attributed / remaining, planned and actual
    mix share, a mix verdict, the goal-provenance disclosure, and — only
    where the feed supports it — a type-grain inventory and days-on-hand.
    Adds, to the parent: the child list, the type count, the work functions
    actually present, and the parent mix state.

    Shares are denominator-weighted from the counts themselves and are never
    an average of per-row percentages. A missing share is None, which the
    renderer shows as an explicit state — never as 0%.
    """
    children = sorted(children, key=_child_sort_key)
    committed_total = sum(c.get("commitmentOnshore") or 0.0 for c in children)
    attributed_total = sum(
        (c.get("measuredCharts") or 0.0) + (c.get("allocatedCharts") or 0.0)
        for c in children)

    seven_back_iso = _seven_biz_days_back(today)
    biz_days = _working_days_in_range(
        datetime.strptime(seven_back_iso, "%Y-%m-%d").date(), today)

    deviation_sum = 0.0
    for child in children:
        committed = child.get("commitmentOnshore") or 0.0
        attributed = ((child.get("measuredCharts") or 0.0)
                      + (child.get("allocatedCharts") or 0.0))
        planned_share = (committed / committed_total
                         if committed_total > 0 else None)
        actual_share = (attributed / attributed_total
                        if attributed_total > 0 else None)
        child["typeCommittedOnshore"] = committed
        child["typeAttributedCharts"] = attributed
        # Floored PER TYPE: a surplus in one type never cancels another
        # type's outstanding demand.
        child["typeRemainingCharts"] = max(0.0, committed - attributed)
        child["typeExcessCharts"] = max(0.0, attributed - committed)
        child["plannedMixShare"] = planned_share
        child["actualMixShare"] = actual_share

        if planned_share is None or actual_share is None:
            delta = None
        else:
            delta = actual_share - planned_share
            deviation_sum += abs(delta)
        child["mixShareDelta"] = delta

        if committed_total <= 0:
            mix = MIX_UNMEASURED
        elif attributed_total <= 0:
            mix = MIX_UNMEASURED
        elif attributed <= 0:
            mix = MIX_ZERO
        elif delta is None:
            mix = MIX_UNMEASURED
        elif delta > MIX_TO_PLAN_TOLERANCE:
            mix = MIX_OVER
        elif delta < -MIX_TO_PLAN_TOLERANCE:
            mix = MIX_UNDER
        else:
            mix = MIX_TO_PLAN
        child["mixState"] = mix
        child["mixColor"] = MIX_COLOR[mix]

        # ---- goal provenance (Task 3) --------------------------------
        # A goal reached by a fallback that DROPS Coding_Type is not a
        # type-level goal. It stays visible as a number, but it must not
        # underwrite a type-performance verdict.
        level = child.get("matchLevel")
        preserves = cph_goals.match_level_preserves_coding_type(level)
        child["goalPreservesCodingType"] = preserves
        child["goalProvenance"] = (
            "TYPE_EXACT" if preserves else
            "TYPE_DROPPED" if level is not None else "UNRESOLVED")

        # ---- type-grain inventory at the feed's AUTHORED grain (§D) -------
        # Source, Project Year and Review Type are now part of the key, so a
        # sibling Source's commitment can no longer suppress this queue and a
        # HCR queue can no longer land on the CR child.
        child["_stdClient"] = standardized_client
        if authored_inventory_idx:
            _own_keys = inventory_owner_keys(child)
            _authored = authored_inventory_idx
            _hits = [(k, _authored[k]) for k in _own_keys if k in _authored]
        else:
            # No authored index supplied: fall back to the legacy type-grain
            # key. Absent the Source / Project Year / Review Type dimensions
            # this is exactly the pre-§D behaviour — less precise, but a real
            # answer. Silently reporting zero units instead would turn "this
            # caller did not index Source" into "this queue is empty".
            _lk = (standardized_client, child.get("segment", ""),
                   child.get("programBucket", ""),
                   str(child.get("codingType") or ""))
            _lv = (type_inventory_idx or {}).get(_lk)
            _own_keys = [_lk] if _lv else []
            _hits = [(_lk, _lv)] if _lv else []
        _open = sum(v["open"] for _, v in _hits)
        _wage = sum(v["weighted_age"] for _, v in _hits)
        child["typeInventoryOwnerKeys"] = [list(k) for k, _ in _hits]

        if not _own_keys:
            _reason = (INV_OWN_SOURCE_UNREACHABLE
                       if (child.get("source") or "") not in INVENTORY_REACHABLE_SOURCES
                       else INV_OWN_UNOWNED_GRAIN)
            child["typeOpenInventory"] = None
            child["typeAvgInventoryAge"] = None
            child["typeDoh"] = None
            child["typeGoalRateDoh"] = None
            child["typeInventoryState"] = INV_NA
            child["typeInventoryOwnership"] = _reason
            child["typeInventoryBasis"] = TYPE_INV_BASIS_NO_FEED
            child["typeDohBasis"] = _reason
        elif not _hits or _open <= 0:
            child["typeOpenInventory"] = 0.0 if _hits else None
            child["typeAvgInventoryAge"] = None
            child["typeDoh"] = None
            child["typeGoalRateDoh"] = None
            child["typeInventoryState"] = INV_NA
            child["typeInventoryOwnership"] = INV_OWN_MATCHED
            child["typeInventoryBasis"] = (
                TYPE_INV_BASIS_NO_OPEN if _hits else TYPE_INV_BASIS_NO_FEED)
            child["typeDohBasis"] = ("No open units at this grain" if _hits
                                     else INV_OWN_UNOWNED_GRAIN)
        else:
            # OBSERVED DOH — open units ÷ this type's own trailing per-
            # business-day chart throughput, over the exact seven business
            # dates the N-A1 helper now guarantees.
            last7 = child.get("last7Charts") or 0.0
            throughput = (last7 / biz_days) if biz_days > 0 else 0.0
            doh = (_open / throughput) if throughput > 0 else None

            # AT-GOAL DOH — hold the recent productive-hours ALLOCATION
            # constant and change only the productivity, to the type's
            # approved goal. That isolates the recovery opportunity from a
            # staffing change. CPH alone gives no calendar-day denominator:
            # with no recent hours there is nothing to hold constant, and
            # 6.5 h × one coder would be single-coder workdays, not DOH.
            hrs7 = child.get("last7ProductiveHours")
            g_cph = child.get("typeGoalCph")
            if not child.get("typeGoalSupported") or not g_cph or g_cph <= 0:
                goal_doh, goal_basis = None, (
                    "Goal-rate DOH unsupported — no approved goal for this "
                    "Coding Type at L0 or L3")
            elif not hrs7 or hrs7 <= 0 or biz_days <= 0:
                goal_doh, goal_basis = None, DOH_CANNOT_EVALUATE_NO_HOURS
            else:
                goal_daily_charts = (hrs7 / biz_days) * g_cph
                goal_doh = (_open / goal_daily_charts
                            if goal_daily_charts > 0 else None)
                goal_basis = (f"Recent productive hours held constant; "
                              f"productivity set to the approved goal "
                              f"{g_cph:,.2f} CPH")

            child["typeOpenInventory"] = _open
            child["typeAvgInventoryAge"] = (_wage / _open) if _open > 0 else None
            child["typeDoh"] = doh
            child["typeGoalRateDoh"] = goal_doh
            child["typeGoalRateDohBasis"] = goal_basis
            child["typeInventoryState"] = inventory_health_for_doh(doh, _open)
            child["typeInventoryOwnership"] = INV_OWN_MATCHED
            child["typeInventoryBasis"] = TYPE_INV_BASIS_GRAIN
            child["typeDohBasis"] = ("Observed rate over the trailing "
                                     f"{DOH_WINDOW_BDAYS} business days")

        # Provisional until the card-level election runs: a child holds the
        # queue only if `_elect_type_inventory_owners` leaves it holding it.
        child["typeInventoryShared"] = False
        child["typeInventoryOwnerWindow"] = ""
        child["mixCaveats"] = _child_mix_caveats(child)

    # Total variation distance — the share of delivered volume sitting in a
    # different type than planned.
    if committed_total <= 0 or attributed_total <= 0 or len(children) == 0:
        parent_deviation = None
    else:
        parent_deviation = deviation_sum / 2.0

    # ---- §D.2/§D.5 — PARENT INVENTORY IS Σ CHILD INVENTORIES ---------------
    # Not a peer number read from a program-level index, which is what let the
    # parent show 29,208 while its children showed 28,885 and 323: the same
    # units counted once at each grain, with no way for a reader to tell the
    # rollup from a duplicate. And parent DOH is Σ units ÷ Σ daily throughput,
    # NEVER an average of child DOH — averaging ratios weights a tiny queue
    # equally with a huge one and answers a question nobody asked.
    _owning = [c for c in children if (c.get("typeOpenInventory") or 0) > 0]
    if _owning:
        _p_units = sum(c["typeOpenInventory"] for c in _owning)
        _p_daily = sum(((c.get("last7Charts") or 0.0) / biz_days)
                       for c in _owning) if biz_days > 0 else 0.0
        _p_goal_daily = 0.0
        _goal_ok = True
        for c in _owning:
            _h = c.get("last7ProductiveHours") or 0.0
            _g = c.get("typeGoalCph")
            if not c.get("typeGoalSupported") or not _g or _g <= 0 or _h <= 0:
                _goal_ok = False
                break
            _p_goal_daily += (_h / biz_days) * _g
        parent["typeRollupOpenInventory"] = _p_units
        parent["typeRollupDoh"] = ((_p_units / _p_daily) if _p_daily > 0
                                   else None)
        parent["typeRollupGoalRateDoh"] = (
            (_p_units / _p_goal_daily)
            if (_goal_ok and _p_goal_daily > 0) else None)
        parent["typeRollupChildren"] = len(_owning)
        parent["typeRollupBasis"] = (
            "Σ child open units ÷ Σ child daily throughput — recomputed from "
            "the children, never an average of their ratios")
    else:
        parent["typeRollupOpenInventory"] = None
        parent["typeRollupDoh"] = None
        parent["typeRollupGoalRateDoh"] = None
        parent["typeRollupChildren"] = 0
        parent["typeRollupBasis"] = "No child of this window owns an open queue"

    work_functions = sorted({
        str(c.get("workFunction") or "") for c in children
        if c.get("workFunction")})
    parent["codingTypeChildren"] = children
    parent["codingTypeCount"] = len(children)
    parent["codingTypes"] = [str(c.get("codingType") or "") for c in children]
    parent["workFunctions"] = work_functions
    parent["mixDeviation"] = parent_deviation
    parent["mixState"] = _mix_state_for(parent_deviation, len(children))
    # A parent CPH that spans more than one coding type is a blended rate
    # across different work, and must read as a rollup rather than as the
    # rate of anything in particular.
    parent["cphIsRollup"] = len(children) > 1
    parent["goalHasTypeDroppedFallback"] = any(
        c.get("goalProvenance") == "TYPE_DROPPED" for c in children)
    return parent


def _elect_type_inventory_owners(nested_rows: list[dict], today_iso: str) -> int:
    """D5 — single representation of a Coding Type queue ACROSS parents.

    A type-inventory grain is (Segment × Program_Bucket × Coding_Type) within
    one card. The feed has no season / Review Type / deadline split at that
    grain, so several parent windows can carry the same queue. Exactly ONE
    child displays it; the rest say where it is shown.

    This is D-42's parent-level rule applied one grain down, using the SAME
    ranking function (`inventory_owner_rank_key`) so both grains elect "the
    most active window" by identical logic. The key is a TOTAL order over the
    candidate set — the parent's (project_year, start, deadline) window plus
    its Review Type and Source as final tiebreakers — so no two candidates can
    tie and the election cannot depend on iteration order (6.5.F2 / 6.5.F3).

    Returns the number of grains that were shared by more than one parent.
    """
    by_grain: dict[tuple, list[tuple]] = defaultdict(list)
    for parent in nested_rows:
        for child in (parent.get("codingTypeChildren") or []):
            if child.get("typeOpenInventory") is None:
                continue
            # §D.2 — the grain is the AUTHORED inventory key the child owns,
            # not (segment, bucket, coding type). Those three dropped Review
            # Type, so Elevance's CR/FTC child (28,885 units) and its HCR/FTC
            # child (323 units) were treated as one grain and made to compete
            # for a single owner — one real queue was suppressed as a
            # duplicate of a queue it is not. Now two children compete only
            # when they claim the SAME authored key, which is exactly when
            # they would otherwise show the same units twice: a CR and a PHY
            # child both resolve to the feed's `PHY` row and must elect one
            # owner, while CR and HCR resolve to different rows and both
            # display.
            grain = tuple(tuple(k) for k in
                          (child.get("typeInventoryOwnerKeys") or []))
            if not grain:
                continue
            rank = (
                inventory_owner_rank_key(
                    (parent.get("projectYear"), parent.get("startDate"),
                     parent.get("completionDeadline")), today_iso),
                str(parent.get("reviewType") or ""),
                str(parent.get("source") or ""),
            )
            by_grain[grain].append((rank, parent, child))

    shared = 0
    for grain in sorted(by_grain):
        candidates = sorted(by_grain[grain],
                            key=lambda c: tuple(
                                "" if x is None else x for x in c[0][0]) + c[0][1:])
        _, owner_parent, owner_child = candidates[-1]
        is_shared = len(candidates) > 1
        if is_shared:
            shared += 1
        owner_label = (f'{owner_parent.get("source") or "—"} · '
                       f'{_season_label(owner_parent.get("projectYear"), owner_parent.get("startDate"), owner_parent.get("completionDeadline"))}'
                       f'{" · " + owner_parent["reviewType"] if owner_parent.get("reviewType") else ""}')
        owner_child["typeInventoryShared"] = is_shared
        owner_child["typeInventoryOwnerWindow"] = owner_label
        for _, _p, child in candidates[:-1]:
            # NEVER 0 and never blank — the queue is real, it is simply
            # represented on another row. Suppressing the ratio too: a
            # correct ratio over a numerator that belongs elsewhere is still
            # a claim about this row that the feed does not support.
            child["typeOpenInventory"] = None
            child["typeAvgInventoryAge"] = None
            child["typeDoh"] = None
            # At-goal DOH is a ratio over the SAME numerator and must be
            # suppressed with it. Leaving it behind produced the exact
            # contradiction this block exists to prevent: a row showing no
            # open units beside a confident days-on-hand figure derived from
            # units it does not own.
            child["typeGoalRateDoh"] = None
            child["typeGoalRateDohBasis"] = ""
            child["typeInventoryState"] = INV_NA
            child["typeInventoryShared"] = False
            child["typeInventoryOwnership"] = INV_OWN_NOT_ELECTED
            child["typeInventoryBasis"] = TYPE_INV_BASIS_ELSEWHERE
            child["typeDohBasis"] = INV_OWN_NOT_ELECTED
            child["typeInventoryOwnerWindow"] = owner_label
            child["mixCaveats"] = _child_mix_caveats(child)
    return shared


def _child_mix_caveats(child: dict) -> list[str]:
    """Plain-language reasons a child's numbers need qualifying. Empty list
    when nothing needs saying — an empty caveat is not rendered."""
    out: list[str] = []
    if child.get("goalProvenance") == "TYPE_DROPPED":
        out.append("CPH goal comes from a fallback that drops Coding Type — "
                   "it is not a goal for this type, so no type-level "
                   "performance verdict is drawn from it")
    elif child.get("goalProvenance") == "UNRESOLVED":
        out.append("No CPH goal resolves for this type — its volume stays in "
                   "production totals and out of goal-valued conclusions")
    cov = child.get("goalCoverage")
    if cov and cov.get("hasUnresolved"):
        out.append(f"Goal coverage {cov['resolvedPct']*100:.0f}% of attributed "
                   f"minutes")
    if (child.get("allocatedShare") or 0.0) > 0.5 and (
            child.get("seasonToDate") or 0) > 0:
        out.append("Most of this type's completed volume was allocated "
                   "pro-rata from pooled program-level actuals")
    if child.get("workFunction") == coding_type_map.WORK_FUNCTION_UNMAPPED:
        out.append("Coding Type is not on the authorized allowlist, so its "
                   "work function is undeclared")
    if child.get("typeInventoryBasis") == TYPE_INV_BASIS_NO_FEED:
        out.append("Open inventory is not measured at Coding Type grain for "
                   "this source")
    if child.get("typeInventoryBasis") == TYPE_INV_BASIS_ELSEWHERE:
        out.append("This Coding Type's open queue is shared across sibling "
                   "windows and is displayed once, on "
                   + (child.get("typeInventoryOwnerWindow")
                      or "the most-active window"))
    return out


def _index_inventory_by_grain(inv_rows: list[dict], mapping: dict) -> dict[tuple, dict]:
    """Build {(StandardizedClient, Segment, Program_Bucket): {open, days_old, ...}}.

    Inventory rows go through Client_Mapping at index time when the caller has
    not already enriched them. Already-enriched ``StandardizedClient`` values
    are authoritative so this index cannot undo the governed Housecalls
    rollup. Rows with the same grain are summed across Review_Type variants —
    this matches the rollup rule for the nested card row (PHY + HCR both fall
    into Chart_Review).
    """
    out: dict[tuple, dict] = defaultdict(lambda: {"open": 0.0, "weighted_age": 0.0,
                                                  "under_sla": 0.0, "over_sla": 0.0,
                                                  "row_count": 0})
    for r in inv_rows:
        std = _inventory_standardized_client(r, mapping)
        if not std:
            continue
        seg = r.get("Segment", "")
        pb  = _canon_program_bucket(r.get("Program_Bucket", ""))
        key = (std, seg, pb)
        bucket = out[key]
        bucket["open"]         += r["Total_Open"]
        bucket["weighted_age"] += r["Total_Open"] * r["Avg_DaysOld"]
        bucket["under_sla"]    += r["Total_Under_SLA"]
        bucket["over_sla"]     += r["Total_AtOrOver_SLA"]
        bucket["row_count"]    += 1
    return dict(out)


def _seven_biz_day_throughput(
    rows_for_grain: list[dict],
    today: date,
    seven_back_iso: str,
) -> float:
    """Avg per-business-day chart throughput over the last 7 business days
    ending on `today`. Returns 0.0 when no charts produced (caller should
    treat that as 'no signal' — DOH undefined)."""
    last7 = [r for r in rows_for_grain
             if seven_back_iso <= r["StatusDate"] <= today.isoformat()]
    if not last7:
        return 0.0
    charts = sum(r["Chart_Count"] for r in last7)
    biz_days = _working_days_in_range(
        datetime.strptime(seven_back_iso, "%Y-%m-%d").date(),
        today,
    )
    return charts / biz_days if biz_days > 0 else 0.0


def _seven_biz_days_back(today: date) -> str:
    """ISO date of the start of the trailing-DOH_WINDOW_BDAYS-business-day
    window ending today (inclusive).

    N-A1 (2026-08-24). This used to walk back 7 business days from `today`
    WITHOUT counting `today`, then hand back a window that also contained
    `today` — so the window labelled "last 7 business days" held EIGHT
    business dates on a weekday anchor and seven on a weekend anchor. Every
    per-business-day rate computed over it (observed DOH throughput, the card
    sparkline, the type-level throughput used by at-goal DOH) was therefore
    divided by a denominator that changed with the day of the week the build
    ran on. The window is now produced by the ONE business-day calendar, whose
    contract is `business_days_in_range(start, today) == DOH_WINDOW_BDAYS` on
    every anchor.
    """
    return business_days.business_days_back(today, DOH_WINDOW_BDAYS).isoformat()


def _within_tol(a_iso: str | None, b_iso: str | None,
                tol: int = SEASON_COLLAPSE_TOLERANCE_DAYS) -> bool:
    """True when two ISO dates are within `tol` days of each other. Falls back
    to string equality when either side is unparseable/None."""
    da, db = _parse_iso(a_iso), _parse_iso(b_iso)
    if da is None or db is None:
        return a_iso == b_iso
    return abs((da - db).days) <= tol


def _window_contains(window: tuple, status_date_iso: str) -> bool:
    """True when `status_date_iso` falls inside the season `window`
    (start, deadline, review_type) — containment is on the date endpoints
    only; the Review_Type element is lane logic, not containment. A None
    endpoint is treated as open on that side (preserves the legacy
    "≥ Start_Date, no deadline cap" behaviour for a half-dated window).
    The undated window (None, None, ...) contains nothing — it is a sink
    for undated commitments / orphan actuals, not a season."""
    start, deadline = window[0], window[1]
    if start is None and deadline is None:
        return False
    if start is not None and status_date_iso < start:
        return False
    if deadline is not None and status_date_iso > deadline:
        return False
    return True


def _canonical_season_windows(
    commitments_for_client: list[dict],
    collapse_log: list[str] | None = None,
    client_label: str = "",
) -> tuple[dict[tuple, list[tuple]], dict[tuple, dict[tuple, tuple]]]:
    """Derive the canonical season windows per
    (Source, Segment, Program_Bucket, Project_Year) from the commitments'
    (Start_Date, Completion_Deadline, Review_Type) triples (Part A; D-28).

    D-28 (v1.4): windows are REVIEW_TYPE-GRAINED. Wave 1 Coding Type adds the
    committed CODING TYPE to that identity, so a window is a 4-tuple
    (start, deadline, review_type, coding_type) — the TYPE grain. The PARENT
    grain is the same window without `coding_type`; a parent is always the
    rollup of its authored type windows, never an additive peer.
    Two windows of the SAME Review_Type AND the SAME Coding_Type
    whose Start AND Deadline are each within SEASON_COLLAPSE_TOLERANCE_DAYS
    days collapse into one season (data dupes). Cross-Review_Type and
    cross-Coding_Type windows NEVER collapse — PHY and HCR seasons one day
    apart stay two rows, and so do FTC and SLR.
    The former same-start merge (D-20) is retired: windows sharing a
    Start_Date but carrying different deadlines (Review_Type splits or
    post-mapping state-plan rollups) stay distinct; the actuals-splitting
    problem the merge papered over is handled by the two-lane attribution
    in `_aggregate_actuals_to_grain` (D-29).

    Commitments missing BOTH dates funnel to one undated sink window
    (None, None, "", coding_type) per grain AND coding type — Review_Type-less
    but NOT type-less, because orphan actuals of one coding type must never
    land in another type's sink. Half-dated windows keep their Review_Type and
    Coding_Type and stay distinct.

    Returns:
      windows_by_grain: {(src,seg,pb,py): [(start,deadline,rt,ct), ...]}
      raw_to_canon:     {(src,seg,pb,py): {(raw_start,raw_deadline,rt,ct):
                          (canon_start,canon_deadline,rt,ct)}}
    `collapse_log`, when supplied, gets one line per same-RT near-dup
    collapse.
    """
    raw_by_grain: dict[tuple, set] = defaultdict(set)
    for c in commitments_for_client:
        py = c.get("Project_Year")
        if py is None:
            continue
        try:
            py_int = int(py)
        except (TypeError, ValueError):
            continue
        grain = (c.get("Source", ""), c.get("Segment", ""),
                 c.get("_program_bucket_canon", ""), py_int)
        raw_by_grain[grain].add((
            c.get("Start_Date"), c.get("Completion_Deadline"),
            (str(c.get("Review_Type") or "").strip()),
            (str(c.get("Coding_Type") or "").strip()),
        ))

    windows_by_grain: dict[tuple, list[tuple]] = {}
    raw_to_canon: dict[tuple, dict[tuple, tuple]] = {}
    for grain, raws in raw_by_grain.items():
        dated = sorted(w for w in raws if w[0] is not None and w[1] is not None)
        partial = sorted(w for w in raws if (w[0] is None) ^ (w[1] is None))
        has_undated = any(w[0] is None and w[1] is None for w in raws)

        canon_list: list[tuple] = []
        mapping: dict[tuple, tuple] = {}
        for w in dated:
            # Same-Review_Type near-dup collapse only (D-28 narrows D-05),
            # further narrowed to same-Coding_Type (Wave 1): a candidate
            # representative must share the Review_Type AND the Coding_Type
            # AND both endpoints within tolerance. Cross-RT and cross-type
            # near-dups stay distinct.
            rep = next(
                (r for r in canon_list
                 if r[2] == w[2] and r[3] == w[3]
                 and _within_tol(w[0], r[0]) and _within_tol(w[1], r[1])),
                None,
            )
            if rep is None:
                canon_list.append(w)
                mapping[w] = w
            else:
                mapping[w] = rep
                if collapse_log is not None:
                    collapse_log.append(
                        f"{grain[0]}·{grain[1]}·{grain[2]}·{grain[3]}: "
                        f"collapsed near-duplicate window {w} into {rep} "
                        f"(same Review_Type + Coding_Type, "
                        f"≤{SEASON_COLLAPSE_TOLERANCE_DAYS}d apart)"
                    )

        # Half-dated windows stay distinct (cannot tolerance-compare a missing
        # endpoint); each maps to itself.
        for w in partial:
            canon_list.append(w)
            mapping[w] = w
        if has_undated:
            # Undated sink is Review_Type-less but Coding_Type-KEYED: any
            # undated commitment row of a given coding type maps onto that
            # type's sink, and orphan actuals of that type join it. One sink
            # per coding type, never one shared sink, so unplanned production
            # of type A cannot be absorbed by type B's undated commitment.
            undated_types = sorted({
                w[3] for w in raws if w[0] is None and w[1] is None})
            for w in raws:
                if w[0] is None and w[1] is None:
                    mapping[w] = (None, None, "", w[3])
            for _ct in undated_types:
                canon_list.append((None, None, "", _ct))
        windows_by_grain[grain] = canon_list
        raw_to_canon[grain] = mapping
    return windows_by_grain, raw_to_canon


#: The PARENT display grain is the TYPE calculation grain minus Coding_Type.
#: Wave 2: the calculation stays at the type grain (Wave 1) and the Pulse
#: table renders the parent window as a ROLLUP of its coding-type children —
#: never as a peer beside them, so nothing is counted twice.
PARENT_GRAIN_LENGTH = 7


def parent_grain_key(type_key: tuple) -> tuple:
    """(source, seg, pb, project_year, start, deadline, review_type)."""
    return tuple(type_key[:PARENT_GRAIN_LENGTH])


def _empty_grain_bucket() -> dict:
    return {
        "season_to_date_charts": 0.0, "season_to_date_minutes": 0.0,
        "mtd_charts": 0.0, "mtd_minutes": 0.0,
        "seven_day_volume": defaultdict(float),
        "rows": [],
        "measured_charts": 0.0, "allocated_charts": 0.0,
        "late_tail_charts": 0.0, "edf_allocated_charts": 0.0,
    }


def _merge_grain_buckets(buckets: list[dict]) -> dict:
    """Σ of several type-grain buckets into one parent-grain bucket.

    Every quantity is additive by construction (charts, minutes, attributed
    lanes, per-day volume, and the (row, weight) exposure pairs), which is
    what makes `parent = Σ types` exact rather than approximate. Nothing is
    re-derived from the parent's own window — a parent has no production of
    its own.
    """
    out = _empty_grain_bucket()
    for b in buckets:
        for field in ("season_to_date_charts", "season_to_date_minutes",
                      "mtd_charts", "mtd_minutes", "measured_charts",
                      "allocated_charts", "late_tail_charts",
                      "edf_allocated_charts"):
            out[field] += b.get(field, 0.0)
        out["rows"].extend(b.get("rows", []))
        for day, vol in (b.get("seven_day_volume") or {}).items():
            out["seven_day_volume"][day] += vol
    return out


def _aggregate_actuals_to_grain(
    rows_for_client: list[dict],
    commitments_for_client: list[dict],
    windows_by_grain: dict[tuple, list[tuple]],
    today_iso: str,
    filtered_actuals: list[dict] | None = None,
    standardized_client: str = "",
    committed_by_window: dict[tuple, float] | None = None,
) -> dict[tuple, dict]:
    """Aggregate `rows_for_client` to the nested-row grain — D-29 two-lane
    attribution (v1.4 Loop A). Output is keyed by the 8-tuple
    (source, seg, pb, project_year, start, deadline, review_type,
    coding_type) — one bucket per Review_Type × Coding_Type season window.

    LANE 0 — CODING TYPE (Wave 1), applied BEFORE either existing lane. An
    actuals row may only see windows whose committed Coding Type matches its
    own `Coding_Type` and whose derived Work Function therefore matches too
    (`coding_type.is_compatible`). FTC production can never attribute to an
    AIER/SLR/Informed_Audit commitment, and Informed_Audit production can
    never attribute to a coding commitment. Because the candidate set is
    narrowed per type, over-delivery in one type cannot consume another
    type's remaining demand: `remaining` is held per type window.
    Production whose type has no compatible commitment at the grain stays in
    aggregate actual production and is classified `no_commitment_for_grain`
    (with its Coding_Type / Work_Function on the filtered row) — unplanned
    type production, explicit, never silently absorbed.

    LANE 1 — MEASURED Review_Type. Rows whose Review_Type canonicalizes via
    ACTUALS_REVIEW_TYPE_CANON (PHY/HCR/IOA/RADV/Housecalls tags) attribute
    ONLY to a matching-Review_Type window, weight 1.0:
      · containing own-RT window → latest Start_Date ≤ StatusDate wins
        (unchanged single-winner rule, narrowed to the RT lane);
      · own-RT window(s) exist but none contains the date, while SOME window
        at the grain does (sibling envelope) → the row still credits its
        own-RT window (latest started), flagged `late_tail` — delivered
        volume counts, lateness stays visible; never re-routed to another RT;
      · own-RT window doesn't exist at this grain at all → the tag exists but
        the commitment isn't split that way: falls through to the POOLED lane
        (rt_unmatched_pooled).

    LANE 2 — POOLED. Untagged rows (Review_Type "CR"/blank/unknown → None)
    and rt-unmatched measured rows allocate across ALL containing windows
    PRO-RATA BY REMAINING COMMITTED VOLUME (remaining = committed − measured,
    computed ONCE after the measured pass — deterministic, order-independent).
    All-zero remainders fall back to committed-volume weights, then to an
    equal split (actuals-only windows). Charts/minutes split fractionally;
    `rows` entries are (row, weight) pairs so CPH blends stay
    exposure-correct downstream.

    EDF SHADOW (diagnostic only, CG.7): the pooled mass is also allocated
    earliest-deadline-first into `edf_allocated_charts` so the caller can
    flag windows whose pace status is allocation-sensitive. Production
    numbers are ALWAYS the pro-rata lane.

    Drop taxonomy is unchanged from the pre-D-28 engine: a row with no
    containing window at a grain that HAS real windows drops
    `out_of_season_window`; a grain with no windows routes to the undated
    sink + `no_commitment_for_grain`; missing Project_Year drops
    `missing_project_year`. Containment is date-only, so the drop set is
    identical to the former merged-window envelope (CG.2a/CG.2c).
    """
    today_dt = datetime.strptime(today_iso, "%Y-%m-%d").date()
    seven_back = _seven_biz_days_back(today_dt)
    committed_by_window = committed_by_window or {}

    # (src, seg, pb) 3-tuples present in commitments — used to flag a dropped
    # actuals row as "would_have_joined_pre_fix" (matches a commitment when
    # Project_Year / season are ignored → an attribution leak, not a fully
    # orphan actual).
    commit_3tuples: set[tuple] = set()
    for c in commitments_for_client:
        seg_pre = c.get("Segment", "")
        pb_pre = c.get("_program_bucket_canon", "")
        if seg_pre and pb_pre:
            commit_3tuples.add((c.get("Source", ""), seg_pre, pb_pre))

    grains: dict[tuple, dict] = {}
    today_month = today_iso[:7]

    _new_bucket = _empty_grain_bucket

    def _accumulate(key: tuple, r: dict, frac: float, status_date: str,
                    measured: bool, late_tail: bool = False) -> None:
        bucket = grains.setdefault(key, _new_bucket())
        charts = (r.get("Chart_Count", 0) or 0) * frac
        minutes = (r.get("Minutes", 0) or 0) * frac
        bucket["rows"].append((r, frac))
        # season-to-date counts attributed actuals up to today; the upper
        # window bound is enforced by attribution (late-tail rows excepted,
        # by design — delivered volume counts).
        if status_date <= today_iso:
            bucket["season_to_date_charts"]  += charts
            bucket["season_to_date_minutes"] += minutes
            if measured:
                bucket["measured_charts"] += charts
            else:
                bucket["allocated_charts"] += charts
            if late_tail:
                bucket["late_tail_charts"] += charts
        if status_date[:7] == today_month and status_date <= today_iso:
            bucket["mtd_charts"]  += charts
            bucket["mtd_minutes"] += minutes
        if seven_back <= status_date <= today_iso:
            bucket["seven_day_volume"][status_date] += charts

    def _log_drop(reason: str, src, seg, pb, py_val, status_date, chart_count,
                  commit_start="", joinable=False, coding_type="",
                  work_function="") -> None:
        if filtered_actuals is not None:
            is_ioa_slr = (
                str(pb or "").strip().casefold() == "ioa"
                and coding_type_map.comparison_key(coding_type) == "slr"
            )
            if (is_ioa_slr
                    and str(standardized_client or "").strip().casefold()
                    != "elevance"):
                return
            filtered_actuals.append({
                "Client": standardized_client,
                "Source": src, "Segment": seg, "Program_Bucket": pb,
                "Project_Year": py_val,
                # Wave 1: the unmatched population is now readable BY TYPE,
                # so unplanned type production is a named quantity rather
                # than an undifferentiated leak.
                "Coding_Type": coding_type,
                "Work_Function": work_function,
                "StatusDate": status_date,
                "CommitStartDate": commit_start,
                "Chart_Count": chart_count,
                "Reason": reason,
                "would_have_joined_pre_fix": joinable,
            })

    # -------- pass 1: measured lane; pooled rows deferred ----------------
    pooled_pending: list[tuple] = []  # (row, sps_py, containing windows, date)
    for r in rows_for_client:
        rc = r.get("Review_Case") or ""
        pb = _canon_program_bucket(rc)
        seg = r.get("Segment", "")
        src = (r.get("Source") or "").strip()
        if not pb:
            continue
        py = r.get("Project_Year")
        joinable_pre_fix = (src, seg, pb) in commit_3tuples
        status_date = r.get("StatusDate", "")
        chart_count = r.get("Chart_Count", 0)
        # LANE 0 — the row's own committed coding type + derived work
        # function. Resolved once per row through the central mapping.
        ct_res = coding_type_map.work_function_for(r.get("Coding_Type"))
        ct_canon = ct_res["codingType"]
        ct_key = coding_type_map.comparison_key(ct_canon)
        ct_wf = ct_res["workFunction"]
        if py is None or py == "":
            # No Project_Year → cannot be matched to a commitment grain.
            _log_drop("missing_project_year", src, seg, pb, "",
                      status_date, chart_count, joinable=joinable_pre_fix,
                      coding_type=ct_canon, work_function=ct_wf)
            continue
        try:
            py_int = int(py)
        except (TypeError, ValueError):
            _log_drop("missing_project_year", src, seg, pb, py,
                      status_date, chart_count, joinable=joinable_pre_fix,
                      coding_type=ct_canon, work_function=ct_wf)
            continue

        sps_py = (src, seg, pb, py_int)
        # LANE 0: only windows of a COMPATIBLE coding type (and therefore of
        # the same derived work function) are visible to this row. An
        # unmapped type sees nothing — fail closed.
        windows = ([w for w in windows_by_grain.get(sps_py, [])
                    if coding_type_map.comparison_key(w[3]) == ct_key]
                   if ct_res["mapped"] else [])
        # Real (dated / half-dated) windows are containment candidates; the
        # undated (None, None, "", ct) window is a sink, never a candidate.
        real_windows = [w for w in windows
                        if not (w[0] is None and w[1] is None)]
        containing = [w for w in real_windows
                      if _window_contains(w, status_date)]
        rt = ACTUALS_REVIEW_TYPE_CANON.get(
            str(r.get("Review_Type") or "").strip())

        if rt is not None:
            matching = [w for w in real_windows if w[2] == rt]
            m_containing = [w for w in matching
                            if _window_contains(w, status_date)]
            if m_containing:
                # Latest Start_Date ≤ StatusDate wins within the RT lane.
                win = max(m_containing, key=lambda w: (w[0] or ""))
                _accumulate(sps_py + win, r, 1.0, status_date, measured=True)
                continue
            if matching and containing:
                # D-29 late tail: own-RT window's dates don't contain the
                # row but a sibling window does (the old merged envelope
                # would have absorbed it). Credit the own-RT window —
                # latest window already started; if none started (early
                # tail), the latest window overall. Flagged, never dropped,
                # never re-routed to another Review_Type.
                started = [w for w in matching if (w[0] or "") <= status_date]
                win = max(started or matching,
                          key=lambda w: (w[0] or "", w[1] or ""))
                _accumulate(sps_py + win, r, 1.0, status_date,
                            measured=True, late_tail=True)
                continue
            if containing:
                # Tagged, but the commitment isn't split into this RT at
                # this grain → pooled fallback across containing windows.
                pooled_pending.append((r, sps_py, tuple(containing),
                                       status_date))
                continue
        else:
            if containing:
                pooled_pending.append((r, sps_py, tuple(containing),
                                       status_date))
                continue

        # No containing window in any lane. Distinguish "grain has seasons
        # but this row is outside all of them" from "grain has no window".
        if real_windows:
            nearest_start = min((w[0] for w in real_windows if w[0]),
                                default="")
            _log_drop("out_of_season_window", src, seg, pb, py_int,
                      status_date, chart_count, commit_start=nearest_start,
                      joinable=joinable_pre_fix,
                      coding_type=ct_canon, work_function=ct_wf)
            continue

        # No compatible commitment window at all → route to THIS CODING
        # TYPE's undated sink bucket so the unplanned/unmatched type
        # production still surfaces as a nested row (commitment 0), and log
        # it. season-to-date stays 0 (no window to be in-season).
        key = sps_py + (None, None, "", ct_canon)
        bucket = grains.setdefault(key, _new_bucket())
        bucket["rows"].append((r, 1.0))
        if status_date[:7] == today_month and status_date <= today_iso:
            bucket["mtd_charts"]  += r["Chart_Count"]
            bucket["mtd_minutes"] += r["Minutes"]
        if seven_back <= status_date <= today_iso:
            bucket["seven_day_volume"][status_date] += r["Chart_Count"]
        _log_drop("no_commitment_for_grain", src, seg, pb, py_int,
                  status_date, chart_count, joinable=joinable_pre_fix,
                  coding_type=ct_canon, work_function=ct_wf)

    # -------- pass 2: pooled pro-rata allocation + EDF shadow -------------
    # Remaining capacity per window = committed − measured, computed ONCE
    # (deterministic; not updated per pooled row).
    remaining: dict[tuple, float] = {}
    for key, committed in committed_by_window.items():
        measured = grains[key]["measured_charts"] if key in grains else 0.0
        remaining[key] = max(0.0, (committed or 0.0) - measured)
    edf_remaining = dict(remaining)

    for r, sps_py, containing, status_date in pooled_pending:
        win_keys = [sps_py + w for w in containing]
        weights = [remaining.get(k, 0.0) for k in win_keys]
        if sum(weights) <= 0:
            weights = [(committed_by_window.get(k, 0.0) or 0.0)
                       for k in win_keys]
        if sum(weights) <= 0:
            weights = [1.0] * len(win_keys)
        total_w = sum(weights)
        for k, wgt in zip(win_keys, weights):
            frac = wgt / total_w
            if frac <= 0:
                continue
            _accumulate(k, r, frac, status_date, measured=False)

        # EDF shadow (diagnostic): fill earliest deadline's remaining
        # capacity first; residual lands on the latest-deadline window.
        charts = (r.get("Chart_Count", 0) or 0)
        if charts and status_date <= today_iso:
            ordered = sorted(win_keys,
                             key=lambda k: (k[5] or "9999-12-31", k[6], k[7]))
            left = float(charts)
            for k in ordered[:-1]:
                take = min(edf_remaining.get(k, 0.0), left)
                if take > 0:
                    grains.setdefault(k, _new_bucket())
                    grains[k]["edf_allocated_charts"] += take
                    edf_remaining[k] = edf_remaining.get(k, 0.0) - take
                    left -= take
                if left <= 0:
                    break
            if left > 0:
                k = ordered[-1]
                grains.setdefault(k, _new_bucket())
                grains[k]["edf_allocated_charts"] += left
                edf_remaining[k] = max(0.0,
                                       edf_remaining.get(k, 0.0) - left)
    return grains


def _client_seven_day_volume(
    rows_for_client: list[dict],
    today: date,
) -> list[dict]:
    """Card-header sparkline: DOH_WINDOW_BDAYS business days of total client
    volume. Exactly one entry per business date in the same window the DOH
    denominator uses — the enumeration and the count come from the one
    business-day calendar, so the sparkline can never show a different number
    of days than the rate was divided by."""
    seven_back_iso = _seven_biz_days_back(today)
    by_day: dict[str, float] = defaultdict(float)
    for r in rows_for_client:
        d = r["StatusDate"]
        if seven_back_iso <= d <= today.isoformat():
            by_day[d] += r["Chart_Count"]
    start = datetime.strptime(seven_back_iso, "%Y-%m-%d").date()
    return [
        {"date": d.isoformat(), "volume": round(by_day.get(d.isoformat(), 0))}
        for d in business_days.business_dates_in_range(start, today)
    ]


def _resolve_grain_cph(
    rows: list[tuple],
    resolver,
) -> tuple[float | None, float | None, dict | None, int | None, dict | None]:
    """Minutes-weighted blend of (cph_goal, baseline) for the rows + the
    3-bucket goal-coverage distribution + the worst RESOLVED match level +
    the authoritative coverage metadata (cph_goals.coverage_meta).

    Goal-integrity contract: the blend covers RESOLVED (L0-L5) exposure
    only. UNRESOLVED rows (lookup returns (None, None, None)) stay out of
    the goal/baseline numerators AND denominators; their minutes are
    tracked in the coverage metadata and the dist's `unresolved` bucket.
    Zero resolved exposure → cph_goal None (never a substitute).

    D-29: `rows` is a list of (row, weight) pairs — weight 1.0 for measured
    attribution, fractional for pooled pro-rata allocation — so the goal
    blend stays exposure-weighted on the minutes actually attributed to
    this window."""
    if not rows or resolver is None:
        return None, None, None, None, None, None
    goal_minutes = 0.0
    unresolved_minutes = 0.0
    blended_goal_minx = 0.0
    blended_base_minx = 0.0
    baseline_minutes = 0.0
    level_minutes: dict[int, float] = defaultdict(float)
    worst_level = -1
    for r, w in rows:
        m = (r.get("Minutes", 0) or 0) * w
        if m <= 0:
            continue
        cph, base, lvl = resolver.lookup(
            r.get("Client", ""), r.get("Source", ""), r.get("Segment", ""),
            r.get("Review_Case", ""), r.get("Coding_Type", ""),
        )
        if lvl is None:
            # UNRESOLVED — no L0-L5 goal for this grain's key.
            unresolved_minutes += m
            continue
        goal_minutes += m
        blended_goal_minx += m * cph
        blended_base_minx += m * (base or 0.0)
        # Baseline weighted only over baseline-bearing minutes: rows with
        # base == 0 (blank Baseline_CPH_2025) add nothing to the numerator
        # and must not sit in the denominator (mirrors the YTD breakdown
        # fix). Using baseline_minutes as the guard/denominator also
        # restores the baseline on all-L0 direct-match grains, which the
        # legacy `any(level_minutes)` guard wrongly suppressed.
        if base and base > 0:
            baseline_minutes += m
        level_minutes[lvl] += m
        if lvl > worst_level:
            worst_level = lvl
    exposure = goal_minutes + unresolved_minutes
    if exposure <= 0:
        return None, None, None, None, None, None
    direct_m = level_minutes[0]
    partial_m = sum(level_minutes[i] for i in (1, 2, 3, 4, 5))
    coverage = cph_goals.coverage_meta(
        direct_m, partial_m, unresolved_minutes,
        worst_level if worst_level >= 0 else None,
    )
    cph_goal = (blended_goal_minx / goal_minutes) if goal_minutes > 0 else None
    baseline = blended_base_minx / baseline_minutes if baseline_minutes > 0 else None
    return (
        cph_goal,
        baseline,
        {"direct": direct_m / exposure, "partial": partial_m / exposure,
         "unresolved": unresolved_minutes / exposure},
        worst_level if worst_level >= 0 else None,
        coverage,
        # D-35: baseline coverage is INDEPENDENT of goal coverage — a
        # fully goal-resolved grain can still have almost no baseline.
        cph_goals.baseline_coverage_meta(baseline_minutes, exposure),
    )


def _fmt_month_day(iso: str | None) -> str | None:
    """'2026-03-01' → 'Mar 1' (no leading zero, platform-independent)."""
    d = _parse_iso(iso)
    if d is None:
        return None
    return f"{d.strftime('%b')} {d.day}"


def _season_label(project_year, start: str | None, deadline: str | None) -> str:
    """Readable Season-column label from Project_Year + the window, e.g.
    '2026 · Mar 1–Dec 31'. Half-dated → 'from'/'until'; undated → 'undated'."""
    py = str(project_year) if project_year else ""
    s, d = _fmt_month_day(start), _fmt_month_day(deadline)
    if s and d:
        body = f"{s}–{d}"
    elif s:
        body = f"from {s}"
    elif d:
        body = f"until {d}"
    else:
        body = "undated"
    return f"{py} · {body}" if py else body


def _schedule_status(
    start: str | None,
    deadline: str | None,
    today: date,
    has_actual_production: bool | None = None,
) -> str:
    """Schedule lifecycle with optional actual-production authority.

    When the caller supplies the evidence flag, a commitment date never proves
    the season started: no actuals always means Not Started; actuals mean In
    Progress (or Completed after the deadline). Omitting the flag preserves the
    legacy pure-window classifier for compatibility with older callers.
    """
    s_date, d_date = _parse_iso(start), _parse_iso(deadline)
    if has_actual_production is False:
        return SCHEDULE_NOT_STARTED
    if has_actual_production is True:
        return SCHEDULE_COMPLETED if d_date is not None and today > d_date \
            else SCHEDULE_IN_PROGRESS
    if s_date is None or d_date is None:
        return SCHEDULE_UNKNOWN
    if today < s_date:
        return SCHEDULE_NOT_STARTED
    if today > d_date:
        return SCHEDULE_COMPLETED
    return SCHEDULE_IN_PROGRESS


def _build_nested_row(
    grain_key: tuple,
    grain_data: dict,
    matching_commitments: list[dict],
    inv_idx: dict[tuple, dict],
    standardized_client: str,
    today: date,
    resolver,
    inventory_source_split: bool = False,
    inventory_year_split: bool = False,
    inventory_shared: bool = False,
    shared_last7_charts: float | None = None,
    actual_start_evidence: dict | None = None,
    inventory_source_authored: bool = False,
    inventory_source_scoped: dict | None = None,
) -> dict:
    """One nested Source × Segment × Program_Bucket × Project_Year ×
    Review_Type × Coding_Type × Season row (D-28 grain + Wave 1 type grain).

    `grain_key` is the 8-tuple
    `(source, seg, pb, project_year, start_date, completion_deadline,
    review_type, coding_type)`. The (start, deadline, review_type,
    coding_type) window is the canonical Review_Type × Coding_Type season
    window; one nested row per window so neither multiple seasons in one
    Project_Year, nor Review_Type splits, nor Coding Type splits merge.
    start/deadline/rt/ct are taken from the key (authoritative), not
    re-derived from `matching_commitments` (which is empty for an
    actuals-only season). `Work_Function` is derived from `coding_type` via
    the central mapping — never read off a commitment row.

    `inventory_source_split` is True when the same (seg, pb) on this card
    splits across multiple Sources — the inventory file has no Source
    dimension, so we render N/A on every Source-split row rather than
    duplicating or arbitrarily attributing.

    `inventory_year_split` is True when the same (source, seg, pb) on this
    card splits across multiple WINDOWS (Project_Year and/or season) and this
    row's window is NOT the active-season owner — 100% of the inventory rolls
    to the single most-active window (open PY/season, then latest Start_Date,
    then Review_Type for determinism); the others render inventory N/A.
    Inventory is forward-looking demand and belongs to the active season.

    `inventory_shared` (D-28): True when the owner WINDOW itself splits into
    multiple Review_Type sibling rows — each sibling shows the SAME
    program-level inventory/DOH value (marked shared; the file has no
    Review_Type-grain open counts we trust for a split).

    `shared_last7_charts` (D-28): trailing-7-business-day throughput summed
    across the owner window's Review_Type siblings — the DOH denominator is
    program-level, matching the shared inventory numerator. Falls back to
    this row's own rows when not supplied.
    """
    (source, seg, pb, project_year, start, deadline, review_type,
     coding_type) = grain_key
    # Wave 2: `coding_type is None` marks the PARENT (rollup) row — the
    # window itself, whose coding types hang off it as children. A parent has
    # no single coding type and therefore no single work function; claiming
    # one would be inventing a fact. `_attach_coding_type_children` fills the
    # rollup's type/work-function disclosure from the children it actually
    # has.
    is_rollup = coding_type is None
    work_function = (None if is_rollup
                     else coding_type_map.work_function_for(
                         coding_type)["workFunction"])

    # Volume commitment at this grain — Review_Type-exact under D-28 (the
    # matching commitments share this window's Review_Type; multiple rows
    # here means multi-raw-client aggregation, logged via CG.0).
    commitment_total = sum(c["Volume_Commitment"] for c in matching_commitments)
    commitment_onshore = sum(c["_volume_onshore"] for c in matching_commitments)

    season_to_date = grain_data["season_to_date_charts"]
    mtd_charts = grain_data["mtd_charts"]
    measured_charts = grain_data.get("measured_charts", 0.0)
    allocated_charts = grain_data.get("allocated_charts", 0.0)
    late_tail_charts = grain_data.get("late_tail_charts", 0.0)
    attributed = measured_charts + allocated_charts
    allocated_share = (allocated_charts / attributed) if attributed > 0 else 0.0

    # Planned window identity remains immutable for matching/reconciliation.
    # Operational time/status consume the evidence-based effective start.
    actual_start = ((actual_start_evidence or {}).get("date"))
    start_model = _resolve_start_model(start, actual_start)
    effective_start = start_model["effectiveStartDate"]
    has_actual = start_model["hasActualProduction"]

    # Schedule lifecycle + readable Season label for this window (Part B/C).
    schedule_status = _schedule_status(
        effective_start, deadline, today,
        has_actual_production=has_actual,
    )
    season_label = _season_label(project_year, start, deadline)
    effective_season_label = _season_label(
        project_year, effective_start, deadline)

    # Pace / time / status
    s_date = _parse_iso(effective_start)
    planned_s_date = _parse_iso(start)
    d_date = _parse_iso(deadline)
    if commitment_onshore > 0 and has_actual and s_date is not None:
        wd_total = (_working_days_in_range(s_date, d_date)
                    if d_date is not None else 0)
        elapsed_end = min(today, d_date) if d_date is not None else today
        wd_elapsed = (_working_days_in_range(s_date, elapsed_end)
                      if today >= s_date else 0)
        pace_pct = season_to_date / commitment_onshore if commitment_onshore > 0 else 0.0
        time_pct = wd_elapsed / wd_total if wd_total > 0 else 0.0
        diff = pace_pct - time_pct
        if wd_elapsed > 0 and wd_total > 0:
            projected = season_to_date * (wd_total / wd_elapsed)
        else:
            projected = 0.0
        if (d_date is not None and today > d_date
                and season_to_date >= commitment_onshore - 1e-6):
            # D-30 (v1.4 Loop B): past the deadline with the committed volume
            # fully delivered — the window is DONE. "Ahead" would be
            # meaningless (pace vs time are both complete); under-delivered
            # past-deadline windows deliberately stay on the pace ladder.
            # Tolerance absorbs pro-rata float splits.
            status = STATUS_COMPLETED
        elif today < s_date or d_date is None or wd_total <= 0:
            # Defensive future-dated actual / missing deadline: production
            # proves STARTED, but the pace forecast lacks a usable time basis.
            status = STATUS_AWAITING
        else:
            status = status_for_diff(diff, projected, commitment_onshore)
        days_remaining = (_working_days_in_range(today, d_date)
                          if d_date is not None and d_date >= today else 0)

        # CG.7 allocation-sensitivity shadow (D-29): recompute the status
        # with the earliest-deadline-first allocation. A class change means
        # this window's status depends on how the pooled mass was split —
        # flagged, never silently ignored. Production numbers stay pro-rata.
        edf_std = measured_charts + grain_data.get("edf_allocated_charts", 0.0)
        if (d_date is not None and today > d_date
                and edf_std >= commitment_onshore - 1e-6):
            edf_status = STATUS_COMPLETED
        elif today < s_date or d_date is None or wd_total <= 0:
            edf_status = STATUS_AWAITING
        else:
            edf_pace = edf_std / commitment_onshore if commitment_onshore > 0 else 0.0
            edf_projected = (edf_std * (wd_total / wd_elapsed)) if wd_elapsed > 0 else 0.0
            edf_status = status_for_diff(edf_pace - time_pct, edf_projected,
                                         commitment_onshore)
        split_sensitive = (
            allocated_charts > 0 and edf_status != status
        )
    elif commitment_onshore > 0:
        # Planning fallback: retain the planned duration/deadline, but accrue
        # zero operational elapsed days and never infer a pace status merely
        # because the commitment date is past.
        wd_total = (_working_days_in_range(planned_s_date, d_date)
                    if planned_s_date is not None and d_date is not None else 0)
        wd_elapsed = 0
        pace_pct = season_to_date / commitment_onshore
        time_pct = 0.0
        diff = pace_pct
        projected = 0.0
        plan_from = max(today, planned_s_date) if planned_s_date is not None else today
        days_remaining = (_working_days_in_range(plan_from, d_date)
                          if d_date is not None and d_date >= plan_from else 0)
        status = STATUS_AWAITING
        edf_status = STATUS_AWAITING
        split_sensitive = False
    else:
        pace_pct = time_pct = diff = projected = 0.0
        wd_total = wd_elapsed = days_remaining = 0
        status = STATUS_AWAITING
        edf_status = STATUS_AWAITING
        split_sensitive = False

    # CPH actual + Minutes-weighted blend of goal/baseline + match distribution.
    # D-29: rows are (row, weight) pairs; totals use the attributed fractions
    # so CPH stays Σcharts/(Σminutes/60) on this window's exposure.
    rows = grain_data.get("rows") or []
    grain_minutes = sum((r.get("Minutes", 0) or 0) * w for r, w in rows)
    grain_charts  = sum((r.get("Chart_Count", 0) or 0) * w for r, w in rows)
    # D-31: zero attributed minutes → None (renders "—"), never a fake 0.00 —
    # a window with no production time has no CPH, not a CPH of zero.
    cph_actual = (grain_charts / (grain_minutes / 60.0)) if grain_minutes > 0 else None
    # Goal-integrity contract: blend is over RESOLVED (L0-L5) exposure only;
    # goal_coverage carries the authoritative direct/partial/unresolved split.
    # Var% compares full-exposure actual CPH vs the resolved-exposure goal —
    # the renderer qualifies this whenever coverage < 100%.
    cph_goal, baseline, match_dist, worst_level, goal_coverage, baseline_coverage = (
        _resolve_grain_cph(rows, resolver))

    # ---- strict type-goal planning rate (D-105 §C.1) ----------------------
    # The goal sheet's `Review_Case` vocabulary IS the commitment workbook's
    # authored `Program_Bucket` cell. Not `Review_Type` (a different
    # vocabulary: joining on it drops coverage to 33.10%) and not the
    # canonicalized bucket (`_program_bucket_canon`, which collapses
    # HCR -> Chart_Review and upper-cases Housecalls: 91.84%, silently
    # borrowing another Review_Case's goal for 1,329,741 charts). Raw
    # authored cell: 99.75%.
    #
    # The rows in `matching_commitments` all share this grain's bucket, so
    # the first authored value is the grain's value; `pb` is the fallback for
    # an actuals-only season with no commitment row to read.
    _pb_raw = next(
        (str(c.get("Program_Bucket") or "").strip()
         for c in matching_commitments
         if str(c.get("Program_Bucket") or "").strip()),
        pb or "")
    # A rollup row spans more than one coding type, so no ONE type goal
    # exists for it. Unsupported is the honest answer, not a blend.
    _strict_goal = (
        cph_goals.resolve_type_goal_strict(
            resolver, standardized_client, source, seg, _pb_raw, coding_type)
        if (resolver is not None and coding_type and not is_rollup)
        else {"goal": None, "baseline": None, "matchLevel": None,
              "matchSource": None, "isSupported": False,
              "provenance": cph_goals.TYPE_DROPPED_PROVENANCE,
              "reason": cph_goals.STRICT_UNSUPPORTED_NO_GOAL,
              "genericLevel": None})
    var = (cph_actual - cph_goal) if (cph_goal is not None and cph_actual is not None) else None
    var_pct = (var / cph_goal) if (var is not None and cph_goal > 0) else None
    # % Improvement vs Baseline (Ask 2.B unparked at Phase 4 — scope §170-180,
    # §766: green ≥0 / orange 0 to -5% / red < -5%).
    if baseline is not None and baseline > 0 and cph_actual is not None:
        baseline_improvement = (cph_actual - baseline) / baseline
    else:
        baseline_improvement = None

    # DOH at exact grain
    # Phase 8 Decision 8: `Open_Inventory_MRM.csv` has no Source dimension.
    # When the same (seg, pb) on this card splits across multiple Sources,
    # the inventory cell on every Source-split row renders N/A rather than
    # replicating across rows or computing arbitrary attribution. Future
    # enhancement (off-limits in Phase 8): wire Source attribution into
    # MRM/Gamma/CoderQA inventory.
    #
    # Project_Year split: inventory has no Project_Year dimension in this
    # join, so when one (source, seg, pb) on a card has commitments under
    # multiple Project_Year values we attribute 100% of the inventory to
    # the most recent PY whose deadline is still open (forward-looking
    # demand belongs to the active season; carryover-year rows render
    # N/A). The decision is implemented in `_build_card`, which sets
    # `inventory_year_split` on the rows that should NOT inherit inventory.
    # §D.3 — the source-split suppression is RETIRED for sources the feed
    # authors. It existed because `Open_Inventory_MRM.csv` carried no Source
    # column, so a client holding commitments under two Sources gave the
    # program-level index no way to say which one owned the queue, and N/A was
    # the honest answer. The feed authors `Source` now. Keeping the
    # suppression would refuse to read a fact the file states plainly —
    # Elevance MCARE Chart Review has Episource, Gamma AND MRM commitments,
    # and its 29,208-unit MRM queue rendered N/A purely because siblings
    # existed. A Source the feed cannot speak about is still suppressed, which
    # is a different and still-true statement.
    # Both conditions matter: the feed must actually carry a Source column
    # for THIS build (`inventory_source_authored`), and this row's Source must
    # be one the feed can speak about. Checking only the second turns "nobody
    # indexed Source here" into "Source is resolved", which un-suppresses a
    # split the caller never resolved.
    _source_is_authored = (
        inventory_source_authored
        and (source or "").strip() in INVENTORY_REACHABLE_SOURCES)
    if (inventory_source_split and not _source_is_authored) or inventory_year_split:
        doh = None
        open_inventory = 0.0
        avg_age = None
        inventory_state = INV_NA
    else:
        # D-111: where the feed authors Source and this row's Source resolves,
        # the numerator is the AUTHORED, Source-scoped aggregate for this
        # (client, Source, seg, pb) — the same figure `inventory_doh_validation
        # .csv` records on the canonical row and the type children sum to.
        # The program-level index is Source-BLIND: it pools every Source at
        # the grain, including the unresolved ones (`AIE`), so reading it here
        # displayed AIE units on an MRM row while the DQ probe reported the
        # same units as unresolved, and — once Episource and Gamma resolved —
        # would have displayed the MRM queue on every sibling Source's row.
        # `None` means the feed authors no row for this Source here, which is
        # the existing no-inventory-record state, not zero. The program-level
        # index remains the numerator only when the feed authors no Source.
        inv = (inventory_source_scoped if _source_is_authored
               else inv_idx.get((standardized_client, seg, pb)))
        if inv is None or inv["open"] <= 0:
            doh = None if inv is None else 0.0
            open_inventory = inv["open"] if inv else 0.0
            avg_age = (inv["weighted_age"] / inv["open"]) if (inv and inv["open"] > 0) else None
        else:
            # 7-biz-day throughput. D-28: the open-inventory numerator is
            # program-level (no trusted Review_Type split), so the DOH
            # denominator is the owner WINDOW's program-level throughput —
            # summed across Review_Type siblings (`shared_last7_charts`).
            # Fallback: this row's own attributed rows (single-window case,
            # identical to the shared value).
            seven_back_iso = _seven_biz_days_back(today)
            biz_days = _working_days_in_range(
                datetime.strptime(seven_back_iso, "%Y-%m-%d").date(), today,
            )
            if shared_last7_charts is not None:
                last7_charts = shared_last7_charts
            else:
                last7_charts = sum(
                    (r["Chart_Count"] or 0) * w for r, w in rows
                    if seven_back_iso <= r["StatusDate"] <= today.isoformat()
                )
            avg_throughput = last7_charts / biz_days if biz_days > 0 else 0.0
            doh = (inv["open"] / avg_throughput) if avg_throughput > 0 else None
            open_inventory = inv["open"]
            avg_age = inv["weighted_age"] / inv["open"] if inv["open"] > 0 else None
        inventory_state = inventory_health_for_doh(doh, open_inventory)

    # D-42: "shared" is a disclosure ABOUT A DISPLAYED VALUE. A row with no
    # inventory signal at all (N/A) has nothing to share, so the marker is
    # withdrawn — otherwise widening the sharing scope to sibling windows
    # would stamp the shared tooltip and the `°` marker onto empty cells.
    if inventory_state == INV_NA:
        inventory_shared = False

    # Preserve every exact commitment/source rule below the display row.  The
    # display grain may explicitly aggregate same-window commitment rows, but
    # downstream demand must be calculated before that aggregation.  Coding
    # actuals do not carry Commitment_Row_ID, so completed volume is allocated
    # back to same-window rows pro rata by keyed onshore commitment; this is
    # provenance for the remaining-denominator view only and never changes the
    # authoritative D-29 production allocation.
    downstream_rule_rows: list[dict] = []
    ordered_commitments = sorted(
        matching_commitments,
        key=lambda c: (str(c.get("_row_id") or ""), str(c.get("Client") or "")),
    )
    positive_total = sum(max(0.0, c.get("_volume_onshore", 0.0) or 0.0)
                         for c in ordered_commitments)
    for c in ordered_commitments:
        row_volume = max(0.0, c.get("_volume_onshore", 0.0) or 0.0)
        allocated_completed = (season_to_date * row_volume / positive_total
                               if positive_total > 0 else 0.0)
        downstream_rule_rows.append({
            "commitmentRowId": c.get("_row_id"),
            "rawClient": c.get("Client", ""),
            "source": c.get("Source", source),
            "segment": c.get("Segment", seg),
            "programBucket": c.get("_program_bucket_canon", pb),
            "projectYear": c.get("Project_Year", project_year),
            "reviewType": c.get("Review_Type", review_type),
            # Work function is DERIVED from the coding type here too, never
            # read off the commitment row — one derivation, one place.
            "codingType": c.get("Coding_Type", coding_type),
            "codingTypeRaw": c.get("Coding_Type_Raw", ""),
            "workFunction": coding_type_map.work_function_for(
                c.get("Coding_Type", coding_type))["workFunction"],
            "startDate": c.get("Start_Date"),
            "completionDeadline": c.get("Completion_Deadline"),
            "eligibleBaseVolume": row_volume,
            "allocatedCodingCompleted": allocated_completed,
            "eligibleRemainingVolume": max(0.0, row_volume - allocated_completed),
            "qaTypeRaw": c.get("QA_Type", ""),
            "percentQaRateRaw": c.get("_percentqa_raw"),
            "percentQaRate": c.get("PercentQA_Pct"),
            "percentQaRateValid": c.get("_percentqa_valid", False),
            "percentQaRateSource": c.get("_percentqa_source", "missing"),
            "percentQaRateError": c.get("_percentqa_error", ""),
            "npiFlag": c.get("NPI_Flag", ""),
            "npiFlagRaw": c.get("_npi_flag_raw", c.get("NPI_Flag", "")),
        })

    return {
        "source": source,
        "inventorySourceSplit": inventory_source_split,
        "inventoryYearSplit": inventory_year_split,
        "inventoryShared": inventory_shared,
        "projectYear": project_year,
        "segment": seg,
        "programBucket": pb,
        "reviewType": review_type,
        # Wave 1: the committed coding type and its centrally derived work
        # function travel with every nested row. Wave 2: both are None on a
        # parent rollup row, which is a different statement from "blank".
        "codingType": coding_type,
        "workFunction": work_function,
        "isCodingTypeRollup": is_rollup,
        "codingTypeChildren": [],
        # Trailing-7-business-day attributed throughput for THIS row's own
        # grain. Published so a child's days-on-hand can pair a type-grain
        # numerator with a type-grain denominator (D-42 grain alignment)
        # instead of borrowing the parent's program-level divisor.
        "last7Charts": sum(
            (r["Chart_Count"] or 0) * w for r, w in grain_data["rows"]
            if _seven_biz_days_back(today) <= r["StatusDate"] <= today.isoformat()
        ),
        # The same window in PRODUCTIVE HOURS. At-goal DOH holds this
        # allocation constant and swaps only the rate, so it needs hours, not
        # charts: charts already embody the current productivity that at-goal
        # DOH exists to replace.
        "last7ProductiveHours": sum(
            ((r["Minutes"] or 0) / 60.0) * w for r, w in grain_data["rows"]
            if _seven_biz_days_back(today) <= r["StatusDate"] <= today.isoformat()
        ),
        "commitment": commitment_total,
        "commitmentOnshore": commitment_onshore,
        "seasonToDate": season_to_date,
        "mtdCharts": mtd_charts,
        "measuredCharts": measured_charts,
        "allocatedCharts": allocated_charts,
        "allocatedShare": allocated_share,
        "lateTailCharts": late_tail_charts,
        "splitSensitive": split_sensitive,
        "edfStatus": edf_status,
        # Part B/C: schedule lifecycle + readable Season label for this window.
        "scheduleStatus": schedule_status,
        "scheduleStatusColor": SCHEDULE_STATUS_COLOR.get(schedule_status, SCHEDULE_STATUS_COLOR[SCHEDULE_UNKNOWN]),
        "seasonLabel": season_label,
        "effectiveSeasonLabel": effective_season_label,
        "pacePct": pace_pct,
        "timePct": time_pct,
        "paceDiff": diff,
        "projected": projected,
        "workingDaysTotal": wd_total,
        "workingDaysElapsed": wd_elapsed,
        "daysRemaining": days_remaining,
        "status": status,
        "statusColor": STATUS_COLOR[status],
        "cphActual": cph_actual,
        "cphGoal": cph_goal,
        "cphVar": var,
        "cphVarPct": var_pct,
        "matchLevel": worst_level,
        "matchDist": match_dist,
        # ---- STRICT type-goal planning rate (D-105 §C.1) ------------------
        # Resolved ONCE, here, where the resolver and the commitment rows are
        # both in hand, and read by every planning consumer (capacity needed,
        # at-goal DOH) so no two of them can resolve it differently.
        #
        # This is NOT `cphGoal` above. `cphGoal` is the generic L0-L5 blend
        # and is correct for DISPLAY; it may have been reached by dropping
        # Coding_Type, in which case it is an average across types and cannot
        # cost one type's demand. `typeGoalCph` accepts L0 or L3 only.
        "typeGoalCph": _strict_goal["goal"],
        "typeGoalBaseline": _strict_goal["baseline"],
        "typeGoalMatchLevel": _strict_goal["matchLevel"],
        "typeGoalProvenance": _strict_goal["provenance"],
        "typeGoalSupported": _strict_goal["isSupported"],
        "typeGoalRefusedLevel": _strict_goal["genericLevel"],
        # The authored Program_Bucket cell used as the goal-sheet Review_Case.
        # Carried so a consumer never has to re-derive it — and never reaches
        # for `programBucket` (canonical), which collapses HCR -> Chart_Review
        # and upper-cases Housecalls, silently borrowing the wrong goal.
        "programBucketRaw": _pb_raw,
        "goalCoverage": goal_coverage,
        "baselineCph": baseline,
        "baselineImprovementPct": baseline_improvement,
        "baselineCoverage": baseline_coverage,
        "openInventory": open_inventory,
        "avgInventoryAge": avg_age,
        "doh": doh,
        "inventoryState": inventory_state,
        "inventoryColor": INV_COLOR[inventory_state],
        **start_model,
        "actualStartMatchRule": ((actual_start_evidence or {}).get("matchRule") or ""),
        "actualStartQualifyingRowCount": ((actual_start_evidence or {}).get(
            "qualifyingRowCount", 0)),
        "operationalAgeWorkingDays": wd_elapsed,
        # Backward-compatible alias: canonical/planned season-window start.
        # All operational consumers above use effectiveStartDate explicitly.
        "startDate": start,
        "completionDeadline": deadline,
        "qaTypes": sorted({c["QA_Type"] for c in matching_commitments if c["QA_Type"]}),
        "npiFlags": sorted({c["NPI_Flag"] for c in matching_commitments if c["NPI_Flag"]}),
        # Calculation-only provenance.  Renderers ignore this nested structure;
        # O-G emits auditable source/work-type components from it.
        "downstreamRuleRows": downstream_rule_rows,
    }


def _rollup_baseline_coverage(nested_rows: list[dict]) -> dict | None:
    """Card/Group-level BASELINE coverage from nested rows' RAW minute sums
    (D-31 raw-sums rule: never average child ratios). Independent of goal
    coverage — see cph_goals.baseline_coverage_meta."""
    base_m = tot_m = 0.0
    seen = False
    for nr in nested_rows:
        bc = nr.get("baselineCoverage")
        if not bc:
            continue
        seen = True
        base_m += bc.get("baselineProductiveMinutes", 0.0) or 0.0
        tot_m += bc.get("totalProductiveMinutes", 0.0) or 0.0
    if not seen:
        return None
    return cph_goals.baseline_coverage_meta(base_m, tot_m)


def _rollup_goal_coverage(nested_rows: list[dict]) -> dict | None:
    """Card/Group-level goal coverage from nested rows' RAW minute sums
    (D-31 rule: recompute from raw totals, never average child ratios).
    Sums the authoritative per-row coverage_meta minute fields; worst
    resolved level = max across rows. Returns None when no row carries
    coverage metadata (no resolver / no attributed exposure)."""
    direct_m = partial_m = unresolved_m = 0.0
    worst: int | None = None
    seen = False
    for nr in nested_rows:
        cov = nr.get("goalCoverage")
        if not cov:
            continue
        seen = True
        direct_m += cov.get("directProductiveMinutes", 0.0) or 0.0
        partial_m += cov.get("partialProductiveMinutes", 0.0) or 0.0
        unresolved_m += cov.get("unresolvedProductiveMinutes", 0.0) or 0.0
        w = cov.get("worstResolvedLevel")
        if w is not None and (worst is None or w > worst):
            worst = w
    if not seen:
        return None
    return cph_goals.coverage_meta(direct_m, partial_m, unresolved_m, worst)


def _compute_source_totals(nested_rows: list[dict]) -> dict[str, dict]:
    """Phase 8 Decision 7: per-Source pre-computed aggregates for each card.

    Returns `{source: {commitment, mtd, completed, pacePct, paceDiff}, ...,
    "all": {...}}` where:
        - one entry per Source present on the card's nested rows
        - "all" carries the portfolio-aggregate values that match the
          card-level summary cells (default state shows these)
        - pacePct = sum(seasonToDate) / sum(commitmentOnshore) for the
          subset; paceDiff = pacePct - timePct (timePct stays the
          card-level value; per Decision 6 in recon, time is a property
          of the season window not the source)

    The dashboard JS reads this as JSON via `data-source-totals` on the
    outer card div and swaps the displayed cells when the source filter
    is toggled. Reconciliation invariant: the "all" entry's totals match
    the card's summary cells bit-for-bit (gate 8.G real-data assertion).
    """
    by_source: dict[str, dict] = {}
    all_commitment = 0.0
    all_mtd = 0.0
    all_completed = 0.0
    for nr in nested_rows:
        src = nr.get("source") or ""
        commit = nr.get("commitmentOnshore", 0.0) or 0.0
        mtd = nr.get("mtdCharts", 0.0) or 0.0
        completed = nr.get("seasonToDate", 0.0) or 0.0
        all_commitment += commit
        all_mtd += mtd
        all_completed += completed
        if not src:
            continue
        bucket = by_source.setdefault(src, {
            "commitment": 0.0, "mtd": 0.0, "completed": 0.0,
        })
        bucket["commitment"] += commit
        bucket["mtd"] += mtd
        bucket["completed"] += completed

    out: dict[str, dict] = {}
    for src, b in by_source.items():
        c = b["commitment"]
        out[src] = {
            "commitment": c,
            "mtd":        b["mtd"],
            "completed":  b["completed"],
            "pacePct":    (b["completed"] / c) if c > 0 else 0.0,
        }
    out["all"] = {
        "commitment": all_commitment,
        "mtd":        all_mtd,
        "completed":  all_completed,
        "pacePct":    (all_completed / all_commitment) if all_commitment > 0 else 0.0,
    }
    return out


def _expansion_row_sort_key(r: dict) -> tuple:
    """Expansion-row sort hierarchy:
    `(SCHEDULE_BAND_RANK, SOURCE_SORT_RANK, STATUS_SORT_RANK, -exposure)`.

    Schedule band (readability refinement 2026-06-22) groups active work
    first: In Progress → Not Started → Unknown → Completed, so finished
    seasons no longer interleave with live ones in the leadership view.
    WITHIN each band the LOCKED Phase-8 Decision 9 order is preserved
    verbatim: Source Biz-oriented Episource → MRM → Gamma (VH 2026-04-27),
    then pace-worst-first per scope §593 (At Risk > Behind > Monitor >
    On Track > Ahead), then exposure (Volume_Commitment × |diff|) desc.
    Rows with no scheduleStatus key sort into the Unknown band.
    """
    return (
        SCHEDULE_BAND_RANK.get((r.get("scheduleStatus") or SCHEDULE_UNKNOWN), 2),
        SOURCE_SORT_RANK.get((r.get("source") or ""), 99),
        STATUS_SORT_RANK.get((r.get("status") or ""), 99),
        -((r.get("commitmentOnshore") or 0.0) * abs(r.get("paceDiff") or 0.0)),
        # D-28 determinism tiebreak: Review_Type-sibling rows with equal
        # exposure sort stably (does not alter any pre-existing ordering —
        # earlier terms always differed before Review_Type-grained rows).
        (r.get("reviewType") or ""),
    )


def _aggregate_source_totals(per_card: list[dict]) -> dict[str, dict]:
    """Phase 8: sum per-Source totals across multiple cards (Group rollup).

    Input is a list of `sourceTotals` dicts (one per sub-card). Returns
    the same shape with values summed per source. `pacePct` is recomputed
    from the summed numerator/denominator (volume-weighted blend — same
    rule as Group card's headline pace, just narrowed to one source).
    """
    summed: dict[str, dict] = {}
    sources_seen: set[str] = set()
    for st in per_card:
        for src in st.keys():
            sources_seen.add(src)
    for src in sorted(sources_seen):  # deterministic build output
        commit = sum((st.get(src, {}).get("commitment") or 0.0) for st in per_card)
        mtd = sum((st.get(src, {}).get("mtd") or 0.0) for st in per_card)
        completed = sum((st.get(src, {}).get("completed") or 0.0) for st in per_card)
        summed[src] = {
            "commitment": commit,
            "mtd":        mtd,
            "completed":  completed,
            "pacePct":    (completed / commit) if commit > 0 else 0.0,
        }
    return summed


def _build_card(
    standardized_client: str,
    group_label: str,
    is_key_account: bool,
    commitments_for_client: list[dict],
    rows_for_client: list[dict],
    inv_idx: dict[tuple, dict],
    today: date,
    resolver,
    filtered_actuals: list[dict] | None = None,
    qualifying_start_rows: list[tuple[dict, str]] | None = None,
    type_inv_idx: dict[tuple, dict] | None = None,
    authored_inv_idx: dict[tuple, dict] | None = None,
) -> dict:
    """One card per client (scope §286 LOCKED). Nested rows are at the
    (Source × Segment × Program_Bucket × Project_Year) grain — Phase 8's
    Source dimension plus the Project_Year extension that closes the
    PY-carryover leak."""
    today_iso = today.isoformat()

    # Part A: derive the canonical season windows per
    # (Source, Segment, Program_Bucket, Project_Year), collapsing near-dup
    # windows (≤ SEASON_COLLAPSE_TOLERANCE_DAYS apart). Each surviving window
    # is its own nested-row season.
    windows_by_grain, raw_to_canon = _canonical_season_windows(
        commitments_for_client, collapse_log=_SEASON_COLLAPSE_LOG,
        client_label=standardized_client,
    )
    if qualifying_start_rows is None:
        # Direct/unit callers bypass build_all_cards' one-pass global index.
        qualifying_start_rows = [
            (row, _date_iso(row.get("StatusDate")))
            for row in rows_for_client if is_valid_actual_production(row)
        ]
    actual_start_lookup = _build_actual_start_lookup(
        qualifying_start_rows, windows_by_grain)

    # Group commitments by the TYPE-grain 8-tuple
    # (Source × Segment × Program_Bucket × Project_Year × start × deadline ×
    # Review_Type × Coding_Type), mapping each commitment onto its canonical
    # window (D-28 + Wave 1). The PARENT grain is the same key without
    # Coding_Type; parents are rollups of these rows, never peers of them.
    # Commitments missing Project_Year are skipped — loader coerces None to 0,
    # so they only appear here if the source data is malformed.
    by_grain: dict[tuple, list[dict]] = defaultdict(list)
    for c in commitments_for_client:
        py = c.get("Project_Year")
        if py is None:
            continue
        sps_py = (c.get("Source", ""), c["Segment"], c["_program_bucket_canon"], int(py))
        raw_win = (c.get("Start_Date"), c.get("Completion_Deadline"),
                   (str(c.get("Review_Type") or "").strip()),
                   (str(c.get("Coding_Type") or "").strip()))
        canon_win = raw_to_canon.get(sps_py, {}).get(raw_win, raw_win)
        key = sps_py + canon_win
        by_grain[key].append(c)

    # CG.0: every calculation window that aggregates >1 source row is an
    # EXPLICIT, logged aggregation — samewindow_multi_rawclient when distinct
    # raw Clients share the window (post-mapping identity, e.g. Elevance +
    # Elevance Host OOA), same_rt_neardup_collapse when distinct raw windows
    # collapsed via the ≤2d same-RT rule, samewindow_multi_rows otherwise
    # (duplicate rows in the file). Row_ID provenance retained.
    for key, cs in sorted(by_grain.items(),
                          key=lambda kv: tuple("" if x is None else x for x in kv[0])):
        if len(cs) <= 1:
            continue
        raw_clients = sorted({c.get("Client", "") for c in cs})
        raw_windows = {(c.get("Start_Date"), c.get("Completion_Deadline")) for c in cs}
        if len(raw_clients) > 1:
            rule = "samewindow_multi_rawclient"
        elif len(raw_windows) > 1:
            rule = "same_rt_neardup_collapse"
        else:
            rule = "samewindow_multi_rows"
        _WINDOW_AGGREGATION_LOG.append({
            "client": standardized_client,
            "rule": rule,
            "window": key,
            "rawClients": raw_clients,
            "rowIds": sorted(str(c.get("_row_id")) for c in cs),
        })

    # D-29: per-window committed volume — the pooled lane's pro-rata weight
    # basis (remaining = committed − measured).
    committed_by_window = {
        key: sum(c["_volume_onshore"] for c in cs)
        for key, cs in by_grain.items()
    }

    grain_actuals = _aggregate_actuals_to_grain(
        rows_for_client, commitments_for_client, windows_by_grain, today_iso,
        filtered_actuals=filtered_actuals,
        standardized_client=standardized_client,
        committed_by_window=committed_by_window,
    )

    # ------------------------------------------------------------------
    # WAVE 2 — PARENT (display) grain derived from the TYPE (calculation)
    # grain. Attribution, pooling and conservation all remain at the type
    # grain established in Wave 1. What changes here is only WHAT THE TABLE
    # SHOWS AS A ROW: the parent window, computed as the Σ of its coding-type
    # children, with those children hanging off it. A parent is never a peer
    # of its children, so no quantity is counted twice and every downstream
    # consumer that sums `nestedRows` keeps summing the same totals.
    # ------------------------------------------------------------------
    type_keys = sorted(
        set(by_grain) | set(grain_actuals),
        key=lambda k: tuple("" if x is None else x for x in k),
    )
    parent_by_grain: dict[tuple, list[dict]] = defaultdict(list)
    for _k, _cs in by_grain.items():
        parent_by_grain[parent_grain_key(_k)].extend(_cs)
    _parent_children: dict[tuple, list[tuple]] = defaultdict(list)
    for _k in type_keys:
        _parent_children[parent_grain_key(_k)].append(_k)
    parent_actuals: dict[tuple, dict] = {}
    for _p, _kids in _parent_children.items():
        _buckets = [grain_actuals[k] for k in _kids if k in grain_actuals]
        if _buckets:
            parent_actuals[_p] = _merge_grain_buckets(_buckets)
    # Parent start evidence is the EARLIEST qualifying production across the
    # parent's types — a window started when any of its work started.
    # `_build_actual_start_lookup` publishes the rule set already collapsed to
    # a ';'-joined `matchRule` string, so the parent union re-splits it rather
    # than assuming the pre-collapse set is still there.
    parent_start_lookup: dict[tuple, dict] = {}
    for _k in type_keys:
        _ev = actual_start_lookup.get(_k)
        if not _ev:
            continue
        _p = parent_grain_key(_k)
        _rules = {t for t in (_ev.get("matchRule") or "").split(";") if t}
        _held = parent_start_lookup.get(_p)
        if _held is None or _ev["date"] < _held["date"]:
            parent_start_lookup[_p] = {
                "date": _ev["date"],
                "_rules": set(_rules),
                "qualifyingRowCount": _ev.get("qualifyingRowCount", 0),
            }
        elif _ev["date"] == _held["date"]:
            _held["_rules"] |= _rules
            _held["qualifyingRowCount"] += _ev.get("qualifyingRowCount", 0)
        else:
            _held["qualifyingRowCount"] += _ev.get("qualifyingRowCount", 0)
    for _ev in parent_start_lookup.values():
        _ev["matchRule"] = ";".join(sorted(_ev.pop("_rules")))

    # Phase 8 inventory-attribution check: when the same (seg, pb) on this
    # card splits across multiple Sources, every resulting Source-split row
    # gets `inventory_source_split=True`, and the inventory cell renders
    # N/A with a tooltip (Decision 8). Detect by counting distinct Sources
    # per (seg, pb) across the union of commitments + actuals.
    seg_pb_sources: dict[tuple, set[str]] = defaultdict(set)
    for key in (set(by_grain) | set(grain_actuals)):
        src, seg, pb = key[0], key[1], key[2]
        seg_pb_sources[(seg, pb)].add(src)
    is_seg_pb_source_split = {sp: len(srcs) > 1 for sp, srcs in seg_pb_sources.items()}

    # Inventory ownership (Decision 8 + Project_Year + season; D-28 window
    # grain): the inventory record has no Source / Project_Year / season /
    # Review_Type dimension. When one (source, seg, pb) on a card splits
    # across multiple WINDOWS (PYs and/or seasons) exactly ONE window shows
    # the inventory — the most active season (an open PY/season first, then
    # the latest Start_Date, then the latest Completion_Deadline). The other
    # windows render inventory N/A. Within the owner window, Review_Type
    # SIBLING rows all share the same program-level inventory/DOH value
    # (D-28: the file has no trusted RT-grain split), flagged
    # `inventoryShared`.
    #
    # D-38 (O-J closure): the ranking key must be a TOTAL order over the
    # window set and the selection must not depend on iteration order.
    # Before D-38 the key was (is_open, py, start) — which is only a PARTIAL
    # order, because `deadline` is part of the window identity but was not
    # part of the ranking key. Two windows that share (is_open, py, start)
    # and differ only by deadline tied, and `max()` over an unordered set
    # returned whichever tied element it happened to reach first — i.e. the
    # owner flipped with PYTHONHASHSEED. Live example: UHC M-R / MRM /
    # MCARE / Chart_Review holds PY2026 windows ('2026-03-02','2027-01-17')
    # [PHY] and ('2026-03-02','2027-01-18') [HCR]; the rendered inventory
    # badge flipped between Healthy (DOH 20.4) and Excessive (DOH 95.2)
    # across seeds. `deadline` now carries the same "later = more active"
    # monotone as `start`, and the candidates are ranked as a SORTED LIST so
    # the result is iteration-order independent by construction even if a
    # future key ever ties again.
    # D-38: iterate the union in SORTED order. The membership of each
    # `sps_to_keys` bucket never depended on iteration order, but the list
    # ORDER inside it did — and that order is the summation order of the
    # `owner_last7` float accumulation below. Sorting removes the entire
    # class of ordering dependence rather than only the one instance that
    # happened to be observable in the render.
    # Wave 2: inventory ownership is decided over PARENT windows. The
    # inventory feed has no Review_Type grain and no season grain; adding a
    # Coding Type grain to the owner decision would fragment one queue into
    # several owners and re-open the D-42 defect from the other side.
    sps_to_keys: dict[tuple, list[tuple]] = defaultdict(list)
    for key in sorted(set(parent_by_grain) | set(parent_actuals),
                      key=lambda k: tuple("" if x is None else x for x in k)):
        sps_to_keys[(key[0], key[1], key[2])].append(key)

    def _window_of(key: tuple) -> tuple:
        # (py, start, deadline) — the Review_Type-less window identity.
        return (key[3], key[4], key[5])

    def _window_openness(win: tuple) -> tuple:
        return inventory_owner_rank_key(win, today_iso)

    inventory_owner_window: dict[tuple, tuple] = {
        sps: sorted({_window_of(k) for k in keys}, key=_window_openness)[-1]
        for sps, keys in sps_to_keys.items()
    }
    # ------------------------------------------------------------------
    # DOH DENOMINATOR — numerator/denominator GRAIN ALIGNMENT (D-42, O-L)
    # ------------------------------------------------------------------
    # GOVERNING PRINCIPLE: the inventory numerator and the throughput
    # denominator must be measured at the SAME ownership grain.
    #
    # PROVEN numerator grain (`_index_inventory_by_grain`, and the render's
    # own lookup `inv_idx[(standardized_client, seg, pb)]`):
    #
    #     (StandardizedClient, Segment, Program_Bucket)
    #
    # The MRM inventory feed carries NO Source, Project_Year, Start_Date,
    # Completion_Deadline or Review_Type dimension, and the index explicitly
    # sums Review_Type variants into one bucket. So NONE of those fields
    # partitions the numerator — the open queue is one shared program-level
    # pool.
    #
    # Before D-42 the denominator was the OWNER WINDOW's trailing-7-business-
    # day throughput alone. That paired a program-level numerator with a
    # single-window denominator, so sibling windows that drain the very same
    # queue were excluded from the divisor and DOH was overstated. The worst
    # case is exactly the O-L evidence: two Review_Type windows of one season
    # whose deadlines differ by ONE DAY were treated as different windows, and
    # the smaller one owning the queue produced DOH 95.2 ("Excessive") where
    # the program-level truth is ≈16.8 ("Healthy").
    #
    # The denominator is now the COMBINED throughput of every window
    # represented by that numerator. Because a shared numerator has 1/DOH
    # additive in throughput, the corrected value is the harmonic combination
    # of the per-window readings — e.g. 1/(1/20.4 + 1/95.2) ≈ 16.8.
    #
    # Source is NOT aggregated here and does not need to be: when one
    # (Segment, Program_Bucket) on a card spans multiple Sources the whole
    # inventory cell already renders N/A (Decision 8, `inventory_source_split`)
    # precisely because the numerator cannot be divided by Source. So whenever
    # a DOH is actually computed, this `sps` bucket covers the entire
    # (client, seg, pb) numerator exactly once.
    #
    # Owner-window selection is RETAINED (D-38 total order, gates 6.5.F2 /
    # 6.5.F3) but its job is now only to decide WHICH ROW DISPLAYS the shared
    # value — it no longer selects the denominator. That keeps the numerator
    # quantity represented exactly once and cannot double-count.
    program_last7: dict[tuple, float] = {}
    program_window_count: dict[tuple, int] = {}
    program_row_count: dict[tuple, int] = {}
    for sps, keys in sps_to_keys.items():
        total = 0.0
        for k in keys:
            gd = parent_actuals.get(k)
            if gd:
                total += sum(gd["seven_day_volume"].values())
        program_last7[sps] = total
        program_window_count[sps] = len({_window_of(k) for k in keys})
        program_row_count[sps] = len(keys)
    # Retained under its historical name for the D-28 call sites below.
    owner_last7 = program_last7

    # ---- D-42 provenance: prove the two grains agree, per (client, seg, pb) --
    #
    # ARTIFACT GRAIN SAFETY (D-44). The log is emitted one row per `sps`
    # (Source, Segment, Program_Bucket), but the inventory NUMERATOR grain has
    # no Source dimension. So when one (Segment, Program_Bucket) spans several
    # Sources — the ambiguous case the dashboard already suppresses — the same
    # program numerator would appear on every one of those rows, and a reader
    # summing `Inventory_Units` would over-count it.
    #
    # Exactly ONE row per ownership key is therefore CANONICAL and carries
    # `Inventory_Units`; the rest are EVIDENCE rows that carry per-Source
    # throughput detail with `Inventory_Units` LEFT BLANK. Blank is
    # unsummable, so the invariant
    #
    #     Σ Inventory_Units over Row_Role == CANONICAL
    #       = the authoritative program inventory
    #
    # holds by construction and cannot be broken by a naive SUM(). Rate
    # columns (DOH) stay on evidence rows: they are ratios, never summable.
    # The canonical Source is the lexicographically first — a deterministic
    # choice, and an arbitrary one BY DESIGN, because the numerator genuinely
    # has no Source dimension to attribute it to.
    # §D.3 — the canonical Source is the one the FEED AUTHORS, not the
    # lexicographically first. That tie-break was correct while the numerator
    # genuinely had no Source dimension: any choice was arbitrary, so an
    # arbitrary deterministic one was honest. The feed authors Source now, so
    # "lexicographically first" actively picks the WRONG lane — on Elevance
    # MCARE Chart Review it elected `Episource`, which owns none of the queue,
    # and demoted the MRM row that owns all of it to evidence.
    def _authored_units_for(_client: str, _s: str, _sg: str, _p: str) -> float:
        return sum(v["open"] for k, v in (authored_inv_idx or {}).items()
                   if k[0] == _client and k[1] == _s and k[3] == _sg
                   and k[4] == _p)

    def _authored_program_inv(_s: str, _sg: str, _p: str) -> dict | None:
        """The Source-scoped program numerator the nested row displays
        (D-111): Σ open and Σ weighted age over every authored key at
        (client, Source, seg, pb). None when the feed authors no such row —
        the no-inventory-record state, never a fabricated zero."""
        _hits = [v for k, v in (authored_inv_idx or {}).items()
                 if k[0] == standardized_client and k[1] == _s
                 and k[3] == _sg and k[4] == _p]
        if not _hits:
            return None
        return {"open": sum((v["open"] for v in _hits), 0.0),
                "weighted_age": sum((v["weighted_age"] for v in _hits), 0.0)}

    _canonical_source: dict[tuple, str] = {}
    for _s, _sg, _p in sorted(sps_to_keys):
        if (authored_inv_idx and _s in INVENTORY_REACHABLE_SOURCES
                and _authored_units_for(standardized_client, _s, _sg, _p) > 0):
            _canonical_source[(_sg, _p)] = _s
    for _s, _sg, _p in sorted(sps_to_keys):
        # No source owns authored units here — fall back to the historical
        # deterministic choice so the artifact keeps one canonical row.
        _canonical_source.setdefault((_sg, _p), _s)

    _biz_days = _working_days_in_range(
        datetime.strptime(_seven_biz_days_back(today), "%Y-%m-%d").date(), today)
    for sps in sorted(sps_to_keys):
        _src, _seg, _pb = sps
        _is_canonical = _canonical_source.get((_seg, _pb)) == _src
        _inv = inv_idx.get((standardized_client, _seg, _pb))
        _owner_win = inventory_owner_window.get(sps)
        _owner_only = 0.0
        for k in sps_to_keys[sps]:
            if _window_of(k) != _owner_win:
                continue
            _gd = parent_actuals.get(k)
            if _gd:
                _owner_only += sum(_gd["seven_day_volume"].values())
        _combined = program_last7.get(sps, 0.0)
        # Numerator scoped to THIS Source where the feed authors one. The
        # source-blind program index answered "how many units at this client /
        # segment / bucket", which is a different question and the reason a
        # sibling Source's row could display units it does not own.
        _authored_units = _authored_units_for(
            standardized_client, _src, _seg, _pb)
        # The authored dimension is used only when it EXISTS. A caller that
        # supplies no authored index is not telling us the queue is empty —
        # it is telling us nothing about Source, which is exactly the state
        # this whole path used to be in. Treating an absent index as zero
        # units would convert "not indexed" into "no queue", which is the
        # absence-of-measurement-as-evidence-of-stability failure, and it
        # would do it silently on every caller that predates this change.
        _src_authored = bool(authored_inv_idx) and _src in INVENTORY_REACHABLE_SOURCES
        _units = (_authored_units if _src_authored
                  else (_inv or {}).get("open", 0.0))
        # Σ over the TYPE-grain index for the same (client, segment, program
        # bucket). Published beside the parent numerator so "parent = Σ types"
        # is a checked fact rather than an assumption; a mismatch means the
        # feed carries inventory the type dimension cannot see, and says so.
        _type_units = 0.0
        _type_cts: list[str] = []
        for (_tc, _tsg, _tpb, _tct), _tv in sorted(
                (type_inv_idx or {}).items()):
            if (_tc, _tsg, _tpb) != (standardized_client, _seg, _pb):
                continue
            _type_units += _tv.get("open", 0.0)
            _type_cts.append(_tct)

        def _doh(last7):
            _tp = (last7 / _biz_days) if _biz_days > 0 else 0.0
            return (_units / _tp) if (_tp > 0 and _units > 0) else None

        _new, _old = _doh(_combined), _doh(_owner_only)
        if (is_seg_pb_source_split.get((_seg, _pb), False)
                and not _src_authored):
            # Still genuinely ambiguous: this Source is one the feed cannot
            # speak about, so a split really does leave the numerator
            # unattributable. Where the feed DOES author the Source, the split
            # is resolved data, not ambiguity.
            _status = DOH_OWNERSHIP_SOURCE_AMBIGUOUS
        elif _inv is None or _units <= 0:
            _status = DOH_OWNERSHIP_NO_INVENTORY
        elif _combined <= 0:
            _status = DOH_OWNERSHIP_NO_THROUGHPUT
        elif program_window_count.get(sps, 1) > 1:
            _status = DOH_OWNERSHIP_PROGRAM
        else:
            _status = DOH_OWNERSHIP_SINGLE
        _INVENTORY_DOH_LOG.append({
            "Inventory_Ownership_Key":
                f"{standardized_client}|{_seg}|{_pb}",
            "Inventory_Numerator_Grain": "StandardizedClient|Segment|Program_Bucket",
            "Client": standardized_client, "Source": _src,
            "Segment": _seg, "Program_Bucket": _pb,
            "Throughput_Window_Count": program_window_count.get(sps, 0),
            "Throughput_Row_Count": program_row_count.get(sps, 0),
            "Combined_Throughput": round(_combined, 2),
            "Owner_Window_Throughput": round(_owner_only, 2),
            "Business_Days": _biz_days,
            # D-44: canonical rows carry the numerator; evidence rows leave it
            # BLANK so `SUM(Inventory_Units)` can only ever be the true total.
            "Row_Role": (DOH_ROW_CANONICAL if _is_canonical
                         else DOH_ROW_EVIDENCE),
            "Canonical_Source": _canonical_source.get((_seg, _pb), _src),
            "Inventory_Units": round(_units, 2) if _is_canonical else "",
            "Evidence_Inventory_Units": ("" if _is_canonical
                                         else round(_units, 2)),
            "Calculated_DOH": "" if _new is None else round(_new, 2),
            "Previous_Fragmented_DOH": "" if _old is None else round(_old, 2),
            "Difference": ("" if (_new is None or _old is None)
                           else round(_new - _old, 2)),
            "Calculated_State": inventory_health_for_doh(_new, _units),
            "Previous_Fragmented_State": inventory_health_for_doh(_old, _units),
            "Owner_Window": "|".join("" if x is None else str(x)
                                     for x in (_owner_win or ())),
            "Ownership_Status": _status,
            "Type_Grain_Inventory_Units": (round(_type_units, 2)
                                           if _is_canonical else ""),
            "Type_Grain_Coding_Types": ";".join(_type_cts),
            "Type_Grain_Reconciles": ("" if not _is_canonical else
                                      "Y" if abs(_type_units - _units) < 0.01
                                      else "N"),
            "Parent_DOH_Derivation": (
                "parent inventory units / (parent combined trailing "
                "throughput / business days) — recomputed at the parent "
                "grain, never averaged from child DOH"),
        })

    # ---- TYPE-grain rows: the calculation rows (Wave 1), also the
    # coding-type CHILDREN of the display rows. Built with an EMPTY
    # inventory index on purpose: a child must never re-display the
    # parent's program-level queue (the D-30 `inventoryShared` defect seen
    # from the other direction). Type-grain inventory, where the feed
    # actually supports it, is attached separately below under its own
    # `type*` field names.
    type_rows_by_key: dict[tuple, dict] = {}
    for key in type_keys:
        type_rows_by_key[key] = _build_nested_row(
            key, grain_actuals.get(key, _empty_grain_bucket()),
            by_grain.get(key, []),
            {}, standardized_client, today, resolver,
            actual_start_evidence=actual_start_lookup.get(key),
        )

    # Build a nested row for every PARENT grain where there is a commitment
    # OR actuals (so leaks-into-actuals stay visible). Sort tolerates the
    # None endpoints of an undated season window.
    nested_keys = sorted(
        set(parent_by_grain) | set(parent_actuals),
        key=lambda k: tuple("" if x is None else x for x in k),
    )
    nested_rows = []
    for key in nested_keys:
        grain_data = parent_actuals.get(key, _empty_grain_bucket())
        matching_commitments = parent_by_grain.get(key, [])
        sps = (key[0], key[1], key[2])
        # One row DISPLAYS the shared program-level inventory quantity so the
        # numerator is represented exactly once; the rest render N/A. D-42:
        # the displayed DOH is computed from the PROGRAM-LEVEL combined
        # throughput of every window in this (source, seg, pb), not from the
        # displaying window alone — owner selection is a rendering choice, not
        # a denominator choice.
        is_owner_window = _window_of(key) == inventory_owner_window.get(sps)
        distinct_windows = {_window_of(k) for k in sps_to_keys.get(sps, [])}
        inventory_split = len(distinct_windows) > 1 and not is_owner_window
        parent_row = _build_nested_row(
            key + (None,), grain_data, matching_commitments,
            inv_idx, standardized_client, today, resolver,
            inventory_source_split=is_seg_pb_source_split.get((key[1], key[2]), False),
            inventory_source_authored=bool(authored_inv_idx),
            inventory_source_scoped=_authored_program_inv(key[0], key[1], key[2]),
            inventory_year_split=inventory_split,
            # Shared whenever more than one row drains the same numerator —
            # Review_Type siblings AND sibling windows both qualify now that
            # the denominator spans them.
            inventory_shared=(is_owner_window
                              and program_row_count.get(sps, 1) > 1),
            shared_last7_charts=(program_last7.get(sps)
                                 if is_owner_window else None),
            actual_start_evidence=parent_start_lookup.get(key),
        )
        children = [type_rows_by_key[k] for k in _parent_children.get(key, [])]
        _attach_coding_type_children(
            parent_row, children, standardized_client, today,
            type_inventory_idx=type_inv_idx,
            authored_inventory_idx=authored_inv_idx)
        nested_rows.append(parent_row)

    # D5 — single representation of each Coding Type queue ACROSS the card's
    # parent windows. Runs here, after every parent's children exist, because
    # the contract is cross-parent and no single parent can see it. Without
    # this, one 47,436-unit queue displayed on four windows and the page
    # summed to 3,717,049 units against a 1,338,102 feed.
    _shared_type_grains = _elect_type_inventory_owners(nested_rows, today_iso)
    if _shared_type_grains:
        _TYPE_INVENTORY_SHARE_LOG.append({
            "client": standardized_client,
            "sharedGrains": _shared_type_grains,
        })

    # D-29 allocation provenance → commitment_allocation.csv (orchestrator).
    # Emitted at the TYPE grain, unchanged from Wave 1: the allocation
    # artifact is the calculation record, not the display record, and the
    # parent rollups the table shows are Σ of exactly these rows.
    for key in type_keys:
        gd = grain_actuals.get(key)
        cs = by_grain.get(key, [])
        committed = committed_by_window.get(key, 0.0)
        if gd is None and not cs:
            continue
        nr = type_rows_by_key.get(key)
        _ALLOCATION_LOG.append({
            "Client": standardized_client,
            "Source": key[0], "Segment": key[1], "Program_Bucket": key[2],
            "Project_Year": key[3], "Start_Date": key[4] or "",
            "Completion_Deadline": key[5] or "", "Review_Type": key[6] or "",
            # Wave 1 — the allocation identity now includes the committed
            # coding type and its derived work function.
            "Coding_Type": key[7] or "",
            "Work_Function": coding_type_map.work_function_for(
                key[7])["workFunction"],
            "Commitment_Row_IDs": ";".join(
                sorted(str(c.get("_row_id")) for c in cs)),
            "Committed_Onshore": round(committed, 2),
            "Measured_Charts": round(gd["measured_charts"], 2) if gd else 0.0,
            "Allocated_Charts": round(gd["allocated_charts"], 2) if gd else 0.0,
            "Late_Tail_Charts": round(gd["late_tail_charts"], 2) if gd else 0.0,
            "Allocated_Share": round(nr["allocatedShare"], 4) if nr else 0.0,
            "Prorata_Status": nr["status"] if nr else "",
            "EDF_Shadow_Status": nr["edfStatus"] if nr else "",
            "Split_Sensitive": bool(nr and nr["splitSensitive"]),
            # D-36 audit-only provenance. The underscored values retain full
            # precision for reconciliation; the public compatibility columns
            # above remain rounded exactly as before. Late-tail is a SUBSET of
            # measured/direct charts, never a third additive lane.
            "_Measured_Charts_Raw": gd["measured_charts"] if gd else 0.0,
            "_Allocated_Charts_Raw": gd["allocated_charts"] if gd else 0.0,
            "_Late_Tail_Charts_Raw": gd["late_tail_charts"] if gd else 0.0,
            "_EDF_Allocated_Charts_Raw": (
                gd["edf_allocated_charts"] if gd else 0.0),
            "Actual_Production_Start_Date": (
                nr.get("actualStartDate") if nr else "") or "",
            "Effective_Start_Date": (
                nr.get("effectiveStartDate") if nr else "") or "",
            # Operational pace accrues only after qualifying actual production.
            # effectiveStartDate intentionally falls back to planned for display;
            # do not let that fallback fabricate operational expected volume.
            "Operational_Start_Date": (
                nr.get("actualStartDate") if nr and nr.get("hasActualProduction")
                else "") or "",
            "Has_Actual_Production": bool(
                nr and nr.get("hasActualProduction")),
            "Working_Days_Total": nr.get("workingDaysTotal", 0) if nr else 0,
            "Working_Days_Elapsed": nr.get("workingDaysElapsed", 0) if nr else 0,
            "Time_Pct": nr.get("timePct", 0.0) if nr else 0.0,
            "Pace_Pct": nr.get("pacePct", 0.0) if nr else 0.0,
            "Projected_Charts": nr.get("projected", 0.0) if nr else 0.0,
        })

    # Phase 8 Decision 9: Source-first, then pace-worst within Source.
    nested_rows.sort(key=_expansion_row_sort_key)

    # Card-level rollups
    total_commitment_onshore = sum(r["commitmentOnshore"] for r in nested_rows)
    total_completed = sum(r["seasonToDate"] for r in nested_rows)
    total_mtd = sum(r["mtdCharts"] for r in nested_rows)

    # Card-level pace: union season window across all nested rows. Planned and
    # actual starts stay separate; operational age uses earliest actual only.
    planned_starts = [r["plannedStartDate"] for r in nested_rows
                      if r.get("plannedStartDate")]
    actual_starts = [r["actualStartDate"] for r in nested_rows
                     if r.get("actualStartDate")]
    deadlines = [r["completionDeadline"] for r in nested_rows if r["completionDeadline"]]
    card_start_model = _resolve_start_model(
        min(planned_starts) if planned_starts else None,
        min(actual_starts) if actual_starts else None,
    )
    card_start = card_start_model["plannedStartDate"]
    card_effective_start = card_start_model["effectiveStartDate"]
    card_deadline = max(deadlines) if deadlines else None
    if (total_commitment_onshore > 0
            and card_start_model["hasActualProduction"]
            and card_effective_start and card_deadline):
        s_date = _parse_iso(card_effective_start) or today
        d_date = _parse_iso(card_deadline) or today
        wd_total = _working_days_in_range(s_date, d_date)
        wd_elapsed = (_working_days_in_range(s_date, min(today, d_date))
                      if today >= s_date else 0)
        pace_pct = total_completed / total_commitment_onshore
        time_pct = wd_elapsed / wd_total if wd_total > 0 else 0.0
        diff = pace_pct - time_pct
        projected = (total_completed * (wd_total / wd_elapsed)) if wd_elapsed > 0 else 0.0
        days_remaining = _working_days_in_range(today, d_date) if d_date >= today else 0
        if today < s_date or wd_total <= 0:
            status = STATUS_AWAITING
        else:
            status = status_for_diff(diff, projected, total_commitment_onshore)
    elif total_commitment_onshore > 0:
        p_date = _parse_iso(card_start)
        d_date = _parse_iso(card_deadline)
        wd_total = (_working_days_in_range(p_date, d_date)
                    if p_date is not None and d_date is not None else 0)
        wd_elapsed = 0
        pace_pct = total_completed / total_commitment_onshore
        time_pct = 0.0
        diff = pace_pct
        projected = 0.0
        plan_from = max(today, p_date) if p_date is not None else today
        days_remaining = (_working_days_in_range(plan_from, d_date)
                          if d_date is not None and d_date >= plan_from else 0)
        status = STATUS_AWAITING
    else:
        pace_pct = time_pct = diff = projected = 0.0
        wd_total = wd_elapsed = days_remaining = 0
        status = STATUS_AWAITING

    # Card-level Inventory Health: worst sub-row state (scope §610 LOCKED).
    sub_states = [r["inventoryState"] for r in nested_rows]
    rollup_state = worst_inventory_health(sub_states)

    # Upstream-Blocked callout (scope §306 / Phase 4 specification):
    #   Behind/At Risk + Empty (inventory) → flag.
    #   Computed at sub-row grain so the callout fires when ANY sub-row
    #   triggers, even if other sub-rows are healthy.
    upstream_blocked_grains: list[str] = [
        f"{r['segment']} × {r['programBucket']}"
        for r in nested_rows
        if r["status"] in (STATUS_BEHIND, STATUS_AT_RISK)
        and r["inventoryState"] == INV_EMPTY
    ]
    upstream_blocked = len(upstream_blocked_grains) > 0

    # Card-level CPH blend across nested rows (Minutes-weighted).
    total_minutes = sum((r.get("Minutes", 0) or 0) for r in rows_for_client
                       if r.get("StatusDate", "")[:7] == today_iso[:7])
    total_charts_mtd = sum((r.get("Chart_Count", 0) or 0) for r in rows_for_client
                       if r.get("StatusDate", "")[:7] == today_iso[:7])
    cph_actual_mtd = (total_charts_mtd / (total_minutes / 60.0)) if total_minutes > 0 else 0.0

    # Exposure score for sort + Pulse Monitor selection.
    # exposure = onshore_commitment × abs(diff). Highest exposure first.
    exposure = total_commitment_onshore * abs(diff)

    # Phase 8: per-Source aggregates for the data-source-totals card
    # attribute (Decision 7). Used by the JS source filter to swap card-
    # level Commitment / MTD / Completed / Pace % when the user toggles a
    # source. Sources list = union of distinct Source values across all
    # nested rows on this card; drives the chip rendering decision (single-
    # source = colored chip; multi-source = MULTI gray).
    source_totals = _compute_source_totals(nested_rows)
    sources_list = sorted(
        {nr["source"] for nr in nested_rows if nr.get("source")},
        key=lambda s: SOURCE_SORT_RANK.get(s, 99),
    )

    return {
        "standardizedClient": standardized_client,
        "group": group_label,
        "isKeyAccount": bool(is_key_account),
        "isGroupCard": False,
        "sources": sources_list,
        "sourceTotals": source_totals,
        "status": status,
        "statusColor": STATUS_COLOR[status],
        "inventoryState": rollup_state,
        "inventoryColor": INV_COLOR[rollup_state],
        "upstreamBlocked": upstream_blocked,
        "upstreamBlockedGrains": upstream_blocked_grains,
        "commitmentTotal": sum(c["Volume_Commitment"] for c in commitments_for_client),
        "commitmentOnshore": total_commitment_onshore,
        "seasonToDate": total_completed,
        "mtdCharts": total_mtd,
        # D-31: raw MTD charts+minutes exposed (same basis as cphActualMtd =
        # total_charts_mtd / total_minutes) so Group blends recompute
        # Σcharts/Σminutes from raw totals — never from rounded child CPH.
        "mtdChartsRaw": total_charts_mtd,
        "mtdMinutes": total_minutes,
        "cphActualMtd": cph_actual_mtd,
        # Goal-integrity contract: card-level goal coverage rolled up from
        # the nested rows' RAW minute sums (D-31 rule — never averaged
        # child ratios). None when no row carries coverage metadata.
        "goalCoverage": _rollup_goal_coverage(nested_rows),
        "baselineCoverage": _rollup_baseline_coverage(nested_rows),
        "pacePct": pace_pct,
        "timePct": time_pct,
        "paceDiff": diff,
        "projected": projected,
        "workingDaysTotal": wd_total,
        "workingDaysElapsed": wd_elapsed,
        "daysRemaining": days_remaining,
        "exposure": exposure,
        "sevenDay": _client_seven_day_volume(rows_for_client, today),
        "nestedRows": nested_rows,
        **card_start_model,
        "operationalAgeWorkingDays": wd_elapsed,
        "scheduleStatus": _schedule_status(
            card_effective_start, card_deadline, today,
            has_actual_production=card_start_model["hasActualProduction"]),
        # Backward-compatible planned-window alias.
        "startDate": card_start,
        "completionDeadline": card_deadline,
    }


def build_all_cards(
    commitments: list[dict],
    actuals: list[dict],
    mrm_inv: dict,
    mapping: dict,
    resolver,
    today_str: str,
    filtered_actuals: list[dict] | None = None,
) -> list[dict]:
    """Compute one card per StandardizedClient that has a commitment row.

    If `filtered_actuals` is provided, actuals rows that the season-to-date
    StatusDate filter drops (and rows without Project_Year, and rows whose
    grain has no commitment) are appended to it for diagnostic CSV emit.
    """
    # Reset the per-run logs (Part A / D-28 / D-29); _build_card appends to
    # them as it canonicalizes each client's windows and attributes actuals.
    _SEASON_COLLAPSE_LOG.clear()
    _WINDOW_AGGREGATION_LOG.clear()
    _ALLOCATION_LOG.clear()
    _INVENTORY_DOH_LOG.clear()
    _TYPE_INVENTORY_SHARE_LOG.clear()
    today = datetime.strptime(today_str, "%Y-%m-%d").date()
    by_client_actuals, by_client_start_evidence = (
        _index_actuals_and_start_evidence_by_client(actuals))
    inv_idx = _index_inventory_by_grain(mrm_inv.get("rows") or [], mapping)
    # Wave 2: the type-grain companion index. Only sources whose inventory
    # feed authors a Coding_Type appear in it (today: MRM); the rest have no
    # entry and their children render an explicit unmeasured state.
    type_inv_idx = _index_inventory_by_grain_and_type(
        mrm_inv.get("rows") or [], mapping)
    # §D: the AUTHORED-grain index (Source × Project Year × Review Type kept),
    # plus the rows whose Source the model cannot resolve. The unresolved rows
    # are reported, never guessed into a lane, and never allowed to block the
    # rows that DO resolve.
    authored_inv_idx, _unresolved_inv = _index_inventory_authored(
        mrm_inv.get("rows") or [], mapping)
    _INVENTORY_UNRESOLVED_SOURCE_LOG.clear()
    _INVENTORY_UNRESOLVED_SOURCE_LOG.extend(_unresolved_inv)

    # Map commitments to StandardizedClient via Client_Mapping at Phase 4
    # boundary. The commitments file Client column is keyed with canonical /
    # standardized names and inconsistent casing, so a plain `mapping.get(raw)`
    # (exact RawClient only) silently drops them. Resolve through ClientResolver
    # instead: exact RawClient -> normalized RawClient -> normalized
    # StandardizedClient -> None. Group + is_key_account come from the entry.
    cm_resolver = client_mapping.ClientResolver(mapping) if mapping else None
    cards_in: dict[str, list[dict]] = defaultdict(list)
    client_meta: dict[str, dict] = {}
    for c in commitments:
        raw = c["Client"]
        entry = cm_resolver.resolve(raw) if cm_resolver else None
        if entry and entry.get("standardized"):
            std = entry["standardized"]
            group = entry.get("group") or ""
            is_ka = bool(entry.get("is_key_account"))
        else:
            std = raw
            group = ""
            is_ka = False
        cards_in[std].append(c)
        meta = client_meta.setdefault(std, {"group": group, "is_key_account": is_ka})
        # If multiple commitments for the same client disagree on Group,
        # use the Y vote (key-account membership is sticky).
        if is_ka:
            meta["is_key_account"] = True
        if group and not meta["group"]:
            meta["group"] = group

    cards: list[dict] = []
    for std, cmts in cards_in.items():
        meta = client_meta[std]
        rows = by_client_actuals.get(std, [])
        cards.append(_build_card(
            std, meta["group"], meta["is_key_account"],
            cmts, rows, inv_idx, today, resolver,
            filtered_actuals=filtered_actuals,
            qualifying_start_rows=by_client_start_evidence.get(std, []),
            type_inv_idx=type_inv_idx,
            authored_inv_idx=authored_inv_idx,
        ))

    # ---- §D: inventory conservation, closed explicitly --------------------
    # Every authored inventory key either lands on a commitment child or is
    # reported here. An open queue that matches no commitment is a real fact
    # about the business (work in hand that nothing committed to), and the one
    # thing it must never do is disappear between the feed and the page — that
    # is how a reader concludes the queue is empty when it is merely unjoined.
    _claimed: set[tuple] = set()
    for _c in cards:
        for _n in _c.get("nestedRows") or []:
            for _ch in _n.get("codingTypeChildren") or []:
                for _k in _ch.get("typeInventoryOwnerKeys") or []:
                    _claimed.add(tuple(_k))
    _INVENTORY_UNOWNED_LOG.clear()
    for _k, _v in sorted(authored_inv_idx.items()):
        if _k in _claimed or _v["open"] <= 0:
            continue
        _INVENTORY_UNOWNED_LOG.append({
            "client": _k[0], "source": _k[1], "projectYear": _k[2],
            "segment": _k[3], "programBucket": _k[4], "reviewType": _k[5],
            "codingType": _k[6], "openUnits": _v["open"],
            "state": INV_OWN_UNOWNED_GRAIN,
            "detail": ("Open inventory at an authored grain with no matching "
                       "commitment child; counted and named, never folded "
                       "into a neighbouring queue"),
        })

    # ---- §D conservation rows, PUBLISHED (D-105.10) -----------------------
    # The identity was computed and gated but appeared in no artifact, so a
    # reader could not check it — and an unowned population of ~103k units was
    # visible only as a grain COUNT with no magnitude. Every unit in the feed
    # is now accounted for on the face of the artifact: displayed, unowned, or
    # unresolved-source, summing to the feed with an explicit residual.
    _c_displayed = sum(
        (_ch.get("typeOpenInventory") or 0.0)
        for _c in cards for _n in (_c.get("nestedRows") or [])
        for _ch in (_n.get("codingTypeChildren") or []))
    _c_unowned = sum(_r["openUnits"] for _r in _INVENTORY_UNOWNED_LOG)
    _c_unresolved = sum(_r["openUnits"] for _r in _INVENTORY_UNRESOLVED_SOURCE_LOG)
    _c_feed = sum((_r.get("Total_Open") or 0.0) for _r in (mrm_inv.get("rows") or []))
    _c_residual = _c_feed - _c_displayed - _c_unowned - _c_unresolved
    _c_top = "; ".join(
        f"{_r['client']}/{_r['programBucket']}/{_r['reviewType']}/"
        f"{_r['codingType']}={_r['openUnits']:,.0f}"
        for _r in sorted(_INVENTORY_UNOWNED_LOG,
                         key=lambda x: (-x["openUnits"], x["client"]))[:3])
    for _lbl, _units, _status, _note in (
        ("DISPLAYED_ON_TYPE_CHILDREN", _c_displayed, INV_OWN_MATCHED,
         "Open units owned by a commitment child and rendered on the page"),
        ("UNOWNED_AUTHORED_GRAINS", _c_unowned, INV_OWN_UNOWNED_GRAIN,
         f"{len(_INVENTORY_UNOWNED_LOG)} authored grain(s) with open work and "
         f"no matching commitment child. Largest: {_c_top or 'none'}"),
        ("UNRESOLVED_SOURCE", _c_unresolved, INVENTORY_SOURCE_UNRESOLVED,
         f"{len(_INVENTORY_UNRESOLVED_SOURCE_LOG)} row(s) whose authored "
         f"Source has no lane in the actuals/commitment vocabulary; held, "
         f"never mapped, never dropped"),
        ("RAW_FEED_TOTAL", _c_feed, "FEED_TOTAL",
         "Σ Total_Open over the latest inventory snapshot"),
        ("RESIDUAL", _c_residual, "RESIDUAL",
         "feed − displayed − unowned − unresolved; must be 0"),
    ):
        # Every schema field is present and BLANK unless it carries meaning
        # here. Consumers of this log index fields directly (`r["Source"]`,
        # `r["Difference"]`), so a partial row is a KeyError waiting for the
        # next reader; and a blank is the honest value — a conservation row
        # has no throughput, no DOH and no correction to report.
        _row = {_f: "" for _f in INVENTORY_DOH_FIELDS}
        _row.update({
            # The `__CONSERVATION__` prefix sorts these together at the end of
            # the artifact under the writer's existing (key, Source) ordering,
            # so they read as a summary block rather than interleaving with
            # the per-grain rows.
            "Inventory_Ownership_Key": f"__CONSERVATION__|{_lbl}",
            "Inventory_Numerator_Grain": "feed conservation",
            "Row_Role": DOH_ROW_CONSERVATION,
            "Ownership_Status": _status,
            "Reconciliation_Units": _round6(_units),
            "Parent_DOH_Derivation": _note,
        })
        _INVENTORY_DOH_LOG.append(_row)

    # Sort: status-worst-first, then exposure descending. Client name breaks
    # ties so the order never depends on the commitments sheet's row order.
    cards.sort(key=lambda c: (
        STATUS_SORT_RANK.get(c["status"], 99),
        -c["exposure"],
        str(c.get("standardizedClient") or ""),
    ))
    return cards


def build_start_date_reconciliation(cards: list[dict]) -> dict:
    """Read-only reconciliation over authoritative nested season records.

    The artifact's key is the PARENT window grain (client, source, segment,
    program bucket, project year, review type, planned start, deadline) —
    deliberately WITHOUT Coding_Type, so the published key contract and its
    downstream join (`capacity_calendar_year.load_effective_starts`) are
    unchanged by the Wave 1 type split. A parent that now resolves into
    several coding-type rows is ROLLED UP, never emitted several times: the
    parent's start evidence is the EARLIEST actual production record across
    its type rows, which is what "oldest actual record for this window"
    has always meant. Ties break on coding type so the choice is
    iteration-order independent.
    """
    rows: list[dict] = []
    earliest: tuple[int, str] | None = None
    latest: tuple[int, str] | None = None
    before = after = matched = 0
    broad_client_only: list[str] = []
    for card in cards:
        client = card.get("standardizedClient") or ""
        by_parent: dict[str, dict] = {}
        for record in card.get("nestedRows") or []:
            key = " | ".join(str(v or "—") for v in (
                client, record.get("source"), record.get("segment"),
                record.get("programBucket"), record.get("projectYear"),
                record.get("reviewType"), record.get("plannedStartDate"),
                record.get("completionDeadline"),
            ))
            rank = (record.get("actualStartDate") or "9999-12-31",
                    str(record.get("codingType") or ""))
            held = by_parent.get(key)
            if held is None or rank < held["_rank"]:
                by_parent[key] = {"_rank": rank, "record": record}
        for key in sorted(by_parent):
            record = by_parent[key]["record"]
            rule = record.get("actualStartMatchRule") or ""
            is_broad = "CLIENT_ONLY" in rule
            if is_broad:
                broad_client_only.append(key)
            row = {
                "Client Pulse key": key,
                "Planned start": record.get("plannedStartDate") or "",
                "Oldest actual record": record.get("actualStartDate") or "",
                "Effective start": record.get("effectiveStartDate") or "",
                "Start source": record.get("startDateSource") or START_SOURCE_UNAVAILABLE,
                "Final status": record.get("projectStartStatus") or PROJECT_START_NOT_STARTED,
                "Matching rule": rule,
                "Broad client-only match": "Y" if is_broad else "N",
            }
            rows.append(row)
            delta = record.get("startDelayDays")
            if delta is None:
                continue
            if delta < 0:
                before += 1
                candidate = (-delta, key)
                if earliest is None or candidate[0] > earliest[0]:
                    earliest = candidate
            elif delta > 0:
                after += 1
                candidate = (delta, key)
                if latest is None or candidate[0] > latest[0]:
                    latest = candidate
            else:
                matched += 1

    rows.sort(key=lambda r: r["Client Pulse key"])
    actual_count = sum(r["Start source"] == START_SOURCE_ACTUAL for r in rows)
    fallback_count = sum(r["Start source"] == START_SOURCE_COMMITMENT for r in rows)
    no_date_count = sum(r["Start source"] == START_SOURCE_UNAVAILABLE for r in rows)
    return {
        "rows": rows,
        "summary": {
            "totalClientPulseRecords": len(rows),
            "recordsUsingActualProductionStart": actual_count,
            "recordsUsingCommitmentFallback": fallback_count,
            "recordsWithNoUsableDate": no_date_count,
            "actualStartedBeforePlanned": before,
            "actualStartedAfterPlanned": after,
            "actualAndPlannedMatched": matched,
            "largestEarlyStartDifferenceDays": earliest[0] if earliest else None,
            "largestEarlyStartKey": earliest[1] if earliest else None,
            "largestLateStartDifferenceDays": latest[0] if latest else None,
            "largestLateStartKey": latest[1] if latest else None,
            "broadClientOnlyMatchCount": len(broad_client_only),
            "broadClientOnlyMatchKeys": broad_client_only,
        },
    }


# ============================================================================
# SELECTION
# ============================================================================

def select_pulse_cards(cards: list[dict], cap: int = PULSE_CARD_CAP) -> tuple[list[dict], int]:
    """Pulse selection (scope §288-294 LOCKED):
        1. All At Risk shown
        2. All Behind shown
        3. Top-N Monitor by exposure fills remaining slots
        4. Hard cap = 12 cards total

    Returns (selected_cards, overflow_count). `overflow_count` = number of
    flagged clients not shown (drives the "+ N more flagged clients" footer).
    """
    at_risk = [c for c in cards if c["status"] == STATUS_AT_RISK]
    behind  = [c for c in cards if c["status"] == STATUS_BEHIND]
    monitor = [c for c in cards if c["status"] == STATUS_MONITOR]
    monitor.sort(key=lambda c: -c["exposure"])

    selected = at_risk + behind
    overflow_after_must = max(0, len(selected) - cap)
    if overflow_after_must:
        # Hard cap won — At Risk + Behind alone overshoot 12. Worst-first
        # ordering already in the list; truncate.
        selected = selected[:cap]
        return selected, overflow_after_must

    remaining_slots = cap - len(selected)
    monitor_picked = monitor[:remaining_slots]
    selected = selected + monitor_picked
    overflow = max(0, len(monitor) - len(monitor_picked))
    return selected, overflow


def select_key_accounts_cards(cards: list[dict]) -> list[dict]:
    """Key Accounts selection (scope §283 LOCKED): every client whose Group
    is flagged Is_Key_Account=Y in Client_Mapping.csv. Always shown,
    regardless of status. No cap. Same status-worst-first + exposure sort.

    Phase 5.5 P3 supersedes this with `select_key_accounts_groups` (Group
    grain). Kept for backwards compatibility with any caller that still
    wants the StandardizedClient-grain selection (none today)."""
    return [c for c in cards if c["isKeyAccount"]]


# ============================================================================
# PHASE 5.5 P3 — KEY ACCOUNTS GROUP-GRAIN AGGREGATION
# ============================================================================

def _compute_worst_of_chip(group_status: str, sub_cards: list[dict]) -> dict | None:
    """Worst-of indicator chip for a Group card.

    Counts sub-clients whose status tier is worse than the Group headline tier
    per CHIP_SEVERITY (Phase 5.5 P3 locked design). When count > 0, returns a
    dict with chip metadata; when count == 0 (uniform or all-better-than-
    headline), returns None and the renderer suppresses the chip.

    Returned dict shape (kept neutral — phrasing must not include forbidden
    period-over-period words; see smoke gate 5.5.P):
        {
            "count":       int,    # sub-clients flagged
            "total":       int,    # total sub-clients
            "worstStatus": str,    # status string of the worst flagged sub
            "worstColor":  str,    # color hex of the worst flagged sub
            "label":       str,    # rendered chip label (neutral)
        }
    """
    if not sub_cards:
        return None
    group_sev = CHIP_SEVERITY.get(group_status, 0)
    flagged = [s for s in sub_cards
               if CHIP_SEVERITY.get(s["status"], 0) > group_sev]
    if not flagged:
        return None
    worst = max(flagged, key=lambda s: CHIP_SEVERITY.get(s["status"], 0))
    return {
        "count":       len(flagged),
        "total":       len(sub_cards),
        "worstStatus": worst["status"],
        "worstColor":  STATUS_COLOR.get(worst["status"], "#7D7F81"),
        "label":       f"⚠ {len(flagged)}/{len(sub_cards)} sub-clients flagged",
    }


def _aggregate_cards_by_group(
    group_label: str,
    sub_cards: list[dict],
    today: date,
) -> dict:
    """Roll up StandardizedClient-grain sub-cards into one Group-grain card.

    Headline status: volume-weighted blend per locked Phase 5.5 P3 design —
    `pace_pct = sum(sub.seasonToDate) / sum(sub.commitmentOnshore)`,
    `time_pct = working_days_elapsed / working_days_total` over the union
    season window (min start, max deadline across sub-cards). Apply the
    locked 5-tier classifier + projected_total < 0.85 × commitment branch
    at the Group level.

    Inventory rollup: worst-of (Empty > Tight > Excessive > Healthy > N/A)
    across sub-card states (matches scope §610 pattern).

    Sparkline: per-day sum across sub-cards' sevenDay arrays.

    Sub-clients within the Group are sorted pace-worst-first (same hierarchy
    as scope §593) so the 13-column flat expansion lists them in priority
    order. Within each sub-client, its own nested rows preserve the Phase 4
    sort.

    Singleton Groups (1 sub-card) round-trip cleanly: aggregation is the
    identity, status is identical, worst-of chip suppressed (no sub is
    "worse than itself").
    """
    if not sub_cards:
        raise ValueError(f"_aggregate_cards_by_group: no sub-cards for {group_label!r}")

    sub_cards_sorted = sorted(
        sub_cards,
        key=lambda c: (STATUS_SORT_RANK.get(c["status"], 99), -c["exposure"]),
    )

    total_commitment_total = sum(s["commitmentTotal"] for s in sub_cards_sorted)
    total_commitment_onshore = sum(s["commitmentOnshore"] for s in sub_cards_sorted)
    total_season = sum(s["seasonToDate"] for s in sub_cards_sorted)
    total_mtd = sum(s["mtdCharts"] for s in sub_cards_sorted)

    # Union season window: planned and actual starts are distinct. Operational
    # age uses earliest actual across the Group; the planned minimum remains a
    # pre-start/reconciliation reference.
    planned_starts = [s["plannedStartDate"] for s in sub_cards_sorted
                      if s.get("plannedStartDate")]
    actual_starts = [s["actualStartDate"] for s in sub_cards_sorted
                     if s.get("actualStartDate")]
    deadlines = [s["completionDeadline"] for s in sub_cards_sorted if s.get("completionDeadline")]
    group_start_model = _resolve_start_model(
        min(planned_starts) if planned_starts else None,
        min(actual_starts) if actual_starts else None,
    )
    group_effective_start = group_start_model["effectiveStartDate"]
    group_deadline = max(deadlines) if deadlines else None

    if (total_commitment_onshore > 0
            and group_start_model["hasActualProduction"]
            and group_effective_start and group_deadline):
        s_date = _parse_iso(group_effective_start) or today
        d_date = _parse_iso(group_deadline) or today
        wd_total = _working_days_in_range(s_date, d_date)
        wd_elapsed = (_working_days_in_range(s_date, min(today, d_date))
                      if today >= s_date else 0)
        pace_pct = total_season / total_commitment_onshore
        time_pct = wd_elapsed / wd_total if wd_total > 0 else 0.0
        diff = pace_pct - time_pct
        projected = (total_season * (wd_total / wd_elapsed)) if wd_elapsed > 0 else 0.0
        days_remaining = _working_days_in_range(today, d_date) if d_date >= today else 0
        if today < s_date or wd_total <= 0:
            status = STATUS_AWAITING
        else:
            status = status_for_diff(diff, projected, total_commitment_onshore)
    elif total_commitment_onshore > 0:
        p_date = _parse_iso(group_start_model["plannedStartDate"])
        d_date = _parse_iso(group_deadline)
        wd_total = (_working_days_in_range(p_date, d_date)
                    if p_date is not None and d_date is not None else 0)
        wd_elapsed = 0
        pace_pct = total_season / total_commitment_onshore
        time_pct = 0.0
        diff = pace_pct
        projected = 0.0
        plan_from = max(today, p_date) if p_date is not None else today
        days_remaining = (_working_days_in_range(plan_from, d_date)
                          if d_date is not None and d_date >= plan_from else 0)
        status = STATUS_AWAITING
    else:
        # All sub-cards have zero onshore commitment (e.g., Pct_Onshore=0
        # across the Group). Reproduce the same behavior as a singleton
        # sub-card: Awaiting Actuals.
        pace_pct = time_pct = diff = projected = 0.0
        wd_total = wd_elapsed = days_remaining = 0
        status = STATUS_AWAITING

    # Worst-of inventory rollup
    sub_inv_states = [s["inventoryState"] for s in sub_cards_sorted]
    rollup_state = worst_inventory_health(sub_inv_states)

    # Aggregated sparkline: per-day sum across sub-cards
    spark_by_day: dict[str, float] = defaultdict(float)
    for s in sub_cards_sorted:
        for entry in s.get("sevenDay", []):
            spark_by_day[entry["date"]] += entry["volume"]
    seven_day = [
        {"date": d, "volume": int(round(spark_by_day[d]))}
        for d in sorted(spark_by_day)
    ]

    # MTD CPH actual — D-31 (v1.4 Loop C): Σ raw charts / (Σ raw minutes/60),
    # both sides on the same raw current-month basis the sub-cards' own
    # cphActualMtd uses. (The former path reconstructed hours =
    # charts/cphActualMtd from the sub-card's derived CPH — a lossy
    # derivation the CPH audit bans: never recompute CPH from child CPH.)
    total_mtd_minutes = sum((s.get("mtdMinutes") or 0.0) for s in sub_cards_sorted)
    total_mtd_charts_raw = sum((s.get("mtdChartsRaw") or 0.0) for s in sub_cards_sorted)
    if total_mtd_minutes > 0:
        cph_actual_mtd = total_mtd_charts_raw / (total_mtd_minutes / 60.0)
    else:
        cph_actual_mtd = 0.0

    # Upstream-Blocked rollup: union of sub-cards' upstream-blocked grains
    upstream_blocked_grains: list[str] = []
    upstream_blocked = False
    for s in sub_cards_sorted:
        if s.get("upstreamBlocked"):
            upstream_blocked = True
            for grain in s.get("upstreamBlockedGrains", []):
                # Prefix sub-client name to disambiguate
                upstream_blocked_grains.append(f"{s['standardizedClient']} · {grain}")

    # Flat expansion: every sub-client's nested rows; each row carries
    # `clientStandardizedClient` so the renderer can populate the new
    # Client column (locked Phase 5.5 P3 design).
    flat_nested_rows: list[dict] = []
    for s in sub_cards_sorted:
        for nr in s.get("nestedRows", []):
            row = dict(nr)
            row["clientStandardizedClient"] = s["standardizedClient"]
            flat_nested_rows.append(row)
    # Phase 8 Decision 9: re-sort flat rows Source-first (Episource → MRM →
    # Gamma) then pace-worst-first within Source. The sub-card-level
    # ordering is preserved as a tiebreaker by the stable sort whenever the
    # primary keys are equal.
    flat_nested_rows.sort(key=_expansion_row_sort_key)

    exposure = total_commitment_onshore * abs(diff)

    chip = _compute_worst_of_chip(status, sub_cards_sorted)

    # Phase 8: aggregate per-Source totals across sub-cards (Group cards
    # are the union of their sub-cards' source breakdowns). Aggregate is
    # commutative because each sub-card's sourceTotals is built off
    # commitment-additive numerators.
    group_source_totals = _aggregate_source_totals(
        [s.get("sourceTotals") or {} for s in sub_cards_sorted]
    )
    group_sources = sorted(
        {src for s in sub_cards_sorted for src in (s.get("sources") or [])},
        key=lambda x: SOURCE_SORT_RANK.get(x, 99),
    )

    return {
        "standardizedClient":      group_label,  # Group label is the headline
        "group":                   group_label,
        "isKeyAccount":            True,
        "isGroupCard":             True,
        "sources":                 group_sources,
        "sourceTotals":            group_source_totals,
        "groupLabel":              group_label,
        "subClients":              sub_cards_sorted,
        "subClientsTotal":         len(sub_cards_sorted),
        "subClientsFlaggedCount": (chip["count"] if chip else 0),
        "worstOfChip":             chip,
        "status":                  status,
        "statusColor":             STATUS_COLOR[status],
        "inventoryState":          rollup_state,
        "inventoryColor":          INV_COLOR[rollup_state],
        "upstreamBlocked":         upstream_blocked,
        "upstreamBlockedGrains":   upstream_blocked_grains,
        "commitmentTotal":         total_commitment_total,
        "commitmentOnshore":       total_commitment_onshore,
        "seasonToDate":            total_season,
        "mtdCharts":               total_mtd,
        "cphActualMtd":            cph_actual_mtd,
        # Goal coverage rolled up from the flat rows' raw minute sums
        # (same D-31 raw-sums rule as cphActualMtd).
        "goalCoverage":            _rollup_goal_coverage(flat_nested_rows),
        "baselineCoverage":        _rollup_baseline_coverage(flat_nested_rows),
        "pacePct":                 pace_pct,
        "timePct":                 time_pct,
        "paceDiff":                diff,
        "projected":               projected,
        "workingDaysTotal":        wd_total,
        "workingDaysElapsed":      wd_elapsed,
        "daysRemaining":           days_remaining,
        "exposure":                exposure,
        "sevenDay":                seven_day,
        "nestedRows":              flat_nested_rows,
        **group_start_model,
        "operationalAgeWorkingDays": wd_elapsed,
        "scheduleStatus": _schedule_status(
            group_effective_start, group_deadline, today,
            has_actual_production=group_start_model["hasActualProduction"]),
        # Backward-compatible planned-window alias.
        "startDate":               group_start_model["plannedStartDate"],
        "completionDeadline":      group_deadline,
    }


def select_key_accounts_groups(cards: list[dict], today_str: str) -> list[dict]:
    """Phase 5.5 P3: roll StandardizedClient cards up to the Group grain
    for the Key Accounts tab.

    Groups by `card["group"]` for cards flagged isKeyAccount=True. A card
    with isKeyAccount=True but no Group falls back to its
    StandardizedClient as the group label (singleton rollup — identity).

    Returns Group-grain cards sorted status-worst-first + exposure desc
    (same hierarchy as Phase 4 sub-card sort).
    """
    today = datetime.strptime(today_str, "%Y-%m-%d").date()
    by_group: dict[str, list[dict]] = defaultdict(list)
    for c in cards:
        if not c.get("isKeyAccount"):
            continue
        label = c.get("group") or c["standardizedClient"]
        by_group[label].append(c)

    group_cards: list[dict] = []
    for label, subs in by_group.items():
        group_cards.append(_aggregate_cards_by_group(label, subs, today))

    group_cards.sort(key=lambda g: (
        STATUS_SORT_RANK.get(g["status"], 99),
        -g["exposure"],
    ))
    return group_cards


# ============================================================================
# DASHBOARD ENTRY POINTS
# ============================================================================

def _pulse_strip_kpis(all_cards: list[dict]) -> dict:
    """Top pulse strip — 5 KPI summary cards (scope O21 LOCKED).
        - Total clients with commitments
        - At Risk count
        - Behind count
        - Monitor count
        - Upstream-Blocked count (Behind/At Risk + Empty inventory)
    """
    by_status: dict[str, int] = defaultdict(int)
    for c in all_cards:
        by_status[c["status"]] += 1
    upstream = sum(1 for c in all_cards if c["upstreamBlocked"])
    return {
        "totalClients":      len(all_cards),
        "atRisk":            by_status[STATUS_AT_RISK],
        "behind":            by_status[STATUS_BEHIND],
        "monitor":           by_status[STATUS_MONITOR],
        "onTrack":           by_status[STATUS_ON_TRACK],
        "ahead":             by_status[STATUS_AHEAD],
        "awaiting":          by_status[STATUS_AWAITING],
        "upstreamBlocked":   upstream,
    }


# Trailing window (business days) for the Client Pulse "current run-rate"
# used by the Estimated Days-to-Clear card. ~1 calendar month.
CAPACITY_RATE_WINDOW_BDAYS = 20


def _pulse_capacity_summary(
    all_cards: list[dict],
    actuals: list[dict],
    today_str: str,
    filtered_actuals: list[dict] | None,
) -> dict:
    """Leadership capacity + attribution summary for the Client Pulse top strip.

    - **To Code** = Σ commitmentOnshore − Σ seasonToDate across ALL
      commitment-bearing cards (card-level totals already de-duped across
      nested rows, so no double-count). Clamped ≥ 0 at aggregate; over-delivery
      reported separately, never as a negative.
    - **Estimated Days-to-Clear** = To Code ÷ current coding run-rate, where the
      rate is total coding charts over the trailing CAPACITY_RATE_WINDOW_BDAYS
      business days ÷ those business days. Business-day based (matches the pace
      math). None when the rate is 0/unavailable. A capacity/alarm signal only.
    - **Prior-season tail** (O-A) = actuals with no matching commitment grain
      whose Project_Year predates the active year — visible for trust, NOT
      counted as committed delivery; auditable in filtered_actuals.csv.
    """
    sum_commit = sum(c["commitmentOnshore"] for c in all_cards)
    sum_done = sum(c["seasonToDate"] for c in all_cards)
    to_code = max(0.0, sum_commit - sum_done)
    over_delivery = sum(max(0.0, c["seasonToDate"] - c["commitmentOnshore"]) for c in all_cards)

    today = datetime.strptime(today_str, "%Y-%m-%d").date()
    # N-A2 (2026-08-24). This used to walk back CAPACITY_RATE_WINDOW_BDAYS
    # business days WITHOUT counting `today`, so the window labelled "trailing
    # 20 business days" carried 21 business dates on a weekday anchor — and
    # therefore did not match `capacity_needed`, which costs the same demand
    # over its own trailing-20 window. Both now come from the same calendar
    # and the same convention.
    start = business_days.business_days_back(today, CAPACITY_RATE_WINDOW_BDAYS)
    start_iso = start.isoformat()
    trail_charts = sum((r.get("Chart_Count") or 0) for r in actuals
                       if start_iso <= (r.get("StatusDate") or "") <= today_str)
    nbd = _working_days_in_range(start, today)
    daily_rate = (trail_charts / nbd) if nbd > 0 else 0.0
    est_days = (to_code / daily_rate) if daily_rate > 0 else None

    active_year = int(today_str[:4])
    prior_tail = 0.0
    curr_uncommitted = 0.0
    for r in (filtered_actuals or []):
        if r.get("Reason") != "no_commitment_for_grain":
            continue
        try:
            py = int(r.get("Project_Year"))
        except (TypeError, ValueError):
            py = None
        cc = r.get("Chart_Count") or 0
        if py is not None and py < active_year:
            prior_tail += cc
        else:
            curr_uncommitted += cc

    return {
        "sumCommitment":     sum_commit,
        "sumCompleted":      sum_done,
        "toCode":            to_code,
        "overDelivery":      over_delivery,
        "dailyRate":         daily_rate,
        "rateWindowBdays":   CAPACITY_RATE_WINDOW_BDAYS,
        "estDaysToClear":    est_days,
        "priorSeasonTail":   prior_tail,
        "currentUncommitted": curr_uncommitted,
        "activeYear":        active_year,
    }


def _build_og_transparency(all_cards: list[dict], og_engine: dict | None) -> list[dict]:
    """Compatibility wrapper returning exact source/work-type components."""
    if not og_engine:
        return []
    import og_ratios
    return og_ratios.build_downstream_analysis(all_cards, og_engine)["components"]


def build_pulse_dashboard_data(
    commitments: list[dict],
    actuals: list[dict],
    mrm_inv: dict,
    mapping: dict,
    resolver,
    today_str: str,
    filtered_actuals: list[dict] | None = None,
    og_engine: dict | None = None,
    inventory_miss_analysis: dict | None = None,
) -> dict:
    """Phase 5.5 P1: returns ALL commitment-bearing client cards with an
    `isCurated` flag indicating whether the card is part of the locked
    Pulse selection (At Risk + Behind always · top-N Monitor by exposure ·
    cap=12). The renderer hides non-curated cards via the
    `pulse-card-noncurated` class; the filter JS makes them findable.

    `cards` ordering: status-worst-first across the full 49 cards (same
    sort as Phase 4). The curated subset stays at the top of the array
    by virtue of the worst-first sort because curated = the most-flagged
    cards are precisely the worst-status ones.

    `filtered_actuals` is an optional accumulator: actuals rows dropped by
    the season-to-date StatusDate filter (or missing Project_Year, or no
    matching commitment grain) get appended for the orchestrator to write
    to filtered_actuals.csv.
    """
    all_cards = build_all_cards(commitments, actuals, mrm_inv, mapping, resolver, today_str,
                                 filtered_actuals=filtered_actuals)
    selected, overflow = select_pulse_cards(all_cards)
    selected_clients = {c["standardizedClient"] for c in selected}
    for c in all_cards:
        c["isCurated"] = c["standardizedClient"] in selected_clients
    kpis = _pulse_strip_kpis(all_cards)
    # Capacity + attribution summary (To Code / Est. Days-to-Clear / prior-season
    # tail). Computed AFTER build_all_cards so filtered_actuals is populated.
    capacity = _pulse_capacity_summary(all_cards, actuals, today_str, filtered_actuals)
    if og_engine:
        import og_ratios
        og_analysis = og_ratios.build_downstream_analysis(all_cards, og_engine)
    else:
        og_analysis = {
            "components": [], "diagnostics": [], "dqWarnings": [],
            "reconciliation": [], "reconciliationSummary": {}, "portfolio": None,
        }
    og_transparency = og_analysis["components"]
    start_reconciliation = build_start_date_reconciliation(all_cards)
    inv_analysis = inventory_miss_analysis or {}
    inv_diagnostics = inv_analysis.get("diagnostics") or []
    inventory_expectations = {
        "snapshot": dict(inv_analysis.get("snapshot") or {}),
        "matchingGrain": inv_analysis.get("matching_grain") or "",
        "misses": [dict(row) for row in (inv_analysis.get("misses") or [])],
        "actualsOnlyDiagnostics": [dict(row) for row in inv_diagnostics
                                   if row.get("Miss_Type") == "ACTUALS_ONLY_DIAGNOSTIC"],
        "diagnosticCounts": dict(Counter(
            row.get("Miss_Type", "") for row in inv_diagnostics)),
        "unknownProgramCount": len(inv_analysis.get("unknown_program_records") or []),
    }
    return {
        "metadata": {
            "today": today_str,
            "inventorySnapshot": mrm_inv.get("latest_snapshot"),
            "totalCommitmentRows": len(commitments),
            "totalCardsAll": len(all_cards),
            "totalCardsCurated": len(selected),
            "totalCardsShown": len(all_cards),  # all rendered (some hidden by default)
            "overflowCount": overflow,
            "cap": PULSE_CARD_CAP,
            # Phase 6 (b): commitment-weighted age drives the early-season
            # suffix on Forecast badges across Pulse + KA + KA expansion rows.
            "commitmentWeightedAge": compute_commitment_weighted_age(all_cards),
        },
        "kpis": kpis,
        "capacity": capacity,
        "ogTransparency": og_transparency,
        "ogDemandComponents": og_analysis["components"],
        "ogDemandDiagnostics": og_analysis["diagnostics"],
        "ogDemandSummary": og_analysis["portfolio"],
        "ogDQWarnings": og_analysis["dqWarnings"],
        "ogReconciliation": og_analysis["reconciliation"],
        "ogReconciliationSummary": og_analysis["reconciliationSummary"],
        "startDateReconciliation": start_reconciliation,
        "inventoryExpectations": inventory_expectations,
        # Wave 2: the compact planned-vs-delivered Coding Type mix result.
        # Computed here, off the same cards the page renders, so the artifact
        # and the surface cannot disagree.
        "codingTypeMix": build_coding_type_mix(all_cards, filtered_actuals),
        "cards": all_cards,
    }


def build_key_accounts_dashboard_data(
    commitments: list[dict],
    actuals: list[dict],
    mrm_inv: dict,
    mapping: dict,
    resolver,
    today_str: str,
) -> dict:
    """Single entry point for the Key Accounts tab.

    Phase 5.5 P3: cards are at the GROUP grain (one card per Group flagged
    Is_Key_Account=Y). Sub-clients accessible via the 13-column expansion
    on each Group card. Singleton Groups round-trip to identity. The
    Pulse tab (StandardizedClient grain) is unchanged.
    """
    all_cards = build_all_cards(commitments, actuals, mrm_inv, mapping, resolver, today_str)
    ka_group_cards = select_key_accounts_groups(all_cards, today_str)
    sub_card_count = sum(g["subClientsTotal"] for g in ka_group_cards)
    chip_count = sum(1 for g in ka_group_cards if g.get("worstOfChip"))
    return {
        "metadata": {
            "today": today_str,
            "inventorySnapshot": mrm_inv.get("latest_snapshot"),
            "totalCommitmentRows": len(commitments),
            "totalCardsAll": len(all_cards),
            "totalCardsShown": len(ka_group_cards),
            "totalSubClients": sub_card_count,
            "groupsWithChip": chip_count,
            # Phase 6 (b): same commitment-weighted age value as Pulse — they
            # share the same source set (all_cards) so the portfolio metric
            # is identical across tabs.
            "commitmentWeightedAge": compute_commitment_weighted_age(all_cards),
        },
        "cards": ka_group_cards,
    }


# ============================================================================
# RENDERING
# ============================================================================

PULSE_CSS = """
        /* D-35 baseline-coverage marker: muted/neutral — partial baseline
           coverage is a data-availability condition, not performance. */
        .bl-cov { color: var(--text-muted); font-size: 10px; cursor: help; }
        /* Client Pulse + Key Accounts tabs — Phase 4 */
        .pulse-strip { display: grid; grid-template-columns: repeat(5, 1fr); gap: 12px; margin-bottom: 16px; }
        .pulse-capacity-strip { display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; margin-bottom: 10px; }
        .pulse-tail-note { font-size: 12px; color: var(--text-body); background: #FBF7EE;
            border-left: 3px solid #B6862B; padding: 7px 10px; border-radius: 4px; margin-bottom: 16px; }
        .pulse-tail-note code { font-size: 11px; }
        .pulse-meta {
            background: var(--bg-card); border: 1px solid var(--border);
            border-radius: 8px; padding: 10px 14px; margin-bottom: 12px;
            font-size: 11px; color: var(--text-muted);
        }
        .pulse-card-grid { display: grid; grid-template-columns: 1fr; gap: 12px; }
        .pulse-card {
            background: var(--bg-card); border: 1px solid var(--border);
            border-radius: 12px; box-shadow: 0 2px 6px rgba(0,0,0,0.04);
            overflow: hidden;
        }
        .pulse-card-hdr {
            display: flex; justify-content: space-between; align-items: flex-start;
            padding: 12px 16px; gap: 12px;
            background: var(--bg-primary); border-bottom: 1px solid var(--border);
        }
        .pulse-client-name { font-size: 15px; font-weight: 700; color: var(--uhc-blue); }
        .pulse-group { font-size: 10px; color: var(--text-muted); margin-top: 2px;
            text-transform: uppercase; letter-spacing: 0.5px; }
        .pulse-start-meta { font-size: 10px; color: var(--text-muted); margin-top: 3px; }
        .pulse-start-primary { font-weight: 600; color: var(--text-body); white-space: nowrap; }
        .pulse-start-deadline { display: block; margin-top: 2px; font-size: 9px;
            color: var(--text-muted); white-space: nowrap; }
        .pulse-badges { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; justify-content: flex-end; }
        .pulse-badge {
            padding: 3px 12px; border-radius: 14px; color: white;
            font-size: 10px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.4px;
            white-space: nowrap;
        }
        /* U-7: #3A3C3E on the #E4B300 EXCESSIVE fill = 5.67:1 (was #4B4D4F, 4.34:1). */
        .pulse-badge.inv-excessive { color: #3A3C3E; }
        .pulse-badge.upstream {
            background: #4A1B0A; color: #FFFFFF;
            font-size: 9px; padding: 3px 10px;
        }
        .pulse-summary {
            display: grid; grid-template-columns: repeat(7, 1fr); gap: 0;
            border-bottom: 1px solid var(--border);
        }
        .pulse-summary > div {
            padding: 10px 12px; text-align: center;
            border-right: 1px solid var(--border);
        }
        .pulse-summary > div:last-child { border-right: none; }
        .pulse-stat-label {
            font-size: 9px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.3px;
            color: var(--text-muted); margin-bottom: 4px;
        }
        .pulse-stat-val {
            font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; font-size: 14px; font-weight: 700;
            color: var(--uhc-blue);
        }
        .pulse-stat-val.green { color: var(--green); }
        .pulse-stat-val.orange { color: var(--orange); }
        .pulse-stat-val.red { color: var(--red); }
        .pulse-stat-val.muted { color: var(--text-muted); }
        .pulse-progress {
            position: relative; height: 8px; border-radius: 4px;
            margin: 8px 16px; background: #D9F6FA;
        }
        .pulse-progress-fill { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 4px; }
        .pulse-progress-marker { position: absolute; top: -3px; bottom: -3px; width: 2px;
            background: var(--uhc-blue); border-radius: 1px; }
        .pulse-spark {
            display: flex; gap: 2px; align-items: flex-end; height: 28px;
            padding: 0 16px 8px 16px;
        }
        .pulse-spark-bar {
            flex: 1; min-height: 2px; border-radius: 2px 2px 0 0;
        }
        .pulse-toggle {
            cursor: pointer; padding: 8px 16px;
            background: var(--bg-tertiary); font-size: 11px;
            color: var(--uhc-blue); font-weight: 600;
            border-top: 1px solid var(--border);
            user-select: none;
        }
        .pulse-toggle::before { content: "▸ "; display: inline-block; transition: transform 0.15s; }
        .pulse-card.expanded .pulse-toggle::before { content: "▾ "; }
        .pulse-nested { display: none; }
        /* UX U-1/U-2 (Checkpoint C, R2): the expansion is a horizontally
           scrollable, keyboard-focusable region. `.pulse-card` keeps
           overflow:hidden for its rounded corners; the NESTED block is the
           one that scrolls, so the 16/17-column table is never clipped
           silently. Scroll-shadow cue (background-attachment trick) shows
           only while columns remain off-screen; opaque gradients on
           --bg-card so no row content bleeds through the cue. */
        .pulse-card.expanded .pulse-nested {
            display: block; overflow-x: auto; overflow-y: hidden;
            -webkit-overflow-scrolling: touch; position: relative;
            background:
                linear-gradient(to right, var(--bg-card) 30%, rgba(255,255,255,0)) left/40px 100% no-repeat,
                linear-gradient(to left, var(--bg-card) 30%, rgba(255,255,255,0)) right/40px 100% no-repeat,
                radial-gradient(farthest-side at 0 50%, rgba(0,38,119,.28), rgba(0,38,119,0)) left/18px 100% no-repeat,
                radial-gradient(farthest-side at 100% 50%, rgba(0,38,119,.28), rgba(0,38,119,0)) right/18px 100% no-repeat;
            background-attachment: local, local, scroll, scroll;
        }
        .pulse-nested:focus-visible { outline: 2px solid var(--uhc-blue); outline-offset: -2px; }
        /* Explicit right-edge cue, shown by JS only when the region actually
           overflows (scrollWidth > clientWidth) so a fitting desktop table
           carries no noise. Decorative: aria-hidden, no data. */
        .pulse-scroll-hint {
            display: none; font-size: 10px; color: var(--text-muted);
            padding: 4px 16px 0 16px; text-align: right; font-style: italic;
        }
        .pulse-scroll-hint.visible { display: block; }
        /* Sticky first column: the identity cell (Client on Key Accounts,
           Source on Client Pulse) stays visible while the numeric columns
           scroll. Opaque token backgrounds so the pinned cell never
           overlaps the final columns' text. */
        .pulse-nested .pulse-nested-table thead th:first-child,
        .pulse-nested .pulse-nested-table tbody td:first-child {
            position: sticky; left: 0; z-index: 2;
            background: var(--bg-card);
            box-shadow: inset -1px 0 0 var(--border);
        }
        .pulse-nested .pulse-nested-table thead th:first-child { background: var(--bg-tertiary); z-index: 3; }
        /* The inventory-miss detail tables reuse .pulse-nested-table's look
           but sit outside a .pulse-nested scroll region; they keep the
           global mobile block-scroll treatment the tracker exempts the
           class from. */
        @media (max-width: 768px) {
            .inventory-expectations-detail .pulse-nested-table { display: block; overflow-x: auto; }
        }
        .pulse-nested-table { width: 100%; border-collapse: collapse; font-size: 11px; }
        .pulse-nested-table thead th {
            background: var(--bg-tertiary);
            font-size: 9px; font-weight: 700;
            text-transform: uppercase; letter-spacing: 0.4px;
            padding: 6px 8px; color: var(--text-primary);
            border-bottom: 2px solid var(--border);
            white-space: nowrap;
        }
        .pulse-nested-table thead th:first-child { text-align: left; padding-left: 16px; }
        .pulse-nested-table thead th:not(:first-child) { text-align: right; }
        .pulse-nested-table tbody td {
            padding: 6px 8px; border-bottom: 1px solid #F0F2F5;
            font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; text-align: right;
        }
        .pulse-nested-table tbody td:first-child {
            text-align: left; padding-left: 16px;
            font-family: 'Segoe UI', sans-serif; color: var(--text-primary);
            font-weight: 600;
        }
        .pulse-nested-status, .pulse-nested-inv {
            padding: 2px 8px; border-radius: 10px; color: white;
            font-size: 9px; font-weight: 700;
            text-transform: uppercase; letter-spacing: 0.3px;
            display: inline-block;
        }
        .pulse-nested-inv.inv-excessive { color: #3A3C3E; } /* U-7: 5.67:1 on #E4B300 */
        /* D-105.10 — the open-unit count beside the inventory state badge.
           Recessed: the badge carries the verdict and reads first; this is
           the magnitude the verdict is about. Not uppercase and not a pill,
           so it reads as a number rather than as a second state. */
        .pulse-nested-inv-units {
            font-size: 10px; color: #63666A; font-weight: 600;
            white-space: nowrap;
        }
        /* Part C — schedule-lifecycle Status chip (grey/blue/green; distinct
           from the pace STATUS_COLOR palette) + readable Season label cell. */
        .pulse-nested-sched {
            padding: 2px 8px; border-radius: 10px; color: white;
            font-size: 9px; font-weight: 700;
            text-transform: uppercase; letter-spacing: 0.3px;
            display: inline-block; white-space: nowrap;
        }
        .pulse-nested-table tbody td.pulse-nested-season {
            white-space: nowrap;
            font-family: 'Segoe UI', sans-serif; color: var(--text-primary);
            font-size: 10px;
        }
        .pulse-baseline-green { color: var(--green); font-weight: 700; }
        .pulse-baseline-orange { color: var(--orange); font-weight: 700; }
        .pulse-baseline-red { color: var(--red); font-weight: 700; }
        .pulse-empty {
            background: var(--bg-card); border: 1px dashed var(--text-muted);
            border-radius: 8px; padding: 16px; text-align: center;
            font-size: 12px; color: var(--text-muted);
        }
        .pulse-overflow {
            text-align: center; padding: 10px; font-size: 11px; color: var(--text-muted);
            font-style: italic; margin-top: 8px;
        }
        /* Phase 5.5 P3 — worst-of indicator chip on Group cards */
        .pulse-badge.chip-worst {
            font-size: 10px; padding: 3px 10px;
            box-shadow: inset 0 0 0 1px rgba(255,255,255,0.35);
        }
        /* Phase 5.5 P3 — Client column on Group cards' 13-col expansion */
        .pulse-nested-table tbody td.pulse-nested-client {
            text-align: left; padding-left: 16px;
            font-family: 'Segoe UI', sans-serif; color: var(--text-primary);
            font-weight: 600; white-space: nowrap;
        }
        .pulse-nested-table tbody td.pulse-nested-client + td {
            text-align: left; padding-left: 8px;
            font-family: 'Segoe UI', sans-serif;
        }
        /* Phase 5.5 P1 — per-tab client filter */
        .pulse-filter-bar {
            display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
            margin-bottom: 12px; padding: 10px 14px;
            background: var(--bg-card); border: 1px solid var(--border);
            border-radius: 8px;
        }
        .pulse-filter-label {
            font-size: 11px; font-weight: 600; color: var(--text-muted);
            text-transform: uppercase; letter-spacing: 0.4px;
            white-space: nowrap;
        }
        .pulse-filter-input {
            flex: 1 1 220px; min-width: 0;
            padding: 6px 10px; font-size: 13px;
            border: 1px solid var(--border); border-radius: 6px;
            background: var(--bg-primary); color: var(--text-primary);
            font-family: 'Segoe UI', sans-serif;
        }
        .pulse-filter-input:focus {
            outline: none; border-color: var(--uhc-blue);
        }
        .pulse-filter-hint {
            font-size: 10px; color: var(--text-muted);
            font-style: italic; white-space: nowrap;
        }
        .pulse-empty-filter {
            text-align: center; padding: 24px; font-size: 12px;
            color: var(--text-muted); font-style: italic;
        }
        /* Phase 6 (c): mapped-but-no-commitment hint — distinguishable from
           the generic "no match" hint via background + border accent. Same
           container, different class on hint-fire. */
        .pulse-empty-filter.pulse-empty-filter-mapped {
            background: #FFF8EC; color: #7A4A00; border-radius: 8px;
            border-left: 3px solid var(--orange);
            text-align: left; font-style: normal; padding: 12px 16px;
        }
        /* Phase 8 — Source chip on card header + Source pill in expansion */
        .pulse-badge.src-chip {
            font-size: 10px; padding: 3px 10px;
            box-shadow: inset 0 0 0 1px rgba(255,255,255,0.35);
        }
        .pulse-badge.src-chip-multi {
            letter-spacing: 0.6px;
        }
        .pulse-nested-src {
            display: inline-block;
            padding: 2px 8px; border-radius: 10px;
            color: white; font-size: 9px; font-weight: 700;
            text-transform: uppercase; letter-spacing: 0.3px;
            font-family: 'Segoe UI', sans-serif;
        }
        .pulse-nested-src-cell {
            text-align: left !important;
            padding-left: 8px !important;
            font-family: 'Segoe UI', sans-serif !important;
        }
        .pulse-nested-inv.pulse-inv-na {
            font-style: italic;
        }
        /* Phase 8 — Source filter dropdown */
        .pulse-source-select {
            padding: 6px 10px; font-size: 13px;
            border: 1px solid var(--border); border-radius: 6px;
            background: var(--bg-primary); color: var(--text-primary);
            font-family: 'Segoe UI', sans-serif; cursor: pointer;
        }
        .pulse-source-select:focus {
            outline: none; border-color: var(--uhc-blue);
        }
        .pulse-source-label {
            font-size: 11px; font-weight: 600; color: var(--text-muted);
            text-transform: uppercase; letter-spacing: 0.4px;
            white-space: nowrap;
        }
        /* O-G downstream-demand transparency table (Pulse — derivation home) */
        .og-transparency { margin-top: 18px; max-width: 100%; }
        .og-transparency > summary {
            cursor: pointer; font-size: 13px; font-weight: 700; color: var(--uhc-blue);
            text-transform: uppercase; letter-spacing: 0.4px; padding: 8px 0;
        }
        .og-note { font-size: 11px; color: var(--text-muted); margin: 4px 0 10px 0; line-height: 1.5; }
        /* U-3 (Checkpoint C, R2): the 311-row derivation table lives in a
           bounded, focusable scroll region so its header can stick; the
           same scroll-shadow cue as .pulse-nested marks columns off-screen. */
        .og-table-scroll {
            max-width: 100%; overflow: auto; max-height: 70vh; position: relative;
            border: 1px solid var(--border); border-radius: 6px;
            background:
                linear-gradient(to right, var(--bg-card) 30%, rgba(255,255,255,0)) left/40px 100% no-repeat,
                linear-gradient(to left, var(--bg-card) 30%, rgba(255,255,255,0)) right/40px 100% no-repeat,
                radial-gradient(farthest-side at 0 50%, rgba(0,38,119,.28), rgba(0,38,119,0)) left/18px 100% no-repeat,
                radial-gradient(farthest-side at 100% 50%, rgba(0,38,119,.28), rgba(0,38,119,0)) right/18px 100% no-repeat;
            background-attachment: local, local, scroll, scroll;
        }
        .og-table-scroll:focus-visible { outline: 2px solid var(--uhc-blue); outline-offset: -2px; }
        .og-table { width: 100%; border-collapse: separate; border-spacing: 0; font-size: 12px; }
        .og-table th {
            text-align: left; padding: 6px 10px; border-bottom: 2px solid var(--border);
            font-size: 10px; text-transform: uppercase; letter-spacing: 0.4px; color: var(--text-muted);
            white-space: nowrap;
            position: sticky; top: 0; z-index: 2; background: var(--bg-tertiary);
        }
        .og-table td { padding: 6px 10px; border-bottom: 1px solid var(--border); white-space: nowrap; }
        .og-table td.og-rule { white-space: normal; min-width: 240px; max-width: 420px; }
        .og-table td.og-grain { white-space: normal; min-width: 200px; font-size: 11px; }
        /* Downstream filter bar: reuses the card-filter bar look; the row
           filter is display-only (see applyDownstreamFilter). */
        .og-filter-bar { margin-top: 6px; }
        .og-filter-count {
            font-size: 11px; font-weight: 600; color: var(--text-primary);
            white-space: nowrap; margin-left: auto;
        }
        .og-filter-clear {
            padding: 6px 12px; font-size: 12px; font-weight: 600; cursor: pointer;
            border: 1px solid var(--uhc-blue); border-radius: 6px;
            background: var(--bg-primary); color: var(--uhc-blue);
            font-family: 'Segoe UI', sans-serif; white-space: nowrap;
        }
        .og-filter-clear:hover { background: var(--uhc-blue); color: #FFFFFF; }
        .og-filter-clear:focus-visible { outline: 2px solid var(--uhc-blue); outline-offset: 2px; }
        @media print {
            /* Filtering is display-only; paper must carry every row. */
            .og-table tr { display: table-row !important; }
            .og-table-scroll { max-height: none; overflow: visible; border: none; }
            .og-table th { position: static; }
            .og-filter-bar, .pulse-scroll-hint { display: none !important; }
            .pulse-card.expanded .pulse-nested { overflow: visible; }
        }
        .og-table td.num { font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; text-align: right; }
        .og-conf { padding: 2px 8px; border-radius: 10px; font-size: 10px; font-weight: 700; }
        .og-conf.high { background: #DAF5EF; color: #0E7A6E; }
        .og-conf.medium { background: #FCE9D6; color: #9A5A00; }
        .og-conf.low { background: #FCE4E4; color: #B23A2E; }
        .og-verdict { padding: 2px 8px; border-radius: 10px; font-size: 10px; font-weight: 700; white-space: nowrap; cursor: help; }
        .og-verdict.ontrack { background: #DAF5EF; color: #0E7A6E; }
        .og-verdict.tight { background: #FCE9D6; color: #9A5A00; }
        .og-verdict.atrisk { background: #F7D7D2; color: #7A1F0E; }
        .og-verdict.cannot { background: var(--bg-tertiary); color: var(--text-muted); }

        /* ---- Wave 2: Coding Type drilldown (level 3, inside the nested
           table). The pattern is deliberately the SAME in-table parent/child
           expander already used by the QA Production daily table
           (`qa-rollup-row` / `qa-bucket-row`) rather than a new one. Children
           reuse the parent's column slots; no colspan anywhere, so the
           17-column Key Accounts variant works by prepending one blank cell.
        */
        .pulse-ct-toggle {
            display: inline-block; width: 12px; text-align: center;
            font-weight: 700; color: var(--text-muted);
            font-family: monospace; cursor: pointer; margin-right: 4px;
        }
        .pulse-nested-table tbody tr.pulse-ct-parent { cursor: pointer; }
        .pulse-nested-table tbody tr.pulse-ct-head,
        .pulse-nested-table tbody tr.pulse-ct-row { display: none; }
        .pulse-nested-table tbody tr.pulse-ct-head.expanded,
        .pulse-nested-table tbody tr.pulse-ct-row.expanded { display: table-row; }
        .pulse-nested-table tbody tr.pulse-ct-head td {
            font-size: 9px; text-transform: uppercase; letter-spacing: 0.3px;
            color: var(--text-muted); font-weight: 700; background: #FAFBFC;
            border-bottom: 1px solid var(--border); padding-top: 6px;
        }
        .pulse-nested-table tbody tr.pulse-ct-row td {
            background: #FFFFFF; color: var(--text-body);
        }
        .pulse-ct-name { padding-left: 26px; font-weight: 600; }
        /* Inline chip for a window whose whole volume is ONE coding type —
           no expander, because a one-child drilldown reveals nothing. */
        .pulse-ct-chip {
            display: inline-block; padding: 1px 6px; margin-left: 6px;
            border-radius: 9px; font-size: 9px; font-weight: 700;
            background: var(--bg-tertiary); color: var(--text-muted);
            white-space: nowrap;
        }
        .pulse-wf-chip {
            display: inline-block; padding: 1px 6px; margin-left: 4px;
            border-radius: 9px; font-size: 9px; font-weight: 700;
            background: #EDE4FB; color: #5B21B6; white-space: nowrap;
        }
        /* OUTLINE, never a filled pill — the shape difference is what keeps
           a mix verdict from reading as a pace badge, and it needs no new
           filled palette (gate 11.C keeps those disjoint). */
        .pulse-mix-chip {
            display: inline-block; padding: 1px 7px; border-radius: 10px;
            font-size: 9px; font-weight: 700; white-space: nowrap;
            background: transparent; border: 1px solid currentColor;
        }
        /* The parent's acknowledgement of a child condition. Rendered BESIDE
           the pace badge, never instead of it: a parent's pace status is
           never replaced by its worst child. */
        .pulse-parent-mix {
            display: inline-block; margin-left: 4px; padding: 1px 6px;
            border-radius: 10px; font-size: 9px; font-weight: 700;
            background: transparent; border: 1px dashed currentColor;
            white-space: nowrap; cursor: help;
        }
        .pulse-ct-caveat { cursor: help; color: var(--text-muted); }
        .pulse-ct-unmeasured { color: var(--text-muted); font-style: italic; }
"""

PULSE_TAB_BUTTON = (
    '<button class="tab-btn" onclick="showTab(\'client-pulse\')"'
    ' data-tab="client-pulse">Client Pulse</button>'
)
KEY_ACCOUNTS_TAB_BUTTON = (
    '<button class="tab-btn" onclick="showTab(\'key-accounts\')"'
    ' data-tab="key-accounts">Key Accounts</button>'
)

PULSE_EXPAND_JS = """
function pulseToggleCard(cardId) {
    var card = document.getElementById(cardId);
    if (!card) return;
    var expanded = card.classList.toggle('expanded');
    // keep assistive tech in sync with the visual expand state
    var toggle = card.querySelector('.pulse-toggle');
    if (toggle) toggle.setAttribute('aria-expanded', expanded ? 'true' : 'false');
    if (expanded) pulseUpdateScrollHint(card.querySelector('.pulse-nested'));
}
// U-1/U-2: the "more columns" cue is shown only when the expansion really
// overflows its card. Presentation only — reads layout, writes a class.
function pulseUpdateScrollHint(region) {
    if (!region) return;
    var hint = region.parentNode ? region.parentNode.querySelector('.pulse-scroll-hint') : null;
    if (!hint) return;
    var overflows = region.scrollWidth > region.clientWidth + 1;
    if (overflows) hint.classList.add('visible'); else hint.classList.remove('visible');
}
function pulseUpdateAllScrollHints() {
    var regions = document.querySelectorAll('.pulse-card.expanded .pulse-nested');
    for (var i = 0; i < regions.length; i++) pulseUpdateScrollHint(regions[i]);
}
window.addEventListener('resize', pulseUpdateAllScrollHints);
// Wave 2: Coding Type drilldown. Same shape as qaToggleDay — the rows are
// already in the DOM and are shown/hidden by class, so no state is
// reconstructed and nothing is fetched.
function pulseToggleCodingTypes(rowKey, event) {
    if (event) { event.stopPropagation(); }
    var rows = document.querySelectorAll('[data-ct-parent="' + rowKey + '"]');
    var expanded = false;
    rows.forEach(function (r) {
        if (r.classList.contains('expanded')) { expanded = true; }
    });
    rows.forEach(function (r) {
        if (expanded) { r.classList.remove('expanded'); }
        else { r.classList.add('expanded'); }
    });
    var toggle = document.querySelector('#pulse-ct-toggle-' + rowKey);
    if (toggle) { toggle.textContent = expanded ? '+' : '−'; }
    var parentRow = document.querySelector('#pulse-ct-parent-' + rowKey);
    if (parentRow) {
        parentRow.setAttribute('aria-expanded', expanded ? 'false' : 'true');
    }
}
// Keyboard parity for the click-only expanders: Enter/Space on a focused
// .pulse-toggle behaves like a click.
document.addEventListener('keydown', function (e) {
    if ((e.key === 'Enter' || e.key === ' ') &&
            e.target && e.target.classList &&
            (e.target.classList.contains('pulse-toggle') ||
             e.target.classList.contains('pulse-ct-parent'))) {
        e.preventDefault();
        e.target.click();
    }
});
"""

# Phase 5.5 P1 — per-tab client filter. Substring match (case-insensitive)
# on data-filter-key="<lc StandardizedClient>|<lc Group>" attribute. Empty
# input restores default state: curated cards visible (Pulse) / all cards
# visible (KA). Non-curated Pulse cards carry pulse-card-noncurated class
# and start hidden via inline style; the filter clears that style when a
# matching substring is typed and restores it on empty input. The filter
# input is per-tab — `scope` is 'pulse' or 'ka' and limits iteration to
# cards within that tab via the `data-scope` attribute.
PULSE_FILTER_JS = """
function pulseLookupMappedMatches(query) {
    // Phase 6 (c): branch the empty-state hint on whether the query matches
    // any client in the data-mapped-clients blob. Returns canonical names
    // (preserving capitalization from Client_Mapping.csv) — see Refinement 2
    // in the locked design.
    var raw = document.body.getAttribute('data-mapped-clients') || '';
    if (!raw) return [];
    var blob;
    try { blob = JSON.parse(raw); } catch (e) { return []; }
    var q = (query || '').toLowerCase();
    if (!q) return [];
    var matches = [];
    for (var key in blob) {
        if (Object.prototype.hasOwnProperty.call(blob, key) && key.indexOf(q) !== -1) {
            matches.push(blob[key]);
        }
    }
    matches.sort();
    return matches;
}

function pulseFormatMappedHint(query, matches) {
    // Refinement 3 — multi-match enumeration with N=1 collapse + 5-cap
    // truncation. Refinement 4 — neutral activation copy: "is mapped but
    // has no active commitment in this period" — never promises future
    // activation (BCBS-MI is mapped + off-season today).
    if (matches.length === 0) return '';
    if (matches.length === 1) {
        return "'" + matches[0] + "' is mapped but has no active commitment in this period";
    }
    var capped = matches.slice(0, 5);
    var listed = capped.join(', ');
    var more = matches.length > 5 ? ', and ' + (matches.length - 5) + ' more' : '';
    return matches.length + " mapped clients match '" + query +
           "' but none have active commitments yet: " + listed + more;
}

function pulseFmt(v) {
    // Phase 8: card-level totals re-render when the Source dropdown swaps.
    // Match server-side `tracker.fmt` integer-with-thousands-separator
    // formatting so the JS-rendered values look identical to the default
    // server-rendered cells.
    if (v === null || v === undefined || isNaN(v)) return '0';
    return Math.round(v).toLocaleString('en-US');
}

function pulseRecomputeCardTotals(card, source) {
    // Phase 8 Decision 7: swap the card-level Commitment / MTD / Completed /
    // Pace % cells against `data-source-totals` JSON. `source` is 'all'
    // for the default state or one of the canonical Sources for a filtered
    // state. Time % / Days Left stay at portfolio scope (Decision SD-5);
    // status badge stays at portfolio (Decision SD-6).
    var raw = card.getAttribute('data-source-totals') || '';
    if (!raw) return;
    var totals;
    try { totals = JSON.parse(raw); } catch (e) { return; }
    var entry = totals[source] || totals['all'];
    if (!entry) return;
    var commitCell = card.querySelector('[data-cell="commitment"]');
    var mtdCell = card.querySelector('[data-cell="mtd"]');
    var compCell = card.querySelector('[data-cell="completed"]');
    var paceCell = card.querySelector('[data-cell="pacePct"]');
    if (commitCell) commitCell.textContent = pulseFmt(entry.commitment);
    if (mtdCell) mtdCell.textContent = pulseFmt(entry.mtd);
    if (compCell) compCell.textContent = pulseFmt(entry.completed);
    if (paceCell) paceCell.textContent = ((entry.pacePct || 0) * 100).toFixed(1) + '%';
}

function pulseToggleExpansionRows(card, source) {
    // Phase 8: expansion rows carry data-source so when the Source filter
    // is active, only matching rows are visible. Default state ('all')
    // shows every row.
    var rows = card.querySelectorAll('tbody tr[data-source]');
    for (var i = 0; i < rows.length; i++) {
        var rowSrc = rows[i].getAttribute('data-source') || '';
        if (source === 'all' || rowSrc === source) {
            rows[i].style.display = '';
        } else {
            rows[i].style.display = 'none';
        }
    }
}

function pulseSourceMatchesCard(card, source) {
    // Card has rows for `source` when the data-sources CSV contains it
    // (or when source === 'all'). Used to hide cards that have no
    // expansion rows for the selected Source.
    if (source === 'all') return true;
    var srcs = (card.getAttribute('data-sources') || '').split(',');
    for (var i = 0; i < srcs.length; i++) {
        if (srcs[i] === source) return true;
    }
    return false;
}

function applyPulseFilters(scope) {
    // Phase 8 Decision SD-3: text filter ∧ Source dropdown — both must
    // match for a card to render. Single iteration over cards; each card
    // visibility = textMatches AND sourceMatches; row-level Source filter
    // applied to expansions; card-level totals swapped via
    // `pulseRecomputeCardTotals`.
    var textEl = document.getElementById('pulse-filter-text-' + scope);
    var srcEl = document.getElementById('pulse-source-' + scope);
    var q = textEl ? (textEl.value || '').trim().toLowerCase() : '';
    var sel = srcEl ? (srcEl.value || 'All sources') : 'All sources';
    // Map the dropdown UI label → canonical key in data-source-totals.
    // 'All sources' → 'all'; 'MRM'/'Episource'/'Gamma' → themselves.
    var srcKey = (sel === 'All sources') ? 'all' : sel;

    var cards = document.querySelectorAll('.pulse-card[data-scope="' + scope + '"]');
    var visibleCount = 0;
    for (var i = 0; i < cards.length; i++) {
        var card = cards[i];
        var key = (card.getAttribute('data-filter-key') || '').toLowerCase();
        var isNonCurated = card.classList.contains('pulse-card-noncurated');
        var textMatches;
        if (q === '') {
            // Default state for text filter:
            //   - curated cards visible
            //   - non-curated Pulse cards hidden (display: none)
            //   - KA Group cards always curated → all visible
            textMatches = !isNonCurated;
        } else {
            textMatches = key.indexOf(q) !== -1;
        }
        var sourceMatches = pulseSourceMatchesCard(card, srcKey);
        if (textMatches && sourceMatches) {
            card.style.display = '';
            pulseRecomputeCardTotals(card, srcKey);
            pulseToggleExpansionRows(card, srcKey);
            visibleCount += 1;
        } else {
            card.style.display = 'none';
        }
    }
    // Empty-state hint: when query non-empty (or non-default source) AND
    // no cards visible, branch on the data-mapped-clients blob (Phase 6 c)
    // so a manager searching a real-but-no-commitment client (e.g.
    // Wellvana, BCBS-MI off-season) sees the informative hint.
    var emptyEl = document.getElementById('pulse-filter-empty-' + scope);
    if (emptyEl) {
        var hasFilter = (q !== '') || (srcKey !== 'all');
        if (hasFilter && visibleCount === 0) {
            emptyEl.style.display = '';
            var mapped = (q !== '') ? pulseLookupMappedMatches(q) : [];
            if (mapped.length > 0) {
                emptyEl.classList.add('pulse-empty-filter-mapped');
                emptyEl.textContent = pulseFormatMappedHint(textEl ? textEl.value : '', mapped);
            } else {
                emptyEl.classList.remove('pulse-empty-filter-mapped');
                if (q !== '' && srcKey !== 'all') {
                    emptyEl.textContent = 'No clients match "' + textEl.value +
                        '" with Source "' + sel + '"';
                } else if (q !== '') {
                    emptyEl.textContent = 'No clients match "' + textEl.value + '"';
                } else {
                    emptyEl.textContent = 'No clients have rows for Source "' + sel + '"';
                }
            }
        } else {
            emptyEl.style.display = 'none';
            emptyEl.classList.remove('pulse-empty-filter-mapped');
        }
    }
}

function pulseFilterCards(inputEl, scope) {
    // Phase 5.5 entry point preserved as a thin shim → applyPulseFilters.
    // Old call sites still work; new code in `_filter_bar_html` calls
    // `applyPulseFilters` directly.
    applyPulseFilters(scope);
}

// U-3 (Checkpoint C, R2): client-side filter over the Downstream Demand
// derivation rows. DISPLAY-ONLY by contract: it toggles `style.display` on
// rows carrying data-filter-key / data-stream / data-source and updates a
// visible "Showing n of N" count whose N is the payload row count baked
// into data-total. It never removes rows, never rewrites cell content and
// never recomputes a number; print re-shows every row via CSS.
function applyDownstreamFilter() {
    var textEl = document.getElementById('og-filter-text');
    var streamEl = document.getElementById('og-filter-stream');
    var sourceEl = document.getElementById('og-filter-source');
    var countEl = document.getElementById('og-filter-count');
    var q = textEl ? (textEl.value || '').trim().toLowerCase() : '';
    var stream = streamEl ? (streamEl.value || '') : '';
    var source = sourceEl ? (sourceEl.value || '') : '';
    var rows = document.querySelectorAll('#og-downstream-table tbody tr[data-filter-key]');
    var shown = 0;
    for (var i = 0; i < rows.length; i++) {
        var row = rows[i];
        var key = (row.getAttribute('data-filter-key') || '').toLowerCase();
        var textOk = (q === '') || key.indexOf(q) !== -1;
        var streamOk = (stream === '') || row.getAttribute('data-stream') === stream;
        var sourceOk = (source === '') || row.getAttribute('data-source') === source;
        if (textOk && streamOk && sourceOk) {
            row.style.display = '';
            shown += 1;
        } else {
            row.style.display = 'none';
        }
    }
    if (countEl) {
        var total = countEl.getAttribute('data-total') || String(rows.length);
        countEl.textContent = 'Showing ' + shown + ' of ' + total + ' rows';
    }
}
function ogClearDownstreamFilter() {
    var textEl = document.getElementById('og-filter-text');
    var streamEl = document.getElementById('og-filter-stream');
    var sourceEl = document.getElementById('og-filter-source');
    if (textEl) textEl.value = '';
    if (streamEl) streamEl.value = '';
    if (sourceEl) sourceEl.value = '';
    applyDownstreamFilter();
    if (textEl) textEl.focus();
}
"""


def _filter_bar_html(scope: str, hint: str) -> str:
    """Phase 5.5 P1 — filter input rendered above each card grid.

    Phase 8 extension: adds a `<select>` dropdown for the Source filter
    (per-tab, independent — `scope` keeps Pulse + KA filters scoped to
    their own cards). The text filter and Source dropdown AND together
    via `applyPulseFilters(scope)` (Decision SD-3); when both are active,
    a manager filtering 'aetna' + 'MRM' sees the Aetna card with only
    its MRM expansion rows + recomputed MRM-only card-level totals.
    """
    options_html = "".join(
        f'<option value="{opt}">{opt}</option>'
        for opt in SOURCE_FILTER_OPTIONS
    )
    return (
        f'<div class="pulse-filter-bar">'
        f'<span class="pulse-filter-label">Filter</span>'
        f'<input type="text" class="pulse-filter-input" '
        f'id="pulse-filter-text-{scope}" '
        f'placeholder="Type a client or group name…" '
        f'oninput="applyPulseFilters(\'{scope}\')" '
        f'aria-label="Filter {scope} clients">'
        f'<span class="pulse-source-label">Source</span>'
        f'<select class="pulse-source-select" '
        f'id="pulse-source-{scope}" '
        f'onchange="applyPulseFilters(\'{scope}\')" '
        f'aria-label="Filter {scope} by source">'
        f'{options_html}'
        f'</select>'
        f'<span class="pulse-filter-hint">{hint}</span>'
        f'</div>'
        f'<div id="pulse-filter-empty-{scope}" '
        f'class="pulse-empty-filter" style="display:none;"></div>'
    )


def _kpi_chip(label: str, value, color_class: str) -> str:
    """One of the 5 cards in the top pulse strip."""
    return f'''
    <div class="kpi-card {color_class}">
        <div class="kpi-step">Pulse</div>
        <div class="kpi-label">{label}</div>
        <div class="kpi-value">{value}</div>
    </div>'''


def _capacity_card(label: str, value: str, color_class: str, sub: str) -> str:
    """A wider capacity card (To Code / Est. Days-to-Clear) with a sub-line."""
    return f'''
    <div class="kpi-card {color_class}">
        <div class="kpi-step">Pulse · capacity</div>
        <div class="kpi-label">{_html.escape(label)}</div>
        <div class="kpi-value">{_html.escape(value)}</div>
        <div class="kpi-pct" style="font-weight:400;">{_html.escape(sub)}</div>
    </div>'''


def _render_pulse_capacity_strip(cap: dict) -> str:
    """Leadership capacity strip atop Client Pulse: how much committed volume is
    left to code, and roughly how long to clear it at the current run-rate. Plus
    the O-A prior-season-tail attribution note. Visibility/alarm only — no
    ownership, dates, or staffing."""
    if not cap:
        return ""
    to_code = cap.get("toCode") or 0.0
    rate = cap.get("dailyRate") or 0.0
    est = cap.get("estDaysToClear")
    over = cap.get("overDelivery") or 0.0

    to_code_sub = (f"committed volume − completed, all "
                   f"{cap.get('sumCommitment', 0):,.0f} committed "
                   f"charts across commitment-bearing clients")
    over_note = (f" · {over:,.0f} over-delivery excluded" if over > 0 else "")
    est_val = f"{est:,.0f} bus. days" if est is not None else "—"
    est_sub = (f"To Code ÷ {rate:,.0f} charts/bus. day "
               f"(trailing {cap.get('rateWindowBdays', 0)} business days)"
               if rate > 0 else "current run-rate unavailable")

    tail = cap.get("priorSeasonTail") or 0.0
    curr = cap.get("currentUncommitted") or 0.0
    yr = cap.get("activeYear")
    tail_note = ""
    if tail > 0 or curr > 0:
        tail_note = (
            f'<div class="pulse-tail-note">'
            f'<strong>Prior-season tail:</strong> {tail:,.0f} charts of actuals are '
            f'prior-project-year (&lt;{yr}) carryover not tied to a CY{yr} commitment row — '
            f'shown for visibility, <strong>not counted as committed delivery</strong> '
            f'(audit: <code>filtered_actuals.csv</code>).'
            + (f' Current-year uncommitted: {curr:,.0f} charts.' if curr > 0 else '')
            + '</div>'
        )
    return f'''
    <div class="pulse-capacity-strip">
        {_capacity_card("To Code", f"{to_code:,.0f}", "blue", to_code_sub + over_note)}
        {_capacity_card("Est. Days to Clear", est_val, "blue", est_sub)}
    </div>
    {tail_note}'''


def _render_pulse_strip(kpis: dict) -> str:
    at_color    = "red" if kpis["atRisk"] > 0 else "blue"
    behind_color = "red" if kpis["behind"] > 0 else "blue"
    mon_color   = "orange" if kpis["monitor"] > 0 else "blue"
    upstream_color = "red" if kpis["upstreamBlocked"] > 0 else "blue"
    return f'''
    <div class="pulse-strip">
        {_kpi_chip("Total Clients", kpis["totalClients"], "blue")}
        {_kpi_chip("At Risk", kpis["atRisk"], at_color)}
        {_kpi_chip("Behind", kpis["behind"], behind_color)}
        {_kpi_chip("Monitor", kpis["monitor"], mon_color)}
        {_kpi_chip("Upstream-Blocked", kpis["upstreamBlocked"], upstream_color)}
    </div>'''


def _badge(label: str, color: str, css_class: str = "") -> str:
    cls = f"pulse-badge {css_class}".strip()
    return f'<span class="{cls}" style="background:{color};">{label}</span>'


def _source_chip_html(sources: list[str]) -> str:
    """Phase 8 Decision 5: Source chip rendered on card header.

    Single-source card → one colored chip with the canonical Source name
    (e.g., 'MRM'/'Episource'/'Gamma' colored per `SOURCE_COLOR`).
    Multi-source card → one neutral 'MULTI' chip in `SOURCE_MULTI_COLOR`.
    Empty sources list → no chip (defensive — should not happen on real
    data because every card has at least one commitment row with a Source).
    """
    if not sources:
        return ""
    if len(sources) == 1:
        src = sources[0]
        color = SOURCE_COLOR.get(src, SOURCE_MULTI_COLOR)
        return _badge(src, color, "src-chip")
    return _badge(SOURCE_MULTI_LABEL, SOURCE_MULTI_COLOR, "src-chip src-chip-multi")


def _spark_html(seven: list[dict], pace_threshold: float) -> str:
    """Bars colored green when day's volume ≥ pace_threshold, orange when below.
    `pace_threshold` = card-level dailyRequired so the bar shows daily pace
    relative to required. Empty/zero days render as 1px placeholder."""
    if not seven:
        return ""
    max_v = max((d["volume"] for d in seven), default=1) or 1
    bars_html = ""
    for d in seven:
        v = d["volume"] or 0
        h = max(2, int(round(v / max_v * 24)))
        color = "#15A796" if v >= pace_threshold and v > 0 else "#E4780C"
        if v == 0:
            color = "#D9F6FA"
        bars_html += (
            f'<div class="pulse-spark-bar" '
            f'title="{d["date"]}: {v:,}" '
            f'style="height:{h}px;background:{color};"></div>'
        )
    return f'<div class="pulse-spark">{bars_html}</div>'


def _baseline_class(pct) -> str:
    if pct is None:
        return ""
    if pct >= 0:
        return "pulse-baseline-green"
    if pct >= -0.05:
        return "pulse-baseline-orange"
    return "pulse-baseline-red"


def _display_start_date(value) -> str:
    parsed = _parse_iso(value)
    return f"{parsed.strftime('%b')} {parsed.day}, {parsed.year}" if parsed else "—"


def _start_provenance_html(record: dict, include_deadline: bool = False) -> str:
    """Compact evidence-aware start label with an audit tooltip."""
    source = record.get("startDateSource") or START_SOURCE_UNAVAILABLE
    planned = record.get("plannedStartDate")
    actual = record.get("actualStartDate")
    if source == START_SOURCE_ACTUAL and actual:
        label = f"Started: {_display_start_date(actual)}"
        title = ("Based on earliest recorded production in "
                 "Daily_Onshore_2026.csv.")
        if planned:
            title += f" Planned start: {_display_start_date(planned)}."
    elif source == START_SOURCE_COMMITMENT and planned:
        label = f"Planned start: {_display_start_date(planned)}"
        title = ("No qualifying production has been recorded. Date sourced "
                 "from Onshore Commitment v2.")
    else:
        label = "—"
        title = ("No qualifying production or usable planned start date is "
                 "available.")
    deadline_html = ""
    if include_deadline and record.get("completionDeadline"):
        deadline_html = (
            f'<span class="pulse-start-deadline">Deadline '
            f'{_display_start_date(record["completionDeadline"])}</span>')
    return (
        f'<span class="pulse-start-primary" data-start-source="{source}" '
        f'data-project-start-status="{record.get("projectStartStatus", PROJECT_START_NOT_STARTED)}" '
        f'title="{_html.escape(title, quote=True)}">{label}</span>'
        f'{deadline_html}'
    )


def _fmt_share(value) -> str:
    """A share renders as a percentage or as an explicit unmeasured state —
    never as 0% standing in for "we did not measure it"."""
    if value is None:
        return '<span class="pulse-ct-unmeasured">n/m</span>'
    return f"{value*100:.1f}%"


def _render_coding_type_children(
    r: dict, with_client_col: bool, row_key: str,
) -> str:
    """The level-3 Coding Type rows for one parent window.

    Children reuse the parent's column slots and blank what does not apply,
    so the table keeps its 16 (Pulse) / 17 (Key Accounts) columns and no
    `colspan` is introduced. A dedicated child HEADER row is emitted with
    them: several slots carry a different quantity under a child than under
    a parent, and the one that matters most — the verdict column — must read
    `Mix vs plan`, never `Status`.

    There is deliberately NO pace verdict on a child. Pace at type grain
    would be a second pace answer for the same window.
    """
    children = r.get("codingTypeChildren") or []
    # A single child normally repeats its parent, so the expansion is
    # suppressed. After §D that is no longer always true: the program-level
    # numerator is elected to ONE window, so a sibling window's sole child can
    # own a type-grain queue that its own parent row does not display. Elevance
    # PY2026 HCR is exactly that — 323 HCR/FTC units with a real 3.4 DOH, on a
    # row whose parent shows 0 because the program numerator went to the CR
    # window. Suppressing the expansion there deleted the only place those
    # units appear anywhere in the document.
    _solo_carries_hidden_queue = (
        len(children) == 1
        and (children[0].get("typeOpenInventory") or 0) > 0
        and not (r.get("openInventory") or 0) > 0)
    if len(children) < 2 and not _solo_carries_hidden_queue:
        return ""
    lead = "<td></td>" if with_client_col else ""

    head = (
        f'<tr class="pulse-ct-head" data-ct-parent="{row_key}">'
        f'{lead}<td></td><td class="pulse-ct-name">Coding Type</td>'
        f'<td></td><td></td><td></td>'
        f'<td>Committed</td><td>Attributed</td><td>Remaining</td>'
        f'<td>Plan mix</td><td>Actual mix</td><td>Mix vs plan</td>'
        f'<td>CPH</td><td>CPH goal</td>'
        f'<td>Inventory</td><td>Observed DOH</td><td>At-goal DOH</td></tr>'
    )

    body = ""
    for child in children:
        ct = _html.escape(str(child.get("codingType") or "—"))
        wf = child.get("workFunction") or ""
        wf_chip = (f'<span class="pulse-wf-chip">{_html.escape(wf)}</span>'
                   if wf and wf != coding_type_map.WORK_FUNCTION_CODING else "")
        caveats = child.get("mixCaveats") or []
        caveat_marker = ""
        if caveats:
            tip = _html.escape(" · ".join(caveats), quote=True)
            caveat_marker = f' <span class="pulse-ct-caveat" title="{tip}">ⓘ</span>'

        mix = child.get("mixState") or MIX_UNMEASURED
        mix_chip = (f'<span class="pulse-mix-chip" '
                    f'style="color:{MIX_COLOR.get(mix, MIX_COLOR[MIX_UNMEASURED])};">'
                    f'{mix}</span>')

        # A CPH goal reached by a fallback that drops Coding Type is shown
        # with its provenance and underwrites no type-level verdict.
        goal_cell = tracker.fmt_cph_goal(
            child.get("cphGoal"), child.get("matchLevel"), child.get("matchDist"))
        cph_actual = child.get("cphActual")
        cph_cell = f"{cph_actual:.2f}" if cph_actual is not None else "—"

        inv_units = child.get("typeOpenInventory")
        basis = child.get("typeInventoryBasis") or ""
        if inv_units is None and basis == TYPE_INV_BASIS_ELSEWHERE:
            # D5: the queue is real and is displayed ONCE, on the most-active
            # window for this Segment × Program × Coding Type. Never 0, never
            # blank, and never the number repeated.
            _owner = _html.escape(str(child.get("typeInventoryOwnerWindow")
                                      or ""), quote=True)
            tip = _html.escape(
                f"{TYPE_INVENTORY_ELSEWHERE_TOOLTIP} Shown on: {_owner}."
                if _owner else TYPE_INVENTORY_ELSEWHERE_TOOLTIP, quote=True)
            inv_cell = (f'<td class="pulse-inv-shared"><span '
                        f'class="pulse-ct-unmeasured" title="{tip}">'
                        f'counted elsewhere</span></td>')
            doh_cell = (f'<td class="pulse-inv-shared" title="{tip}">'
                        f'<span class="pulse-ct-unmeasured">—</span></td>')
        elif inv_units is None:
            tip = _html.escape(
                "Open inventory is not measured at Coding Type grain for this "
                "source" if basis == TYPE_INV_BASIS_NO_FEED else
                "No open inventory recorded for this Coding Type",
                quote=True)
            inv_cell = (f'<td><span class="pulse-ct-unmeasured" '
                        f'title="{tip}">not measured</span></td>')
            doh_cell = '<td><span class="pulse-ct-unmeasured">—</span></td>'
        else:
            _doh = child.get("typeDoh")
            _doh_txt = (f'{_doh:.1f}' if _doh is not None
                        else '<span class="pulse-ct-unmeasured">—</span>')
            if child.get("typeInventoryShared"):
                # Same marker convention as the parent grain (D-42): the `°`
                # says "this quantity is shared, and it is shown here once".
                _tip = _html.escape(SHARED_TYPE_INVENTORY_TOOLTIP, quote=True)
                inv_cell = (f'<td class="pulse-inv-shared" title="{_tip}">'
                            f'{tracker.fmt(inv_units)}°</td>')
                doh_cell = (f'<td class="pulse-inv-shared" title="{_tip}">'
                            f'{_doh_txt}°</td>')
            else:
                inv_cell = f'<td>{tracker.fmt(inv_units)}</td>'
                doh_cell = f'<td>{_doh_txt}</td>'

        # AT-GOAL DOH — the same queue re-timed at the approved rate, with
        # recent productive hours held constant. It is a SEPARATE claim from
        # observed DOH and gets its own cell and its own refusal: an absent
        # goal and absent recent hours are different reasons, and a reader who
        # cannot tell them apart cannot tell whether the fix is a rate or a
        # roster.
        _gdoh = child.get("typeGoalRateDoh")
        if _gdoh is not None:
            _gtip = _html.escape(str(child.get("typeGoalRateDohBasis") or ""),
                                 quote=True)
            goal_doh_cell = f'<td title="{_gtip}">{_gdoh:.1f}</td>'
        else:
            # The VISIBLE text carries the distinction, not the tooltip.
            # `cannot evaluate` and `unsupported` are both refusals and read
            # as the same non-answer; what separates them — no recent hours to
            # hold constant, versus no approved rate to hold them at — lived
            # only in `title`. There is no hover on touch, and these sit in
            # columns 15-16 behind ~1,060px of horizontal scroll, so on mobile
            # the two states were indistinguishable. Naming the cause in the
            # cell costs no width and needs no interaction: the reader can
            # tell whether the fix is a roster or a rate.
            _gbasis = str(child.get("typeGoalRateDohBasis") or "")
            if _gbasis == DOH_CANNOT_EVALUATE_NO_HOURS:
                _gtxt, _gtip = "no recent hours", DOH_CANNOT_EVALUATE_NO_HOURS
            elif _gbasis:
                _gtxt, _gtip = "no approved goal", _gbasis
            else:
                _gtxt, _gtip = "—", ""
            goal_doh_cell = (
                f'<td><span class="pulse-ct-unmeasured"'
                f'{f" title=\"{_html.escape(_gtip, quote=True)}\"" if _gtip else ""}>'
                f'{_gtxt}</span></td>')

        body += (
            f'<tr class="pulse-ct-row" data-ct-parent="{row_key}" '
            f'data-coding-type="{_html.escape(str(child.get("codingType") or ""), quote=True)}" '
            f'data-source="{_html.escape(str(r.get("source") or ""), quote=True)}">'
            f'{lead}<td></td>'
            f'<td class="pulse-ct-name">{ct}{wf_chip}{caveat_marker}</td>'
            f'<td></td><td></td><td></td>'
            f'<td>{tracker.fmt(child.get("typeCommittedOnshore") or 0)}</td>'
            f'<td>{tracker.fmt(child.get("typeAttributedCharts") or 0)}</td>'
            f'<td>{tracker.fmt(child.get("typeRemainingCharts") or 0)}</td>'
            f'<td>{_fmt_share(child.get("plannedMixShare"))}</td>'
            f'<td>{_fmt_share(child.get("actualMixShare"))}</td>'
            f'<td>{mix_chip}</td>'
            f'<td>{cph_cell}</td>'
            f'<td>{goal_cell}</td>'
            f'{inv_cell}{doh_cell}{goal_doh_cell}</tr>'
        )
    return head + body


def _render_nested_row(
    r: dict,
    with_client_col: bool = False,
    season_age_pct: float | None = None,
    row_key: str = "",
) -> str:
    """One nested Segment × Program_Bucket row inside a card.

    Phase 5.5 P3: when `with_client_col=True`, prepend a Client column
    populated from `r["clientStandardizedClient"]` (the sub-client name
    for a Group-grain expansion). The Phase 4 12-column nested table on
    Pulse + StandardizedClient cards is unchanged.

    Phase 6 (b): when `season_age_pct < EARLY_SEASON_AGE_THRESHOLD`, the
    per-row Status badge gets the `· early-season ±10%` suffix appended
    (skipped for Awaiting Actuals)."""
    pace_class = "green" if r["paceDiff"] >= -0.03 else "orange" if r["paceDiff"] >= -0.10 else "red"
    var_pct = r["cphVarPct"]
    # Goal-integrity contract: at partial coverage the Var% compares
    # full-exposure actual CPH vs a resolved-exposure goal blend — the
    # cell must carry that qualification; at zero coverage the goal is
    # None and the cell renders a neutral em-dash (no RAG color).
    _cov = r.get("goalCoverage")
    _resolved_pct = _cov.get("resolvedPct") if _cov else None
    var_title = ""
    if var_pct is None:
        var_str = "—"; var_color = ""
        if _cov is not None and _cov.get("hasUnresolved"):
            var_title = (' title="Goal unavailable — no CPH goal resolves '
                         'for this exposure (excluded from goal comparison)"')
    else:
        sign = "+" if var_pct >= 0 else ""
        var_str = f"{sign}{var_pct*100:.1f}%"
        var_color = tracker.var_pct_color(var_pct)
        if _resolved_pct is not None and _resolved_pct < 1.0:
            var_title = (f' title="Variance vs goal covering '
                         f'{_resolved_pct*100:.1f}% of productive minutes; '
                         f'{(1-_resolved_pct)*100:.1f}% has no resolvable '
                         f'CPH goal"')
    # D-35 baseline-coverage disclosure. Baseline coverage is INDEPENDENT of
    # goal coverage: a FULL_DIRECT goal badge says nothing about whether a
    # 2025 baseline exists. Zero baseline coverage suppresses the comparison
    # outright; partial coverage shows it with a visible qualifier so a
    # "+730%" computed off 3% of the minutes can never read as a portfolio
    # fact.
    bi = r["baselineImprovementPct"]
    _bcov = r.get("baselineCoverage")
    _b_pct = _bcov.get("baselineCoveragePct") if _bcov else None
    bi_title = ""
    if _bcov is not None and _bcov.get("hasNoBaselineCoverage"):
        bi = None
        bi_str = "—"
        bi_title = (' title="No 2025 baseline for this exposure — '
                    'comparison unavailable"')
    elif bi is None:
        bi_str = "—"
    else:
        sign = "+" if bi >= 0 else ""
        bi_str = f"{sign}{bi*100:.1f}%"
        if _b_pct is not None and _b_pct < 1.0:
            bi_str += f' <span class="bl-cov">({_b_pct*100:.1f}%)</span>'
            bi_title = (f' title="Baseline covers {_b_pct*100:.1f}% of '
                        f'productive minutes; the remaining '
                        f'{(1-_b_pct)*100:.1f}% has no 2025 baseline and is '
                        f'excluded from this comparison"')
    bi_class = _baseline_class(bi)
    cph_goal_cell = tracker.fmt_cph_goal(r["cphGoal"], r["matchLevel"], r["matchDist"])

    inv_state = r["inventoryState"]
    inv_extra = "inv-excessive" if inv_state == INV_EXCESSIVE else ""

    doh_str = f"{r['doh']:.1f}" if r["doh"] is not None else "—"
    client_cell = (
        f'<td class="pulse-nested-client">{r.get("clientStandardizedClient", "")}</td>'
        if with_client_col else ""
    )
    status_label = r["status"] + early_season_suffix_for_status(r["status"], season_age_pct)

    # Part C: schedule-lifecycle Status chip + readable Season cell, inserted
    # between Segment × Program and Commitment. The lifecycle chip uses a
    # neutral grey/blue/green palette (SCHEDULE_STATUS_COLOR) — deliberately
    # NOT the pace STATUS_COLOR — so it never reads as a pace badge. An
    # undated/unparseable window renders a plain em-dash (no chip).
    sched = r.get("scheduleStatus", SCHEDULE_UNKNOWN)
    if sched and sched != SCHEDULE_UNKNOWN:
        sched_color = r.get("scheduleStatusColor") or SCHEDULE_STATUS_COLOR.get(
            sched, SCHEDULE_STATUS_COLOR[SCHEDULE_UNKNOWN])
        schedule_cell = (
            f'<td><span class="pulse-nested-sched" '
            f'style="background:{sched_color};">{sched}</span></td>'
        )
    else:
        schedule_cell = "<td>—</td>"
    season_cell = (
        f'<td class="pulse-nested-season">'
        f'{_start_provenance_html(r, include_deadline=True)}</td>')

    # Phase 8: SOURCE pill cell. Color matches `SOURCE_COLOR`; renders as
    # a small inline chip with the canonical Source name. The cell carries
    # `data-source` so the JS source filter can hide rows that don't
    # match the selected Source.
    src = r.get("source") or ""
    src_color = SOURCE_COLOR.get(src, SOURCE_MULTI_COLOR)
    source_pill = (
        f'<span class="pulse-nested-src" style="background:{src_color};">{src}</span>'
        if src else "—"
    )
    source_cell = f'<td class="pulse-nested-src-cell" data-source="{src}">{source_pill}</td>'

    # Phase 8 Decision 8, AMENDED by §D.3 (D-105.10): a Source-split
    # (seg, pb) renders inventory N/A ONLY where the payload genuinely could
    # not resolve it. `inventorySourceSplit` no longer means "suppressed":
    # now that the feed authors `Source`, the payload COMPUTES a value for a
    # split whose Source it can resolve, and this branch was dashing it out
    # in the last layer. Elevance MRM MCARE Chart_Review carried
    # openInventory 29,208 and doh 23.94 in the payload and rendered "—" for
    # both, which is the §D.3 symptom surviving in the renderer.
    #
    # Branching on the VALUE rather than the flag is what makes this
    # correct-by-construction: a reader cannot distinguish a suppressed cell
    # from a genuine N/A, so the renderer must never dash a number the model
    # produced. Absence of measurement is not evidence of stability — and a
    # blank where a measurement exists is that failure in its purest form.
    _inv_units = r.get("openInventory") or 0.0
    _inv_computed = _inv_units > 0 or r.get("doh") is not None
    # Magnitude beside the verdict. The badge alone said "Healthy" without
    # ever saying "of how much", so the size of the queue the state describes
    # was unreadable at this grain.
    _inv_units_html = (f' <span class="pulse-nested-inv-units">'
                       f'{tracker.fmt(_inv_units)}</span>'
                       if _inv_units > 0 else "")
    if r.get("inventorySourceSplit") and not _inv_computed:
        inv_cell = (
            f'<td><span class="pulse-nested-inv pulse-inv-na" '
            f'title="{SOURCE_INVENTORY_NA_TOOLTIP}" '
            f'style="background:{INV_COLOR[INV_NA]};">—</span></td>'
        )
        doh_cell = f'<td title="{SOURCE_INVENTORY_NA_TOOLTIP}">—</td>'
    elif r.get("inventoryShared"):
        # D-30: the open-inventory feed has no Review_Type grain — the owner
        # window's Review_Type sibling rows share ONE program-level
        # inventory/DOH value. Marked so the repeat never reads as separate
        # queues.
        inv_cell = (
            f'<td class="pulse-inv-shared" title="{SHARED_INVENTORY_TOOLTIP_D42}">'
            f'<span class="pulse-nested-inv {inv_extra}" '
            f'style="background:{r["inventoryColor"]};">{inv_state}</span>'
            f'{_inv_units_html}</td>'
        )
        doh_cell = f'<td class="pulse-inv-shared" title="{SHARED_INVENTORY_TOOLTIP_D42}">{doh_str}°</td>'
    else:
        inv_cell = (
            f'<td><span class="pulse-nested-inv {inv_extra}" '
            f'style="background:{r["inventoryColor"]};">{inv_state}</span>'
            f'{_inv_units_html}</td>'
        )
        doh_cell = f'<td>{doh_str}</td>'

    # D-28: Review Type column — the window's commitment Review_Type (PHY /
    # HCR / IOA / …); em-dash for the undated sink / actuals-only rows.
    rt = r.get("reviewType") or ""
    rt_cell = f'<td class="pulse-nested-rt">{rt or "—"}</td>'

    # D-29: "est. split" qualifier — when most of this window's completed
    # volume was allocated pro-rata from pooled program-level actuals (not
    # measured at the Review_Type grain), the Completed figure is an
    # estimate and must read as one.
    alloc_share = r.get("allocatedShare") or 0.0
    if alloc_share > 0.5 and (r.get("seasonToDate") or 0) > 0:
        est_chip = (
            f' <span class="pulse-est-split" title="Estimated split: '
            f'{alloc_share*100:.0f}% of this window&#39;s completed volume was '
            f'allocated pro-rata from pooled program-level actuals '
            f'(Review_Type not tagged at row level).">≈</span>'
        )
    else:
        est_chip = ""

    # D-30 / CG.7: split-sensitive marker — this window's pace status differs
    # under the earliest-deadline-first shadow allocation; the split of pooled
    # program-level actuals is load-bearing for the badge shown.
    if r.get("splitSensitive"):
        sens_chip = (
            f' <span class="pulse-split-sens" title="Split-sensitive: this '
            f'window&#39;s pace status depends on how pooled program-level '
            f'actuals are allocated across sibling windows (pro-rata shown; '
            f'an earliest-deadline-first split reads '
            f'{r.get("edfStatus", "differently")}).">△</span>'
        )
    else:
        sens_chip = ""

    # ---- Wave 2: Coding Type drilldown (level 3) ---------------------
    # A single-type window gets NO expander — a one-child drilldown reveals
    # nothing — so its type is stated inline in the Segment × Program cell
    # instead. Multi-type windows get the in-table expander.
    children = r.get("codingTypeChildren") or []
    seg_prog = f'{r["segment"]} × {r["programBucket"]}'
    child_html = ""
    parent_tr_attrs = f' data-source="{src}"'
    if len(children) == 1:
        _ct = _html.escape(str(children[0].get("codingType") or ""))
        _wf = children[0].get("workFunction") or ""
        _wf_chip = (f'<span class="pulse-wf-chip">{_html.escape(_wf)}</span>'
                    if _wf and _wf != coding_type_map.WORK_FUNCTION_CODING else "")
        if _ct:
            seg_prog += (f'<span class="pulse-ct-chip" title="This window is '
                         f'entirely one Coding Type">{_ct}</span>{_wf_chip}')
    elif len(children) > 1:
        child_html = _render_coding_type_children(r, with_client_col, row_key)
        seg_prog = (
            f'<span class="pulse-ct-toggle" id="pulse-ct-toggle-{row_key}">+</span>'
            f'{seg_prog}'
            f'<span class="pulse-ct-chip" title="Committed across '
            f'{len(children)} Coding Types">{len(children)} types</span>'
        )
        parent_tr_attrs = (
            f' data-source="{src}" class="pulse-ct-parent"'
            f' id="pulse-ct-parent-{row_key}"'
            f' onclick="pulseToggleCodingTypes(\'{row_key}\', event)"'
            f' role="button" tabindex="0" aria-expanded="false"'
        )

    # The parent's pace badge is NEVER replaced by its worst child. Where the
    # delivered type mix has moved away from the committed mix, a separately
    # worded, differently shaped chip is added BESIDE it.
    # The chip states the MAGNITUDE of the shift and stops there. No tier, no
    # severity ordering in its colour — there is no approved materiality rule
    # that would let one deviation be called worse than another. It appears
    # when the shift exceeds the same tolerance that already decides whether a
    # child reads "To plan", which is a display threshold on a published
    # tolerance, not a severity band.
    _dev = r.get("mixDeviation")
    if _dev is not None and _dev > MIX_TO_PLAN_TOLERANCE:
        _tip = _html.escape(
            f"{_dev*100:.0f}% of delivered volume sits in a different Coding "
            f"Type than committed. This is a mix observation, not a pace "
            f"status and not a severity judgement — the pace badge beside it "
            f"is unaffected. Expand the row for the split by type.",
            quote=True)
        mix_chip = (f'<span class="pulse-parent-mix" title="{_tip}" '
                    f'style="color:{MIX_PARENT_CHIP_COLOR};">'
                    f'{mix_parent_chip_label(_dev)}</span>')
    else:
        mix_chip = ""

    # A parent CPH spanning several coding types is a blend across different
    # work. It stays visible, labelled as a rollup rather than as the rate of
    # anything in particular.
    cph_str = f'{r["cphActual"]:.2f}' if r["cphActual"] is not None else "—"
    if r.get("cphIsRollup") and r["cphActual"] is not None:
        cph_str = (f'<span title="Rollup across {r.get("codingTypeCount", 0)} '
                   f'Coding Types — expand the row for the rate within each '
                   f'type">{cph_str}<span class="pulse-ct-unmeasured"> '
                   f'rollup</span></span>')

    return f'''<tr{parent_tr_attrs}>
        {client_cell}{source_cell}<td>{seg_prog}</td>
        {rt_cell}
        {schedule_cell}
        {season_cell}
        <td>{tracker.fmt(r["commitmentOnshore"])}</td>
        <td>{tracker.fmt(r["seasonToDate"])}{est_chip}</td>
        <td><span class="pulse-nested-status" style="background:{r["statusColor"]};">{status_label}</span>{sens_chip}{mix_chip}</td>
        {inv_cell}
        <td style="color:{'#15A796' if r['paceDiff'] >= -0.03 else '#E4780C' if r['paceDiff'] >= -0.10 else '#FF612B'};">{r["pacePct"]*100:.1f}%</td>
        <td style="color:#7D7F81;">{r["timePct"]*100:.1f}%</td>
        <td>{cph_str}</td>
        <td>{cph_goal_cell}</td>
        <td style="color:{var_color};"{var_title}>{var_str}</td>
        <td class="{bi_class}"{bi_title}>{bi_str}</td>
        {doh_cell}
    </tr>{child_html}'''


def _render_card(
    card: dict,
    card_idx: int,
    id_prefix: str = "pulse-card",
    is_curated: bool = True,
    scope: str = "pulse",
    season_age_pct: float | None = None,
) -> str:
    """Single client card with collapsed-by-default nested rows.
    Two badges per card (status + inventory health) — never collapsed,
    per scope §301-306 approach (b).

    `id_prefix` namespaces the DOM id so the same card can be rendered on
    multiple tabs (Pulse / Key Accounts Group) without duplicate-id
    collisions. The JS `pulseToggleCard(cardId)` resolves whatever id
    string is passed in.

    Phase 5.5 P3: when `card["isGroupCard"]` is True, the card renders
    with a worst-of indicator chip in the header (when fired) and the
    nested table grows to 13 columns by prepending a Client column
    populated from each row's `clientStandardizedClient`. Sub-clients
    inside the expansion are already pre-sorted pace-worst-first by
    `_aggregate_cards_by_group`.

    Phase 5.5 P1: every card carries a `data-filter-key` attribute (lower-
    cased StandardizedClient + Group) so the per-tab JS filter can match
    on either field. Non-curated Pulse cards (49-card render strategy)
    receive the `pulse-card-noncurated` class + `display: none` inline
    style by default; the filter JS toggles `display`. KA cards are all
    curated by definition (every Group flagged Is_Key_Account=Y always
    visible in default state).

    `scope` ('pulse' or 'ka') is written into a `data-scope` attribute
    so the filter JS can scope its iteration to one tab without recursing
    into the other.

    Phase 6 (b): when `season_age_pct < EARLY_SEASON_AGE_THRESHOLD`, the
    Status badge label gets the `· early-season ±10%` suffix appended
    (skipped for Awaiting Actuals). Same trigger drives every nested-row
    Status column via `_render_nested_row(season_age_pct=...)`.
    """
    is_group_card = bool(card.get("isGroupCard"))
    inv_state = card["inventoryState"]
    inv_extra = "inv-excessive" if inv_state == INV_EXCESSIVE else ""
    status_label = card["status"] + early_season_suffix_for_status(card["status"], season_age_pct)
    badges = (
        f'{_badge(status_label, card["statusColor"])}'
        f'{_badge("Inv: " + inv_state, card["inventoryColor"], inv_extra)}'
    )

    # Phase 8: Source chip after Status + Inventory, before worst-of chip.
    # Single-source cards show the Source name; multi-source cards show
    # MULTI. The chip is informational (no interaction); the card-level
    # totals don't change unless the user toggles the Source dropdown.
    badges += _source_chip_html(card.get("sources") or [])

    # Phase 5.5 P3: worst-of indicator chip on Group cards. Fires when
    # any sub-client status tier is worse than the Group headline tier.
    chip = card.get("worstOfChip") if is_group_card else None
    if chip:
        badges += _badge(chip["label"], chip["worstColor"], "chip-worst")

    if card["upstreamBlocked"]:
        # Special "Upstream-Blocked" callout fired when Behind/At Risk +
        # Empty inventory co-occur on at least one nested grain (scope §306).
        grain_list = ", ".join(card["upstreamBlockedGrains"][:2])
        if len(card["upstreamBlockedGrains"]) > 2:
            grain_list += f" + {len(card['upstreamBlockedGrains']) - 2} more"
        badges += _badge(f"⚠ Upstream-Blocked ({grain_list})", STATUS_COLOR[STATUS_AT_RISK], "upstream")

    # Goal-integrity contract: expose incomplete goal coverage at the card
    # header. Neutral grey — a target-coverage condition, not performance.
    _card_cov = card.get("goalCoverage")
    if _card_cov is not None and _card_cov.get("hasUnresolved"):
        _rp = _card_cov.get("resolvedPct", 0.0) * 100
        badges += (
            f'<span class="pulse-badge" style="background:#7D7F81;" '
            f'title="Goal comparison covers {_rp:.1f}% of this card\'s '
            f'productive minutes; {100-_rp:.1f}% has no resolvable CPH goal '
            f'and is excluded from goal variance">'
            f'Goal coverage {_rp:.0f}%</span>'
        )

    pace_class = "green" if card["paceDiff"] >= -0.03 else "orange" if card["paceDiff"] >= -0.10 else "red"
    diff_sign = "+" if card["paceDiff"] >= 0 else ""

    pct_fill = min(100, max(0, card["pacePct"] * 100))
    time_marker = min(100, max(0, card["timePct"] * 100))

    # Sparkline color threshold = daily pace required to land on goal at
    # the card grain. When commitment is 0 or already complete, fall back
    # to 1 (any volume is "green").
    if card["workingDaysTotal"] - card["workingDaysElapsed"] > 0 and card["commitmentOnshore"] > 0:
        remaining = max(0, card["commitmentOnshore"] - card["seasonToDate"])
        pace_threshold = remaining / max(1, card["workingDaysTotal"] - card["workingDaysElapsed"])
    else:
        pace_threshold = 1
    spark_html = _spark_html(card["sevenDay"], pace_threshold)

    with_client_col = is_group_card
    # Row key namespaces the drilldown DOM ids per card AND per tab, so the
    # same card rendered on Pulse and Key Accounts cannot collide. Index-based
    # and therefore stable: `card["nestedRows"]` is already sorted by a total
    # order before it reaches here.
    _row_key_base = f"{id_prefix}-{card_idx}"
    nested_rows_html = "".join(
        _render_nested_row(r, with_client_col=with_client_col,
                           season_age_pct=season_age_pct,
                           row_key=f"{_row_key_base}-{_i}")
        for _i, r in enumerate(card["nestedRows"])
    )
    nested_count = len(card["nestedRows"])

    if is_group_card:
        toggle_label_unit = "sub-client row" if nested_count == 1 else "sub-client rows"
    else:
        toggle_label_unit = "row" if nested_count == 1 else "rows"

    card_id = f"{id_prefix}-{card_idx}"
    # U-1/U-2: accessible name of the horizontally scrollable expansion.
    nested_region_label = _html.escape(
        f'{card.get("standardizedClient") or ""} detail rows (scrolls sideways)')
    group_html = (
        f'<div class="pulse-group">{card["group"]}</div>'
        if card["group"] and not is_group_card else ""
    )
    if is_group_card:
        # Group card subhead surfaces the sub-client count; the chip carries
        # the flagged-count signal separately when fired.
        group_html = (
            f'<div class="pulse-group">Group · {card["subClientsTotal"]} '
            f'sub-client{"" if card["subClientsTotal"] == 1 else "s"}</div>'
        )
    start_meta_html = (
        f'<div class="pulse-start-meta">{_start_provenance_html(card)}</div>')

    # Phase 5.5 P1 — filter scaffolding.
    #
    # Phase 5.5.1 patch (2026-04-27 evening): Group cards also include
    # sub-client StandardizedClient names in the filter key so substring
    # searches like "uhc c-s" or "optumcare" match the Group card via its
    # members. Without this, a manager owning a specific sub-brand types the
    # sub-brand name on Key Accounts and gets zero results because the
    # Group card's filter key only carries the Group label. Closes the
    # gap between the locked filter design and the handoff parking lot's
    # explicit example ("typing 'OptumCare' surfaces all OptumCare arms
    # via Group field"). Sub-client names appended deduplicated; case-
    # insensitive; non-Group cards unchanged.
    filter_key_parts = [
        (card.get("standardizedClient") or "").lower(),
        (card.get("group") or "").lower(),
    ]
    if is_group_card:
        seen = set(filter_key_parts)
        for sub in card.get("subClients", []) or []:
            sub_name = (sub.get("standardizedClient") or "").lower()
            if sub_name and sub_name not in seen:
                filter_key_parts.append(sub_name)
                seen.add(sub_name)
    filter_key = "|".join(filter_key_parts)
    classes = ["pulse-card"]
    inline_style = ""
    if not is_curated:
        classes.append("pulse-card-noncurated")
        inline_style = ' style="display:none;"'
    classes_attr = " ".join(classes)

    # Phase 8 Decision 7: per-Source totals embedded as a JSON blob on the
    # outer card div. The dropdown filter JS reads this and swaps the
    # card-level Commitment / MTD / Completed / Pace % when the user
    # selects a specific Source. Default state ("All sources") shows the
    # `all` entry which matches the rendered cells bit-for-bit (gate 8.G
    # asserts the JS recompute matches a server-side recompute on real
    # data). HTML-attribute escape applied via `html.escape` (json.dumps
    # already JSON-escapes; html.escape covers the `<`/`>`/`&` cases).
    source_totals = card.get("sourceTotals") or {}
    # sort_keys: byte-reproducible output for a given input (same convention
    # as the data-mapped-clients blob) — unsorted set-iteration order was
    # churning the committed HTML on every rebuild.
    # CAP-WP0R-R2 finding 3: canonical machine values, not raw binary floats.
    source_totals_json = _html.escape(
        json.dumps(canonical_numeric.canonicalize_source_totals(source_totals),
                   sort_keys=True), quote=True)
    sources_csv = ",".join(card.get("sources") or [])

    # Column inventory across phases:
    #   Phase 8 added SOURCE → 12→13 (Pulse, non-Group) / 13→14 (KA Group).
    #   This change adds the schedule "Status" + "Season" columns between
    #   Segment × Program and Commitment, and renames the existing pace
    #   "Status" column to "Pace Status" → 13→15 (Pulse) / 14→16 (KA).
    # No <td> uses colspan and the JS source filter is attribute-based
    # (data-source / data-cell / data-source-totals), so the +2 shift needs
    # no column-index bookkeeping beyond the two header blocks + the cells.
    if is_group_card:
        nested_thead = (
            '<tr>'
            '<th>Client</th>'
            '<th>Source</th>'
            '<th>Segment × Program</th>'
            '<th>Review Type</th>'
            '<th>Status</th>'
            '<th>Season</th>'
            '<th>Commitment</th>'
            '<th>Completed</th>'
            '<th>Pace Status</th>'
            '<th>Inventory</th>'
            '<th>Pace %</th>'
            '<th>Time %</th>'
            '<th>CPH Actual</th>'
            '<th>CPH Goal</th>'
            '<th>Var %</th>'
            '<th>vs Baseline</th>'
            '<th>DOH</th>'
            '</tr>'
        )
    else:
        nested_thead = (
            '<tr>'
            '<th>Source</th>'
            '<th>Segment × Program</th>'
            '<th>Review Type</th>'
            '<th>Status</th>'
            '<th>Season</th>'
            '<th>Commitment</th>'
            '<th>Completed</th>'
            '<th>Pace Status</th>'
            '<th>Inventory</th>'
            '<th>Pace %</th>'
            '<th>Time %</th>'
            '<th>CPH Actual</th>'
            '<th>CPH Goal</th>'
            '<th>Var %</th>'
            '<th>vs Baseline</th>'
            '<th>DOH</th>'
            '</tr>'
        )

    return f'''
    <div class="{classes_attr}" id="{card_id}" data-filter-key="{filter_key}" data-scope="{scope}" data-sources="{sources_csv}" data-source-totals="{source_totals_json}"{inline_style}>
        <div class="pulse-card-hdr">
            <div>
                <div class="pulse-client-name">{card["standardizedClient"]}</div>
                {group_html}
                {start_meta_html}
            </div>
            <div class="pulse-badges">{badges}</div>
        </div>
        <div class="pulse-summary">
            <div><div class="pulse-stat-label">Commitment</div>
                 <div class="pulse-stat-val" data-cell="commitment">{tracker.fmt(card["commitmentOnshore"])}</div></div>
            <div><div class="pulse-stat-label">MTD</div>
                 <div class="pulse-stat-val green" data-cell="mtd">{tracker.fmt(card["mtdCharts"])}</div></div>
            <div><div class="pulse-stat-label">Completed</div>
                 <div class="pulse-stat-val" data-cell="completed">{tracker.fmt(card["seasonToDate"])}</div></div>
            <div><div class="pulse-stat-label">Pace %</div>
                 <div class="pulse-stat-val {pace_class}" data-cell="pacePct">{card["pacePct"]*100:.1f}%</div></div>
            <div><div class="pulse-stat-label">Time %</div>
                 <div class="pulse-stat-val muted">{card["timePct"]*100:.1f}%</div></div>
            <div><div class="pulse-stat-label">Pace Gap</div>
                 <div class="pulse-stat-val {pace_class}" data-cell="paceGap">{diff_sign}{card["paceDiff"]*100:.1f}%</div></div>
            <div><div class="pulse-stat-label">Days Left</div>
                 <div class="pulse-stat-val">{card["daysRemaining"]}</div></div>
        </div>
        <div class="pulse-progress">
            <div class="pulse-progress-fill" style="width:{canonical_numeric.css_percent(pct_fill)}%;background:{card["statusColor"]};"></div>
            <div class="pulse-progress-marker" style="left:{canonical_numeric.css_percent(time_marker)}%;"></div>
        </div>
        {spark_html}
        <div class="pulse-toggle" onclick="pulseToggleCard('{card_id}')" role="button" tabindex="0" aria-expanded="false">
            {nested_count} {toggle_label_unit} (click to expand)
        </div>
        <div class="pulse-scroll-hint" aria-hidden="true">Scroll sideways for more columns &rarr;</div>
        <div class="pulse-nested" role="region" tabindex="0" aria-label="{nested_region_label}">
            <table class="pulse-nested-table">
                <thead>{nested_thead}</thead>
                <tbody>{nested_rows_html}</tbody>
            </table>
        </div>
    </div>'''


def _render_og_transparency(rows: list[dict]) -> str:
    """O-G exact source/work-type derivation table (Pulse only)."""
    if not rows:
        return ""
    feed = next((r["feedMax"] for r in rows if r.get("feedMax")), "—")
    _v_cls = {"On Track": "ontrack", "Tight": "tight", "At Risk": "atrisk",
              "Cannot Evaluate": "cannot"}
    body = ""
    for r in rows:
        conf = r.get("confidence") or "cannot_evaluate"
        conf_label = "Cannot Evaluate" if conf == "cannot_evaluate" else conf
        conf_cls = {"High": "high", "Medium": "medium", "Low": "low"}.get(conf, "low")
        rate = r.get("demandRate")
        observed = r.get("ratioObserved")
        match_level = r.get("ruleMatchLevel") or "UNRESOLVED"
        if rate is None:
            ratio_txt = f'— <span style="color:var(--text-muted);">({match_level})</span>'
        elif r["stream"] == "PercentQA":
            observed_txt = (f' · {observed*100:.1f}% observed' if observed is not None else '')
            ratio_txt = (f'{rate*100:.1f}% exact-row plan{observed_txt}'
                         f' <span style="color:var(--text-muted);">({match_level})</span>')
        else:
            ratio_txt = f'{rate*100:.1f}% <span style="color:var(--text-muted);">({match_level})</span>'
        vb = r.get("verdict", "Cannot Evaluate")
        v_cls = _v_cls.get(vb, "cannot")
        v_reason = _html.escape(str(r.get("verdictReason", "")))
        _pc = r.get("pctComplete")
        pct_txt = f'{_pc*100:.0f}%' if _pc is not None else "—"
        demand = r.get("seasonExpected")
        actual = r.get("actualCompleted") or 0.0
        to_complete = r.get("toComplete")
        demand_txt = f'{demand:,.0f}' if demand is not None else "—"
        to_complete_txt = f'{to_complete:,.0f}' if to_complete is not None else "—"
        dq = _html.escape(str(r.get("dqStatus", "")))
        # U-3: Stream and Grain are separate columns. The grain label is
        # assembled ONLY from payload fields the component already carries
        # (programBucket display × projectYear × segment × reviewType ×
        # commitmentRowId) — the same fields the former combined cell
        # showed, plus the review type the calculationGrain names.
        stream_txt = _html.escape(str(r["stream"]))
        source_txt = _html.escape(str(r.get("source") or "—"))
        review_type = str(r.get("reviewType") or "").strip()
        grain_parts = [f'{r["bucket"]} {r["projectYear"]}'.strip(),
                       _html.escape(str(r.get("segment") or "—"))]
        if review_type:
            grain_parts.append(_html.escape(review_type))
        grain_parts.append(f'row {r.get("commitmentRowId") or "—"}')
        grain_txt = " · ".join(grain_parts)
        filter_key = _html.escape(
            f'{str(r.get("client") or "").lower()}|{str(r.get("group") or "").lower()}')
        body += f'''
        <tr data-filter-key="{filter_key}" data-stream="{stream_txt}" data-source="{source_txt}">
            <td>{_html.escape(str(r["client"]))}</td>
            <td>{source_txt}</td>
            <td>{stream_txt}</td>
            <td class="og-grain">{grain_txt}</td>
            <td class="num">{r["codingVolumeSeason"]:,.0f}</td>
            <td class="og-rule">{ratio_txt}</td>
            <td class="num" title="{dq}">{demand_txt}</td>
            <td class="num">{actual:,.0f}</td>
            <td class="num">{to_complete_txt}</td>
            <td class="num">{pct_txt}</td>
            <td><span class="og-conf {conf_cls}">{conf_label}</span></td>
            <td><span class="og-verdict {v_cls}" title="{v_reason}">{vb}</span></td>
        </tr>'''
    return f'''
    <details class="og-transparency">
        <summary>Downstream Demand &amp; Cascade Health — derivation ({len(rows)} rows)</summary>
        <div class="og-note" title="Downstream demand is calculated independently by source and work type, then aggregated. A source’s QA or N&amp;U requirement is never applied to sibling-source volume.">
            Downstream demand is calculated independently from each exact commitment source row and work type,
            then aggregated. PercentQA uses that row's parsed <code>PercentQA_Pct</code>; N&amp;U and NPI eligibility
            also come from the exact row, while their feed-aligned empirical conversion ratios use downstream
            data through {feed}. A source's rule is never applied to sibling-source volume.
            The <strong>E2E queue-health</strong> verdict reads the open downstream QA queue's aging
            (avg age + share aged &gt;20d) — independent of the ratio; it degrades to Cannot Evaluate
            (hover for the reason) when the inventory feed is stale, the queue is thin, or there is no
            backlog feed (NPI). Estimate — not a commitment. Visibility only; follow-up
            planning is managed in the improvement program, outside this dashboard.
        </div>
        {_downstream_filter_bar_html(rows)}
        <div class="og-table-scroll" role="region" aria-label="Source-specific downstream demand components" tabindex="0">
        <table class="og-table" id="og-downstream-table">
            <thead><tr>
                <th>Client</th><th>Coding source</th>
                <!-- Wave 2: was "Work type / grain". This column holds the
                     DOWNSTREAM stream (PercentQA / N&U / NPI), and now that
                     the Pulse table has a real Coding Type grain, "work
                     type" read as if it meant that. It never did.
                     Checkpoint C (U-3): stream and grain are now two columns.
                     There is no coding-type column: gate OGD.13a forbids a
                     coding-type dimension on downstream components, and
                     carrying one is deferred to an owner decision
                     (REFINEMENT_REVIEW.md). -->
                <th>Stream</th><th>Grain</th><th>Eligible coding volume</th><th>Rule used</th>
                <th>Total season expected</th><th>Completed to date</th><th>To complete</th><th>% Complete</th>
                <th>Confidence</th><th>E2E queue health</th>
            </tr></thead>
            <tbody>{body}</tbody>
        </table>
        </div>
    </details>'''


def _downstream_filter_bar_html(rows: list[dict]) -> str:
    """U-3 (Checkpoint C, R2) — display-only filter bar for the derivation
    table. Same visual pattern as `_filter_bar_html` but a SEPARATE driver
    (`applyDownstreamFilter`) so the card-filter gates (5.5.K exact
    call-site counts) are untouched. Options and the visible total come from
    the payload rows, never a constant."""
    streams = sorted({str(r.get("stream") or "") for r in rows if r.get("stream")})
    sources = sorted({str(r.get("source") or "") for r in rows if r.get("source")})
    stream_opts = '<option value="">All streams</option>' + "".join(
        f'<option value="{_html.escape(v)}">{_html.escape(v)}</option>' for v in streams)
    source_opts = '<option value="">All sources</option>' + "".join(
        f'<option value="{_html.escape(v)}">{_html.escape(v)}</option>' for v in sources)
    total = len(rows)
    return (
        f'<div class="pulse-filter-bar og-filter-bar">'
        f'<span class="pulse-filter-label">Filter rows</span>'
        f'<input type="text" class="pulse-filter-input" id="og-filter-text" '
        f'placeholder="Type a client or group name…" '
        f'oninput="applyDownstreamFilter()" '
        f'aria-label="Filter derivation rows by client or group">'
        f'<span class="pulse-source-label">Stream</span>'
        f'<select class="pulse-source-select" id="og-filter-stream" '
        f'onchange="applyDownstreamFilter()" aria-label="Filter derivation rows by stream">'
        f'{stream_opts}</select>'
        f'<span class="pulse-source-label">Coding source</span>'
        f'<select class="pulse-source-select" id="og-filter-source" '
        f'onchange="applyDownstreamFilter()" aria-label="Filter derivation rows by coding source">'
        f'{source_opts}</select>'
        f'<button type="button" class="og-filter-clear" '
        f'onclick="ogClearDownstreamFilter()">Clear filters</button>'
        f'<span class="og-filter-count" id="og-filter-count" '
        f'aria-live="polite" data-total="{total}">Showing {total} of {total} rows</span>'
        f'</div>'
    )


def _miss_volume_cell(value) -> str:
    """The onshore commitment volume on an inventory-miss row (§5, R4).

    This column was the LAST place in the document rendering raw multi-decimal
    figures at a reader: 21 values such as `4542.766305` sitting in a column
    whose other rows read `6378` and `150000`. Same defect as the Capacity
    tab's, same treatment -- formatted glyph, canonical string carried in
    `data-canonical` -- so one guarantee covers the whole document rather than
    one tab.

    The unit is CHARTS. Verified before converting rather than assumed: the
    column is `Effective_Onshore_Volume`, its integral neighbours render as
    plain chart counts, and the fractional values are pro-rata allocations of
    the same quantity. `display_number`'s whole-unit half-even format is
    therefore the correct one, and no new format is invented here.

    A non-numeric or absent value keeps its escaped text: a blank cell is not
    a zero, and `display_number` must never manufacture one.
    """
    import capacity_render as _cr
    if value is None or value == "":
        return ""
    try:
        canonical = canonical_numeric.serialize(
            value, canonical_numeric.FRACTIONAL_COUNT)
    except (canonical_numeric.CanonicalNumericError, TypeError, ValueError):
        return _html.escape(str(value))
    if not canonical:
        return _html.escape(str(value))
    return _cr.num_span(canonical)


def _render_inventory_expectations(data: dict) -> str:
    """Render actionable Inventory Misses separately from diagnostics."""
    if not data:
        return ""
    snapshot = _html.escape(str((data.get("snapshot") or {}).get("date") or "—"))
    snapshot_source = _html.escape(str(
        (data.get("snapshot") or {}).get("source") or "unresolved"))
    misses = data.get("misses") or []
    actuals_only = data.get("actualsOnlyDiagnostics") or []
    diagnostic_counts = data.get("diagnosticCounts") or {}
    count = len(misses)
    headline = (
        f'<strong>{count} actionable inventory miss{"es" if count != 1 else ""}</strong>'
        if count else '<strong>No actionable inventory misses</strong>'
    )
    if misses:
        miss_body = "".join(
            "<tr>"
            f'<td>{_html.escape(str(row.get("Client", "")))}</td>'
            f'<td>{_html.escape(str(row.get("Segment", "")))}</td>'
            f'<td>{_html.escape(str(row.get("Program_Bucket", "")))}</td>'
            f'<td>{_miss_volume_cell(row.get("Effective_Onshore_Volume"))}</td>'
            f'<td>{_html.escape(str(row.get("Has_Historical_Actuals", "")))}</td>'
            f'<td>Active onshore commitment has no matching inventory as of {snapshot}.</td>'
            "</tr>"
            for row in misses
        )
        misses_html = f'''
        <details class="inventory-expectations-detail">
            <summary>Actionable miss detail ({count})</summary>
            <table class="pulse-nested-table"><tr>
                <th>Client</th><th>Segment</th><th>Canonical program</th>
                <th>Onshore commitment</th><th>Has actuals</th><th>Reason</th>
            </tr><tbody>{miss_body}</tbody></table>
        </details>'''
    else:
        misses_html = (
            '<div class="pulse-empty inventory-no-miss">No active positive onshore '
            f'commitment lacks inventory as of {snapshot}.</div>')
    if actuals_only:
        actual_body = "".join(
            "<tr>"
            f'<td>{_html.escape(str(row.get("Client", "")))}</td>'
            f'<td>{_html.escape(str(row.get("Segment", "")))}</td>'
            f'<td>{_html.escape(str(row.get("Program_Bucket", "")))}</td>'
            f'<td>{_html.escape(str(row.get("Latest_Actual_Date", "")))}</td>'
            '<td>Historical production exists, but no active commitment currently requires inventory.</td>'
            "</tr>"
            for row in actuals_only
        )
        actuals_html = f'''
        <details class="inventory-expectations-detail inventory-diagnostic-detail">
            <summary>Actuals-only diagnostics ({len(actuals_only)}) — informational</summary>
            <table class="pulse-nested-table"><tr>
                <th>Client</th><th>Segment</th><th>Canonical program</th>
                <th>Latest actual</th><th>Why this is not a miss</th>
            </tr><tbody>{actual_body}</tbody></table>
        </details>'''
    else:
        actuals_html = ""
    inactive = int(diagnostic_counts.get("INACTIVE_COMMITMENT", 0) or 0)
    zero = int(diagnostic_counts.get("ZERO_ONSHORE_COMMITMENT", 0) or 0)
    unresolved = int(diagnostic_counts.get("UNRESOLVED_COMMITMENT_TIMING", 0) or 0)
    unknown = int(data.get("unknownProgramCount", 0) or 0)
    return f'''
    <section id="inventory-expectations" class="chart-section"
             data-authoritative-miss-count="{count}" data-inventory-snapshot="{snapshot}">
        <div class="chart-title">Inventory Expectations</div>
        <div class="pulse-meta inventory-expectations-summary">
            {headline} &nbsp;·&nbsp; <strong>As of:</strong> {snapshot}
            <span title="{snapshot_source}">(maximum valid inventory snapshot)</span>
            &nbsp;·&nbsp; <strong>Matching grain:</strong>
            Standardized Client × Segment × canonical Program_Bucket
            &nbsp;·&nbsp; <strong>Informational only:</strong>
            {len(actuals_only)} actuals-only · {inactive} inactive · {zero} zero-volume
            · {unresolved} unresolved timing · {unknown} unknown program
        </div>
        {misses_html}
        {actuals_html}
    </section>'''


def render_pulse_tab_html(data: dict) -> str:
    """Phase 5.5 P1: renders ALL commitment-bearing clients (not just the
    curated 12). Curated cards visible by default; non-curated cards carry
    `pulse-card-noncurated` + inline `display:none` and become reachable
    via the filter. Curated set is the locked Pulse selection logic
    (At Risk + Behind always shown; Monitor by exposure fills remainder;
    cap=12)."""
    meta = data["metadata"]
    cards = data.get("cards") or []
    season_age = meta.get("commitmentWeightedAge")
    if not cards:
        body = '<div class="pulse-empty">No clients flagged in current pulse window.</div>'
    else:
        cards_html = "".join(
            _render_card(
                c, i,
                id_prefix="pulse-card",
                is_curated=bool(c.get("isCurated", True)),
                scope="pulse",
                season_age_pct=season_age,
            )
            for i, c in enumerate(cards)
        )
        body = f'<div class="pulse-card-grid">{cards_html}</div>'
        if meta.get("overflowCount", 0) > 0:
            body += (
                f'<div class="pulse-overflow">'
                f'+ {meta["overflowCount"]} more flagged client'
                f'{"s" if meta["overflowCount"] != 1 else ""} hidden '
                f'(cap = {meta["cap"]} cards in default view; use filter above to find any client)</div>'
            )
    snap = meta.get("inventorySnapshot") or "—"
    filter_bar = _filter_bar_html(
        "pulse",
        "matches StandardizedClient or Group · clear to reset",
    )
    return f'''
    <div class="pulse-meta">
        <strong>Pulse selection:</strong> showing {meta.get("totalCardsCurated", meta.get("totalCardsShown", 0))} of {meta["totalCardsAll"]} clients with commitments by default
        ({meta["totalCardsAll"]} rendered; non-curated hidden until filter matches) &nbsp;·&nbsp;
        <strong>Inventory snapshot:</strong> {snap} &nbsp;·&nbsp;
        <strong>Hard cap:</strong> {meta["cap"]} cards in default view (At Risk + Behind always; top-N Monitor by exposure fills remainder)
    </div>
    {filter_bar}
    {_render_pulse_capacity_strip(data.get("capacity") or {})}
    {_render_pulse_strip(data["kpis"])}
    {_render_inventory_expectations(data.get("inventoryExpectations") or {})}
    {body}
    {_render_og_transparency(data.get("ogTransparency") or [])}'''


def render_key_accounts_tab_html(data: dict) -> str:
    """Phase 5.5 P3: cards are at the Group grain (Is_Key_Account=Y Groups
    only). DOM id prefix is `ka-group-*` (deprecates Phase 4's `ka-card-*`
    namespace). Phase 5.5 P1: filter input above the grid; all Group
    cards visible by default."""
    meta = data["metadata"]
    cards = data.get("cards") or []
    season_age = meta.get("commitmentWeightedAge")
    if not cards:
        body = (
            '<div class="pulse-empty">No clients with Is_Key_Account=Y in current commitments. '
            'Update Client_Mapping.csv to flag a client\'s Group.</div>'
        )
    else:
        cards_html = "".join(
            _render_card(
                c, i,
                id_prefix="ka-group",
                is_curated=True,
                scope="ka",
                season_age_pct=season_age,
            )
            for i, c in enumerate(cards)
        )
        body = f'<div class="pulse-card-grid">{cards_html}</div>'
    snap = meta.get("inventorySnapshot") or "—"
    sub_count = meta.get("totalSubClients", 0)
    chip_count = meta.get("groupsWithChip", 0)
    filter_bar = _filter_bar_html(
        "ka",
        "matches Group or any sub-client · clear to reset",
    )
    return f'''
    <div class="pulse-meta">
        <strong>Key Accounts (Group grain):</strong> {meta["totalCardsShown"]} groups flagged Is_Key_Account=Y &nbsp;·&nbsp;
        <strong>Sub-clients:</strong> {sub_count} (StandardizedClient grain, accessible via expansion) &nbsp;·&nbsp;
        <strong>Worst-of chips:</strong> {chip_count} group{"" if chip_count == 1 else "s"} flagging sub-client variance &nbsp;·&nbsp;
        <strong>Inventory snapshot:</strong> {snap}
    </div>
    {filter_bar}
    {body}'''
