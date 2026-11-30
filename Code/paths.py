"""Single source of truth for all file paths in the dashboard build.

Resolves paths via __file__ — cwd-independent. Works from any invocation:
  python Code/orchestrator.py
  cd Code && python orchestrator.py

Layout:
  ROOT/
    Code/                  (this file lives here)
    Data_Source/           (read-only input data)
    Onshore_Monthly_Tracker.html   (rendered output)
    {unmapped_clients,goals_client_diff,data_quality_warnings,
     reconciliation_drift}.csv     (runtime artifacts)
"""
from __future__ import annotations

from pathlib import Path

CODE_DIR = Path(__file__).parent.resolve()
ROOT = CODE_DIR.parent
DATA_DIR = ROOT / "Data_Source"

# ---- Read-only input data (Data_Source/) ----
CLIENT_MAPPING_CSV = DATA_DIR / "Client_Mapping.csv"
CPH_GOALS_XLSX = DATA_DIR / "CY26_CPH_Goals.xlsx"
DAILY_ONSHORE_CSV = DATA_DIR / "Daily_Onshore_2026.csv"
DAILY_CODERQA_CSV = DATA_DIR / "Daily_Onshore_CoderQA_2026.csv"
DAILY_GAMMA_CSV = DATA_DIR / "Daily_Onshore_Gamma_2026.csv"
INVENTORY_MRM_CSV = DATA_DIR / "Open_Inventory_MRM.csv"
INVENTORY_GAMMA_CSV = DATA_DIR / "Open_Inventory_Gamma.csv"
INVENTORY_CODERQA_CSV = DATA_DIR / "CoderQA_Inventory.csv"
COMMITMENTS_XLSX = DATA_DIR / "Onshore_Commitments_v2.xlsx"
QUARTERLY_GOALS_CSV = DATA_DIR / "Quarterly_Goals.csv"   # O-F: monthly volume goals (VH-maintained)
# Quality Radar (QR-WP1) — validated QA result cells. Hash-pinned evidence
# snapshot; see QUALITY_RADAR_EXECUTIVE_SEMANTIC_ARCHITECTURE.md section B.
QA_PERFORMANCE_CSV = DATA_DIR / "QA_Performance_Onshore_Query.csv"
UNMAPPED_CLIENTS_TEMPLATE_CSV = DATA_DIR / "unmapped_clients_template.csv"
BASELINE_METRICS_JSON = DATA_DIR / "baseline_metrics_v3.json"
# D-52: governed authorization records for baseline re-pins. An INPUT (never a
# generated artifact), so it lives under Data_Source and stays outside the ROOT
# production-artifact registry that the 40-entry manifest governs.
BASELINE_APPROVALS_JSON = DATA_DIR / "baseline_approvals.json"
BASELINE_METRICS_V2_JSON = DATA_DIR / "baseline_metrics_v2.json"
BASELINE_METRICS_V1_JSON = DATA_DIR / "baseline_metrics.json"

# ---- Documentation (root) ----
README_MD = ROOT / "README.md"

# ---- Render output (root, user-visible) ----
OUTPUT_HTML = ROOT / "Onshore_Monthly_Tracker.html"

# ---- Runtime artifacts (root, co-output dir) ----
UNMAPPED_REPORT = ROOT / "unmapped_clients.csv"
MAPPING_CONFLICTS = ROOT / "mapping_conflicts.csv"
GOALS_DIFF_REPORT = ROOT / "goals_client_diff.csv"
DATA_QUALITY_WARNINGS = ROOT / "data_quality_warnings.csv"
RECONCILIATION_DRIFT = ROOT / "reconciliation_drift.csv"
FILTERED_ACTUALS_CSV = ROOT / "filtered_actuals.csv"
INVENTORY_MISSES_CSV = ROOT / "inventory_misses.csv"
INVENTORY_MISS_DIAGNOSTICS_CSV = ROOT / "inventory_miss_diagnostics.csv"
INVENTORY_MISSES_RECONCILIATION_CSV = ROOT / "inventory_misses_reconciliation.csv"
OG_RATIOS_CSV = ROOT / "og_ratios.csv"   # O-G ratio-engine transparency artifact (Phase A)
DOWNSTREAM_DEMAND_COMPONENTS_CSV = ROOT / "downstream_demand_components.csv"
DOWNSTREAM_DEMAND_RECONCILIATION_CSV = ROOT / "downstream_demand_reconciliation.csv"
DOWNSTREAM_DEMAND_RECONCILIATION_SUMMARY_CSV = ROOT / "downstream_demand_reconciliation_summary.csv"
COMMITMENT_ALLOCATION_CSV = ROOT / "commitment_allocation.csv"   # D-29 two-lane attribution provenance (v1.4 Loop A)
COMMITMENT_ALLOCATION_VALIDATION_CSV = ROOT / "commitment_allocation_validation.csv"
COMMITMENT_ALLOCATION_RECONCILIATION_CSV = ROOT / "commitment_allocation_reconciliation.csv"
GOAL_MATCH_REPORT_CSV = ROOT / "goal_match_report.csv"   # goal-integrity row-level match/coverage provenance
# D-36 operator remediation layer (derived from goal_match_report evidence)
CPH_GOAL_DATA_ISSUES_CSV = ROOT / "cph_goal_data_issues.csv"
CPH_GOAL_CALIBRATION_REVIEW_CSV = ROOT / "cph_goal_calibration_review.csv"
CLIENT_PULSE_START_RECONCILIATION_CSV = ROOT / "client_pulse_start_reconciliation.csv"
HISTORICAL_MONTHLY_MIX_CSV = ROOT / "historical_monthly_mix.csv"
HISTORICAL_TREND_CARD_VALIDATION_CSV = ROOT / "historical_trend_card_validation.csv"
HISTORICAL_YTD_VALIDATION_CSV = ROOT / "historical_ytd_validation.csv"
INVENTORY_DOH_VALIDATION_CSV = ROOT / "inventory_doh_validation.csv"   # D-42 (O-L) numerator/denominator grain alignment
CODING_TYPE_MIX_CSV = ROOT / "coding_type_mix.csv"   # Wave 2: planned vs delivered Coding Type mix, per window / type / portfolio
# Analysis-only Capacity Needed source-to-render reconciliation.
CAPACITY_NEEDED_VALIDATION_CSV = ROOT / "capacity_needed_validation.csv"
#: CAP-WP2 §7.3 — one row per commitment window, exposing every input to the
#: calendar-year proration so any row can be recomputed by hand.
CAPACITY_CALENDAR_YEAR_VALIDATION_CSV = (
    ROOT / "capacity_calendar_year_validation.csv")

