"""Onshore Tracker — orchestrator entry point (Phase 1-5).

Pipeline:
  1. Load source CSVs:
       - Daily_Onshore_2026.csv         (coding actuals — Phase 1)
       - Daily_Onshore_CoderQA_2026.csv (Coder QA actuals — Phase 3)
       - Daily_Onshore_Gamma_2026.csv   (NUQA / 2QA / PercentQA actuals — Phase 3)
       - Open_Inventory_Gamma.csv       (QA inventory snapshot — Phase 3)
       - Onshore_Commitments_v2.xlsx    (commitments — Phase 4)
       - Open_Inventory_MRM.csv         (coding inventory — Phase 4)
  2. Apply client mapping (Layer 1 + Layer 2) to all sources, sharing one
     unmapped tracker so unmapped_clients.csv covers the full footprint.
  3. Build CPH-goal resolvers — coder (hierarchical fallback) + QA (2D table).
  4. Hand mapped rows + resolvers + commitments + MRM inv to
     Onshore_Monthly_Tracker.run() for HTML.
  5. Emit unmapped_clients.csv and goals_client_diff.csv.

The Phase 1 dashboard render still works even if the QA / Phase-4 CSVs are
missing — those tabs are hidden when their inputs aren't supplied.
"""
from __future__ import annotations

import csv
import sys
from collections import Counter
from pathlib import Path

import Onshore_Monthly_Tracker as tracker
import client_mapping
import client_pulse
import coding_type
import commitment_allocation_audit
import cph_goals
import execution_clock
import goal_remediation
import inventory_misses
import og_ratios  # O-G ratio engine (Phase A) — compute-only, writes og_ratios.csv
import paths
import qa_production
import quality_radar  # QR-WP1 source foundation — compute-only, writes quality_*.{json,csv}

DAILY_ONSHORE_CSV = paths.DAILY_ONSHORE_CSV
DAILY_CODERQA_CSV = paths.DAILY_CODERQA_CSV
DAILY_GAMMA_CSV = paths.DAILY_GAMMA_CSV
INVENTORY_GAMMA_CSV = paths.INVENTORY_GAMMA_CSV
INVENTORY_CODERQA_CSV = paths.INVENTORY_CODERQA_CSV  # Phase 7
COMMITMENTS_XLSX = paths.COMMITMENTS_XLSX  # Phase 4
INVENTORY_MRM_CSV = paths.INVENTORY_MRM_CSV  # Phase 4

CLIENT_MAPPING_CSV = paths.CLIENT_MAPPING_CSV
CPH_GOALS_XLSX = paths.CPH_GOALS_XLSX
OUTPUT_HTML = paths.OUTPUT_HTML
UNMAPPED_REPORT = paths.UNMAPPED_REPORT
MAPPING_CONFLICTS_REPORT = paths.MAPPING_CONFLICTS  # commitment std-name group collisions
GOALS_DIFF_REPORT = paths.GOALS_DIFF_REPORT
DATA_QUALITY_REPORT = paths.DATA_QUALITY_WARNINGS  # Phase 3.1
RECONCILIATION_BASELINE = paths.BASELINE_METRICS_JSON  # Phase 6 (e)
RECONCILIATION_DRIFT_REPORT = paths.RECONCILIATION_DRIFT  # Phase 6 (e)
FILTERED_ACTUALS_REPORT = paths.FILTERED_ACTUALS_CSV  # Project_Year leak DQ
INVENTORY_MISSES_REPORT = paths.INVENTORY_MISSES_CSV  # Inventory join DQ
INVENTORY_MISS_DIAGNOSTICS_REPORT = paths.INVENTORY_MISS_DIAGNOSTICS_CSV
INVENTORY_MISSES_RECONCILIATION_REPORT = paths.INVENTORY_MISSES_RECONCILIATION_CSV
OG_RATIOS_REPORT = paths.OG_RATIOS_CSV  # O-G ratio-engine transparency artifact
DOWNSTREAM_DEMAND_COMPONENTS_REPORT = paths.DOWNSTREAM_DEMAND_COMPONENTS_CSV
DOWNSTREAM_DEMAND_RECONCILIATION_REPORT = paths.DOWNSTREAM_DEMAND_RECONCILIATION_CSV
DOWNSTREAM_DEMAND_RECONCILIATION_SUMMARY_REPORT = paths.DOWNSTREAM_DEMAND_RECONCILIATION_SUMMARY_CSV
COMMITMENT_ALLOCATION_REPORT = paths.COMMITMENT_ALLOCATION_CSV  # D-29 attribution provenance
COMMITMENT_ALLOCATION_VALIDATION_REPORT = paths.COMMITMENT_ALLOCATION_VALIDATION_CSV
COMMITMENT_ALLOCATION_RECONCILIATION_REPORT = paths.COMMITMENT_ALLOCATION_RECONCILIATION_CSV
GOAL_MATCH_REPORT = paths.GOAL_MATCH_REPORT_CSV  # goal-integrity row-level provenance
CPH_GOAL_DATA_ISSUES_REPORT = paths.CPH_GOAL_DATA_ISSUES_CSV        # D-36 operator queue
CPH_GOAL_CALIBRATION_REVIEW_REPORT = paths.CPH_GOAL_CALIBRATION_REVIEW_CSV  # D-36 advisory
CLIENT_PULSE_START_RECONCILIATION_REPORT = paths.CLIENT_PULSE_START_RECONCILIATION_CSV
HISTORICAL_MONTHLY_MIX_REPORT = paths.HISTORICAL_MONTHLY_MIX_CSV
HISTORICAL_TREND_CARD_VALIDATION_REPORT = paths.HISTORICAL_TREND_CARD_VALIDATION_CSV
HISTORICAL_YTD_VALIDATION_REPORT = paths.HISTORICAL_YTD_VALIDATION_CSV
# Quality Radar (QR-WP1) deterministic artifacts — architecture section N
QUALITY_SOURCE_PROFILE_REPORT = paths.QUALITY_SOURCE_PROFILE_JSON
QUALITY_METRIC_RECONCILIATION_REPORT = paths.QUALITY_METRIC_RECONCILIATION_CSV
QUALITY_EXCEPTIONS_REPORT = paths.QUALITY_EXCEPTIONS_CSV
QUALITY_STANDARD_RESOLUTION_REPORT = paths.QUALITY_STANDARD_RESOLUTION_CSV
QUALITY_STANDARD_COVERAGE_REPORT = paths.QUALITY_STANDARD_COVERAGE_CSV
QUALITY_DIMENSION_CATALOG_REPORT = paths.QUALITY_DIMENSION_CATALOG_CSV
QUALITY_OBSERVED_COMBINATION_REPORT = paths.QUALITY_OBSERVED_COMBINATION_CATALOG_CSV
QUALITY_CLIENT_MAPPING_RESOLUTION_REPORT = paths.QUALITY_CLIENT_MAPPING_RESOLUTION_CSV
QUALITY_CLIENT_GROUP_RECONCILIATION_REPORT = paths.QUALITY_CLIENT_GROUP_RECONCILIATION_CSV
QUALITY_DIMENSION_EXCEPTIONS_REPORT = paths.QUALITY_DIMENSION_EXCEPTIONS_CSV
QUALITY_PERIOD_MATURITY_REPORT = paths.QUALITY_PERIOD_MATURITY_CSV
DATA_QUALITY_WARNING_FIELDS = [
    "source_file", "check", "key", "severity", "detail",
    "Check_Name", "Affected_Rows", "Affected_Charts", "Affected_Months",
    "Assigned_Value", "DQ_Status", "Issue_Type", "Dimension",
    "Received_Value", "Recommended_Action",
]


def _hr(title: str) -> None:
    print()
    print("=" * 60)
    print(title)
    print("=" * 60)


def _write_goal_match_report(path: Path, rows: list[dict]) -> int:
    """Goal-integrity contract: write goal_match_report.csv — one row per
    actuals row with its authoritative match status/level/classification,
    weighted goal contribution, and blend inclusion. Always (re)writes so
    a cleared state leaves no stale rows. No coder-level identifiers
    (aggregate-feed grain only)."""
    import csv as _csv
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = _csv.DictWriter(f, fieldnames=cph_goals.GOAL_MATCH_REPORT_FIELDS)
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in cph_goals.GOAL_MATCH_REPORT_FIELDS})
    return len(rows)


def _write_data_quality_warnings(path: Path, warnings: list[dict]) -> int:
    """Phase 3.1: write data_quality_warnings.csv. Always (re)writes the file
    even when the warnings list is empty so a previously-warning state
    that has since cleared is reflected in the artifact (no stale rows).
    Returns the number of warning rows written.
    """
    import csv as _csv
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = _csv.DictWriter(f, fieldnames=DATA_QUALITY_WARNING_FIELDS)
        w.writeheader()
        for row in warnings:
            w.writerow({k: row.get(k, "") for k in DATA_QUALITY_WARNING_FIELDS})
    return len(warnings)


def _write_filtered_actuals(path: Path, rows: list[dict]) -> int:
    """Write filtered_actuals.csv. Always (re)writes — empty header file on a
    clean run so a previously-leaking state that has since been fixed is
    reflected in the artifact (no stale rows).

    Columns: Client, Source, Segment, Program_Bucket, Project_Year,
    Coding_Type, Work_Function, StatusDate, CommitStartDate, Chart_Count,
    Reason, would_have_joined_pre_fix.

    `Coding_Type` / `Work_Function` (Wave 1) make UNPLANNED TYPE PRODUCTION a
    named quantity: production whose committed coding type has no compatible
    commitment at the grain stays in aggregate actual production and lands
    here under the existing `no_commitment_for_grain` reason, now readable by
    type rather than as an undifferentiated leak.

    `would_have_joined_pre_fix` is True when the row's (src, seg, pb)
    matches some commitment ignoring Project_Year — i.e., the row is a
    PY-attribution leak rather than a truly orphan actual. Use this to
    separate the two populations when chasing data sources.

    Reason ∈ {no_commitment_for_grain, out_of_season_window,
    missing_project_year} — the vocabulary client_pulse._log_drop actually
    emits (an earlier draft listed pre_start_date, which never ships).
    """
    import csv as _csv
    fields = [
        "Client", "Source", "Segment", "Program_Bucket", "Project_Year",
        "Coding_Type", "Work_Function",
        "StatusDate", "CommitStartDate", "Chart_Count", "Reason",
        "would_have_joined_pre_fix",
    ]
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = _csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in fields})
    return len(rows)


# D-89: the commitment-allocation and start-reconciliation writers moved to
# `render_inputs.py` — they are RENDER INPUTS (read by the calendar-year
# block during payload build) and are written there BEFORE rendering. The
# orchestrator only logs their counts from the payload. Gate ORD.1 pins this.


def _write_inventory_misses(
    path: Path,
    commitments: list[dict],
    actuals: list[dict],
    mrm_inventory: dict,
    mapping: dict,
) -> int:
    """Compatibility wrapper around the authoritative compute-first model."""
    analysis = inventory_misses.analyze_inventory_misses(
        commitments, actuals, mrm_inventory, mapping)
    return inventory_misses.write_inventory_misses(path, analysis)


