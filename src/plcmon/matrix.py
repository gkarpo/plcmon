"""Turn per-adapter VS_NW_INFO views into a two-way rate matrix.

Each adapter reports, for every peer, the average PHY rate in both directions.
So one ordered pair A->B can be observed twice:

* from A's view, as A's ``AVGTX`` toward B -- the transmitter's own figure;
* from B's view, as B's ``AVGRX`` from A -- the receiver's figure.

Both are kept. The transmitter's figure is preferred as the reported value
because it is the adapter actually adapting the tone map, and the gap between
the two is surfaced as a confidence signal: a large disagreement usually means
one of the two readings is stale, or the link is marginal and the rate is
moving while we measure.

Note these are PHY (physical layer) rates. Useful TCP throughput on HomePlug
is typically well under half the PHY rate, so the numbers are for comparing
links and spotting degradation, not for predicting file-copy speed.
"""

from dataclasses import dataclass, field
from itertools import combinations
from typing import Dict, List, Optional, Tuple

from .logconf import get_logger

LOG = get_logger("matrix")


@dataclass
class Observation:
    """One adapter's reading of one direction."""

    mbps: int
    #: MAC of the adapter that reported it.
    reporter: str
    #: "AVGTX" when reported by the transmitter, "AVGRX" by the receiver.
    field_name: str

    @property
    def from_transmitter(self) -> bool:
        return self.field_name == "AVGTX"


@dataclass
class Direction:
    """A single ordered pair, src -> dst."""

    src: str
    dst: str
    observations: List[Observation] = field(default_factory=list)

    @property
    def mbps(self) -> Optional[int]:
        """Best value: the transmitter's own reading where available."""
        if not self.observations:
            return None
        for obs in self.observations:
            if obs.from_transmitter:
                return obs.mbps
        return self.observations[0].mbps

    @property
    def spread(self) -> Optional[int]:
        """Difference between the highest and lowest reading, if cross-checked."""
        if len(self.observations) < 2:
            return None
        values = [o.mbps for o in self.observations]
        return max(values) - min(values)

    @property
    def cross_checked(self) -> bool:
        return len(self.observations) > 1

    def as_dict(self) -> dict:
        return {
            "from": self.src,
            "to": self.dst,
            "mbps": self.mbps,
            "cross_checked": self.cross_checked,
            "spread_mbps": self.spread,
            "observations": [
                {"mbps": o.mbps, "reported_by": o.reporter, "field": o.field_name}
                for o in self.observations
            ],
        }


@dataclass
class Matrix:
    """Every ordered pair for which any rate is known."""

    nodes: List[str] = field(default_factory=list)
    directions: Dict[Tuple[str, str], Direction] = field(default_factory=dict)

    def get(self, src: str, dst: str) -> Optional[Direction]:
        return self.directions.get((src.lower(), dst.lower()))

    def rate(self, src: str, dst: str) -> Optional[int]:
        direction = self.get(src, dst)
        return direction.mbps if direction else None

    def pairs(self) -> List[Tuple[str, str, Optional[Direction], Optional[Direction]]]:
        """Unordered pairs with both directions attached."""
        out = []
        for a, b in combinations(self.nodes, 2):
            forward = self.get(a, b)
            reverse = self.get(b, a)
            if forward or reverse:
                out.append((a, b, forward, reverse))
        return out

    def as_dict(self) -> dict:
        return {
            "nodes": self.nodes,
            "directions": [d.as_dict() for d in self.directions.values()],
        }


def build(views, nodes=None) -> Matrix:
    """Build a matrix from ``{reporter_mac: NetworkInfo}``."""
    matrix = Matrix()
    seen = set()

    def record(src: str, dst: str, mbps: int, reporter: str, field_name: str) -> None:
        key = (src, dst)
        direction = matrix.directions.get(key)
        if direction is None:
            direction = Direction(src=src, dst=dst)
            matrix.directions[key] = direction
        direction.observations.append(
            Observation(mbps=mbps, reporter=reporter, field_name=field_name)
        )

    for reporter, view in views.items():
        seen.add(reporter)
        for station in view.stations:
            seen.add(station.mac)
            # The reporter is the transmitter for AVGTX...
            record(reporter, station.mac, station.tx_mbps, reporter, "AVGTX")
            # ...and the receiver for AVGRX.
            record(station.mac, reporter, station.rx_mbps, reporter, "AVGRX")

    # Put the transmitter's own reading first so `.mbps` finds it cheaply.
    for direction in matrix.directions.values():
        direction.observations.sort(key=lambda o: not o.from_transmitter)

    matrix.nodes = sorted(nodes) if nodes else sorted(seen)
    LOG.debug(
        "matrix: %d node(s), %d direction(s), %d cross-checked",
        len(matrix.nodes),
        len(matrix.directions),
        sum(1 for d in matrix.directions.values() if d.cross_checked),
    )
    return matrix


def quality(mbps: Optional[int]) -> str:
    """Coarse band for a PHY rate, used for colouring and summaries.

    Thresholds reflect usable throughput rather than marketing numbers: below
    roughly 20 Mbps PHY a link struggles with HD streaming, and below 10 Mbps
    it is barely better than nothing.
    """
    if mbps is None:
        return "unknown"
    if mbps < 10:
        return "bad"
    if mbps < 30:
        return "poor"
    if mbps < 80:
        return "fair"
    return "good"
