#!/usr/bin/env python3
"""Apply config/score_overrides.yaml to a heat CSV (and optional opportunities).

Weekday hunts copy yesterday's heat. Call this after the copy (and after
any live-catalog oem_gap recompute) so Boss decisions persist.

LFMB / other oem_gap_overrides use the held-baseline-plus-formula-delta
method — the script will not replace a held unmet_demand with a full
stitch_heat_v2 rescore of stored wtb/diy counts.

Usage:
  python3 tools/apply_score_overrides.py \\
      --heat data/scored/heat_YYYY-MM-DD.csv \\
      --state data/scored/oem_gap_state.json \\
      --us-lfmb-in-stock true|false \\
      --run-id weekday-YYYY-MM-DD \\
      --ts 2026-11-30T09:00:00-07:00

  Optional: --opportunities data/opportunities/YYYY-MM-DD.csv
            (keeps unmet_demand / competition_density in sync for
             overridden and carried cards; does not rewrite summaries)
  Optional: --alerts data/alerts/YYYY-MM-DD.json
            (moves cards whose decision.state is RESOLVED out of
             pending_boss_decisions into resolved_boss_decisions, so a
             carried alerts file stops reporting them as open Boss asks)
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from stitch_heat_v2 import heat_from, unmet_demand  # noqa: E402


def _load_yaml(path: Path) -> dict:
    try:
        import yaml  # type: ignore
    except ImportError:
        raise SystemExit("PyYAML is required to read config/score_overrides.yaml")
    return yaml.safe_load(path.read_text()) or {}


def _read_csv(path: Path):
    raw = path.read_bytes()
    crlf = b"\r\n" in raw
    with path.open(newline="", encoding="utf-8") as f:
        r = csv.DictReader(f)
        return list(r.fieldnames), list(r), crlf


def _write_csv(path: Path, fields, rows, crlf: bool) -> None:
    term = "\r\n" if crlf else "\n"
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, lineterminator=term, extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow(row)


def _ew(wtb, diy, gap, howto) -> float:
    return 3.0 * wtb + 2.0 * diy + 1.5 * gap + 0.25 * howto


def oem_gap_delta(row: dict, new_gap: float) -> int:
    """Rounded unrounded-formula delta for an oem_gap change, other inputs held."""
    wtb = float(row.get("wtb_count") or 0)
    diy = float(row.get("diy_workaround_count") or 0)
    howto = float(row.get("howto_install_count") or 0)
    old_gap = float(row.get("oem_gap") or 0)
    sd = float(row.get("source_diversity") or 0)
    rb = float(row.get("recency_boost") or 0)
    if old_gap == new_gap:
        return 0
    raw_old = 35 * math.log1p(_ew(wtb, diy, old_gap, howto)) + 20 * sd + 15 * rb
    raw_new = 35 * math.log1p(_ew(wtb, diy, new_gap, howto)) + 20 * sd + 15 * rb
    return int(round(raw_new - raw_old))


def apply_oem_gap(row: dict, new_gap: int) -> dict:
    row = dict(row)
    if int(float(row.get("oem_gap") or 0)) == new_gap:
        return row
    delta = oem_gap_delta(row, new_gap)
    unmet = max(0, min(100, int(row["unmet_demand"]) + delta))
    # honor the in-stock cap only when the formula itself would
    sub = str(row.get("oem_in_stock_substitute") or "").lower() in ("1", "true", "yes")
    wtb = float(row.get("wtb_count") or 0)
    diy = float(row.get("diy_workaround_count") or 0)
    if sub and (wtb + diy) <= 0:
        unmet = min(unmet, 18)
    comp = float(row["competition_density"])
    row["oem_gap"] = str(new_gap)
    row["unmet_demand"] = str(unmet)
    row["heat"] = str(heat_from(unmet, comp))
    return row


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--heat", required=True)
    ap.add_argument("--overrides", default=str(ROOT / "config/score_overrides.yaml"))
    ap.add_argument("--state", default=str(ROOT / "data/scored/oem_gap_state.json"))
    ap.add_argument("--us-lfmb-in-stock", default=None, help="true/false; required to advance the LFMB OOS counter")
    ap.add_argument("--run-id", default="")
    ap.add_argument("--ts", default="")
    ap.add_argument("--opportunities", default="")
    ap.add_argument("--alerts", default="")
    args = ap.parse_args()

    cfg = _load_yaml(Path(args.overrides))
    state_path = Path(args.state)
    state = json.loads(state_path.read_text()) if state_path.exists() else {}

    fields, rows, crlf = _read_csv(Path(args.heat))
    by_key = {r["product_key"]: r for r in rows}

    # oem_gap overrides + OOS revert counter
    lfmb_stock = args.us_lfmb_in_stock
    if lfmb_stock is not None:
        lfmb_stock = str(lfmb_stock).lower() in ("1", "true", "yes", "in")

    for key, rule in (cfg.get("oem_gap_overrides") or {}).items():
        if key not in by_key:
            print(f"WARN no heat row for oem_gap override {key}", file=sys.stderr)
            continue
        st = state.setdefault(key, {
            "oem_gap": rule["oem_gap"],
            "oos_run_days": 0,
            "revert_after_oos_run_days": rule.get("revert_after_oos_run_days", 3),
        })
        if key == "rad_large_front_mounted_basket" and lfmb_stock is not None:
            if lfmb_stock:
                st["oos_run_days"] = 0
                st["last_us_stock"] = "IN"
            else:
                st["oos_run_days"] = int(st.get("oos_run_days") or 0) + 1
                st["last_us_stock"] = "OOS"
            if args.run_id:
                st["last_run_id"] = args.run_id
            if args.ts:
                st["last_ts"] = args.ts
        target = int(rule["oem_gap"])
        revert_n = int(rule.get("revert_after_oos_run_days") or 3)
        if int(st.get("oos_run_days") or 0) >= revert_n:
            target = 1
        by_key[key] = apply_oem_gap(by_key[key], target)
        st["oem_gap"] = int(float(by_key[key]["oem_gap"]))
        state[key] = st

    # Carry / insert configured cards that are missing from heat
    for key, card in (cfg.get("cards") or {}).items():
        if key in by_key:
            continue
        first = card.get("first_score") or {}
        if not first:
            print(f"WARN missing card {key} and no first_score to seed", file=sys.stderr)
            continue
        sub = first.get("oem_in_stock_substitute", False)
        row = {
            "product_key": key,
            "heat": str(first["heat"]),
            "unmet_demand": str(first["unmet_demand"]),
            "competition_density": str(first["competition_density"]),
            "evidence_7d": str(first.get("evidence_7d", 0)),
            "wtb_count": str(first.get("wtb_count", 0)),
            "diy_workaround_count": str(first.get("diy_workaround_count", 0)),
            "howto_install_count": str(first.get("howto_install_count", 0)),
            "oem_gap": str(first.get("oem_gap", 0)),
            "oem_in_stock_substitute": "true" if sub else "false",
            "source_diversity": str(first.get("source_diversity", 0)),
            "recency_boost": str(first.get("recency_boost", 0)),
            "competition_proxy": str(first["competition_density"]),
            "run_id": args.run_id or first.get("run_id", ""),
            "ts": args.ts or "",
            "heat_formula_version": "v2",
        }
        # insert after first row (typically SUN-01) if unmet is high
        rows_list = [by_key[r["product_key"]] for r in rows]
        rows_list.insert(1, row)
        by_key[key] = row
        rows = rows_list
        print(f"seeded missing card {key}", file=sys.stderr)

    out_rows = [by_key[r["product_key"]] for r in rows]
    # if we seeded a card already in out construction, ok
    # ensure unique
    seen = set()
    uniq = []
    for r in out_rows:
        if r["product_key"] in seen:
            continue
        seen.add(r["product_key"])
        uniq.append(r)
    _write_csv(Path(args.heat), fields, uniq, crlf)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2) + "\n")

    if args.opportunities:
        of, orows, ocrlf = _read_csv(Path(args.opportunities))
        for r in orows:
            pk = r.get("product_key")
            if pk in by_key:
                r["unmet_demand"] = by_key[pk]["unmet_demand"]
                r["competition_density"] = by_key[pk]["competition_density"]
        _write_csv(Path(args.opportunities), of, orows, ocrlf)

    if args.alerts:
        clear_resolved_decisions(Path(args.alerts), cfg)

    print(f"wrote {args.heat} n={len(uniq)}")


def resolved_decisions(cfg: dict) -> dict:
    out = {}
    for key, card in (cfg.get("cards") or {}).items():
        dec = (card or {}).get("decision") or {}
        if str(dec.get("state", "")).upper() == "RESOLVED":
            out[key] = dict(dec, opportunity_id=card.get("opportunity_id", ""), product_key=key)
    return out


def clear_resolved_decisions(path: Path, cfg: dict) -> None:
    resolved = resolved_decisions(cfg)
    if not resolved or not path.exists():
        return
    data = json.loads(path.read_text())
    pending = data.get("pending_boss_decisions") or []
    keep = [p for p in pending if p.get("product_key") not in resolved]
    done = data.get("resolved_boss_decisions") or []
    have = {d.get("product_key") for d in done}
    for key, dec in resolved.items():
        if key not in have:
            done.append({k: (str(v) if not isinstance(v, (bool, int, float)) else v) for k, v in dec.items()})
    data["pending_boss_decisions"] = keep
    data["resolved_boss_decisions"] = done
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    print(f"alerts: {len(pending) - len(keep)} resolved Boss decision(s) cleared", file=sys.stderr)


if __name__ == "__main__":
    main()
