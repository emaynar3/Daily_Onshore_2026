"""O-G ratio engine — E2E Commitment Cascade, downstream-demand ratios.

Phase A (visibility-only, compute layer). Derives the empirical downstream
conversion ratios that turn coded charts into expected N&U / PercentQA / NPI
demand, with the Trust-First guardrails:

  * Feed-aligned denominator — coding volume is clipped to the numerator
    stream's max StatusDate before dividing, so a fresh coding feed is never
    divided by a stale Gamma feed (the single most important correctness rule,
    OG_OH §2.3 / Trust Sprint 2).
  * Hierarchical fallback — Client×Bucket×PY (L0) → Group×Bucket×PY (L1) →
    Bucket×PY (L2); thin cells back off so a 3-chart grain never emits a wild
    ratio (mirrors cph_goals CphResolver idiom).
  * Confidence scoring — every ratio scores High / Medium / Low on volume
    sufficiency, feed freshness, and denominator stability (sanity cap).
  * cannot_evaluate — stale-beyond-gray, sub-floor at the coarsest level, or
    above the sanity cap never publish a number.

D-19: this module estimates demand and scores confidence. It assigns nothing,
owns nothing, schedules nothing. It does NOT touch the QA tab (NPI is read
through this separate path; qa_production.EXCLUDED_WORK_FUNCTIONS is unchanged)
and adds nothing to the reconciled KPI strip.

Compute-only: no HTML, no render. Consumers (Exec / KA / Pulse) read the
returned table; the orchestrator writes it to og_ratios.csv for audit.
"""
from __future__ import annotations

import csv
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import paths
import canonical_numeric
import client_mapping
from client_pulse import _canon_program_bucket

# ---- Stream definitions (Gamma Work_Function -> O-G stream) ----
NU_WORK_FUNCTIONS = {"NUQA", "2QA", "Vendor QA"}
PERCENTQA_WORK_FUNCTIONS = {"PercentQA", "LAPercentQA"}
NPI_WORK_FUNCTIONS = {"NPI Research"}
STREAMS = ("N&U", "PercentQA", "NPI")
PERCENTQA_PLANNED_RATIO = 0.10  # commitment PercentQA_Pct (sampling plan)

# ---- Trust constants (proposed; VH to lock per OG_PhaseA_Build_Prep §3.4) ----
CONFIDENCE_FLOOR_CHARTS = 1_000      # below this denominator -> fall back / Low
VOLUME_HIGH_CHARTS = 25_000          # >= this denominator -> volume tier High
FRESHNESS_HIGH_DAYS = 14             # numerator-feed age <= this -> freshness High
FRESHNESS_MED_DAYS = 35              # <= this -> Medium; beyond -> Low
STALENESS_GRAY_DAYS = 45             # beyond this -> cannot_evaluate (too stale)
RATIO_SANITY_CAP = 0.60              # ratio above this -> cohort/denominator artifact
TRAILING_NOTE = "season-to-date, feed-aligned"  # methodology actually used (validated)

_TIER_RANK = {"High": 3, "Medium": 2, "Low": 1, "cannot_evaluate": 0}


def _canon_bucket(raw: str) -> str:
    """Normalize a coding Review_Case OR a Gamma Program_Bucket to one shared
    bucket key. Coding side canonicalizes via the shared Program_Bucket contract
    (so PHY/HCR -> Chart_Review, Housecalls -> HOUSECALLS); Gamma already emits
    Chart_Review / IOA / Housecalls. Upper-case the result so the coding
    'HOUSECALLS' and Gamma 'Housecalls' land on the same key."""
    if not raw:
        return ""
    mapped = _canon_program_bucket(raw)
    return mapped.upper()


def _bucket_display(canon: str) -> str:
    return {"CHART_REVIEW": "Chart_Review", "IOA": "IOA", "HOUSECALLS": "Housecalls"}.get(
        canon, canon.title())


def _days_between(iso_today: str, iso_feed: str) -> int:
    """Staleness = today − feed, floored at 0. A future-dated feed (feed > today)
    reads as 0 (fresh), never as positive staleness via abs()."""
    try:
        a = datetime.strptime(iso_today, "%Y-%m-%d").date()
        b = datetime.strptime(iso_feed, "%Y-%m-%d").date()
        return max(0, (a - b).days)
    except (ValueError, TypeError):
        return 9999


def load_gamma_streams(path: str | Path, mapping: dict) -> list[dict]:
    """Read the Gamma actuals file directly (separate from the QA-tab loader),
    keep only the three O-G streams, and enrich Client -> StandardizedClient /
    Group via the shared mapping. NPI Research is INCLUDED here (it is excluded
    only from the QA tab). Returns normalized rows.

    Dates are coerced to ISO via the shared normalizer so a non-ISO upstream
    export (e.g. M/D/YY) cannot silently break feed-staleness / freshness
    (which otherwise degrades every cell to cannot_evaluate)."""
    import Onshore_Monthly_Tracker as tracker  # shared ISO date normalizer (call-time import: no cycle)
    out: list[dict] = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            wf = (row.get("Work_Function") or "").strip()
            if wf in NU_WORK_FUNCTIONS:
                stream = "N&U"
            elif wf in PERCENTQA_WORK_FUNCTIONS:
                stream = "PercentQA"
            elif wf in NPI_WORK_FUNCTIONS:
                stream = "NPI"
            else:
                continue
            try:
                charts = float(row.get("Chart_Count") or 0)
            except (TypeError, ValueError):
                charts = 0.0
            out.append({
                "stream": stream,
                "rawClient": (row.get("Client") or "").strip(),
                "bucket": _canon_bucket((row.get("Program_Bucket") or "").strip()),
                "projectYear": (row.get("Project_Year") or "").strip(),
                "statusDate": tracker._normalize_status_date(row.get("StatusDate") or ""),
                "charts": charts,
            })
    # Enrich with mapping (StandardizedClient / Group) — read-only copy.
    enriched = client_mapping.apply_mapping(
        [{"Client": r["rawClient"], **r} for r in out], mapping, raw_col="Client",
        source_file="Daily_Onshore_Gamma_2026.csv(O-G)", unmapped_tracker={})
    for r in enriched:
        r["std"] = r.get("StandardizedClient") or r["rawClient"]
        r["group"] = r.get("Group") or r["std"]
        # Housecalls rollup (mirror the rest of the pipeline): housecalls is a
        # program tracked by segment, not by plan, so its O-G actuals roll up to
        # one "Housecalls" client/group. r["bucket"] is already canonical.
        if r["bucket"] == "HOUSECALLS":
            r["std"] = client_mapping.HOUSECALLS_ROLLUP_CLIENT
            r["group"] = client_mapping.HOUSECALLS_ROLLUP_CLIENT
    return enriched


def _coding_bucket_py(coding_actuals: list[dict]) -> list[dict]:
    """Project coding actuals onto (std, group, bucket, py, statusDate, charts).

    StatusDate is re-normalized to ISO defensively — the orchestrator already
    passes normalized actuals, but this keeps the ratio engine correct even if
    a future caller feeds raw (non-ISO) rows."""
    import Onshore_Monthly_Tracker as tracker  # shared ISO date normalizer (call-time import: no cycle)
    rows = []
    for r in coding_actuals:
        bucket = _canon_bucket((r.get("Review_Case") or "").strip())
        if not bucket:
            continue
        try:
            charts = float(r.get("Chart_Count") or 0)
        except (TypeError, ValueError):
            charts = 0.0
        rows.append({
            "std": r.get("StandardizedClient") or (r.get("Client") or ""),
            "group": r.get("Group") or r.get("StandardizedClient") or (r.get("Client") or ""),
            "bucket": bucket,
            "projectYear": (str(r.get("Project_Year")) or "").strip(),
            "statusDate": tracker._normalize_status_date(r.get("StatusDate") or ""),
            "charts": charts,
        })
    return rows


