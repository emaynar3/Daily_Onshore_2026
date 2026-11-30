"""Daily Commercial Exec Report — standalone business report.

One row per commitment grain TOOL x PROJECT YEAR x SEGMENT x CLIENT x PROGRAM x
CODING TYPE for commercial (non-UHC) MRM and MCC work, written to
``Daily Commercial Exec Report.csv`` in the project root (overwritten each run).

Run standalone:
    python Code/daily_commercial_exec_report.py
    python Code/daily_commercial_exec_report.py --refresh
        (first re-runs Queries/Open_Inventory_MCC.sql and
         Queries/Received_Inventory_MRM.sql into Data_Source)
    python Code/daily_commercial_exec_report.py --as-of 2026-11-12

Scope
-----
TOOL     MRM = Volume_Source "MRM"; MCC = Volume_Source "Episource" (the MCC
         Spark coding platform). Gamma is out of scope.
Rows     Every MRM / MCC row of Onshore_Commitments_v2.xlsx rolled up to the
         report grain, except rows whose Completion_Deadline passed more than
         30 days before the run date, and except UHC clients: Client_Mapping groups UHC and
         OptumHealth are dropped. Feeds that carry the ISUHC flag (MRM coding
         actuals) drop ISUHC = 1 rows instead. Housecalls keeps its XLHEALTH
         work in both OPEN and COMPLETED.
PROGRAM  Commitment Program_Bucket; HCR stays its own program (also when it is
         authored as Program_Bucket Chart_Review with Review_Type HCR).

Columns
-------
COMPLETION DEADLINE Commitment Completion_Deadline (latest one when several
                    commitment rows roll up into the report row).
FORECASTED          Sum of Volume_Commitment.
RECVD               Charts received in the current calendar year (any Project
                    Year), the dashboard's year basis.
                    MCC: charts in statuses 1 - 10 (Raw ... Delivered, Hold)
                    created this year (Open_Inventory_MCC.csv).
                    MRM: onshore-eligible charts whose Retrieval status is
                    RECVD, received this year (Received_Inventory_MRM.csv). A
                    received chart has no coding type yet, so it counts on FTC
                    rows (first coding pass) only; other MRM coding types are
                    blank. It is an actual count, so it can sit below OPEN +
                    COMPLETED where offshore-eligible charts were coded onshore
                    or charts were received before this year.
TO GET              FORECASTED - RECVD (where RECVD is filled).
OPEN                MCC: 1 - Raw + 2 - L1 WIP (Open_Inventory_MCC.csv).
                    MRM: latest Open_Inventory_MRM.csv snapshot (CREATED,
                    ASSIGNED, INPROGRESS, ESCALATED).
COMPLETED           Every completion that matches the row (Project Year,
                    Segment, Client, Program, Coding Type) through the run date,
                    regardless of the commitment Start_Date. MCC: 3 - L1
                    Complete ... 9 - Delivered by L1 finish date. MRM:
                    Daily_Onshore_2026.csv (the dashboard's completed
                    definition, calendar year 2026).
TO CODE             FORECASTED - COMPLETED.
MONTH GOAL          DAILY GOAL x business days of the current month inside the
                    commitment window, capped at what was left to code when the
                    month started (TO CODE + COMPLETED MTD), so MTD GAP never
                    exceeds TO CODE. Once the deadline has passed, the full cap
                    is due.
COMPLETED MTD       COMPLETED, completion date in the current month.
MTD GAP             MONTH GOAL - COMPLETED MTD.
DAILY GOAL          TO CODE / business days left (Mon-Fri, run date through
                    Completion_Deadline; from Start_Date when not started yet);
                    all remaining TO CODE once the deadline has passed.
COMPLETED PREV DAY  COMPLETED, completion date = two business days before the
                    run date (the last fully loaded day: the Episource view
                    loads once a day around 5 AM and holds only part of the
                    previous day's work). Same date for MRM and MCC.
Daily GAP           DAILY GOAL - COMPLETED PREV DAY.
PREV DAY DATE       The date COMPLETED PREV DAY covers (last column).
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import business_days
import client_mapping
import client_pulse
import coding_type
import execution_clock
import Onshore_Monthly_Tracker as tracker
import paths

REPORT_CSV = paths.ROOT / "Daily Commercial Exec Report.csv"
INVENTORY_MCC_CSV = paths.DATA_DIR / "Open_Inventory_MCC.csv"
MCC_QUERY_SQL = paths.ROOT / "Queries" / "Open_Inventory_MCC.sql"
RECEIVED_MRM_CSV = paths.DATA_DIR / "Received_Inventory_MRM.csv"
RECEIVED_MRM_SQL = paths.ROOT / "Queries" / "Received_Inventory_MRM.sql"
QUERY_RUNNER_PY = paths.ROOT / "Queries" / "Onshore_Query_Run.py"

COLUMNS = [
    "TOOL", "PROJECT YEAR", "SEGMENT", "CLIENT", "PROGRAM", "CODING TYPE",
    "COMPLETION DEADLINE",
    "FORECASTED", "RECVD", "TO GET", "OPEN", "COMPLETED", "TO CODE",
    "MONTH GOAL", "COMPLETED MTD", "MTD GAP", "DAILY GOAL",
    "COMPLETED PREV DAY", "Daily GAP", "PREV DAY DATE",
]

# Commitments whose Completion_Deadline passed more than this many calendar
# days before the run date are left out of the report.
DEADLINE_GRACE_DAYS = 30

TOOL_MRM = "MRM"
TOOL_MCC = "MCC"
TOOL_BY_SOURCE = {"MRM": TOOL_MRM, "Episource": TOOL_MCC}

UHC_GROUPS = frozenset({"UHC", "OptumHealth"})
HOUSECALLS_LANE = "HOUSECALLS"
# Business decision: Housecalls keeps its XLHEALTH work. XLHEALTH carries
# ISUHC = 0 on the actuals but sits in the UHC mapping group, and the group is
# the only UHC signal the inventory feed has.
HOUSECALLS_KEPT_CLIENTS = frozenset({"XLHEALTH"})

# Received MRM charts are counted on the first coding pass only.
MRM_RECEIVED_CODING_TYPE = "FTC"

MCC_OPEN = "Open"
MCC_COMPLETED = "Completed"
MCC_HOLD = "Hold"


def _year(value) -> int | None:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _iso_date(value) -> date | None:
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except (TypeError, ValueError):
        return None


def _whole(value: float) -> int:
    return int(Decimal(str(value)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _program_lane(program_bucket, review_type="") -> str:
    """Program in the commitment workbook's vocabulary: the canonical
    Program_Bucket, except HCR, which the workbook keeps apart from
    Chart_Review."""
    canon = client_pulse.program_bucket_normalization(program_bucket)["canonical"]
    if canon == "Chart_Review":
        pb = str(program_bucket or "").strip().upper()
        rt = str(review_type or "").strip().upper()
        if pb == "HCR" or rt in ("HCR", "HOSPITAL"):
            return "HCR"
    return canon


def _grain_key(tool, project_year, segment, client, lane, ct) -> tuple | None:
    py = _year(project_year)
    if py is None:
        return None
    return (tool, py, str(segment or "").strip().upper(),
            str(client or "").strip().casefold(), lane,
            coding_type.comparison_key(ct))


def _strict_group(mapping: dict, raw_client) -> str:
    """Client_Mapping group for a raw feed client, with the same strict
    semantics as `client_mapping.apply_mapping` (before the Housecalls
    rollup replaces it)."""
    entry = mapping.get(str(raw_client or "").strip())
    return entry["group"] if entry and entry.get("standardized") else ""


def _load_commitments() -> list[dict]:
    """Read the commitments workbook, tolerating an Excel lock via a copy."""
    try:
        return client_pulse.load_commitments(paths.COMMITMENTS_XLSX)
    except PermissionError:
        tmp = Path(tempfile.gettempdir()) / "_commitments_exec_report_copy.xlsx"
        shutil.copy(paths.COMMITMENTS_XLSX, tmp)
        return client_pulse.load_commitments(tmp)


def _build_grains(commitments: list[dict],
                  mapping: dict) -> tuple[dict, Counter, set[str]]:
    """Commitment rows rolled up to the report grain, plus the excluded-row
    counts and the unmapped clients that were kept (no group to test)."""
    resolver = client_mapping.ClientResolver(mapping)
    grains: dict[tuple, dict] = {}
    skipped: Counter = Counter()
    unmapped: set[str] = set()
    for c in commitments:
        tool = TOOL_BY_SOURCE.get(c.get("Source", ""))
        if tool is None:
            skipped[f"Volume_Source {c.get('Source') or '(blank)'}"] += 1
            continue
        lane = _program_lane(c.get("Program_Bucket"), c.get("Review_Type"))
        entry = resolver.resolve(c.get("Client")) or {}
        if not entry.get("standardized"):
            unmapped.add(c["Client"])
        client = entry.get("standardized") or c["Client"]
        group = entry.get("group") or ""
        if lane == HOUSECALLS_LANE:
            client = group = client_mapping.HOUSECALLS_ROLLUP_CLIENT
        if group in UHC_GROUPS:
            skipped[f"UHC client ({group})"] += 1
            continue
        key = _grain_key(tool, c.get("Project_Year"), c.get("Segment"),
                         client, lane, c.get("Coding_Type"))
        if key is None:
            skipped["no Project_Year"] += 1
            continue
        g = grains.setdefault(key, {
            "TOOL": tool, "PROJECT YEAR": key[1],
            "SEGMENT": str(c.get("Segment") or "").strip(),
            "CLIENT": client, "CODING TYPE": c.get("Coding_Type", ""),
            "programs": set(), "forecast": 0.0, "starts": [], "deadlines": [],
        })
        g["programs"].add("HCR" if lane == "HCR"
                          else str(c.get("Program_Bucket") or "").strip())
        g["forecast"] += c.get("Volume_Commitment") or 0.0
        start = _iso_date(c.get("Start_Date"))
        deadline = _iso_date(c.get("Completion_Deadline"))
        if start:
            g["starts"].append(start)
        if deadline:
            g["deadlines"].append(deadline)
    return grains, skipped, unmapped


def _index_mrm_completed(actuals: list[dict]) -> dict[tuple, dict[str, float]]:
    """{grain key: {StatusDate: charts}} for MRM coding actuals, ISUHC = 1 dropped."""
    out: dict[tuple, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for r in actuals:
        if r.get("Source") != "MRM" or tracker.classify_uhc(r.get("ISUHC")) == "UHC":
            continue
        lane = _program_lane(r.get("Review_Case"), r.get("Review_Type"))
        key = _grain_key(TOOL_MRM, r.get("Project_Year"), r.get("Segment"),
                         r.get("StandardizedClient"), lane, r.get("Coding_Type"))
        if key is not None:
            out[key][r["StatusDate"]] += r["Chart_Count"]
    return out


def _index_mrm_open(inv_rows: list[dict], mapping: dict) -> dict[tuple, float]:
    """{grain key: open units} from the latest MRM inventory snapshot.

    The inventory carries no ISUHC flag, so the UHC rule is the mapping group
    of the raw client (read before the Housecalls rollup replaces it)."""
    groups = [_strict_group(mapping, r.get("Client")) for r in inv_rows]
    client_mapping.apply_mapping(inv_rows, mapping, raw_col="Client")
    out: dict[tuple, float] = defaultdict(float)
    for r, group in zip(inv_rows, groups):
        if r.get("Source") != "MRM":
            continue
        lane = _program_lane(r.get("Program_Bucket"), r.get("Review_Type"))
        kept_housecalls = (lane == HOUSECALLS_LANE and str(r.get("Client") or "")
                           .strip().upper() in HOUSECALLS_KEPT_CLIENTS)
        if group in UHC_GROUPS and not kept_housecalls:
            continue
        key = _grain_key(TOOL_MRM, r.get("Project_Year"), r.get("Segment"),
                         r.get("StandardizedClient"), lane, r.get("Coding_Type"))
        if key is not None:
            out[key] += r.get("Total_Open") or 0.0
    return out


def _index_mrm_received(path: Path, mapping: dict) -> tuple[dict[tuple, float], str | None]:
    """{FTC grain key: charts received this calendar year} from
    Received_Inventory_MRM.csv (ISUHC = 1 dropped), plus its snapshot date."""
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    client_mapping.apply_mapping(rows, mapping, raw_col="Client")
    out: dict[tuple, float] = defaultdict(float)
    snapshot = max((r.get("SnapshotDate") or "" for r in rows), default="") or None
    for r in rows:
        if tracker.classify_uhc(r.get("ISUHC")) == "UHC":
            continue
        lane = _program_lane(r.get("Review_Case"), r.get("Review_Type"))
        key = _grain_key(TOOL_MRM, r.get("Project_Year"), r.get("Segment"),
                         r.get("StandardizedClient"), lane, MRM_RECEIVED_CODING_TYPE)
        if key is not None:
            out[key] += float(r.get("Total_Received") or 0)
    return out, snapshot


def _index_mcc(path: Path, mapping: dict,
               year: int) -> tuple[dict[tuple, dict], str | None]:
    """{grain key: {open, hold, completed: {L1 finish date: charts}, undated,
    received}} from Open_Inventory_MCC.csv, plus the file's snapshot date.
    `received` counts statuses 1 - 10 for charts created in `year`."""
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    client_mapping.apply_mapping(rows, mapping, raw_col="Client")
    out: dict[tuple, dict] = defaultdict(lambda: {
        "open": 0.0, "hold": 0.0, "completed": defaultdict(float), "undated": 0.0,
        "received": 0.0})
    snapshot = max((r.get("SnapshotDate") or "" for r in rows), default="") or None
    for r in rows:
        if r.get("Group") in UHC_GROUPS:
            continue
        lane = _program_lane(r.get("Program_Bucket"), r.get("Review_Type"))
        key = _grain_key(TOOL_MCC, r.get("Project_Year"), r.get("BusinessSegment"),
                         r.get("StandardizedClient"), lane, r.get("Coding_Type"))
        if key is None:
            continue
        charts = float(r.get("Total_Charts") or 0)
        group = (r.get("Status_Group") or "").strip()
        bucket = out[key]
        if group in (MCC_OPEN, MCC_HOLD, MCC_COMPLETED) and _year(r.get("Created_Year")) == year:
            bucket["received"] += charts
        if group == MCC_OPEN:
            bucket["open"] += charts
        elif group == MCC_HOLD:
            bucket["hold"] += charts
        elif group == MCC_COMPLETED:
            finished = (r.get("L1_Finish_Date") or "").strip()[:10]
            if finished:
                bucket["completed"][finished] += charts
            else:
                bucket["undated"] += charts
    return out, snapshot


def _sum_between(by_date: dict[str, float], lo: date | None, hi: date) -> float:
    lo_iso = lo.isoformat() if lo else ""
    hi_iso = hi.isoformat()
    return sum(v for d, v in by_date.items() if lo_iso <= d <= hi_iso)


def _month_end(day: date) -> date:
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def _goals(to_code: float, completed_mtd: float, start: date | None,
           deadline: date | None, as_of: date) -> tuple[float | None, float | None]:
    """(DAILY GOAL, MONTH GOAL); (None, None) when the commitment has no deadline.

    MONTH GOAL is capped at what was left to code when the month started
    (TO CODE + COMPLETED MTD): the pace-based figure counts business days
    already behind us, so near a deadline it would otherwise exceed the work
    that was actually left."""
    if deadline is None:
        return None, None
    remaining = max(to_code, 0.0)
    month_cap = max(to_code + completed_mtd, 0.0)
    if deadline < as_of:
        return remaining, month_cap
    days_left = business_days.business_days_in_range(
        max(as_of, start) if start else as_of, deadline)
    if days_left <= 0:
        return remaining, month_cap
    daily = remaining / days_left
    month_start = as_of.replace(day=1)
    month_days = business_days.business_days_in_range(
        max(month_start, start) if start else month_start,
        min(_month_end(as_of), deadline))
    return daily, min(daily * month_days, month_cap)


def _report_row(g: dict, completed: float, completed_mtd: float,
                completed_prev: float, prev_date: date, open_: float,
                received: float | None, as_of: date) -> dict:
    forecast = _whole(g["forecast"])
    deadline = max(g["deadlines"], default=None)
    done = _whole(completed)
    to_code = forecast - done
    recvd = _whole(received) if received is not None else None
    mtd = _whole(completed_mtd)
    prev = _whole(completed_prev)
    daily, month = _goals(to_code, mtd, min(g["starts"], default=None),
                          deadline, as_of)
    daily_goal = _whole(daily) if daily is not None else None
    month_goal = _whole(month) if month is not None else None
    return {
        "TOOL": g["TOOL"], "PROJECT YEAR": g["PROJECT YEAR"],
        "SEGMENT": g["SEGMENT"], "CLIENT": g["CLIENT"],
        "PROGRAM": " / ".join(sorted(p for p in g["programs"] if p)),
        "CODING TYPE": g["CODING TYPE"],
        "COMPLETION DEADLINE": deadline.isoformat() if deadline else None,
        "FORECASTED": forecast,
        "RECVD": recvd,
        "TO GET": forecast - recvd if recvd is not None else None,
        "OPEN": _whole(open_),
        "COMPLETED": done,
        "TO CODE": to_code,
        "MONTH GOAL": month_goal,
        "COMPLETED MTD": mtd,
        "MTD GAP": month_goal - mtd if month_goal is not None else None,
        "DAILY GOAL": daily_goal,
        "COMPLETED PREV DAY": prev,
        "PREV DAY DATE": prev_date.isoformat(),
        "Daily GAP": daily_goal - prev if daily_goal is not None else None,
    }


def refresh_report_queries() -> dict[str, int]:
    """Re-run the report's own queries (Open_Inventory_MCC.sql,
    Received_Inventory_MRM.sql) into Data_Source through the existing query
    runner's connection and CSV writer. Returns rows written per file."""
    spec = importlib.util.spec_from_file_location("onshore_query_run", QUERY_RUNNER_PY)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    import pyodbc
    written: dict[str, int] = {}
    conn = pyodbc.connect(runner.CONN_STR)
    try:
        for sql, out in ((MCC_QUERY_SQL, INVENTORY_MCC_CSV),
                         (RECEIVED_MRM_SQL, RECEIVED_MRM_CSV)):
            print(f"Refreshing {out.name} from {sql.name} ...")
            written[out.name], _runtime = runner.run_query_to_csv(
                conn.cursor(), str(sql), str(out))
    finally:
        conn.close()
    return written


