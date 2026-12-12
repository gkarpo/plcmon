"""Protocol tests built on synthetic frames.

These assemble wire bytes by hand from the layouts documented in
open-plc-utils, then check that the decoders recover the original values.
That pins down the things most likely to be silently wrong: header offsets,
MMTYPE endianness, the MMV=0 vs MMV=1 payload split, and which of AVGTX /
AVGRX belongs to which direction.
"""

import contextlib
import io
import logging
import os
import socket
import stat
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from plcmon import matrix as matrix_mod
from plcmon.constants import (
    QUALCOMM_OUI,
    VS_NW_INFO_CNF,
    VS_NW_INFO_REQ,
    VS_SW_VER_CNF,
)
from plcmon.mme import MMEError, build_frame, format_mac, parse_frame, parse_mac
from plcmon.netinfo import parse_network_info
from plcmon.swver import parse_version

LOCAL = "aa:bb:cc:00:00:01"
PEER1 = "aa:bb:cc:00:00:02"
PEER2 = "aa:bb:cc:00:00:03"
HOST1 = "de:ad:be:ef:00:11"


def wrap(src, dst, mmv, mmtype, payload):
    """Assemble an Ethernet + vendor MME frame the way a device would."""
    head = parse_mac(dst) + parse_mac(src) + struct.pack("!H", 0x88E1)
    head += struct.pack("<BH", mmv, mmtype)
    if mmv != 0:
        head += b"\x00\x00"  # FMSN, FMID
    head += QUALCOMM_OUI
    return head + payload


def nw_info_v0(stations, role=2, cco=LOCAL, nid=b"\x01\x02\x03\x04\x05\x06\x07"):
    payload = bytes([1])  # NUMAVLNS
    payload += struct.pack(
        "<7sBBB6sBB", nid, 5, 1, role, parse_mac(cco), 1, len(stations)
    )
    for mac, tei, bda, tx, rx in stations:
        payload += struct.pack("<6sB6sBB", parse_mac(mac), tei, parse_mac(bda), tx, rx)
    return payload


def nw_info_v1(stations, role=2, cco=LOCAL, nid=b"\x01\x02\x03\x04\x05\x06\x07"):
    data = b"\x00" + bytes([1])  # Reserved, NUMAVLNS
    data += struct.pack(
        "<7s2sBB4sB6sB3sB5s",
        nid,
        b"\x00\x00",
        5,
        1,
        b"\x00" * 4,
        role,
        parse_mac(cco),
        1,
        b"\x00" * 3,
        len(stations),
        b"\x00" * 5,
    )
    for mac, tei, bda, tx, rx in stations:
        data += struct.pack(
            "<6sB3s6sHBBHH",
            parse_mac(mac),
            tei,
            b"\x00" * 3,
            parse_mac(bda),
            tx,
            0x10,  # COUPLING: tx primary (low nibble), rx alternate (high)
            0,
            rx,
            0,
        )
    return struct.pack("<BBH", 1, 0, len(data)) + data


