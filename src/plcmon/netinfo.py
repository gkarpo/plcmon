"""Decode VS_NW_INFO confirms -- the source of the PHY rate data.

An adapter's VS_NW_INFO confirm lists every *other* station in its logical
network (AVLN) together with the average PHY data rate in each direction:

* ``AVGTX`` -- rate from the responding adapter to that station,
* ``AVGRX`` -- rate from that station to the responding adapter.

Two incompatible payload layouts exist and are chosen by the MMV byte of the
confirm, not by what we requested:

MMV=0 (INT6000/INT6300/INT6400, HomePlug AV 1.0)
    rates are single bytes, so they saturate at 255 Mbps -- fine for the
    200/500 Mbps dLAN generation they appear on.

MMV=1 (AR7400/QCA7420/QCA7500, HomePlug AV2)
    an outer SUB_VERSION/Reserved/DATA_LEN wrapper, wider reserved gaps, and
    16-bit little-endian rates.

Field order follows open-plc-utils ``plc/NetInfo1.c`` and ``plc/NetInfo2.c``.
"""

import struct
from dataclasses import dataclass, field
from typing import List, Optional

from .constants import MMV_AV_1_0, ROLES
from .logconf import get_logger
from .mme import MMEError, format_mac

LOG = get_logger("netinfo")

# --- MMV=0 layout -----------------------------------------------------------
_V0_NETWORK = struct.Struct("<7sBBB6sBB")  # NID SNID TEI ROLE CCO_MAC CCO_TEI NUMSTAS
_V0_STATION = struct.Struct("<6sB6sBB")  # MAC TEI BDA AVGTX AVGRX

# --- MMV=1 layout -----------------------------------------------------------
_V1_WRAPPER = struct.Struct("<BBH")  # SUB_VERSION Reserved DATA_LEN
# NID Reserved1 SNID TEI Reserved2 ROLE CCO_MAC CCO_TEI Reserved3 NUMSTAS Res4
_V1_NETWORK = struct.Struct("<7s2sBB4sB6sB3sB5s")
# MAC TEI Reserved BDA AVGTX COUPLING Reserved3 AVGRX Reserved4
_V1_STATION = struct.Struct("<6sB3s6sHBBHH")

COUPLING_NAMES = {0x00: "primary", 0x01: "alternate"}


@dataclass
class Station:
    """One peer station as seen by the responding adapter."""

    mac: str
    tei: int
    #: Bridged device address -- MAC of the host behind that adapter, if any.
    bda: str
    #: Average PHY rate responder -> this station, Mbps.
    tx_mbps: int
    #: Average PHY rate this station -> responder, Mbps.
    rx_mbps: int
    coupling_tx: Optional[str] = None
    coupling_rx: Optional[str] = None

    @property
    def has_bridge(self) -> bool:
        return self.bda not in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff")


@dataclass
class Network:
    """One AVLN (logical powerline network) as seen by the responder."""

    nid: bytes
    snid: int
    tei: int
    role: int
    cco_mac: str
    cco_tei: int
    stations: List[Station] = field(default_factory=list)

    @property
    def role_name(self) -> str:
        return ROLES.get(self.role, f"unknown(0x{self.role:02x})")

    @property
    def nid_hex(self) -> str:
        return ":".join(f"{b:02x}" for b in self.nid)


@dataclass
class NetworkInfo:
    """A single adapter's complete view of the powerline network."""

    #: The adapter that answered -- source MAC of the confirm frame.
    reporter: str
    mmv: int
    networks: List[Network] = field(default_factory=list)

    @property
    def stations(self) -> List[Station]:
        """Peers across all AVLNs, de-duplicated by MAC."""
        seen = {}
        for net in self.networks:
            for sta in net.stations:
                seen.setdefault(sta.mac, sta)
        return list(seen.values())

    def station(self, mac: str) -> Optional[Station]:
        mac = mac.lower()
        for sta in self.stations:
            if sta.mac == mac:
                return sta
        return None