def _score_confidence(denominator: float, staleness_days: int, ratio: float,
                      match_level: str) -> tuple[str, list[str]]:
    """High / Medium / Low / cannot_evaluate from volume, freshness, stability.
    Overall = worst-of the dimensions (conservative — Trust First)."""
    notes: list[str] = []
    # hard cannot_evaluate gates
    if staleness_days > STALENESS_GRAY_DAYS:
        return "cannot_evaluate", [f"feed {staleness_days}d stale (> {STALENESS_GRAY_DAYS}d)"]
    if denominator < CONFIDENCE_FLOOR_CHARTS and match_level == "L2":
        return "cannot_evaluate", [f"denominator {denominator:,.0f} < floor at coarsest grain"]
    if ratio >= 1.0:
        return "cannot_evaluate", [f"ratio {ratio*100:.0f}% >= 100% (cohort/denominator artifact)"]

    # volume tier
    if denominator >= VOLUME_HIGH_CHARTS:
        vol = "High"
    elif denominator >= CONFIDENCE_FLOOR_CHARTS:
        vol = "Medium"
    else:
        vol = "Low"; notes.append(f"thin denominator {denominator:,.0f}")
    # freshness tier
    if staleness_days <= FRESHNESS_HIGH_DAYS:
        fresh = "High"
    elif staleness_days <= FRESHNESS_MED_DAYS:
        fresh = "Medium"; notes.append(f"feed {staleness_days}d stale")
    else:
        fresh = "Low"; notes.append(f"feed {staleness_days}d stale")
    # stability / sanity
    if ratio > RATIO_SANITY_CAP:
        stab = "Low"; notes.append(f"ratio {ratio*100:.0f}% above sanity cap {RATIO_SANITY_CAP*100:.0f}% (cohort lag)")
    else:
        stab = "High"
    # match-level penalty
    lvl = {"L0": "High", "L1": "Medium", "L2": "Medium"}.get(match_level, "Low")

    overall = min((vol, fresh, stab, lvl), key=lambda t: _TIER_RANK[t])
    return overall, notes


def build_ratio_engine(coding_actuals: list[dict], gamma_rows: list[dict],
                       today_str: str) -> dict:
    """Compute feed-aligned downstream ratios with confidence, at every grain
    needed for hierarchical fallback. Returns a dict with lookup tables and
    feed metadata. Pure compute — no I/O."""
    coding = _coding_bucket_py(coding_actuals)

    # feed max per stream (numerator feed freshness anchor)
    feed_max: dict[str, str] = {}
    for r in gamma_rows:
        s = r["stream"]
        if r["statusDate"]:
            feed_max[s] = max(feed_max.get(s, ""), r["statusDate"])

    # numerator sums at each grain
    num_bucket: dict = defaultdict(float)   # (stream,bucket,py)
    num_group: dict = defaultdict(float)    # (stream,group,bucket,py)
    num_client: dict = defaultdict(float)   # (stream,std,bucket,py)
    for r in gamma_rows:
        key = (r["stream"], r["bucket"], r["projectYear"])
        num_bucket[key] += r["charts"]
        num_group[(r["stream"], r["group"], r["bucket"], r["projectYear"])] += r["charts"]
        num_client[(r["stream"], r["std"], r["bucket"], r["projectYear"])] += r["charts"]

    # denominators are stream-feed-aligned: clip coding to <= feed_max[stream]
    den_bucket: dict = {}
    den_group: dict = {}
    den_client: dict = {}
    for stream in STREAMS:
        upto = feed_max.get(stream, today_str)
        for c in coding:
            bkey = (stream, c["bucket"], c["projectYear"])
            den_bucket[bkey] = den_bucket.get(bkey, 0.0) + (c["charts"] if c["statusDate"] <= upto else 0.0)
            gkey = (stream, c["group"], c["bucket"], c["projectYear"])
            den_group[gkey] = den_group.get(gkey, 0.0) + (c["charts"] if c["statusDate"] <= upto else 0.0)
            ckey = (stream, c["std"], c["bucket"], c["projectYear"])
            den_client[ckey] = den_client.get(ckey, 0.0) + (c["charts"] if c["statusDate"] <= upto else 0.0)

    # bucket-level ratios (the stable L2 backbone)
    bucket_ratio: dict = {}
    for (stream, bucket, py), num in num_bucket.items():
        den = den_bucket.get((stream, bucket, py), 0.0)
        if den <= 0:
            continue
        ratio = num / den
        stale = _days_between(today_str, feed_max.get(stream, today_str))
        conf, notes = _score_confidence(den, stale, ratio, "L2")
        bucket_ratio[(stream, bucket, py)] = {
            "ratio": ratio, "num": num, "den": den, "confidence": conf,
            "matchLevel": "L2", "feedMax": feed_max.get(stream), "stalenessDays": stale,
            "notes": notes,
        }

    return {
        "feedMax": feed_max,
        "todayStr": today_str,
        "numClient": num_client, "numGroup": num_group, "numBucket": num_bucket,
        "denClient": den_client, "denGroup": den_group, "denBucket": den_bucket,
        "bucketRatio": bucket_ratio,
    }


def ratio_for(engine: dict, stream: str, std: str, group: str, bucket: str,
              py: str) -> dict | None:
    """Resolve a ratio for a cell with hierarchical fallback L0->L1->L2.
    PercentQA returns the planned 0.10 as ratioPlanned alongside the observed.
    Returns None if no bucket-level backbone exists for the cell."""
    bucket = bucket if bucket.isupper() else _canon_bucket(bucket)
    feed = engine["feedMax"].get(stream)
    stale = _days_between(engine["todayStr"], feed) if feed else 9999

    # L0 client
    den0 = engine["denClient"].get((stream, std, bucket, py), 0.0)
    num0 = engine["numClient"].get((stream, std, bucket, py), 0.0)
    # L1 group
    den1 = engine["denGroup"].get((stream, group, bucket, py), 0.0)
    num1 = engine["numGroup"].get((stream, group, bucket, py), 0.0)
    # L2 bucket
    b = engine["bucketRatio"].get((stream, bucket, py))

    # Tier acceptance requires volume (>= floor) AND a SANE ratio (<= sanity cap).
    # Without the sanity gate a thin cohort-lag cell that clears the floor would
    # either publish an inflated client ratio (e.g. 77% vs an 11% bucket norm) or,
    # when >100%, resolve to cannot_evaluate and BLOCK the healthy L2 backbone —
    # zeroing the client's demand. A wild client/group cell instead BACKS OFF to
    # the stable L2 bucket prior (which keeps its own cannot_evaluate gate).
    chosen = None
    if den0 >= CONFIDENCE_FLOOR_CHARTS and num0 > 0 and (num0 / den0) <= RATIO_SANITY_CAP:
        ratio = num0 / den0
        conf, notes = _score_confidence(den0, stale, ratio, "L0")
        chosen = {"ratio": ratio, "num": num0, "den": den0, "matchLevel": "L0",
                  "confidence": conf, "notes": notes}
    elif den1 >= CONFIDENCE_FLOOR_CHARTS and num1 > 0 and (num1 / den1) <= RATIO_SANITY_CAP:
        ratio = num1 / den1
        conf, notes = _score_confidence(den1, stale, ratio, "L1")
        chosen = {"ratio": ratio, "num": num1, "den": den1, "matchLevel": "L1",
                  "confidence": conf, "notes": notes + ["fell back to Group grain"]}
    elif b is not None:
        chosen = {**b, "notes": list(b["notes"]) + ["fell back to Bucket grain (client/group cell thin or above sanity cap)"]}
    else:
        return None

    if stream == "PercentQA":
        chosen["ratioPlanned"] = PERCENTQA_PLANNED_RATIO
        chosen["drift"] = chosen["ratio"] - PERCENTQA_PLANNED_RATIO
    chosen["stream"] = stream
    chosen["bucket"] = bucket
    chosen["projectYear"] = py
    chosen["feedMax"] = feed
    chosen["stalenessDays"] = stale
    return chosen


def build_transparency_rows(engine: dict) -> list[dict]:
    """Flatten the bucket-level backbone into auditable rows for og_ratios.csv.
    One row per (stream, bucket, PY) backbone ratio — the stable cells. Client
    rows are emitted by consumers when they resolve a specific cell."""
    rows = []
    for (stream, bucket, py), v in sorted(engine["bucketRatio"].items()):
        row = {
            "stream": stream,
            "program_bucket": _bucket_display(bucket),
            "project_year": py,
            "match_level": v["matchLevel"],
            "numerator": round(v["num"]),
            "denominator_feed_aligned": round(v["den"]),
            "ratio_observed": round(v["ratio"], 4),
            "ratio_planned": (PERCENTQA_PLANNED_RATIO if stream == "PercentQA" else ""),
            "drift": (round(v["ratio"] - PERCENTQA_PLANNED_RATIO, 4) if stream == "PercentQA" else ""),
            "feed_max_date": v["feedMax"] or "",
            "staleness_days": v["stalenessDays"],
            "confidence": v["confidence"],
            "methodology": TRAILING_NOTE,
            "notes": "; ".join(v["notes"]),
        }
        rows.append(row)
    return rows


