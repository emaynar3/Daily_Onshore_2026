"""Centralized client name mapping.

Two layers:
  Layer 1 — RawClient -> StandardizedClient
  Layer 2 — RawClient -> Group (parent rollup)

Mapping is applied at load time on every source file with a Client column.
Unmapped raws are passed through unchanged and reported via write_unmapped_report().

The original `Client` value on each row is preserved (callers that need the raw
key for downstream joins — e.g., the CPH goals lookup, which is keyed on raw
client per Phase 1 design — read it from `Client`). The enrichment writes
`StandardizedClient`, `Group`, `Is_Key_Account`, and `MappingStatus` alongside.
"""
from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path
from typing import Iterable

import paths

MAPPING_FILE_DEFAULT = paths.CLIENT_MAPPING_CSV
UNMAPPED_REPORT_DEFAULT = paths.UNMAPPED_REPORT

STATUS_NEEDS_MAPPING = "NEEDS_MAPPING"
STATUS_EXISTING = "EXISTING"
STATUS_CASE_RESOLVED = "CASE_RESOLVED"


class CaseInsensitiveMapping(dict):
    """RawClient dict whose lookups fall back to a strip+casefold match.

    Exact keys always win, so rows that exist today resolve byte-identically
    (including the last-row-wins behavior of conflicting duplicates). Only a
    raw value with no exact key falls back to the normalized index, which is
    what lets a single mapping row cover `Aetna`, `AETNA` and `aetna`.
    Iteration and items() still expose the stored RawClient keys only.
    """

    def __init__(self, *args, **kwargs):
        super().__init__()
        self._norm: dict[str, dict] = {}
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self._norm[_norm_client(key)] = value

    def _resolve(self, key):
        if key in self.keys():
            return super().__getitem__(key)
        if isinstance(key, str):
            return self._norm.get(_norm_client(key))
        return None

    def get(self, key, default=None):
        entry = self._resolve(key)
        return default if entry is None else entry

    def __getitem__(self, key):
        entry = self._resolve(key)
        if entry is None:
            raise KeyError(key)
        return entry

    def __contains__(self, key):
        return self._resolve(key) is not None


def load_mapping(path: str | Path) -> dict:
    """Load Client_Mapping.csv into a dict keyed on RawClient.

    Lookups on the returned mapping are case-insensitive (see
    CaseInsensitiveMapping), so one row per client is enough.

    Phase 5.5: RawClient, StandardizedClient, and Group are all
    `.strip()`-trimmed at load time so trailing/leading whitespace in the
    source CSV cannot create phantom Group duplicates downstream
    (e.g., 'CareSource' vs 'CareSource '). Smoke gate 5.5.A asserts the
    raw-CSV form has no canonical-collapsing duplicates as a quality check.

    Returns:
        {
            raw_client: {
                "standardized": str,   # may be empty for NEEDS_MAPPING
                "group": str,          # may be empty
                "is_key_account": bool,
                "status": str,
                "notes": str,
            }
        }
    """
    path = Path(path)
    mapping = CaseInsensitiveMapping()
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            raw = (row.get("RawClient") or "").strip()
            if not raw:
                continue
            mapping[raw] = {
                "standardized": (row.get("StandardizedClient") or "").strip(),
                "group": (row.get("Group") or "").strip(),
                "is_key_account": (row.get("Is_Key_Account") or "").strip().upper() == "Y",
                "status": (row.get("Status") or "").strip(),
                "notes": (row.get("Notes") or "").strip(),
            }
    return mapping


def find_canonical_group_dupes(path: str | Path) -> dict[str, list[str]]:
    """Phase 5.5 quality check: scan RAW CSV (pre-strip) and return any
    Group strings that collapse to the same canonical form via .strip().

    Example: if CSV has rows with Group='CareSource' AND Group='CareSource ',
    this returns {'CareSource': ['CareSource', 'CareSource ']}. Empty when
    clean.

    Used by smoke gate 5.5.A to surface mapping-file hygiene issues that
    would otherwise be silently fixed by load_mapping's strip-on-load.
    """
    path = Path(path)
    raw_groups: set[str] = set()
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            raw = (row.get("Group") or "")
            if raw.strip():
                raw_groups.add(raw)
    canonical_to_raw: dict[str, list[str]] = defaultdict(list)
    for g in raw_groups:
        canonical_to_raw[g.strip()].append(g)
    return {canon: variants for canon, variants in canonical_to_raw.items() if len(variants) > 1}


