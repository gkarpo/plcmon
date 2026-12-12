"""A synthetic network, for previewing the diagram without hardware.

Useful for checking layout and colours on a machine with no adapters, and for
seeing what the window will look like before granting CAP_NET_RAW.
"""

from .discovery import Adapter, Topology
from .matrix import build
from .netinfo import Network, NetworkInfo, Station
from .pib import Identity
from .swver import Version

_NID = b"\x01\x02\x03\x04\x05\x06\x07"

_ADAPTERS = [
    # mac, name, tei, local, responsive
    ("bc:f2:af:10:00:01", "Study", 1, True, True),
    ("bc:f2:af:10:00:02", "Living Room", 2, False, True),
    ("bc:f2:af:10:00:03", "Bedroom", 3, False, True),
    ("bc:f2:af:10:00:04", "Attic", 4, False, False),
]

#: Directed PHY rates, deliberately asymmetric and spanning every colour band.
_RATES = {
    ("bc:f2:af:10:00:01", "bc:f2:af:10:00:02"): 412,
    ("bc:f2:af:10:00:02", "bc:f2:af:10:00:01"): 381,
    ("bc:f2:af:10:00:01", "bc:f2:af:10:00:03"): 64,
    ("bc:f2:af:10:00:03", "bc:f2:af:10:00:01"): 58,
    ("bc:f2:af:10:00:02", "bc:f2:af:10:00:03"): 22,
    ("bc:f2:af:10:00:03", "bc:f2:af:10:00:02"): 19,
    ("bc:f2:af:10:00:01", "bc:f2:af:10:00:04"): 8,
    ("bc:f2:af:10:00:04", "bc:f2:af:10:00:01"): 7,
}

MODEL = "devolo dLAN 1200+ WiFi ac"


def sample_topology():
    """Return ``(topology, matrix)`` for a four-adapter network."""
    topo = Topology(iface="demo0")
    for mac, name, tei, local, responsive in _ADAPTERS:
        topo.adapters[mac] = Adapter(
            mac=mac,
            local=local,
            responsive=responsive,
            tei=tei,
            role="central coordinator" if local else "station",
            version=Version(
                mac=mac,
                status=0,
                device_id=0x20,
                firmware="QCA7420-MAC-6-0-devolo",
                mmv=1,
            ),
            identity=Identity(
                mac=mac, manufacturer=MODEL, user=name, network="Example Home"
            ),
        )

    # Every responsive adapter reports its own view, so most directions end up
    # cross-checked -- the silent one's links stay one-sided, as in reality.
    views = {}
    for mac, _name, tei, _local, responsive in _ADAPTERS:
        if not responsive:
            continue
        stations = []
        for peer, _pname, peer_tei, _pl, _pr in _ADAPTERS:
            if peer == mac:
                continue
            tx = _RATES.get((mac, peer))
            rx = _RATES.get((peer, mac))
            if tx is None and rx is None:
                continue
            stations.append(
                Station(
                    mac=peer,
                    tei=peer_tei,
                    bda="00:00:00:00:00:00",
                    tx_mbps=tx or 0,
                    rx_mbps=rx or 0,
                    coupling_tx="primary",
                    coupling_rx="primary",
                )
            )
        views[mac] = NetworkInfo(
            reporter=mac,
            mmv=1,
            networks=[
                Network(
                    nid=_NID,
                    snid=5,
                    tei=tei,
                    role=2 if mac == _ADAPTERS[0][0] else 0,
                    cco_mac=_ADAPTERS[0][0],
                    cco_tei=1,
                    stations=stations,
                )
            ],
        )

    topo.views = views
    topo.local_macs = [_ADAPTERS[0][0]]
    topo.warnings.append(
        f"{_ADAPTERS[3][0]} is in the network but did not answer management messages"
    )
    return topo, build(views, nodes=list(topo.adapters))