def dominant_cell(card: dict) -> tuple[str, str]:
    """The (bucket, project_year) carrying the most committed volume on a card —
    the cell whose ratio best represents the card. Returns ('', '') if none."""
    agg: dict = defaultdict(float)
    for nr in card.get("nestedRows", []) or []:
        b = _canon_bucket((nr.get("programBucket") or ""))
        py = str(nr.get("projectYear") or "")
        if b:
            agg[(b, py)] += nr.get("commitmentOnshore", 0) or 0
    if not agg:
        return ("", "")
    return max(agg.items(), key=lambda kv: kv[1])[0]


def streams_in_scope(card: dict) -> set:
    """Downstream streams a client is actually committed to, per the commitment
    file scope markers carried on each nested row (qaTypes / npiFlags):
      N&U       <- QA_Type == "N&U"
      PercentQA <- QA_Type == "PercentQA"
      NPI       <- NPI_Flag == "Y"
    Aggregated across the card's nested rows (client-level scope). Used to gate
    the per-client demand display AND the portfolio aggregation so a client only
    shows/contributes the streams in its commitment scope."""
    qa: set = set()
    npi: set = set()
    for nr in card.get("nestedRows") or []:
        qa |= set(nr.get("qaTypes") or [])
        npi |= {str(f).strip().upper() for f in (nr.get("npiFlags") or [])}
    out = set()
    if "N&U" in qa:
        out.add("N&U")
    if "PercentQA" in qa:
        out.add("PercentQA")
    if "Y" in npi:
        out.add("NPI")
    return out


def demand_for_card(engine: dict, std: str, group: str, bucket: str, py: str,
                    commitment_onshore: float, season_to_date: float) -> dict:
    """Per-stream downstream-demand estimate for one client at its (bucket, PY)
    cell. Returns {stream: {...}} for streams with an evaluable ratio. Pure
    visibility: expected demand + observed actuals + confidence — no verdict,
    no assignment (D-19)."""
    remaining = max(0.0, (commitment_onshore or 0) - (season_to_date or 0))
    out: dict = {}
    for stream in STREAMS:
        rr = ratio_for(engine, stream, std, group, bucket, py)
        if rr is None or rr["confidence"] == "cannot_evaluate":
            continue
        # PercentQA demand basis = the planned 0.10 (observed is feed-incomplete);
        # observed + drift carried for transparency.
        basis = rr.get("ratioPlanned", rr["ratio"]) if stream == "PercentQA" else rr["ratio"]
        actual = engine["numClient"].get((stream, std, bucket, py), 0.0)
        out[stream] = {
            "ratioBasis": basis,
            "ratioObserved": rr["ratio"],
            "ratioPlanned": rr.get("ratioPlanned"),
            "drift": rr.get("drift"),
            "confidence": rr["confidence"],
            "matchLevel": rr["matchLevel"],
            "expectedFullSeason": (commitment_onshore or 0) * basis,
            "expectedRemaining": remaining * basis,
            "actualCompleted": actual,
            "feedMax": rr["feedMax"],
            "stalenessDays": rr["stalenessDays"],
        }
    return out


# ============================================================================
# SOURCE-SPECIFIC DOWNSTREAM DEMAND COMPONENTS
# ============================================================================
# D-26's empirical hierarchy remains the conversion-rate contract for N&U and
# NPI.  Eligibility is never inferred from that hierarchy: it comes only from
# the exact commitment/source row. PercentQA uses the exact row's parsed
# PercentQA_Pct; the observed empirical ratio is disclosure-only.

SOURCE_CANONICAL = {
    "mrm": "MRM",
    "gamma": "Gamma",
    "episource": "Episource",
}

COMPONENT_CSV_FIELDS = [
    "Client", "Group", "Source", "Segment", "Program_Bucket", "Project_Year",
    "Review_Type", "Start_Date", "Completion_Deadline", "Commitment_Row_ID",
    "Downstream_Work_Type", "Eligible_Base_Volume", "Eligible_Remaining_Volume",
    "Demand_Rate", "Demand_Rate_Unit", "Calculated_Demand",
    "Calculated_Remaining_Demand", "Actual_Completed_Attributed", "To_Complete",
    "Observed_Rate", "Rule_Source", "Eligibility_Rule_Source", "Rule_Match_Level",
    "Denominator_Source", "Calculation_Method", "Actual_Attribution_Method",
    "Is_Aggregated", "Confidence", "Feed_Max_Date", "Inclusion_Reason",
    "Exclusion_Reason", "DQ_Status", "Component_ID",
]

RECONCILIATION_CSV_FIELDS = [
    "Client", "Source", "Segment", "Program_Bucket", "Project_Year",
    "Review_Type", "Start_Date", "Completion_Deadline", "Commitment_Row_ID",
    "Downstream_Work_Type", "Eligible_Base_Volume", "Rule_Value", "Rule_Unit",
    "Rule_Source", "Rule_Match_Level", "Old_Denominator", "New_Denominator",
    "Old_Demand", "New_Demand", "Demand_Change", "Inclusion_Reason",
    "Exclusion_Reason", "DQ_Status", "Old_Component_ID", "New_Component_ID",
    "Source_Row_Has_Requirement",
]


def canonicalize_source(value) -> str:
    """Canonicalize known source aliases without collapsing unknown vendors."""
    raw = str(value or "").strip()
    return SOURCE_CANONICAL.get(raw.casefold(), raw)


def _qa_type(value) -> str:
    raw = str(value or "").strip()
    key = raw.upper().replace(" ", "")
    if key in {"N&U", "N+U", "NU"}:
        return "N&U"
    if key in {"PERCENTQA", "PERCENTAGEQA"}:
        return "PercentQA"
    if key in {"NONE", "NO", "N/A", "NA", "0"}:
        return "None"
    return "" if not raw else f"UNSUPPORTED:{raw}"


def _npi_flag(value) -> str:
    raw = str(value or "").strip().upper()
    if raw in {"Y", "YES", "TRUE", "1"}:
        return "Y"
    if raw in {"N", "NO", "FALSE", "0"}:
        return "N"
    return "" if not raw else f"UNSUPPORTED:{raw}"


def _collect_rule_rows(cards: list[dict]) -> list[dict]:
    rows: list[dict] = []
    ordinal = 0
    for card in cards or []:
        for nested in card.get("nestedRows") or []:
            for raw in nested.get("downstreamRuleRows") or []:
                ordinal += 1
                row = dict(raw)
                row.update({
                    "client": card.get("standardizedClient") or "",
                    "group": card.get("group") or card.get("standardizedClient") or "",
                    "source": canonicalize_source(raw.get("source") or nested.get("source")),
                    "segment": raw.get("segment") or nested.get("segment") or "",
                    "programBucket": _canon_bucket(
                        raw.get("programBucket") or nested.get("programBucket") or ""),
                    "projectYear": str(raw.get("projectYear") or nested.get("projectYear") or ""),
                    "reviewType": raw.get("reviewType") or nested.get("reviewType") or "",
                    "startDate": raw.get("startDate") or nested.get("startDate"),
                    "completionDeadline": (raw.get("completionDeadline")
                                           or nested.get("completionDeadline")),
                    "_analysisId": f"R{ordinal}:{raw.get('commitmentRowId')}",
                })
                rows.append(row)
    return rows


def _rule_grain(row: dict) -> tuple:
    return (
        row.get("client", ""),
        row.get("source", ""),
        row.get("segment", ""),
        row.get("programBucket", ""),
        row.get("projectYear", ""),
        row.get("startDate") or "",
        row.get("completionDeadline") or "",
        row.get("reviewType", ""),
        row.get("codingType", ""),  
    )


def _rule_signature(row: dict) -> tuple:
    qa = _qa_type(row.get("qaTypeRaw"))
    rate = row.get("percentQaRate")
    if isinstance(rate, float):
        rate = round(rate, 12)
    return (qa, rate, bool(row.get("percentQaRateValid")),
            _npi_flag(row.get("npiFlagRaw")))


def _row_fingerprint(row: dict) -> tuple:
    """Exact duplicate detector; raw client remains part of row identity."""
    return (
        row.get("rawClient", ""), row.get("source", ""), row.get("segment", ""),
        row.get("programBucket", ""), row.get("projectYear", ""),
        row.get("reviewType", ""), row.get("startDate") or "",
        row.get("completionDeadline") or "", row.get("eligibleBaseVolume", 0.0),
        str(row.get("qaTypeRaw") or ""), repr(row.get("percentQaRateRaw")),
        str(row.get("npiFlagRaw") or ""),
    )


def _intended_streams(row: dict) -> set[str]:
    streams: set[str] = set()
    qa = _qa_type(row.get("qaTypeRaw"))
    if qa in {"N&U", "PercentQA"}:
        streams.add(qa)
    if _npi_flag(row.get("npiFlagRaw")) == "Y":
        streams.add("NPI")
    return streams


