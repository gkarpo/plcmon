"""Automatic discovery of powerline adapters.

Discovery runs in two stages, because the two kinds of adapter are reached
differently:

1. **Locally attached adapters** answer VS_SW_VER sent to ``LOCALCAST``
   (00:b0:52:00:00:01), a Qualcomm group address that is deliberately not
   relayed over the powerline. Broadcast is used as a fallback for firmware
   that ignores LOCALCAST.

2. **Remote adapters** are not discoverable by broadcast -- the local adapter
   does not flood management frames across the powerline. Instead the local
   adapter's own VS_NW_INFO confirm *names* every other station in the AVLN,
   and each of those can then be addressed by unicast MAC, which the local
   adapter does relay.

That second step is what yields a full matrix rather than a star: each adapter
reports its own TX/RX rates, so every ordered pair gets a reading from the
adapter actually doing the transmitting.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .constants import (
    BROADCAST,
    CHIPSET_QCA7420,
    LOCALCAST,
    MMV_AV_1_0,
    MMV_AV_1_1,
    VS_NW_INFO_CNF,
    VS_NW_INFO_REQ,
    VS_MODULE_OPERATION_CNF,
    VS_MODULE_OPERATION_REQ,
    VS_RD_MOD_CNF,
    VS_RD_MOD_REQ,
    VS_SW_VER_CNF,
    VS_SW_VER_REQ,
)
from .logconf import get_logger
from .mme import MMEError
from .netinfo import NetworkInfo, parse_network_info
from .pib import (
    Identity,
    build_module_operation_request,
    build_rd_mod_request,
    parse_module_operation_confirm,
    parse_rd_mod_confirm,
)
from .swver import Version, parse_version

LOG = get_logger("discovery")


@dataclass
class Adapter:
    """One powerline adapter."""

    mac: str
    #: True if directly attached to our Ethernet interface.
    local: bool = False
    version: Optional[Version] = None
    #: TEI and role as reported by whichever adapter saw it.
    tei: Optional[int] = None
    role: Optional[str] = None
    #: MAC of the host bridged behind this adapter, if it reported one.
    bda: Optional[str] = None
    #: True if the adapter answered a management message itself.
    responsive: bool = False
    mmv: Optional[int] = None
    #: HFID strings read from the PIB, when the adapter allowed it.
    identity: Optional[Identity] = None

    @property
    def name(self) -> Optional[str]:
        """The friendly name set in devolo Cockpit, if the adapter has one."""
        return self.identity.user if self.identity and self.identity.user else None

    @property
    def model(self) -> Optional[str]:
        """Factory-set manufacturer HFID (usually the model name)."""
        return (
            self.identity.manufacturer
            if self.identity and self.identity.manufacturer
            else None
        )

    @property
    def network_name(self) -> Optional[str]:
        return (
            self.identity.network if self.identity and self.identity.network else None
        )

    @property
    def display(self) -> str:
        """Best short human label for this adapter."""
        return self.name or self.model or self.mac

    @property
    def label(self) -> str:
        if self.version and self.version.firmware:
            return self.version.firmware
        return self.version.chipset if self.version else "unknown"

    def as_dict(self) -> dict:
        return {
            "mac": self.mac,
            "local": self.local,
            "responsive": self.responsive,
            "tei": self.tei,
            "role": self.role,
            "name": self.name,
            "model": self.model,
            "network_name": self.network_name,
            "bridged_host": self.bda if self.bda and self.bda != "00:00:00:00:00:00" else None,
            "chipset": self.version.chipset if self.version else None,
            "firmware": self.version.firmware if self.version else None,
            "vendor_hint": self.version.vendor_hint if self.version else None,
            "mmv": self.mmv,
        }


@dataclass
class Topology:
    """Everything learned in one discovery pass."""

    iface: str
    adapters: Dict[str, Adapter] = field(default_factory=dict)
    #: Per-adapter VS_NW_INFO view, keyed by the reporting adapter's MAC.
    views: Dict[str, NetworkInfo] = field(default_factory=dict)
    local_macs: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def network_name(self) -> Optional[str]:
        """Network HFID, as reported by any adapter that gave one."""
        for adapter in self.adapters.values():
            if adapter.network_name:
                return adapter.network_name
        return None

    @property
    def network(self) -> Optional[object]:
        """First AVLN seen by a local adapter, for summary display."""
        for mac in self.local_macs:
            view = self.views.get(mac)
            if view and view.networks:
                return view.networks[0]
        for view in self.views.values():
            if view.networks:
                return view.networks[0]
        return None

    def _adapter(self, mac: str) -> Adapter:
        return self.adapters.setdefault(mac, Adapter(mac=mac))


def _identify(sock, mac: str, timeout=None) -> Optional[Version]:
    frame = sock.request_both_mmv(
        mac, VS_SW_VER_REQ, VS_SW_VER_CNF, timeout=timeout
    )
    if frame is None:
        return None
    try:
        return parse_version(frame)
    except MMEError as exc:
        LOG.warning("%s sent an unparsable VS_SW_VER confirm: %s", mac, exc)
        return None


def _read_identity(sock, mac: str, chipset_id=None, timeout=None) -> Optional[Identity]:
    """Read the HFID strings (friendly name) from one adapter's PIB.

    Two different messages reach the PIB depending on the chipset, and neither
    is answered by firmware expecting the other. The chipset id tells us which
    to try first; both are attempted, because an unknown id should not cost us
    the name.
    """
    newer = chipset_id is not None and chipset_id >= CHIPSET_QCA7420
    attempts = [
        (
            VS_MODULE_OPERATION_REQ,
            VS_MODULE_OPERATION_CNF,
            build_module_operation_request(),
            parse_module_operation_confirm,
        ),
        (VS_RD_MOD_REQ, VS_RD_MOD_CNF, build_rd_mod_request(), parse_rd_mod_confirm),
    ]
    if not newer:
        attempts.reverse()

    for mmtype, expect, payload, parser in attempts:
        frame = sock.request(
            mac, mmtype, expect, mmv=0, payload=payload, timeout=timeout
        )
        if frame is None:
            LOG.debug("%s did not answer 0x%04x", mac, mmtype)
            continue
        try:
            identity = parser(frame)
        except MMEError as exc:
            LOG.info("%s: could not read PIB via 0x%04x: %s", mac, mmtype, exc)
            continue
        LOG.debug(
            "%s identity: name=%r model=%r network=%r",
            mac,
            identity.user,
            identity.manufacturer,
            identity.network,
        )
        return identity
    LOG.info("no friendly name available from %s", mac)
    return None


def _network_view(sock, mac: str, timeout=None) -> Optional[NetworkInfo]:
    frame = sock.request_both_mmv(
        mac, VS_NW_INFO_REQ, VS_NW_INFO_CNF, timeout=timeout
    )
    if frame is None:
        LOG.info("no VS_NW_INFO answer from %s", mac)
        return None
    try:
        return parse_network_info(frame)
    except MMEError as exc:
        LOG.warning("%s sent an unparsable VS_NW_INFO confirm: %s", mac, exc)
        return None


def find_local(sock, duration: float = 1.2) -> List[Version]:
    """Identify adapters on our own Ethernet segment."""
    attempts = [
        (LOCALCAST, MMV_AV_1_1),
        (LOCALCAST, MMV_AV_1_0),
        (BROADCAST, MMV_AV_1_1),
        (BROADCAST, MMV_AV_1_0),
    ]
    found: Dict[str, Version] = {}
    for dst, mmv in attempts:
        frames = sock.collect(
            dst, VS_SW_VER_REQ, VS_SW_VER_CNF, mmv=mmv, duration=duration
        )
        for frame in frames:
            if frame.src in found:
                continue
            try:
                found[frame.src] = parse_version(frame)
            except MMEError as exc:
                LOG.warning("%s: %s", frame.src, exc)
        if found:
            LOG.info(
                "%d local adapter(s) via %s (mmv=%d): %s",
                len(found),
                "LOCALCAST" if dst == LOCALCAST else "broadcast",
                mmv,
                ", ".join(sorted(found)),
            )
            break
    if not found:
        LOG.info("no adapter answered on %s", sock.iface)
    return list(found.values())


def discover(
    sock,
    probe_remote: bool = True,
    duration: float = 1.2,
    read_names: bool = True,
) -> Topology:
    """Run a full discovery pass on an open socket.

    :param probe_remote: query each remote adapter directly. Without it only
        the local adapter's star-shaped view is collected, which halves the
        traffic but cannot cross-check any rate.
    :param read_names: also read each adapter's PIB for its friendly name.
    """
    topo = Topology(iface=sock.iface)

    for version in find_local(sock):
        adapter = topo._adapter(version.mac)
        adapter.local = True
        adapter.responsive = True
        adapter.version = version
        adapter.mmv = version.mmv
        topo.local_macs.append(version.mac)
        if read_names:
            adapter.identity = _read_identity(sock, version.mac, version.device_id)

    if not topo.local_macs:
        topo.warnings.append(
            f"No powerline adapter answered on {sock.iface}. Check that the "
            "interface is cabled to an adapter and that nothing is filtering "
            "EtherType 0x88E1."
        )
        return topo

    # Stage 1: each local adapter's view names the rest of the network.
    for mac in topo.local_macs:
        view = _network_view(sock, mac)
        if view is None:
            topo.warnings.append(f"local adapter {mac} did not report network info")
            continue
        topo.views[mac] = view
        _absorb(topo, view)

    if not probe_remote:
        return topo

    # Stage 2: ask every remote adapter for its own view.
    remotes = [m for m in topo.adapters if m not in topo.local_macs]
    LOG.info("probing %d remote adapter(s)", len(remotes))
    for mac in remotes:
        version = _identify(sock, mac)
        adapter = topo._adapter(mac)
        if version is not None:
            adapter.version = version
            adapter.responsive = True
            adapter.mmv = version.mmv
        if read_names and version is not None:
            adapter.identity = _read_identity(sock, mac, version.device_id)
        view = _network_view(sock, mac)
        if view is None:
            if version is None:
                topo.warnings.append(
                    f"{mac} is in the network but did not answer management "
                    "messages (older firmware, or relaying is disabled)"
                )
            continue
        adapter.responsive = True
        topo.views[mac] = view
        _absorb(topo, view)

    return topo


def _absorb(topo: Topology, view: NetworkInfo) -> None:
    """Record the adapters named in one VS_NW_INFO view."""
    reporter = topo._adapter(view.reporter)
    reporter.responsive = True
    if reporter.mmv is None:
        reporter.mmv = view.mmv
    for net in view.networks:
        reporter.tei = reporter.tei if reporter.tei is not None else net.tei
        reporter.role = reporter.role or net.role_name
        if net.cco_mac and net.cco_mac != "00:00:00:00:00:00":
            cco = topo._adapter(net.cco_mac)
            cco.role = cco.role or "central coordinator"
            if cco.tei is None:
                cco.tei = net.cco_tei
        for sta in net.stations:
            adapter = topo._adapter(sta.mac)
            if adapter.tei is None:
                adapter.tei = sta.tei
            if sta.has_bridge and not adapter.bda:
                adapter.bda = sta.bda
