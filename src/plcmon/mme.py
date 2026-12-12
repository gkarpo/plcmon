"""Encode and decode HomePlug AV management message (MME) frames.

Frame layout, from open-plc-utils ``mme/mme.h``::

    ethernet_hdr   ODA[6] OSA[6] MTYPE[2]           offsets 0..13
    qualcomm_hdr   MMV MMTYPE[2] OUI[3]             offsets 14..19   (MMV = 0)
    qualcomm_fmi   MMV MMTYPE[2] FMSN FMID OUI[3]   offsets 14..21   (MMV >= 1)

So the vendor payload starts at offset 20 for MMV=0 and offset 22 for MMV>=1.
MMTYPE is little-endian on the wire (HomePlug AV transmits it LSB first),
whereas the EtherType is big-endian like every other Ethernet frame.
"""

import struct
from dataclasses import dataclass

from .constants import (
    ETHERTYPE_HOMEPLUG,
    MIN_ETHERNET_FRAME,
    MMV_AV_1_0,
    MMV_AV_1_1,
    QUALCOMM_OUI,
)

ETHERNET_HDR_LEN = 14
#: Vendor-specific MME header length, indexed by whether MMV is 0.
QUALCOMM_HDR_LEN = 6
QUALCOMM_FMI_LEN = 8


class MMEError(ValueError):
    """A frame could not be parsed as a HomePlug MME."""


def parse_mac(text) -> bytes:
    """Accept ``aa:bb:cc:dd:ee:ff``, ``aa-bb-...`` or ``aabbccddeeff``."""
    if isinstance(text, (bytes, bytearray)):
        if len(text) != 6:
            raise MMEError(f"MAC address must be 6 bytes, got {len(text)}")
        return bytes(text)
    cleaned = str(text).strip().replace(":", "").replace("-", "").replace(".", "")
    if len(cleaned) != 12:
        raise MMEError(f"not a MAC address: {text!r}")
    try:
        return bytes.fromhex(cleaned)
    except ValueError as exc:
        raise MMEError(f"not a MAC address: {text!r}") from exc


def format_mac(raw: bytes) -> str:
    return ":".join(f"{b:02x}" for b in raw)


def header_len(mmv: int) -> int:
    return QUALCOMM_HDR_LEN if mmv == MMV_AV_1_0 else QUALCOMM_FMI_LEN


@dataclass
class MMEFrame:
    """A decoded management message."""

    dst: str
    src: str
    mmv: int
    mmtype: int
    oui: bytes
    payload: bytes
    fmsn: int = 0
    fmid: int = 0

    @property
    def is_qualcomm(self) -> bool:
        return self.oui == QUALCOMM_OUI

    @property
    def mmtype_base(self) -> int:
        """MMTYPE with the request/confirm/indicate bits masked off."""
        return self.mmtype & ~0x0003

    def __str__(self) -> str:
        return (
            f"MME {self.src} -> {self.dst} mmv={self.mmv} "
            f"mmtype=0x{self.mmtype:04x} len={len(self.payload)}"
        )


def build_frame(
    dst,
    src,
    mmtype: int,
    mmv: int = MMV_AV_1_1,
    payload: bytes = b"",
    fmsn: int = 0,
    fmid: int = 0,
    oui: bytes = QUALCOMM_OUI,
    pad: bool = True,
) -> bytes:
    """Build a complete Ethernet frame carrying a vendor-specific MME."""
    frame = bytearray()
    frame += parse_mac(dst)
    frame += parse_mac(src)
    frame += struct.pack("!H", ETHERTYPE_HOMEPLUG)
    frame += struct.pack("<BH", mmv & 0xFF, mmtype & 0xFFFF)
    if mmv != MMV_AV_1_0:
        frame += bytes((fmsn & 0xFF, fmid & 0xFF))
    frame += oui
    frame += payload
    if pad and len(frame) < MIN_ETHERNET_FRAME:
        frame += b"\x00" * (MIN_ETHERNET_FRAME - len(frame))
    return bytes(frame)


def parse_frame(raw: bytes) -> MMEFrame:
    """Decode a received Ethernet frame into an :class:`MMEFrame`.

    :raises MMEError: if the frame is too short, is not HomePlug, or declares
        a header longer than the data received.
    """
    if len(raw) < ETHERNET_HDR_LEN + QUALCOMM_HDR_LEN:
        raise MMEError(f"frame too short: {len(raw)} bytes")
    (ethertype,) = struct.unpack_from("!H", raw, 12)
    if ethertype != ETHERTYPE_HOMEPLUG:
        raise MMEError(f"not HomePlug: ethertype 0x{ethertype:04x}")

    mmv = raw[ETHERNET_HDR_LEN]
    (mmtype,) = struct.unpack_from("<H", raw, ETHERNET_HDR_LEN + 1)
    offset = ETHERNET_HDR_LEN + 3
    fmsn = fmid = 0
    if mmv != MMV_AV_1_0:
        if len(raw) < ETHERNET_HDR_LEN + QUALCOMM_FMI_LEN:
            raise MMEError(f"frame too short for MMV={mmv}: {len(raw)} bytes")
        fmsn, fmid = raw[offset], raw[offset + 1]
        offset += 2
    oui = bytes(raw[offset : offset + 3])
    offset += 3

    return MMEFrame(
        dst=format_mac(raw[0:6]),
        src=format_mac(raw[6:12]),
        mmv=mmv,
        mmtype=mmtype,
        oui=oui,
        payload=bytes(raw[offset:]),
        fmsn=fmsn,
        fmid=fmid,
    )
