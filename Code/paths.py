r"""Single source of truth for all file paths in the dashboard build.

Data_Source and outputs are stored in Ashwini's OneDrive folder:
  C:\Users\emaynar3\OneDrive - UHG\Koppula, Ashwini's files - Daily_Onshore_2026

Code lives in the GitHub repository (this file), but reads/writes to OneDrive.
"""
from __future__ import annotations

from pathlib import Path

CODE_DIR = Path(__file__).parent.resolve()
# ROOT is the GitHub repo root (for documentation only)
ROOT = CODE_DIR.parent
# ONEDRIVE is where all data and outputs live
ONEDRIVE = Path(r"C:\Users\emaynar3\OneDrive - UHG\Koppula, Ashwini's files - Daily_Onshore_2026")
DATA_DIR = ONEDRIVE / "Data_Source"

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

# ---- Documentation (GitHub repo root) ----
README_MD = ROOT / "README.md"

# ---- Render output (OneDrive, user-visible) ----
OUTPUT_HTML = ONEDRIVE / "Onshore_Monthly_Tracker.html"

# ---- Runtime artifacts (OneDrive, co-output dir) ----
UNMAPPED_REPORT = ONEDRIVE / "unmapped_clients.csv"
MAPPING_CONFLICTS = ONEDRIVE / "mapping_conflicts.csv"
GOALS_DIFF_REPORT = ONEDRIVE / "goals_client_diff.csv"
DATA_QUALITY_WARNINGS = ONEDRIVE / "data_quality_warnings.csv"
RECONCILIATION_DRIFT = ONEDRIVE / "reconciliation_drift.csv"
FILTERED_ACTUALS_CSV = ONEDRIVE / "filtered_actuals.csv"
INVENTORY_MISSES_CSV = ONEDRIVE / "inventory_misses.csv"
INVENTORY_MISS_DIAGNOSTICS_CSV = ONEDRIVE / "inventory_miss_diagnostics.csv"
INVENTORY_MISSES_RECONCILIATION_CSV = ONEDRIVE / "inventory_misses_reconciliation.csv"
OG_RATIOS_CSV = ONEDRIVE / "og_ratios.csv"
DOWNSTREAM_DEMAND_COMPONENTS_CSV = ONEDRIVE / "downstream_demand_components.csv"
DOWNSTREAM_DEMAND_RECONCILIATION_CSV = ONEDRIVE / "downstream_demand_reconciliation.csv"
DOWNSTREAM_DEMAND_RECONCILIATION_SUMMARY_CSV = ONEDRIVE / "downstream_demand_reconciliation_summary.csv"
COMMITMENT_ALLOCATION_CSV = ONEDRIVE / "commitment_allocation.csv"
COMMITMENT_ALLOCATION_VALIDATION_CSV = ONEDRIVE / "commitment_allocation_validation.csv"
COMMITMENT_ALLOCATION_RECONCILIATION_CSV = ONEDRIVE / "commitment_allocation_reconciliation.csv"
GOAL_MATCH_REPORT_CSV = ONEDRIVE / "goal_match_report.csv"
CPH_GOAL_DATA_ISSUES_CSV = ONEDRIVE / "cph_goal_data_issues.csv"
CPH_GOAL_CALIBRATION_REVIEW_CSV = ONEDRIVE / "cph_goal_calibration_review.csv"
CLIENT_PULSE_START_RECONCILIATION_CSV = ONEDRIVE / "client_pulse_start_reconciliation.csv"
HISTORICAL_MONTHLY_MIX_CSV = ONEDRIVE / "historical_monthly_mix.csv"
HISTORICAL_TREND_CARD_VALIDATION_CSV = ONEDRIVE / "historical_trend_card_validation.csv"
HISTORICAL_YTD_VALIDATION_CSV = ONEDRIVE / "historical_ytd_validation.csv"
INVENTORY_DOH_VALIDATION_CSV = ONEDRIVE / "inventory_doh_validation.csv"
CODING_TYPE_MIX_CSV = ONEDRIVE / "coding_type_mix.csv"
CAPACITY_NEEDED_VALIDATION_CSV = ONEDRIVE / "capacity_needed_validation.csv"
CAPACITY_CALENDAR_YEAR_VALIDATION_CSV = ONEDRIVE / "capacity_calendar_year_validation.csv"

# ---- CAP program (Capacity) governance artifacts (OneDrive) ----
BASELINE_CAPTURE_MANIFEST_JSON = ONEDRIVE / "baseline_capture_manifest.json"
BASELINE_CAPTURE_LEDGER_JSON = ONEDRIVE / "baseline_capture_derivation_ledger.json"
BASELINE_CAPTURES_DIR = ONEDRIVE / "baseline_captures"
CAP_VALIDATION_LOG = ONEDRIVE / "cap_m0_validation.log"
CAP_GOVERNANCE_TRUTH_JSON = ONEDRIVE / "cap_governance_truth.json"
CAP_KEY_ACCOUNT_MOVEMENT_CSV = ONEDRIVE / "cap_key_account_movement_reconciliation.csv"
CAP_WP1_RECOVERY_FIXTURES_JSON = ONEDRIVE / "cap_wp1_recovery_contract_fixtures.json"

# ---- Quality Radar artifacts (OneDrive) ----
QUALITY_SOURCE_PROFILE_JSON = ONEDRIVE / "quality_source_profile.json"
QUALITY_METRIC_RECONCILIATION_CSV = ONEDRIVE / "quality_metric_reconciliation.csv"
QUALITY_EXCEPTIONS_CSV = ONEDRIVE / "quality_exceptions.csv"
QUALITY_STANDARD_RESOLUTION_CSV = ONEDRIVE / "quality_standard_resolution.csv"
QUALITY_STANDARD_COVERAGE_CSV = ONEDRIVE / "quality_standard_coverage.csv"
QUALITY_PERIOD_MATURITY_CSV = ONEDRIVE / "quality_period_maturity.csv"
QUALITY_TREND_COMPARABILITY_CSV = ONEDRIVE / "quality_trend_comparability.csv"
QUALITY_CLIENT_GROUP_RECONCILIATION_CSV = ONEDRIVE / "quality_client_group_reconciliation.csv"
QUALITY_RUN_MANIFEST_JSON = ONEDRIVE / "quality_run_manifest.json"
QUALITY_DIMENSION_CATALOG_CSV = ONEDRIVE / "quality_dimension_catalog.csv"
QUALITY_OBSERVED_COMBINATION_CATALOG_CSV = ONEDRIVE / "quality_observed_combination_catalog.csv"
QUALITY_CLIENT_MAPPING_RESOLUTION_CSV = ONEDRIVE / "quality_client_mapping_resolution.csv"
QUALITY_DIMENSION_EXCEPTIONS_CSV = ONEDRIVE / "quality_dimension_exceptions.csv"

# CAP-WP2 Stage 5
CAPACITY_GOAL_RECONCILIATION_CSV = ONEDRIVE / "capacity_goal_reconciliation.csv"
