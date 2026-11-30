"""CPH goal FALLBACK REPORT — analysis artifact.

Lists every actuals grain in the current data month that resolves its CPH goal
via FALLBACK (match level L1-L5) instead of a direct L0 match, with the borrowed
goal, the goal values it was averaged from, the exact goal row that would make
it direct, and a severity flag. Written to fallback_report_<month>.csv.

Run standalone:   python Code/fallback_report.py
Auto-refreshed:   orchestrator.main() calls generate() after a successful build.
"""
from __future__ import annotations

import csv
import shutil
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

import paths
import Onshore_Monthly_Tracker as tracker
import client_mapping
import cph_goals
import coding_type

_LEVEL_MEANING = {
    1: "drops Coding_Type",
    2: "drops Coding_Type + Review_Case",
    3: "drops Client",
    4: "drops Client + Coding_Type",
    5: "drops Client + Coding_Type + Review_Case",
}


def _load_goals():
    """Read the goals workbook, tolerating an Excel exclusive lock via a copy."""
    try:
        return cph_goals.load_goals(paths.CPH_GOALS_XLSX)
    except PermissionError:
        tmp = Path(tempfile.gettempdir()) / "_cph_goals_fallback_copy.xlsx"
        shutil.copy(paths.CPH_GOALS_XLSX, tmp)
        return cph_goals.load_goals(tmp)


def _bucket_vals(goals, std, src, seg, rc, ct, level):
    """Goal values that were averaged to produce the borrowed goal at `level`."""
    fields = cph_goals._KEY_FIELDS_BY_LEVEL[level]
    want = {"Client": std, "Source": src, "Segment": seg,
            "Review_Case": rc, "Coding_Type": ct}
    out = []
    for g in goals:
        ok = True
        for f in fields:
            gv = (g.get("StandardizedClient") or g.get("Client", "")) if f == "Client" else g.get(f, "")
            if (gv or "") != (want[f] or ""):
                ok = False
                break
        if ok:
            out.append(round(g["CPH_Goal_2026"], 3))
    return out


def _severity(level, vals):
    if vals and abs(max(vals) - min(vals)) < 1e-9:
        return "HARMLESS (borrowed value is uniform across the bucket)"
    if level == 1:
        return "OK (same client + review case, different coding type)"
    if level == 2:
        return "POOR (blends the client's other review cases together)"
    return "ROUGH (no client goal; all-client average)"


def generate(current_month: str | None = None) -> Path:
    """Build the fallback report for `current_month` (default: latest data
    month) and write fallback_report_<month>.csv. Returns the output path."""
    actuals = tracker.load_data(paths.DAILY_ONSHORE_CSV)
    for r in actuals:
        c = coding_type.normalize_coding_type(r.get("Coding_Type"))
        if c and c != r.get("Coding_Type"):
            r["Coding_Type"] = c
    mapping = client_mapping.load_mapping(paths.CLIENT_MAPPING_CSV)
    actuals = client_mapping.apply_mapping(
        actuals, mapping, raw_col="Client",
        source_file=paths.DAILY_ONSHORE_CSV.name, unmapped_tracker={})

    goals_raw = _load_goals()
    goals = client_mapping.apply_mapping(
        [dict(g) for g in goals_raw], mapping, raw_col="Client",
        source_file="goals", unmapped_tracker={})
    resolver = cph_goals.build_resolver(
        goals_raw, cph_goals.compute_portfolio_actual_cph(actuals), mapping=mapping)

    if current_month is None:
        months = [mk for mk in (tracker.get_month_key(r["StatusDate"]) for r in actuals) if mk]
        current_month = max(months)
    rows = [r for r in actuals
            if tracker.get_month_key(r["StatusDate"]) == current_month and r["Minutes"] > 0]

    seg_tot: dict = defaultdict(float)
    seg_split: dict = defaultdict(lambda: {"direct": 0.0, "fallback": 0.0, "unresolved": 0.0})
    grains: dict = defaultdict(lambda: {"min": 0.0, "charts": 0.0})
    for r in rows:
        seg = r.get("Segment", "")
        seg_tot[seg] += r["Minutes"]
        goal, base, level = resolver.lookup(
            r.get("Client", ""), r.get("Source", ""), r.get("Segment", ""),
            r.get("Review_Case", ""), r.get("Coding_Type", ""))
        if level is None:
            seg_split[seg]["unresolved"] += r["Minutes"]
            continue
        if level == 0:
            seg_split[seg]["direct"] += r["Minutes"]
            continue
        seg_split[seg]["fallback"] += r["Minutes"]
        key = (seg, r.get("Client", ""), r.get("StandardizedClient", ""), r.get("Source", ""),
               r.get("Review_Case", ""), r.get("Coding_Type", ""), level, round(goal, 3))
        grains[key]["min"] += r["Minutes"]
        grains[key]["charts"] += r["Chart_Count"]

    out_path = paths.ROOT / f"fallback_report_{current_month}.csv"
    fields = ["Segment", "Raw_Client", "Std_Client", "Source", "Review_Case", "Coding_Type",
              "Charts", "Minutes", "Pct_of_Segment_Min", "Match_Level", "Level_Meaning",
              "Borrowed_Goal", "Borrowed_Averaged_From", "Averaged_On_Fields",
              "Missing_Goal_Row_To_Add", "Severity"]
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for k in sorted(grains, key=lambda k: -grains[k]["min"]):
            seg, raw, std, src, rc, ct, level, goal = k
            v = grains[k]
            vals = _bucket_vals(goals, std, src, seg, rc, ct, level)
            w.writerow({
                "Segment": seg, "Raw_Client": raw, "Std_Client": std, "Source": src,
                "Review_Case": rc, "Coding_Type": ct,
                "Charts": round(v["charts"]), "Minutes": round(v["min"]),
                "Pct_of_Segment_Min": round(v["min"] / seg_tot[seg] * 100, 2) if seg_tot[seg] else 0,
                "Match_Level": f"L{level}", "Level_Meaning": _LEVEL_MEANING.get(level, ""),
                "Borrowed_Goal": goal,
                "Borrowed_Averaged_From": ", ".join(str(x) for x in vals),
                "Averaged_On_Fields": " + ".join(cph_goals._KEY_FIELDS_BY_LEVEL[level]),
                "Missing_Goal_Row_To_Add": f"{raw} | {src} | {seg} | {rc} | {ct}",
                "Severity": _severity(level, vals)})

    grand = sum(seg_tot.values())
    print(f"[fallback_report] month={current_month} - {len(grains)} fallback grain(s) -> {out_path.name}")
    if grand:
        tfb = sum(s["fallback"] for s in seg_split.values())
        for seg in sorted(seg_tot, key=lambda s: -seg_tot[s]):
            t = seg_tot[seg]
            s = seg_split[seg]
            print(f"    {seg:7} direct {s['direct']/t*100:5.1f}% | fallback {s['fallback']/t*100:5.1f}%")
        print(f"    {'ALL':7} fallback {tfb/grand*100:.1f}% of minutes")
    return out_path


if __name__ == "__main__":
    generate(sys.argv[1] if len(sys.argv) > 1 else None)
