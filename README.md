# plcmon

Monitor devolo dLAN (and other Qualcomm/Atheros-based) HomePlug AV/AV2
powerline adapters from Linux: automatic discovery, the friendly names you set
in devolo Cockpit, and the PHY data rate in **both directions** between **any
pair** of adapters — on the command line or as a diagram.

Tested on a network of three devolo dLAN 500 duo+ adapters (QCA7420 chipset).
Other Qualcomm/Atheros-based models should work but have not been tried.

## Why it speaks raw Ethernet

A powerline adapter in bridge mode has no IP address. It is invisible to ping,
to port scans and to mDNS — the only way to talk to it is the HomePlug AV
management message (MME) protocol on EtherType `0x88E1`, addressed to the
adapter's MAC. That is why `plcmon` needs `CAP_NET_RAW`, and why it does not
need the adapters to be configured in any way first.

## How the two-way pair measurement works

Every adapter keeps a running average of the PHY rate to each of its peers, in
both directions, and will report the whole table on request (`VS_NW_INFO`):

- `AVGTX` — rate from the responding adapter **to** that peer
- `AVGRX` — rate from that peer **to** the responding adapter

Asking only the adapter on your desk gives a star: your adapter to each of the
others. To get a full matrix, `plcmon` addresses each remote adapter by its own
MAC — the local adapter relays management frames across the powerline — and
asks it for *its* view. Every ordered pair therefore gets a reading from the
adapter actually transmitting.

That also means most directions are measured twice (once by the transmitter as
`AVGTX`, once by the receiver as `AVGRX`). `plcmon` keeps both, reports the
transmitter's figure, and shows the disagreement as a confidence signal: a wide
gap usually means a marginal link whose rate is moving while it is read.

## Diagram window