def _component_id(row: dict, stream: str) -> str:
    return (f"{row.get('client','')}|{row.get('source','')}|"
            f"{row.get('segment','')}|{row.get('programBucket','')}|"
            f"{row.get('projectYear','')}|{row.get('commitmentRowId','')}|{stream}")


def _warning(check: str, row: dict, detail: str, severity: str = "WARN") -> dict:
    return {
        "source_file": paths.COMMITMENTS_XLSX.name,
        "check": check,
        "key": (f"{row.get('client','')} · {row.get('source','')} · "
                f"{row.get('segment','')} · {_bucket_display(row.get('programBucket',''))} · "
                f"PY{row.get('projectYear','')} · row {row.get('commitmentRowId','')}"),
        "severity": severity,
        "detail": detail,
    }


def _base_component(row: dict, stream: str) -> dict:
    rid = row.get("commitmentRowId")
    # The ID is the Row_ID column value, not a sheet position, so the reference
    # names the row by Row_ID: QA_Type..NPI_Flag are columns M:O and
    # Volume_Commitment is column I of that row.
    row_ref = f"{paths.COMMITMENTS_XLSX.name}:Commitments Row_ID {rid} (QA_Type..NPI_Flag)"
    denominator_ref = f"{paths.COMMITMENTS_XLSX.name}:Commitments Row_ID {rid} (Volume_Commitment)"
    return {
        "componentId": _component_id(row, stream),
        "client": row.get("client", ""),
        "group": row.get("group", ""),
        "source": row.get("source", ""),
        "segment": row.get("segment", ""),
        "programBucket": row.get("programBucket", ""),
        "projectYear": row.get("projectYear", ""),
        "reviewType": row.get("reviewType", ""),
        "startDate": row.get("startDate"),
        "completionDeadline": row.get("completionDeadline"),
        "commitmentRowId": rid,
        "workType": stream,
        "stream": stream,
        "bucket": _bucket_display(row.get("programBucket", "")),
        "eligibleBaseVolume": max(0.0, row.get("eligibleBaseVolume", 0.0) or 0.0),
        "eligibleRemainingVolume": max(0.0, row.get("eligibleRemainingVolume", 0.0) or 0.0),
        "demandRate": None,
        "demandRateUnit": "downstream_charts_per_coding_chart",
        "calculatedDemand": None,
        "calculatedRemainingDemand": None,
        "actualCompleted": 0.0,
        "toComplete": None,
        "ratioObserved": None,
        "ruleSource": "",
        "eligibilityRuleSource": row_ref,
        "ruleMatchLevel": "",
        "denominatorSource": denominator_ref,
        "calculationMethod": "",
        "actualAttributionMethod": "PRO_RATA_WITHIN_CLIENT_STREAM_PROGRAM_YEAR",
        "isAggregated": False,
        "confidence": "cannot_evaluate",
        "feedMax": None,
        "inclusionReason": "",
        "exclusionReason": "",
        "dqStatus": "UNRESOLVED",
        "_analysisId": row.get("_analysisId"),
    }


def _resolve_empirical_component(component: dict, engine: dict, stream: str) -> dict:
    rr = ratio_for(
        engine, stream, component["client"], component["group"],
        component["programBucket"], component["projectYear"],
    )
    if rr is None or rr.get("confidence") == "cannot_evaluate":
        component.update({
            "ruleSource": ("feed-aligned empirical conversion ratio from "
                           f"{paths.DAILY_GAMMA_CSV.name} / {paths.DAILY_ONSHORE_CSV.name}"),
            "ruleMatchLevel": (rr or {}).get("matchLevel", "UNRESOLVED"),
            "ratioObserved": (rr or {}).get("ratio"),
            "feedMax": (rr or {}).get("feedMax"),
            "calculationMethod": "SOURCE_ELIGIBILITY_X_EMPIRICAL_CONVERSION",
            "exclusionReason": "NO_EVALUABLE_EMPIRICAL_CONVERSION_RULE",
            "dqStatus": "UNRESOLVED_CONVERSION_RULE",
        })
        return component
    rate = rr["ratio"]
    component.update({
        "demandRate": rate,
        "ratioObserved": rate,
        "ruleSource": ("feed-aligned empirical conversion ratio from "
                       f"{paths.DAILY_GAMMA_CSV.name} / {paths.DAILY_ONSHORE_CSV.name}"),
        "ruleMatchLevel": rr["matchLevel"],
        "calculatedDemand": component["eligibleBaseVolume"] * rate,
        "calculatedRemainingDemand": component["eligibleRemainingVolume"] * rate,
        "calculationMethod": "SOURCE_ELIGIBILITY_X_EMPIRICAL_CONVERSION",
        "confidence": rr["confidence"],
        "feedMax": rr.get("feedMax"),
        "inclusionReason": "EXACT_SOURCE_ROW_REQUIREMENT",
        "dqStatus": "OK",
    })
    return component


def summarize_demand_components(components: list[dict], engine: dict) -> dict | None:
    valid = [c for c in components if c.get("calculatedDemand") is not None]
    if not valid:
        return None
    per_stream = {s: 0.0 for s in STREAMS}
    per_stream_full = {s: 0.0 for s in STREAMS}
    per_stream_done = {s: 0.0 for s in STREAMS}
    denom = {s: 0.0 for s in STREAMS}
    confs: list[str] = []
    for c in valid:
        stream = c["workType"]
        per_stream[stream] += c.get("calculatedRemainingDemand") or 0.0
        per_stream_full[stream] += c.get("calculatedDemand") or 0.0
        per_stream_done[stream] += c.get("actualCompleted") or 0.0
        denom[stream] += c.get("eligibleBaseVolume") or 0.0
        confs.append(c.get("confidence") or "cannot_evaluate")
    full_total = sum(per_stream_full.values())
    done_total = sum(per_stream_done.values())
    verdicts = engine.get("verdicts") or {}
    return {
        "byStream": per_stream,
        "byStreamFull": per_stream_full,
        "byStreamDone": per_stream_done,
        "eligibleDenominatorByStream": denom,
        "effectiveRateByStream": {
            s: (per_stream_full[s] / denom[s] if denom[s] > 0 else None)
            for s in STREAMS
        },
        "totalFullSeason": full_total,
        "totalCompleted": done_total,
        "totalToComplete": sum(max(0.0, (c.get("calculatedDemand") or 0.0)
                                        - (c.get("actualCompleted") or 0.0))
                               for c in valid),
        "totalEmpirical": per_stream["N&U"] + per_stream["NPI"],
        "plannedQA": per_stream["PercentQA"],
        "total": sum(per_stream.values()),
        "confidence": worst_confidence(confs),
        "feedMax": engine.get("feedMax", {}).get("N&U"),
        "evaluatedClients": len({c["client"] for c in valid}),
        "componentCount": len(valid),
        "calculationGrain": ("Commitment_Row_ID × Client × Source × Segment × "
                             "Program_Bucket × Project_Year × season × Review_Type × work type"),
        "verdict": verdicts.get("portfolio"),
        "feedSnapshot": verdicts.get("snapshot"),
        "feedStalenessDays": verdicts.get("stalenessDays"),
        "grayThresholdDays": STALENESS_GRAY_DAYS,
    }


def _legacy_components(cards: list[dict], engine: dict) -> dict[tuple, dict]:
    legacy: dict[tuple, dict] = {}
    for card in cards or []:
        bucket, py = dominant_cell(card)
        if not bucket:
            continue
        scope = streams_in_scope(card)
        demand = demand_for_card(
            engine, card.get("standardizedClient", ""),
            card.get("group") or card.get("standardizedClient", ""),
            bucket, py, card.get("commitmentOnshore") or 0.0,
            card.get("seasonToDate") or 0.0,
        )
        for stream, d in demand.items():
            if stream not in scope:
                continue
            key = (card.get("standardizedClient", ""), stream)
            legacy[key] = {
                **d,
                "stream": stream,
                "componentId": (f"OLD|{card.get('standardizedClient','')}|{stream}|"
                                f"{bucket}|{py}"),
                "denominator": card.get("commitmentOnshore") or 0.0,
                "bucket": bucket,
                "projectYear": py,
            }
    return legacy