def _norm_client(s: str | None) -> str:
    """Normalized client key for tolerant matching: strip + casefold."""
    return (s or "").strip().casefold()


class ClientResolver:
    """Tolerant `Client` -> mapping-entry resolver for the commitment join.

    `load_mapping` keys only on exact RawClient. The commitments file is
    operationally keyed with canonical / standardized names and inconsistent
    casing (e.g. ``Optum at Home``, ``OptumCare``, ``WellMed``), so a single
    exact lookup silently drops them — and with them whole Key Account / Pulse
    cards. This resolver layers normalized-RawClient and normalized-
    StandardizedClient fallbacks on top of the exact lookup, WITHOUT changing
    `load_mapping`'s return value (callers that pass the plain dict still work).

    resolve(raw) precedence:
      1. exact RawClient        — byte-identical to ``mapping.get(raw)``; never
                                   regresses a currently-correct mapping.
      2. normalized RawClient   — strip+casefold match -> status CASE_RESOLVED.
      3. normalized StandardizedClient (consolidated) -> status CASE_RESOLVED.
      4. None                   — truly unmapped.

    The StandardizedClient index consolidates every RawClient row sharing a
    StandardizedClient into one record:
      - is_key_account: Y wins (True if any contributing row is Y) — matches the
        sticky-Y rule in build_all_cards.
      - group: the single non-empty Group. Conflicting non-empty Groups for one
        StandardizedClient are recorded in `group_conflicts` and resolved
        deterministically (first alphabetically) so the build stays reproducible.

    Scope: this tolerant matching is for the commitment join only. Actuals /
    inventory / the CPH-goals resolver keep their strict raw-exact behavior.
    """

    def __init__(self, mapping: dict):
        self._exact = mapping
        self._by_raw_norm: dict[str, dict] = {}
        self._by_std_norm: dict[str, dict] = {}
        self.group_conflicts: list[tuple[str, list[str]]] = []

        # Normalized RawClient index — only usable (non-empty standardized)
        # entries, so a NEEDS_MAPPING raw can't shadow a StandardizedClient hit.
        for raw, entry in mapping.items():
            if not entry.get("standardized"):
                continue
            self._by_raw_norm.setdefault(_norm_client(raw), entry)

        # Consolidated StandardizedClient index.
        accum: dict[str, dict] = {}
        for entry in mapping.values():
            std = entry.get("standardized") or ""
            if not std:
                continue
            acc = accum.setdefault(
                _norm_client(std),
                {"standardized": std, "groups": set(), "is_key_account": False},
            )
            grp = entry.get("group") or ""
            if grp:
                acc["groups"].add(grp)
            if entry.get("is_key_account"):
                acc["is_key_account"] = True
        for key, acc in accum.items():
            groups = sorted(acc["groups"])
            if len(groups) > 1:
                self.group_conflicts.append((acc["standardized"], groups))
            self._by_std_norm[key] = {
                "standardized": acc["standardized"],
                "group": groups[0] if groups else "",
                "is_key_account": acc["is_key_account"],
                "status": STATUS_CASE_RESOLVED,
                "notes": "",
            }

    def resolve(self, raw: str | None) -> dict | None:
        """Return a mapping entry for `raw` (see precedence in the class doc),
        or None if truly unmapped. Entries matched only via normalization or the
        StandardizedClient fallback carry status == STATUS_CASE_RESOLVED."""
        if raw is None:
            return None
        # 1. exact RawClient — preserve today's precise behavior, never regress.
        if raw in self._exact:
            return self._exact[raw]
        key = _norm_client(raw)
        if not key:
            return None
        # 2. normalized RawClient.
        entry = self._by_raw_norm.get(key)
        if entry is not None:
            return {**entry, "status": STATUS_CASE_RESOLVED}
        # 3. normalized StandardizedClient (consolidated).
        cons = self._by_std_norm.get(key)
        if cons is not None:
            return dict(cons)
        # 4. truly unmapped.
        return None

    def resolution_kind(self, raw: str | None) -> str:
        """Classify resolve(raw) for observability: 'exact' (usable exact
        RawClient), 'soft' (resolved only via normalization / StandardizedClient
        fallback), or 'unmapped' (no usable standardized name)."""
        entry = self.resolve(raw)
        if entry is None or not entry.get("standardized"):
            return "unmapped"
        return "soft" if entry.get("status") == STATUS_CASE_RESOLVED else "exact"