def generate(as_of: date | None = None, output: Path = REPORT_CSV) -> Path:
    """Build the report as of `as_of` (default: the governed execution date)
    and write it to `output`. Returns the output path."""
    as_of = as_of or execution_clock.execution_date()
    for required in (INVENTORY_MCC_CSV, RECEIVED_MRM_CSV):
        if not required.exists():
            raise FileNotFoundError(
                f"{required} not found — run with --refresh first")

    mapping = client_mapping.load_mapping(paths.CLIENT_MAPPING_CSV)
    grains, skipped, unmapped = _build_grains(_load_commitments(), mapping)

    actuals = client_mapping.apply_mapping(
        tracker.load_data(paths.DAILY_ONSHORE_CSV), mapping, raw_col="Client")
    mrm_completed = _index_mrm_completed(actuals)
    mrm_inventory = client_pulse.load_mrm_inventory(paths.INVENTORY_MRM_CSV)
    mrm_open = _index_mrm_open(mrm_inventory.get("rows") or [], mapping)
    mrm_received, received_snapshot = _index_mrm_received(RECEIVED_MRM_CSV, mapping)
    mcc, mcc_snapshot = _index_mcc(INVENTORY_MCC_CSV, mapping, as_of.year)

    month_start = as_of.replace(day=1)
    prev_day = business_days.business_days_back(as_of - timedelta(days=1), 2)

    cutoff = as_of - timedelta(days=DEADLINE_GRACE_DAYS)
    expired = 0
    rows = []
    for key, g in grains.items():
        deadline = max(g["deadlines"], default=None)
        if deadline is not None and deadline < cutoff:
            expired += 1
            continue
        if g["TOOL"] == TOOL_MCC:
            m = mcc.get(key) or {"open": 0.0, "hold": 0.0, "completed": {},
                                 "undated": 0.0, "received": 0.0}
            by_date, open_ = m["completed"], m["open"]
            completed = _sum_between(by_date, None, as_of) + m["undated"]
            received = m["received"]
        else:
            by_date, open_ = mrm_completed.get(key) or {}, mrm_open.get(key, 0.0)
            completed = _sum_between(by_date, None, as_of)
            received = (mrm_received.get(key, 0.0)
                        if key[5] == coding_type.comparison_key(MRM_RECEIVED_CODING_TYPE)
                        else None)
        completed_mtd = _sum_between(by_date, month_start, as_of)
        completed_prev = _sum_between(by_date, prev_day, prev_day)
        rows.append(_report_row(g, completed, completed_mtd, completed_prev,
                                prev_day, open_, received, as_of))

    rows.sort(key=lambda r: (r["TOOL"], r["PROJECT YEAR"], r["SEGMENT"],
                             r["CLIENT"], r["PROGRAM"], r["CODING TYPE"]))
    with open(output, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r[k] is None else r[k]) for k in COLUMNS})

    actuals_through = max((r["StatusDate"] for r in actuals if r.get("StatusDate")), default="")
    unmatched = {
        "MRM completed": sum(sum(v.values()) for k, v in mrm_completed.items() if k not in grains),
        "MRM open": sum(v for k, v in mrm_open.items() if k not in grains),
        "MCC open": sum(v["open"] for k, v in mcc.items() if k not in grains),
    }
    print(f"[daily_commercial_exec_report] as of {as_of} (prev day = 2 business "
          f"days back: {prev_day}) - {len(rows)} row(s) -> {output.name}")
    print(f"    inputs: actuals through {actuals_through or 'n/a'} · MRM inventory "
          f"{mrm_inventory.get('latest_snapshot') or 'n/a'} · MCC snapshot {mcc_snapshot or 'n/a'}"
          f" · MRM received snapshot {received_snapshot or 'n/a'}")
    for name, snap in ((INVENTORY_MCC_CSV.name, mcc_snapshot),
                       (RECEIVED_MRM_CSV.name, received_snapshot)):
        if snap and snap < as_of.isoformat():
            print(f"    WARNING: {name} snapshot {snap} is older than {as_of}; "
                  f"re-run with --refresh", file=sys.stderr)
    for reason, n in sorted(skipped.items()):
        print(f"    commitments excluded · {reason}: {n}")
    print(f"    report rows excluded · deadline before {cutoff} "
          f"(> {DEADLINE_GRACE_DAYS} days ago): {expired}")
    if unmapped:
        print(f"    WARNING: commitment client(s) not in Client_Mapping, kept as "
              f"commercial: {', '.join(sorted(unmapped))}", file=sys.stderr)
    for label, units in unmatched.items():
        print(f"    commercial {label} with no commitment grain (not in report): {units:,.0f}")
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Daily Commercial Exec Report")
    parser.add_argument("--refresh", "--refresh-mcc", dest="refresh", action="store_true",
                        help="re-run Open_Inventory_MCC.sql and Received_Inventory_MRM.sql "
                             "into Data_Source first")
    parser.add_argument("--as-of", metavar="YYYY-MM-DD",
                        help="report date (default: today, from the governed execution clock)")
    args = parser.parse_args(argv)
    if args.as_of:
        execution_clock.set_execution_clock(args.as_of)
    if args.refresh:
        for name, n in refresh_report_queries().items():
            print(f"    {name}: {n:,} row(s) written")
    try:
        generate()
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    except PermissionError as e:
        locked = Path(e.filename).name if e.filename else REPORT_CSV.name
        print(f"ERROR: {locked} is locked (open in Excel or syncing in OneDrive) — "
              f"close it and re-run", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
