"""CAP-WP2 §7.2/§7.3 — the calendar-year commitment basis.

Program_ID=CAP · Work_Package_ID=CAP-WP2

WHAT THIS ANSWERS, AND WHAT IT DOES NOT
---------------------------------------
§7.1 is the governing principle of CAP-WP2: **two questions, two bases, both
survive.** This module computes the SECOND one only.

  * *"Are we staffed to meet client commitments on their own deadlines?"* —
    deadline-true, `remaining / working_days_to_that_row's_deadline`. Already
    exists, already correct, NOT TOUCHED HERE.
  * *"Will we meet the calendar-year goal?"* — calendar-prorated to 12/31.
    This module.

Meeting the calendar year does not imply capacity to meet client commitments:
a window due 2027-02 can be comfortably on track for a 12/31 cut while about
to miss its actual deadline. Collapsing the two destroys the deadline-risk
signal, so nothing here replaces or rewrites the deadline-true basis. Every
surface that publishes either figure must state which question it answers.

`CAP_PROGRAM_REBASELINE_PROPOSAL.md` R-M3's gate — "ONE required-pace basis is
used on every surface that states one" — is WRONG and is corrected by VH
ruling R1 (2026-08-03). The real open item is narrower and is a LABELLING
problem: `quarter.dailyRequired` (goal-derived) and
`execSummary.capacityUtilization.headline.required` (commitment-derived) sit
17.8% apart and neither states which question it answers. Label them; do not
pick one.

SCOPE BY DATE WINDOW, NEVER BY `Project_Year` (§7.1a)
-----------------------------------------------------
`Project_Year` is a LABEL, not a date filter. A window running
2026-03-23 -> 2027-01-17 creates 2026 demand regardless of its year label, and
a row labelled `Project_Year = 2025` whose window extends into 2026 creates
real 2026 demand. Filtering on the label understated total CY2026 commitment
by 888,041 charts and understated Gamma by 15x, and produced the retracted
"12.4% unbacked" headline that this module's figures replace.

This file therefore reads `Project_Year` for REPORTING ONLY -- it is carried
into the validation CSV so a reader can see the label alongside the window
that actually governs -- and never for scoping. Gate CY.6 asserts that no
horizon-scoping logic anywhere reads it.

`Pct_Onshore` MUST NOT SCALE THE COMMITMENT (§7.0)
--------------------------------------------------
`client_pulse.py` sets `_volume_onshore = volume` with no scaling; the comment
records that the former `volume * pct_onshore` "double-discounted an already-
onshore number." `Pct_Onshore` is reference-only and is carried to the CSV as
reference, never applied.

PRORATION IS AN ASSUMPTION (§7.3)
----------------------------------
Linear proration assumes volume accrues evenly across a window. The model
already proves it does not -- the entire Pulse pace-versus-time machinery
exists because delivery diverges from elapsed time, and the goal curve itself
runs 895,574 in February against 1,849,962 in November. Ramp-up alone breaks
uniformity. Every surface must label it "at even pace" or equivalent; it has
its own decision record; and the validation CSV exposes effective start,
deadline, working days each side of the cutoff and the share, so any row
recomputes by hand.

Both the PLANNED-start and EFFECTIVE-start prorations are published, so the
direction and size of that sensitivity is visible rather than assumed.
"""
from __future__ import annotations

import csv
from datetime import date, datetime, timedelta

import business_days
import capacity_needed as _capacity_needed
import coding_type as _coding_type
import commitment_ids as _commitment_ids
import paths

#: The calendar-year cutoff this basis prorates to.
CUTOFF = date(2026, 12, 31)

#: The two start bases, published side by side (§7.3). `planned` is the source
#: `Start_Date`; `effective` is the actuals-derived start where one exists,
#: falling back to planned. Neither is "the" answer -- the pair IS the answer,
#: because the gap between them is the sensitivity.
BASIS_PLANNED = "planned"
BASIS_EFFECTIVE = "effective"

#: Emitted instead of a number when a row cannot be scoped at all (§7.7).
#: Reported explicitly, NEVER silently defaulted to a date or to zero.
NO_USABLE_DATES = "NO_USABLE_DATES"
#: A window that starts after the cutoff contributes nothing to the calendar
#: year. It is EXCLUDED ENTIRELY rather than emitted as a zero, because a zero
#: in a demand column reads as a measured absence of demand rather than as a
#: window that is out of scope (§7.2 step 3).
STARTS_AFTER_CUTOFF = "STARTS_AFTER_CUTOFF"


def working_days_in_range(start: date, end_inclusive: date) -> int:
    """Mon-Fri days from `start` through `end_inclusive`, inclusive both ends.

    Now a delegation to the ONE business-day calendar (`business_days`)
    instead of a fourth copy of the same loop -- VH decision, §7.2 step 3:
    proration uses WORKING days, consistent with every other date computation
    in the model. Calendar days differ modestly and in the wrong direction for
    consistency: on the reference window 2026-03-23 -> 2027-01-17 calendar
    gives 94.33% and working days 94.88%, a 15,362-chart difference on a
    2,791,037 commitment.

    No holiday calendar is applied. None is approved anywhere in the model, and
    inventing one here would put this basis out of step with every existing
    caller for no governed reason.
    """
    return business_days.business_days_in_range(start, end_inclusive)


