"""Read adapter identity strings (the friendly names) out of the PIB.

The name you set in devolo Cockpit is stored on the adapter itself, not in
Cockpit's database, as the "user HFID" (Human-Friendly Identifier) inside the
adapter's Parameter Information Block. There is no dedicated message to fetch
it -- the PIB is read as a memory module and the strings are sliced out at
fixed offsets.

Three HFIDs live there, each ``PIB_HFID_LEN`` bytes:

* ``MFG`` -- manufacturer identifier, set in the factory (model name).
* ``USR`` -- the user-assigned name. **This is what Cockpit shows.**
* ``NET`` -- the name of the powerline network.

Layout from open-plc-utils ``pib/pib.h`` (``struct simple_pib``)::

    PIBVERSION  uint16   @0     CHECKSUM  uint32  @8
    RESERVED1   uint16   @2     MAC[6]            @12
    PIBLENGTH   uint16   @4     DAK[16]           @18
    RESERVED2   uint16   @6     RESERVED3 uint16  @34
    MFG[64]              @36
    NMK[16]              @100
    USR[64]              @116
    NET[64]              @180

The USR offset checks out two ways: directly from ``simple_pib``, and via the
versioned PIBs, where a 12-byte ``VersionHeader`` precedes a
``LocalDeviceConfig`` whose USR sits at 104 (6+16+2+64+16) -- 12+104 = 116.
"""

import struct
from dataclasses import dataclass
from typing import Optional

from .constants import (
    NVM_CHAIN_END,
    NVM_HEADER2_SIZE,
    NVM_IMAGE_PIB,
    PLC_MODULE_SIZE,
    PLC_MODULEID_PARAMETERS,
    VS_MODULE_PIB,
)
from .logconf import get_logger
from .mme import MMEError

LOG = get_logger("pib")

PIB_HFID_LEN = 64

PIB_OFFSET_MFG = 36
PIB_OFFSET_NMK = 100
PIB_OFFSET_USR = 116
PIB_OFFSET_NET = 180

#: Bytes of PIB needed to reach the end of the NET field.
PIB_IDENTITY_BYTES = PIB_OFFSET_NET + PIB_HFID_LEN  # 244

#: VS_RD_MOD request: MODULEID, RESERVED, MLENGTH, MOFFSET, DAK[16].
_RD_MOD_REQUEST = struct.Struct("<BBHI16s")
#: VS_RD_MOD confirm prefix: MSTATUS, RESERVED1[3], MODULEID, RESERVED2,
#: MLENGTH, MOFFSET, MCHKSUM -- then the module data.
_RD_MOD_CONFIRM = struct.Struct("<B3sBBHII")
assert _RD_MOD_CONFIRM.size == 16


@dataclass
class Identity:
    """The three HFID strings read from one adapter's PIB."""

    mac: str
    #: Factory-set model/vendor string.
    manufacturer: str = ""
    #: User-assigned name -- what devolo Cockpit displays.
    user: str = ""
    #: Powerline network name.
    network: str = ""

    @property
    def friendly(self) -> Optional[str]:
        """Best human label: the user's own name, else the factory string."""
        return self.user or self.manufacturer or None

    @property
    def named_by_user(self) -> bool:
        return bool(self.user)


def build_rd_mod_request(length: int = PIB_IDENTITY_BYTES, offset: int = 0) -> bytes:
    """Build the VS_RD_MOD payload asking for the start of the PIB.

    The DAK field is left zeroed: reading the PIB is not a privileged
    operation, and open-plc-utils sends it empty for a plain read too.
    """
    return _RD_MOD_REQUEST.pack(VS_MODULE_PIB, 0, length, offset, b"\x00" * 16)


def decode_hfid(raw: bytes) -> str:
    """Decode one fixed-width HFID field.

    The adapter is not obliged to terminate the string, so it is cut at the
    first NUL and bounded by the field width. Names can contain non-ASCII
    (umlauts are common), and firmware is inconsistent about the encoding, so
    UTF-8 is tried first and Latin-1 used as the fallback -- Latin-1 cannot
    fail, which keeps a mis-encoded name readable instead of blanking it.
    """
    field = raw[:PIB_HFID_LEN]
    cut = field.find(b"\x00")
    if cut >= 0:
        field = field[:cut]
    field = field.rstrip(b"\xff \t\r\n\x00")
    if not field:
        return ""
    try:
        text = field.decode("utf-8")
    except UnicodeDecodeError:
        text = field.decode("latin-1")
    return text.strip()


def parse_pib_identity(mac: str, pib: bytes) -> Identity:
    """Slice the three HFIDs out of a PIB image starting at PIB offset 0."""
    if len(pib) < PIB_IDENTITY_BYTES:
        raise MMEError(
            f"PIB image too short for the HFID fields: got {len(pib)} bytes, "
            f"need {PIB_IDENTITY_BYTES}"
        )
    return Identity(
        mac=mac,
        manufacturer=decode_hfid(pib[PIB_OFFSET_MFG:]),
        user=decode_hfid(pib[PIB_OFFSET_USR:]),
        network=decode_hfid(pib[PIB_OFFSET_NET:]),
    )