def _compute_baseline_drift(dashboard: dict, baseline: dict) -> list[dict]:
    """Phase 6 (e) — compare KPI-strip aggregates against the active baseline.

    Returns a list of drift records (empty when bit-for-bit identical). Each
    record uses explicit `baseline_value / recomputed_value / signed_drift`
    fields plus backward-compatible `expected / actual / diff` aliases. Mirrors the
    fields enforced by smoke gate batch "Reconciliation gates" — the same
    aggregates that pin Phase 1-5.5 — so the orchestrator catches drift on
    every build, not just on smoke runs. Adding aggregates here means
    extending the smoke-gate set in lockstep.
    """
    drift: list[dict] = []

    def _check(metric: str, expected, actual):
        if actual != expected:
            try:
                diff = actual - expected
            except (TypeError, ValueError):
                diff = ""
            drift.append({
                "metric": metric,
                "baseline_value": expected,
                "recomputed_value": actual,
                "signed_drift": diff,
                "comparison": "BIT_FOR_BIT",
                "tolerance": 0,
                "status": "DRIFT",
                # Backward-compatible aliases. These are NOT a commitment
                # expected-volume model: expected=baseline, actual=recomputed.
                "expected": expected,
                "actual": actual,
                "diff": diff,
            })

    #: A field the record does not carry at all. It compares unequal to every
    #: real value, so an absent field REPORTS DRIFT rather than being silently
    #: skipped — and, equally deliberately, rather than raising. A KeyError
    #: inside the reconciliation step would abort a production build on a schema
    #: regression, which is a worse outcome than a drift record naming it.
    _ABSENT = "<field absent>"

    def _field(record, *path):
        for key in path:
            if not isinstance(record, dict) or key not in record:
                return _ABSENT
            record = record[key]
        return record

    yb = baseline["ytdSummary"]
    ya = dashboard["ytdSummary"]
    _check("ytdSummary.totalCharts", yb["totalCharts"], ya["totalCharts"])
    _check("ytdSummary.totalHours",  yb["totalHours"],  ya["totalHours"])
    _check("ytdSummary.avgCPH",      yb["avgCPH"],      ya["avgCPH"])

    qb = baseline["quarter"]
    qa = dashboard["quarter"]
    _check("quarter.goal",   qb["goal"],   qa["goal"])
    # CAP-BL-003 governs source state ALONGSIDE the numeric, as two separate
    # facts — a goal can flip SOURCED -> UNSET_SOURCE without the number moving,
    # and that changes what every goal-dependent surface may publish. Until now
    # only 8.I.P reconciled it, and only on a SMOKE RUN: the same position the
    # six month goals were in before CAP-DEV-011. Pinned here on the production
    # path (CAP-DEV-013).
    _check("quarter.goalState", _field(qb, "goalState"),
           _field(qa, "goalState"))
    _check("quarter.actual", qb["actual"], qa["actual"])
    _check("quarter.cph",    qb["cph"],    qa["cph"])

    # THE MONTH GOALS ARE PINNED HERE (CAP-DEV-011, 2026-08-03).
    #
    # `quarter.goal` was the ONLY goal this control compared, and the three
    # month goals are stored TWICE — once as `quarter.monthSummary[].goal` and
    # once as `monthsMTD[].goal` — for six unprotected values. They sum to
    # EXACTLY the pinned quarter goal, which is what made the hole usable: a
    # refresh that reallocates volume across Jul/Aug/Sep while holding the
    # quarter total constant moves every month's goal, every month's attainment
    # and every month's pace, and the only goal being compared does not move.
    # No drift record. Those are also precisely the values D-58 hand-corrected,
    # so this is not a hypothetical.
    #
    # Smoke gate 8.I.P already reconciled them — but only on a SMOKE RUN, by
    # rebuilding the whole projection. This function is the control that runs on
    # EVERY BUILD, which is where a production refresh would land. The two are
    # now in lockstep, as this docstring has always required.
    ms_actual_by_key = {m["monthKey"]: m for m in qa["monthSummary"]}
    ms_baseline_by_key = {m["monthKey"]: m for m in qb["monthSummary"]}
    # Keyed join on monthKey (not positional zip): a month present on only
    # one side is itself drift — zip() would silently skip it, which is the
    # exact blind spot after a month-boundary or whole-month data loss.
    for mk in sorted(set(ms_actual_by_key) | set(ms_baseline_by_key)):
        a, b = ms_actual_by_key.get(mk), ms_baseline_by_key.get(mk)
        for name in ("actual", "goal"):
            _check(f"quarter.monthSummary[{mk}].{name}",
                   _field(b, name) if b else "<absent from baseline>",
                   _field(a, name) if a else "<absent from dashboard>")

    # `monthsMTD` is the SECOND storage site for the same three goals. It is
    # compared independently rather than trusted to agree with monthSummary:
    # two stores that are only ever checked against each other can drift
    # together, and the whole point of a pinned baseline is an external oracle.
    m_actual_by_key = {m["monthKey"]: m for m in dashboard["months"]}
    m_baseline_by_key = {m["monthKey"]: m for m in baseline["monthsMTD"]}
    for mk in sorted(set(m_actual_by_key) | set(m_baseline_by_key)):
        a, b = m_actual_by_key.get(mk), m_baseline_by_key.get(mk)
        # (baseline field name, dashboard-side label — the dashboard nests both
        #  under `pace`, the baseline projection flattens them)
        for name, label in (("mtdActual", "pace.mtdActual"),
                            ("goal", "pace.goal")):
            _check(f"months[{mk}].{label}",
                   _field(b, name) if b else "<absent from baseline>",
                   _field(a, "pace", name) if a else "<absent from dashboard>")

    # `metadata.goalState` — pinned in the baseline and comparable today, but
    # compared until now only by smoke gate 8.I.P, i.e. only on a SMOKE RUN.
    # Same position `quarter.goalState` was in before CAP-DEV-013 and the six
    # month goals before CAP-DEV-011: stored, projected, and unenforced on the
    # PRODUCTION path, which is where a data refresh actually lands.
    #
    # It is a distinct fact from `quarter.goalState`, not a duplicate of it.
    # `quarter.goalState` describes the goal of the quarter the payload is
    # scoped to; `metadata.goalState` is the payload-level source state that
    # every goal-dependent surface reads before deciding whether it may publish
    # a goal-relative claim at all. They can disagree — a quarter roll-over
    # lands a new quarter whose goal is unsourced while the metadata state
    # still describes the prior scope — and a disagreement is precisely what
    # this pins. Adding it here is a CONTROL change only: no captured value
    # moves, no projection field is added, no baseline transition.
    _check("metadata.goalState",
           _field(baseline, "metadata", "goalState"),
           _field(dashboard, "metadata", "goalState"))

    return drift


def _run_reconciliation_step(
    dashboard: dict,
    baseline_path: Path,
    drift_report_path: Path,
) -> dict:
    """Phase 6 (e) — final aggregates pinned vs baseline_metrics_v3.json.

    Outcomes:
      - clean:  delete any stale drift report; log one-line OK; return
                {"status": "clean", "drift": []}.
      - drift:  write reconciliation_drift.csv with one row per moved
                aggregate; log to stderr so drift is visible on every
                build; return {"status": "drift", "drift": [...]}.

    Idempotent: rerunning on the same data produces the same outcome.
    Does NOT raise — keeps the dashboard intact so the user can still
    inspect the rendered HTML when drift surfaces.
    """
    import csv as _csv
    import json as _json

    if not baseline_path.exists():
        # THE SILENT HOLE, CLOSED. This returned "skipped" and exit 0, so
        # deleting the pinned baseline made gate 8.I — the non-negotiable
        # reconciliation invariant — quietly pass. A control that disappears
        # when its input disappears is not a control.
        #
        # THERE IS NO LEGITIMATE ABSENT CASE, verified rather than assumed.
        # The concern was that the isolated capture build runs without one.
        # It does not: `_isolated_outputs` redirects only ROOT-parented
        # artifacts (`_redirectable_outputs` filters on
        # `value.parent != paths.ROOT`), and the baseline lives under
        # `Data_Source/`, so it is never redirected. Measured inside the
        # isolation context: the path is unchanged and the file exists, and
        # an isolated capture build prints the ordinary "reconcile: OK" line.
        # The file is also tracked, so every clone has it.
        #
        # Raising rather than returning a status is deliberate: `run()`
        # propagates it, `main()` turns it into a non-zero exit, and no
        # caller has to remember to check. `--strict` is CLOSED "no" (D-72)
        # and this is not a reversal of that — drift still does not fail a
        # build. A MISSING baseline is not drift; it is the control being
        # absent, which is the one thing that must stop a build.
        raise FileNotFoundError(
            f"reconciliation baseline {baseline_path} is missing. Gate 8.I "
            f"cannot run without it, and a build that cannot reconcile must "
            f"not report success. Restore the file from git, or re-pin it "
            f"with `python3 Code/_baseline_capture_v3.py --write` under an "
            f"ACTIVE approval.")

    baseline = _json.loads(baseline_path.read_text())
    drift = _compute_baseline_drift(dashboard, baseline)

    if not drift:
        # missing_ok: OneDrive sync can remove the file under us mid-run.
        drift_report_path.unlink(missing_ok=True)
        print(f"      reconcile: OK — KPI-strip aggregates bit-for-bit identical "
              f"vs {baseline_path.name}")
        return {"status": "clean", "drift": []}

    fields = [
        "metric", "baseline_source", "baseline_value", "recomputed_value",
        "signed_drift", "comparison", "tolerance", "status",
        # Compatibility aliases retained for external readers; the explicit
        # columns above are authoritative and disambiguate their meaning.
        "expected", "actual", "diff",
    ]
    with open(drift_report_path, "w", encoding="utf-8", newline="") as f:
        w = _csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for row in drift:
            enriched = {**row, "baseline_source": baseline_path.name}
            w.writerow({k: enriched.get(k, "") for k in fields})

    # CAP-DEV-001 (CAP-WP0R, Resolution B — mis-scoped reconciliation logging).
    #
    # This function is called BOTH by a production build (writing the governed
    # repository artifact) and by synthetic negative tests that deliberately
    # mutate a dashboard built from the baseline and write to a temporary
    # directory, to prove drift DETECTION works (smoke gates 6.J and 6.5.G).
    # Previously both emitted a byte-identical stderr line naming
    # `reconciliation_drift.csv` — so a fixture drift was indistinguishable from
    # a real protected-KPI movement, and the line pointed at a repository
    # artifact the call had never written. Genuine drift detection is unchanged;
    # only the message now states its scope, derived from the actual output path
    # so any future caller is labelled correctly without opting in.
    _repo_scoped = drift_report_path.parent == paths.ROOT
    if _repo_scoped:
        _scope_note = f"see {drift_report_path.name}"
    else:
        # Final close-out item 7 (2026-08-05): the tempdir component is
        # RANDOM, and governed suite output must be byte-identical across
        # cwds/runs — print the stable basename, never the random parent.
        _scope_note = (f"NON-REPOSITORY SCOPE — synthetic/test invocation; "
                       f"no repository artifact written (output: "
                       f"<temporary directory>/{drift_report_path.name})")
    print(f"      reconcile: DRIFT — {len(drift)} aggregate(s) moved vs "
          f"{baseline_path.name}; {_scope_note}",
          file=sys.stderr)
    for row in drift[:5]:
        print(f"        {row['metric']}: expected={row['expected']!r} "
              f"actual={row['actual']!r} diff={row['diff']!r}", file=sys.stderr)
    if len(drift) > 5:
        print(f"        … and {len(drift) - 5} more (see CSV)", file=sys.stderr)
    return {"status": "drift", "drift": drift}