def _build_reconciliation(rule_rows: list[dict], components: list[dict],
                          cards: list[dict], engine: dict) -> tuple[list[dict], dict]:
    legacy = _legacy_components(cards, engine)
    new_by_row_stream = {(c.get("_analysisId"), c["workType"]): c for c in components}
    rows: list[dict] = []
    for source_row in rule_rows:
        client = source_row.get("client", "")
        new_streams = {s for (aid, s) in new_by_row_stream if aid == source_row["_analysisId"]}
        old_streams = {s for (cl, s) in legacy if cl == client}
        streams = sorted(new_streams | old_streams,
                         key=lambda s: STREAMS.index(s) if s in STREAMS else 99)
        if not streams:
            streams = [""]
        intended = _intended_streams(source_row)
        for stream in streams:
            old = legacy.get((client, stream)) if stream else None
            new = new_by_row_stream.get((source_row["_analysisId"], stream)) if stream else None
            old_demand = old.get("expectedFullSeason") if old else 0.0
            new_demand = new.get("calculatedDemand") if new else 0.0
            if new_demand is None:
                demand_change = None
            else:
                demand_change = new_demand - old_demand
            has_requirement = stream in intended if stream else False
            if old and not new and not has_requirement:
                exclusion = "SIBLING_SOURCE_VOLUME_INCLUDED_BY_OLD_CLIENT_SCOPE"
                inclusion = "EXCLUDED_AFTER_SOURCE_ISOLATION"
            elif new and not old:
                exclusion = "OLD_DOMINANT_CELL_DID_NOT_EMIT_THIS_RULE"
                inclusion = new.get("inclusionReason") or "SOURCE_COMPONENT_CREATED"
            elif new:
                exclusion = new.get("exclusionReason") or ""
                inclusion = new.get("inclusionReason") or "SOURCE_COMPONENT_CREATED"
            else:
                exclusion = "NO_DOWNSTREAM_REQUIREMENT"
                inclusion = "DIAGNOSTIC_ZERO_ROW"
            rows.append({
                "Client": client,
                "Source": source_row.get("source", ""),
                "Segment": source_row.get("segment", ""),
                "Program_Bucket": _bucket_display(source_row.get("programBucket", "")),
                "Project_Year": source_row.get("projectYear", ""),
                "Review_Type": source_row.get("reviewType", ""),
                "Start_Date": source_row.get("startDate") or "",
                "Completion_Deadline": source_row.get("completionDeadline") or "",
                "Commitment_Row_ID": source_row.get("commitmentRowId", ""),
                "Downstream_Work_Type": stream,
                "Eligible_Base_Volume": source_row.get("eligibleBaseVolume", 0.0) or 0.0,
                "Rule_Value": (new.get("demandRate") if new else ""),
                "Rule_Unit": (new.get("demandRateUnit") if new else ""),
                "Rule_Source": (new.get("ruleSource") if new else ""),
                "Rule_Match_Level": (new.get("ruleMatchLevel") if new else ""),
                "Old_Denominator": (old.get("denominator") if old else 0.0),
                "New_Denominator": (new.get("eligibleBaseVolume") if new else 0.0),
                "Old_Demand": old_demand,
                "New_Demand": new_demand,
                "Demand_Change": demand_change,
                "Inclusion_Reason": inclusion,
                "Exclusion_Reason": exclusion,
                "DQ_Status": (new.get("dqStatus") if new else
                              ("NO_DOWNSTREAM_REQUIREMENT" if not has_requirement else "UNRESOLVED")),
                "Old_Component_ID": (old.get("componentId") if old else ""),
                "New_Component_ID": (new.get("componentId") if new else ""),
                "Source_Row_Has_Requirement": "Y" if has_requirement else "N",
            })

    old_unique = {v["componentId"]: v for v in legacy.values()}
    new_valid = [c for c in components if c.get("calculatedDemand") is not None]
    old_by_stream = {s: sum(v.get("expectedFullSeason") or 0.0 for v in old_unique.values()
                            if v.get("stream") == s) for s in STREAMS}
    old_den_by_stream = {s: sum(v.get("denominator") or 0.0 for v in old_unique.values()
                                if v.get("stream") == s) for s in STREAMS}
    new_by_stream = {s: sum(c.get("calculatedDemand") or 0.0 for c in new_valid
                            if c.get("workType") == s) for s in STREAMS}
    new_den_by_stream = {s: sum(c.get("eligibleBaseVolume") or 0.0 for c in new_valid
                                if c.get("workType") == s) for s in STREAMS}
    old_client_total: dict[str, float] = defaultdict(float)
    for v in old_unique.values():
        old_client_total[v["componentId"].split("|")[1]] += v.get("expectedFullSeason") or 0.0
    new_client_total: dict[str, float] = defaultdict(float)
    for c in new_valid:
        new_client_total[c["client"]] += c.get("calculatedDemand") or 0.0
    all_clients = set(old_client_total) | set(new_client_total)
    affected_clients = {cl for cl in all_clients
                        if abs(old_client_total.get(cl, 0.0) - new_client_total.get(cl, 0.0)) > 1e-6}
    incorrectly_included = {
        (r["Client"], r["Commitment_Row_ID"], r["Downstream_Work_Type"])
        for r in rows if r["Exclusion_Reason"] == "SIBLING_SOURCE_VOLUME_INCLUDED_BY_OLD_CLIENT_SCOPE"
    }
    incorrectly_excluded = {
        (r["Client"], r["Commitment_Row_ID"], r["Downstream_Work_Type"])
        for r in rows if r["Exclusion_Reason"] == "OLD_DOMINANT_CELL_DID_NOT_EMIT_THIS_RULE"
    }
    changed_source_rows = {
        (r["Client"], r["Commitment_Row_ID"])
        for r in rows
        if ((r["New_Demand"] is None)
            or abs((r["New_Demand"] or 0.0) - (r["Old_Demand"] or 0.0)) > 1e-6)
    }
    unresolved = sum(1 for c in components if c.get("calculatedDemand") is None)
    summary = {
        "componentsBefore": len(old_unique),
        "componentsAfter": len(new_valid),
        "qaDenominatorBefore": old_den_by_stream["PercentQA"],
        "qaDenominatorAfter": new_den_by_stream["PercentQA"],
        "qaDemandBefore": old_by_stream["PercentQA"],
        "qaDemandAfter": new_by_stream["PercentQA"],
        "nuDenominatorBefore": old_den_by_stream["N&U"],
        "nuDenominatorAfter": new_den_by_stream["N&U"],
        "nuDemandBefore": old_by_stream["N&U"],
        "nuDemandAfter": new_by_stream["N&U"],
        "npiDenominatorBefore": old_den_by_stream["NPI"],
        "npiDenominatorAfter": new_den_by_stream["NPI"],
        "npiDemandBefore": old_by_stream["NPI"],
        "npiDemandAfter": new_by_stream["NPI"],
        "totalDemandBefore": sum(old_by_stream.values()),
        "totalDemandAfter": sum(new_by_stream.values()),
        "sourcesIncorrectlyIncluded": len(incorrectly_included),
        "sourcesIncorrectlyExcluded": len(incorrectly_excluded),
        "clientsAffected": len(affected_clients),
        "affectedClients": sorted(affected_clients),
        "sourceRowsAffected": len(changed_source_rows),
        "unresolvedRules": unresolved,
    }
    return rows, summary


