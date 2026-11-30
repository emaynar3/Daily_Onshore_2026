"""Authoritative Inventory Miss analysis and reconciliation.

Business contract:
  * expectation = active, positive onshore Coding commitment at the resolved
    inventory snapshot;
  * matching grain = StandardizedClient x Segment x canonical Program_Bucket;
  * commitment clients resolve through `client_mapping.ClientResolver`
    (exact -> normalized RawClient -> normalized StandardizedClient, D-03),
    the same path every other commitment->client join uses; an unresolved
    client keeps its raw spelling. Actuals and inventory keep the enriched
    `StandardizedClient`-first, raw-exact path (D-35 grain, Housecalls rollup);
  * actuals are context/diagnostics only;
  * `Volume_Commitment` is already onshore volume (D-02); `Pct_Onshore` is
    validated display metadata and never scales the commitment.

The MRM inventory feed has no trusted Source, Review_Type, or season attribution
in the established dashboard contract. Those dimensions are retained as
provenance but are not invented as matching keys.
"""
from __future__ import annotations

import csv
import math
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import client_mapping
import client_pulse
import coding_type as coding_type_map
import paths


MATCH_GRAIN_LABEL = "StandardizedClient|Segment|Program_Bucket"
TERMINAL_STATUSES = {
    "CANCELLED", "CANCELED", "CLOSED", "COMPLETE", "COMPLETED",
    "TERMINATED", "VOID", "VOIDED",
}

OUTCOME_FIELDS = [
    "Client", "Standardized_Client", "Raw_Client", "Sources", "Segment",
    "Program_Bucket", "Raw_Program_Value", "Program_Normalization_Source",
    "Project_Years", "Inventory_Snapshot_Date", "Snapshot_Date_Source",
    "Planned_Effective_Commitment_Start", "Completion_Deadline",
    "Commitment_Status", "Commitment_Row_IDs", "Volume_Commitment",
    "Pct_Onshore", "Effective_Onshore_Volume", "Active_As_Of_Snapshot",
    "Has_Current_Inventory", "Current_Inventory_Quantity",
    "Has_Historical_Actuals", "Oldest_Actual_Date", "Latest_Actual_Date",
    "Recent_Actuals_Indicator", "Miss_Type", "Actionability", "Severity",
    "Expected_Inventory_Reason", "Inclusion_Reason", "Exclusion_Reason",
    "Reason",
    # Wave 3 — Coding Type matching WITHIN the existing grain. The matching
    # grain itself is unchanged (StandardizedClient|Segment|Program_Bucket),
    # so `Miss_Type`, the miss/diagnostic split and the reconciliation are
    # byte-identical to before; these columns add the type-level answer that
    # the grain alone could not give.
    "Coding_Types_Committed", "Coding_Types_In_Inventory",
    "Coding_Type_Inventory_Match", "Coding_Type_Match_Detail",
]

RECONCILIATION_FIELDS = [
    "Previous_Inclusion_Status", "New_Inclusion_Status", "Previous_Reason",
    "New_Reason", "Removal_Reason", "Grain", "Client", "Segment",
    "Program_Bucket", "Sources", "Project_Years", "Commitment_Row_IDs",
    "Planned_Effective_Commitment_Start", "Completion_Deadline",
    "Volume_Commitment", "Pct_Onshore", "Effective_Onshore_Volume",
    "Inventory_Snapshot_Date", "Current_Inventory_Quantity",
    "Has_Historical_Actuals", "Oldest_Actual_Date", "Latest_Actual_Date",
]


def _clean(value) -> str:
    return "" if value is None else str(value).strip()


def _parse_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = _clean(value)
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _iso(value) -> str:
    parsed = _parse_date(value)
    return parsed.isoformat() if parsed else ""


def _finite_number(value) -> tuple[float, bool]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0, False
    return (number, True) if math.isfinite(number) else (0.0, False)


def _std_client(row: dict, mapping: dict,
                resolver: client_mapping.ClientResolver | None = None) -> tuple[str, str]:
    """Return (StandardizedClient, raw Client) for a source row.

    An already-enriched row wins. Otherwise, when a `resolver` is supplied
    (commitment rows only, D-03) the tolerant lookup runs first; the raw-exact
    `mapping.get(raw)` fallback below is what actuals/inventory use and what a
    commitment falls back to when the resolver returns no usable entry.
    """
    raw = _clean(row.get("Client"))
    already = _clean(row.get("StandardizedClient") or row.get("Standardized_Client"))
    if already:
        return already, raw or already
    if resolver is not None:
        resolved = resolver.resolve(raw)
        std = _clean(resolved.get("standardized")) if resolved else ""
        if std:
            return std, raw
    entry = mapping.get(raw) if mapping else None
    std = _clean(entry.get("standardized")) if entry else ""
    return std or raw, raw


