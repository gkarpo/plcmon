"""Raw Ethernet transport for HomePlug management messages.

Adapters in bridge mode have no IP address, so the only way to reach them is an
``AF_PACKET`` socket bound to the interface they hang off. The kernel protocol
filter is set to 0x88E1 so we only ever see HomePlug traffic.

Addressing:

* ``LOCALCAST`` (00:b0:52:00:00:01) reaches only the directly attached adapter.
* A remote adapter's own MAC is reached by unicast: the local adapter relays
  the management frame across the powerline. This is what makes a full
  pairwise rate matrix possible -- every adapter can be asked for its own view.
"""

import errno
import logging
import select
import socket
import sys
import time
from pathlib import Path
from typing import Iterable, List, Optional

from .constants import (
    ETHERTYPE_HOMEPLUG,
    MMV_AV_1_0,
    MMV_AV_1_1,
    VS_NW_INFO,
    VS_SW_VER,
)
from .logconf import FRAMES, get_logger, hexdump
from .mme import (
    ETHERNET_HDR_LEN,
    MMEError,
    build_frame,
    format_mac,
    header_len,
    parse_frame,
    parse_mac,
)

LOG = get_logger("transport")

SYS_NET = Path("/sys/class/net")

#: Messages whose payload is safe to write to a log. This is an allowlist
#: because module reads return the PIB, which holds the network key (NMK) and
#: device key (DAK), and other tools' key-setting frames can arrive here too.
_LOGGABLE_PAYLOADS = frozenset({VS_SW_VER, VS_NW_INFO})


class TransportError(Exception):
    """A socket could not be opened or used."""


class CapabilityError(TransportError):
    """The process lacks CAP_NET_RAW."""


def _capability_help() -> str:
    """Explain how to get CAP_NET_RAW, correctly for this interpreter.

    A venv's bin/python3 is normally a symlink to the system interpreter, and
    setcap follows symlinks -- so the obvious advice would silently grant the
    capability to every Python program on the machine.
    """
    exe = Path(sys.executable)
    try:
        real = exe.resolve()
    except OSError:
        real = exe
    lines = [
        "opening a raw socket needs CAP_NET_RAW (adapters in bridge mode have "
        "no IP address, so there is no unprivileged path to them).",
        "",
        "Run it as root:",
        f"    sudo {exe} -m plcmon ...",
    ]
    if real == exe:
        lines += [
            "",
            "Or grant the capability once to this interpreter:",
            f"    sudo setcap cap_net_raw+ep {exe}",
        ]
    else:
        lines += [
            "",
            f"For a persistent non-root setup, note that {exe}",
            f"is a symlink to {real}, which is shared with other projects, and",
            "setcap follows symlinks. Copy the interpreter into this venv first so",
            "the capability stays confined to this tool:",
            f"    cp {real} {exe.parent / 'python-raw'}",
            f"    sudo setcap cap_net_raw+ep {exe.parent / 'python-raw'}",
            f"    {exe.parent / 'python-raw'} -m plcmon",
        ]
    return "\n".join(lines)


def interface_mac(iface: str) -> str:
    try:
        return (SYS_NET / iface / "address").read_text().strip().lower()
    except OSError as exc:
        raise TransportError(f"cannot read MAC address of {iface}: {exc}") from exc


def interface_state(iface: str) -> str:
    try:
        return (SYS_NET / iface / "operstate").read_text().strip()
    except OSError:
        return "unknown"


def is_virtual(iface: str) -> bool:
    """True for loopback, bridges, docker/veth and other software interfaces."""
    try:
        return "devices/virtual/" in str((SYS_NET / iface).resolve())
    except OSError:
        return True


def candidate_interfaces() -> List[str]:
    """Physical, up interfaces, best candidates first.

    A powerline adapter is a wired bridge, so wired interfaces are tried
    before wireless and software interfaces are skipped entirely.
    """
    found = []
    try:
        names = sorted(p.name for p in SYS_NET.iterdir())
    except OSError as exc:
        raise TransportError(f"cannot enumerate interfaces: {exc}") from exc
    for name in names:
        if name == "lo" or is_virtual(name):
            continue
        if interface_state(name) != "up":
            LOG.debug("skipping %s: operstate=%s", name, interface_state(name))
            continue
        wireless = (SYS_NET / name / "wireless").exists() or (
            SYS_NET / name / "phy80211"
        ).exists()
        found.append((1 if wireless else 0, name))
    ordered = [name for _, name in sorted(found)]
    LOG.debug("candidate interfaces: %s", ", ".join(ordered) or "(none)")
    return ordered