def build_downstream_analysis(cards: list[dict], engine: dict) -> dict:
    """Build exact source/work-type demand components plus DQ/reconciliation.

    Processing order is locked: source-row normalization -> exact eligibility ->
    row-specific denominator -> work-type calculation -> actual attribution ->
    aggregation.  No requirement is inherited from a sibling source row.
    """
    rule_rows = _collect_rule_rows(cards)
    warnings: list[dict] = []
    diagnostics: list[dict] = []
    invalid_state: dict[str, str] = {}

    by_grain: dict[tuple, list[dict]] = defaultdict(list)
    for row in rule_rows:
        by_grain[_rule_grain(row)].append(row)
    for grain_rows in by_grain.values():
        signatures = {_rule_signature(r) for r in grain_rows}
        if len(signatures) > 1:
            for row in grain_rows:
                invalid_state[row["_analysisId"]] = "CONFLICTING_RULES"
            warnings.append(_warning(
                "downstream_conflicting_rules", grain_rows[0],
                "multiple QA/NPI rule signatures exist at the same exact source/season grain; "
                "all affected demand components are excluded as unresolved", "ERROR"))
            continue
        seen: dict[tuple, dict] = {}
        for row in grain_rows:
            fp = _row_fingerprint(row)
            if fp in seen:
                invalid_state[row["_analysisId"]] = "DUPLICATE_RULE_ROW"
                warnings.append(_warning(
                    "downstream_duplicate_rule_row", row,
                    f"exact duplicate of commitment row {seen[fp].get('commitmentRowId')}; "
                    "excluded from downstream demand to prevent denominator duplication", "ERROR"))
            else:
                seen[fp] = row

    components: list[dict] = []
    for row in rule_rows:
        qa = _qa_type(row.get("qaTypeRaw"))
        npi = _npi_flag(row.get("npiFlagRaw"))
        state = invalid_state.get(row["_analysisId"])
        intended = _intended_streams(row)

        if state == "DUPLICATE_RULE_ROW":
            diagnostics.append({**row, "dqStatus": state,
                                "exclusionReason": "DUPLICATE_DENOMINATOR_EXCLUDED"})
            continue
        if not row.get("source"):
            state = state or "MISSING_SOURCE"
            warnings.append(_warning(
                "downstream_missing_source", row,
                "a downstream rule cannot be matched without Source; component excluded", "ERROR"))
        if qa.startswith("UNSUPPORTED:"):
            state = state or "UNSUPPORTED_QA_TYPE"
            warnings.append(_warning(
                "downstream_unsupported_qa_type", row,
                f"QA_Type={row.get('qaTypeRaw')!r} is outside the authoritative taxonomy "
                "{None, N&U, PercentQA}; component excluded", "ERROR"))
        if npi.startswith("UNSUPPORTED:"):
            state = state or "UNSUPPORTED_NPI_FLAG"
            warnings.append(_warning(
                "downstream_unsupported_npi_flag", row,
                f"NPI_Flag={row.get('npiFlagRaw')!r} is unsupported; component excluded", "ERROR"))
        if qa == "":
            warnings.append(_warning(
                "downstream_missing_qa_requirement", row,
                "blank QA_Type is unresolved and does not inherit a sibling-source requirement"))
        if npi == "":
            warnings.append(_warning(
                "downstream_missing_npi_requirement", row,
                "blank NPI_Flag is unresolved and does not inherit a sibling-source setting"))
        if (row.get("eligibleBaseVolume") or 0.0) <= 0 and intended:
            state = state or "NON_POSITIVE_ELIGIBLE_VOLUME"
            warnings.append(_warning(
                "downstream_non_positive_volume", row,
                "downstream requirement is present without positive eligible base volume"))

        if state and intended:
            for stream in sorted(intended, key=lambda s: STREAMS.index(s)):
                c = _base_component(row, stream)
                c.update({
                    "calculationMethod": "EXCLUDED_UNRESOLVED_SOURCE_RULE",
                    "exclusionReason": state,
                    "dqStatus": state,
                })
                components.append(c)
            diagnostics.append({**row, "dqStatus": state, "exclusionReason": state})
            continue

        if qa == "PercentQA":
            c = _base_component(row, "PercentQA")
            rate = row.get("percentQaRate")
            valid_rate = bool(row.get("percentQaRateValid"))
            if (not valid_rate and isinstance(rate, (int, float))
                    and not isinstance(rate, bool) and 0 <= rate <= 1):
                valid_rate = True  # synthetic/direct callers; loader is authoritative in production
            if not valid_rate or rate is None:
                c.update({
                    "ruleSource": c["eligibilityRuleSource"],
                    "ruleMatchLevel": "EXACT_SOURCE_ROW",
                    "calculationMethod": "SOURCE_VOLUME_X_COMMITMENT_PERCENTQA_RATE",
                    "exclusionReason": row.get("percentQaRateError") or "MISSING_OR_INVALID_PERCENTQA_RATE",
                    "dqStatus": "UNRESOLVED_PERCENTQA_RATE",
                })
                warnings.append(_warning(
                    "downstream_percentqa_rate_unresolved", row,
                    f"PercentQA requirement has no valid exact-row rate: "
                    f"{row.get('percentQaRateError') or 'missing rate'}; no fallback applied", "ERROR"))
            else:
                rr = ratio_for(engine, "PercentQA", row["client"], row["group"],
                               row["programBucket"], row["projectYear"])
                c.update({
                    "demandRate": rate,
                    "calculatedDemand": c["eligibleBaseVolume"] * rate,
                    "calculatedRemainingDemand": c["eligibleRemainingVolume"] * rate,
                    "ratioObserved": (rr or {}).get("ratio"),
                    "ruleSource": c["eligibilityRuleSource"],
                    "ruleMatchLevel": "EXACT_SOURCE_ROW",
                    "calculationMethod": "SOURCE_VOLUME_X_COMMITMENT_PERCENTQA_RATE",
                    "confidence": "High",
                    "feedMax": (rr or {}).get("feedMax"),
                    "inclusionReason": ("EXPLICIT_ZERO_SOURCE_RATE" if rate == 0
                                        else "EXACT_SOURCE_ROW_REQUIREMENT"),
                    "dqStatus": ("EXPLICIT_ZERO" if rate == 0 else "OK"),
                })
            components.append(c)
        elif qa == "N&U":
            components.append(_resolve_empirical_component(
                _base_component(row, "N&U"), engine, "N&U"))

        if npi == "Y":
            components.append(_resolve_empirical_component(
                _base_component(row, "NPI"), engine, "NPI"))

        if not intended:
            diagnostics.append({
                **row,
                "dqStatus": ("NO_DOWNSTREAM_REQUIREMENT" if qa == "None" and npi == "N"
                             else "UNRESOLVED_REQUIREMENT"),
                "exclusionReason": ("NO_DOWNSTREAM_REQUIREMENT" if qa == "None" and npi == "N"
                                    else "MISSING_OR_UNRESOLVED_REQUIREMENT"),
            })

    # Allocate downstream actuals once per client × stream × program × year.
    # The downstream feed has no coding Source/Segment, so source attribution is
    # explicitly pro-rata by calculated demand; totals conserve the feed pool.
    component_groups: dict[tuple, list[dict]] = defaultdict(list)
    for c in components:
        if c.get("calculatedDemand") is not None:
            component_groups[(c["client"], c["workType"], c["programBucket"],
                              c["projectYear"])].append(c)
    for (client, stream, bucket, py), group_components in component_groups.items():
        actual_pool = engine.get("numClient", {}).get((stream, client, bucket, py), 0.0)
        weight = sum(max(0.0, c.get("calculatedDemand") or 0.0) for c in group_components)
        if weight > 0:
            for c in group_components:
                c["actualCompleted"] = actual_pool * max(0.0, c.get("calculatedDemand") or 0.0) / weight
        for c in group_components:
            c["toComplete"] = max(0.0, (c.get("calculatedDemand") or 0.0)
                                  - (c.get("actualCompleted") or 0.0))

    # Design-lock: one commitment row may feed a work type at most once. Reuse
    # across different work types (e.g. QA + NPI) is explicitly valid/additive.
    seen_component_keys: set[tuple] = set()
    for c in components:
        key = (c.get("_analysisId"), c.get("workType"))
        if key in seen_component_keys:
            c.update({"calculatedDemand": None, "calculatedRemainingDemand": None,
                      "toComplete": None, "dqStatus": "DUPLICATED_DENOMINATOR",
                      "exclusionReason": "SAME_SOURCE_ROW_ASSIGNED_TWICE_WITHIN_WORK_TYPE"})
            warnings.append({
                "source_file": paths.COMMITMENTS_XLSX.name,
                "check": "downstream_duplicated_denominator",
                "key": c.get("componentId", ""),
                "severity": "ERROR",
                "detail": "one source row was assigned more than once to the same downstream work type",
            })
        seen_component_keys.add(key)

    verdicts = (engine.get("verdicts") or {}).get("byClientStream") or {}
    for c in components:
        qv = verdicts.get((c.get("client"), c.get("workType")))
        c["verdict"] = qv["verdict"] if qv else "Cannot Evaluate"
        c["verdictReason"] = (qv["reason"] if qv else
                              "no downstream backlog feed for this stream")
        # Backward-compatible semantic aliases used by the Pulse renderer.
        c["codingVolumeSeason"] = c.get("eligibleBaseVolume", 0.0)
        c["ratioBasis"] = c.get("demandRate")
        c["ratioPlanned"] = (c.get("demandRate") if c.get("workType") == "PercentQA"
                             else None)
        c["seasonExpected"] = c.get("calculatedDemand")
        c["pctComplete"] = ((c.get("actualCompleted") or 0.0) / c["calculatedDemand"]
                            if (c.get("calculatedDemand") or 0.0) > 0 else None)

    components.sort(key=lambda c: (
        c.get("client", ""), c.get("source", ""), c.get("segment", ""),
        c.get("programBucket", ""), c.get("projectYear", ""),
        str(c.get("commitmentRowId", "")), STREAMS.index(c["workType"]),
    ))
    reconciliation, reconciliation_summary = _build_reconciliation(
        rule_rows, components, cards, engine)
    portfolio = summarize_demand_components(components, engine)
    return {
        "components": components,
        "diagnostics": diagnostics,
        "dqWarnings": warnings,
        "reconciliation": reconciliation,
        "reconciliationSummary": reconciliation_summary,
        "portfolio": portfolio,
    }