def _commitment_resolver(mapping: dict) -> client_mapping.ClientResolver | None:
    """One resolver per analysis, built from the mapping in load order; the
    resolver's own indexes are insertion-ordered, so resolution is
    deterministic. Mirrors `client_pulse.build_all_cards` (None when unmapped)."""
    return client_mapping.ClientResolver(mapping) if mapping else None


def _status_value(row: dict) -> str:
    for field in ("Commitment_Status", "Lifecycle_Status", "Status"):
        value = _clean(row.get(field))
        if value:
            return value
    return ""


def resolve_inventory_snapshot(mrm_inventory: dict) -> dict:
    """Resolve snapshot using explicit metadata, loader metadata, then rows."""
    invalid = []
    for field, source in (
        ("explicit_snapshot_date", "explicit_inventory_snapshot_metadata"),
        ("as_of_date", "explicit_inventory_as_of_metadata"),
        ("latest_snapshot", _clean(mrm_inventory.get("snapshot_resolution_source"))
                            or "validated_inventory_file_metadata"),
    ):
        if field not in mrm_inventory or mrm_inventory.get(field) in (None, ""):
            continue
        parsed = _parse_date(mrm_inventory.get(field))
        if parsed:
            return {"date": parsed.isoformat(), "source": source,
                    "invalid_metadata": invalid}
        invalid.append(f"{field}={mrm_inventory.get(field)!r}")
    valid_row_dates = sorted({
        parsed.isoformat()
        for row in (mrm_inventory.get("rows") or [])
        if (parsed := _parse_date(row.get("SnapshotDate"))) is not None
    })
    if valid_row_dates:
        return {"date": valid_row_dates[-1],
                "source": "maximum_valid_inventory_record_date",
                "invalid_metadata": invalid}
    return {"date": "", "source": "unresolved", "invalid_metadata": invalid}


def _program_info(row: dict, source: str) -> dict:
    """Use the shared canonicalizer with source-appropriate authoritative field."""
    if source == "commitment":
        raw_program = _clean(row.get("Program_Bucket"))
        raw_review = _clean(row.get("Review_Type"))
        if row.get("_program_bucket_canon") not in (None, ""):
            norm = client_pulse.program_bucket_normalization(
                row.get("_program_bucket_canon"))
            known = bool(row.get("_program_normalization_known", norm["known"]))
            raw_used = raw_review or raw_program
            basis = _clean(row.get("_program_normalization_basis")) or "precanonicalized"
        else:
            rt_norm = client_pulse.program_bucket_normalization(raw_review)
            pb_norm = client_pulse.program_bucket_normalization(raw_program)
            if rt_norm["known"]:
                norm, raw_used, basis, known = rt_norm, raw_review, "Review_Type", True
            else:
                norm, raw_used, basis, known = pb_norm, raw_program, "Program_Bucket", pb_norm["known"]
    elif source == "actual":
        raw_used = _clean(row.get("Review_Case") or row.get("Program_Bucket"))
        basis = "Review_Case" if _clean(row.get("Review_Case")) else "Program_Bucket"
        norm = client_pulse.program_bucket_normalization(raw_used)
        known = norm["known"]
    else:
        raw_used = _clean(row.get("_program_bucket_raw") or row.get("Program_Bucket"))
        basis = _clean(row.get("_program_normalization_basis")) or "Program_Bucket"
        norm = client_pulse.program_bucket_normalization(
            row.get("Program_Bucket") or raw_used)
        known = bool(row.get("_program_normalization_known", norm["known"]))
    return {
        "raw": raw_used, "canonical": norm["canonical"], "known": known,
        "normalization_source": f"{basis}:{norm['source']}",
    }