![the plcmon diagram window](https://raw.githubusercontent.com/gkarpo/plcmon/master/docs/diagram.png)

```bash
plcmon gui
```

A native Tk window (no browser, no web server). Adapters are nodes on a
circle; every pair gets **two** straight arrows in separate lanes, because the
two directions genuinely differ and a single line per pair would have to hide
one of them. Each number is drawn beside the adapter *receiving* that traffic,
which also keeps a pair's two numbers at opposite ends of the span so they
cannot collide. Colour and thickness follow the rate, `~` marks a one-sided
reading, and the local adapter and coordinator are badged.

Hovering a node shows its chipset, firmware, TEI and role; hovering an arrow
shows which adapter reported what, including any disagreement between the two.

**interface** is the NIC whose cable runs to an adapter — the one the raw
`0x88E1` frames leave by. It is a dropdown of the interfaces that could
plausibly reach an adapter: `auto` probes them in turn, and loopback, virtual
interfaces (`docker0`, `virbr0`, `br-*`, veth) and anything that is not `up`
are left out.

Text size is one knob, `--font-scale` (default 1.3). It moves the fonts, node
boxes, lanes, arrowheads and the window together, because larger text inside a
fixed-size node would simply be truncated. Node rows are stacked from measured
line heights rather than fixed offsets, so they stay clear of each other at any
scale.

```bash
plcmon gui --font-scale 1.5    # larger
plcmon gui --font-scale 1.0    # the old, compact size
```

It rescans every 30 s by default (`--interval`, `--no-auto`, or F5 / Ctrl-R).
The window itself runs unprivileged — scanning still needs `CAP_NET_RAW`, and
if the socket is refused the window shows the exact command to fix it rather
than prompting for a password.

```bash
plcmon gui --demo      # synthetic network, to see the layout without hardware
plcmon gui --no-auto -i enp3s0
```

`plcmon-gui` is installed as a launcher that defaults to this window.

## Friendly names

The name you set in devolo Cockpit ("Living Room", "Study") is stored on the
adapter itself, not in Cockpit's database, so it is readable over the same
protocol — which is why the names survive reinstalling Cockpit or reading them
from a different machine.

They live in the adapter's PIB (Parameter Information Block) as three
*Human-Friendly Identifiers*:

| field | meaning | shown as |
|-------|---------|----------|
| `MFG` | factory-set model string | `model` |
| `USR` | **the name you set in Cockpit** | `name` |
| `NET` | powerline network name | in the summary line |

There is no dedicated "get name" message. The PIB is fetched as a memory
module and the strings are sliced out at fixed offsets (`USR` at byte 116).
Which message does the fetching depends on the chipset: `VS_RD_MOD` on
INT6000-era parts, and `VS_MODULE_OPERATION` on QCA7420 and later, where the
reply is a chain of NVM images that has to be walked to find the one declaring
itself a PIB. `plcmon` picks by chipset id and falls back to the other, so an
unrecognised adapter still gets a chance to report its name.

Once names are known you can use them anywhere an adapter is expected, by
exact name or unique substring:

```bash
plcmon pair "Living Room" Study
plcmon pair living attic
```

`--no-names` skips the PIB read if you want one fewer round trip per adapter.

## Install

You need Linux, Python 3.9 or later, git and [uv](https://docs.astral.sh/uv/).
The diagram window also needs Tk (`sudo apt install python3-tk` on
Debian/Ubuntu).

```bash
uv tool install --python /usr/bin/python3 git+https://github.com/gkarpo/plcmon
```

This puts `plcmon` and `plcmon-gui` in `~/.local/bin`. If uv warns that the
directory is not on your `PATH`, run `uv tool update-shell` and open a new
terminal.

`--python /usr/bin/python3` matters **if you want the diagram window**. uv's
own CPython bundles a Tk built without fontconfig, which sees only 52 X core
bitmap fonts and renders the UI unantialiased and ragged. The system
interpreter's Tk sees the full ~400 fontconfig families, so text is sharp. The
command-line tools work fine under either.

### Run it with sudo

```bash
sudo "$(which plcmon)"
```

The full path is needed because `sudo` does not normally search `~/.local/bin`.
The examples below say just `plcmon`; run them the same way, or set up the
non-root route.

### Run it without sudo

Grant `CAP_NET_RAW` once, to a private copy of the interpreter. The one in
plcmon's environment is a symlink to the system Python and `setcap` follows
symlinks, so granting it there would hand the capability to every program using
the system Python. The copy still finds plcmon's environment:

```bash
cd "$(uv tool dir)/plcmon/bin"
cp "$(readlink -f python)" python-raw
sudo setcap cap_net_raw+ep python-raw
```

Then run plcmon through that copy. The ordinary `plcmon` command still uses the
interpreter without the capability, so an alias helps:

```bash
alias plcmon="$(uv tool dir)/plcmon/bin/python-raw -m plcmon"
```

Repeat the copy and `setcap` if you reinstall plcmon or upgrade the system
Python.

## Use

Full matrix (the default command):

```bash
plcmon
```

```
   name         model              MAC                attach  TEI  role                 chipset
-  -----------  -----------------  -----------------  ------  ---  -------------------  ----------
A  Study        devolo dLAN 1200+  aa:bb:cc:00:00:01  local   1    central coordinator  QCA7420-A0
B  Living Room  devolo dLAN 1200+  aa:bb:cc:00:00:02  remote  2    station              QCA7420-A0
C  Attic        devolo dLAN 1200+  aa:bb:cc:00:00:03  remote  3    station              QCA7420-A0

network “Example Home”  NID 01:02:03:04:05:06:07  SNID 5  coordinator aa:bb:cc:00:00:01 (TEI 1)

        to -->
           A     B     C
  A        ·   412    64
  B      381     ·    22
  C       58    19     ·

pair                   a->b  b->a  asym  ±check
---------------------  ----  ----  ----  ------
Study <-> Living Room  412   381   31    8
Study <-> Attic        64    58    6     5
Living Room <-> Attic  22    19    3     2
```

Other commands:

```bash
plcmon discover              # inventory only
plcmon pair A C              # one pair, both directions, with provenance
plcmon pair "Living Room" Study
plcmon pair aa:bb:cc:00:00:01 00:00:03
plcmon watch --interval 60   # re-measure, printing what changed
plcmon gui                   # diagram window
plcmon matrix --json         # machine-readable
```

Adapters can be named by short label (`A`), friendly name or a unique part of
it, full MAC, or unambiguous MAC suffix.

Useful flags: `-i IFACE` (skip interface probing), `-v` / `-vv` (progress /
debug output with frame hex), `--no-remote` (local adapter's view only — faster, but nothing
gets cross-checked), `--no-names`, `--timeout` / `--retries`.

## Logging

A rotating debug log is written to `$XDG_STATE_HOME/plcmon/plcmon.log`
(default `~/.local/state/plcmon/plcmon.log`, 2 MB × 4). It always records at
DEBUG, including a summary line for every frame sent and received — layer-2
work fails in ways that look identical from outside (a silent adapter, a
filtered EtherType, a missing capability, firmware that only speaks the other
protocol version), and the frame log is what tells them apart. `-vv` adds a hex
dump of each frame. `--no-log-file` disables the log; `--log-file PATH` moves it.

**Encryption keys are kept out of the log.** The PIB block that holds an
adapter's name also holds its network key (NMK) and device key (DAK), so hex
dumps include payloads only for the version and network-info messages; for
anything else they stop at the header. New log files are readable only by their
owner. The log does contain MAC addresses, adapter names and your powerline
network's name, so check it before posting it publicly.

## Reading the numbers

These are **PHY rates**, the same figures devolo Cockpit shows. They are the
raw modulation rate, not throughput: useful TCP throughput on HomePlug is
typically well under half the PHY rate, after protocol overhead and the
half-duplex shared medium. Treat them as a way to compare links and spot
degradation over time, not as a prediction of file-copy speed.

Rough bands used for colour: under 10 Mbps bad, under 30 poor, under 80 fair,
above that good.

## Limits and quirks

- **AV1 adapters report rates in a single byte**, so anything on the older
  `INT6000`/`INT6300`/`INT6400` generation saturates at 255 Mbps. AV2 adapters
  (`QCA7420` and later) use 16 bits and report real values. The payload layout
  differs between the two and is selected from the reply's MMV byte, not from
  what was asked.
- **Silent remote adapters.** Some firmware does not relay management frames,
  or answers only the protocol version it was built for. `plcmon` tries both
  header versions, and marks an adapter `(silent)` if it never answers. Its
  rates then come only from its peers' `AVGRX`, shown with a `~`.
- **Rates are averages maintained by the adapter**, not an active test. They
  move with line noise and with whatever else is on the mains; a link that
  looks poor may simply be idle. `plcmon watch` is the way to see the trend.
- **Names may be withheld.** Reading the PIB is a module read, and some
  firmware refuses it (`MSTATUS` non-zero) or wants a device password. The
  rates still work; the name column is simply absent, and the tool says so
  rather than failing.
- Encrypted networks are fine: `VS_NW_INFO`, `VS_SW_VER` and the PIB read are
  all read-only and need no network password. `plcmon` never writes to an
  adapter, so it can never change a name or a key.
- devolo Magic / "Home Network" adapters additionally expose an HTTP API with
  mDNS discovery; this tool does not use it, and talks the MME protocol to them
  the same as to any other Qualcomm-based adapter.

## Development

Clone the repository and install it in editable mode, so that code changes take
effect without reinstalling:

```bash
git clone https://github.com/gkarpo/plcmon.git
cd plcmon
uv venv --python /usr/bin/python3
uv pip install -e .
sudo .venv/bin/python -m plcmon
```

Run the tests with:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

The tests assemble synthetic frames byte by byte from the documented layouts and
check the decoders recover them — header offsets, MMTYPE endianness, the two
`VS_NW_INFO` variants, 16-bit rate fields, truncation handling, the
direction/provenance logic in the matrix builder, both PIB read paths, HFID
offsets and encodings, NVM-chain walking (including malformed chains, which the
reference C code does not bound), keeping encryption keys out of the log, and
the diagram's lane geometry — the last of these pins down that a pair's two
arrows take opposite lanes, which is easy to collapse into a single overlapping
line.

## Protocol reference

Wire layouts were taken from the Qualcomm Atheros
[open-plc-utils](https://github.com/qca/open-plc-utils) source
(`mme/mme.h`, `mme/QualcommHeader.c`, `plc/NetInfo1.c`, `plc/NetInfo2.c`,
`plc/VersionInfo1.c`, `plc/chipset.h`, `plc/plcID.c`, `pib/pib.h`,
`nvm/nvm.h`):

```
offset  MMV=0                       MMV>=1
0..5    destination MAC             destination MAC
6..11   source MAC                  source MAC
12..13  0x88E1 (big-endian)         0x88E1 (big-endian)
14      MMV = 0x00                  MMV = 0x01
15..16  MMTYPE (little-endian)      MMTYPE (little-endian)
17..19  OUI 00:B0:52                FMSN, FMID, then
                                    OUI 00:B0:52 at 19..21
20+     payload                     payload at 22+
```

## Notes on the GUI

Tk is used because it ships with Python, keeping the tool dependency-free. Three
consequences worth knowing:

- Tk does not antialias *lines*, so edges are slightly jagged up close. Text is
  antialiased, provided Tk has fontconfig (see Install).
- **Not every Tk is equal.** A Python built without fontconfig — uv's CPython,
  for one — sees only X core fonts, where `TkDefaultFont` can resolve to a
  *monospace* bitmap that scales badly. Hence the `--python /usr/bin/python3`
  above. The UI also picks its font by measuring candidates rather than
  trusting a name (a proportional face renders `iii` narrower than `MMM`), and
  truncates with three dots rather than `…`, whose glyph the core fonts lack —
  so it still degrades tidily on a Tk without fontconfig.
- ttk's stock themes hard-code light colours and silently ignore background
  settings, so the dark chrome uses the `clam` theme; the combobox popup is not
  a ttk widget at all and is themed through X options.

## Licence

MIT.