def _component_csv_row(c: dict) -> dict:
    return {
        "Client": c.get("client", ""), "Group": c.get("group", ""),
        "Source": c.get("source", ""), "Segment": c.get("segment", ""),
        "Program_Bucket": _bucket_display(c.get("programBucket", "")),
        "Project_Year": c.get("projectYear", ""), "Review_Type": c.get("reviewType", ""),
        "Start_Date": c.get("startDate") or "", "Completion_Deadline": c.get("completionDeadline") or "",
        "Commitment_Row_ID": c.get("commitmentRowId", ""),
        "Downstream_Work_Type": c.get("workType", ""),
        "Eligible_Base_Volume": c.get("eligibleBaseVolume", ""),
        "Eligible_Remaining_Volume": c.get("eligibleRemainingVolume", ""),
        "Demand_Rate": c.get("demandRate") if c.get("demandRate") is not None else "",
        "Demand_Rate_Unit": c.get("demandRateUnit", ""),
        "Calculated_Demand": c.get("calculatedDemand") if c.get("calculatedDemand") is not None else "",
        "Calculated_Remaining_Demand": (c.get("calculatedRemainingDemand")
                                        if c.get("calculatedRemainingDemand") is not None else ""),
        "Actual_Completed_Attributed": c.get("actualCompleted", ""),
        "To_Complete": c.get("toComplete") if c.get("toComplete") is not None else "",
        "Observed_Rate": c.get("ratioObserved") if c.get("ratioObserved") is not None else "",
        "Rule_Source": c.get("ruleSource", ""),
        "Eligibility_Rule_Source": c.get("eligibilityRuleSource", ""),
        "Rule_Match_Level": c.get("ruleMatchLevel", ""),
        "Denominator_Source": c.get("denominatorSource", ""),
        "Calculation_Method": c.get("calculationMethod", ""),
        "Actual_Attribution_Method": c.get("actualAttributionMethod", ""),
        "Is_Aggregated": c.get("isAggregated", False), "Confidence": c.get("confidence", ""),
        "Feed_Max_Date": c.get("feedMax") or "", "Inclusion_Reason": c.get("inclusionReason", ""),
        "Exclusion_Reason": c.get("exclusionReason", ""), "DQ_Status": c.get("dqStatus", ""),
        "Component_ID": c.get("componentId", ""),
    }


def write_demand_components_csv(path: str | Path, components: list[dict]) -> int:
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COMPONENT_CSV_FIELDS)
        writer.writeheader()
        for component in components:
            writer.writerow(_component_csv_row(component))
    return len(components)


def write_reconciliation_csv(path: str | Path, rows: list[dict]) -> int:
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=RECONCILIATION_CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            # CAP-WP0R-R2 finding 3: canonical numeric boundary.
            writer.writerow(canonical_numeric.canonicalize_row(
                Path(path).name,
                {k: row.get(k, "") for k in RECONCILIATION_CSV_FIELDS}))
    return len(rows)


def write_reconciliation_summary_csv(path: str | Path, summary: dict) -> int:
    key_measures = [
        ("Downstream demand components", "componentsBefore", "componentsAfter"),
        ("QA denominator", "qaDenominatorBefore", "qaDenominatorAfter"),
        ("QA demand", "qaDemandBefore", "qaDemandAfter"),
        ("N&U denominator", "nuDenominatorBefore", "nuDenominatorAfter"),
        ("N&U demand", "nuDemandBefore", "nuDemandAfter"),
        ("NPI denominator", "npiDenominatorBefore", "npiDenominatorAfter"),
        ("NPI demand", "npiDemandBefore", "npiDemandAfter"),
        ("Total downstream demand", "totalDemandBefore", "totalDemandAfter"),
    ]
    measures = [
        (label, summary.get(before_key, 0), summary.get(after_key, 0))
        for label, before_key, after_key in key_measures
    ]
    measures.extend([
        ("Sources incorrectly included", summary.get("sourcesIncorrectlyIncluded", 0), 0),
        ("Sources incorrectly excluded", summary.get("sourcesIncorrectlyExcluded", 0), 0),
        ("Source rows affected", summary.get("sourceRowsAffected", 0), 0),
        ("Clients affected", summary.get("clientsAffected", 0), 0),
    ])
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["Measure", "Before", "After", "Change"])
        writer.writeheader()
        # CAP-WP0R-R2 finding 3: canonical numeric boundary.
        _name = Path(path).name
        for label, before, after in measures:
            writer.writerow(canonical_numeric.canonicalize_row(_name, {
                "Measure": label, "Before": before, "After": after,
                "Change": after - before}))
        writer.writerow(canonical_numeric.canonicalize_row(_name, {
            "Measure": "Unresolved rules", "Before": "not surfaced",
            "After": summary.get("unresolvedRules", 0), "Change": ""}))
    return len(measures) + 1


def worst_confidence(tiers: list[str]) -> str:
    """Worst-of confidence across a set of cells (conservative roll-up)."""
    real = [t for t in tiers if t and t != "cannot_evaluate"]
    if not real:
        return "cannot_evaluate" if tiers else "n/a"
    return min(real, key=lambda t: _TIER_RANK.get(t, 0))


# ============================================================================
# PHASE B — E2E Cascade Health Verdict (downstream queue-aging methodology)
# ============================================================================
# A verdict answers "is the downstream cascade keeping up?" using the OPEN
# downstream QA queue's AGING (Avg_DaysOld + share aged >20d) — a measurement
# that is (a) NOT circular (independent of the conversion ratio) and (b) moves
# with OPERATIONS (queue clears -> ages drop -> greens; queue backs up -> reds),
# not with a mere data refresh. It degrades to Cannot Evaluate whenever the
# inventory feed is stale beyond the gray threshold, the queue is too thin, or
# there is no downstream backlog feed (e.g. NPI). Confidence is capped at Medium
# because a single snapshot shows the LEVEL of aging, not its TREND (a second
# retained snapshot lifts the ceiling to High — Phase B+ data work).
# Governance: thresholds below are proposed defaults for VH to lock.

VERDICT_AGE_ONTRACK_DAYS = 14    # weighted avg open-item age at/under this -> aging OK
VERDICT_AGE_ATRISK_DAYS = 30     # above this (with corroboration) -> aging bad
VERDICT_AGE_SEVERE_DAYS = 60     # single-signal escalation: this alone -> At Risk
VERDICT_OVER20_ONTRACK = 0.25    # share of queue aged > 20 days
VERDICT_OVER20_ATRISK = 0.40
VERDICT_OVER20_SEVERE = 0.60     # single-signal escalation: this alone -> At Risk
VERDICT_MIN_OPEN = 50            # below this open count -> queue too thin to verdict
VERDICT_MAX_UNEVALUABLE_SHARE = 0.20  # rollup: >this share of open queue unevaluable -> Cannot Evaluate

# Inventory WorkItemType -> cascade stream. The O-G cascade is the THREE
# commitment-derived downstream streams (N&U / PercentQA / NPI). The inventory
# loader emits qa_production.IN_SCOPE_INVENTORY_TYPES = {NUQA, LANUQA, 2QA,
# PercentQA}. 2QA is a SEPARATE QA layer (no commitment-derived demand) and is
# therefore explicitly OUT of the cascade verdict — listed below so the map can
# never silently drift from the loader. NPI has no inventory feed at all, so its
# verdict is always Cannot Evaluate.
# Inventory work-item -> stream, DERIVED from the same Gamma work-function sets so
# the demand side and the queue-health side share one source of truth and can never
# drift (previously 2QA counted toward N&U demand but was excluded from the verdict).
# NPI has no backlog inventory feed, so it is intentionally absent here (its verdict
# is always Cannot Evaluate). Work-items not in these sets (e.g. SANUQA, LANUQA) are
# dropped from cascade health, mirroring their absence from the demand sets.
INV_WORKITEM_TO_STREAM = {
    **{w: "N&U" for w in NU_WORK_FUNCTIONS},
    **{w: "PercentQA" for w in PERCENTQA_WORK_FUNCTIONS},
}
VERDICT_RANK = {"At Risk": 0, "Tight": 1, "On Track": 2, "Cannot Evaluate": 3}


def _verdict_band(avg_age: float, pct_over20: float) -> str:
    """Aging band. At Risk on EITHER a severe single signal (a 100-day-old queue
    is behind even if the >20d share looks low — the two pooled signals are
    correlated, so a severe single signal must not dilute to Tight) OR both
    signals corroborating at the moderate threshold. On Track requires both calm."""
    if avg_age > VERDICT_AGE_SEVERE_DAYS or pct_over20 > VERDICT_OVER20_SEVERE:
        return "At Risk"
    if avg_age > VERDICT_AGE_ATRISK_DAYS and pct_over20 > VERDICT_OVER20_ATRISK:
        return "At Risk"
    if avg_age <= VERDICT_AGE_ONTRACK_DAYS and pct_over20 <= VERDICT_OVER20_ONTRACK:
        return "On Track"
    return "Tight"