def _commitment_record(row: dict, mapping: dict, snapshot: str,
                       resolver: client_mapping.ClientResolver | None = None) -> dict:
    std, raw_client = _std_client(row, mapping, resolver)
    pinfo = _program_info(row, "commitment")
    _ct = coding_type_map.work_function_for(row.get("Coding_Type"))
    raw_volume = row.get("_volume_commitment_raw", row.get("Volume_Commitment"))
    volume, volume_valid = _finite_number(raw_volume)
    if "_volume_commitment_valid" in row:
        volume_valid = bool(row.get("_volume_commitment_valid")) and volume_valid
    raw_pct = row.get("_pct_onshore_raw", row.get("Pct_Onshore"))
    pct = client_pulse.parse_commitment_percentage(raw_pct)
    if "_pct_onshore_valid" in row and not row.get("_pct_onshore_valid"):
        pct["valid"] = False
    start, deadline = _parse_date(row.get("Start_Date")), _parse_date(row.get("Completion_Deadline"))
    snapshot_date = _parse_date(snapshot)
    status_raw = _status_value(row)
    status_key = "_".join(status_raw.upper().split())
    if not snapshot_date:
        lifecycle, lifecycle_reason = "unresolved", "inventory_snapshot_unresolved"
    elif status_key in TERMINAL_STATUSES:
        lifecycle, lifecycle_reason = "inactive", f"terminal_status_{status_key.lower()}"
    elif start is None or deadline is None:
        lifecycle, lifecycle_reason = "unresolved", "missing_or_invalid_commitment_timing"
    elif start > deadline:
        lifecycle, lifecycle_reason = "unresolved", "commitment_start_after_deadline"
    elif snapshot_date < start:
        lifecycle, lifecycle_reason = "inactive", "commitment_not_started"
    elif snapshot_date > deadline:
        lifecycle, lifecycle_reason = "inactive", "commitment_expired"
    else:
        lifecycle, lifecycle_reason = "active", "within_inclusive_commitment_window"
    if not volume_valid:
        volume_class = "invalid"
    elif volume <= 0:
        volume_class = "nonpositive"
    else:
        volume_class = "positive"
    grain = (std, _clean(row.get("Segment")), pinfo["canonical"])
    return {
        "row": row, "grain": grain, "std": std, "raw_client": raw_client,
        "segment": grain[1], "program": grain[2], **pinfo,
        "volume": volume, "volume_valid": volume_valid,
        "volume_class": volume_class,
        # D-02: effective onshore volume is the keyed onshore commitment itself.
        "effective_onshore_volume": volume if volume_valid else 0.0,
        "pct": pct, "pct_raw": raw_pct,
        "start": start.isoformat() if start else "",
        "deadline": deadline.isoformat() if deadline else "",
        "status": status_raw, "lifecycle": lifecycle,
        "lifecycle_reason": lifecycle_reason,
        "active_positive": lifecycle == "active" and volume_class == "positive",
        "source": _clean(row.get("Source") or row.get("Volume_Source")),
        "project_year": _clean(row.get("Project_Year")),
        "row_id": _clean(row.get("_row_id") or row.get("Commitment_Row_ID")),
        "coding_type": _ct["codingType"], "coding_type_mapped": _ct["mapped"],
    }


def _actual_record(row: dict, mapping: dict) -> dict:
    std, raw_client = _std_client(row, mapping)
    pinfo = _program_info(row, "actual")
    grain = (std, _clean(row.get("Segment")), pinfo["canonical"])
    charts, charts_valid = _finite_number(row.get("Chart_Count", 0))
    return {
        "row": row, "grain": grain, "std": std, "raw_client": raw_client,
        "segment": grain[1], "program": grain[2], **pinfo,
        "date": _iso(row.get("StatusDate")),
        "charts": charts if charts_valid else 0.0,
    }


def _inventory_record(row: dict, mapping: dict) -> dict:
    std, raw_client = _std_client(row, mapping)
    pinfo = _program_info(row, "inventory")
    _ct = coding_type_map.work_function_for(row.get("Coding_Type"))
    grain = (std, _clean(row.get("Segment") or row.get("BusinessSegment")),
             pinfo["canonical"])
    quantity, valid = _finite_number(
        row.get("Total_Open", row.get("Total_Open_BC", row.get("Total_Open_WorkItems", 0))))
    return {
        "row": row, "grain": grain, "std": std, "raw_client": raw_client,
        "segment": grain[1], "program": grain[2], **pinfo,
        "quantity": quantity if valid else 0.0,
        "coding_type": _ct["codingType"], "coding_type_mapped": _ct["mapped"],
    }


def _join(values) -> str:
    return ";".join(sorted({_clean(v) for v in values if _clean(v)}))