def run(governed_clock: str | None = None) -> dict:
    """Execute the Phase 1-4 pipeline. Returns a status dict for tests.

    `governed_clock` (YYYY-MM-DD) injects THE single governed execution clock
    this build already uses — it does not add a second mechanism. D-12
    establishes the CALENDAR run date as the anchor for every feed-freshness
    probe; the same value stamps the build timestamp and the Quality Radar
    `as_of` metadata. Passing it makes the whole production build reproducible
    under a controlled clock, which is what the QR.39 determinism contract
    requires. Default (None) keeps the existing behaviour exactly.

    Integration note. Two governed-clock controls were developed in parallel
    and are BOTH preserved here. CAP-WP0R-R1 finding 6 made
    `execution_clock` the single clock for the whole build, and gate R1.30
    forbids any production module from reading the wall clock directly. QR
    D-52 added this caller injection plus a runtime witness. The injected
    value is therefore routed THROUGH `execution_clock` rather than around
    it: the build still has exactly one clock, the injected date wins over
    both the environment override and the wall clock, and no second
    wall-clock read is introduced. Injection happens here, before any other
    module can take the process latch.
    """
    if governed_clock:
        execution_clock.set_execution_clock(governed_clock)
    _hr("Onshore Tracker — orchestrator (Phase 1-4)")

    # ---- 1. Load actuals ----
    # The three inputs the dashboard cannot exist without get explicit
    # guards (every optional input below already has one): a missing file
    # produces a one-line actionable error instead of a raw traceback —
    # relevant because OneDrive sync can transiently hide files mid-run.
    for _required, _label in (
        (DAILY_ONSHORE_CSV, "coding actuals"),
        (CLIENT_MAPPING_CSV, "client mapping"),
        (CPH_GOALS_XLSX, "CPH goals workbook"),
    ):
        if not _required.exists():
            print(f"FATAL: required input missing — {_label}: {_required}\n"
                  f"       (OneDrive sync may still be materializing the file; "
                  f"retry in a moment if it exists in the cloud.)",
                  file=sys.stderr)
            return {"status": "missing_input", "missing": str(_required)}
    print(f"[1/6] Loading actuals")
    print(f"      coding   : {DAILY_ONSHORE_CSV.name}")
    actuals = tracker.load_data(DAILY_ONSHORE_CSV)
    # Capture the drop count at the call site — load_data.last_dropped is
    # last-call-wins global state, so reading it later would mis-attribute
    # drops if any other load_data call ever lands in between.
    n_actuals_load_dropped = getattr(tracker.load_data, "last_dropped", 0)

    # ---- 1a. Canonicalize the actuals Coding_Type at the INGESTION boundary
    # (D-104, VH ruling 2026-08-24). `coding_type.py` owns the one alias map
    # (`SLR_OS -> 2TARGET`, `Coding -> FTC`). Applying it HERE — before client
    # mapping, before CPH goal resolution, before every breakdown, capacity and
    # attribution consumer — is what makes an alias a real canonicalization
    # rather than a comparison convenience: an aliased spelling cannot survive
    # as a second canonical type beside its target in any downstream artifact.
    #
    # `_Coding_Type_Raw` (set by tracker.load_data) is the RAW LINEAGE field
    # and is deliberately not touched, exactly as the commitment and inventory
    # loaders preserve `Coding_Type_Raw` / `codingTypeRaw`.
    _n_actuals_aliased = 0
    for _row in actuals:
        _canon = coding_type.normalize_coding_type(_row.get("Coding_Type"))
        if _canon and _canon != _row.get("Coding_Type"):
            _row["Coding_Type"] = _canon
            _n_actuals_aliased += 1
    if _n_actuals_aliased:
        print(f"      coding   : {_n_actuals_aliased} actuals row(s) "
              f"canonicalized to an aliased Coding_Type "
              f"(raw spelling kept in _Coding_Type_Raw)")

    coderqa_rows: list[dict] = []
    if DAILY_CODERQA_CSV.exists():
        coderqa_rows = qa_production.load_coderqa(DAILY_CODERQA_CSV)
        print(f"      coder QA : {DAILY_CODERQA_CSV.name} → {len(coderqa_rows)} rows")
    else:
        print(f"      coder QA : NOT FOUND ({DAILY_CODERQA_CSV.name})")

    gamma_rows: list[dict] = []
    if DAILY_GAMMA_CSV.exists():
        gamma_rows = qa_production.load_gamma_qa(DAILY_GAMMA_CSV)
        print(f"      gamma QA : {DAILY_GAMMA_CSV.name} → {len(gamma_rows)} in-scope rows "
              f"(excluded: NPI Research, SA*, RADV*)")
    else:
        print(f"      gamma QA : NOT FOUND ({DAILY_GAMMA_CSV.name})")

    inventory: dict = {"latest_snapshot": None, "rows": [], "snapshot_count": 0}
    if INVENTORY_GAMMA_CSV.exists():
        inventory = qa_production.load_qa_inventory(INVENTORY_GAMMA_CSV)
        print(f"      QA inv   : {INVENTORY_GAMMA_CSV.name} → "
              f"latest snapshot {inventory['latest_snapshot']} "
              f"({len(inventory['rows'])} in-scope rows · "
              f"{inventory['snapshot_count']} snapshots available)")
    else:
        print(f"      QA inv   : NOT FOUND ({INVENTORY_GAMMA_CSV.name})")

    # Phase 7 — CoderQA inventory (closes O17). Same shape as Gamma inventory;
    # rows merge into the QA Production tab's inventory aggregator so the KPI
    # strip aging metrics + per-bucket card render reflect ALL 5 buckets.
    coderqa_inventory: dict = {"latest_snapshot": None, "rows": [], "snapshot_count": 0}
    if INVENTORY_CODERQA_CSV.exists():
        coderqa_inventory = qa_production.load_coderqa_inventory(INVENTORY_CODERQA_CSV)
        print(f"      coderqa_inv: {INVENTORY_CODERQA_CSV.name} → "
              f"{len(coderqa_inventory['rows'])} rows "
              f"(latest={coderqa_inventory['latest_snapshot']} · "
              f"{coderqa_inventory['snapshot_count']} snapshots available)")
    else:
        print(f"      coderqa_inv: NOT FOUND ({INVENTORY_CODERQA_CSV.name})")

    # Phase 4: commitments + MRM coding inventory.
    # dq_warnings is created here (not later) so load_commitments can log any
    # unparseable Start_Date / Completion_Deadline (Part D); the QA-probe
    # checks below extend the same list before it is written.
    dq_warnings: list[dict] = []
    commitments: list[dict] = []
    if COMMITMENTS_XLSX.exists():
        commitments = client_pulse.load_commitments(
            COMMITMENTS_XLSX, dq_warnings=dq_warnings)
        # No work-function filter exists any more: the source column named
        # `Work_Function` carries the committed CODING TYPE, and every row is
        # loaded. Report what was actually read — rows, type coverage and the
        # fail-closed unmapped count — never "Coding rows".
        _commit_types = sorted({c.get("Coding_Type", "") for c in commitments})
        _commit_unmapped = sum(
            1 for c in commitments
            if c.get("Work_Function") == coding_type.WORK_FUNCTION_UNMAPPED)
        print(f"      commits  : {COMMITMENTS_XLSX.name} → "
              f"{len(commitments)} commitment row(s) · "
              f"{len(_commit_types)} coding type(s) · "
              f"{_commit_unmapped} unmapped")
    else:
        print(f"      commits  : NOT FOUND ({COMMITMENTS_XLSX.name})")

    mrm_inventory: dict = {"latest_snapshot": None, "rows": [], "snapshot_count": 0}
    if INVENTORY_MRM_CSV.exists():
        mrm_inventory = client_pulse.load_mrm_inventory(
            INVENTORY_MRM_CSV, dq_warnings=dq_warnings)
        print(f"      MRM inv  : {INVENTORY_MRM_CSV.name} → "
              f"latest snapshot {mrm_inventory['latest_snapshot']} "
              f"({len(mrm_inventory['rows'])} Onshore rows · "
              f"{mrm_inventory['snapshot_count']} snapshots available)")
    else:
        print(f"      MRM inv  : NOT FOUND ({INVENTORY_MRM_CSV.name})")

    # ---- 2. Client mapping — apply to all sources, shared unmapped tracker ----
    print(f"[2/6] Loading client mapping: {CLIENT_MAPPING_CSV.name}")
    mapping = client_mapping.load_mapping(CLIENT_MAPPING_CSV)
    print(f"      {len(mapping)} mapping entries loaded")
    unmapped_tracker: dict[str, set] = {}

    actuals = client_mapping.apply_mapping(
        actuals, mapping, raw_col="Client",
        source_file=DAILY_ONSHORE_CSV.name,
        unmapped_tracker=unmapped_tracker,
    )
    coverage = client_mapping.summarize_mapping_coverage(actuals)
    print(f"      coding   : {coverage}")

    if coderqa_rows:
        coderqa_rows = client_mapping.apply_mapping(
            coderqa_rows, mapping, raw_col="Client",
            source_file=DAILY_CODERQA_CSV.name,
            unmapped_tracker=unmapped_tracker,
        )
        print(f"      coder QA : {client_mapping.summarize_mapping_coverage(coderqa_rows)}")
    if gamma_rows:
        gamma_rows = client_mapping.apply_mapping(
            gamma_rows, mapping, raw_col="Client",
            source_file=DAILY_GAMMA_CSV.name,
            unmapped_tracker=unmapped_tracker,
        )
        print(f"      gamma QA : {client_mapping.summarize_mapping_coverage(gamma_rows)}")
    # Inventory gets mapping too — Pulse / Key Accounts in Phase 4 will need it
    if inventory.get("rows"):
        inventory["rows"] = client_mapping.apply_mapping(
            inventory["rows"], mapping, raw_col="Client",
            source_file=INVENTORY_GAMMA_CSV.name,
            unmapped_tracker=unmapped_tracker,
        )
        print(f"      QA inv   : {client_mapping.summarize_mapping_coverage(inventory['rows'])}")
    if coderqa_inventory.get("rows"):
        coderqa_inventory["rows"] = client_mapping.apply_mapping(
            coderqa_inventory["rows"], mapping, raw_col="Client",
            source_file=INVENTORY_CODERQA_CSV.name,
            unmapped_tracker=unmapped_tracker,
        )
        print(f"      coderqa_inv: {client_mapping.summarize_mapping_coverage(coderqa_inventory['rows'])}")
    if mrm_inventory.get("rows"):
        mrm_inventory["rows"] = client_mapping.apply_mapping(
            mrm_inventory["rows"], mapping, raw_col="Client",
            source_file=INVENTORY_MRM_CSV.name,
            unmapped_tracker=unmapped_tracker,
        )
        print(f"      MRM inv  : {client_mapping.summarize_mapping_coverage(mrm_inventory['rows'])}")

    # ---- 2b. Commitment Client resolution + observability ----
    # Commitments are the one Client-bearing source that never flowed through
    # apply_mapping, so their unmapped raws used to vanish silently. Resolve each
    # commitment Client through the same tolerant ClientResolver build_all_cards
    # now uses, purely for reporting: (a) attribute still-unmapped raws to the
    # commitments file in unmapped_clients.csv, and (b) print an exact / soft /
    # unmapped per-feed summary so a drifting feed surfaces before it degrades
    # into outright misses. Card building is unaffected — this mirrors the
    # resolution for visibility only.
    cm_resolver = client_mapping.ClientResolver(mapping)
    if cm_resolver.group_conflicts:
        n_conf = client_mapping.write_mapping_conflicts(
            cm_resolver.group_conflicts, MAPPING_CONFLICTS_REPORT)
        for std, groups in sorted(cm_resolver.group_conflicts):
            print(f"      WARNING: StandardizedClient {std!r} maps to multiple "
                  f"Groups {groups}; picked {groups[0]!r} (first alphabetically)",
                  file=sys.stderr)
        print(f"      {MAPPING_CONFLICTS_REPORT.name}: {n_conf} StandardizedClient group conflict(s)")
    else:
        # Same stale-artifact policy as every other report: absence of the
        # file means clean, so a conflict file from a previous run must not
        # outlive the run that resolved it. missing_ok: OneDrive sync can
        # remove the file between any exists() check and the unlink.
        MAPPING_CONFLICTS_REPORT.unlink(missing_ok=True)
    if commitments:
        c_exact = c_soft = c_unmapped = 0
        for c in commitments:
            raw = c.get("Client") or ""
            kind = cm_resolver.resolution_kind(raw)
            if kind == "exact":
                c_exact += 1
            elif kind == "soft":
                c_soft += 1
            else:
                c_unmapped += 1
                key = raw.strip()
                if key:
                    unmapped_tracker.setdefault(key, set()).add(COMMITMENTS_XLSX.name)
        print(f"      commitments: {c_exact} exact · {c_soft} case/std-resolved · "
              f"{c_unmapped} unmapped (of {len(commitments)} rows)")

    # ---- 3. CPH goal resolvers (coder + QA) ----
    # Goal-integrity contract: resolution is L0-L5 only (QA: 0-1); a miss
    # past the hierarchy is UNRESOLVED, never the portfolio actual CPH.
    # The portfolio actual CPH is computed as DIAGNOSTIC context only.
    print(f"[3/6] Building CPH resolvers from {CPH_GOALS_XLSX.name}")
    goals = cph_goals.load_goals(CPH_GOALS_XLSX)
    portfolio_actual_cph = cph_goals.compute_portfolio_actual_cph(actuals)
    # Phase 3.3: pass Client_Mapping into resolver so it can normalize on
    # both sides at lookup time (StandardizedClient × Source × Segment ×
    # Review_Case × Coding_Type with raw-exact preference at L0).
    resolver = cph_goals.build_resolver(goals, portfolio_actual_cph, mapping=mapping)
    print(f"      coder: {len(goals)} rows · portfolio actual CPH (diagnostic, "
          f"NOT a goal) = {portfolio_actual_cph:.3f}")

    qa_goals = cph_goals.load_qa_goals(CPH_GOALS_XLSX)
    qa_portfolio_actual_cph = cph_goals.compute_portfolio_actual_qa_cph(
        coderqa_rows + gamma_rows)
    qa_resolver = cph_goals.build_qa_resolver(qa_goals, qa_portfolio_actual_cph)
    print(f"      QA   : {len(qa_goals)} rows · portfolio actual QA CPH "
          f"(diagnostic, NOT a goal) = {qa_portfolio_actual_cph:.3f}")

    # ---- 4. Match-level distributions (informational) ----
    # Phase 3.3: also captures match_subtype split at L0 (raw_exact vs
    # standardized_collapsed) — surfaced in metrics for ops drift monitoring.
    # Goal-integrity contract: lookup() returns level None (UNRESOLVED)
    # when nothing matches through L5 — counted and printed explicitly.
    print(f"[4/6] Match-level distributions")
    coder_levels: Counter = Counter()
    coder_subtype_at_l0: Counter = Counter()
    for r in actuals:
        _, _, lvl, subtype = resolver.lookup(
            r.get("Client", ""), r.get("Source", ""), r.get("Segment", ""),
            r.get("Review_Case", ""), r.get("Coding_Type", ""),
            return_subtype=True,
        )
        coder_levels[lvl] += 1
        if lvl == 0:
            coder_subtype_at_l0[subtype] += 1
    coder_total = sum(coder_levels.values())

    def _lvl_sort_key(lvl):
        return (1, 0) if lvl is None else (0, lvl)  # unresolved prints last

    print("      coding actuals:")
    for lvl in sorted(coder_levels, key=_lvl_sort_key):
        n = coder_levels[lvl]
        pct = 100 * n / coder_total if coder_total else 0
        tag = "L-" if lvl is None else f"L{lvl}"
        print(f"        {tag} {cph_goals.match_level_label(lvl):28s} {n:6d}  {pct:5.1f}%")
    if coder_subtype_at_l0:
        l0_total = sum(coder_subtype_at_l0.values())
        print("        L0 subtype split:")
        for sub in ("raw_exact", "standardized_collapsed"):
            n = coder_subtype_at_l0.get(sub, 0)
            pct = 100 * n / l0_total if l0_total else 0
            print(f"          {sub:24s} {n:6d}  {pct:5.1f}%")

    qa_levels: Counter = Counter()
    for r in coderqa_rows + gamma_rows:
        _, _, lvl = qa_resolver.lookup(r.get("QA_Bucket", ""), r.get("Review_Type", ""))
        qa_levels[lvl] += 1
    qa_total = sum(qa_levels.values())
    print("      QA actuals:")
    for lvl in sorted(qa_levels, key=_lvl_sort_key):
        n = qa_levels[lvl]
        pct = 100 * n / qa_total if qa_total else 0
        tag = "L-" if lvl is None else f"L{lvl}"
        print(f"        {tag} {cph_goals.qa_match_level_label(lvl):28s} {n:6d}  {pct:5.1f}%")

    # ---- 5. Reports ----
    print("[5/6] Writing reports")
    n_unmapped = client_mapping.write_unmapped_report(
        unmapped_tracker, UNMAPPED_REPORT, mapping=mapping)
    print(f"      {UNMAPPED_REPORT.name}: {n_unmapped} unmapped raws across all sources")

    # Phase 3.3: diff is now on StandardizedClient (both sides). Goals
    # rows get their StandardizedClient via the same Client_Mapping the
    # resolver uses.
    def _std(raw: str) -> str:
        entry = mapping.get((raw or "").strip())
        return (entry["standardized"] if entry and entry.get("standardized") else raw) or ""
    actuals_clients = {(r.get("StandardizedClient") or "").strip()
                       for r in actuals if r.get("StandardizedClient")}
    goals_clients = {_std(g["Client"]) for g in goals if g["Client"]}
    actuals_clients.discard("")
    goals_clients.discard("")
    diff = client_mapping.write_goals_client_diff(actuals_clients, goals_clients, GOALS_DIFF_REPORT)
    print(f"      {GOALS_DIFF_REPORT.name}: actuals_only={diff['actuals_only']} "
          f"goals_only={diff['goals_only']} in_both={diff['in_both']} (StandardizedClient)")

    # Phase 3.1: data-quality probes. Daily_QA_Auditors constancy per
    # StatusDate + CoderQA-inventory freshness. Logged to
    # data_quality_warnings.csv so a future intra-day divergence surfaces
    # immediately without breaking the pipeline. (dq_warnings was created at
    # commitments-load time above so Part D's date warnings are included.)
    if gamma_rows:
        dq_warnings.extend(qa_production.check_daily_qa_auditors_consistency(gamma_rows))
    # Feed-freshness battery — every feed, anchored to the CALENDAR run
    # date. (The original Phase 7 check covered only CoderQA inventory and
    # measured against max actuals StatusDate, so a stalled actuals feed
    # silently shrank the signal — and the actuals feed itself was never
    # checked at all.) Thresholds: actuals 5 days, inventory 14 days.
    # Changing this set requires extending the smoke 3.1.G mirror in
    # lockstep.
    # CAP-WP0R-R1 / finding 6: the ONE execution clock. Sampling date.today()
    # here made this the ninth independent wall-clock read in the build, and
    # gate R1.30 now fails any production module that reads the wall clock
    # directly. `governed_clock`, when supplied, was already pushed into this
    # same clock at the top of run(), so this read returns the injected value
    # without opening a second override path.
    _run_date_str = execution_clock.execution_date_iso()
    # Runtime witness (QR reconstructed hardening): record what this process
    # ACTUALLY observed. The AST lock proves the flag is passed; only this
    # proves it was honoured. Inert unless a witness file is requested.
    # Retained across the integration precisely because routing injection
    # through execution_clock adds a step between the flag and the value —
    # the witness is what proves that step did not swallow it.
    try:
        import _clock_witness
        _clock_witness.record(
            "orchestrator.run",
            governed_clock_supplied=governed_clock,
            governed_clock_observed=_run_date_str)
    except Exception:
        pass
    if actuals:
        dq_warnings.extend(qa_production.check_feed_freshness(
            DAILY_ONSHORE_CSV.name, "actuals_freshness",
            max(r["StatusDate"] for r in actuals), _run_date_str, 5))
    if gamma_rows:
        dq_warnings.extend(qa_production.check_feed_freshness(
            paths.DAILY_GAMMA_CSV.name, "gamma_actuals_freshness",
            max(r["StatusDate"] for r in gamma_rows), _run_date_str, 5))
    if coderqa_rows:
        dq_warnings.extend(qa_production.check_feed_freshness(
            paths.DAILY_CODERQA_CSV.name, "coderqa_actuals_freshness",
            max(r["StatusDate"] for r in coderqa_rows), _run_date_str, 5))
    if mrm_inventory.get("latest_snapshot"):
        dq_warnings.extend(qa_production.check_feed_freshness(
            paths.INVENTORY_MRM_CSV.name, "mrm_inventory_freshness",
            mrm_inventory["latest_snapshot"], _run_date_str, 14))
    if inventory.get("latest_snapshot"):
        dq_warnings.extend(qa_production.check_feed_freshness(
            paths.INVENTORY_GAMMA_CSV.name, "gamma_inventory_freshness",
            inventory["latest_snapshot"], _run_date_str, 14))
    # Phase 7 (gate 7.M) — CoderQA inventory check retained, now anchored
    # to the run date like the rest of the battery.
    if coderqa_inventory.get("latest_snapshot"):
        dq_warnings.extend(qa_production.check_coderqa_inventory_freshness(
            coderqa_inventory, _run_date_str,
        ))
    # Loader-shed visibility: rows load_data dropped on numeric coercion
    # (count captured at the load call site in step 1).
    if n_actuals_load_dropped:
        dq_warnings.append({
            "source_file": DAILY_ONSHORE_CSV.name,
            "check": "actuals_load_drops",
            "key": str(n_actuals_load_dropped),
            "severity": "WARN",
            "detail": (
                f"{n_actuals_load_dropped} row(s) dropped at load on numeric "
                f"coercion failure — their volume is NOT in the dashboard"
            ),
        })
    # O-F: quarterly-goals data-source health (missing file / unset active-
    # quarter goals). Active quarter is data-driven (max actuals StatusDate),
    # matching the dashboard's get_active_quarter.
    if actuals:
        dq_warnings.extend(
            tracker.quarterly_goals_dq_warnings(max(r["StatusDate"] for r in actuals))
        )
    # Goal-integrity contract (supersedes the D-31 L6-share warning): monitor
    # UNRESOLVED goal coverage. Any positive-minute exposure with no L0-L5
    # goal is excluded from every goal blend/variance/status — so ANY
    # unresolved share (> 0%) warns, with row/client provenance; material
    # exposure (> UNRESOLVED_SHARE_ESCALATE_THRESHOLD) escalates to ERROR.
    unresolved_rpt: dict | None = None
    if actuals and resolver is not None:
        unresolved_rpt = cph_goals.unresolved_goal_report(actuals, resolver)
        if unresolved_rpt["unresolvedMinutes"] > 0:
            _upct = unresolved_rpt["unresolvedPct"]
            _sev = ("ERROR" if _upct > cph_goals.UNRESOLVED_SHARE_ESCALATE_THRESHOLD
                    else "WARN")
            _clients = unresolved_rpt["impactedClients"]
            _cl_txt = ", ".join(_clients[:8]) + ("…" if len(_clients) > 8 else "")
            _worst = unresolved_rpt["worstResolvedLevel"]
            dq_warnings.append({
                "source_file": CPH_GOALS_XLSX.name,
                "check": "cph_goal_unresolved_coverage",
                "key": f"{_upct:.4f}",
                "severity": _sev,
                "detail": (
                    f"{_upct*100:.1f}% of productive minutes "
                    f"({unresolved_rpt['unresolvedMinutes']:,.0f} min · "
                    f"{unresolved_rpt['unresolvedRowCount']} row(s) · "
                    f"{len(_clients)} client(s): {_cl_txt}) have NO resolvable "
                    f"L0-L5 CPH goal — excluded from every goal blend/variance/"
                    f"status. Coverage: direct {unresolved_rpt['directPct']*100:.1f}% · "
                    f"fallback {unresolved_rpt['partialPct']*100:.1f}% · worst "
                    f"resolved level "
                    f"{'L'+str(_worst) if _worst is not None else '—'}"
                    + (f". Escalated: exceeds the "
                       f"{cph_goals.UNRESOLVED_SHARE_ESCALATE_THRESHOLD*100:.0f}% "
                       f"materiality threshold" if _sev == "ERROR" else "")
                ),
            })
    # Same contract on the QA side: the QA resolver also returns UNRESOLVED
    # past its bucket average, and QA goal blends exclude that exposure — so
    # any positive unresolved QA exposure must warn too (hours-weighted).
    _qa_all_rows = (coderqa_rows or []) + (gamma_rows or [])
    if _qa_all_rows and qa_resolver is not None:
        _qa_tot_h = _qa_unres_h = 0.0
        _qa_rows_n = 0
        _qa_buckets: set = set()
        for _qr in _qa_all_rows:
            _h = _qr.get("_qa_hours", 0) or 0
            if _h <= 0:
                continue
            _qa_tot_h += _h
            _g, _b, _lvl = qa_resolver.lookup(
                _qr.get("QA_Bucket", ""), _qr.get("Review_Type", ""))
            if _lvl is None:
                _qa_unres_h += _h
                _qa_rows_n += 1
                _qa_buckets.add(f"{_qr.get('QA_Bucket','')}·{_qr.get('Review_Type','')}")
        if _qa_unres_h > 0 and _qa_tot_h > 0:
            _qa_pct = _qa_unres_h / _qa_tot_h
            _qa_sev = ("ERROR"
                       if _qa_pct > cph_goals.UNRESOLVED_SHARE_ESCALATE_THRESHOLD
                       else "WARN")
            _qb = sorted(_qa_buckets)
            dq_warnings.append({
                "source_file": CPH_GOALS_XLSX.name,
                "check": "qa_cph_goal_unresolved_coverage",
                "key": f"{_qa_pct:.4f}",
                "severity": _qa_sev,
                "detail": (
                    f"{_qa_pct*100:.1f}% of QA productive hours "
                    f"({_qa_unres_h:,.0f} h · {_qa_rows_n} row(s) · "
                    f"{len(_qb)} bucket/review-type pair(s): "
                    f"{', '.join(_qb[:8])}{'…' if len(_qb) > 8 else ''}) have NO "
                    f"resolvable QA CPH goal — excluded from every QA goal "
                    f"blend/variance/utilization/status"
                    + (f". Escalated: exceeds the "
                       f"{cph_goals.UNRESOLVED_SHARE_ESCALATE_THRESHOLD*100:.0f}% "
                       f"materiality threshold" if _qa_sev == "ERROR" else "")
                ),
            })
    # Inventory Misses is computed once, before render and artifact writes, so
    # the CSVs, HTML panel, DQ signals, and reconciliation cannot drift apart.
    inventory_miss_analysis = inventory_misses.analyze_inventory_misses(
        commitments or [], actuals, mrm_inventory, mapping)
    # Existing warnings retain their existing dashboard freshness-banner
    # behavior. Inventory-quality signals are written to the DQ CSV and rendered
    # in the dedicated Inventory Expectations panel instead of inflating the
    # feed-freshness headline.
    dashboard_dq_warnings = list(dq_warnings)
    # Loader-default provenance belongs in the durable DQ queue, not the
    # feed-freshness headline. This structured row makes the blank → FTC
    # assumption visible without changing any coding-type classification.
    _coding_type_default_dq = tracker.blank_coding_type_default_dq_record(
        actuals, DAILY_ONSHORE_CSV.name)
    if _coding_type_default_dq:
        dq_warnings.append(_coding_type_default_dq)
    dq_warnings.extend(inventory_miss_analysis.get("dq_warnings") or [])
    n_dq = _write_data_quality_warnings(DATA_QUALITY_REPORT, dq_warnings)
    print(f"      {DATA_QUALITY_REPORT.name}: {n_dq} data-quality warning(s)")
    for w in dq_warnings:
        print(f"        WARN [{w['check']}] {w['key']}: {w['detail']}")

    # Goal-integrity contract: row-level goal-match provenance artifact.
    gm_rows = cph_goals.build_goal_match_rows(actuals, resolver)
    n_gm = _write_goal_match_report(GOAL_MATCH_REPORT, gm_rows)
    _n_excluded = sum(1 for g in gm_rows if g["Included_In_Goal_Blend"] == "N")
    print(f"      {GOAL_MATCH_REPORT.name}: {n_gm} row(s) "
          f"({_n_excluded} excluded from goal blend)")

    # ---- D-36 operator remediation layer -------------------------------
    # Derived from the SAME evidence as goal_match_report.csv. Two artifacts,
    # deliberately separate: actionable backend DEFECTS vs ADVISORY goal
    # calibration candidates. Neither mutates the goals workbook.
    _raw_goal_rows: list[dict] = []
    try:
        from openpyxl import load_workbook as _lwb
        _wb = _lwb(CPH_GOALS_XLSX, data_only=True, read_only=True)
        _ws = _wb[cph_goals.SHEET_CODER]
        _it = _ws.iter_rows(values_only=True)
        _hdr = [str(h or "").strip() for h in next(_it)]
        _raw_goal_rows = [dict(zip(_hdr, r)) for r in _it if r is not None]
        _wb.close()
    except Exception:
        _raw_goal_rows = []   # invalid-row detection degrades, rest still runs
    goal_issues = goal_remediation.build_data_issues(
        actuals, resolver, goals, mapping=mapping, raw_goal_rows=_raw_goal_rows)
    goal_calibration = goal_remediation.build_calibration_review(actuals, resolver)
    n_gi = goal_remediation.write_data_issues(CPH_GOAL_DATA_ISSUES_REPORT, goal_issues)
    n_gc = goal_remediation.write_calibration_review(
        CPH_GOAL_CALIBRATION_REVIEW_REPORT, goal_calibration)
    goal_remediation_summary = goal_remediation.summarize(goal_issues, goal_calibration)
    _bp = goal_remediation_summary["byPriority"]
    print(f"      {CPH_GOAL_DATA_ISSUES_REPORT.name}: {n_gi} operator issue(s) "
          f"(P0={_bp['P0']} P1={_bp['P1']} P2={_bp['P2']} P3={_bp['P3']})")
    print(f"      {CPH_GOAL_CALIBRATION_REVIEW_REPORT.name}: {n_gc} row(s); "
          f"{goal_remediation_summary['calibrationReviews']} advisory review "
          f"candidate(s) — review recommended, never a confirmed target defect")

    # ---- 6. Hand off to dashboard ----
    print("[6/6] Rendering dashboard")
    # Project_Year leak diagnostic: collect actuals rows that the Pulse
    # season-to-date filter drops (StatusDate < commitment Start_Date),
    # rows missing Project_Year, and rows whose grain has no matching
    # commitment. Written below as filtered_actuals.csv.
    filtered_actuals: list[dict] = []

    # ---- 5b. O-G ratio engine (Phase A) — built BEFORE render so the Exec /
    # Pulse downstream-demand visibility can consume it. Compute-only, read-only
    # off mapped coding actuals + a SEPARATE Gamma read (NPI included only here;
    # the QA tab's EXCLUDED_WORK_FUNCTIONS is untouched). Does NOT feed the KPI
    # strip or the reconciliation set — D-19 visibility layer.
    og_today = max((r["StatusDate"] for r in actuals if r.get("StatusDate")), default=None)
    og_engine = None
    if og_today and actuals:
        og_gamma = og_ratios.load_gamma_streams(DAILY_GAMMA_CSV, mapping)
        og_engine = og_ratios.build_ratio_engine(actuals, og_gamma, og_today)
        # Phase B — E2E cascade-health verdicts off the open downstream QA queue's
        # aging (Gamma inventory, mapping-enriched). Calendar-anchored freshness so
        # a stale feed degrades to Cannot Evaluate rather than inventing a verdict.
        og_engine["verdicts"] = og_ratios.compute_queue_verdicts(
            inventory.get("rows"), inventory.get("latest_snapshot"), _run_date_str)

    dashboard = tracker.run(
        # Governed build clock: the SAME execution clock every freshness probe
        # anchors to (D-12). Injecting it here is what makes the rendered HTML
        # a pure function of governed inputs — previously the footer carried
        # `datetime.now()` and the file changed every minute.
        #
        # Integration: this passes the full `YYYY-MM-DD HH:MM` stamp from the
        # one execution clock rather than the bare `_run_date_str` date. Both
        # are the same governed clock — `_run_date_str` is just its date part —
        # but the footer renders this value literally, and CAP's
        # execution_clock.HTML_EXECUTION_DERIVED allowlists the footer node as
        # `Generated <date> <HH:MM>`. Passing the date alone would render a
        # footer that no longer matches its own allowlist entry.
        build_timestamp=execution_clock.execution_stamp(),
        rows=actuals, output_html=OUTPUT_HTML, resolver=resolver,
        qa_coderqa_rows=coderqa_rows or None,
        qa_gamma_rows=gamma_rows or None,
        qa_inventory=inventory if inventory.get("rows") else None,
        qa_coderqa_inventory=coderqa_inventory if coderqa_inventory.get("rows") else None,
        qa_resolver=qa_resolver,
        commitments=commitments or None,
        mrm_inventory=mrm_inventory if mrm_inventory.get("rows") else None,
        mapping=mapping,
        goals_path=CPH_GOALS_XLSX,  # Phase 5: enables mock-data caveat (O32 row 5)
        filtered_actuals=filtered_actuals,
        dq_warnings=dashboard_dq_warnings,
        og_engine=og_engine,
        goal_remediation_summary=goal_remediation_summary,
        inventory_miss_analysis=inventory_miss_analysis,
    )

    # Historical/Trends audit artifacts are written from the same semantic
    # payload rendered into HTML, so labels, periods, mix percentages, and
    # chart totals cannot drift across separate calculations.
    n_historical_mix = tracker.write_historical_monthly_mix_audit(
        HISTORICAL_MONTHLY_MIX_REPORT, dashboard.get("historical") or {})
    n_trend_cards = tracker.write_historical_trend_card_audit(
        HISTORICAL_TREND_CARD_VALIDATION_REPORT,
        dashboard.get("trends") or {})
    n_historical_ytd = tracker.write_historical_ytd_audit(
        HISTORICAL_YTD_VALIDATION_REPORT, dashboard.get("historical") or {})
    print(f"      {HISTORICAL_MONTHLY_MIX_REPORT.name}: "
          f"{n_historical_mix} monthly mix audit row(s)")
    print(f"      {HISTORICAL_TREND_CARD_VALIDATION_REPORT.name}: "
          f"{n_trend_cards} trend-card validation row(s)")
    print(f"      {HISTORICAL_YTD_VALIDATION_REPORT.name}: "
          f"{n_historical_ytd} YTD validation row(s)")

    # O-G calculation DQ is produced only after Client Pulse has preserved the
    # exact commitment/source rows and built source/work-type components. Merge
    # it into the authoritative CSV after render (the HTML receives the same
    # rows from tracker.run) without mixing Inventory Expectations diagnostics
    # into the top freshness banner.
    _og_dq = ((dashboard.get("pulse") or {}).get("ogDQWarnings") or [])
    if _og_dq:
        dq_warnings.extend(_og_dq)
        n_dq = _write_data_quality_warnings(DATA_QUALITY_REPORT, dq_warnings)
        print(f"      {DATA_QUALITY_REPORT.name}: updated to {n_dq} warning(s) "
              f"after {len(_og_dq)} O-G calculation warning(s)")
        for w in _og_dq:
            print(f"        WARN [{w['check']}] {w['key']}: {w['detail']}")

    # ---- 6b. DQ CSV: actuals dropped by Pulse grain filters ----
    n_filtered = _write_filtered_actuals(FILTERED_ACTUALS_REPORT, filtered_actuals)
    print(f"      {FILTERED_ACTUALS_REPORT.name}: {n_filtered} actuals row(s) "
          f"dropped (Project_Year leak diagnostic)")
    if n_filtered:
        from collections import Counter as _Counter
        by_reason = _Counter(r.get("Reason", "") for r in filtered_actuals)
        for reason, count in sorted(by_reason.items()):
            print(f"        {reason:30s} {count}")

    # ---- 6b'. Per-season grain: near-duplicate window collapses (Part A) ----
    _collapses = sorted(set(client_pulse._SEASON_COLLAPSE_LOG))
    print(f"      season windows: {len(_collapses)} same-Review_Type "
          f"near-duplicate window collapse(s) "
          f"(≤{client_pulse.SEASON_COLLAPSE_TOLERANCE_DAYS}d)")
    for line in _collapses:
        print(f"        {line}")

    # ---- 6b''. D-28 explicit window aggregations (multi-row windows) ----
    _aggs = client_pulse._WINDOW_AGGREGATION_LOG
    print(f"      season windows: {len(_aggs)} explicit multi-row window "
          f"aggregation(s) (D-28: samewindow_multi_rawclient / "
          f"same_rt_neardup_collapse)")
    for a in _aggs:
        print(f"        {a['client']} · {a['rule']}: rows {a['rowIds']} "
              f"(raw clients: {', '.join(a['rawClients'])})")

    # ---- 6b'''. D-29 allocation provenance → commitment_allocation.csv ----
    # D-89: written by the payload build (render_inputs.write_all) BEFORE the
    # calendar-year render read it feeds. Logged here from the payload count;
    # the orchestrator never writes a render input after tracker.run.
    _ri_counts = dashboard.get("renderInputCounts") or {}
    _alloc = client_pulse._ALLOCATION_LOG
    n_alloc = _ri_counts.get("commitmentAllocationRows", 0)
    _n_sensitive = sum(1 for a in _alloc if a.get("Split_Sensitive"))
    _n_latetail = sum(1 for a in _alloc if (a.get("Late_Tail_Charts") or 0) > 0)
    print(f"      {COMMITMENT_ALLOCATION_REPORT.name}: {n_alloc} window "
          f"row(s) (two-lane attribution provenance); "
          f"{_n_sensitive} split-sensitive, {_n_latetail} with late-tail charts")
    for a in _alloc:
        if a.get("Split_Sensitive"):
            print(f"        SPLIT-SENSITIVE {a['Client']} · {a['Source']}·"
                  f"{a['Segment']}·{a['Program_Bucket']}·{a['Project_Year']}"
                  f"·{a['Review_Type']}: pro-rata {a['Prorata_Status']} vs "
                  f"EDF {a['EDF_Shadow_Status']}")

    # ---- 6b'''' D-42 (O-L): inventory DOH numerator/denominator grain ----
    _doh_rows = client_pulse._INVENTORY_DOH_LOG
    with open(paths.INVENTORY_DOH_VALIDATION_CSV, "w", encoding="utf-8",
              newline="") as _f_doh:
        _w_doh = csv.DictWriter(
            _f_doh, fieldnames=client_pulse.INVENTORY_DOH_FIELDS)
        _w_doh.writeheader()
        for _r_doh in sorted(
                _doh_rows,
                key=lambda r: (r["Inventory_Ownership_Key"], r["Source"])):
            _w_doh.writerow({k: _r_doh.get(k, "")
                             for k in client_pulse.INVENTORY_DOH_FIELDS})
    # D-44 artifact grain safety: the canonical rows must reconcile to the
    # authoritative program inventory. Any remainder is inventory whose grain
    # never reaches a Pulse card, and is reported explicitly rather than left
    # as an unexplained gap between the artifact and the feed.
    _canon_rows = [r for r in _doh_rows
                   if r["Row_Role"] == client_pulse.DOH_ROW_CANONICAL]
    _canon_units = sum(float(r["Inventory_Units"] or 0) for r in _canon_rows)
    _inv_grain_idx = client_pulse._index_inventory_by_grain(
        mrm_inventory.get("rows") or [], mapping)
    _auth_units = sum(v["open"] for v in _inv_grain_idx.values())
    _carded_keys = {r["Inventory_Ownership_Key"] for r in _canon_rows}
    _uncarded = sum(v["open"] for k, v in _inv_grain_idx.items()
                    if f"{k[0]}|{k[1]}|{k[2]}" not in _carded_keys)
    _recon_ok = abs((_canon_units + _uncarded) - _auth_units) < 0.01
    print(f"      inventory numerator reconciliation: Σ canonical "
          f"{_canon_units:,.0f} + {_uncarded:,.0f} un-carded = "
          f"{_canon_units + _uncarded:,.0f} vs authoritative {_auth_units:,.0f} "
          f"— {'OK' if _recon_ok else 'DRIFT'}")
    _n_prog = sum(1 for r in _doh_rows
                  if r["Ownership_Status"] == client_pulse.DOH_OWNERSHIP_PROGRAM)
    # Count SURFACED corrections separately from diagnostic-only ones: a
    # Source-ambiguous grain still renders N/A on the dashboard, so counting
    # it as "corrected" would overstate what a reader will actually see.
    _surfaced = [r for r in _doh_rows
                 if r["Difference"] not in ("", 0, 0.0)
                 and r["Ownership_Status"]
                 != client_pulse.DOH_OWNERSHIP_SOURCE_AMBIGUOUS]
    _diagnostic = [r for r in _doh_rows
                   if r["Difference"] not in ("", 0, 0.0)
                   and r["Ownership_Status"]
                   == client_pulse.DOH_OWNERSHIP_SOURCE_AMBIGUOUS]
    _n_moved = len(_surfaced)
    print(f"      {paths.INVENTORY_DOH_VALIDATION_CSV.name}: {len(_doh_rows)} "
          f"ownership grain(s); {_n_prog} program-level (multi-window) "
          f"numerator(s); {_n_moved} rendered DOH value(s) corrected by "
          f"combining sibling-window throughput"
          + (f"; {len(_diagnostic)} further grain(s) corrected in the artifact "
             f"only (Source-ambiguous, suppressed on the surface)"
             if _diagnostic else ""))
    for _r_doh in sorted(_surfaced + _diagnostic,
                         key=lambda r: r["Inventory_Ownership_Key"]):
        if True:
            print(f"        GRAIN-ALIGNED {_r_doh['Inventory_Ownership_Key']}: "
                  f"DOH {_r_doh['Previous_Fragmented_DOH']} "
                  f"({_r_doh['Previous_Fragmented_State']}) → "
                  f"{_r_doh['Calculated_DOH']} ({_r_doh['Calculated_State']}) "
                  f"across {_r_doh['Throughput_Window_Count']} windows"
                  + ("  [artifact only — Source-ambiguous]"
                     if _r_doh["Ownership_Status"]
                     == client_pulse.DOH_OWNERSHIP_SOURCE_AMBIGUOUS else ""))

    # ---- 6b''''' Wave 2: Coding Type mix → coding_type_mix.csv ----
    # Planned vs delivered type mix at three grains plus the unplanned-type
    # population. Written from the Pulse payload's own rows, so the artifact
    # and the rendered drilldown are the same numbers by construction.
    _mix_rows = (dashboard.get("pulse") or {}).get("codingTypeMix") or []
    with open(paths.CODING_TYPE_MIX_CSV, "w", encoding="utf-8",
              newline="") as _f_mix:
        _w_mix = csv.DictWriter(
            _f_mix, fieldnames=client_pulse.CODING_TYPE_MIX_FIELDS)
        _w_mix.writeheader()
        for _r_mix in _mix_rows:
            _w_mix.writerow({k: _r_mix.get(k, "")
                             for k in client_pulse.CODING_TYPE_MIX_FIELDS})
    _mix_portfolio = next((r for r in _mix_rows if r["Level"] == "PORTFOLIO"),
                          {})
    _mix_states = Counter(
        r["Parent_Mix_State"] for r in _mix_rows if r["Level"] == "WINDOW")
    print(f"      {paths.CODING_TYPE_MIX_CSV.name}: {len(_mix_rows)} row(s); "
          f"planned {_mix_portfolio.get('Planned_Charts', 0):,.0f} · "
          f"attributed {_mix_portfolio.get('Actual_Charts', 0):,.0f} · "
          f"per-type remaining {_mix_portfolio.get('Remaining_Charts', 0):,.0f} "
          f"· excess {_mix_portfolio.get('Excess_Charts', 0):,.0f} · "
          f"unplanned-type {_mix_portfolio.get('Unplanned_Type_Charts', 0):,.0f}")
    for _state, _n in sorted(_mix_states.items()):
        print(f"        window mix {_state:18s} {_n}")

    # D-36: keep allocation conservation, expected-progress math, and KPI
    # baseline drift as three explicitly different contracts. The validation
    # file independently recomputes planned vs operational expectation at the
    # dashboard data-through date; the reconciliation file proves actuals
    # conservation at the source-supported portfolio/client/program grains.
    _allocation_as_of = (dashboard.get("metadata") or {}).get("dataThrough") or ""
    _allocation_validation = commitment_allocation_audit.build_validation_rows(
        _alloc, _allocation_as_of)
    n_alloc_validation = commitment_allocation_audit.write_csv(
        COMMITMENT_ALLOCATION_VALIDATION_REPORT, _allocation_validation,
        commitment_allocation_audit.ALLOCATION_VALIDATION_FIELDS)
    # D-89: the reconciliation was built and written pre-render by
    # render_inputs.write_all (the CY §7.6 attribution card reads the CSV
    # during payload build). The rows travel back on the payload so this
    # logging keeps a single writer and a single derivation.
    _allocation_reconciliation = (
        _ri_counts.get("allocationReconciliationRows") or [])
    n_alloc_reconciliation = len(_allocation_reconciliation)
    _portfolio_alloc_recon = next(
        (r for r in _allocation_reconciliation
         if r["Level"] == "PORTFOLIO" and r["Key"] == "ALL"), {})
    print(f"      {COMMITMENT_ALLOCATION_VALIDATION_REPORT.name}: "
          f"{n_alloc_validation} allocation-target audit row(s)")
    print(f"      {COMMITMENT_ALLOCATION_RECONCILIATION_REPORT.name}: "
          f"{n_alloc_reconciliation} source-supported reconciliation row(s); "
          f"portfolio={_portfolio_alloc_recon.get('Status', 'UNRESOLVED')} · "
          f"drift={_portfolio_alloc_recon.get('Reconciliation_Drift', '')}")

    # ---- 6b''''. Evidence-based Client Pulse start-date reconciliation ----
    _start_recon = ((dashboard.get("pulse") or {}).get(
        "startDateReconciliation") or {"rows": [], "summary": {}})
    _start_rows = _start_recon.get("rows") or []
    _start_summary = _start_recon.get("summary") or {}
    # D-89: written pre-render by render_inputs.write_all (the CY effective-
    # start basis reads it during payload build); logged from the payload.
    n_start_recon = _ri_counts.get("startReconciliationRows", len(_start_rows))
    print(f"      {CLIENT_PULSE_START_RECONCILIATION_REPORT.name}: "
          f"{n_start_recon} Client Pulse season row(s)")
    print("        actual={actual} · commitment fallback={fallback} · "
          "no usable date={missing} · before={before} · after={after} · "
          "matched={matched}".format(
              actual=_start_summary.get("recordsUsingActualProductionStart", 0),
              fallback=_start_summary.get("recordsUsingCommitmentFallback", 0),
              missing=_start_summary.get("recordsWithNoUsableDate", 0),
              before=_start_summary.get("actualStartedBeforePlanned", 0),
              after=_start_summary.get("actualStartedAfterPlanned", 0),
              matched=_start_summary.get("actualAndPlannedMatched", 0),
          ))
    if _start_summary.get("largestEarlyStartDifferenceDays") is not None:
        print(f"        largest early start: "
              f"{_start_summary['largestEarlyStartDifferenceDays']} day(s) · "
              f"{_start_summary['largestEarlyStartKey']}")
    if _start_summary.get("largestLateStartDifferenceDays") is not None:
        print(f"        largest late start: "
              f"{_start_summary['largestLateStartDifferenceDays']} day(s) · "
              f"{_start_summary['largestLateStartKey']}")
    _broad_count = _start_summary.get("broadClientOnlyMatchCount", 0)
    print(f"        broad client-only start matches: {_broad_count}")
    if _broad_count:
        for key in (_start_summary.get("broadClientOnlyMatchKeys") or []):
            print(f"        FLAG broad start match: {key}")

    # ---- 6b'. CAP-WP2 §7.3 — the calendar-year proration audit artifact.
    #
    # Written HERE, after the start reconciliation and the commitment
    # allocation, because it joins both: effective starts come from the audited
    # `client_pulse_start_reconciliation.csv` and attributed actuals from
    # `commitment_allocation.csv`, rather than being derived a second time.
    #
    # Produced on EVERY BUILD, not only under test. An audit artifact that only
    # exists when someone runs the suite is not an audit artifact, and §7.3
    # requires that any row be recomputable by hand from what is published.
    import capacity_calendar_year as _ccy
    _n_cy = _ccy.write_validation_csv(
        path=paths.CAPACITY_CALENDAR_YEAR_VALIDATION_CSV)
    _cy_windows = _ccy.build_windows()
    _cy_planned = _ccy.consolidate(_cy_windows, _ccy.BASIS_PLANNED)
    _cy_effective = _ccy.consolidate(_cy_windows, _ccy.BASIS_EFFECTIVE)
    _cy_census = _ccy.sensitivity_census(_cy_windows)
    print(f"      {paths.CAPACITY_CALENDAR_YEAR_VALIDATION_CSV.name}: "
          f"{_n_cy} commitment window(s) prorated to "
          f"{_ccy.CUTOFF.isoformat()} {_ccy.PRORATION_ASSUMPTION_LABEL}")
    print(f"        CY2026 commitment demand (date-window, planned start): "
          f"{_cy_planned['codingPlusInformedAudit']:,.0f} "
          f"= coding {_cy_planned['codingOnly']:,.0f} "
          f"+ Informed_Audit {_cy_planned['informedAudit']:,.0f} "
          f"(observed rate 5.02 CPH from Coding_Type in the actuals; R2(b)'s "
          f"'no rate exists' is RETRACTED)")
    print(f"        To-Code {_cy_planned['toCodeTotal']:,.0f} · clamped "
          f"surplus {_cy_planned['clampedSurplusTotal']:,.0f} (floored per "
          f"window; Σ To-Code exceeds committed−produced by exactly this)")
    print(f"        start-basis sensitivity: effective-start total "
          f"{_cy_effective['total']:,.0f} vs planned "
          f"{_cy_planned['total']:,.0f}; of "
          f"{_cy_census['windowsWithLaterEffectiveStart']} later-start "
          f"window(s) {_cy_census['shareFell']} fell, "
          f"{_cy_census['shareUnchanged']} capped at 100%, "
          f"{_cy_census['shareRose']} rose — §7.3's stated direction corrected "
          f"(R1)")
    # CAP-WP2 Stage 5 — the §7.5 driver analysis, ranked by variance. Written
    # on every build for the same reason as the proration audit above: an
    # audit artifact that only exists when someone runs the suite is not an
    # audit artifact, and §7.5 requires any row to recompute by hand.
    _n_cy_recon = _ccy.write_goal_reconciliation_csv(
        _cy_windows, path=paths.CAPACITY_GOAL_RECONCILIATION_CSV)
    _cy_recon = _ccy.goal_reconciliation(_cy_windows)
    print(f"      {paths.CAPACITY_GOAL_RECONCILIATION_CSV.name}: "
          f"{_n_cy_recon} window(s) ranked by variance")
    for _bkey in (_ccy.BASIS_CODING_ONLY, _ccy.BASIS_CODING_PLUS_AUDIT):
        _b = _cy_recon["bases"][_bkey]
        # An unapproved goal yields no gap, and the log says so rather than
        # formatting a None. This is not hypothetical: the unset-goal suite
        # builds against a fixture whose active quarter is blank, and the
        # first version of this line crashed that build.
        if _b["unbackedGap"] is None:
            print(f"        {_bkey}: CANNOT EVALUATE — "
                  f"{'; '.join(_cy_recon['renderBlockers'])}")
            continue
        print(f"        {_bkey}: goal {_b['approvedGoal']:,.0f} vs "
              f"commitment-backed {_b['commitmentBackedVolume']:,.0f} — "
              f"unbacked {_b['unbackedGap']:,.0f} "
              f"({_b['unbackedGapPct']:.1%}), {_b['gapDirection']}")
    print(f"        unbacked gap source attribution: "
          f"{_ccy.UNBACKED_GAP_NOT_ATTRIBUTABLE} (no approved allocation "
          f"basis exists; D-52 pattern would be required)")
    _cy_ia = _ccy.informed_audit_lane(_cy_windows)
    print(f"        Informed_Audit lane: remaining "
          f"{_cy_ia['toCode']:,.0f} charts ({_cy_ia['toCodeState']}); coder "
          f"need {_cy_ia['codersNeededState']} because no approved audit CPH "
          f"goal exists; volume {_cy_ia['proratedCommitment']:,.0f} retained "
          f"in the reconciliation")
    if _cy_planned["rowsWithoutUsableDates"]:
        for _w in _cy_planned["rowsWithoutUsableDates"]:
            print(f"        FLAG no usable dates: {_w['client']} · "
                  f"{_w['volume']:,.0f} charts unscoped (reported, never "
                  f"defaulted)")

    # ---- 6c. Inventory expectations: actionable misses, informational
    # diagnostics, and before/after row-level reconciliation stay separate.
    n_inv_misses = inventory_misses.write_inventory_misses(
        INVENTORY_MISSES_REPORT, inventory_miss_analysis)
    n_inv_diag = inventory_misses.write_inventory_diagnostics(
        INVENTORY_MISS_DIAGNOSTICS_REPORT, inventory_miss_analysis)
    n_inv_recon = inventory_misses.write_reconciliation(
        INVENTORY_MISSES_RECONCILIATION_REPORT, inventory_miss_analysis)
    _ims = inventory_miss_analysis["reconciliation_summary"]
    print(f"      {INVENTORY_MISSES_REPORT.name}: {n_inv_misses} actionable active-"
          f"commitment miss grain(s) as of "
          f"{inventory_miss_analysis['snapshot']['date'] or 'UNRESOLVED'}")
    print(f"      {INVENTORY_MISS_DIAGNOSTICS_REPORT.name}: {n_inv_diag} informational/"
          f"DQ outcome grain(s)")
    print(f"      {INVENTORY_MISSES_RECONCILIATION_REPORT.name}: {n_inv_recon} row(s); "
          f"legacy misses {_ims['before']['Inventory misses']} → "
          f"{_ims['after']['Inventory misses']}")

    # ---- 6d. O-G transparency artifact (Phase A) — write og_ratios.csv from
    # the engine built at step 5b. Audit trail; not in the reconciliation set.
    if og_engine is not None:
        n_og = og_ratios.write_ratio_csv(
            OG_RATIOS_REPORT, og_ratios.build_transparency_rows(og_engine))
        _ce = sum(1 for v in og_engine["bucketRatio"].values()
                  if v["confidence"] == "cannot_evaluate")
        print(f"      {OG_RATIOS_REPORT.name}: {n_og} ratio cell(s) "
              f"(feed max {og_engine['feedMax'].get('N&U','-')}; {_ce} cannot_evaluate)")
        _pulse_og = dashboard.get("pulse") or {}
        _components = _pulse_og.get("ogDemandComponents") or []
        _downstream_recon = _pulse_og.get("ogReconciliation") or []
        _downstream_summary = _pulse_og.get("ogReconciliationSummary") or {}
        n_components = og_ratios.write_demand_components_csv(
            DOWNSTREAM_DEMAND_COMPONENTS_REPORT, _components)
        n_downstream_recon = og_ratios.write_reconciliation_csv(
            DOWNSTREAM_DEMAND_RECONCILIATION_REPORT, _downstream_recon)
        n_downstream_summary = og_ratios.write_reconciliation_summary_csv(
            DOWNSTREAM_DEMAND_RECONCILIATION_SUMMARY_REPORT, _downstream_summary)
        print(f"      {DOWNSTREAM_DEMAND_COMPONENTS_REPORT.name}: "
              f"{n_components} source/work-type component(s)")
        print(f"      {DOWNSTREAM_DEMAND_RECONCILIATION_REPORT.name}: "
              f"{n_downstream_recon} row(s); "
              f"clients affected={_downstream_summary.get('clientsAffected', 0)} · "
              f"source rows affected={_downstream_summary.get('sourceRowsAffected', 0)}")
        print(f"      {DOWNSTREAM_DEMAND_RECONCILIATION_SUMMARY_REPORT.name}: "
              f"{n_downstream_summary} summary measure(s)")

    # ---- 6e. Quality Radar source foundation (QR-WP1) ----
    # Compute-only. Validates the QA extract into canonical result cells and
    # emits the section-N deterministic artifacts. Nothing here renders, and
    # nothing here participates in the KPI reconciliation set — Quality Radar
    # is a separate governed surface with its own invariants.
    #
    # `as_of` is passed in (never sampled inside the module) so repeated runs
    # against an unchanged extract are byte-identical (QR-AC-DET-01).
    quality_radar_status = None
    if paths.QA_PERFORMANCE_CSV.exists():
        _qr_loaded = quality_radar.load_result_cells(
            paths.QA_PERFORMANCE_CSV, as_of=_run_date_str)
        _qr_profile = quality_radar.build_source_profile(
            _qr_loaded, as_of=_run_date_str)
        _qr_cells = _qr_loaded["cells"]

        n_qr_cells = quality_radar.write_source_profile(
            QUALITY_SOURCE_PROFILE_REPORT, _qr_profile)
        n_qr_recon = quality_radar.write_metric_reconciliation(
            QUALITY_METRIC_RECONCILIATION_REPORT,
            quality_radar.build_metric_reconciliation(_qr_cells))
        n_qr_exc = quality_radar.write_exceptions(
            QUALITY_EXCEPTIONS_REPORT, _qr_loaded["exceptions"])

        # QR-WP2 — Season-to-Date reference carried from the source rows.
        # `STD` in the QA extract means Season to Date (QR-D53). A key carrying
        # two different season-to-date values means the extract disagrees with
        # itself; that CONFLICTS and blocks the comparison at that scope.
        _qr_master = quality_radar.build_season_to_date_master(_qr_cells)
        n_qr_std = quality_radar.write_season_to_date_resolution(
            QUALITY_STANDARD_RESOLUTION_REPORT,
            quality_radar.build_season_to_date_resolution(_qr_cells, _qr_master))
        n_qr_cov = quality_radar.write_season_to_date_coverage(
            QUALITY_STANDARD_COVERAGE_REPORT,
            quality_radar.build_season_to_date_coverage(_qr_cells, _qr_master))
        # Prove the translation from the source rows themselves.
        _qr_xlat = quality_radar.verify_season_to_date_translation(
            _qr_loaded.get("rows") or [])
        _qr_xlat_bad = [r for r in _qr_xlat if r["Agrees"] == "N"]
        _qr_months = sorted({c["month"] for c in _qr_cells})
        _qr_bm_acc = quality_radar.compare_to_season_to_date(
            _qr_cells, "Accuracy", _qr_master, season_months=_qr_months)
        _qr_bm_comp = quality_radar.compare_to_season_to_date(
            _qr_cells, "Completeness", _qr_master, season_months=_qr_months)

        _qr_acc = quality_radar.aggregate_metric(_qr_cells, "Accuracy")
        _qr_comp = quality_radar.aggregate_metric(_qr_cells, "Completeness")
        _qr_p0 = sum(1 for e in _qr_loaded["exceptions"] if e["Severity"] == "P0")

        print(f"      {QUALITY_SOURCE_PROFILE_REPORT.name}: {n_qr_cells} result "
              f"cell(s); snapshot {_qr_loaded['snapshot_id'][:12]}…")
        print(f"      {QUALITY_METRIC_RECONCILIATION_REPORT.name}: {n_qr_recon} "
              f"scope row(s); Accuracy {_qr_acc['numerator']:,}/"
              f"{_qr_acc['denominator']:,} · Completeness "
              f"{_qr_comp['numerator']:,}/{_qr_comp['denominator']:,} "
              f"[{_qr_acc['authorizationState']}]")
        print(f"      {QUALITY_EXCEPTIONS_REPORT.name}: {n_qr_exc} exception(s); "
              f"{_qr_p0} blocking (P0)")
        print(f"      {QUALITY_STANDARD_RESOLUTION_REPORT.name}: {n_qr_std} "
              f"(metric, season-to-date key) row(s); "
              f"{sum(1 for v in _qr_master.values() if v['status'] == quality_radar.STD_CONFLICTING)} "
              f"conflicting")
        print(f"      Season-to-Date translation: {len(_qr_xlat)} "
              f"(client, source, metric) check(s); {len(_qr_xlat_bad)} "
              f"disagreement(s) — 'STD' = Season to Date, recomputed from "
              f"components")
        print(f"      {QUALITY_STANDARD_COVERAGE_REPORT.name}: {n_qr_cov} scope "
              f"row(s); enterprise Accuracy "
              f"{_qr_bm_acc['comparisonState']} · Completeness "
              f"{_qr_bm_comp['comparisonState']} vs "
              f"{quality_radar.COMPARATOR_LABEL} "
              f"(coverage {_qr_bm_acc['coverageRatio'] * 100:.2f}%/"
              f"{_qr_bm_comp['coverageRatio'] * 100:.2f}%)")

        # QR-WP3 — dimensional model, support states and client group.
        # The mapping is used as a version-pinned INTERIM snapshot: exact
        # match first, ambiguity disclosed rather than resolved, and every
        # cell contributes to exactly one group so counts cannot multiply.
        _qr_map = quality_radar.load_client_mapping(paths.CLIENT_MAPPING_CSV)
        n_qr_dim = quality_radar.write_dimension_catalog(
            QUALITY_DIMENSION_CATALOG_REPORT,
            quality_radar.build_dimension_catalog(_qr_cells, _qr_loaded))
        n_qr_comb = quality_radar.write_observed_combination_catalog(
            QUALITY_OBSERVED_COMBINATION_REPORT,
            quality_radar.build_observed_combination_catalog(
                _qr_cells, _qr_loaded))
        n_qr_cmap = quality_radar.write_client_mapping_resolution(
            QUALITY_CLIENT_MAPPING_RESOLUTION_REPORT,
            quality_radar.build_client_mapping_resolution(
                _qr_cells, _qr_map, _qr_loaded))
        _qr_group_rows = quality_radar.build_client_group_reconciliation(
            _qr_cells, _qr_map, _qr_loaded)
        n_qr_grp = quality_radar.write_client_group_reconciliation(
            QUALITY_CLIENT_GROUP_RECONCILIATION_REPORT, _qr_group_rows)
        _qr_dim_exc = quality_radar.build_dimension_exceptions(
            _qr_cells, _qr_map, _qr_loaded)
        n_qr_dexc = quality_radar.write_dimension_exceptions(
            QUALITY_DIMENSION_EXCEPTIONS_REPORT, _qr_dim_exc)
        _qr_py = quality_radar.project_year_profile(_qr_cells)

        # QR-WP4 — period maturity. QR-D05 (what declares a month closed) is
        # unresolved, so the latest month is PROVISIONAL and carries
        # Official_Movement_Eligible=N. No movement is classified anywhere.
        _qr_period_rows = quality_radar.build_period_maturity_rows(
            _qr_cells, _qr_master, _qr_loaded)
        n_qr_period = quality_radar.write_period_maturity(
            QUALITY_PERIOD_MATURITY_REPORT, _qr_period_rows)
        _qr_prov = {r["Month"] for r in _qr_period_rows
                    if r["Period_State"] == quality_radar.PERIOD_PROVISIONAL}
        print(f"      {QUALITY_PERIOD_MATURITY_REPORT.name}: {n_qr_period} "
              f"month/metric row(s); provisional {sorted(_qr_prov)} excluded "
              f"from official movement (QR-D05 pending)")

        _qr_unmapped = [r for r in _qr_group_rows
                        if r["Scope_Type"] == "UNMAPPED"
                        and r["Metric"] == "Accuracy"]
        _qr_n_groups = len({r["Client_Group"] for r in _qr_group_rows
                            if r["Scope_Type"] == "GROUP"})
        _qr_absent_seg = sum(
            1 for r in quality_radar.build_dimension_catalog(
                _qr_cells, _qr_loaded)
            if r["Support_State"] == quality_radar.SUPPORT_NOT_IN_EXTRACT)
        print(f"      {QUALITY_DIMENSION_CATALOG_REPORT.name}: {n_qr_dim} "
              f"dimension value(s); {_qr_absent_seg} architecturally-supported "
              f"segment(s) NOT_IN_EXTRACT (blank, never zero)")
        print(f"      {QUALITY_OBSERVED_COMBINATION_REPORT.name}: {n_qr_comb} "
              f"combination(s) — the grid is not a Cartesian product")
        print(f"      {QUALITY_CLIENT_MAPPING_RESOLUTION_REPORT.name}: "
              f"{n_qr_cmap} raw client(s); mapping "
              f"{_qr_map['hash'][:12]}…; {len(_qr_map['conflicts'])} "
              f"conflicting mapping row(s)")
        print(f"      {QUALITY_CLIENT_GROUP_RECONCILIATION_REPORT.name}: "
              f"{n_qr_grp} row(s); {_qr_n_groups} group(s); unmapped "
              f"denominator {_qr_unmapped[0]['Denominator'] if _qr_unmapped else 'n/a'} "
              f"(mapped + unmapped == enterprise)")
        print(f"      {QUALITY_DIMENSION_EXCEPTIONS_REPORT.name}: {n_qr_dexc} "
              f"dimensional/mapping exception(s); Project Year policy "
              f"{_qr_py['trendPolicy']}")

        quality_radar_status = {
            "resultCells": n_qr_cells,
            "clientMappingHash": _qr_map["hash"],
            "clientGroups": _qr_n_groups,
            "dimensionExceptions": n_qr_dexc,
            "projectYearProfile": _qr_py,
            "snapshotSha256": _qr_loaded["snapshot_id"],
            "exceptions": n_qr_exc,
            "blockingExceptions": _qr_p0,
            "accuracy": _qr_acc,
            "completeness": _qr_comp,
            "standardMaster": _qr_master,
            "benchmarkAccuracy": _qr_bm_acc,
            "benchmarkCompleteness": _qr_bm_comp,
        }
    else:
        print(f"      {paths.QA_PERFORMANCE_CSV.name}: absent — Quality Radar "
              f"source foundation skipped (not a build failure)")

    # ---- 7. Reconciliation step (Phase 6 e) ----
    # KPI-strip aggregates pinned vs baseline_metrics_v3.json. Drift writes
    # reconciliation_drift.csv + stderr signal; clean run deletes stale
    # drift report and logs one-line OK. Does not raise — keeps the rendered
    # HTML intact so the user can still inspect a drifted build.
    reconciliation = _run_reconciliation_step(
        dashboard, RECONCILIATION_BASELINE, RECONCILIATION_DRIFT_REPORT
    )

    return {
        "rows_loaded": len(actuals),
        "qa_coderqa_rows": len(coderqa_rows),
        "qa_gamma_rows": len(gamma_rows),
        "qa_inventory_rows": len(inventory.get("rows") or []),
        "commitments_rows": len(commitments),
        "mrm_inventory_rows": len(mrm_inventory.get("rows") or []),
        "mapping_entries": len(mapping),
        "mapping_coverage": coverage,
        "goal_rows": len(goals),
        "qa_goal_rows": len(qa_goals),
        # Diagnostic actual-derived CPH (former "global fallback" values) —
        # renamed so no consumer can mistake them for goals.
        "portfolio_actual_cph": portfolio_actual_cph,
        "portfolio_actual_qa_cph": qa_portfolio_actual_cph,
        # Match-level counts may carry a None key = UNRESOLVED rows.
        "match_level_counts": dict(coder_levels),
        "qa_match_level_counts": dict(qa_levels),
        "unresolved_goal_report": unresolved_rpt,
        "inventory_miss_analysis": inventory_miss_analysis,
        "commitment_allocation_validation": _allocation_validation,
        "commitment_allocation_reconciliation": _allocation_reconciliation,
        "downstream_demand_components": ((dashboard.get("pulse") or {}).get(
            "ogDemandComponents") or []),
        "downstream_demand_reconciliation": ((dashboard.get("pulse") or {}).get(
            "ogReconciliation") or []),
        "downstream_demand_reconciliation_summary": ((dashboard.get("pulse") or {}).get(
            "ogReconciliationSummary") or {}),
        "unmapped_raws": n_unmapped,
        "goals_client_diff": diff,
        "dashboard": dashboard,
        "reconciliation": reconciliation,
        "historical_monthly_mix_rows": n_historical_mix,
        "historical_trend_card_rows": n_trend_cards,
        # QR-WP1 — None when the QA extract is absent. Separate from the KPI
        # reconciliation set; Quality Radar carries its own invariants.
        "quality_radar": quality_radar_status,
        # The calendar date the freshness battery was anchored to — consumers
        # (smoke 3.1.G mirror) reuse it instead of re-sampling date.today(),
        # which would race across midnight.
        "run_date": _run_date_str,
    }