class TestFraming(unittest.TestCase):
    def test_header_offsets_mmv0(self):
        frame = build_frame(PEER1, LOCAL, 0xA038, mmv=0, payload=b"\xde\xad")
        self.assertEqual(frame[0:6], parse_mac(PEER1))
        self.assertEqual(frame[6:12], parse_mac(LOCAL))
        self.assertEqual(frame[12:14], b"\x88\xe1", "EtherType must be big-endian")
        self.assertEqual(frame[14], 0x00, "MMV byte")
        self.assertEqual(frame[15:17], b"\x38\xa0", "MMTYPE must be little-endian")
        self.assertEqual(frame[17:20], b"\x00\xb0\x52", "Qualcomm OUI at 17..19")
        self.assertEqual(frame[20:22], b"\xde\xad", "payload starts at offset 20")

    def test_header_offsets_mmv1(self):
        frame = build_frame(PEER1, LOCAL, 0xA038, mmv=1, payload=b"\xde\xad")
        self.assertEqual(frame[14], 0x01)
        self.assertEqual(frame[15:17], b"\x38\xa0")
        self.assertEqual(frame[17:19], b"\x00\x00", "FMSN, FMID")
        self.assertEqual(frame[19:22], b"\x00\xb0\x52", "OUI shifted by FMI")
        self.assertEqual(frame[22:24], b"\xde\xad", "payload starts at offset 22")

    def test_min_frame_padding(self):
        self.assertEqual(len(build_frame(PEER1, LOCAL, 0xA038, mmv=1)), 60)

    def test_round_trip(self):
        raw = build_frame(PEER1, LOCAL, VS_NW_INFO_REQ, mmv=1, payload=b"abc")
        frame = parse_frame(raw)
        self.assertEqual(frame.dst, PEER1)
        self.assertEqual(frame.src, LOCAL)
        self.assertEqual(frame.mmtype, VS_NW_INFO_REQ)
        self.assertEqual(frame.mmv, 1)
        self.assertTrue(frame.is_qualcomm)
        self.assertEqual(frame.mmtype_base, 0xA038)
        self.assertTrue(frame.payload.startswith(b"abc"))

    def test_rejects_other_ethertype(self):
        raw = bytearray(build_frame(PEER1, LOCAL, 0xA038, mmv=1))
        raw[12:14] = b"\x08\x00"
        with self.assertRaises(MMEError):
            parse_frame(bytes(raw))

    def test_rejects_short_frame(self):
        with self.assertRaises(MMEError):
            parse_frame(b"\x00" * 10)

    def test_mac_parsing_forms(self):
        for text in ("aa:bb:cc:00:00:02", "AA-BB-CC-00-00-02", "aabbcc000002"):
            self.assertEqual(format_mac(parse_mac(text)), PEER1)
        with self.assertRaises(MMEError):
            parse_mac("nope")


class TestNetworkInfoV0(unittest.TestCase):
    def setUp(self):
        payload = nw_info_v0(
            [
                (PEER1, 2, HOST1, 95, 88),
                (PEER2, 3, "00:00:00:00:00:00", 41, 150),
            ]
        )
        self.info = parse_network_info(
            parse_frame(wrap(LOCAL, PEER1, 0, VS_NW_INFO_CNF, payload))
        )

    def test_reporter_and_shape(self):
        self.assertEqual(self.info.reporter, LOCAL)
        self.assertEqual(self.info.mmv, 0)
        self.assertEqual(len(self.info.networks), 1)
        self.assertEqual(len(self.info.stations), 2)

    def test_network_fields(self):
        net = self.info.networks[0]
        self.assertEqual(net.snid, 5)
        self.assertEqual(net.tei, 1)
        self.assertEqual(net.role_name, "central coordinator")
        self.assertEqual(net.cco_mac, LOCAL)
        self.assertEqual(net.nid_hex, "01:02:03:04:05:06:07")

    def test_rates_and_direction(self):
        sta = self.info.station(PEER1)
        self.assertEqual(sta.tei, 2)
        self.assertEqual(sta.tx_mbps, 95, "AVGTX is reporter -> station")
        self.assertEqual(sta.rx_mbps, 88, "AVGRX is station -> reporter")
        self.assertEqual(sta.bda, HOST1)
        self.assertTrue(sta.has_bridge)

    def test_absent_bridge(self):
        self.assertFalse(self.info.station(PEER2).has_bridge)

    def test_truncated_payload_raises(self):
        payload = nw_info_v0([(PEER1, 2, HOST1, 95, 88)])[:-4]
        with self.assertRaises(MMEError):
            parse_network_info(parse_frame(wrap(LOCAL, PEER1, 0, VS_NW_INFO_CNF, payload)))