def _fmt_number(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _actual_context(records: list[dict], snapshot: str) -> dict:
    dates = sorted({r["date"] for r in records if r["date"]})
    recent = "N"
    snap = _parse_date(snapshot)
    if snap:
        floor = snap - timedelta(days=30)
        if any(floor <= d <= snap for d in (_parse_date(v) for v in dates) if d):
            recent = "Y"
    return {
        "Has_Historical_Actuals": "Y" if records else "N",
        "Oldest_Actual_Date": dates[0] if dates else "",
        "Latest_Actual_Date": dates[-1] if dates else "",
        "Recent_Actuals_Indicator": recent,
    }


#: Per-(grain × committed Coding Type) match outcome. These describe the
#: EVIDENCE, they do not rank it: "no record" and "record with zero open" are
#: different facts and neither is called worse than the other.
CT_PRESENT      = "TYPE_INVENTORY_PRESENT"
CT_NO_RECORD    = "NO_TYPE_INVENTORY_RECORD"
CT_ZERO_OPEN    = "TYPE_INVENTORY_RECORD_ZERO_OPEN"
CT_UNMAPPED     = "TYPE_UNMAPPED_OR_INCOMPATIBLE"
CT_NO_COMMITTED_TYPE = "NO_COMMITTED_CODING_TYPE"


def _coding_type_match(commitments: list[dict], inventory: list[dict]) -> dict:
    """Match committed coding types against inventory coding types INSIDE one
    (client, segment, program bucket) grain.

    The grain is unchanged; this only answers, per committed type, whether the
    inventory feed has anything to say about it. An inventory row whose type
    is not on the allowlist, or a committed type that is not, resolves to
    `TYPE_UNMAPPED_OR_INCOMPATIBLE` — fail closed, never matched by name.
    """
    inv_by_type: dict[str, float] = {}
    inv_unmapped = False
    for r in inventory:
        if not r.get("coding_type_mapped"):
            inv_unmapped = True
            continue
        key = coding_type_map.comparison_key(r.get("coding_type"))
        inv_by_type[key] = inv_by_type.get(key, 0.0) + (r.get("quantity") or 0.0)

    committed_types, detail, outcomes = [], [], []
    for ct in sorted({(r.get("coding_type") or "") for r in commitments}):
        if not ct:
            outcome = CT_NO_COMMITTED_TYPE
        elif not all(r.get("coding_type_mapped", True) for r in commitments
                     if (r.get("coding_type") or "") == ct):
            outcome = CT_UNMAPPED
        else:
            committed_types.append(ct)
            key = coding_type_map.comparison_key(ct)
            if key not in inv_by_type:
                outcome = CT_UNMAPPED if inv_unmapped and not inv_by_type \
                    else CT_NO_RECORD
            elif inv_by_type[key] > 0:
                outcome = CT_PRESENT
            else:
                outcome = CT_ZERO_OPEN
        outcomes.append(outcome)
        detail.append(f"{ct or '(blank)'}={outcome}")

    if not outcomes:
        summary = CT_NO_COMMITTED_TYPE
    elif len(set(outcomes)) == 1:
        summary = outcomes[0]
    else:
        summary = "MIXED"
    return {
        "Coding_Types_Committed": _join(committed_types),
        "Coding_Types_In_Inventory": _join(
            r.get("coding_type") for r in inventory
            if r.get("coding_type_mapped")),
        "Coding_Type_Inventory_Match": summary,
        "Coding_Type_Match_Detail": ";".join(detail),
    }


def _outcome_row(
    grain: tuple, commitments: list[dict], inventory: list[dict], actuals: list[dict],
    snapshot: dict, miss_type: str, actionability: str, severity: str,
    expected_reason: str, inclusion_reason: str = "", exclusion_reason: str = "",
) -> dict:
    std, segment, program = grain
    raw_clients = [r["raw_client"] for r in commitments + inventory + actuals]
    starts = sorted(r["start"] for r in commitments if r["start"])
    deadlines = sorted(r["deadline"] for r in commitments if r["deadline"])
    pct_values = []
    for record in commitments:
        if record["pct"]["valid"]:
            pct_values.append(_fmt_number(record["pct"]["value"]))
        elif record["pct_raw"] not in (None, ""):
            pct_values.append(f"INVALID:{record['pct_raw']}")
    quantity = sum(r["quantity"] for r in inventory)
    volume = sum(r["volume"] for r in commitments if r["volume_valid"])
    effective = sum(r["effective_onshore_volume"] for r in commitments
                    if r["volume_valid"] and r["volume"] > 0)
    active = any(r["active_positive"] for r in commitments)
    statuses = [r["status"] or r["lifecycle_reason"] for r in commitments]
    row = {
        "Client": std, "Standardized_Client": std,
        "Raw_Client": _join(raw_clients),
        "Sources": _join(r["source"] for r in commitments),
        "Segment": segment, "Program_Bucket": program,
        "Raw_Program_Value": _join(r["raw"] for r in commitments + inventory + actuals),
        "Program_Normalization_Source": _join(
            r["normalization_source"] for r in commitments + inventory + actuals),
        "Project_Years": _join(r["project_year"] for r in commitments),
        "Inventory_Snapshot_Date": snapshot["date"],
        "Snapshot_Date_Source": snapshot["source"],
        "Planned_Effective_Commitment_Start": starts[0] if starts else "",
        "Completion_Deadline": deadlines[-1] if deadlines else "",
        "Commitment_Status": _join(statuses),
        "Commitment_Row_IDs": _join(r["row_id"] for r in commitments),
        "Volume_Commitment": _fmt_number(volume),
        "Pct_Onshore": _join(pct_values),
        "Effective_Onshore_Volume": _fmt_number(effective),
        "Active_As_Of_Snapshot": "Y" if active else "N",
        "Has_Current_Inventory": "Y" if inventory else "N",
        "Current_Inventory_Quantity": _fmt_number(quantity),
        **_actual_context(actuals, snapshot["date"]),
        "Miss_Type": miss_type, "Actionability": actionability,
        "Severity": severity, "Expected_Inventory_Reason": expected_reason,
        "Inclusion_Reason": inclusion_reason,
        "Exclusion_Reason": exclusion_reason,
        "Reason": inclusion_reason or exclusion_reason,
        **_coding_type_match(commitments, inventory),
    }
    return row


def _legacy_population(commitments: list[dict], actuals: list[dict],
                       inventory_rows: list[dict], mapping: dict,
                       snapshot_date: str,
                       resolver: client_mapping.ClientResolver | None = None) -> dict:
    """Reproduce the pre-fix candidate/miss contract for reconciliation.

    "Pre-fix" refers to the D-35 candidate/lifecycle contract. Commitment
    clients resolve exactly as in the authoritative path (D-03) so the
    before/after comparison shares one client key and a spelling repair is
    never reported as a removal.
    """
    commit_grains = set()
    for row in commitments:
        std, _ = _std_client(row, mapping, resolver)
        pb = _clean(row.get("_program_bucket_canon") or row.get("Program_Bucket"))
        if std and pb:
            commit_grains.add((std, _clean(row.get("Segment")), pb))
    actual_grains = set()
    for row in actuals:
        std, _ = _std_client(row, mapping)
        rc = _clean(row.get("Review_Case"))
        pb = client_pulse.REVIEW_TYPE_TO_PROGRAM_BUCKET.get(rc, "")
        if std and pb:
            actual_grains.add((std, _clean(row.get("Segment")), pb))
    inv_grains = set()
    inventory_pbs = defaultdict(set)
    for row in inventory_rows:
        std, _ = _std_client(row, mapping)
        pb = _clean(row.get("_program_bucket_raw") or row.get("Program_Bucket"))
        grain = (std, _clean(row.get("Segment") or row.get("BusinessSegment")), pb)
        if std and pb:
            inv_grains.add(grain)
            inventory_pbs[grain[:2]].add(pb)
    candidates = commit_grains | actual_grains
    misses = {}
    for grain in candidates:
        if grain in inv_grains:
            continue
        reason = ("program_bucket_not_in_inventory_file"
                  if inventory_pbs.get(grain[:2]) and grain[2] not in inventory_pbs[grain[:2]]
                  else "no_matching_inventory_row")
        misses[grain] = reason
    return {
        "candidates": candidates, "misses": misses,
        "commit_grains": commit_grains, "actual_grains": actual_grains,
        "inventory_grains": inv_grains, "snapshot": snapshot_date,
    }


def _aggregate_warning(check: str, key: str, severity: str, detail: str,
                       source_file: str) -> dict:
    return {"source_file": source_file, "check": check, "key": key,
            "severity": severity, "detail": detail,
            "category": "inventory_quality"}


def analyze_inventory_misses(
    commitments: list[dict], actuals: list[dict], mrm_inventory: dict,
    mapping: dict | None = None,
) -> dict:
    mapping = mapping or {}
    snapshot = resolve_inventory_snapshot(mrm_inventory or {})
    snapshot_date = snapshot["date"]

    # A raw multi-date fixture is supported; the loader normally has already
    # retained only the resolved latest snapshot.
    inventory_source_rows = list((mrm_inventory or {}).get("rows") or [])
    inventory_rows = [
        row for row in inventory_source_rows
        if not snapshot_date or not _iso(row.get("SnapshotDate"))
        or _iso(row.get("SnapshotDate")) == snapshot_date
    ]
    resolver = _commitment_resolver(mapping)
    commit_records = [_commitment_record(r, mapping, snapshot_date, resolver)
                      for r in commitments]
    actual_records = [_actual_record(r, mapping) for r in actuals]
    inv_records = [_inventory_record(r, mapping) for r in inventory_rows]

    unknown_records = []
    for source, records in (("commitment", commit_records), ("actual", actual_records),
                            ("inventory", inv_records)):
        for record in records:
            if not record["known"]:
                unknown_records.append({"source": source, "raw": record["raw"],
                                        "canonical": record["canonical"]})

    valid_commits = [r for r in commit_records
                     if r["known"] and all(r["grain"])]
    valid_actuals = [r for r in actual_records
                     if r["known"] and all(r["grain"])]
    valid_inventory = [r for r in inv_records
                       if r["known"] and all(r["grain"])]
    commits_by_grain = defaultdict(list)
    actuals_by_grain = defaultdict(list)
    inventory_by_grain = defaultdict(list)
    for record in valid_commits:
        commits_by_grain[record["grain"]].append(record)
    for record in valid_actuals:
        actuals_by_grain[record["grain"]].append(record)
    for record in valid_inventory:
        inventory_by_grain[record["grain"]].append(record)

    outcomes, misses, diagnostics = [], [], []
    all_grains = sorted(set(commits_by_grain) | set(actuals_by_grain) | set(inventory_by_grain))
    for grain in all_grains:
        commits = commits_by_grain.get(grain, [])
        active = [r for r in commits if r["active_positive"]]
        unresolved = [r for r in commits if r["lifecycle"] == "unresolved"
                      and r["volume_class"] == "positive"]
        inactive = [r for r in commits if r["lifecycle"] == "inactive"
                    and r["volume_class"] == "positive"]
        nonpositive = [r for r in commits if r["volume_class"] != "positive"]
        inv = inventory_by_grain.get(grain, [])
        acts = actuals_by_grain.get(grain, [])
        if active:
            if inv:
                row = _outcome_row(
                    grain, active, inv, acts, snapshot,
                    "INVENTORY_PRESENT", "NO_ACTION", "INFO",
                    "Positive active onshore commitment",
                    exclusion_reason="Matching current inventory is present")
                diagnostics.append(row)
            else:
                row = _outcome_row(
                    grain, active, inv, acts, snapshot,
                    "ACTIVE_COMMITMENT_NO_INVENTORY", "ACTION_REQUIRED", "WARN",
                    "Positive active onshore commitment",
                    inclusion_reason=(f"Active onshore commitment has no matching inventory "
                                      f"as of {snapshot_date}"))
                misses.append(row)
        elif unresolved:
            row = _outcome_row(
                grain, unresolved, inv, acts, snapshot,
                "UNRESOLVED_COMMITMENT_TIMING", "DATA_REVIEW", "WARN", "",
                exclusion_reason="Commitment timing cannot be resolved at the inventory snapshot")
            diagnostics.append(row)
        elif inactive:
            row = _outcome_row(
                grain, inactive, inv, acts, snapshot,
                "INACTIVE_COMMITMENT", "INFORMATIONAL", "INFO", "",
                exclusion_reason="No positive commitment is active at the inventory snapshot")
            diagnostics.append(row)
        elif nonpositive:
            row = _outcome_row(
                grain, nonpositive, inv, acts, snapshot,
                "ZERO_ONSHORE_COMMITMENT", "INFORMATIONAL", "INFO", "",
                exclusion_reason="No positive keyed onshore commitment volume")
            diagnostics.append(row)
        elif acts:
            row = _outcome_row(
                grain, [], inv, acts, snapshot,
                "ACTUALS_ONLY_DIAGNOSTIC", "INFORMATIONAL", "INFO", "",
                exclusion_reason=("Historical production exists, but no active commitment "
                                  "currently requires inventory"))
            diagnostics.append(row)
        else:
            row = _outcome_row(
                grain, [], inv, [], snapshot,
                "INVENTORY_WITHOUT_ACTIVE_COMMITMENT", "INFORMATIONAL", "INFO", "",
                exclusion_reason="Current inventory exists without an active commitment at this grain")
            diagnostics.append(row)
        outcomes.append(row)

    legacy = _legacy_population(commitments, actuals, inventory_rows, mapping,
                                snapshot_date, resolver)
    new_miss_by_grain = {(r["Client"], r["Segment"], r["Program_Bucket"]): r for r in misses}
    outcome_by_grain = {(r["Client"], r["Segment"], r["Program_Bucket"]): r for r in outcomes}
    active_grains = {r["grain"] for r in valid_commits if r["active_positive"]}

    reconciliation_rows = []
    removal_counts = Counter({
        "Actuals-only": 0,
        "Commitment not active": 0,
        "Zero effective onshore volume": 0,
        "Program alias resolved": 0,
        "Duplicate grain": 0,
        "Invalid commitment timing": 0,
        "Other": 0,
    })
    recon_grains = sorted(legacy["candidates"] | active_grains)
    for grain in recon_grains:
        previous_in = grain in legacy["misses"]
        canonical_grain = (grain[0], grain[1],
                           client_pulse._canon_program_bucket(grain[2]))
        new_row = new_miss_by_grain.get(canonical_grain)
        outcome = outcome_by_grain.get(canonical_grain)
        new_in = new_row is not None
        removal = ""
        if previous_in and not new_in:
            records = commits_by_grain.get(canonical_grain, [])
            if canonical_grain in inventory_by_grain and grain not in legacy["inventory_grains"]:
                removal = "Program alias resolved"
            elif not records:
                removal = "Actuals-only"
            elif any(r["lifecycle"] == "unresolved" and r["volume_class"] == "positive"
                     for r in records):
                removal = "Invalid commitment timing"
            elif not any(r["volume_class"] == "positive" for r in records):
                removal = "Zero effective onshore volume"
            elif not any(r["active_positive"] for r in records):
                removal = "Commitment not active"
            else:
                removal = "Other"
            removal_counts[removal] += 1
        source_row = new_row or outcome or _outcome_row(
            canonical_grain, commits_by_grain.get(canonical_grain, []),
            inventory_by_grain.get(canonical_grain, []),
            actuals_by_grain.get(canonical_grain, []), snapshot,
            "NOT_NEW_CANDIDATE", "INFORMATIONAL", "INFO", "",
            exclusion_reason="Not an active commitment candidate")
        reconciliation_rows.append({
            "Previous_Inclusion_Status": "Y" if previous_in else "N",
            "New_Inclusion_Status": "Y" if new_in else "N",
            "Previous_Reason": legacy["misses"].get(grain,
                              "inventory_present" if grain in legacy["candidates"] else "not_candidate"),
            "New_Reason": source_row["Miss_Type"], "Removal_Reason": removal,
            "Grain": " | ".join(canonical_grain),
            "Client": source_row["Client"], "Segment": source_row["Segment"],
            "Program_Bucket": source_row["Program_Bucket"],
            "Sources": source_row["Sources"], "Project_Years": source_row["Project_Years"],
            "Commitment_Row_IDs": source_row["Commitment_Row_IDs"],
            "Planned_Effective_Commitment_Start": source_row["Planned_Effective_Commitment_Start"],
            "Completion_Deadline": source_row["Completion_Deadline"],
            "Volume_Commitment": source_row["Volume_Commitment"],
            "Pct_Onshore": source_row["Pct_Onshore"],
            "Effective_Onshore_Volume": source_row["Effective_Onshore_Volume"],
            "Inventory_Snapshot_Date": source_row["Inventory_Snapshot_Date"],
            "Current_Inventory_Quantity": source_row["Current_Inventory_Quantity"],
            "Has_Historical_Actuals": source_row["Has_Historical_Actuals"],
            "Oldest_Actual_Date": source_row["Oldest_Actual_Date"],
            "Latest_Actual_Date": source_row["Latest_Actual_Date"],
        })

    # These two reconciliation measures are source-row counts (the table labels
    # say rows); candidate/miss/removal measures remain grain counts.
    inactive_legacy_misses = sum(
        1 for record in valid_commits
        if record["lifecycle"] == "inactive"
        and record["volume_class"] == "positive"
        and record["grain"] in legacy["misses"]
    )
    zero_legacy_misses = sum(
        1 for record in valid_commits
        if record["volume_class"] != "positive"
        and record["grain"] in legacy["misses"]
    )
    after_program_mismatch = sum(
        1 for row in misses
        if any(g[:2] == (row["Client"], row["Segment"])
               for g in inventory_by_grain)
    )
    before = {
        "Total candidate grains": len(legacy["candidates"]),
        "Inventory misses": len(legacy["misses"]),
        "Commitment-based misses": sum(g in legacy["commit_grains"] for g in legacy["misses"]),
        "Actuals-only misses": sum(g not in legacy["commit_grains"] for g in legacy["misses"]),
        "Inactive commitment rows included": inactive_legacy_misses,
        "Zero-onshore commitment rows included": zero_legacy_misses,
        "Program mismatch misses": sum(
            reason == "program_bucket_not_in_inventory_file"
            for reason in legacy["misses"].values()),
        "Unknown program values": len(unknown_records),
    }
    after = {
        "Total candidate grains": len(active_grains),
        "Inventory misses": len(misses),
        "Commitment-based misses": len(misses),
        "Actuals-only misses": 0,
        "Inactive commitment rows included": 0,
        "Zero-onshore commitment rows included": 0,
        "Program mismatch misses": after_program_mismatch,
        "Unknown program values": len(unknown_records),
    }

    warnings = []
    if not snapshot_date:
        warnings.append(_aggregate_warning(
            "inventory_snapshot_unresolved", "MRM", "ERROR",
            "No authoritative inventory snapshot date could be resolved; "
            "authoritative Inventory Misses are suppressed",
            paths.INVENTORY_MRM_CSV.name))
    invalid_snapshots = int((mrm_inventory or {}).get("invalid_snapshot_count") or 0)
    invalid_snapshots += len(snapshot.get("invalid_metadata") or [])
    if invalid_snapshots:
        warnings.append(_aggregate_warning(
            "inventory_snapshot_invalid", str(invalid_snapshots), "WARN",
            f"{invalid_snapshots} malformed inventory snapshot value(s) were ignored",
            paths.INVENTORY_MRM_CSV.name))
    unknown_counts = Counter((r["source"], r["raw"] or "<blank>") for r in unknown_records)
    for (source, raw), count in sorted(unknown_counts.items()):
        warnings.append(_aggregate_warning(
            "inventory_program_unknown", f"{source}:{raw}", "WARN",
            f"{count} {source} row(s) use unmapped Program_Bucket value {raw!r}; "
            "preserved as an unknown normalized value and excluded from authoritative matching",
            {"commitment": paths.COMMITMENTS_XLSX.name,
             "actual": paths.DAILY_ONSHORE_CSV.name,
             "inventory": paths.INVENTORY_MRM_CSV.name}[source]))
    invalid_pct = [r for r in commit_records if not r["pct"]["valid"]]
    if invalid_pct:
        warnings.append(_aggregate_warning(
            "commitment_percentage_invalid", str(len(invalid_pct)), "WARN",
            f"{len(invalid_pct)} commitment row(s) have invalid/missing Pct_Onshore; "
            "display metadata only under D-02, so commitment volume was not scaled",
            paths.COMMITMENTS_XLSX.name))
    unresolved_timing = [r for r in commit_records
                         if r["lifecycle"] == "unresolved" and r["volume_class"] == "positive"]
    if unresolved_timing:
        warnings.append(_aggregate_warning(
            "commitment_timing_unresolved", str(len(unresolved_timing)), "WARN",
            f"{len(unresolved_timing)} positive commitment row(s) lack authoritative active timing "
            "and were excluded from actionable Inventory Misses",
            paths.COMMITMENTS_XLSX.name))
    duplicate_active = {g: rows for g, rows in commits_by_grain.items()
                        if sum(r["active_positive"] for r in rows) > 1}
    if duplicate_active:
        warnings.append(_aggregate_warning(
            "duplicate_active_commitment_grain", str(len(duplicate_active)), "INFO",
            f"{len(duplicate_active)} active grain(s) contain multiple commitment rows; "
            f"expectation was deduplicated at {MATCH_GRAIN_LABEL} and row IDs remain auditable",
            paths.COMMITMENTS_XLSX.name))
    actuals_without_active = sum(
        1 for grain in actuals_by_grain
        if not any(r["active_positive"] for r in commits_by_grain.get(grain, [])))
    if actuals_without_active:
        warnings.append(_aggregate_warning(
            "actuals_without_active_commitment", str(actuals_without_active), "INFO",
            f"{actuals_without_active} historical actual-production grain(s) have no active "
            "commitment; retained as informational diagnostics only",
            paths.DAILY_ONSHORE_CSV.name))
    if misses:
        warnings.append(_aggregate_warning(
            "active_commitment_inventory_miss", str(len(misses)), "WARN",
            f"{len(misses)} active positive onshore commitment grain(s) have no matching "
            f"inventory as of {snapshot_date}", paths.INVENTORY_MRM_CSV.name))
    _unowned_grains = [grain for grain in inventory_by_grain
                       if not any(r["active_positive"]
                                  for r in commits_by_grain.get(grain, []))]
    inventory_without_active = len(_unowned_grains)
    if inventory_without_active:
        # A grain COUNT with no magnitude told a reader nothing actionable:
        # thirteen grains could be thirteen units or a hundred thousand. The
        # unit total and the largest offenders travel with it now, because
        # the size of an unowned queue is the whole reason to look at it.
        _unowned_units = 0.0
        _by_grain_units: list[tuple[float, str]] = []
        for grain in _unowned_grains:
            # `quantity` is the record's coerced open count (`_inventory_record`);
            # the raw `Total_Open` cell does not survive onto the record itself.
            _u = sum((r.get("quantity") or 0.0)
                     for r in inventory_by_grain.get(grain, []))
            _unowned_units += _u
            _by_grain_units.append((_u, " / ".join(str(g) for g in grain)))
        _top = "; ".join(f"{lbl}={u:,.0f}" for u, lbl in
                         sorted(_by_grain_units, key=lambda x: (-x[0], x[1]))[:3])
        warnings.append(_aggregate_warning(
            "inventory_without_active_commitment", str(inventory_without_active), "INFO",
            f"{inventory_without_active} current inventory grain(s) have no active "
            f"commitment, carrying {_unowned_units:,.0f} open unit(s). "
            f"Largest: {_top}",
            paths.INVENTORY_MRM_CSV.name))

    return {
        "snapshot": snapshot, "matching_grain": MATCH_GRAIN_LABEL,
        "misses": sorted(misses, key=lambda r: (r["Client"], r["Segment"], r["Program_Bucket"])),
        "diagnostics": sorted(diagnostics, key=lambda r: (
            r["Miss_Type"], r["Client"], r["Segment"], r["Program_Bucket"])),
        "outcomes": outcomes, "unknown_program_records": unknown_records,
        "dq_warnings": warnings, "legacy": legacy,
        "reconciliation_rows": reconciliation_rows,
        "reconciliation_summary": {"before": before, "after": after,
                                   "removals": dict(removal_counts)},
    }


def write_csv(path: str | Path, rows: list[dict], fields: list[str]) -> int:
    path = Path(path)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fields})
    return len(rows)


def write_inventory_misses(path: str | Path, analysis: dict) -> int:
    return write_csv(path, analysis.get("misses") or [], OUTCOME_FIELDS)


def write_inventory_diagnostics(path: str | Path, analysis: dict) -> int:
    return write_csv(path, analysis.get("diagnostics") or [], OUTCOME_FIELDS)


def write_reconciliation(path: str | Path, analysis: dict) -> int:
    return write_csv(path, analysis.get("reconciliation_rows") or [],
                     RECONCILIATION_FIELDS)