def main() -> int:
    """Exit codes: 0 clean · 1 crash · 2 required input missing ·
    3 reconciliation drift (only with --strict).

    Default behavior is unchanged (drift renders the dashboard and exits 0,
    signalling via stderr + reconciliation_drift.csv). Pass --strict on
    scheduled/CI runs so drift and missing inputs become loud failures
    instead of artifacts someone must remember to open.

    `--governed-clock YYYY-MM-DD` (D-52) is a PASS-THROUGH to the existing
    `run(governed_clock=...)` injection — not a second override path. It exists
    so a governed build is reproducible from the command line, which any
    clean-tree validation needs: without it, a CLI run samples the wall calendar
    date and rewrites the clock-bearing artifacts.
    """
    argv = sys.argv[1:]
    strict = "--strict" in argv
    governed_clock = None
    _flag = "--governed-clock"
    for i, arg in enumerate(argv):
        if arg == _flag and i + 1 < len(argv):
            governed_clock = argv[i + 1]
        elif arg.startswith(_flag + "="):
            governed_clock = arg.split("=", 1)[1]
    try:
        status = run(governed_clock=governed_clock)
    except Exception as e:
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        import traceback; traceback.print_exc()
        return 1
    if isinstance(status, dict) and status.get("status") == "missing_input":
        return 2

    # Post-build analysis artifact — refresh the CPH goal fallback report.
    # Never allowed to fail the build; it only reads what run() already used.
    try:
        import fallback_report
        fallback_report.generate()
    except Exception as e:
        print(f"WARNING: fallback report generation failed: "
              f"{type(e).__name__}: {e}", file=sys.stderr)

    if strict:
        recon = (status or {}).get("reconciliation") or {}
        if recon.get("status") == "drift":
            print("STRICT: reconciliation drift — failing build", file=sys.stderr)
            return 3
    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