def write_mapping_conflicts(conflicts: list, path: str | Path) -> int:
    """Write mapping_conflicts.csv (one row per StandardizedClient that maps to
    multiple non-empty Groups). Returns row count written."""
    path = Path(path)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["StandardizedClient", "ConflictingGroups", "ChosenGroup", "Notes"])
        for std, groups in sorted(conflicts):
            w.writerow([
                std, "; ".join(groups), groups[0] if groups else "",
                "auto-resolved: first alphabetically",
            ])
    return len(conflicts)


def apply_mapping(
    rows: Iterable[dict],
    mapping: dict,
    raw_col: str = "Client",
    source_file: str | None = None,
    unmapped_tracker: dict | None = None,
) -> list[dict]:
    """Enrich each row with StandardizedClient / Group / Is_Key_Account / MappingStatus.

    The raw value at `raw_col` is preserved untouched.

    Pass-through behavior when the raw value is missing from `mapping` OR
    has Status == NEEDS_MAPPING OR has empty StandardizedClient:
      - StandardizedClient = raw value (so downstream group-bys still work)
      - Group = "" (callers should treat empty Group as "ungrouped")
      - Is_Key_Account = False
      - MappingStatus = "UNMAPPED" or the entry's Status field

    Side-effect: when `unmapped_tracker` is provided, raws that fall back to
    pass-through are recorded as
        unmapped_tracker[raw] = set of source_file strings
    """
    out = []
    for row in rows:
        raw = (row.get(raw_col) or "").strip()
        entry = mapping.get(raw)

        if entry and entry["standardized"]:
            row["StandardizedClient"] = entry["standardized"]
            row["Group"] = entry["group"]
            row["Is_Key_Account"] = entry["is_key_account"]
            row["MappingStatus"] = entry["status"] or STATUS_EXISTING
        else:
            row["StandardizedClient"] = raw
            row["Group"] = ""
            row["Is_Key_Account"] = False
            row["MappingStatus"] = entry["status"] if entry else "UNMAPPED"
            if unmapped_tracker is not None and raw:
                unmapped_tracker.setdefault(raw, set())
                if source_file:
                    unmapped_tracker[raw].add(source_file)
        out.append(row)
    # Housecalls rollup is part of standardization, so it runs here — every
    # consumer (dashboard, O-G, smoke) sees the same grain and can't diverge.
    apply_housecalls_rollup(out)
    return out


# Housecalls is a program tracked by SEGMENT, not by individual plan. Its work is
# rolled up to one synthetic "Housecalls" client/group so commitments, actuals and
# inventory align on the same grain (commitments already use Client="Housecalls";
# this brings the per-plan actuals into line and collapses the per-plan inventory-
# miss noise). Bucket-conditional — a plan's non-housecalls work (Chart_Review /
# IOA) is untouched.
HOUSECALLS_ROLLUP_CLIENT = "Housecalls"


def apply_housecalls_rollup(rows: Iterable[dict]) -> int:
    """Reassign StandardizedClient + Group to HOUSECALLS_ROLLUP_CLIENT for rows whose
    program bucket is Housecalls — identified by the literal 'Housecalls' in
    Program_Bucket (commitments / gamma / inventory) or Review_Case (coding actuals).
    Mutates rows in place; returns the count rewritten. Call AFTER apply_mapping."""
    n = 0
    for row in rows:
        pb = str(row.get("Program_Bucket") or "").strip().lower()
        rc = str(row.get("Review_Case") or "").strip().lower()
        if pb == "housecalls" or rc == "housecalls":
            row["StandardizedClient"] = HOUSECALLS_ROLLUP_CLIENT
            row["Group"] = HOUSECALLS_ROLLUP_CLIENT
            n += 1
    return n


