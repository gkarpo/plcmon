"""Wire-level constants for HomePlug AV management messages (MME).

References: HomePlug AV/AV2 specification, and the Qualcomm Atheros
open-plc-utils source (mme/mme.h, mme/qualcomm.h, plc/NetInfo1.c,
plc/NetInfo2.c) which documents the vendor-specific message layouts used by
Intellon/Atheros/Qualcomm chipsets -- the silicon inside devolo dLAN adapters.
"""

#: EtherType carrying HomePlug AV management messages.
ETHERTYPE_HOMEPLUG = 0x88E1

#: Vendor OUI prefixing every vendor-specific (VS_*) message payload.
QUALCOMM_OUI = b"\x00\xb0\x52"

#: Reaches only directly attached (same-wire) Qualcomm devices; not relayed
#: across the powerline. open-plc-utils calls this LOCALCAST.
LOCALCAST = "00:b0:52:00:00:01"

BROADCAST = "ff:ff:ff:ff:ff:ff"

#: Management message version. 0 = HomePlug AV 1.0 era (INT6000/INT6300/
#: INT6400), 1 = AV 1.1 / AV2 (AR7420/QCA7420/QCA7500). The two use different
#: header sizes *and* different VS_NW_INFO payload layouts.
MMV_AV_1_0 = 0x00
MMV_AV_1_1 = 0x01

#: MMTYPE low two bits select the variant of a message.
MMTYPE_REQ = 0x0000
MMTYPE_CNF = 0x0001
MMTYPE_IND = 0x0002
MMTYPE_RSP = 0x0003

#: Vendor-specific message bases. Request = base | MMTYPE_REQ,
#: confirm = base | MMTYPE_CNF.
VS_SW_VER = 0xA000
VS_WR_MOD = 0xA020
VS_RD_MOD = 0xA024
VS_NW_INFO = 0xA038
VS_MFG_STRING = 0xA054
#: Newer (QCA7420 and later) module access, used instead of VS_RD_MOD.
VS_MODULE_OPERATION = 0xA0B0

VS_SW_VER_REQ = VS_SW_VER | MMTYPE_REQ
VS_SW_VER_CNF = VS_SW_VER | MMTYPE_CNF
VS_NW_INFO_REQ = VS_NW_INFO | MMTYPE_REQ
VS_NW_INFO_CNF = VS_NW_INFO | MMTYPE_CNF
VS_RD_MOD_REQ = VS_RD_MOD | MMTYPE_REQ
VS_RD_MOD_CNF = VS_RD_MOD | MMTYPE_CNF

#: Module selectors for VS_RD_MOD / VS_WR_MOD.
VS_MODULE_MAC = 0x01
VS_MODULE_PIB = 0x02
VS_MODULE_FORCE = 0x10

VS_MODULE_OPERATION_REQ = VS_MODULE_OPERATION | MMTYPE_REQ
VS_MODULE_OPERATION_CNF = VS_MODULE_OPERATION | MMTYPE_CNF

#: Module id for the parameter block, used by VS_MODULE_OPERATION.
PLC_MODULEID_PARAMETERS = 0x7002
#: Largest module read open-plc-utils asks for; fits one Ethernet frame.
PLC_MODULE_SIZE = 1400

#: NVM image chain, walked to find the PIB in a VS_MODULE_OPERATION reply.
NVM_HEADER2_SIZE = 96
NVM_IMAGE_PIB = 0x000F
NVM_CHAIN_END = 0xFFFFFFFF

#: Chipset ids from this value up use VS_MODULE_OPERATION rather than
#: VS_RD_MOD to reach the PIB.
CHIPSET_QCA7420 = 0x20

#: Minimum Ethernet payload; frames shorter than this are padded.
MIN_ETHERNET_FRAME = 60

#: Station role within an AVLN (HomePlug AV "ROLE" field).
ROLES = {
    0x00: "station",
    0x01: "proxy coordinator",
    0x02: "central coordinator",
}

#: Chipset identifiers reported in VS_SW_VER_CNF. Values confirmed against
#: open-plc-utils; an unknown id is reported numerically rather than guessed.
DEVICE_IDS = {
    0x00: "unknown",
    0x01: "INT6000-A1",
    0x02: "INT6300-A0",
    0x03: "INT6400-A0",
    0x04: "AR7400-A0",
    0x05: "AR6405-A0",
    0x06: "Panther/Lynx",
    0x07: "QCA7450-A0",
    0x08: "QCA7451-A0",
    0x09: "QCA7452-A0",
    0x20: "QCA7420-A0",
    0x21: "QCA6410/QCA6411/QCA7006AQ",
    0x22: "QCA7000/QCA7005",
    0x30: "QCA7500-A0",
}