# ---- CAP program (Capacity) governance artifacts ----
# CAP-BL-004: versioned baseline capture manifest + derivation ledger. Written
# only by an explicit `--write` re-pin, never by a dry run (CAP-BL-001).
BASELINE_CAPTURE_MANIFEST_JSON = ROOT / "baseline_capture_manifest.json"
BASELINE_CAPTURE_LEDGER_JSON = ROOT / "baseline_capture_derivation_ledger.json"
# CAP-WP0R-R1 / Correction 4: immutable per-Capture_ID history. The root
# copies above are ACTIVE POINTERS; this directory is authoritative.
BASELINE_CAPTURES_DIR = ROOT / "baseline_captures"
# CAP-WP0R-R1 / independent re-review finding 3: the validation log the active
# capture identity is built on. Its SHA-256 enters the Capture_ID preimage, so
# it must live in the repository rather than in a temporary directory.
CAP_VALIDATION_LOG = ROOT / "cap_m0_validation.log"
# CAP-WP0R-R1 / independent re-review finding 7: the single GENERATED source
# of truth for every dynamic governance value (counts, hashes, identities).
# Documents cite it; the documentation-consistency gate validates against it.
CAP_GOVERNANCE_TRUTH_JSON = ROOT / "cap_governance_truth.json"
# CAP-WP0R-R1 / Correction 10: Key Account movement reconciliation.
CAP_KEY_ACCOUNT_MOVEMENT_CSV = ROOT / "cap_key_account_movement_reconciliation.csv"
# CAP-WP1-v1.2 recovery scenario contract fixtures (specification-level only;
# CONTRACT_VALIDATOR_ONLY / NOT_PRODUCTION_RECOVERY_IMPLEMENTATION).
CAP_WP1_RECOVERY_FIXTURES_JSON = ROOT / "cap_wp1_recovery_contract_fixtures.json"

# ---- Quality Radar artifacts (QUALITY_RADAR_EXECUTIVE_SEMANTIC_ARCHITECTURE
# section N). Deterministic, unrounded, sorted by total keys; no hidden
# current-time dependency. ----
QUALITY_SOURCE_PROFILE_JSON = ROOT / "quality_source_profile.json"
QUALITY_METRIC_RECONCILIATION_CSV = ROOT / "quality_metric_reconciliation.csv"
QUALITY_EXCEPTIONS_CSV = ROOT / "quality_exceptions.csv"
QUALITY_STANDARD_RESOLUTION_CSV = ROOT / "quality_standard_resolution.csv"
QUALITY_STANDARD_COVERAGE_CSV = ROOT / "quality_standard_coverage.csv"
QUALITY_PERIOD_MATURITY_CSV = ROOT / "quality_period_maturity.csv"
QUALITY_TREND_COMPARABILITY_CSV = ROOT / "quality_trend_comparability.csv"
QUALITY_CLIENT_GROUP_RECONCILIATION_CSV = ROOT / "quality_client_group_reconciliation.csv"
QUALITY_RUN_MANIFEST_JSON = ROOT / "quality_run_manifest.json"
# QR-WP3 — dimensional model, support states and client-group attribution.
QUALITY_DIMENSION_CATALOG_CSV = ROOT / "quality_dimension_catalog.csv"
QUALITY_OBSERVED_COMBINATION_CATALOG_CSV = ROOT / "quality_observed_combination_catalog.csv"
QUALITY_CLIENT_MAPPING_RESOLUTION_CSV = ROOT / "quality_client_mapping_resolution.csv"
QUALITY_DIMENSION_EXCEPTIONS_CSV = ROOT / "quality_dimension_exceptions.csv"

# CAP-WP2 Stage 5 — the §7.5 goal-versus-commitment reconciliation driver
# analysis. One row per commitment window, ranked by variance, every input
# exposed so a row recomputes by hand.
CAPACITY_GOAL_RECONCILIATION_CSV = (
    ROOT / "capacity_goal_reconciliation.csv")