def _as_date(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _as_float(value) -> float:
    """A commitment volume, or 0.0.

    The workbook carries five Gamma `Volume_Commitment` cells as live Excel
    FORMULAS (`=13688*2*18%` and four siblings) rather than literals. Read
    without `data_only=True` those arrive as strings and silently contribute
    nothing -- which understates Gamma coding by exactly 15,008 charts, 11% of
    that lane. Every reader in this repository opens the workbook with
    `data_only=True` so the cached value is what arrives here; this coercion is
    the second line of defence, and `elapsed_share` never sees a string.
    """
    if value is None or value == "":
        return 0.0
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


def elapsed_share(start: date, deadline: date, cutoff: date = CUTOFF):
    """§7.2 step 3 — the share of a window elapsed by the cutoff, or a reason.

    Returns `(share, working_days_before, working_days_total, reason)`.
    `share` is None exactly when `reason` is set, so a caller cannot read a
    number out of an excluded row by accident.

      * window ends on or before the cutoff  -> 1.0 (100%)
      * window starts after the cutoff       -> EXCLUDED, never a zero
      * otherwise  working_days(start..cutoff) / working_days(start..deadline)

    A degenerate window (start == deadline, or a deadline before its start)
    has no elapsed fraction to compute; it resolves to 1.0 when it sits at or
    before the cutoff, which is the same answer the first branch gives and
    avoids a divide-by-zero producing a silent nan.
    """
    if start is None or deadline is None:
        return None, None, None, NO_USABLE_DATES
    if start > cutoff:
        return None, None, None, STARTS_AFTER_CUTOFF
    total = working_days_in_range(start, deadline)
    before = working_days_in_range(start, min(deadline, cutoff))
    if deadline <= cutoff or total == 0:
        return 1.0, before, total, None
    return before / total, before, total, None


#: Commitment-window identity. The same eight fields Client Pulse keys its
#: start model on and `commitment_allocation.csv` keys its attribution on, so
#: one window joins to its effective start and its attributed actuals without
#: a fuzzy match.
WINDOW_KEY = ("Client", "Volume_Source", "Segment", "Program_Bucket",
              "Project_Year", "Review_Type", "Start_Date",
              "Completion_Deadline")


def _key(client, source, segment, bucket, year, review, start, deadline) -> str:
    return " | ".join([
        str(client), str(source), str(segment), str(bucket),
        str(year if year not in (None, "") else "—"),
        str(review if review not in (None, "") else "—"),
        start.isoformat() if start else "—",
        deadline.isoformat() if deadline else "—",
    ])


def _ranked_row_key(r: dict) -> tuple:
    """Rank artifact rows by `_rank` descending; ties break on the window's
    business fields so the order never depends on the commitments sheet's row
    order (rows can be re-sorted or deleted in the workbook)."""
    return (-r["_rank"],) + tuple(str(r.get(k) or "") for k in (
        "Client", "Volume_Source", "Segment", "Program_Bucket", "Review_Type",
        "Work_Function", "Project_Year_Label_Reporting_Only", "Planned_Start",
        "Effective_Start", "Completion_Deadline", "Volume_Commitment"))


def load_commitment_rows(path=None) -> list[dict]:
    """Every commitment row, typed, with NOTHING filtered out.

    Filtering belongs to the caller and is done BY DATE WINDOW. In particular
    no row is dropped for its `Project_Year` label, for a null year, or for a
    2025 label (§7.1a / §7.7): the file carries 1,836,272 charts of
    `Project_Year = 2025` volume and 6,500 with a null year, and a
    2025-labelled window overlapping 2026 is real 2026 demand.

    Opened with `data_only=True` so the five formula-valued Gamma volumes
    arrive as their cached numbers -- see `_as_float`.
    """
    from openpyxl import load_workbook
    wb = load_workbook(path or paths.COMMITMENTS_XLSX,
                       read_only=True, data_only=True)
    raw = list(wb["Commitments"].iter_rows(values_only=True))
    head = {h: i for i, h in enumerate(raw[0])}
    # Same commitment IDs as client_pulse.load_commitments (the Row_ID
    # column), so the join to commitment_allocation.csv's Commitment_Row_IDs
    # survives deleted and re-sorted rows.
    ids = _commitment_ids.CommitmentIdAssigner()
    out = []
    for n, r in enumerate(raw[1:], start=2):
        def g(col):
            i = head.get(col)
            return r[i] if i is not None and i < len(r) else None
        # Blank-row guard, matching `client_pulse.load_commitments`. openpyxl
        # reports a worksheet's used range, not its authored range: the live
        # workbook has 382 authored rows and 397 trailing all-blank ones
        # (sheet rows 384-780) that a formatted-but-empty range keeps alive.
        # Without this guard every one of them entered the module as a
        # phantom commitment, was classified NO_USABLE_DATES, and was WRITTEN
        # into the governed calendar-year audit artifact — 397 rows nobody
        # authored, in an artifact whose whole purpose is that a reader can
        # see exactly which rows could not be scoped. Their volume is 0.0, so
        # no published figure moved; the defect was in the audit surface, not
        # the arithmetic. A row with no Client is not a commitment.
        if r is None or not str(g("Client") or "").strip():
            continue
        out.append({
            "row": ids.assign(g(_commitment_ids.ROW_ID_COLUMN), n),
            "source": g("Volume_Source"),
            "client": g("Client"),
            "segment": g("Segment"),
            "bucket": g("Program_Bucket"),
            "review": g("Review_Type"),
            # The workbook column named `Work_Function` carries the committed
            # CODING TYPE, not a work function. Reading it as a work function
            # put every coding type into a lane of its own, so the lane named
            # `Coding` held only the rows whose cell literally read `Coding`
            # and CY2026 coding demand reported 10,142 against a true
            # 15,826,831. The cell is the coding type; the work function is
            # DERIVED, in one place, by the shared allowlist.
            "codingTypeRaw": g("Work_Function"),
            "codingType": _coding_type.normalize_coding_type(
                g("Work_Function")),
            "workFunction": _coding_type.work_function_for(
                g("Work_Function"))["workFunction"],
            # REPORTING ONLY. Never used to scope a horizon (§7.1a, gate CY.6).
            "projectYearLabel": g("Project_Year"),
            "volume": _as_float(g("Volume_Commitment")),
            # Reference only -- MUST NOT scale the commitment (§7.0).
            "pctOnshoreReference": g("Pct_Onshore"),
            "plannedStart": _as_date(g("Start_Date")),
            "deadline": _as_date(g("Completion_Deadline")),
            "qaType": g("QA_Type"),
            "percentQaPct": g("PercentQA_Pct"),
            "npiFlag": g("NPI_Flag"),
        })
    return out


def load_effective_starts(path=None) -> dict:
    """Window key -> actuals-derived effective start, from the audited CSV.

    `client_pulse_start_reconciliation.csv` is the existing audit of
    `start_model["effectiveStartDate"]` (§7.2 step 2). Reused rather than
    recomputed: a second derivation of the same quantity is a second thing to
    keep in step, and this one is already reconciled.
    """
    out = {}
    p = path or paths.CLIENT_PULSE_START_RECONCILIATION_CSV
    if not p.exists():
        return out
    with open(p, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            eff = _as_date(row.get("Effective start"))
            if eff:
                out[row.get("Client Pulse key", "")] = eff
    return out


def load_attributed_actuals(path=None) -> tuple:
    """Attributed actuals, joined on the allocation engine's OWN row linkage.

    THE DEFECT THIS REPLACES, stated exactly. The previous implementation
    RECONSTRUCTED the allocation's join key from the raw commitment row. That
    is unsound for one reason, which produces several symptoms: the allocation
    CSV is keyed in the ENGINE'S CANONICAL NAMESPACE -- standardized client
    names and canonicalized program buckets -- while the commitments file
    carries the SOURCE'S RAW NAMESPACE. Reconstructing the key means
    re-deriving the engine's canonicalization from outside it, and any
    divergence silently yields `attributed = 0`, which reads as "this window
    delivered nothing" rather than as "the join missed".

    Measured across 144 windows, 970,572 attributed charts were lost, with
    only 84 windows joining at all:

        client STANDARDIZED   MEDICA_HP -> Medica Health Plans   29 windows
        client CASE                                               4 windows
        bucket CASE           Housecalls -> HOUSECALLS            4 windows
        bucket CANONICALIZED  SV -> Chart_Review                  2 windows

    The two `bucket CANONICALIZED` windows are Aetna's Gamma SV programme
    (137,341 charts), which is why Gamma appeared to attribute only 9,308 of
    262,190. That figure was an artefact of THIS defect, not a property of the
    allocation engine, which attributes 147,501.

    `Commitment_Row_IDs` is the engine's own back-reference to the commitment
    rows it consumed. Joining on it removes the whole class by construction:
    nothing outside the engine has to reproduce the engine's naming.

    ATTRIBUTION UNITS. One allocation row may cover several commitment rows --
    exactly one does (`125;129`, Elevance MRM IOA, 236,405 committed /
    122,877 attributed). Its attributed charts belong to the PAIR, not to
    either row, so summing per row double-counts by 122,877. Rather than
    splitting on an invented basis, the pair is carried as one ATTRIBUTION
    UNIT and To-Code is computed on the unit. That is exact arithmetic and
    needs no approved allocation basis (D-52). The two rows share identical
    dates, so they also share a proration share, and the combination is exact
    on the volume side too.

    Returns `(row_to_unit, unit_attributed)`.
    """
    row_to_unit, unit_attributed = {}, {}
    p = path or paths.COMMITMENT_ALLOCATION_CSV
    if not p.exists():
        return row_to_unit, unit_attributed
    with open(p, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            ids = tuple(sorted(
                t.strip() for t in
                (row.get("Commitment_Row_IDs") or "").replace(";", ",").split(",")
                if t.strip()))
            if not ids:
                continue
            unit_attributed[ids] = unit_attributed.get(ids, 0.0) + _as_float(
                row.get("Total_Attributed_Charts"))
            for rid in ids:
                row_to_unit[rid] = ids
    return row_to_unit, unit_attributed


def build_windows(rows=None, effective=None, attributed=None) -> list[dict]:
    """§7.2 steps 1-5, per commitment window, on BOTH start bases.

    Step 5 floors To-Code at zero PER ATTRIBUTION UNIT (VH decision, applied
    at the grain the attribution engine actually resolved): over-delivery on
    one unit never offsets another's deficit. The clamped surplus is carried
    and published separately, because `Σ To-Code` then exceeds
    `total committed − total produced` by exactly that amount, and two figures
    that cannot be reconciled read as an error.

    An attribution unit is normally one commitment window. Where the
    allocation engine resolved several commitment rows together it is that
    group, because its attributed charts belong to the group and splitting
    them would need an approved basis (see `load_attributed_actuals`).
    """
    rows = load_commitment_rows() if rows is None else rows
    effective = load_effective_starts() if effective is None else effective
    if attributed is None:
        row_to_unit, unit_attributed = load_attributed_actuals()
    else:
        row_to_unit, unit_attributed = attributed
    out = []
    for r in rows:
        k = _key(r["client"], r["source"], r["segment"], r["bucket"],
                 r["projectYearLabel"], r["review"], r["plannedStart"],
                 r["deadline"])
        eff_start = effective.get(k) or r["plannedStart"]
        unit = row_to_unit.get(str(r["row"]), (str(r["row"]),))
        row = dict(r)
        row["key"] = k
        row["attributionUnit"] = unit
        row["attributionUnitSize"] = len(unit)
        row["effectiveStart"] = eff_start
        row["effectiveStartSource"] = (
            "ACTUALS_DERIVED" if effective.get(k) else "PLANNED_FALLBACK")
        # Unit-level, therefore SHARED across the unit's rows and NOT additive
        # across them. Aggregation goes through `consolidate`, which sums each
        # unit once.
        row["attributedActuals"] = unit_attributed.get(unit, 0.0)
        for basis, start in ((BASIS_PLANNED, r["plannedStart"]),
                             (BASIS_EFFECTIVE, eff_start)):
            share, before, total, reason = elapsed_share(start, r["deadline"])
            row[f"{basis}Reason"] = reason
            row[f"{basis}Start"] = start
            row[f"{basis}WorkingDaysBeforeCutoff"] = before
            row[f"{basis}WorkingDaysTotal"] = total
            row[f"{basis}WorkingDaysAfterCutoff"] = (
                None if total is None else total - before)
            row[f"{basis}Share"] = share
            row[f"{basis}ProratedCommitment"] = (
                None if reason else r["volume"] * share)
        out.append(row)

    # To-Code is resolved at UNIT grain, then written back onto every member
    # row so a reader of one row still sees the figure that governs it. The
    # value is SHARED, never summed across a unit's rows.
    for basis in (BASIS_PLANNED, BASIS_EFFECTIVE):
        by_unit = {}
        for w in out:
            if w[f"{basis}Reason"]:
                continue
            u = by_unit.setdefault(w["attributionUnit"],
                                   {"pro": 0.0, "act": w["attributedActuals"]})
            u["pro"] += w[f"{basis}ProratedCommitment"]
        for w in out:
            if w[f"{basis}Reason"]:
                w[f"{basis}ToCode"] = None
                w[f"{basis}ClampedSurplus"] = None
                continue
            u = by_unit[w["attributionUnit"]]
            raw = u["pro"] - u["act"]
            w[f"{basis}UnitProratedCommitment"] = u["pro"]
            w[f"{basis}ToCode"] = max(raw, 0.0)
            w[f"{basis}ClampedSurplus"] = -raw if raw < 0 else 0.0
    return out


def consolidate(windows, basis: str = BASIS_PLANNED) -> dict:
    """§7.2 step 4 — by Source, and by (Source, Work_Function).

    Work function is kept SEPARATE rather than summed into the coding lane.
    Per VH ruling R2(b): `CY26_CPH_Goals.xlsx` carries no `Work_Function`
    column and `filtered_actuals.csv` carries no work-function dimension, so
    NO planned or observed rate exists for `Informed_Audit` in any source.
    (Both halves of that premise were later withdrawn: an observed rate is
    derivable from `Coding_Type`, and the goals workbook authors type-specific
    Informed_Audit rows that `informed_audit_lane` now reads through the
    Capacity Needed lane, D-112. The separation of the work function below
    still stands, for the reason given in `derived_coding_base`.)
    Putting its 114,677 charts through the coding CPH asserts an audit chart
    costs the same coder-hour as a coding chart: +0.71% at portfolio level but
    +83.6% on the Gamma lane (137,126 -> 251,803) -- immaterial in the headline
    and near-doubling exactly where someone would act on it.

    The required treatment is §7.4's NPI/N&U pattern: carry the volume, derive
    at the coding rate, and STATE ON THE SURFACE that it has no contracted rate
    basis. Never fold it silently into the coding lane; never invent a rate. If
    the disclosure cannot render, the lane is Cannot Evaluate. The underlying
    Calculation Gap -- a source-wide rate applied to heterogeneous demand,
    `CAPACITY_SEMANTIC_ARCHITECTURE.md` §F -- is recorded against CAP-WP4 and
    is NOT fixed here.
    """
    by_source, by_sw, excluded, no_dates = {}, {}, [], []
    for w in windows:
        reason = w.get(f"{basis}Reason")
        if reason == NO_USABLE_DATES:
            no_dates.append(w)
            continue
        if reason == STARTS_AFTER_CUTOFF:
            excluded.append(w)
            continue
        for bucket, key in ((by_source, w["source"]),
                            (by_sw, (w["source"], w["workFunction"]))):
            agg = bucket.setdefault(key, {
                "proratedCommitment": 0.0, "attributedActuals": 0.0,
                "toCode": 0.0, "clampedSurplus": 0.0, "windows": 0,
                "_units": set()})
            # Prorated commitment is a WINDOW-level quantity and is additive.
            agg["proratedCommitment"] += w[f"{basis}ProratedCommitment"]
            agg["windows"] += 1
            # Attribution, To-Code and clamped surplus are UNIT-level and
            # SHARED across a unit's rows. Counting them per row would
            # double-count the one multi-row unit by 122,877 charts.
            if w["attributionUnit"] not in agg["_units"]:
                agg["_units"].add(w["attributionUnit"])
                agg["attributedActuals"] += w["attributedActuals"]
                agg["toCode"] += w[f"{basis}ToCode"]
                agg["clampedSurplus"] += w[f"{basis}ClampedSurplus"]
    for _b in (by_source, by_sw):
        for _v in _b.values():
            _v["units"] = len(_v.pop("_units"))
    coding = sum(v["proratedCommitment"] for k, v in by_sw.items()
                 if k[1] == "Coding")
    audit = sum(v["proratedCommitment"] for k, v in by_sw.items()
                if k[1] == "Informed_Audit")
    return {
        "basis": basis,
        "cutoff": CUTOFF.isoformat(),
        "bySource": by_source,
        "bySourceWorkFunction": by_sw,
        "codingOnly": coding,
        "codingPlusInformedAudit": coding + audit,
        "informedAudit": audit,
        "total": sum(v["proratedCommitment"] for v in by_source.values()),
        "toCodeTotal": sum(v["toCode"] for v in by_source.values()),
        "clampedSurplusTotal": sum(v["clampedSurplus"]
                                   for v in by_source.values()),
        "attributedActualsTotal": sum(v["attributedActuals"]
                                      for v in by_source.values()),
        # Reported explicitly, never silently defaulted (§7.7).
        "rowsWithoutUsableDates": no_dates,
        "windowsStartingAfterCutoff": excluded,
    }


# --------------------------------------------------------------------------
# The commitments source guard — R3, 2026-08-03
# --------------------------------------------------------------------------
# The run-1 guard asserted the workbook hashed to a pinned CONTAINER value. It
# would have halted this run on VH's own legitimate correction — removing the
# five live Excel formulas — and, because CAP-OBS-003 had been ruled "sync
# noise, discard", the discard ruling would then have been applied to a real
# fix. The guard was watching the container when the guarantee is about the
# data.
#
# Three distinct container hashes in two days, on a file whose DATA changed
# once, is the measurement that settles it: every OneDrive save rewrites the
# zip. So this hashes the PARSED CELL VALUES instead. A real edit still fails
# it; a re-zip does not.
#
# RECORDED, NOT FIXED HERE: `Source_SHA256` (`_baseline_capture_v3.py:1113`)
# byte-hashes the same container, `_cap_capture_identity_test.py:261` compares
# it against `read_bytes()`, and `Sources` sits inside
# `Capture_ID_Preimage_Fields` — so the Capture_ID is a function of zip bytes
# and moves on every save. That is this same defect one level up. Changing it
# touches the capture-identity contract and the preimage field list, which
# belongs with the baseline control architecture in R-M2, not here.
CONTENT_HASH_VERSION = "CAP-WP2-CONTENT-1.0"


def commitments_content_hash(path=None) -> str:
    """A hash over the workbook's parsed VALUES, stable across re-zipping.

    Every sheet, every populated cell, addressed by (sheet, row, column) so a
    moved value is a different hash. Read with `data_only=True`, which is what
    makes this survive the formula-to-literal correction: the cached value and
    the literal that replaced it are the same number, so the content hash is
    unchanged by that edit while the container hash moved.

    Floats are formatted to a fixed 6 places rather than repr'd. `repr()` of a
    float is platform- and version-sensitive at the last digit, which would
    make this guard fail for the same reason the container hash does — a
    representation change with no data change.
    """
    import hashlib
    from openpyxl import load_workbook
    wb = load_workbook(path or paths.COMMITMENTS_XLSX,
                       read_only=True, data_only=True)
    h = hashlib.sha256()
    h.update(CONTENT_HASH_VERSION.encode())
    for sheet in wb.sheetnames:
        h.update(f"\x00SHEET\x00{sheet}".encode())
        for r, row in enumerate(wb[sheet].iter_rows(values_only=True), 1):
            for c, v in enumerate(row, 1):
                if v is None or v == "":
                    continue
                if isinstance(v, bool):
                    t, s = "b", str(v)
                elif isinstance(v, float):
                    t, s = "f", f"{v:.6f}"
                elif isinstance(v, int):
                    t, s = "i", str(v)
                elif isinstance(v, (date, datetime)):
                    t, s = "d", _as_date(v).isoformat()
                else:
                    t, s = "s", str(v)
                h.update(f"\x00{r}\x00{c}\x00{t}\x00{s}".encode())
    return h.hexdigest()


# --------------------------------------------------------------------------
# §7.3 — the proration assumption, named on every surface
# --------------------------------------------------------------------------
#: The label every surface stating a calendar-year prorated figure must carry.
#: An unnamed assumption becomes a fact, and this one is known to be false in
#: detail: the goal curve alone runs 895,574 in February against 1,849,962 in
#: November, and the entire Pulse pace-versus-time machinery exists because
#: delivery diverges from elapsed time.
PRORATION_ASSUMPTION_LABEL = "at even pace"
PRORATION_ASSUMPTION_NOTE = (
    "Commitment windows are prorated to 31 Dec 2026 AT EVEN PACE — the share "
    "of each window's working days falling on or before the cutoff. Volume is "
    "assumed to accrue evenly across a window; it does not, and ramp-up alone "
    "breaks that. This is an assumption, not a measurement.")

#: §7.3's stated mechanism, CORRECTED. VH ruling R1, 2026-08-03.
#:
#: §7.3 reads: "where the actuals-derived start is later than planned, the
#: window shortens, the elapsed share RISES, and To-Code RISES." The middle
#: clause is backwards, and the conclusion follows the middle clause.
#:
#: THE ALGEBRA. Share is WD(start->cutoff) / WD(start->deadline). Moving the
#: start later subtracts the SAME quantity from numerator and denominator.
#: Whenever the deadline sits beyond the cutoff the numerator is the smaller
#: term, so it loses proportionally more, and the share FALLS. It can only
#: fail to fall when the window already ends at or before the cutoff, where
#: the share is capped at 100% and cannot move.
#:
#: MEASURED, across all 40 windows whose effective start is later than
#: planned: 0 rose, 27 fell, 13 unchanged — and all 13 unchanged are exactly
#: the 100%-capped case the algebra predicts. Zero counterexamples.
SENSITIVITY_DIRECTION = (
    "later effective start -> shorter window -> elapsed share FALLS -> "
    "prorated commitment falls -> To-Code falls")
SENSITIVITY_NOTE = (
    "Where production actually began later than the planned start, the "
    "prorated commitment and To-Code both FALL. Share is working days to the "
    "cutoff divided by working days to the deadline; a later start subtracts "
    "equally from both, and the smaller numerator loses proportionally more. "
    "Measured across the 40 affected windows: 27 fell, 13 were already capped "
    "at 100%, none rose.")


def sensitivity_census(windows) -> dict:
    """The measured direction of the effective-start effect (R1).

    Published rather than asserted, because the specification asserted the
    opposite and was wrong. A future reader gets the counts, not a claim.
    """
    later = [w for w in windows
             if w["plannedStart"] and w["effectiveStart"]
             and w["effectiveStart"] > w["plannedStart"]]
    rose = fell = unchanged = capped = 0
    for w in later:
        p, e = w[f"{BASIS_PLANNED}Share"], w[f"{BASIS_EFFECTIVE}Share"]
        if p is None or e is None:
            continue
        if e > p:
            rose += 1
        elif e < p:
            fell += 1
        else:
            unchanged += 1
            if p == 1.0:
                capped += 1
    return {
        "windowsWithLaterEffectiveStart": len(later),
        "shareRose": rose, "shareFell": fell,
        "shareUnchanged": unchanged, "shareUnchangedAtCap": capped,
        "direction": SENSITIVITY_DIRECTION,
        # The specification's claim, kept so the correction stays traceable.
        "specStatedDirection": "elapsed share rises, To-Code rises",
        "specStatedDirectionHolds": rose > 0,
    }


#: §7.3's validation CSV. Every input to the proration is exposed so any row
#: recomputes by hand, and BOTH bases are published side by side.
VALIDATION_COLUMNS = (
    "Client", "Volume_Source", "Segment", "Program_Bucket", "Review_Type",
    "Work_Function",
    # Carried for READING only. Never scopes a horizon (§7.1a, gate CY.6).
    "Project_Year_Label_Reporting_Only",
    "Volume_Commitment",
    # Reference only. MUST NOT scale the commitment (§7.0).
    "Pct_Onshore_Reference_Only",
    "Planned_Start", "Effective_Start", "Effective_Start_Source",
    "Completion_Deadline",
    "Planned_Working_Days_To_Cutoff", "Planned_Working_Days_After_Cutoff",
    "Planned_Working_Days_Total", "Planned_Elapsed_Share",
    "Planned_Prorated_Commitment",
    "Effective_Working_Days_To_Cutoff", "Effective_Working_Days_After_Cutoff",
    "Effective_Working_Days_Total", "Effective_Elapsed_Share",
    "Effective_Prorated_Commitment",
    "Attributed_Actual_Charts",
    "Planned_To_Code", "Planned_Clamped_Surplus",
    "Effective_To_Code", "Effective_Clamped_Surplus",
    "Start_Basis_Sensitivity_Charts", "Start_Basis_Sensitivity_Direction",
    # The grain the allocation engine actually attributed to. Normally one
    # window; where several commitment rows were resolved together it is the
    # group, and To-Code is the GROUP's. Published so a multi-row unit still
    # recomputes by hand.
    "Attribution_Unit", "Attribution_Unit_Rows",
    "Scope_Status", "Proration_Assumption",
)


def _fmt(value, semantic="FRACTIONAL_COUNT"):
    if value is None:
        return ""
    if isinstance(value, (date, datetime)):
        return _as_date(value).isoformat()
    if isinstance(value, float):
        return f"{value:.6f}"
    return str(value)


def write_validation_csv(windows=None, path=None) -> int:
    """§7.3/§7.5 — one row per commitment window, ranked by variance.

    Ranked so the major drivers are readable without a pivot (§7.5). Excluded
    and date-less rows are still WRITTEN, carrying their reason in
    `Scope_Status` and empty numeric cells — a row dropped from the audit
    artifact is a row nobody can see was dropped (§7.7).
    """
    windows = build_windows() if windows is None else windows
    path = path or paths.CAPACITY_CALENDAR_YEAR_VALIDATION_CSV
    rows = []
    for w in windows:
        reason = w.get(f"{BASIS_PLANNED}Reason")
        p_pro = w.get(f"{BASIS_PLANNED}ProratedCommitment")
        e_pro = w.get(f"{BASIS_EFFECTIVE}ProratedCommitment")
        sens = (None if (p_pro is None or e_pro is None) else e_pro - p_pro)
        rows.append({
            "Client": w["client"], "Volume_Source": w["source"],
            "Segment": w["segment"], "Program_Bucket": w["bucket"],
            "Review_Type": w["review"], "Work_Function": w["workFunction"],
            "Project_Year_Label_Reporting_Only": w["projectYearLabel"],
            "Volume_Commitment": _fmt(w["volume"]),
            "Pct_Onshore_Reference_Only": _fmt(w["pctOnshoreReference"]),
            "Planned_Start": _fmt(w["plannedStart"]),
            "Effective_Start": _fmt(w["effectiveStart"]),
            "Effective_Start_Source": w["effectiveStartSource"],
            "Completion_Deadline": _fmt(w["deadline"]),
            "Planned_Working_Days_To_Cutoff":
                _fmt(w.get(f"{BASIS_PLANNED}WorkingDaysBeforeCutoff")),
            "Planned_Working_Days_After_Cutoff":
                _fmt(w.get(f"{BASIS_PLANNED}WorkingDaysAfterCutoff")),
            "Planned_Working_Days_Total":
                _fmt(w.get(f"{BASIS_PLANNED}WorkingDaysTotal")),
            "Planned_Elapsed_Share": _fmt(w.get(f"{BASIS_PLANNED}Share")),
            "Planned_Prorated_Commitment": _fmt(p_pro),
            "Effective_Working_Days_To_Cutoff":
                _fmt(w.get(f"{BASIS_EFFECTIVE}WorkingDaysBeforeCutoff")),
            "Effective_Working_Days_After_Cutoff":
                _fmt(w.get(f"{BASIS_EFFECTIVE}WorkingDaysAfterCutoff")),
            "Effective_Working_Days_Total":
                _fmt(w.get(f"{BASIS_EFFECTIVE}WorkingDaysTotal")),
            "Effective_Elapsed_Share": _fmt(w.get(f"{BASIS_EFFECTIVE}Share")),
            "Effective_Prorated_Commitment": _fmt(e_pro),
            "Attributed_Actual_Charts": _fmt(w["attributedActuals"]),
            "Planned_To_Code": _fmt(w.get(f"{BASIS_PLANNED}ToCode")),
            "Planned_Clamped_Surplus":
                _fmt(w.get(f"{BASIS_PLANNED}ClampedSurplus")),
            "Effective_To_Code": _fmt(w.get(f"{BASIS_EFFECTIVE}ToCode")),
            "Effective_Clamped_Surplus":
                _fmt(w.get(f"{BASIS_EFFECTIVE}ClampedSurplus")),
            "Start_Basis_Sensitivity_Charts": _fmt(sens),
            "Start_Basis_Sensitivity_Direction": (
                "" if sens is None else
                "LOWER_ON_EFFECTIVE_START" if sens < 0 else
                "HIGHER_ON_EFFECTIVE_START" if sens > 0 else "UNCHANGED"),
            "Attribution_Unit": "+".join(w["attributionUnit"]),
            "Attribution_Unit_Rows": w["attributionUnitSize"],
            "Scope_Status": reason or "IN_SCOPE",
            "Proration_Assumption": PRORATION_ASSUMPTION_LABEL,
            "_rank": abs(p_pro) if p_pro is not None else -1.0,
        })
    rows.sort(key=_ranked_row_key)
    with open(path, "w", newline="", encoding="utf-8") as f:
        wtr = csv.DictWriter(f, fieldnames=list(VALIDATION_COLUMNS))
        wtr.writeheader()
        for r in rows:
            r.pop("_rank", None)
            wtr.writerow(r)
    return len(rows)


# --------------------------------------------------------------------------
# §7.4 — downstream lanes: N&U, PercentQA, NPI
# --------------------------------------------------------------------------
#: A stream's contracted basis EXISTS or it does not, and that is a measured
#: fact about the source, not a modelling choice. Measured against the
#: authorized commitments state, 2026-08-03:
#:
#:   PercentQA  EXISTS   — every row with `QA_Type == 'PercentQA'` carries
#:                         the same authored `PercentQA_Pct` rate.
#:   NPI        ABSENT   — `NPI_Flag` is Y/N/null (24/113/7). A FLAG, not a
#:                         rate. Nothing in the file says how much NPI work a
#:                         chart generates.
#:   N&U        ABSENT   — 104 rows, and no percentage column exists anywhere
#:                         in the sheet for it.
#:
#: Where the contracted basis is absent the lane shows the OBSERVED ratio and
#: MUST state on the surface that no contracted counterpart exists. Presenting
#: an observed ratio where a reader expects a contracted one is the failure
#: this constant exists to make impossible: the disclosure travels with the
#: number instead of living in a footnote someone can drop.
NO_CONTRACTED_BASIS = "NO_CONTRACTED_BASIS"
CONTRACTED_BASIS_PRESENT = "CONTRACTED_BASIS_PRESENT"

#: Reason text rendered on any lane whose contracted basis is absent.
NO_CONTRACTED_BASIS_NOTE = {
    "NPI": ("No contracted NPI rate exists. `NPI_Flag` marks a commitment as "
            "in or out of scope (Y/N); it states no rate. The figure shown is "
            "the OBSERVED conversion from actuals."),
    "N&U": ("No contracted N&U rate exists — the commitments file carries no "
            "N&U percentage column. The figure shown is the OBSERVED "
            "conversion from actuals."),
}

def observed_ratio_attribution_note(attribution=None) -> str:
    """Current §7.6 attribution caveat for every observed downstream rate.

    The previous sentence pinned 822,575 / 9.9% in production code. A source
    refresh moved the reconciliation while the dashboard kept publishing the
    old caveat. Read the governed reconciliation instead; if it is absent,
    disclose that state rather than substituting a remembered percentage.
    """
    attribution = attribution_status() if attribution is None else attribution
    share = attribution.get("unattributedShare")
    units = attribution.get("unattributedCharts")
    if share is None or units is None:
        return (
            "Observed conversion ratios are computed on actuals, but the "
            "current attribution gap cannot be evaluated because the "
            "allocation reconciliation is unavailable or not measurable.")
    return (
        "Observed conversion ratios are computed on actuals, of which "
        f"{units:,.0f} charts ({share:.1%}) are not attributed to any "
        "commitment window. The ratio inherits that gap.")


def contracted_basis(rows=None) -> dict:
    """Per-stream contracted basis, MEASURED from the source rather than named.

    Returns the rate where the file states one and `NO_CONTRACTED_BASIS`
    where it does not, with the evidence that settled it. Derived every run,
    so a source refresh that adds an N&U percentage column stops the "no
    contracted counterpart" disclosure from being published as fact.
    """
    rows = load_commitment_rows() if rows is None else rows
    pq_rows = [r for r in rows if r["qaType"] == "PercentQA"]
    pq_rates = {r["percentQaPct"] for r in pq_rows
                if r["percentQaPct"] not in (None, "")}
    rated = [r for r in rows if r["percentQaPct"] not in (None, "")]
    npi_values = {str(r["npiFlag"]) for r in rows}
    return {
        "PercentQA": {
            "status": (CONTRACTED_BASIS_PRESENT
                       if len(pq_rates) == 1 and len(rated) == len(pq_rows)
                       else NO_CONTRACTED_BASIS),
            "rate": (next(iter(pq_rates)) if len(pq_rates) == 1 else None),
            "rowsWithQaType": len(pq_rows),
            "rowsCarryingRate": len(rated),
            "evidence": (f"{len(rated)} row(s) carry PercentQA_Pct, and they "
                         f"are exactly the {len(pq_rows)} row(s) with "
                         f"QA_Type == 'PercentQA'"),
        },
        "NPI": {
            "status": NO_CONTRACTED_BASIS, "rate": None,
            "evidence": (f"NPI_Flag takes values {sorted(npi_values)} — a "
                         f"scope flag, not a rate"),
            "note": NO_CONTRACTED_BASIS_NOTE["NPI"],
        },
        "N&U": {
            "status": NO_CONTRACTED_BASIS, "rate": None,
            "rowsWithQaType": sum(1 for r in rows if r["qaType"] == "N&U"),
            "evidence": ("no N&U percentage column exists in the commitments "
                         "sheet"),
            "note": NO_CONTRACTED_BASIS_NOTE["N&U"],
        },
    }


#: An observed lane that cannot be resolved says so. It never falls back to
#: the contracted rate, and it never falls back to zero: a zero downstream
#: demand is a claim that no downstream work is generated, which is a
#: different statement from "we could not measure the conversion".
OBSERVED_CANNOT_EVALUATE = "CANNOT_EVALUATE"
OBSERVED_RESOLVED = "RESOLVED"

#: §7.4's own rule, restated here because this module applies it: an observed
#: conversion at or above 1.0 means one chart of coding generated a chart or
#: more of downstream work, which is a cohort/denominator artifact rather than
#: an observation. `og_ratios` already refuses it; so does this.
OBSERVED_RATIO_REFUSAL_CEILING = 1.0


#: COHORT MATURITY — a downstream ratio may only be compared to a contract
#: within a cohort whose downstream work has actually happened.
#:
#: THE DEFECT THIS PREVENTS, measured. The portfolio-aggregate PercentQA ratio
#: read 1.93% against a 10% contract, which published to a leader reads as an
#: 80% compliance failure. It is not happening. Per cohort:
#:
#:     Chart_Review 2025   142,848 / 1,400,359 = 10.20%   drift  +0.2 pp
#:     Chart_Review 2026     2,883 / 4,265,829 =  0.07%   drift  -9.93 pp
#:     IOA          2026       321 /   819,666 =  0.04%   drift  -9.96 pp
#:
#: On the MATURE cohort PercentQA runs at 10.2% — dead on the contract. The
#: 2026 cohort reads near zero because downstream QA LAGS coding: the charts
#: are coded and not yet QA'd. Blending them puts a numerator from one
#: population over a denominator from another.
#:
#: THIS IS THE THIRD COMPARISON OF THAT SHAPE this programme has nearly
#: published — §7.5's retracted "12.4% unbacked" (a Project_Year artifact),
#: §7.7's retracted "Gamma over-delivers 1.9x" (total production against
#: coding-only commitment), and this. All three are a numerator and a
#: denominator drawn from different populations, and all three looked
#: entirely reasonable on the surface.
#:
#: THE PATTERN IS REUSED, NOT REINVENTED. `quality_radar` already governs this
#: idea: QR-D05 is unresolved, so the latest observed period is PROVISIONAL
#: and excluded from any official movement claim while earlier periods are
#: ELIGIBLE_UNCONFIRMED. The same two states and the same rule apply here.
COHORT_PROVISIONAL = "PROVISIONAL"
COHORT_ELIGIBLE_UNCONFIRMED = "ELIGIBLE_UNCONFIRMED"

#: A cohort is PROVISIONAL while its downstream conversion is still
#: accumulating. Measured rather than assumed: the observed ratio must reach a
#: usable fraction of the contracted rate before a drift against that contract
#: means anything. Below it, the number describes QA LAG, not compliance.
#: PENDING VH REVIEW — an INVENTED CONSTANT, not an authorized one. It
#: separates the mature 10.20% cohort from the 0.07% one correctly, and
#: nothing authorizes 0.5 specifically. Same standing `FRESH_MED_DAYS` had
#: before VH reviewed it: in use, load-bearing, and recorded as unratified so
#: it is reviewed deliberately rather than inherited by silence. Gate CY.27e
#: asserts this note is still here.
COHORT_MATURITY_FLOOR = 0.5

#: The active cohort is never blended with a closed one, and the aggregate
#: across cohorts is not published at all.
BLENDED_COHORT_REFUSED = (
    "A single ratio across cohorts at different maturities is not published: "
    "the numerator and denominator come from different populations. Drift is "
    "reported per cohort, with each cohort's maturity stated.")


def cohort_maturity(ratio, planned_rate) -> str:
    """PROVISIONAL while the conversion is still accumulating."""
    if planned_rate in (None, 0) or ratio is None:
        return COHORT_PROVISIONAL
    return (COHORT_ELIGIBLE_UNCONFIRMED
            if ratio >= planned_rate * COHORT_MATURITY_FLOOR
            else COHORT_PROVISIONAL)


def observed_ratios(engine=None) -> dict:
    """§7.4 — the OBSERVED side of each downstream lane.

    Stage 4 built the contracted side only. §7.4's requirement is *show both
    where both exist*, and a lane that publishes one side while the reader
    expects two is the failure `NO_CONTRACTED_BASIS` was introduced to
    prevent — in the other direction.

    This REUSES `og_ratios` rather than re-deriving a conversion: the same
    feed-aligned numerators and denominators, the same
    `CONFIDENCE_FLOOR_CHARTS`, the same `_score_confidence`, the same
    `PERCENTQA_PLANNED_RATIO`. A second conversion implementation would be a
    second answer, and two downstream numbers that disagree is the failure
    §4.2 was written to prevent.

    The grain is the PORTFOLIO, because the lane it feeds is a calendar-year
    portfolio lane. It is the volume-weighted aggregate of the engine's own
    stable bucket backbone — Σ numerator ÷ Σ denominator over that stream's
    backbone cells — not a mean of ratios, which would weight a thin cell
    equally with a heavy one.
    """
    import og_ratios
    if engine is None:
        try:
            import client_mapping
            mapping = client_mapping.load_mapping(paths.CLIENT_MAPPING_CSV)
            gamma = og_ratios.load_gamma_streams(paths.DAILY_GAMMA_CSV, mapping)
            with open(paths.DAILY_ONSHORE_CSV, newline="",
                      encoding="utf-8-sig") as f:
                actuals = list(csv.DictReader(f))
            today = max((r["statusDate"] for r in gamma if r["statusDate"]),
                        default="")
            engine = og_ratios.build_ratio_engine(actuals, gamma, today)
        except Exception as exc:                       # pragma: no cover
            engine = None
            _unavailable = f"{type(exc).__name__}: {exc}"
        else:
            _unavailable = None
    else:
        _unavailable = None

    out = {}
    for stream in og_ratios.STREAMS:
        if engine is None:
            out[stream] = {
                "status": OBSERVED_CANNOT_EVALUATE,
                "ratio": None, "numerator": None, "denominator": None,
                "confidence": "cannot_evaluate", "matchLevel": None,
                "feedMax": None, "stalenessDays": None,
                "reason": f"ratio engine unavailable ({_unavailable})",
                "methodology": og_ratios.TRAILING_NOTE,
                "cohorts": [], "matureCohorts": [],
                "demandRatio": None, "demandRatioScope": [],
                "demandBasis": OBSERVED_CANNOT_EVALUATE,
                "demandReason": "Cannot Evaluate — no ratio engine",
                "blendedDriftRefusal": BLENDED_COHORT_REFUSED,
            }
            continue
        cells = [(k, v) for k, v in engine["bucketRatio"].items()
                 if k[0] == stream]
        num = sum(v["num"] for _, v in cells)
        den = sum(v["den"] for _, v in cells)
        feed = engine["feedMax"].get(stream)
        stale = (og_ratios._days_between(engine["todayStr"], feed)
                 if feed else None)
        if den <= 0 or not cells:
            out[stream] = {
                "status": OBSERVED_CANNOT_EVALUATE,
                "ratio": None, "numerator": num, "denominator": den,
                "confidence": "cannot_evaluate", "matchLevel": "L2",
                "feedMax": feed, "stalenessDays": stale,
                "reason": ("no feed-aligned denominator exists for this "
                           "stream"),
                "methodology": og_ratios.TRAILING_NOTE,
                "cohorts": [], "matureCohorts": [],
                "demandRatio": None, "demandRatioScope": [],
                "demandBasis": OBSERVED_CANNOT_EVALUATE,
                "demandReason": ("Cannot Evaluate — no feed-aligned "
                                 "denominator"),
                "blendedDriftRefusal": BLENDED_COHORT_REFUSED,
            }
            continue
        ratio = num / den
        conf, notes = og_ratios._score_confidence(
            den, stale if stale is not None else 9999, ratio, "L2")
        refused = ratio >= OBSERVED_RATIO_REFUSAL_CEILING
        # PER-COHORT, always. The aggregate above is still computed because
        # the DEMAND lane needs a portfolio conversion, but no drift is ever
        # taken against it — see `driftPublishable` below.
        planned = (og_ratios.PERCENTQA_PLANNED_RATIO
                   if stream == "PercentQA" else None)
        cohorts = []
        for (_st, _bucket, _py), v in sorted(cells):
            c_ratio = (v["num"] / v["den"]) if v["den"] else None
            c_state = cohort_maturity(c_ratio, planned)
            cohorts.append({
                "programBucket": _bucket,
                "projectYear": _py,
                "numerator": v["num"],
                "denominator": v["den"],
                "ratio": c_ratio,
                "maturity": c_state,
                "officialDriftEligible":
                    c_state == COHORT_ELIGIBLE_UNCONFIRMED,
                # Drift is COMPUTED for every cohort and PUBLISHABLE only for
                # a mature one. Suppressing the number entirely would hide
                # the lag; publishing it as compliance would misstate it.
                "drift": ((c_ratio - planned)
                          if planned is not None and c_ratio is not None
                          else None),
                "driftMeaning": (
                    None if planned is None else
                    "drift against the contracted rate"
                    if c_state == COHORT_ELIGIBLE_UNCONFIRMED else
                    "NOT a compliance figure — downstream QA lags coding, so "
                    "this cohort's conversion is still accumulating"),
            })
        mature = [c for c in cohorts if c["officialDriftEligible"]]
        # THE MATURE-COHORT RATIO, for EVERY stream — not just the one with a
        # contract. Volume-weighted WITHIN the mature set, so two mature
        # cohorts combine legitimately and a thin one does not outvote a heavy
        # one. This is the single figure both DRIFT and DEMAND resolve
        # through; computing it once is what keeps them from diverging.
        _m_num = sum(c["numerator"] for c in mature)
        _m_den = sum(c["denominator"] for c in mature)
        mature_ratio = (_m_num / _m_den) if _m_den else None
        entry = {
            "status": (OBSERVED_CANNOT_EVALUATE
                       if refused or conf == "cannot_evaluate"
                       else OBSERVED_RESOLVED),
            "ratio": ratio,
            "numerator": num,
            "denominator": den,
            "cells": len(cells),
            "confidence": conf,
            "matchLevel": "L2",
            "feedMax": feed,
            "stalenessDays": stale,
            "notes": list(notes),
            "methodology": og_ratios.TRAILING_NOTE,
            "reason": ("observed conversion >= 1.0 — a cohort/denominator "
                       "artifact, not an observation" if refused
                       else "confidence resolves to cannot_evaluate"
                       if conf == "cannot_evaluate" else None),
        }
        entry["cohorts"] = cohorts
        entry["matureCohorts"] = [
            f"{c['programBucket']} {c['projectYear']}" for c in mature]
        entry["blendedDriftRefusal"] = BLENDED_COHORT_REFUSED
        # THE DEMAND BASIS. Same rule as drift, one field over: demand is
        # sized on the MATURE cohorts' conversion, never on the cross-cohort
        # blend. The blend mixes a cohort whose downstream work has happened
        # with one whose has not, so it measures QA LAG as well as conversion
        # — and sizing demand from it is the same defect the drift already
        # refuses, running in whichever direction the lag happens to push.
        #
        # Where NO cohort is mature the lane is Cannot Evaluate on demand.
        # Never the blend, and never zero: zero claims no downstream work is
        # generated, which is a different statement.
        entry["demandRatio"] = mature_ratio
        entry["demandRatioScope"] = entry["matureCohorts"]
        entry["demandBasis"] = ("MATURE_COHORTS" if mature_ratio is not None
                                else OBSERVED_CANNOT_EVALUATE)
        entry["demandReason"] = (
            None if mature_ratio is not None else
            "Cannot Evaluate — no cohort clears the maturity floor, so no "
            "conversion here is free of downstream QA lag. For a stream with "
            "no contracted rate the floor cannot be evaluated at all, which "
            "is an ABSENT reference rather than a measured immaturity.")
        if stream == "PercentQA":
            # Rate-against-rate is like-for-like ONLY within a cohort. The
            # blended drift is deliberately absent rather than computed and
            # captioned: a number on a card is read, and its caption is not.
            entry["ratioPlanned"] = og_ratios.PERCENTQA_PLANNED_RATIO
            entry["blendedRatio"] = ratio
            entry["drift"] = None
            entry["driftPublishable"] = bool(mature)
            if mature:
                # Drift and demand resolve through the SAME mature-cohort
                # ratio computed above. Two computations of one figure is how
                # they drift apart.
                entry["driftCohortScope"] = entry["matureCohorts"]
                entry["driftObservedRatio"] = mature_ratio
                entry["drift"] = (mature_ratio - entry["ratioPlanned"]
                                  if mature_ratio is not None else None)
                entry["driftReason"] = None
            else:
                entry["driftCohortScope"] = []
                entry["driftObservedRatio"] = None
                entry["driftReason"] = (
                    "Cannot Evaluate — every cohort is still accumulating "
                    "downstream QA, so no cohort supports a comparison "
                    "against the contracted rate.")
        out[stream] = entry
    return out


def downstream_demand(windows=None, basis: str = BASIS_PLANNED,
                      engine=None) -> dict:
    """§7.4 — downstream demand derived from the PRORATED coding figure.

    THE HARD DEPENDENCY, and the reason this function exists rather than the
    downstream engine being left to find its own base: when coding To-Code is
    prorated to 12/31, downstream demand must derive from THAT prorated
    figure. Deriving it from full-season coding while coding itself is
    prorated overstates downstream silently — silently because both numbers
    look individually reasonable and nothing in either one says which base it
    used. `codingBase` is returned alongside every figure so the dependency is
    checkable rather than trusted, and gate CY.14b asserts it.

    Informed_Audit is NOT part of the coding base — but NOT for R2(b)'s
    reason, which is retracted. An observed rate does exist (5.02 CPH, from
    `Coding_Type` in the actuals). It is excluded because it is a different
    work function with a different rate, so putting it through a
    coding-derived conversion would be wrong arithmetic rather than an
    ungoverned inference. Its To-Code is in any case zero: production equals
    commitment to the chart.
    """
    windows = build_windows() if windows is None else windows
    contracted = contracted_basis()
    observed = observed_ratios(engine)
    attribution_note = observed_ratio_attribution_note()
    coding_to_code = 0.0
    pq_to_code = 0.0
    for w in windows:
        if w.get(f"{basis}Reason") or w["workFunction"] != "Coding":
            continue
        tc = w[f"{basis}ToCode"]
        coding_to_code += tc
        if w["qaType"] == "PercentQA":
            pq_to_code += tc

    def _observed_block(stream, base_charts):
        """The observed half of a lane, with its own base stated.

        `observedBaseCharts` is carried separately from `contractedBaseCharts`
        ON PURPOSE. The contracted rate applies only to the rows that carry
        it; the observed conversion is measured across all coding production
        and therefore applies to all prorated coding To-Code. The two demand
        figures are on DIFFERENT BASES and are not each other's alternative —
        `demandBasesComparable` says so rather than leaving a reader to
        assume. What IS comparable is rate against rate, which is `drift`.
        """
        o = observed[stream]
        resolved = o["status"] == OBSERVED_RESOLVED
        return {
            "observedStatus": o["status"],
            "observedRatio": o["ratio"] if resolved else None,
            "observedNumerator": o["numerator"],
            "observedDenominator": o["denominator"],
            "observedConfidence": o["confidence"],
            "observedMatchLevel": o["matchLevel"],
            "observedFeedMax": o["feedMax"],
            "observedStalenessDays": o["stalenessDays"],
            "observedMethodology": o["methodology"],
            "observedReason": o["reason"],
            "observedBaseCharts": base_charts,
            # DEMAND USES THE MATURE-COHORT RATIO, never `o["ratio"]` (the
            # cross-cohort blend). Absent a mature cohort the lane publishes
            # no demand at all — the mirror of what the drift already does.
            "observedDemandRatio": o["demandRatio"],
            "observedDemandBasis": o["demandBasis"],
            "observedDemandScope": o["demandRatioScope"],
            "observedDemandReason": o["demandReason"],
            "observedDemand": (base_charts * o["demandRatio"]
                               if resolved and o["demandRatio"] is not None
                               else None),
            # §7.4: the observed side is computed on actuals, and the
            # attribution gap travels with it.
            "observedAttributionDisclosure": attribution_note,
        }

    lanes = {}
    pq = contracted["PercentQA"]
    pq_obs = observed["PercentQA"]
    lanes["PercentQA"] = {
        "contractedStatus": pq["status"],
        "contractedRate": pq["rate"],
        # Applied ONLY to the rows that actually carry the rate, never to
        # sibling-source volume: a source's requirement never applies to
        # another source's charts.
        "contractedBaseCharts": pq_to_code,
        "contractedDemand": (pq_to_code * pq["rate"]
                             if pq["rate"] is not None else None),
        "codingBase": coding_to_code,
        "basis": basis,
        "note": None,
        # BOTH SIDES EXIST HERE — this is the only lane where they do.
        "bothSidesPublished": True,
        # Drift is published ONLY from cohorts mature enough to support the
        # comparison. A blended cross-cohort drift is refused outright.
        "rateDrift": (pq_obs.get("drift")
                      if pq_obs["status"] == OBSERVED_RESOLVED
                      and pq_obs.get("driftPublishable") else None),
        "rateDriftCohortScope": pq_obs.get("driftCohortScope") or [],
        "rateDriftObservedRatio": pq_obs.get("driftObservedRatio"),
        "rateDriftReason": pq_obs.get("driftReason"),
        "cohorts": pq_obs.get("cohorts") or [],
        "blendedDriftRefusal": BLENDED_COHORT_REFUSED,
        "demandBasesComparable": False,
        "demandBasesNote": (
            "The contracted demand applies the 0.1 sampling rate to the "
            f"{pq_to_code:,.0f} prorated charts on the "
            f"{pq['rowsCarryingRate']} commitment rows "
            "that carry it. The observed demand applies the measured "
            "conversion to all prorated coding To-Code. Different bases — "
            "compare the RATES, not the two demand figures."),
        **_observed_block("PercentQA", coding_to_code),
    }
    for stream in ("NPI", "N&U"):
        lanes[stream] = {
            "contractedStatus": NO_CONTRACTED_BASIS,
            "contractedRate": None,
            "contractedDemand": None,
            "contractedBaseCharts": None,
            "codingBase": coding_to_code,
            "basis": basis,
            "note": NO_CONTRACTED_BASIS_NOTE[stream],
            # OBSERVED ONLY. The surface must say so — see the gate on
            # `bothSidesPublished` being False alongside a non-null note.
            "bothSidesPublished": False,
            "rateDrift": None,
            "rateDriftCohortScope": [],
            "rateDriftObservedRatio": None,
            "rateDriftReason": None,
            "cohorts": observed[stream].get("cohorts") or [],
            "blendedDriftRefusal": BLENDED_COHORT_REFUSED,
            "demandBasesComparable": None,
            "demandBasesNote": None,
            **_observed_block(stream, coding_to_code),
        }
    return {
        "basis": basis,
        "codingToCodeProrated": coding_to_code,
        "prorationAssumption": PRORATION_ASSUMPTION_LABEL,
        "observedRatioDisclosure": attribution_note,
        "contracted": contracted,
        "observed": observed,
        "lanes": lanes,
    }


# --------------------------------------------------------------------------
# THE WORK-FUNCTION DIMENSION — the attribution join defect
# --------------------------------------------------------------------------
# `commitment_allocation.csv` joins on Client · Source · Segment ·
# Program_Bucket · Project_Year · Start_Date · Completion_Deadline ·
# Review_Type. There is NO WORK-FUNCTION DIMENSION. Measured consequence on
# Gamma, the only source where the distinction is load-bearing:
#
#     Gamma production            262,190 charts
#     attributed by the join        9,308        3.5%
#     UNATTRIBUTED                252,882       96.5%
#
# So all three Informed_Audit windows read as wholly undelivered (114,677
# charts of phantom To-Code) while 114,677 charts of audit production sit in
# the actuals feed, and Aetna's 120,618-chart SV programme reads as 0%
# delivered while it is running at 113.9%.
#
# R2(b) OF THE RUN-2 SPECIFICATION IS RETRACTED. It concluded no rate existed for
# Informed_Audit because no column named `Work_Function` appears in the
# actuals. The dimension exists and is called `Coding_Type`. An observed rate
# was always derivable: 114,677 charts over 1,369,833 minutes = 5.02 CPH. The
# "no contracted rate basis / Cannot Evaluate" treatment rested on a false
# premise and is NOT implemented for this lane.

#: Actuals `Coding_Type` -> commitment work function. This module used to
#: carry its OWN copy of the allowlist. Two allowlists for one contract cannot
#: be kept in agreement by discipline, and the copy here had already drifted:
#: it lacked the `SLR_OS -> 2TARGET` alias entirely. The mapping now lives in
#: exactly one place, `coding_type.py`, which is gated independently against
#: the raw source vocabularies (CT.1-CT.13).
#:
#: DECLARED, never defaulted: `work_function_for` returns None for a value
#: that is not on the allowlist, because a silent pass-through would put audit
#: production into a coding lane — the exact defect this dimension exists to
#: fix.
#:
#: WHY THE NON-GAMMA VALUES ARE CLASSIFIABLE WITHOUT BUSINESS RULINGS ON EACH.
#: The work-function distinction is load-bearing ONLY where a source's
#: commitments carry more than one work function. Measured on the 2026-08
#: sources, by DERIVED work function:
#:
#:     MRM        {Coding}                    -> not load-bearing
#:     Episource  {Coding}                    -> not load-bearing
#:     Gamma      {Coding, Informed_Audit}    -> LOAD-BEARING
#:
#: MRM and Episource have NO Informed_Audit commitment, so their production
#: cannot attribute to an audit window whatever its `Coding_Type` is named.
#: Their classification is therefore DERIVED FROM THE COMMITMENT SIDE, not
#: guessed from the code's name — which matters, because nobody here knows
#: whether `L1 CR NLP- SPC` or `DataQ` is audit work in the business sense.
#:
#: That justification is SELF-INVALIDATING: gate CY.15b fails the moment any
#: source gains a second work function, at which point every `Coding_Type` in
#: that source needs a real ruling rather than a structural inference.
#:
#: A NOTE ON WHAT THE 2026-08 REFRESH DID AND DID NOT CHANGE. The refresh grew
#: the workbook to 24 authored RAW coding-type labels (23 canonical after the
#: `SLR_OS -> 2TARGET` and `Coding -> FTC` aliases), MRM carrying 9 and
#: Episource 12,
#: and CY.15b/CY.16f went red — which looked like the self-invalidating
#: condition firing. It was not. Both were red because THIS module was reading
#: the coding-type column as a work function (see `:224`), so every coding
#: type presented as its own work function and `SV` appeared as a lane. With
#: the premise corrected, the derived shape above is unchanged from the
#: pre-refresh reading and both gates are green on their original thresholds.
#: The number of coding types per source is not the trigger; the number of
#: derived WORK FUNCTIONS per source is.
UNMAPPED_CODING_TYPE = _coding_type.WORK_FUNCTION_UNMAPPED


def work_function_for(coding_type):
    """Commitment work function for an actuals `Coding_Type`, or None.

    Thin adapter over the shared `coding_type` allowlist, preserving this
    module's established None-means-stop calling convention: callers here
    branch on None, while `coding_type.work_function_for` reports an unmapped
    value as a structured result carrying a reason code.
    """
    resolved = _coding_type.work_function_for(coding_type)
    return resolved["workFunction"] if resolved["mapped"] else None


def load_client_aliases(path=None) -> dict:
    """Raw client name (upper-cased) -> standardized client.

    BOTH SIDES of the join go through this, not just the actuals. The
    commitments say `MEDICA_HP` and `TUFTS` where the mapping standardizes to
    `Medica Health Plans` and `Tufts Health Plan`, so mapping only the actuals
    would break those two joins while fixing the others. Case is normalised on
    both sides: the actuals render `AETNA` and `ANTHEM` where the commitments
    render `Aetna` and `Elevance`.
    """
    out = {}
    p = path or paths.CLIENT_MAPPING_CSV
    with open(p, newline="", encoding="utf-8-sig") as f:
        for row in csv.reader(f):
            if len(row) >= 2 and row[0] and row[0].strip().lower() != "rawclient":
                out[row[0].strip().upper()] = row[1].strip()
    return out


def standardize_client(name, aliases=None) -> str:
    aliases = load_client_aliases() if aliases is None else aliases
    key = str(name).strip().upper()
    return aliases.get(key, str(name).strip())


def load_actuals_by_work_function(path=None, aliases=None) -> tuple:
    """Actual charts keyed by (standardized client, Source, Review_Type, work
    function), plus every `Coding_Type` that failed to map.

    Returns `(totals, unmapped)`. `unmapped` is non-empty exactly when the
    actuals carry a work category the commitment model has not been told
    about; callers must treat that as a stop condition rather than proceeding
    on a partial total.
    """
    aliases = load_client_aliases() if aliases is None else aliases
    totals, unmapped = {}, {}
    p = path or paths.DAILY_ONSHORE_CSV
    with open(p, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            ct = row.get("Coding_Type")
            wf = work_function_for(ct)
            charts = _as_float(row.get("Chart_Count"))
            if wf is None:
                u = unmapped.setdefault(str(ct).strip(),
                                        {"charts": 0.0, "rows": 0,
                                         "sources": set()})
                u["charts"] += charts
                u["rows"] += 1
                u["sources"].add(row.get("Source"))
                continue
            key = (standardize_client(row.get("Client"), aliases),
                   row.get("Source"), row.get("Review_Type"), wf)
            totals[key] = totals.get(key, 0.0) + charts
    return totals, unmapped


def work_function_is_load_bearing(rows=None) -> dict:
    """Per source: does its commitment set carry more than one work function?

    The justification for classifying MRM's and Episource's `Coding_Type`
    values without a business ruling on each is that their commitments carry
    only `Coding`, so their production cannot attribute to an audit window.
    This function is what makes that justification checkable — and gate CY.15b
    fails the moment it stops being true.
    """
    rows = load_commitment_rows() if rows is None else rows
    per = {}
    for r in rows:
        if r["source"] is None:
            continue
        per.setdefault(r["source"], set()).add(str(r["workFunction"]))
    return {s: {"workFunctions": sorted(fs), "loadBearing": len(fs) > 1}
            for s, fs in per.items()}


def attribution_with_work_function(windows=None) -> dict:
    """What attribution becomes once the join can see the dimension.

    A MEASUREMENT, not a replacement for `commitment_allocation.csv`. The
    production allocation engine still joins work-function-blind; this
    quantifies what that costs so the movement is known before anything is
    rendered on it.
    """
    windows = build_windows() if windows is None else windows
    aliases = load_client_aliases()
    actual, unmapped = load_actuals_by_work_function(aliases=aliases)
    out = []
    for w in windows:
        key = (standardize_client(w["client"], aliases), w["source"],
               w["review"], str(w["workFunction"]))
        matched = actual.get(key, 0.0)
        out.append({
            "client": w["client"],
            "standardizedClient": standardize_client(w["client"], aliases),
            "source": w["source"], "review": w["review"],
            "workFunction": w["workFunction"], "commitment": w["volume"],
            "attributedBlind": w["attributedActuals"],
            "attributedWorkFunctionAware": matched,
            "deliveredPct": (matched / w["volume"] if w["volume"] else None),
        })
    return {"windows": out, "unmappedCodingTypes": unmapped,
            "loadBearing": work_function_is_load_bearing()}


# ==========================================================================
# STAGE 5 — §7.5 the reconciliation, §7.6 attribution, §7.7 the source data
# ==========================================================================
# THE RULE THAT GOVERNS THIS WHOLE SECTION.
#
# The unbacked gap has NO SOURCE ATTRIBUTION BY CONSTRUCTION. Nothing in the
# data says whether MRM, Episource or Gamma would deliver it: it is the
# residual between an approved calendar-year goal and the volume that
# commitments account for, and a residual has no owner until someone approves
# a basis for giving it one.
#
# So this module reports the TOTAL and the client-level composition of the
# BACKED side, and refuses — structurally, not by convention — to divide the
# unbacked gap by production mix, commitment mix, or any other inferred split.
# Allocating it requires an approved allocation basis carrying its own
# approval record (the D-52 pattern), and THAT APPROVAL DOES NOT EXIST.
#
# This is the one place in CAP-WP2 where wanting to finish produces a number
# that looks authoritative and is invented. If a card appears to need the
# split to be coherent, the card is wrong, not this rule.
UNBACKED_GAP_NOT_ATTRIBUTABLE = "NOT_ATTRIBUTABLE"

UNBACKED_GAP_REFUSAL = {
    "attributable": False,
    "token": UNBACKED_GAP_NOT_ATTRIBUTABLE,
    "rule": ("The unbacked gap has no source attribution by construction. "
             "Nothing in the data says which source would deliver it."),
    "mayReport": ("the unbacked TOTAL, and the client-level composition of "
                  "the commitment-BACKED volume"),
    "mayNotReport": ("per-source or per-client capacity for the unbacked "
                     "portion, however derived — production mix, commitment "
                     "mix, or any other inferred split"),
    "requiresApproval": ("an approved allocation basis with its own approval "
                         "record, following the D-52 approval pattern"),
    "approvalExists": False,
}

#: §7.5's framing requirement. A gap is a DIAGNOSTIC. It can mean the
#: commitments file is incomplete, or it can mean the calendar-year goal needs
#: calibrating, and the data does not say which. Wording it as either side
#: being at fault turns a measurement into an accusation.
RECONCILIATION_BIDIRECTIONAL_NOTE = (
    "A gap between the approved calendar-year goal and commitment-backed "
    "volume reads in BOTH directions: the commitments file may be incomplete, "
    "or the goal may need calibrating. The data does not say which. This is a "
    "diagnostic, not a finding against either side.")

#: §7.6's gate. The reconciliation card may not render while the allocation
#: reconciliation reports anything other than PASS: a goal-versus-commitment
#: comparison built on actuals that do not reconcile is a number with an
#: unknown error bar presented as a fact.
ATTRIBUTION_STATUS_PASS = "PASS"


def load_calendar_year_goal(path=None) -> dict:
    """The approved CY2026 goal, month by month, with `goalState` carried.

    A month whose goal is absent or non-positive is UNSET_SOURCE, never zero:
    zero is a target of no charts, which is a different claim from "no target
    was approved" (CAP-BL-003). The calendar-year total is therefore only
    approved when EVERY month is approved, and `goalState` says so rather than
    a caller inferring it from `total > 0`.
    """
    import Onshore_Monthly_Tracker as _omt
    path = paths.QUARTERLY_GOALS_CSV if path is None else path
    months = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            key = (r.get("MonthKey") or "").strip()
            if not key.startswith("2026-"):
                continue
            raw = r.get("Goal")
            state = _omt._goal_state(raw)
            months.append({
                "monthKey": key,
                "quarterKey": (r.get("QuarterKey") or "").strip(),
                "label": (r.get("Label") or "").strip(),
                "goal": _as_float(raw),
                "goalState": state,
            })
    months.sort(key=lambda m: m["monthKey"])
    unapproved = [m["monthKey"] for m in months
                  if m["goalState"] != _omt.GOAL_STATE_SOURCED]
    missing = sorted({f"2026-{n:02d}" for n in range(1, 13)}
                     - {m["monthKey"] for m in months})
    approved = not unapproved and not missing
    return {
        "months": months,
        "monthsApproved": len(months) - len(unapproved),
        "monthsUnapproved": unapproved,
        "monthsMissing": missing,
        "goalState": (_omt.GOAL_STATE_SOURCED if approved
                      else _omt.GOAL_STATE_UNSET_SOURCE),
        # Published ONLY when every month is approved. A partial-year sum
        # presented as a calendar-year goal is a smaller target wearing the
        # full year's name.
        "total": (sum(m["goal"] for m in months) if approved else None),
        "totalIfAllApproved": sum(m["goal"] for m in months),
    }


def attribution_status(path=None) -> dict:
    """§7.6 — the PORTFOLIO row of the allocation reconciliation, read whole.

    Read rather than recomputed: `commitment_allocation_audit` owns this
    arithmetic and a second implementation would be a second answer. The
    unattributed share is the number that matters, because production which
    is not attributed never reduces any window's `seasonToDate`, so
    `remaining` — and every capacity figure derived from it — is inflated by
    up to that amount.
    """
    path = (paths.COMMITMENT_ALLOCATION_RECONCILIATION_CSV
            if path is None else path)
    # An ABSENT reconciliation is a governed state, not an exception. It
    # happens for real: the isolated capture build redirects artifact outputs
    # to a scratch tree, so this file legitimately does not exist there. The
    # right answer is the one §7.6 already specifies — the card does not
    # render and the blocker is named — not a crash that takes the whole
    # dashboard build with it.
    row = None
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("Level") == "PORTFOLIO":
                    row = r
                    break
    except FileNotFoundError:
        return {"status": "ABSENT", "renderable": False,
                "reason": (f"{getattr(path, 'name', path)} is not present, so "
                           f"attribution is unverified and the card is not "
                           f"PASS"),
                "unattributedShare": None}
    if row is None:
        return {"status": "MISSING", "renderable": False,
                "reason": ("no PORTFOLIO row in "
                           f"{getattr(path, 'name', path)}"),
                "unattributedShare": None}
    src = _as_float(row.get("Source_Actual_Charts"))
    attributed = _as_float(row.get("Total_Attributed_Charts"))
    unattributed = src - attributed
    direct = _as_float(row.get("Directly_Matched_Charts"))
    pooled = _as_float(row.get("Pooled_Allocated_Charts"))
    status = (row.get("Status") or "").strip()
    return {
        "status": status,
        "renderable": status == ATTRIBUTION_STATUS_PASS,
        "reason": (None if status == ATTRIBUTION_STATUS_PASS else
                   f"allocation reconciliation Status is {status!r}, not PASS"),
        "asOfDate": (row.get("As_Of_Date") or "").strip(),
        "sourceActualCharts": src,
        "directlyMatchedCharts": direct,
        "pooledAllocatedCharts": pooled,
        "totalAttributedCharts": attributed,
        "noCommitmentGrainCharts": _as_float(
            row.get("No_Commitment_Grain_Charts")),
        "outOfSeasonCharts": _as_float(row.get("Out_Of_Season_Charts")),
        "outsideClientUniverseCharts": _as_float(
            row.get("Outside_Commitment_Client_Universe_Charts")),
        "unattributedCharts": unattributed,
        "unattributedShare": (unattributed / src if src else None),
        "directlyMatchedShare": (direct / src if src else None),
        "pooledAllocatedShare": (pooled / src if src else None),
        # Over half of every window's seasonToDate precision rests on the
        # pooling rule rather than on observation. Surfaced, not buried.
        "pooledExceedsDirect": pooled > direct,
        "reconciliationDrift": _as_float(row.get("Reconciliation_Drift")),
    }


#: The two bases §7.5 publishes. BOTH survive (V5 / §7.1) — they answer
#: different questions and collapsing them into one would be picking an answer
#: on the reader's behalf. Each carries the question it answers.
BASIS_CODING_ONLY = "codingOnly"
BASIS_CODING_PLUS_AUDIT = "codingPlusInformedAudit"

RECONCILIATION_BASIS_QUESTION = {
    BASIS_CODING_ONLY: (
        "How much of the calendar-year goal is backed by CODING commitments "
        "— the work the goal's charts-coded measure counts?"),
    BASIS_CODING_PLUS_AUDIT: (
        "How much is backed once Informed_Audit commitments are included — "
        "all committed onshore chart production, whatever its work function?"),
}


def goal_reconciliation(windows=None, basis: str = BASIS_PLANNED) -> dict:
    """§7.5 — the approved CY goal against commitment-backed volume.

    Bidirectional by construction: the gap is reported with its direction
    NAMED and with `RECONCILIATION_BIDIRECTIONAL_NOTE` attached, because a gap
    is a diagnostic about a pair of numbers and not a finding against either
    one of them.

    Both bases survive. Neither is "the" answer; each states the question it
    answers, and `RECONCILIATION_BASIS_QUESTION` travels with it.
    """
    windows = build_windows() if windows is None else windows
    cons = consolidate(windows, basis)
    goal = load_calendar_year_goal()
    attribution = attribution_status()

    bases = {}
    for name in (BASIS_CODING_ONLY, BASIS_CODING_PLUS_AUDIT):
        backed = cons[name]
        gap = (goal["total"] - backed) if goal["total"] is not None else None
        bases[name] = {
            "question": RECONCILIATION_BASIS_QUESTION[name],
            "approvedGoal": goal["total"],
            "commitmentBackedVolume": backed,
            "unbackedGap": gap,
            "unbackedGapPct": (gap / goal["total"]
                               if goal["total"] else None),
            # NAMED, never left to a sign. "Negative" is not a direction a
            # reader can act on.
            "gapDirection": (
                None if gap is None else
                "GOAL_EXCEEDS_COMMITMENTS" if gap > 0 else
                "COMMITMENTS_EXCEED_GOAL" if gap < 0 else "EXACTLY_BACKED"),
            "gapDirectionPlain": (
                None if gap is None else
                "the approved goal is larger than the volume commitments "
                "account for" if gap > 0 else
                "commitments account for more volume than the approved goal"
                if gap < 0 else "commitments account for the goal exactly"),
            "attribution": UNBACKED_GAP_REFUSAL,
        }

    # The client-level composition of the BACKED side. These are the drivers
    # of what IS backed; they are explicitly NOT a division of the gap, and
    # `unbackedGapContribution` on every one of them is the refusal token.
    by_client = {}
    for w in windows:
        if w.get(f"{basis}Reason"):
            continue
        c = str(w["client"])
        e = by_client.setdefault(c, {
            "client": c, "commitmentBackedVolume": 0.0,
            "attributedActuals": 0.0, "toCode": 0.0, "windows": 0,
            "unbackedGapContribution": UNBACKED_GAP_NOT_ATTRIBUTABLE,
        })
        e["commitmentBackedVolume"] += w[f"{basis}ProratedCommitment"]
        e["attributedActuals"] += w["attributedActuals"]
        e["toCode"] += w[f"{basis}ToCode"]
        e["windows"] += 1
    drivers = sorted(by_client.values(),
                     key=lambda e: -e["commitmentBackedVolume"])

    renderable = bool(attribution["renderable"]) and goal["total"] is not None
    blockers = []
    if not attribution["renderable"]:
        blockers.append(attribution["reason"])
    if goal["total"] is None:
        blockers.append(
            "the calendar-year goal is not fully approved: "
            f"{len(goal['monthsUnapproved'])} month(s) unapproved "
            f"{goal['monthsUnapproved']}, {len(goal['monthsMissing'])} "
            f"missing {goal['monthsMissing']}")
    return {
        "basis": basis,
        "goal": goal,
        "attribution": attribution,
        "bases": bases,
        "backedVolumeByClient": drivers,
        "unbackedGapAttribution": UNBACKED_GAP_REFUSAL,
        "bidirectionalNote": RECONCILIATION_BIDIRECTIONAL_NOTE,
        # §7.6's gate, evaluated HERE so a renderer cannot forget it.
        "renderable": renderable,
        "renderBlockers": blockers,
        "prorationAssumption": PRORATION_ASSUMPTION_LABEL,
    }


GOAL_RECONCILIATION_COLUMNS = (
    "Rank", "Client", "Volume_Source", "Segment", "Program_Bucket",
    "Review_Type", "Work_Function",
    "Project_Year_Label_Reporting_Only",
    "Volume_Commitment",
    "Effective_Start", "Effective_Start_Source", "Completion_Deadline",
    "Working_Days_To_Cutoff", "Working_Days_After_Cutoff",
    "Working_Days_Total", "Elapsed_Share", "Prorated_Commitment",
    "Attributed_Actual_Charts", "To_Code", "Clamped_Surplus",
    "Variance_Commitment_Minus_Attributed",
    # THE REFUSAL, AS A COLUMN. §7.5's schema asks for "the contribution to
    # the unbacked gap". No such contribution is computable: the gap is a
    # residual against a goal and has no per-window owner. The column is
    # emitted carrying NOT_ATTRIBUTABLE on every row rather than dropped, so
    # a reader looking for it finds the reason instead of an absence they
    # might fill in themselves.
    "Unbacked_Gap_Contribution", "Unbacked_Gap_Contribution_Reason",
    "Basis", "Scope_Status", "Proration_Assumption",
)


def write_goal_reconciliation_csv(windows=None, path=None,
                                  basis: str = BASIS_PLANNED) -> int:
    """§7.5's CSV — one row per commitment window, ranked by variance.

    Every input is exposed so any row recomputes by hand: working days each
    side of the cutoff, their total, the elapsed share, and the prorated
    commitment that follows from them.
    """
    windows = build_windows() if windows is None else windows
    path = paths.CAPACITY_GOAL_RECONCILIATION_CSV if path is None else path
    rows = []
    for w in windows:
        reason = w.get(f"{basis}Reason")
        pro = w.get(f"{basis}ProratedCommitment")
        attributed = w["attributedActuals"]
        variance = (None if pro is None else pro - attributed)
        rows.append({
            "Rank": 0,
            "Client": w["client"], "Volume_Source": w["source"],
            "Segment": w["segment"], "Program_Bucket": w["bucket"],
            "Review_Type": w["review"], "Work_Function": w["workFunction"],
            "Project_Year_Label_Reporting_Only": (
                "" if w["projectYearLabel"] is None
                else w["projectYearLabel"]),
            "Volume_Commitment": _fmt(w["volume"]),
            "Effective_Start": (w.get(f"{basis}Start").isoformat()
                                if w.get(f"{basis}Start") else ""),
            "Effective_Start_Source": w.get("effectiveStartSource") or basis,
            "Completion_Deadline": (w["deadline"].isoformat()
                                    if w["deadline"] else ""),
            "Working_Days_To_Cutoff": _fmt(
                w.get(f"{basis}WorkingDaysToCutoff"), "COUNT"),
            "Working_Days_After_Cutoff": _fmt(
                w.get(f"{basis}WorkingDaysAfterCutoff"), "COUNT"),
            "Working_Days_Total": _fmt(
                w.get(f"{basis}WorkingDaysTotal"), "COUNT"),
            "Elapsed_Share": _fmt(w.get(f"{basis}Share"), "RATIO"),
            "Prorated_Commitment": _fmt(pro),
            "Attributed_Actual_Charts": _fmt(attributed),
            "To_Code": _fmt(w.get(f"{basis}ToCode")),
            "Clamped_Surplus": _fmt(w.get(f"{basis}ClampedSurplus")),
            "Variance_Commitment_Minus_Attributed": _fmt(variance),
            "Unbacked_Gap_Contribution": UNBACKED_GAP_NOT_ATTRIBUTABLE,
            "Unbacked_Gap_Contribution_Reason": UNBACKED_GAP_REFUSAL["rule"],
            "Basis": basis,
            "Scope_Status": reason or "IN_SCOPE",
            "Proration_Assumption": PRORATION_ASSUMPTION_LABEL,
            "_rank": abs(variance) if variance is not None else -1.0,
        })
    rows.sort(key=_ranked_row_key)
    with open(path, "w", newline="", encoding="utf-8") as f:
        wtr = csv.DictWriter(f, fieldnames=list(GOAL_RECONCILIATION_COLUMNS))
        wtr.writeheader()
        for n, r in enumerate(rows, start=1):
            r.pop("_rank", None)
            r["Rank"] = n
            wtr.writerow(r)
    return len(rows)


# ==========================================================================
# STAGE 6 — §7.8 the outcome card
# ==========================================================================
#: The projection rate basis, DECIDED (§7.8): trailing-60 OBSERVED weekdays,
#: following the Key Trends definition exactly — observed weekdays only,
#: weekend gaps preserved, missing dates absent rather than zero-filled,
#: weekday holidays eligible because no approved holiday calendar exists.
#:
#: `Onshore_Monthly_Tracker.compute_trend_card_context` IS that definition and
#: is reused rather than reimplemented. A second implementation of "trailing
#: 60" is a second answer, and the spread between candidate bases is 1.45M
#: charts of stated risk — large enough that a quiet divergence between the
#: Key Trends tab and this card would be a material contradiction on one page.
PROJECTION_RATE_BASIS = "trailing-60 observed weekdays"
PROJECTION_RATE_BASIS_NOTE = (
    "Rate is the mean charts per observed weekday over the latest 60 observed "
    "weekdays — the same 60-observed-weekday comparator the Key Trends tab "
    "uses. Weekends are excluded, missing dates are absent rather than "
    "zero-filled, and weekday holidays remain eligible because no approved "
    "holiday calendar exists.")

#: "At current pace" is not self-explanatory and the card must not lean on it.
PROJECTION_CARD_BASIS_LABEL = (
    "at the trailing-60-observed-weekday rate, held flat to 31 Dec")

#: CN.7 bans `shortfall`. "will miss" overstates what a directional proxy can
#: support. "Volume at risk" is the sanctioned phrase.
VOLUME_AT_RISK_LABEL = "Volume at risk"

PROJECTION_CANNOT_EVALUATE = "CANNOT_EVALUATE"
PROJECTION_RESOLVED = "RESOLVED"

#: §7.8's degradation set, enumerated so every path is gateable by name.
DEGRADE_STALE_INPUTS = "STALE_INPUTS"
DEGRADE_UNRESOLVABLE_PACE = "UNRESOLVABLE_PACE"
DEGRADE_ATTRIBUTION_NOT_PASS = "ATTRIBUTION_NOT_PASS"
DEGRADE_GOAL_NOT_APPROVED = "GOAL_NOT_APPROVED"
DEGRADATION_REASONS = (
    DEGRADE_STALE_INPUTS, DEGRADE_UNRESOLVABLE_PACE,
    DEGRADE_ATTRIBUTION_NOT_PASS, DEGRADE_GOAL_NOT_APPROVED,
)

#: V5 / §7.1 — two bases, both survive, each surface states which question it
#: answers. This card and the Executive Summary Required-Pace card are
#: reconciled by LABELLING, never by collapsing one into the other.
#: `CAP_PROGRAM_REBASELINE_PROPOSAL.md` R-M3's "ONE required-pace basis" is
#: wrong on this point and is corrected rather than obeyed.
OUTCOME_CARD_QUESTION = (
    "If the last 60 observed weekdays continue, where does CY2026 finish?")
REQUIRED_PACE_CARD_QUESTION = (
    "What rate would be needed from here to finish CY2026 on the goal?")
TWO_CARD_RECONCILIATION_NOTE = (
    "This card and the Executive Summary's required-pace card answer "
    "different questions and are expected to differ. This one projects "
    "forward from observed delivery; that one solves backward from the "
    "approved goal. Neither replaces the other.")


def daily_charts_by_observed_date(path=None) -> list:
    """One already-aggregated charts value per feed date, sorted.

    `compute_trend_card_context` requires exactly this — one value per
    observed date, with duplicate source rows already combined.
    """
    path = paths.DAILY_ONSHORE_CSV if path is None else path
    agg = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            d = (r.get("StatusDate") or "")[:10]
            if not d:
                continue
            agg[d] = agg.get(d, 0.0) + _as_float(r.get("Chart_Count"))
    return sorted(agg.items())


def trailing_rate(items=None) -> dict:
    """§7.8's DECIDED rate basis, taken from the Key Trends implementation."""
    import Onshore_Monthly_Tracker as _omt
    items = daily_charts_by_observed_date() if items is None else items
    ctx = _omt.compute_trend_card_context(
        items, "charts", "Charts per observed weekday")
    return {
        "ratePerWorkingDay": ctx["comparisonValue"],
        "observedWeekdayCount": ctx["comparisonDateCount"],
        "windowStart": ctx["comparisonStartDate"],
        "windowEnd": ctx["comparisonEndDate"],
        "definition": ctx["observedWeekdayDefinition"],
        "missingDateTreatment": ctx["missingDateTreatment"],
        "dqStatus": ctx["dqStatus"],
        "basis": PROJECTION_RATE_BASIS,
        "note": PROJECTION_RATE_BASIS_NOTE,
        # Published for comparison ONLY. §7.8 chose trailing-60 over these and
        # the reasoning is only checkable if the alternatives are visible.
        "trailing7Comparator": ctx["primaryValue"],
        "varianceVsBaseline": ctx["variance"],
    }


def outcome_projection(windows=None, basis: str = BASIS_PLANNED,
                       reconciliation=None, coder_gap=None,
                       coder_gap_provenance=None) -> dict:
    """§7.8 — where CY2026 finishes at the observed rate, or Cannot Evaluate.

    `coder_gap` is PASSED IN, never computed here. "Resource gap today" is
    already computed by the capacity chain, and re-deriving it in a second
    place is how two coder numbers end up on one page. Absent, the card
    renders without that line rather than inventing it.

    DEGRADATION IS TOTAL. Stale inputs, an unresolvable pace, attribution not
    PASS, or any month lacking an approved goal yields `Cannot Evaluate` and
    NO number — not a number with a caveat. A projected year-end total is
    exactly the kind of figure that gets repeated without its caveat.
    """
    import capacity_needed as _cn
    import execution_clock as _clock
    windows = build_windows() if windows is None else windows
    recon = (goal_reconciliation(windows, basis) if reconciliation is None
             else reconciliation)
    goal = recon["goal"]
    attribution = recon["attribution"]
    rate = trailing_rate()

    items = daily_charts_by_observed_date()
    feed_max = items[-1][0] if items else None
    ytd_actual = sum(v for _, v in items)
    today = _clock.execution_date()
    staleness = ((today - date.fromisoformat(feed_max)).days
                 if feed_max else None)
    # The governed feed lexicon (capacity_needed, D-12) already grades this.
    # A forward claim built on a base that lexicon calls "Low" is what
    # "Cannot Evaluate, never a number" exists for.
    feed_confidence = _cn._confidence_from_staleness(staleness)

    reasons = []
    if feed_max is None or staleness is None:
        reasons.append(DEGRADE_STALE_INPUTS)
    elif staleness > _cn.FRESH_MED_DAYS:
        reasons.append(DEGRADE_STALE_INPUTS)
    if (rate["ratePerWorkingDay"] is None
            or rate["ratePerWorkingDay"] <= 0
            or rate["dqStatus"] != "PASS"):
        reasons.append(DEGRADE_UNRESOLVABLE_PACE)
    if not attribution["renderable"]:
        reasons.append(DEGRADE_ATTRIBUTION_NOT_PASS)
    if goal["total"] is None:
        reasons.append(DEGRADE_GOAL_NOT_APPROVED)

    wd_remaining = (working_days_in_range(
        date.fromisoformat(feed_max) + timedelta(days=1), CUTOFF)
        if feed_max else None)
    wd_elapsed = (working_days_in_range(date(CUTOFF.year, 1, 1),
                                        date.fromisoformat(feed_max))
                  if feed_max else None)

    base = {
        "basis": PROJECTION_RATE_BASIS,
        "basisLabel": PROJECTION_CARD_BASIS_LABEL,
        "question": OUTCOME_CARD_QUESTION,
        "rate": rate,
        "feedMaxDate": feed_max,
        "feedStalenessDays": staleness,
        "feedConfidence": feed_confidence,
        "ytdActualCharts": ytd_actual,
        "workingDaysElapsed": wd_elapsed,
        "workingDaysRemaining": wd_remaining,
        "approvedGoal": goal["total"],
        "goalState": goal["goalState"],
        "attributionStatus": attribution["status"],
        # Passed through from the capacity chain, never computed here.
        "coderGap": coder_gap,
        "coderGapProvenance": coder_gap_provenance,
        # D-105 §C.9. `coderGap` became None for a NEW reason: the capacity
        # gap is now the APPROVED-PRODUCTIVITY gap, and it is withheld on any
        # lane whose requirement is incomplete. Before this, an absent gap
        # meant "no lane is in deficit"; now it can also mean "the deficit
        # exists but the requirement it would be measured against is partial".
        # Those are different facts and the card must not render them the
        # same way — nor drop the line, which is how a withheld figure reads
        # to a leader as a resolved one. The reason travels with the value so
        # the surface can say which of the two it is.
        "coderGapWithheld": (coder_gap is None
                             and bool((coder_gap_provenance or {})
                                      .get("withheldLanes"))),
        "coderGapWithheldReason": ((coder_gap_provenance or {})
                                   .get("withheldReason") or ""),
        "reconciliationQuestion": REQUIRED_PACE_CARD_QUESTION,
        "twoCardNote": TWO_CARD_RECONCILIATION_NOTE,
        "volumeAtRiskLabel": VOLUME_AT_RISK_LABEL,
    }
    if reasons:
        return {
            **base,
            "state": PROJECTION_CANNOT_EVALUATE,
            "projectedCharts": None,
            "varianceVsGoal": None,
            "varianceVsGoalPct": None,
            "volumeAtRisk": None,
            "degradationReasons": sorted(set(reasons)),
            "seasonality": None,
        }

    projected = ytd_actual + rate["ratePerWorkingDay"] * wd_remaining
    variance = projected - goal["total"]
    remaining_goal = goal["total"] - ytd_actual
    required = remaining_goal / wd_remaining if wd_remaining else None

    # SEASONALITY. §7.8 permits projecting flat provided the card discloses
    # that the gap is not evenly distributed. The flat projection is kept —
    # it is the decided basis — and the goal's own remaining monthly shape is
    # published beside it so "not evenly distributed" is a number rather than
    # a caveat. Nothing here re-shapes the projection.
    # The CURRENT month is included, partially. Dropping it would leave its
    # remaining working days inside `workingDaysRemaining` but outside the
    # shape, so the months would not sum back to the projection horizon — and
    # a shape that does not cover the horizon it explains is worse than none.
    # Its goal is netted of month-to-date actuals for the same reason: the
    # full month's goal over a part-month's working days is not a rate anyone
    # has to hit.
    mtd_by_month = {}
    for d, v in items:
        mtd_by_month[d[:7]] = mtd_by_month.get(d[:7], 0.0) + v
    feed_month = feed_max[:7]
    remaining_months = [m for m in goal["months"]
                        if m["monthKey"] >= feed_month]
    shape = []
    for m in remaining_months:
        y, mo = int(m["monthKey"][:4]), int(m["monthKey"][5:7])
        m_start = date(y, mo, 1)
        m_end = (date(y + (mo == 12), (mo % 12) + 1, 1) - timedelta(days=1))
        partial = m["monthKey"] == feed_month
        m_wd = working_days_in_range(
            max(m_start, date.fromisoformat(feed_max) + timedelta(days=1)),
            m_end)
        mtd = mtd_by_month.get(m["monthKey"], 0.0) if partial else 0.0
        goal_remaining = m["goal"] - mtd
        shape.append({
            "monthKey": m["monthKey"], "goal": m["goal"],
            "goalState": m["goalState"], "workingDays": m_wd,
            "isPartialMonth": partial,
            "monthToDateActual": mtd,
            "goalRemaining": goal_remaining,
            "requiredPerWorkingDay": (goal_remaining / m_wd if m_wd else None),
            "projectedAtFlatRate": rate["ratePerWorkingDay"] * m_wd,
        })
    # THE RANKING EXCLUDES THE CURRENT PARTIAL MONTH, and the shape does not.
    # Those are different jobs and conflating them put the wrong month in the
    # headline.
    #
    # `requiredPerWorkingDay` is remaining goal over remaining working days.
    # For the month the feed is inside, the denominator has almost run out --
    # one working day here -- so the ratio is enormous by arithmetic rather
    # than by concentration, and the partial month wins the ranking every
    # time. The card then points a leader at a month that is over instead of
    # at Q4, where the goal curve actually concentrates (Oct 1,831,573,
    # Nov 1,849,962).
    #
    # This is the cost of the earlier fix in the other direction: INCLUDING
    # the partial month is right for the arithmetic -- the shape must cover
    # the projection horizon, which CY.22g' asserts -- and wrong for the
    # ranking. So it stays in `months` and is excluded here, and reported
    # separately and labelled so it is disclosed rather than dropped.
    ranked = [s for s in shape
              if s["requiredPerWorkingDay"] and not s["isPartialMonth"]]
    peak = (max(ranked, key=lambda s: s["requiredPerWorkingDay"])
            if ranked else None)
    current = next((s for s in shape if s["isPartialMonth"]), None)

    return {
        **base,
        "state": PROJECTION_RESOLVED,
        "projectedCharts": projected,
        "varianceVsGoal": variance,
        "varianceVsGoalPct": variance / goal["total"],
        # CN.7: never `shortfall`, never "will miss".
        "volumeAtRisk": (-variance if variance < 0 else 0.0),
        "requiredPerWorkingDayToGoal": required,
        "paceIncreaseRequired": (
            (required / rate["ratePerWorkingDay"]) - 1.0
            if required and rate["ratePerWorkingDay"] else None),
        "degradationReasons": [],
        "seasonality": {
            "method": "FLAT_RATE_WITH_SHAPE_DISCLOSED",
            "note": ("The projection holds the observed rate flat. The goal "
                     "curve is not flat, so the gap is NOT evenly "
                     "distributed across the remaining months — the monthly "
                     "shape below shows where it concentrates."),
            "months": shape,
            # WHOLE remaining months only. `rankedMonthKeys` is published so
            # the exclusion is checkable rather than implied.
            "peakMonthKey": peak["monthKey"] if peak else None,
            "peakRequiredPerWorkingDay": (
                peak["requiredPerWorkingDay"] if peak else None),
            "rankedMonthKeys": [s["monthKey"] for s in ranked],
            "rankingExcludesPartialMonth": True,
            "rankingBasis": (
                "whole remaining months only — the current month's required "
                "rate is inflated by a nearly exhausted denominator, not by "
                "concentration"),
            # The current month, REPORTED SEPARATELY AND LABELLED. Excluded
            # from the ranking, never hidden.
            "currentMonthKey": current["monthKey"] if current else None,
            "currentMonthWorkingDaysRemaining": (
                current["workingDays"] if current else None),
            "currentMonthGoalRemaining": (
                current["goalRemaining"] if current else None),
            "currentMonthNote": (
                f"Current month {current['monthKey']}: "
                f"{current['workingDays']} working day(s) remaining against "
                f"{current['goalRemaining']:,.0f} charts of goal. Excluded "
                f"from the heaviest-month ranking — with the month nearly "
                f"over its required rate reflects the days left, not the "
                f"work ahead." if current else None),
        },
    }


def projected_completion_signal(projection=None, windows=None) -> dict:
    """§7.8's projected completion, as a governed signal — not a card string.

    Built through `capacity_semantics` so the projection cannot exist without
    an evidence grade, a readiness level and provenance, and so it degrades
    through the same machinery as every other governed claim rather than
    through a renderer branch. A projected year-end total is the most quotable
    number this dashboard produces; if the caveat is not structural it will be
    dropped the first time the number is pasted into an email.
    """
    import capacity_semantics as _cs
    p = outcome_projection(windows) if projection is None else projection
    resolved = p["state"] == PROJECTION_RESOLVED

    prov = _cs.Provenance(
        source=(f"{paths.DAILY_ONSHORE_CSV.name} + "
                f"{paths.QUARTERLY_GOALS_CSV.name}"),
        source_date=p["feedMaxDate"],
        population="onshore chart production, all sources",
        period=f"CY2026 to {CUTOFF.isoformat()}",
        method=(f"{PROJECTION_RATE_BASIS}: YTD actual + rate x "
                f"{p['workingDaysRemaining']} remaining working days, held "
                f"flat"),
        authority="CAP-WP2 §7.8 (rate basis DECIDED)",
        final=False,                   # a projection is never final
        basis="forecast",
    )
    obs = _cs.observation(
        name="CY2026 projected completion",
        kind="volume",
        value=(p["projectedCharts"] if resolved else None),
        unit="charts",
        provenance=prov,
        state=(None if resolved else _cs.NOT_CALCULABLE),
    )
    ref = _cs.observation(
        name="CY2026 approved goal", kind="volume",
        value=p["approvedGoal"], unit="charts",
        provenance=_cs.Provenance(
            source=paths.QUARTERLY_GOALS_CSV.name,
            source_date=p["feedMaxDate"],
            population="onshore chart production, all sources",
            period="CY2026", method="sum of 12 approved monthly goals",
            authority="VH-maintained goal file", final=True, basis="planned"),
        state=(None if p["approvedGoal"] is not None else _cs.UNSET),
    )
    evidence = _cs.Evidence(
        freshness_days=p["feedStalenessDays"],
        # Attribution coverage IS the coverage question here: production that
        # is not attributed never reduces any window's seasonToDate.
        coverage_pct=(1.0 - (goal_reconciliation(windows)["attribution"]
                             .get("unattributedShare") or 0.0)),
        sources_agree=None,
        reconciled=(p["attributionStatus"] == ATTRIBUTION_STATUS_PASS),
        population_sufficient=(p["rate"]["observedWeekdayCount"] == 60
                              if p["rate"]["observedWeekdayCount"] else False),
        notes=tuple(p["degradationReasons"]),
    )
    readiness = _cs.Readiness(
        goal_approved=(p["goalState"] == "SOURCED"),
        scenario_approved=True,
        recovery_authorized=True,
        owner=None,
        action_defined=True,
        # No governed materiality threshold exists for a year-end projection.
        # Declared absent rather than assumed, so the signal reports
        # PARTIALLY_READY instead of claiming a verdict nobody defined.
        threshold_defined=False,
    )
    variance, variance_state = _cs.variance_between(obs, ref)
    signal = _cs.CapacitySignal(
        signal_class=_cs.PROJECTED_COMPLETION,
        scope="CY2026 portfolio",
        observation=obs,
        reference=ref,
        variance=variance,
        variance_state=variance_state,
        horizon_days=((CUTOFF - date.fromisoformat(p["feedMaxDate"])).days
                      if p["feedMaxDate"] else None),
        constraint_date=CUTOFF.isoformat(),
        persistence_days=None,
        evidence=evidence,
        readiness=readiness,
        action=(_cs.ADD_CAPACITY if resolved and (p["volumeAtRisk"] or 0) > 0
                else _cs.RESOLVE_DATA if not resolved
                else _cs.NONE_REQUIRED),
        owner=None,
        impact=None,
        provenance=prov,
    )
    return {
        "signal": signal.as_dict(),
        "projection": p,
        # The card must NAME its basis. "At current pace" is not
        # self-explanatory and is never the whole label.
        "basisLabel": PROJECTION_CARD_BASIS_LABEL,
        "question": OUTCOME_CARD_QUESTION,
        "reconciliationQuestion": REQUIRED_PACE_CARD_QUESTION,
        "twoCardNote": TWO_CARD_RECONCILIATION_NOTE,
    }


# ==========================================================================
# §4.2 — the demographics context strip
# ==========================================================================
# THE BINDING RULE: the strip READS values that some other module already
# computed and put on the payload. It derives nothing. A value computed
# nowhere does not go in the strip — it is reported as absent, with the key
# path that was looked for, so the absence is actionable rather than a hole.
#
# Sourcing evidence is CAP-UX-2_DISPOSITION.md §3, measured against a live
# payload. It is USED here, not re-derived: of the four components one is
# fully sourced, one is sourced but conflicted, one is unsourced, one is
# half-sourced, and re-establishing that would repeat work already done.
#
# COMPONENT 1 IS DECLINED, NOT DEFERRED BY DEFAULT. §3.2 measured that the
# only correct-basis form of a source mix (calendar-YTD actuals, option (b))
# does not exist on the payload: `historical.monthlyMix` carries no SOURCE
# dimension, Pulse's `data-source-totals` is commitment-basis season-to-date,
# and `capacity_needed`'s per-source aggregate is trailing-20-business-day.
# Publishing any of them would seat a different basis inside a strip whose
# other components are goal- or actuals-basis — the §7.1 two-bases error.
# Producing the correct one is a payload ADDITION, which §3.2 records as a VH
# §1.3 ruling that has not been made. So the component is absent and says why.
STRIP_NOT_ON_PAYLOAD = "NOT_ON_PAYLOAD"
STRIP_SOURCED = "SOURCED"
STRIP_PARTIAL = "PARTIALLY_SOURCED"


def _payload_get(payload, path):
    """Read a dotted key path, or return the sentinel. NEVER computes."""
    node = payload
    for part in path.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return None, False
    return node, True


#: Every component: the key path it reads and the question it answers. The
#: paths are data, so a gate can assert the strip reads only these.
STRIP_COMPONENTS = (
    {
        # CORRECTED 2026-08-04 under VH ruling A. This component was filed as
        # "no calendar-YTD actuals-basis figure is computed anywhere", and
        # that was WRONG. `ytdSummary.totalCharts` IS that figure: it equals
        # the CY2026 sum of `Daily_Onshore_2026.csv` exactly (8,332,020,
        # verified), and the §7.8 outcome card already projects from it. The
        # strip READS the payload field — no new derivation, no basis ruling.
        #
        # WHAT THE THREE DAILY FEEDS ARE FOR, recorded because it was never
        # written down and had to be established by asking:
        #   Daily_Onshore_2026.csv        daily CODING activity, all three
        #                                 sources/tools (MRM, Gamma, Episource)
        #   Daily_Onshore_CoderQA_2026.csv  Coder QA activity (quality tab)
        #   Daily_Onshore_Gamma_2026.csv    daily DOWNSTREAM volumes
        #                                 (N&U, PercentQA, NPI)
        # So YTD coding volume comes from the first and YTD downstream volume
        # from the third. See SEMANTIC_CONTRACTS.md.
        "id": "ytdCodingVolume",
        "label": "YTD coding volume (all sources)",
        "paths": ("ytdSummary.totalCharts", "ytdSummary.totalHours",
                  "ytdSummary.avgCPH"),
        "status": STRIP_SOURCED,
        "semanticsByPath": {"ytdSummary.avgCPH": "RATE"},
        "reason": (
            "Calendar-YTD, actuals basis — the CY2026 sum of "
            "Daily_Onshore_2026.csv, which is the daily CODING activity feed "
            "across MRM, Gamma and Episource. The same figure the outcome "
            "card projects from, read from the payload rather than "
            "re-derived. The per-SOURCE split of this total is a separate "
            "question and is not on the payload; the total is."),
        "questions": {
            "ytdSummary.totalCharts":
                "How many charts have been coded this calendar year?",
            "ytdSummary.totalHours":
                "Over how many productive hours?",
            "ytdSummary.avgCPH":
                "At what blended charts-per-hour?",
        },
    },
    {
        "id": "dailyVolumeVsRequiredPace",
        "label": "Daily volume against required pace",
        "paths": ("quarter.dailyRate", "quarter.dailyRequired",
                  "execSummary.capacityUtilization.headline.required"),
        # The SEMANTIC of each value is declared HERE, by the producer that
        # knows what the number is. A renderer that inferred it from magnitude
        # would round a 3.63 CPH to 4 and call it a display convention.
        "semanticsByPath": {
            "quarter.dailyRate": "FRACTIONAL_COUNT",
            "quarter.dailyRequired": "FRACTIONAL_COUNT",
            "execSummary.capacityUtilization.headline.required":
                "FRACTIONAL_COUNT",
        },
        "status": STRIP_SOURCED,
        # §5.2 / V5: these answer DIFFERENT questions and are expected to
        # differ. §4.2's original equality check is not performed.
        "reason": (
            "`quarter.dailyRequired` is goal-basis; "
            "`execSummary.capacityUtilization.headline.required` is "
            "commitment-basis. They answer different questions and are "
            "expected to differ. No equality check is performed on them."),
        "questions": {
            "quarter.dailyRate": "What rate is being delivered?",
            "quarter.dailyRequired":
                "What rate would meet the approved GOAL this quarter?",
            "execSummary.capacityUtilization.headline.required":
                "What rate would meet outstanding COMMITMENTS?",
        },
    },
    {
        "id": "cphTrendWithMix",
        "label": "CPH trend with mix",
        "paths": ("ytdSummary.avgCPH", "quarter.cph",
                  "historical.monthlyMix"),
        "semanticsByPath": {"ytdSummary.avgCPH": "RATE",
                            "quarter.cph": "RATE"},
        "status": STRIP_SOURCED,
        "reason": ("Mix is PROGRAM and CODING_TYPE only. There is no source "
                   "mix — see the sourceMix component."),
    },
    {
        "id": "goalCurveShape",
        "label": "Goal curve shape",
        "paths": ("quarter.monthSummary",),
        "status": STRIP_PARTIAL,
        "reason": (
            "`quarter.monthSummary` covers the CURRENT QUARTER only, and "
            "`historical.months[].goal` is None. The Q4 peak months "
            "(Oct, Nov) are NOT on the payload. Reading them would mean "
            "re-reading Quarterly_Goals.csv in the renderer, which §1.3 "
            "forbids. The strip shows the quarter it has and states that the "
            "full curve is not available."),
    },
)


def demographics_strip(payload) -> dict:
    """§4.2 — read the strip's values off the payload. Compute nothing.

    Returns each component with the values it FOUND, keyed by the path they
    came from, plus the paths it looked for and did not find. A component
    whose values are absent renders as absent with its reason, never as a
    number this function worked out for itself.
    """
    payload = payload or {}
    components = []
    for spec in STRIP_COMPONENTS:
        found, missing = {}, []
        for path in spec["paths"]:
            value, ok = _payload_get(payload, path)
            if ok:
                found[path] = value
            else:
                missing.append(path)
        status = spec["status"]
        if spec["paths"] and not found:
            status = STRIP_NOT_ON_PAYLOAD
        elif missing and status == STRIP_SOURCED:
            status = STRIP_PARTIAL
        components.append({
            "id": spec["id"], "label": spec["label"],
            "status": status,
            "reason": spec["reason"],
            "questions": spec.get("questions", {}),
            "valuesByPath": found,
            "semanticsByPath": {k: v for k, v in
                                (spec.get("semanticsByPath") or {}).items()
                                if k in found},
            "pathsRead": list(spec["paths"]),
            "pathsMissing": missing,
        })
    return {
        "components": components,
        "sourcedCount": sum(1 for c in components
                            if c["status"] == STRIP_SOURCED),
        "absentCount": sum(1 for c in components
                           if c["status"] == STRIP_NOT_ON_PAYLOAD),
        "rule": ("Every value in this strip is read from the payload. "
                 "Nothing here is derived; a value computed nowhere is "
                 "reported absent rather than worked out here."),
    }


# ==========================================================================
# THE INFORMED_AUDIT LANE — remaining volume resolved; coder need costed at the
# approved type-specific goal; availability and gap from the lane's OWN
# staffing proxy (D-113), never from the Coding lane
# ==========================================================================
# D-105 added Coding Type/work-function attribution to the allocation grain,
# so remaining audit volume is measured on its own attribution. D-112 retired
# the unconditional coder-need refusal: `CY26_CPH_Goals.xlsx` authors
# type-specific Informed_Audit goal rows, the strict resolver reaches them at
# L0, and the Capacity Needed producer costs the lane with them. D-113 (owner
# ruling 2026-09-14: Gamma Coding and Gamma Informed Audit are separate,
# dedicated teams) gives the lane its own staffing proxy — daily max
# Unique_Coders over Informed_Audit rows only — with its own freshness,
# observation-count and sanity gates, so its capacity gap resolves exactly
# when both its need and its own availability resolve. This lane READS every
# figure from the Capacity Needed lane; it recomputes nothing, never uses the
# observed audit CPH as a goal, never borrows a Coding rate or Coding supply,
# and is never netted against the Coding lane. It stays outside CODING
# headline coder figures; a resolved audit deficit is an independent
# binding-lane candidate under the existing per-lane rule.
INFORMED_AUDIT_LANE_CANNOT_EVALUATE = "CANNOT_EVALUATE"
INFORMED_AUDIT_LANE_RESOLVED = "RESOLVED"

INFORMED_AUDIT_NEED_REASON_RESOLVED = (
    "Remaining Informed_Audit volume is measured on its own work-function "
    "attribution. Coder need is costed at the approved type-specific "
    "Informed_Audit goal rate resolved at L0/L3 for every remaining chart, "
    "read from the Capacity Needed lane; the observed audit CPH is not used "
    "as a goal and no Coding rate is borrowed.")
INFORMED_AUDIT_NEED_REASON_NO_REMAINING = (
    "Remaining Informed_Audit volume is measured on its own work-function "
    "attribution and is zero, so no coder need remains; no rate is applied.")
INFORMED_AUDIT_NEED_REASON_UNCOSTED = (
    "Remaining Informed_Audit volume is measured on its own work-function "
    "attribution. Coder need cannot be evaluated because {charts:,.0f} "
    "chart(s) across {types} Coding Type(s) have no type-specific approved "
    "rate at L0/L3; the observed audit CPH is not used as a goal and no "
    "Coding rate is borrowed.")
INFORMED_AUDIT_NEED_REASON_NO_LANE = (
    "Remaining Informed_Audit volume is measured on its own work-function "
    "attribution. Coder need cannot be evaluated because no Capacity Needed "
    "lane was supplied for this work function; no rate is inferred here.")
INFORMED_AUDIT_GAP_REASON_RESOLVED = (
    "Capacity gap is this lane's own observed lower-bound staffing proxy "
    "(daily max Unique_Coders over Informed_Audit rows only) minus its "
    "approved-goal coder need; Coding supply is never used and the two "
    "lanes are never netted.")
INFORMED_AUDIT_GAP_REASON_NEED_UNRESOLVED = (
    "Capacity gap cannot be evaluated while coder need is unresolved.")
INFORMED_AUDIT_GAP_REASON_NO_LANE = (
    "Capacity gap cannot be evaluated: no Capacity Needed lane was supplied "
    "for this work function.")
INFORMED_AUDIT_GAP_REASON_NO_REMAINING = (
    "Capacity gap is not published: no Informed_Audit volume remains, so no "
    "Capacity Needed lane exists to carry this work function's staffing "
    "proxy; nothing is netted against the Coding lane.")
INFORMED_AUDIT_GAP_REASON_MULTI = (
    "Capacity gap cannot be evaluated as one figure: Informed_Audit is "
    "carried on more than one Source, and per-Source lane gaps are never "
    "netted into a total.")
#: Kept as the name earlier gates import; it carries the resolved-need wording.
INFORMED_AUDIT_LANE_REASON = INFORMED_AUDIT_NEED_REASON_RESOLVED


def informed_audit_lane(windows=None, basis: str = BASIS_PLANNED,
                        capacity_lanes=None) -> dict:
    """§7.4 / D-112 — measured audit remaining; coder need read from the
    Capacity Needed lane(s) for this work function; gap unsupported.

    `capacity_lanes` is the payload's `capacityNeeded.coding` list (or any
    subset). Only lanes whose `workFunction` is `Informed_Audit` are read.
    Passing None means the caller supplied no capacity payload: need stays
    CANNOT_EVALUATE and says so, rather than being derived here.
    """
    windows = build_windows() if windows is None else windows
    lane = [w for w in windows
            if w["workFunction"] == "Informed_Audit"
            and not w.get(f"{basis}Reason")]
    committed = sum(w[f"{basis}ProratedCommitment"] for w in lane)
    attributed = sum(w["attributedActuals"] for w in lane)
    remaining = sum(w[f"{basis}ToCode"] for w in lane)

    ia_lanes = [ln for ln in (capacity_lanes or [])
                if ln.get("workFunction") == "Informed_Audit"]
    uncosted = sum((ln.get("goalUnsupportedCharts") or 0.0) for ln in ia_lanes)
    uncosted_types = sum(int(ln.get("goalUnsupportedTypes") or 0) for ln in ia_lanes)
    needs = [ln.get("neededGoal") for ln in ia_lanes]
    if remaining <= 0:
        coders_needed, need_state = 0.0, INFORMED_AUDIT_LANE_RESOLVED
        need_reason = INFORMED_AUDIT_NEED_REASON_NO_REMAINING
    elif capacity_lanes is None or not ia_lanes:
        coders_needed, need_state = None, INFORMED_AUDIT_LANE_CANNOT_EVALUATE
        need_reason = INFORMED_AUDIT_NEED_REASON_NO_LANE
    elif uncosted > 0 or any(n is None for n in needs) or not all(
            ln.get("goalComplete") for ln in ia_lanes):
        coders_needed, need_state = None, INFORMED_AUDIT_LANE_CANNOT_EVALUATE
        need_reason = INFORMED_AUDIT_NEED_REASON_UNCOSTED.format(
            charts=uncosted, types=uncosted_types)
    else:
        # Hours add, rates do not (D-105.5): each lane's need is already a
        # sum of per-child needs at that child's own approved rate.
        coders_needed, need_state = sum(needs), INFORMED_AUDIT_LANE_RESOLVED
        need_reason = INFORMED_AUDIT_NEED_REASON_RESOLVED

    # D-113: availability and gap are READ from the lane's own proxy. One
    # Source -> mirror its lane; several Sources -> per-lane figures are not
    # netted, so no single gap is published.
    available, avail_state, avail_reason, avail_label = None, None, "", ""
    capacity_gap, gap_state = None, INFORMED_AUDIT_LANE_CANNOT_EVALUATE
    if capacity_lanes is None or not ia_lanes:
        gap_reason = (INFORMED_AUDIT_GAP_REASON_NO_REMAINING if remaining <= 0
                      else INFORMED_AUDIT_GAP_REASON_NO_LANE)
    elif len(ia_lanes) > 1:
        gap_reason = INFORMED_AUDIT_GAP_REASON_MULTI
    else:
        ln = ia_lanes[0]
        avail_state = ln.get("availabilityState")
        avail_reason = ln.get("availabilityReason") or ""
        avail_label = ln.get("availabilityLabel") or ""
        if avail_state == _capacity_needed.AVAIL_RESOLVED:
            available = ln.get("available")
        if need_state != INFORMED_AUDIT_LANE_RESOLVED:
            gap_reason = INFORMED_AUDIT_GAP_REASON_NEED_UNRESOLVED
        elif available is None:
            gap_reason = avail_reason or ln.get("gapBasis") or "Cannot Evaluate"
        elif ln.get("gapGoal") is not None:
            capacity_gap, gap_state = ln["gapGoal"], INFORMED_AUDIT_LANE_RESOLVED
            gap_reason = INFORMED_AUDIT_GAP_REASON_RESOLVED
        else:
            gap_reason = ln.get("gapBasis") or "Cannot Evaluate"
    return {
        "windows": len(lane),
        "clients": sorted({str(w["client"]) for w in lane}),
        # SOUND. Volume arithmetic needs no attribution.
        "proratedCommitment": committed,
        "volumeIsEvaluable": True,
        # Delivery is resolved at the work-function grain.
        "toCode": remaining,
        "toCodeState": INFORMED_AUDIT_LANE_RESOLVED,
        # Coder need: read from the Capacity Needed lane, never derived here.
        "codersNeeded": coders_needed,
        "codersNeededState": need_state,
        "uncostedCharts": uncosted,
        "uncostedTypes": uncosted_types,
        "capacityLanesRead": len(ia_lanes),
        "attributedActuals": attributed,
        "reason": need_reason,
        # Availability and gap: this lane's OWN proxy, read from the capacity
        # lane (D-113); each carries its state and reason separately.
        "availableCoders": available,
        "availabilityState": avail_state,
        "availabilityReason": avail_reason,
        "availabilityLabel": avail_label,
        "capacityGap": capacity_gap,
        "capacityGapState": gap_state,
        "capacityGapReason": gap_reason,
        "suppressedToCodeCharts": 0.0,
        "excludedFromHeadlineCoderFigures": True,
        "productDefectOwner": ("CLOSED by Coding Type/work-function "
                               "attribution; verified at CY.16d"),
    }