class HomePlugSocket:
    """A bound raw socket with request/response matching and retries."""

    def __init__(self, iface: str, timeout: float = 0.6, retries: int = 2):
        self.iface = iface
        self.timeout = timeout
        self.retries = retries
        self.mac = interface_mac(iface)
        self._sock = None

    def open(self) -> "HomePlugSocket":
        try:
            sock = socket.socket(
                socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETHERTYPE_HOMEPLUG)
            )
        except PermissionError as exc:
            raise CapabilityError(_capability_help()) from exc
        except OSError as exc:
            raise TransportError(f"cannot create raw socket: {exc}") from exc
        try:
            sock.bind((self.iface, 0))
        except OSError as exc:
            sock.close()
            raise TransportError(f"cannot bind to {self.iface}: {exc}") from exc
        sock.setblocking(False)
        self._sock = sock
        LOG.debug("bound raw socket to %s (%s)", self.iface, self.mac)
        return self

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc_info):
        self.close()
        return False

    # -- low level ---------------------------------------------------------

    def _drain(self) -> None:
        """Discard frames queued before a request, so replies cannot be stale."""
        dropped = 0
        while True:
            try:
                self._sock.recv(2048)
                dropped += 1
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                raise
        if dropped:
            LOG.debug("drained %d stale frame(s)", dropped)

    def send(self, dst: str, mmtype: int, mmv: int, payload: bytes = b"") -> None:
        frame = build_frame(dst, self.mac, mmtype, mmv=mmv, payload=payload)
        LOG.debug(
            "TX %s -> %s mmv=%d mmtype=0x%04x (%d bytes)",
            self.mac,
            dst,
            mmv,
            mmtype,
            len(frame),
        )
        _log_frame("TX", frame, mmtype, len(frame) - ETHERNET_HDR_LEN - header_len(mmv))
        try:
            self._sock.send(frame)
        except OSError as exc:
            raise TransportError(f"send on {self.iface} failed: {exc}") from exc

    def _receive_until(self, deadline: float, expect: Optional[int], src: Optional[str]):
        """Yield matching frames until ``deadline``."""
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                ready, _, _ = select.select([self._sock], [], [], remaining)
            except (OSError, ValueError):
                return
            if not ready:
                return
            try:
                raw = self._sock.recv(2048)
            except BlockingIOError:
                continue
            except OSError as exc:
                LOG.debug("recv error: %s", exc)
                return
            try:
                frame = parse_frame(raw)
            except MMEError as exc:
                LOG.debug("ignoring frame: %s", exc)
                continue
            LOG.debug(
                "RX %s mmv=%d mmtype=0x%04x (%d payload bytes)",
                frame.src,
                frame.mmv,
                frame.mmtype,
                len(frame.payload),
            )
            _log_frame("RX", raw, frame.mmtype, len(frame.payload))
            if frame.src == self.mac:
                continue  # our own frame looped back
            if expect is not None and frame.mmtype != expect:
                LOG.debug("mmtype 0x%04x != expected 0x%04x", frame.mmtype, expect)
                continue
            if src is not None and frame.src != src.lower():
                LOG.debug("reply from %s, wanted %s", frame.src, src)
                continue
            yield frame

    # -- request patterns --------------------------------------------------

    def request(
        self,
        dst: str,
        mmtype: int,
        expect: int,
        mmv: int = MMV_AV_1_1,
        payload: bytes = b"",
        match_src: bool = True,
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
    ):
        """Send a request to one adapter and return its first matching reply.

        Returns ``None`` if the adapter stayed silent after all retries.
        """
        timeout = self.timeout if timeout is None else timeout
        retries = self.retries if retries is None else retries
        dst_mac = format_mac(parse_mac(dst))
        src = dst_mac if (match_src and not _is_group(dst_mac)) else None
        for attempt in range(retries + 1):
            self._drain()
            self.send(dst_mac, mmtype, mmv, payload)
            for frame in self._receive_until(
                time.monotonic() + timeout, expect, src
            ):
                return frame
            if attempt < retries:
                LOG.debug(
                    "no reply from %s for 0x%04x (mmv=%d), retrying %d/%d",
                    dst_mac,
                    mmtype,
                    mmv,
                    attempt + 1,
                    retries,
                )
        return None

    def request_both_mmv(self, dst: str, mmtype: int, expect: int, **kwargs):
        """Try the AV2 header first, then the AV 1.0 header.

        Firmware answers only the version it speaks, and we cannot know which
        that is before the first successful exchange.
        """
        for mmv in (MMV_AV_1_1, MMV_AV_1_0):
            frame = self.request(dst, mmtype, expect, mmv=mmv, **kwargs)
            if frame is not None:
                return frame
        return None

    def collect(
        self,
        dst: str,
        mmtype: int,
        expect: int,
        mmv: int = MMV_AV_1_1,
        payload: bytes = b"",
        duration: float = 1.5,
    ):
        """Send one request and gather every reply within ``duration``.

        Used for group-addressed discovery, where several adapters answer.
        """
        self._drain()
        dst_mac = format_mac(parse_mac(dst))
        self.send(dst_mac, mmtype, mmv, payload)
        frames = {}
        for frame in self._receive_until(
            time.monotonic() + duration, expect, None
        ):
            frames.setdefault(frame.src, frame)
        return list(frames.values())


def _log_frame(direction: str, raw: bytes, mmtype: int, payload_len: int) -> None:
    """Hex-dump a frame at -vv, withholding any payload that may carry keys."""
    if not FRAMES.isEnabledFor(logging.DEBUG):
        return
    if mmtype & ~0x0003 in _LOGGABLE_PAYLOADS:
        FRAMES.debug("%s frame\n%s", direction, hexdump(raw))
        return
    FRAMES.debug(
        "%s frame (%d payload bytes withheld: may contain keys)\n%s",
        direction,
        payload_len,
        hexdump(raw[: len(raw) - payload_len]),
    )


def _is_group(mac: str) -> bool:
    """True for broadcast/multicast addresses, where the reply source differs."""
    first = int(mac.split(":")[0], 16)
    return bool(first & 0x01)
