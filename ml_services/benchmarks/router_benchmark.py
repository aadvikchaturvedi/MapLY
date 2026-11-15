"""
Benchmark the risk-aware router against the plain shortest path.

Uses the real district risk surface (NCRB CSVs in ../data, the same model the
API serves) on a regular lattice over a bounding box. The lattice is NOT a
road network: it gives the search many alternative paths so the effect of the
risk weight can be measured. Road-network numbers will differ.

    python benchmarks/router_benchmark.py            # writes benchmarks/router_results.json
"""

from __future__ import annotations

import argparse
import logging
import json
import random
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from Risk_Score_Engine.model import RiskScoreAPI  # noqa: E402
from Risk_Score_Engine.router import RiskAwareRouter, RoadGraph, haversine_km  # noqa: E402

REGIONS = {
    # West Bengal, Jharkhand, eastern Bihar: has districts in the API's "High Risk" band
    "east": dict(south=21.5, west=85.5, north=26.5, east=89.5),
    # Delhi NCR, Haryana, western UP, northern Rajasthan
    "north": dict(south=26.5, west=75.5, north=30.5, east=79.5),
}


def percentile(values, q):
    values = sorted(values)
    if not values:
        return 0.0
    k = (len(values) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def run_region(args, bbox, risk_fn, unknown, median_risk, top_decile):
    unknown_before = unknown["edges"]
    graph = RoadGraph.grid(spacing_km=args.spacing_km, **bbox)
    router = RiskAwareRouter(graph, risk_fn)

    t0 = time.perf_counter()
    for u in range(len(graph)):
        for v in graph.adj[u]:
            router.edge_risk(u, v)
    warm_s = time.perf_counter() - t0
    risks = list(router._edge_risk.values())
    high_edge_share = sum(r > router.high_risk_threshold for r in risks) / len(risks)

    rng = random.Random(args.seed)
    pairs = []
    while len(pairs) < args.pairs:
        s, t = rng.randrange(len(graph)), rng.randrange(len(graph))
        if haversine_km(graph.coords[s], graph.coords[t]) >= 50:
            pairs.append((s, t))

    shortest = {}
    base_ms = []
    for s, t in pairs:
        t0 = time.perf_counter()
        shortest[(s, t)] = router.route(s, t, alpha=0.0)
        base_ms.append((time.perf_counter() - t0) * 1000)
    exposed = [p for p in pairs if shortest[p].high_risk_km > 0]

    def decile_km(result):
        km = 0.0
        ids = [graph._index[(round(lat * 1e7), round(lng * 1e7))] for lat, lng in result.path]
        for u, v in zip(ids, ids[1:]):
            if router.edge_risk(u, v) > top_decile:
                km += graph.adj[u][v]
        return km

    base_decile = {p: decile_km(shortest[p]) for p in pairs}
    rows = []
    for alpha in args.alphas:
        ms, overhead, base_high, safe_high, base_risk, safe_risk, changed = [], [], 0.0, 0.0, 0.0, 0.0, 0
        base_dec = safe_dec = 0.0
        exp_overhead = []
        for pair in pairs:
            base = shortest[pair]
            t0 = time.perf_counter()
            safe = router.route(*pair, alpha=alpha)
            ms.append((time.perf_counter() - t0) * 1000)
            oh = safe.length_km / base.length_km - 1.0
            overhead.append(oh)
            if base.high_risk_km > 0:
                exp_overhead.append(oh)
            base_high += base.high_risk_km
            base_dec += base_decile[pair]
            safe_dec += decile_km(safe)
            safe_high += safe.high_risk_km
            base_risk += base.mean_risk * base.length_km
            safe_risk += safe.mean_risk * safe.length_km
            changed += safe.path != base.path
        rows.append({
            "alpha": alpha,
            "high_risk_km_reduction": round(1 - safe_high / base_high, 4) if base_high else 0.0,
            "top_decile_km_reduction": round(1 - safe_dec / base_dec, 4) if base_dec else 0.0,
            "risk_km_reduction": round(1 - safe_risk / base_risk, 4) if base_risk else 0.0,
            "length_overhead_mean": round(statistics.mean(overhead), 4),
            "length_overhead_p95": round(percentile(overhead, 0.95), 4),
            "length_overhead_mean_exposed_pairs": round(statistics.mean(exp_overhead), 4) if exp_overhead else 0.0,
            "routes_changed_share": round(changed / len(pairs), 4),
            "latency_ms_p50": round(percentile(ms, 0.5), 2),
            "latency_ms_p95": round(percentile(ms, 0.95), 2),
        })

    return {
        "bbox": bbox,
        "spacing_km": args.spacing_km,
        "nodes": len(graph),
        "edges": graph.edge_count,
        "high_risk_edge_share": round(high_edge_share, 4),
        "unknown_district_edge_share": round((unknown["edges"] - unknown_before) / len(risks), 4),
        "unknown_district_risk_used": round(median_risk, 4),
        "high_risk_threshold": router.high_risk_threshold,
        "top_decile_threshold": round(top_decile, 4),
        "top_decile_edge_share": round(sum(r > top_decile for r in risks) / len(risks), 4),
        "pairs": len(pairs),
        "pairs_with_high_risk_on_shortest": len(exposed),
        "min_pair_distance_km": 50,
        "seed": args.seed,
        "edge_risk_warmup_s": round(warm_s, 2),
        "shortest_latency_ms_p50": round(percentile(base_ms, 0.5), 2),
        "shortest_latency_ms_p95": round(percentile(base_ms, 0.95), 2),
        "by_alpha": rows,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pairs", type=int, default=300)
    ap.add_argument("--spacing-km", type=float, default=5.0)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--alphas", type=float, nargs="+", default=[0.5, 1, 2, 4, 8])
    ap.add_argument("--out", default=str(ROOT / "benchmarks" / "router_results.json"))
    args = ap.parse_args()
    logging.disable(logging.WARNING)

    engine = RiskScoreAPI()
    csvs = sorted(str(p) for p in (ROOT.parent / "data").glob("*.csv"))
    result = engine.get_navigation_data(csvs)
    if result.get("status") != "success":
        raise SystemExit(f"risk engine failed: {result.get('message')}")

    # Districts with no crime record fall back to risk 1.0 in the API. Counting
    # them as high-risk would inflate the result, so the benchmark gives them
    # the median risk of the known districts and reports how common they are.
    known = sorted(1 - float(r["safety_score"]) / 100 for r in engine._risk_lookup.values())
    median_risk = known[len(known) // 2]
    unknown = {"edges": 0}

    def risk_fn(lat, lng):
        record = engine.get_risk_for_coordinate(lat, lng)
        if record["risk_category"] == "Unknown":
            unknown["edges"] += 1
            return median_risk
        return float(record["risk_score"])

    top_decile = known[int(len(known) * 0.9)]

    out = {
        "note": "Regular lattice over each bounding box with the real district risk surface; not a road network.",
        "regions": {name: run_region(args, bbox, risk_fn, unknown, median_risk, top_decile) for name, bbox in REGIONS.items()},
    }
    Path(args.out).write_text(json.dumps(out, indent=2) + "\n")
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
