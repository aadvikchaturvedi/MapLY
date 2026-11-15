"""
Risk-aware routing
==================

A Dijkstra variant over a road graph whose edge cost blends distance with the
district-level risk score:

    cost(u, v) = length_km(u, v) * (1 + alpha * risk(midpoint(u, v)))

``alpha = 0`` gives the plain shortest path; larger values trade extra
distance for lower exposure to high-risk districts.

Two ways to get a graph:

* ``RoadGraph.from_polylines``: merge candidate routes (for example OSRM
  alternatives) into one graph. Points closer than ``snap_m`` share a node, so
  the search can switch between candidates wherever they cross or overlap.
  This is what the API uses, so every edge is a real road segment.
* ``RoadGraph.grid``: a regular lat/lng lattice over a bounding box. It is not
  a road network. It exists for benchmarks and tests, where it gives the
  search many alternative paths over the real risk surface.
"""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

Coord = Tuple[float, float]
RiskFn = Callable[[float, float], float]

EARTH_RADIUS_KM = 6371.0088
HIGH_RISK_THRESHOLD = 0.4  # risk_score > 0.4 <=> safety_score < 60 ("High Risk")


def haversine_km(a: Coord, b: Coord) -> float:
    lat1, lng1, lat2, lng2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlat, dlng = lat2 - lat1, lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(h))


@dataclass
class RoadGraph:
    """Undirected graph with (lat, lng) nodes and haversine edge lengths."""

    coords: List[Coord] = field(default_factory=list)
    adj: List[Dict[int, float]] = field(default_factory=list)
    _index: Dict[Tuple[int, int], int] = field(default_factory=dict)
    _snap_deg: float = 0.0

    # -- construction -------------------------------------------------
    def _node(self, lat: float, lng: float) -> int:
        if self._snap_deg > 0:
            key = (round(lat / self._snap_deg), round(lng / self._snap_deg))
        else:
            key = (round(lat * 1e7), round(lng * 1e7))
        idx = self._index.get(key)
        if idx is None:
            idx = len(self.coords)
            self._index[key] = idx
            self.coords.append((float(lat), float(lng)))
            self.adj.append({})
        return idx

    def add_edge(self, u: int, v: int) -> None:
        if u == v:
            return
        length = haversine_km(self.coords[u], self.coords[v])
        old = self.adj[u].get(v)
        if old is None or length < old:
            self.adj[u][v] = length
            self.adj[v][u] = length

    @classmethod
    def from_polylines(cls, polylines: Iterable[Sequence[Sequence[float]]], snap_m: float = 25.0) -> "RoadGraph":
        """Merge polylines into one graph; points within ``snap_m`` share a node."""
        graph = cls(_snap_deg=snap_m / 111_320.0)
        for line in polylines:
            prev: Optional[int] = None
            for point in line:
                node = graph._node(float(point[0]), float(point[1]))
                if prev is not None:
                    graph.add_edge(prev, node)
                prev = node
        return graph

    @classmethod
    def grid(cls, south: float, west: float, north: float, east: float, spacing_km: float = 2.0) -> "RoadGraph":
        """8-connected lattice over a bounding box (benchmarks and tests only)."""
        graph = cls()
        dlat = spacing_km / 111.32
        dlng = spacing_km / (111.32 * math.cos(math.radians((south + north) / 2)))
        rows = max(2, int(round((north - south) / dlat)) + 1)
        cols = max(2, int(round((east - west) / dlng)) + 1)
        ids = [[graph._node(south + r * dlat, west + c * dlng) for c in range(cols)] for r in range(rows)]
        for r in range(rows):
            for c in range(cols):
                for dr, dc in ((0, 1), (1, 0), (1, 1), (1, -1)):
                    rr, cc = r + dr, c + dc
                    if 0 <= rr < rows and 0 <= cc < cols:
                        graph.add_edge(ids[r][c], ids[rr][cc])
        return graph

    # -- queries ------------------------------------------------------
    def nearest(self, lat: float, lng: float) -> int:
        target = (lat, lng)
        return min(range(len(self.coords)), key=lambda i: haversine_km(self.coords[i], target))

    def __len__(self) -> int:
        return len(self.coords)

    @property
    def edge_count(self) -> int:
        return sum(len(n) for n in self.adj) // 2