def write_unmapped_report(
    unmapped_tracker: dict, path: str | Path, mapping: dict | None = None,
) -> int:
    """Write unmapped_clients.csv. Returns row count written.

    When `mapping` is provided, SuggestedGroup/Notes are pre-filled from
    soft evidence so the report reads as an approval worklist instead of a
    blank inventory: a strip+casefold match against an existing RawClient
    or StandardizedClient proposes that entry's Group; a shared leading
    token (e.g. 'UHC TX' vs existing 'UHC C-S' rows) proposes the family's
    Group when the family is unambiguous. Suggestions are report-only —
    nothing reads them back; VH still owns the Client_Mapping.csv row.
    """
    path = Path(path)
    by_norm: dict[str, dict] = {}
    prefix_groups: dict[str, set] = {}

    def _squash(s: str) -> str:
        # space-insensitive variant so 'Care Source' finds 'CareSource'
        return _norm_client(s).replace(" ", "")

    if mapping:
        for raw, entry in mapping.items():
            if not entry.get("standardized"):
                continue
            by_norm.setdefault(_norm_client(raw), entry)
            by_norm.setdefault(_norm_client(entry["standardized"]), entry)
            by_norm.setdefault(_squash(raw), entry)
            by_norm.setdefault(_squash(entry["standardized"]), entry)
            group = entry.get("group") or ""
            token = (raw or "").strip().split(" ")[0].casefold()
            if group and len(token) >= 3:
                prefix_groups.setdefault(token, set()).add(group)

    def _suggest(raw: str) -> tuple[str, str]:
        hit = by_norm.get(_norm_client(raw)) or by_norm.get(_squash(raw))
        if hit:
            return (hit.get("group") or hit.get("standardized") or "",
                    f"near-match of existing entry "
                    f"'{hit.get('standardized') or ''}' (case/space variant)")
        token = (raw or "").strip().split(" ")[0].casefold()
        groups = prefix_groups.get(token, set())
        if len(groups) == 1:
            return (next(iter(groups)),
                    f"family guess via shared leading token {token.upper()!r}"
                    f" — verify before adopting")
        return "", ""

    items = sorted(unmapped_tracker.items())
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["RawClient", "SourceFiles", "SuggestedGroup", "Notes"])
        for raw, sources in items:
            suggested, note = _suggest(raw) if mapping else ("", "")
            w.writerow([raw, "; ".join(sorted(sources)), suggested, note])
    return len(items)


def write_goals_client_diff(
    actuals_clients: set[str],
    goals_clients: set[str],
    path: str | Path,
) -> dict:
    """Diff Client values between actuals and the goals file.

    Phase 3.3 (LOCKED): callers pass StandardizedClient sets on both
    sides (orchestrator does the normalization via Client_Mapping). The
    function itself stays vocabulary-agnostic — set diff in / set diff
    out — but the CSV header reads `StandardizedClient` to reflect the
    semantic the orchestrator emits.

    Flagged buckets:
      - actuals_only: standardized Client values present in actuals but
        not in goals → these will fall back during CPH lookup
      - goals_only: standardized Client values present in goals but
        never seen in actuals → dead/stale goal rows

    Returns: {"actuals_only": int, "goals_only": int, "in_both": int}
    """
    path = Path(path)
    actuals_only = sorted(actuals_clients - goals_clients)
    goals_only = sorted(goals_clients - actuals_clients)
    in_both = actuals_clients & goals_clients

    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["StandardizedClient", "Side"])
        for c in actuals_only:
            w.writerow([c, "actuals_only"])
        for c in goals_only:
            w.writerow([c, "goals_only"])
    return {
        "actuals_only": len(actuals_only),
        "goals_only": len(goals_only),
        "in_both": len(in_both),
    }


def summarize_mapping_coverage(rows: Iterable[dict]) -> dict:
    """Quick stats for orchestrator log: how many rows hit each MappingStatus."""
    counts = defaultdict(int)
    for r in rows:
        counts[r.get("MappingStatus", "UNKNOWN")] += 1
    return dict(counts)