def _check(available: int, needed: int, what: str) -> None:
    if available < needed:
        raise MMEError(
            f"truncated VS_NW_INFO: need {needed} more bytes for {what}, have {available}"
        )


def _parse_v0(payload: bytes, reporter: str) -> NetworkInfo:
    _check(len(payload), 1, "NUMAVLNS")
    count = payload[0]
    offset = 1
    info = NetworkInfo(reporter=reporter, mmv=0)
    for index in range(count):
        _check(len(payload) - offset, _V0_NETWORK.size, f"network {index} header")
        nid, snid, tei, role, cco_mac, cco_tei, numstas = _V0_NETWORK.unpack_from(
            payload, offset
        )
        offset += _V0_NETWORK.size
        net = Network(
            nid=nid,
            snid=snid,
            tei=tei,
            role=role,
            cco_mac=format_mac(cco_mac),
            cco_tei=cco_tei,
        )
        for sta_index in range(numstas):
            _check(
                len(payload) - offset,
                _V0_STATION.size,
                f"station {sta_index} of network {index}",
            )
            mac, sta_tei, bda, avgtx, avgrx = _V0_STATION.unpack_from(payload, offset)
            offset += _V0_STATION.size
            net.stations.append(
                Station(
                    mac=format_mac(mac),
                    tei=sta_tei,
                    bda=format_mac(bda),
                    tx_mbps=avgtx,
                    rx_mbps=avgrx,
                )
            )
        info.networks.append(net)
    return info


def _parse_v1(payload: bytes, reporter: str) -> NetworkInfo:
    _check(len(payload), _V1_WRAPPER.size, "VS_NW_INFO wrapper")
    sub_version, _reserved, data_len = _V1_WRAPPER.unpack_from(payload, 0)
    data = payload[_V1_WRAPPER.size :]
    if data_len and data_len <= len(data):
        data = data[:data_len]
    else:
        LOG.debug(
            "DATA_LEN=%d does not match %d received bytes; using all of them",
            data_len,
            len(data),
        )
    LOG.debug("VS_NW_INFO sub-version %d, %d data bytes", sub_version, len(data))

    _check(len(data), 2, "NUMAVLNS")
    count = data[1]
    offset = 2
    info = NetworkInfo(reporter=reporter, mmv=1)
    for index in range(count):
        _check(len(data) - offset, _V1_NETWORK.size, f"network {index} header")
        (
            nid,
            _res1,
            snid,
            tei,
            _res2,
            role,
            cco_mac,
            cco_tei,
            _res3,
            numstas,
            _res4,
        ) = _V1_NETWORK.unpack_from(data, offset)
        offset += _V1_NETWORK.size
        net = Network(
            nid=nid,
            snid=snid,
            tei=tei,
            role=role,
            cco_mac=format_mac(cco_mac),
            cco_tei=cco_tei,
        )
        for sta_index in range(numstas):
            _check(
                len(data) - offset,
                _V1_STATION.size,
                f"station {sta_index} of network {index}",
            )
            (
                mac,
                sta_tei,
                _res,
                bda,
                avgtx,
                coupling,
                _res3,
                avgrx,
                _res4,
            ) = _V1_STATION.unpack_from(data, offset)
            offset += _V1_STATION.size
            net.stations.append(
                Station(
                    mac=format_mac(mac),
                    tei=sta_tei,
                    bda=format_mac(bda),
                    tx_mbps=avgtx,
                    rx_mbps=avgrx,
                    coupling_tx=COUPLING_NAMES.get(coupling & 0x0F),
                    coupling_rx=COUPLING_NAMES.get((coupling >> 4) & 0x0F),
                )
            )
        info.networks.append(net)
    return info


def parse_network_info(frame) -> NetworkInfo:
    """Decode a VS_NW_INFO confirm, choosing the layout from the frame's MMV."""
    parser = _parse_v0 if frame.mmv == MMV_AV_1_0 else _parse_v1
    info = parser(frame.payload, frame.src)
    LOG.debug(
        "%s reported %d network(s), %d peer station(s)",
        info.reporter,
        len(info.networks),
        len(info.stations),
    )
    return info