class TestNetworkInfoV1(unittest.TestCase):
    def setUp(self):
        payload = nw_info_v1([(PEER1, 2, HOST1, 640, 598), (PEER2, 3, HOST1, 310, 1024)])
        self.info = parse_network_info(
            parse_frame(wrap(LOCAL, PEER1, 1, VS_NW_INFO_CNF, payload))
        )

    def test_shape(self):
        self.assertEqual(self.info.mmv, 1)
        self.assertEqual(len(self.info.stations), 2)

    def test_wide_rates(self):
        sta = self.info.station(PEER1)
        self.assertEqual(sta.tx_mbps, 640, "16-bit little-endian AVGTX")
        self.assertEqual(sta.rx_mbps, 598)
        self.assertEqual(self.info.station(PEER2).rx_mbps, 1024, "must exceed 8-bit range")

    def test_coupling_nibbles(self):
        sta = self.info.station(PEER1)
        self.assertEqual(sta.coupling_tx, "primary", "low nibble is TX")
        self.assertEqual(sta.coupling_rx, "alternate", "high nibble is RX")

    def test_data_len_mismatch_is_tolerated(self):
        payload = bytearray(nw_info_v1([(PEER1, 2, HOST1, 500, 400)]))
        struct.pack_into("<H", payload, 2, 9999)  # implausible DATA_LEN
        info = parse_network_info(
            parse_frame(wrap(LOCAL, PEER1, 1, VS_NW_INFO_CNF, bytes(payload)))
        )
        self.assertEqual(info.station(PEER1).tx_mbps, 500)


class TestVersion(unittest.TestCase):
    def test_parses_firmware_and_chipset(self):
        text = b"INT6400-MAC-5-2-5534-00-4426-20120623-FINAL-B\x00\xff\xff"
        payload = bytes([0, 0x03, 45]) + text
        version = parse_version(parse_frame(wrap(PEER1, LOCAL, 0, VS_SW_VER_CNF, payload)))
        self.assertTrue(version.ok)
        self.assertEqual(version.chipset, "INT6400-A0")
        self.assertEqual(version.firmware, "INT6400-MAC-5-2-5534-00-4426-20120623-FINAL-B")
        self.assertEqual(version.mac, PEER1)

    def test_vendor_hint_from_devolo_firmware(self):
        text = b"INT6400-MAC-5-2-devolo-dLAN-200-AVplus\x00"
        payload = bytes([0, 0x03, len(text) - 1]) + text
        version = parse_version(parse_frame(wrap(PEER1, LOCAL, 0, VS_SW_VER_CNF, payload)))
        self.assertEqual(version.vendor_hint, "devolo")

    def test_unterminated_string_is_cut_at_declared_length(self):
        payload = bytes([0, 0x20, 4]) + b"ABCD" + b"\x41" * 40
        version = parse_version(parse_frame(wrap(PEER1, LOCAL, 0, VS_SW_VER_CNF, payload)))
        self.assertEqual(version.firmware, "ABCD")
        self.assertEqual(version.chipset, "QCA7420-A0")

    def test_unknown_chipset_id_is_reported_numerically(self):
        payload = bytes([0, 0x7E, 2]) + b"xx\x00"
        version = parse_version(parse_frame(wrap(PEER1, LOCAL, 0, VS_SW_VER_CNF, payload)))
        self.assertEqual(version.chipset, "id 0x7e")

    def test_failure_status(self):
        payload = bytes([1, 0x03, 0]) + b"\x00"
        version = parse_version(parse_frame(wrap(PEER1, LOCAL, 0, VS_SW_VER_CNF, payload)))
        self.assertFalse(version.ok)

    def test_short_confirm_raises(self):
        with self.assertRaises(MMEError):
            parse_version(parse_frame(wrap(PEER1, LOCAL, 0, VS_SW_VER_CNF, b"\x00")))


