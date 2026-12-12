"""Decode VS_SW_VER confirms (firmware version and chipset identity).

Layout from open-plc-utils ``plc/VersionInfo1.c``, payload-relative::

    MSTATUS(1) MDEVICEID(1) MVERLENGTH(1) MVERSION[...]

Devices do not reliably NUL-terminate MVERSION, and open-plc-utils itself just
prints the buffer with ``%s``. We honour MVERLENGTH when it is plausible and
fall back to cutting at the first NUL, so a chatty firmware cannot leak
trailing garbage into the output.
"""

from dataclasses import dataclass
from typing import Optional

from .constants import DEVICE_IDS
from .logconf import get_logger
from .mme import MMEError

LOG = get_logger("swver")


@dataclass
class Version:
    """Identity of a single adapter."""

    mac: str
    status: int
    device_id: int
    firmware: str
    mmv: int

    @property
    def ok(self) -> bool:
        """MSTATUS is zero on success."""
        return self.status == 0

    @property
    def chipset(self) -> str:
        return DEVICE_IDS.get(self.device_id, f"id 0x{self.device_id:02x}")

    @property
    def vendor_hint(self) -> Optional[str]:
        """devolo firmware strings carry the vendor and model in plain text."""
        text = self.firmware.lower()
        for name in ("devolo", "dlan", "d-link", "netgear", "tp-link", "zyxel"):
            if name in text:
                return name
        return None


def _clean(raw: bytes, declared: int) -> str:
    if 0 < declared <= len(raw):
        raw = raw[:declared]
    cut = raw.find(b"\x00")
    if cut >= 0:
        raw = raw[:cut]
    return raw.decode("ascii", errors="replace").strip()


def parse_version(frame) -> Version:
    """Decode a VS_SW_VER confirm."""
    payload = frame.payload
    if len(payload) < 3:
        raise MMEError(f"VS_SW_VER confirm too short: {len(payload)} bytes")
    status, device_id, declared = payload[0], payload[1], payload[2]
    firmware = _clean(payload[3:], declared)
    version = Version(
        mac=frame.src,
        status=status,
        device_id=device_id,
        firmware=firmware,
        mmv=frame.mmv,
    )
    if not version.ok:
        LOG.warning(
            "%s returned MSTATUS=0x%02x for VS_SW_VER", version.mac, version.status
        )
    LOG.debug("%s: %s %s", version.mac, version.chipset, version.firmware)
    return version