@dataclass
class RouteResult:
    path: List[Coord]
    length_km: float
    mean_risk: float          # length-weighted mean risk along the path
    high_risk_km: float       # km travelled on edges above the high-risk threshold
    cost: float
    nodes_expanded: int

    def as_dict(self) -> Dict[str, object]:
        return {
            "path": [[round(lat, 6), round(lng, 6)] for lat, lng in self.path],
            "length_km": round(self.length_km, 3),
            "mean_risk": round(self.mean_risk, 4),
            "high_risk_km": round(self.high_risk_km, 3),
            "high_risk_share": round(self.high_risk_km / self.length_km, 4) if self.length_km else 0.0,
        }


class RiskAwareRouter:
    """Dijkstra with a distance-plus-risk edge cost. Edge risks are memoised."""

    def __init__(self, graph: RoadGraph, risk_fn: RiskFn, high_risk_threshold: float = HIGH_RISK_THRESHOLD):
        self.graph = graph
        self.risk_fn = risk_fn
        self.high_risk_threshold = high_risk_threshold
        self._edge_risk: Dict[Tuple[int, int], float] = {}

    def edge_risk(self, u: int, v: int) -> float:
        key = (u, v) if u < v else (v, u)
        risk = self._edge_risk.get(key)
        if risk is None:
            a, b = self.graph.coords[u], self.graph.coords[v]
            risk = float(self.risk_fn((a[0] + b[0]) / 2, (a[1] + b[1]) / 2))
            risk = min(1.0, max(0.0, risk))
            self._edge_risk[key] = risk
        return risk

    def route(self, source: int, target: int, alpha: float = 2.0) -> Optional[RouteResult]:
        """Least-cost path from ``source`` to ``target``; ``None`` if unreachable."""
        if alpha < 0:
            raise ValueError("alpha must be >= 0")
        dist = {source: 0.0}
        parent: Dict[int, int] = {}
        heap: List[Tuple[float, int]] = [(0.0, source)]
        done = set()
        expanded = 0
        while heap:
            d, u = heapq.heappop(heap)
            if u in done:
                continue
            done.add(u)
            expanded += 1
            if u == target:
                break
            for v, length in self.graph.adj[u].items():
                if v in done:
                    continue
                nd = d + length * (1.0 + alpha * self.edge_risk(u, v))
                if nd < dist.get(v, math.inf):
                    dist[v] = nd
                    parent[v] = u
                    heapq.heappush(heap, (nd, v))
        if target not in done:
            return None

        nodes = [target]
        while nodes[-1] != source:
            nodes.append(parent[nodes[-1]])
        nodes.reverse()

        length = risk_km = high_km = 0.0
        for u, v in zip(nodes, nodes[1:]):
            seg = self.graph.adj[u][v]
            risk = self.edge_risk(u, v)
            length += seg
            risk_km += seg * risk
            if risk > self.high_risk_threshold:
                high_km += seg
        return RouteResult(
            path=[self.graph.coords[n] for n in nodes],
            length_km=length,
            mean_risk=risk_km / length if length else 0.0,
            high_risk_km=high_km,
            cost=dist[target],
            nodes_expanded=expanded,
        )

    def score_polyline(self, line: Sequence[Sequence[float]]) -> RouteResult:
        """Length and risk exposure of a polyline exactly as given (no search)."""
        length = risk_km = high_km = 0.0
        pts = [(float(p[0]), float(p[1])) for p in line]
        for a, b in zip(pts, pts[1:]):
            seg = haversine_km(a, b)
            risk = min(1.0, max(0.0, float(self.risk_fn((a[0] + b[0]) / 2, (a[1] + b[1]) / 2))))
            length += seg
            risk_km += seg * risk
            if risk > self.high_risk_threshold:
                high_km += seg
        return RouteResult(
            path=pts,
            length_km=length,
            mean_risk=risk_km / length if length else 0.0,
            high_risk_km=high_km,
            cost=0.0,
            nodes_expanded=0,
        )

    def compare(self, source: int, target: int, alpha: float = 2.0) -> Optional[Dict[str, object]]:
        """Shortest path (alpha=0) against the risk-aware path."""
        shortest = self.route(source, target, alpha=0.0)
        safest = self.route(source, target, alpha=alpha)
        if shortest is None or safest is None:
            return None
        overhead = (safest.length_km / shortest.length_km - 1.0) if shortest.length_km else 0.0
        reduction = (
            1.0 - safest.high_risk_km / shortest.high_risk_km if shortest.high_risk_km > 0 else 0.0
        )
        return {
            "alpha": alpha,
            "safest": safest.as_dict(),
            "shortest": shortest.as_dict(),
            "length_overhead": round(overhead, 4),
            "high_risk_km_reduction": round(reduction, 4),
            "mean_risk_reduction": round(shortest.mean_risk - safest.mean_risk, 4),
        }