class TestMatrix(unittest.TestCase):
    def views(self):
        """Three adapters, each reporting its own view, with one disagreement."""
        local = parse_network_info(
            parse_frame(
                wrap(
                    LOCAL,
                    PEER1,
                    1,
                    VS_NW_INFO_CNF,
                    nw_info_v1([(PEER1, 2, HOST1, 300, 280), (PEER2, 3, HOST1, 120, 110)]),
                )
            )
        )
        peer1 = parse_network_info(
            parse_frame(
                wrap(
                    PEER1,
                    LOCAL,
                    1,
                    VS_NW_INFO_CNF,
                    # PEER1 says it transmits 275 to LOCAL; LOCAL said it
                    # receives 280. A 5 Mbps disagreement.
                    nw_info_v1([(LOCAL, 1, HOST1, 275, 305), (PEER2, 3, HOST1, 90, 95)]),
                )
            )
        )
        return {LOCAL: local, PEER1: peer1}

    def test_prefers_transmitter_reading(self):
        m = matrix_mod.build(self.views())
        direction = m.get(PEER1, LOCAL)
        self.assertEqual(direction.mbps, 275, "PEER1's own AVGTX wins over LOCAL's AVGRX")
        self.assertTrue(direction.cross_checked)
        self.assertEqual(direction.spread, 5)

    def test_both_directions_differ(self):
        m = matrix_mod.build(self.views())
        self.assertEqual(m.rate(LOCAL, PEER1), 300)
        self.assertEqual(m.rate(PEER1, LOCAL), 275)

    def test_one_sided_pair_is_not_cross_checked(self):
        m = matrix_mod.build(self.views())
        # Neither LOCAL nor PEER1 is PEER2, so PEER2's own figures are absent.
        direction = m.get(PEER2, LOCAL)
        self.assertEqual(direction.mbps, 110, "falls back to the receiver's AVGRX")
        self.assertFalse(any(o.from_transmitter for o in direction.observations))

    def test_pairs_cover_every_combination(self):
        m = matrix_mod.build(self.views())
        self.assertEqual(len(m.nodes), 3)
        self.assertEqual(len(m.pairs()), 3)

    def test_provenance_is_recorded(self):
        m = matrix_mod.build(self.views())
        reporters = {o.reporter for o in m.get(LOCAL, PEER1).observations}
        self.assertEqual(reporters, {LOCAL, PEER1})

    def test_json_shape(self):
        data = matrix_mod.build(self.views()).as_dict()
        self.assertIn("nodes", data)
        self.assertTrue(all("from" in d and "to" in d for d in data["directions"]))

    def test_quality_bands(self):
        self.assertEqual(matrix_mod.quality(None), "unknown")
        self.assertEqual(matrix_mod.quality(5), "bad")
        self.assertEqual(matrix_mod.quality(20), "poor")
        self.assertEqual(matrix_mod.quality(50), "fair")
        self.assertEqual(matrix_mod.quality(300), "good")


if __name__ == "__main__":
    unittest.main(verbosity=2)


# --------------------------------------------------------------------------
# Friendly names (HFID strings in the PIB)
# --------------------------------------------------------------------------

from plcmon.constants import (  # noqa: E402
    NVM_CHAIN_END,
    NVM_HEADER2_SIZE,
    NVM_IMAGE_PIB,
    VS_MODULE_OPERATION_CNF,
    VS_RD_MOD_CNF,
)
from plcmon.pib import (  # noqa: E402
    PIB_HFID_LEN,
    PIB_IDENTITY_BYTES,
    PIB_OFFSET_MFG,
    PIB_OFFSET_NET,
    PIB_OFFSET_USR,
    build_module_operation_request,
    build_rd_mod_request,
    decode_hfid,
    find_pib_in_nvm_chain,
    parse_module_operation_confirm,
    parse_pib_identity,
    parse_rd_mod_confirm,
)