def parse_rd_mod_confirm(frame) -> Identity:
    """Decode a VS_RD_MOD confirm carrying the head of the PIB."""
    payload = frame.payload
    if len(payload) < _RD_MOD_CONFIRM.size:
        raise MMEError(f"VS_RD_MOD confirm too short: {len(payload)} bytes")
    status, _res1, module_id, _res2, mlength, moffset, _chksum = (
        _RD_MOD_CONFIRM.unpack_from(payload, 0)
    )
    if status:
        raise MMEError(
            f"{frame.src} refused the PIB read (MSTATUS=0x{status:02x}); "
            "firmware may require a device password for module reads"
        )
    if moffset != 0:
        raise MMEError(f"unexpected PIB offset {moffset} in reply")
    data = payload[_RD_MOD_CONFIRM.size :]
    if mlength and mlength <= len(data):
        data = data[:mlength]
    LOG.debug(
        "%s returned %d PIB byte(s) (module 0x%02x)", frame.src, len(data), module_id
    )
    return parse_pib_identity(frame.src, data)


# --- VS_MODULE_OPERATION path (QCA7420 and later) --------------------------
#
# Newer firmware does not answer VS_RD_MOD. The parameter module is fetched
# whole instead, and it arrives as a chain of NVM images: a 96-byte
# nvm_header2, its body, the next header, and so on. The PIB is whichever
# image declares ImageType == NVM_IMAGE_PIB, so finding it means walking the
# chain rather than skipping a fixed number of bytes.

#: RESERVED, NUM_OP_DATA, then MODULE_SPEC: MOD_OP, MOD_OP_DATA_LEN,
#: MOD_OP_RSVD, MODULE_ID, MODULE_SUB_ID, MODULE_LENGTH, MODULE_OFFSET.
_MODOP_REQUEST = struct.Struct("<IBHHIHHHI")
#: Confirm prefix: MSTATUS, ERR_REC_CODE, RESERVED, NUM_OP_DATA, MODULE_SPEC.
_MODOP_CONFIRM = struct.Struct("<HHIB18s")
assert _MODOP_CONFIRM.size == 27

_MODULE_SPEC_LEN = 18

#: nvm_header2 fields we need; the struct is 96 bytes in total.
_NVM_MAJOR = 0
_NVM_MINOR = 2
_NVM_IMAGE_LENGTH = 16
_NVM_NEXT_HEADER = 28
_NVM_PREV_HEADER = 32
_NVM_IMAGE_TYPE = 36

#: A malformed chain must not spin; real devices carry a handful of images.
_MAX_CHAIN = 32


def build_module_operation_request(
    length: int = PLC_MODULE_SIZE, offset: int = 0
) -> bytes:
    """Build the VS_MODULE_OPERATION payload reading the parameter module."""
    return _MODOP_REQUEST.pack(
        0,  # RESERVED
        1,  # NUM_OP_DATA
        0,  # MOD_OP: 0 selects a read
        _MODULE_SPEC_LEN,  # MOD_OP_DATA_LEN
        0,  # MOD_OP_RSVD
        PLC_MODULEID_PARAMETERS,
        0,  # MODULE_SUB_ID
        length,
        offset,
    )


def find_pib_in_nvm_chain(data: bytes) -> bytes:
    """Walk the NVM image chain and return the PIB image body.

    :raises MMEError: if the chain is malformed or contains no PIB image.
    """
    origin = NVM_CHAIN_END
    offset = 0
    for _ in range(_MAX_CHAIN):
        if offset + NVM_HEADER2_SIZE > len(data):
            raise MMEError(
                f"NVM chain runs past the data returned ({len(data)} bytes)"
            )
        header = data[offset : offset + NVM_HEADER2_SIZE]
        (major,) = struct.unpack_from("<H", header, _NVM_MAJOR)
        (minor,) = struct.unpack_from("<H", header, _NVM_MINOR)
        if (major, minor) != (1, 1):
            raise MMEError(f"unsupported NVM header version {major}.{minor}")
        (prev_header,) = struct.unpack_from("<I", header, _NVM_PREV_HEADER)
        if prev_header != origin:
            raise MMEError(
                f"NVM chain broken: header at {offset} points back to "
                f"{prev_header:#x}, expected {origin:#x}"
            )
        (image_length,) = struct.unpack_from("<I", header, _NVM_IMAGE_LENGTH)
        (image_type,) = struct.unpack_from("<I", header, _NVM_IMAGE_TYPE)
        (next_header,) = struct.unpack_from("<I", header, _NVM_NEXT_HEADER)

        body = offset + NVM_HEADER2_SIZE
        if image_type == NVM_IMAGE_PIB:
            LOG.debug("found PIB image at offset %d, %d bytes", body, image_length)
            end = body + image_length if image_length else len(data)
            return data[body : min(end, len(data))]

        origin = offset
        offset = body + image_length
        if next_header == NVM_CHAIN_END:
            break
    raise MMEError(
        "no PIB image in the parameter module; it may lie beyond the "
        f"{PLC_MODULE_SIZE} bytes a single read returns"
    )


def parse_module_operation_confirm(frame) -> Identity:
    """Decode a VS_MODULE_OPERATION confirm and pull the HFIDs from its PIB."""
    payload = frame.payload
    if len(payload) < _MODOP_CONFIRM.size:
        raise MMEError(
            f"VS_MODULE_OPERATION confirm too short: {len(payload)} bytes"
        )
    status, err_code, _res, num_op, _spec = _MODOP_CONFIRM.unpack_from(payload, 0)
    if status:
        raise MMEError(
            f"{frame.src} refused the module read (MSTATUS=0x{status:04x}, "
            f"error record 0x{err_code:04x})"
        )
    if not num_op:
        raise MMEError(f"{frame.src} returned no module data")
    module_data = payload[_MODOP_CONFIRM.size :]
    LOG.debug("%s returned %d module byte(s)", frame.src, len(module_data))
    return parse_pib_identity(frame.src, find_pib_in_nvm_chain(module_data))
