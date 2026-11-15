"""Tests for the risk-aware router and the /api/v1/route/safest endpoint."""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_ML_SERVICES = Path(__file__).resolve().parent.parent
if str(_ML_SERVICES) not in sys.path:
    sys.path.insert(0, str(_ML_SERVICES))

from Risk_Score_Engine.router import RiskAwareRouter, RoadGraph, haversine_km  # noqa: E402


def band_risk(lat, lng):
    """High risk in a band across the direct route, low elsewhere."""
    return 0.9 if 0.045 < lat < 0.135 and lng < 0.015 else 0.1


# Two routes from A to B: a direct one through the risky band and a detour
# that leaves and rejoins it at shared points.
A, B = (0.0, 0.0), (0.18, 0.0)
DIRECT = [A, (0.03, 0.0), (0.06, 0.0), (0.09, 0.0), (0.12, 0.0), (0.15, 0.0), B]
DETOUR = [A, (0.03, 0.0), (0.03, 0.03), (0.09, 0.03), (0.15, 0.03), (0.15, 0.0), B]


def make_router(risk=band_risk):
    graph = RoadGraph.from_polylines([DIRECT, DETOUR])
    return graph, RiskAwareRouter(graph, risk)


def test_haversine_known_distance():
    # One degree of latitude is about 111.2 km.
    assert haversine_km((0.0, 0.0), (1.0, 0.0)) == pytest.approx(111.19, abs=0.1)


def test_polylines_share_nodes():
    graph, _ = make_router()
    # 7 + 7 points, 4 shared (A, 0.03, 0.15, B)
    assert len(graph) == 10


def test_alpha_zero_is_shortest_path():
    graph, router = make_router()
    s, t = graph.nearest(*A), graph.nearest(*B)
    result = router.route(s, t, alpha=0.0)
    assert result.length_km == pytest.approx(haversine_km(A, B), rel=1e-6)
    assert result.high_risk_km > 0


def test_matches_brute_force_on_grid():
    """Dijkstra cost equals Bellman-Ford cost on a small lattice."""
    graph = RoadGraph.grid(0.0, 0.0, 0.1, 0.1, spacing_km=2.0)
    router = RiskAwareRouter(graph, lambda lat, lng: (lat * 7 + lng * 13) % 1.0)
    alpha, src, dst = 3.0, 0, len(graph) - 1
    dist = [float("inf")] * len(graph)
    dist[src] = 0.0
    for _ in range(len(graph)):
        for u in range(len(graph)):
            for v, length in graph.adj[u].items():
                cand = dist[u] + length * (1 + alpha * router.edge_risk(u, v))
                if cand < dist[v]:
                    dist[v] = cand
    assert router.route(src, dst, alpha=alpha).cost == pytest.approx(dist[dst], rel=1e-9)


def test_high_alpha_avoids_risky_band():
    graph, router = make_router()
    s, t = graph.nearest(*A), graph.nearest(*B)
    cmp = router.compare(s, t, alpha=10.0)
    assert cmp["safest"]["high_risk_km"] < cmp["shortest"]["high_risk_km"]
    assert cmp["length_overhead"] > 0
    assert 0 < cmp["high_risk_km_reduction"] <= 1


def test_uniform_risk_keeps_shortest_path():
    graph, router = make_router(lambda lat, lng: 0.5)
    s, t = graph.nearest(*A), graph.nearest(*B)
    cmp = router.compare(s, t, alpha=10.0)
    assert cmp["length_overhead"] == 0


def test_unreachable_returns_none():
    graph = RoadGraph.from_polylines([[(0, 0), (0, 0.01)], [(5, 5), (5, 5.01)]])
    router = RiskAwareRouter(graph, lambda lat, lng: 0.0)
    assert router.route(0, len(graph) - 1) is None


def test_negative_alpha_rejected():
    graph, router = make_router()
    with pytest.raises(ValueError):
        router.route(0, 1, alpha=-1)


class _BandEngine:
    _risk_lookup = {"x": 1}

    def get_risk_for_coordinate(self, lat, lng):
        return {"risk_score": band_risk(lat, lng)}


@pytest.fixture
def client():
    from api import main as api_main

    old_engine, old_ready = api_main.risk_engine, api_main._risk_engine_ready
    with TestClient(api_main.app) as c:
        api_main.risk_engine = _BandEngine()
        api_main._risk_engine_ready = lambda: True
        yield c
    api_main.risk_engine, api_main._risk_engine_ready = old_engine, old_ready


def test_safest_endpoint_picks_detour(client):
    resp = client.post(
        "/api/v1/route/safest",
        json={"candidates": [[list(p) for p in DIRECT], [list(p) for p in DETOUR]], "alpha": 10},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["safest"]["high_risk_km"] < body["default"]["high_risk_km"]
    assert body["high_risk_km_reduction"] > 0
    assert body["graph_nodes"] == 10


def test_safest_endpoint_alpha_zero_returns_default(client):
    resp = client.post(
        "/api/v1/route/safest",
        json={"candidates": [[list(p) for p in DIRECT], [list(p) for p in DETOUR]], "alpha": 0},
    )
    body = resp.json()
    assert body["length_overhead"] == pytest.approx(0, abs=1e-6)


def test_safest_endpoint_validation(client):
    assert client.post("/api/v1/route/safest", json={"candidates": [[[0, 0]]]}).status_code == 422
    assert client.post("/api/v1/route/safest", json={"candidates": [[[0, 0], [95, 0]]]}).status_code == 422