def make_pib(mfg=b"devolo dLAN 200 AVplus", usr=b"Living Room", net=b"HomePlugAV"):
    """Build a simple_pib image with the three HFIDs at their real offsets."""
    pib = bytearray(b"\x00" * PIB_IDENTITY_BYTES)
    struct.pack_into("<HHHH", pib, 0, 0x0104, 0, PIB_IDENTITY_BYTES, 0)
    pib[12:18] = parse_mac(PEER1)
    for offset, value in (
        (PIB_OFFSET_MFG, mfg),
        (PIB_OFFSET_USR, usr),
        (PIB_OFFSET_NET, net),
    ):
        # Pad each field to its full width, as firmware does.
        field = value[:PIB_HFID_LEN].ljust(PIB_HFID_LEN, b"\x00")
        pib[offset : offset + PIB_HFID_LEN] = field
    return bytes(pib)


def rd_mod_confirm(pib, status=0, mlength=None):
    body = struct.pack(
        "<B3sBBHII",
        status,
        b"\x00" * 3,
        0x02,
        0,
        len(pib) if mlength is None else mlength,
        0,
        0,
    )
    return body + pib


def nvm_header(image_type, image_length, next_header, prev_header):
    header = bytearray(b"\x00" * NVM_HEADER2_SIZE)
    struct.pack_into("<HH", header, 0, 1, 1)  # MajorVersion, MinorVersion
    struct.pack_into("<I", header, 16, image_length)
    struct.pack_into("<I", header, 28, next_header)
    struct.pack_into("<I", header, 32, prev_header)
    struct.pack_into("<I", header, 36, image_type)
    return bytes(header)


def nvm_chain(pib):
    """A two-image chain with a decoy image first, then the PIB."""
    decoy_len = 8
    second = NVM_HEADER2_SIZE + decoy_len
    chain = nvm_header(0x01, decoy_len, second, NVM_CHAIN_END)
    chain += b"\xaa" * decoy_len
    chain += nvm_header(NVM_IMAGE_PIB, len(pib), NVM_CHAIN_END, 0)
    chain += pib
    return chain


def modop_confirm(module_data, status=0, num_op=1):
    return (
        struct.pack("<HHIB18s", status, 0, 0, num_op, b"\x00" * 18) + module_data
    )


class TestHFIDDecoding(unittest.TestCase):
    def test_nul_terminated(self):
        self.assertEqual(decode_hfid(b"Office\x00garbage"), "Office")

    def test_ff_padding_stripped(self):
        self.assertEqual(decode_hfid(b"Attic" + b"\xff" * 20), "Attic")

    def test_utf8_name(self):
        self.assertEqual(decode_hfid("Büro".encode("utf-8") + b"\x00"), "Büro")

    def test_latin1_fallback(self):
        # Firmware is inconsistent about encoding; Latin-1 keeps it readable.
        self.assertEqual(decode_hfid("Küche".encode("latin-1") + b"\x00"), "Küche")

    def test_empty_and_blank(self):
        self.assertEqual(decode_hfid(b"\x00" * 64), "")
        self.assertEqual(decode_hfid(b"   \x00"), "")

    def test_bounded_to_field_width(self):
        self.assertEqual(len(decode_hfid(b"x" * 200)), PIB_HFID_LEN)


class TestPIBIdentity(unittest.TestCase):
    def test_offsets(self):
        identity = parse_pib_identity(PEER1, make_pib())
        self.assertEqual(identity.user, "Living Room", "USR must come from offset 116")
        self.assertEqual(identity.manufacturer, "devolo dLAN 200 AVplus")
        self.assertEqual(identity.network, "HomePlugAV")
        self.assertEqual(identity.friendly, "Living Room")
        self.assertTrue(identity.named_by_user)

    def test_unnamed_adapter_falls_back_to_model(self):
        identity = parse_pib_identity(PEER1, make_pib(usr=b""))
        self.assertEqual(identity.user, "")
        self.assertFalse(identity.named_by_user)
        self.assertEqual(identity.friendly, "devolo dLAN 200 AVplus")

    def test_short_pib_raises(self):
        with self.assertRaises(MMEError):
            parse_pib_identity(PEER1, make_pib()[:200])