def _verdict_for_cell(open_items: float, age_sum: float, over20: float,
                      snapshot: str | None, run_date: str) -> dict:
    """Score one aggregated queue cell into a verdict + confidence + reasoning."""
    stale = _days_between(run_date, snapshot) if snapshot else 9999
    # Hard Cannot Evaluate gates (Trust First — never invent a verdict).
    if snapshot is None:
        return {"verdict": "Cannot Evaluate", "confidence": "cannot_evaluate",
                "reason": "no downstream inventory snapshot", "openItems": open_items,
                "avgAge": None, "pctOver20": None, "snapshot": None, "stalenessDays": stale}
    if snapshot > run_date:
        # _days_between floors at 0, so a future-dated snapshot would otherwise
        # read as maximally fresh and manufacture a high-confidence verdict.
        return {"verdict": "Cannot Evaluate", "confidence": "cannot_evaluate",
                "reason": f"snapshot {snapshot} is dated after run date {run_date} (clock/feed error)",
                "openItems": open_items, "avgAge": None, "pctOver20": None,
                "snapshot": snapshot, "stalenessDays": 0}
    if stale > STALENESS_GRAY_DAYS:
        return {"verdict": "Cannot Evaluate", "confidence": "cannot_evaluate",
                "reason": f"inventory feed {stale}d stale (> {STALENESS_GRAY_DAYS}d gray threshold)",
                "openItems": open_items, "avgAge": None, "pctOver20": None,
                "snapshot": snapshot, "stalenessDays": stale}
    if open_items < VERDICT_MIN_OPEN:
        return {"verdict": "Cannot Evaluate", "confidence": "cannot_evaluate",
                "reason": f"queue too thin ({open_items:,.0f} open < {VERDICT_MIN_OPEN} floor)",
                "openItems": open_items, "avgAge": None, "pctOver20": None,
                "snapshot": snapshot, "stalenessDays": stale}
    avg_age = age_sum / open_items if open_items else 0.0
    pct_over20 = over20 / open_items if open_items else 0.0
    band = _verdict_band(avg_age, pct_over20)
    # Confidence: single snapshot -> LEVEL only, no TREND -> capped at Medium.
    conf = "Medium" if stale <= FRESHNESS_MED_DAYS else "Low"
    reason = (f"open queue {open_items:,.0f} (pooled) · avg age {avg_age:.0f}d · "
              f"{pct_over20*100:.0f}% aged >20d · snapshot {snapshot} ({stale}d old) · "
              f"level-only (single snapshot — trend not yet retained)")
    return {"verdict": band, "confidence": conf, "reason": reason,
            "openItems": open_items, "avgAge": avg_age, "pctOver20": pct_over20,
            "snapshot": snapshot, "stalenessDays": stale}


def _agg_queue(inv_rows: list[dict], key_fn) -> dict:
    agg: dict = defaultdict(lambda: {"open": 0.0, "age_sum": 0.0, "over20": 0.0})
    for r in inv_rows:
        wit = (r.get("WorkItemType") or r.get("Work_Function") or "").strip()
        stream = INV_WORKITEM_TO_STREAM.get(wit)
        if not stream:
            continue
        k = key_fn(r, stream)
        if k is None:
            continue
        op = float(r.get("Total_Open") or r.get("Total_Open_WorkItems") or 0)
        agg[k]["open"] += op
        agg[k]["age_sum"] += float(r.get("Avg_DaysOld") or 0) * op
        agg[k]["over20"] += float(r.get("Total_Over_20d") or 0)
    return agg


def _rollup_streams(per_stream: dict) -> dict:
    """Worst-of across a grain's stream verdicts. Cannot Evaluate is neutral
    (never raises to red/green) — BUT a grain whose unevaluable streams exceed
    VERDICT_MAX_UNEVALUABLE_SHARE of the open queue degrades to Cannot Evaluate
    (the locked coverage rule), so a healthy evaluable stream can't mask an
    unevaluable At-Risk one. A grain with no evaluable stream -> Cannot Evaluate."""
    evaluable = {s: v for s, v in per_stream.items() if v["confidence"] != "cannot_evaluate"}
    if not evaluable:
        return {"verdict": "Cannot Evaluate", "confidence": "cannot_evaluate",
                "worstStream": None,
                "reason": "; ".join(f"{s}: {v['reason']}" for s, v in per_stream.items()) or "no downstream feed"}
    total_open = sum((v.get("openItems") or 0) for v in per_stream.values())
    ce_open = sum((v.get("openItems") or 0) for s, v in per_stream.items()
                  if v["confidence"] == "cannot_evaluate")
    if total_open > 0 and (ce_open / total_open) > VERDICT_MAX_UNEVALUABLE_SHARE:
        return {"verdict": "Cannot Evaluate", "confidence": "cannot_evaluate", "worstStream": None,
                "reason": (f"partial coverage — {ce_open/total_open*100:.0f}% of the open queue is "
                           f"unevaluable (> {VERDICT_MAX_UNEVALUABLE_SHARE*100:.0f}% threshold); "
                           f"cannot rule out an unseen At-Risk stream")}
    worst_s = min(evaluable, key=lambda s: VERDICT_RANK[evaluable[s]["verdict"]])
    worst = evaluable[worst_s]
    conf = worst_confidence([v["confidence"] for v in evaluable.values()])
    return {"verdict": worst["verdict"], "confidence": conf, "worstStream": worst_s,
            "reason": f"worst-of streams → {worst_s}: {worst['reason']}"}


def compute_queue_verdicts(inv_rows: list[dict] | None, snapshot: str | None,
                           run_date: str) -> dict:
    """Build E2E cascade-health verdicts from the open downstream QA queue's
    aging. Keys carry mapped StandardizedClient + Group (inventory rows are
    mapping-enriched upstream). Returns per-(client,stream), per-(group,stream),
    per-client/-group rollups, and a portfolio verdict. Pure compute, read-only;
    no assignment, no ownership (D-19)."""
    inv_rows = inv_rows or []
    out: dict = {"snapshot": snapshot, "runDate": run_date,
                 "stalenessDays": (_days_between(run_date, snapshot) if snapshot else None)}

    def _cell(agg):
        return {k: _verdict_for_cell(v["open"], v["age_sum"], v["over20"], snapshot, run_date)
                for k, v in agg.items()}

    # per (std, stream) and (group, stream), pooled across buckets
    cs = _cell(_agg_queue(inv_rows, lambda r, s: ((r.get("StandardizedClient") or r.get("Client") or ""), s)))
    gs = _cell(_agg_queue(inv_rows, lambda r, s: ((r.get("Group") or r.get("StandardizedClient") or r.get("Client") or ""), s)))
    out["byClientStream"] = cs
    out["byGroupStream"] = gs

    # client / group rollups (worst-of streams)
    by_client_streams: dict = defaultdict(dict)
    for (std, s), v in cs.items():
        by_client_streams[std][s] = v
    out["byClient"] = {std: {**_rollup_streams(streams), "streams": streams}
                       for std, streams in by_client_streams.items()}
    by_group_streams: dict = defaultdict(dict)
    for (grp, s), v in gs.items():
        by_group_streams[grp][s] = v
    out["byGroup"] = {grp: {**_rollup_streams(streams), "streams": streams}
                      for grp, streams in by_group_streams.items()}

    # portfolio: per-stream pooled + overall worst-of + band shares (by open volume)
    ps = _cell(_agg_queue(inv_rows, lambda r, s: s))
    out["portfolioStreams"] = ps
    band_open: dict = defaultdict(float)
    for v in cs.values():
        band_open[v["verdict"]] += v.get("openItems") or 0
    total_open = sum(band_open.values()) or 1
    out["portfolio"] = {
        **_rollup_streams(ps),
        "streams": ps,
        "bandShareByOpenQueue": {b: band_open[b] / total_open for b in band_open},
        "evaluableShare": sum(o for b, o in band_open.items() if b != "Cannot Evaluate") / total_open,
    }
    return out


def write_ratio_csv(path: str | Path, rows: list[dict]) -> int:
    fields = ["stream", "program_bucket", "project_year", "match_level",
              "numerator", "denominator_feed_aligned", "ratio_observed",
              "ratio_planned", "drift", "feed_max_date", "staleness_days",
              "confidence", "methodology", "notes"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return len(rows)