class TestReadModPath(unittest.TestCase):
    def test_request_payload(self):
        payload = build_rd_mod_request()
        module_id, reserved, mlength, moffset, dak = struct.unpack("<BBHI16s", payload)
        self.assertEqual(module_id, 0x02, "VS_MODULE_PIB")
        self.assertEqual(mlength, PIB_IDENTITY_BYTES)
        self.assertEqual(moffset, 0)
        self.assertEqual(dak, b"\x00" * 16)

    def test_confirm_yields_name(self):
        frame = parse_frame(
            wrap(PEER1, LOCAL, 0, VS_RD_MOD_CNF, rd_mod_confirm(make_pib()))
        )
        self.assertEqual(parse_rd_mod_confirm(frame).user, "Living Room")

    def test_refusal_is_reported(self):
        frame = parse_frame(
            wrap(PEER1, LOCAL, 0, VS_RD_MOD_CNF, rd_mod_confirm(make_pib(), status=1))
        )
        with self.assertRaises(MMEError) as caught:
            parse_rd_mod_confirm(frame)
        self.assertIn("MSTATUS", str(caught.exception))

    def test_mlength_truncates(self):
        pib = make_pib()
        frame = parse_frame(
            wrap(PEER1, LOCAL, 0, VS_RD_MOD_CNF, rd_mod_confirm(pib, mlength=100))
        )
        with self.assertRaises(MMEError):
            parse_rd_mod_confirm(frame)


class TestModuleOperationPath(unittest.TestCase):
    def test_request_payload(self):
        payload = build_module_operation_request()
        (
            reserved,
            num_op,
            mod_op,
            data_len,
            rsvd,
            module_id,
            sub_id,
            length,
            offset,
        ) = struct.unpack("<IBHHIHHHI", payload)
        self.assertEqual(num_op, 1)
        self.assertEqual(mod_op, 0, "MOD_OP 0 selects a read")
        self.assertEqual(data_len, 18, "MOD_OP_DATA_LEN is sizeof(MODULE_SPEC)")
        self.assertEqual(module_id, 0x7002, "PLC_MODULEID_PARAMETERS")
        self.assertEqual(length, 1400, "PLC_MODULE_SIZE")
        self.assertEqual(offset, 0)

    def test_finds_pib_after_decoy_image(self):
        pib = make_pib(usr=b"Office")
        found = find_pib_in_nvm_chain(nvm_chain(pib))
        self.assertEqual(found[:PIB_IDENTITY_BYTES], pib)

    def test_confirm_yields_name(self):
        data = nvm_chain(make_pib(usr=b"Study"))
        frame = parse_frame(
            wrap(PEER1, LOCAL, 0, VS_MODULE_OPERATION_CNF, modop_confirm(data))
        )
        self.assertEqual(parse_module_operation_confirm(frame).user, "Study")

    def test_refusal_is_reported(self):
        frame = parse_frame(
            wrap(
                PEER1,
                LOCAL,
                0,
                VS_MODULE_OPERATION_CNF,
                modop_confirm(nvm_chain(make_pib()), status=5),
            )
        )
        with self.assertRaises(MMEError):
            parse_module_operation_confirm(frame)

    def test_broken_back_pointer_rejected(self):
        # Second header claims the wrong predecessor.
        pib = make_pib()
        chain = nvm_header(0x01, 8, NVM_HEADER2_SIZE + 8, NVM_CHAIN_END)
        chain += b"\xaa" * 8
        chain += nvm_header(NVM_IMAGE_PIB, len(pib), NVM_CHAIN_END, 0x1234)
        chain += pib
        with self.assertRaises(MMEError) as caught:
            find_pib_in_nvm_chain(chain)
        self.assertIn("chain broken", str(caught.exception))

    def test_bad_header_version_rejected(self):
        chain = bytearray(nvm_chain(make_pib()))
        struct.pack_into("<H", chain, 0, 9)
        with self.assertRaises(MMEError):
            find_pib_in_nvm_chain(bytes(chain))

    def test_chain_without_pib(self):
        chain = nvm_header(0x01, 4, NVM_CHAIN_END, NVM_CHAIN_END) + b"\x00" * 4
        with self.assertRaises(MMEError) as caught:
            find_pib_in_nvm_chain(chain)
        self.assertIn("no PIB image", str(caught.exception))

    def test_truncated_chain_rejected(self):
        with self.assertRaises(MMEError):
            find_pib_in_nvm_chain(nvm_chain(make_pib())[:50])

    def test_chain_does_not_spin_on_zero_length_loop(self):
        # A self-referencing zero-length image must terminate, not hang.
        chain = b""
        prev = NVM_CHAIN_END
        for i in range(40):
            chain += nvm_header(0x01, 0, NVM_HEADER2_SIZE * (i + 1), prev)
            prev = NVM_HEADER2_SIZE * i
        with self.assertRaises(MMEError):
            find_pib_in_nvm_chain(chain)


# --------------------------------------------------------------------------
# Diagram geometry (pure maths; no display needed)
# --------------------------------------------------------------------------

from plcmon.gui import _box_exit, along, lane, line_width  # noqa: E402


class TestDiagramGeometry(unittest.TestCase):
    def test_opposite_directions_get_opposite_lanes(self):
        """Regression: a pair's two arrows must not share one line.

        The perpendicular already reverses when the endpoints swap, so
        negating the gap as well cancels out and lays both lanes on exactly
        the same path -- which showed one arrow per pair instead of two.
        """
        a, b = (0.0, 0.0), (100.0, 0.0)
        forward = lane(a, b, 10.0)
        reverse = lane(b, a, 10.0)
        self.assertAlmostEqual(forward[0][1], 10.0)
        self.assertAlmostEqual(reverse[0][1], -10.0)
        self.assertNotEqual(forward[0], reverse[1])

    def test_lane_is_parallel_and_offset_by_the_gap(self):
        start, end = lane((0.0, 0.0), (0.0, 200.0), 13.0)
        self.assertAlmostEqual(abs(start[0]), 13.0)
        self.assertAlmostEqual(start[0], end[0], msg="lane must stay parallel")
        self.assertAlmostEqual(end[1] - start[1], 200.0)

    def test_zero_length_span_does_not_divide_by_zero(self):
        start, end = lane((5.0, 5.0), (5.0, 5.0), 10.0)
        self.assertEqual(start, end)

    def test_label_sits_near_the_receiving_end(self):
        """Each number belongs beside the adapter receiving that traffic."""
        point = along((0.0, 0.0), (100.0, 0.0), 0.76)
        self.assertAlmostEqual(point[0], 76.0)
        # The opposite direction's label lands at the other end, so the two
        # numbers of a pair cannot collide.
        other = along((100.0, 0.0), (0.0, 0.0), 0.76)
        self.assertAlmostEqual(other[0], 24.0)
        self.assertGreater(abs(point[0] - other[0]), 40.0)

    def test_box_exit_lands_on_the_border(self):
        box = (0.0, 0.0, 50.0, 25.0)  # centre x, centre y, half width, half height
        right = _box_exit(box, (500.0, 0.0))
        self.assertAlmostEqual(right[0], 50.0)
        self.assertAlmostEqual(right[1], 0.0)
        self.assertAlmostEqual(_box_exit(box, (0.0, -500.0))[1], -25.0)

    def test_box_exit_handles_coincident_points(self):
        self.assertEqual(_box_exit((3.0, 4.0, 10.0, 5.0), (3.0, 4.0)), (3.0, 4.0))

    def test_line_width_is_bounded(self):
        self.assertEqual(line_width(0), 2.5)
        self.assertEqual(line_width(10000), 7.0)
        self.assertLess(line_width(50), line_width(500))


# --- logging ---------------------------------------------------------------

from plcmon.constants import VS_MODULE_OPERATION_CNF
from plcmon.logconf import setup
from plcmon.transport import HomePlugSocket

NMK = b"FAKE-NMK-16BYTES"
DAK = b"FAKE-DAK-16BYTES"


class TestLogPrivacy(unittest.TestCase):
    """The PIB carries encryption keys, which must never reach the log."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "plcmon.log"
        self.addCleanup(self._close_handlers)

    @staticmethod
    def _close_handlers():
        logger = logging.getLogger("plcmon")
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)

    def receive(self, raw, verbosity):
        """Push one frame through the real receive path; return the log text."""
        self._close_handlers()
        with contextlib.redirect_stderr(io.StringIO()):  # mute the console handler
            setup(verbosity=verbosity, log_file=self.path)
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        ours.setblocking(False)
        sock = HomePlugSocket.__new__(HomePlugSocket)
        sock.iface, sock.mac, sock._sock = "test0", LOCAL, ours
        theirs.send(raw)
        frames = list(sock._receive_until(time.monotonic() + 0.05, None, None))
        self.assertEqual(len(frames), 1)
        return self.path.read_text(encoding="utf-8")

    @staticmethod
    def dumped(text):
        """Reassemble the bytes shown in the log's hex dumps."""
        rows = [line[8:56] for line in text.splitlines() if line.endswith("|")]
        return bytes.fromhex("".join(rows))

    def test_keys_are_withheld_even_at_full_verbosity(self):
        pib = bytearray(make_pib())
        pib[18:34] = DAK
        pib[100:116] = NMK
        for mmtype in (VS_RD_MOD_CNF, VS_MODULE_OPERATION_CNF, 0x6008):
            for mmv in (0, 1):
                with self.subTest(mmtype=hex(mmtype), mmv=mmv):
                    raw = wrap(PEER1, LOCAL, mmv, mmtype, bytes(pib))
                    self.path.unlink(missing_ok=True)
                    text = self.receive(raw, verbosity=2)
                    self.assertIn("withheld", text)
                    self.assertEqual(self.dumped(text), raw[: len(raw) - len(pib)])

    def test_safe_payloads_are_dumped_at_full_verbosity(self):
        raw = wrap(PEER1, LOCAL, 0, VS_SW_VER_CNF, b"\x00\x20\x05hello")
        self.assertEqual(self.dumped(self.receive(raw, verbosity=2)), raw)

    def test_dumps_are_off_by_default(self):
        raw = wrap(PEER1, LOCAL, 0, VS_SW_VER_CNF, b"\x00\x20\x05hello")
        text = self.receive(raw, verbosity=0)
        self.assertIn("mmtype=0xa001", text)
        self.assertEqual(self.dumped(text), b"")

    def test_log_and_rotated_files_are_private(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        logger = setup(log_file=self.path)
        logger.handlers[1].doRollover()
        files = list(self.path.parent.iterdir())
        self.assertEqual(len(files), 2)
        for path in files:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


# --- adapter references ----------------------------------------------------

from plcmon.cli import resolve
from plcmon.render import short_labels
from plcmon.sample import sample_topology


class TestResolve(unittest.TestCase):
    def setUp(self):
        self.topo = sample_topology()[0]
        self.labels = short_labels(self.topo)

    def test_known_adapter_by_mac_suffix_and_name(self):
        mac = "bc:f2:af:10:00:02"
        for ref in (mac, mac.upper(), "10:00:02", "living"):
            self.assertEqual(resolve(ref, self.topo, self.labels), mac)

    def test_unknown_mac_is_reported(self):
        """A well-formed MAC that is not on the network used to be accepted."""
        with self.assertRaises(SystemExit) as caught:
            resolve("02:00:00:00:00:99", self.topo, self.labels)
        self.assertIn("unknown adapter", str(caught.exception))
