"""Terminal output: adapter inventory, rate grid and per-pair detail."""

import os
import re
import sys
from typing import Dict, Optional

from .matrix import quality

_COLORS = {
    "good": "\033[32m",
    "fair": "\033[33m",
    "poor": "\033[31m",
    "bad": "\033[1;31m",
    "unknown": "\033[2m",
    "dim": "\033[2m",
    "bold": "\033[1m",
    "reset": "\033[0m",
}


def use_color(stream=None) -> bool:
    """Honour NO_COLOR, FORCE_COLOR and whether we are on a terminal."""
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    stream = stream or sys.stdout
    return hasattr(stream, "isatty") and stream.isatty()


class Painter:
    def __init__(self, enabled: bool):
        self.enabled = enabled

    def __call__(self, text: str, key: str) -> str:
        if not self.enabled or key not in _COLORS:
            return text
        return f"{_COLORS[key]}{text}{_COLORS['reset']}"


def short_labels(topo) -> Dict[str, str]:
    """Assign A, B, C... to adapters, local ones first, then by MAC."""
    ordered = sorted(
        topo.adapters,
        key=lambda m: (not topo.adapters[m].local, m),
    )
    labels = {}
    for index, mac in enumerate(ordered):
        if index < 26:
            labels[mac] = chr(ord("A") + index)
        else:
            labels[mac] = f"A{index - 25}"
    return labels


_ANSI = re.compile(r"\033\[[0-9;]*m")


def visible_len(text) -> int:
    """Length as rendered, ignoring colour escapes, so columns line up."""
    return len(_ANSI.sub("", str(text)))


def _pad(text, width: int) -> str:
    return str(text) + " " * max(0, width - visible_len(text))


def display_names(topo, labels=None):
    """Map each MAC to the best short human label.

    The friendly name read from the adapter wins; otherwise the short letter,
    so output stays readable on adapters that were never named.
    """
    labels = labels or short_labels(topo)
    out = {}
    for mac, adapter in topo.adapters.items():
        name = adapter.name or adapter.model
        out[mac] = name if name else labels.get(mac, mac)
    return out


def _table(rows, headers, paint) -> str:
    if not rows:
        return ""
    widths = [visible_len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], visible_len(cell))
    out = [
        "  ".join(paint(_pad(h, widths[i]), "bold") for i, h in enumerate(headers)),
        "  ".join("-" * w for w in widths),
    ]
    for row in rows:
        out.append("  ".join(_pad(c, widths[i]) for i, c in enumerate(row)).rstrip())
    return "\n".join(out)


def render_adapters(topo, labels=None, paint=None) -> str:
    paint = paint or Painter(use_color())
    labels = labels or short_labels(topo)
    # Only show the identity columns when at least one adapter supplied them,
    # so the table does not grow empty space on gear that withholds its PIB.
    any_name = any(a.name for a in topo.adapters.values())
    any_model = any(a.model for a in topo.adapters.values())
    rows = []
    for mac in sorted(topo.adapters, key=lambda m: labels[m]):
        adapter = topo.adapters[mac]
        where = "local" if adapter.local else "remote"
        if not adapter.responsive:
            where += " (silent)"
        row = [labels[mac]]
        if any_name:
            row.append(adapter.name or "-")
        if any_model:
            row.append(adapter.model or "-")
        row += [
            mac,
            where,
            adapter.tei if adapter.tei is not None else "?",
            adapter.role or "-",
            adapter.version.chipset if adapter.version else "-",
            (adapter.version.firmware if adapter.version else "") or "-",
        ]
        rows.append(row)
    header = [""]
    if any_name:
        header.append("name")
    if any_model:
        header.append("model")
    header += ["MAC", "attach", "TEI", "role", "chipset", "firmware"]
    text = _table(rows, header, paint)

    net = topo.network
    summary = []
    if topo.network_name:
        summary.append(f"network \u201c{topo.network_name}\u201d")
    if net is not None:
        summary.append(
            f"NID {net.nid_hex}  SNID {net.snid}  "
            f"coordinator {net.cco_mac} (TEI {net.cco_tei})"
        )
    if summary:
        text += "\n\n" + paint("  ".join(summary), "dim")
    if not any_name and topo.adapters:
        text += "\n" + paint(
            "  No friendly names available -- the adapters did not return a PIB. "
            "Names set in devolo Cockpit live on the adapter, so this usually "
            "means the firmware refused the module read.",
            "dim",
        )
    return text


def render_matrix(matrix, labels, paint=None, width: int = 6) -> str:
    """Rate grid: rows transmit, columns receive, values in Mbps."""
    paint = paint or Painter(use_color())
    nodes = [m for m in matrix.nodes if m in labels] or matrix.nodes
    nodes = sorted(nodes, key=lambda m: labels.get(m, m))
    if not nodes:
        return "(no adapters)"

    head = " " * 6 + "".join(paint(labels.get(m, m[-2:]).rjust(width), "bold") for m in nodes)
    lines = [
        paint("        to -->", "dim"),
        head,
    ]
    for src in nodes:
        cells = []
        for dst in nodes:
            if src == dst:
                cells.append(paint("·".rjust(width), "dim"))
                continue
            direction = matrix.get(src, dst)
            value = direction.mbps if direction else None
            if value is None:
                cells.append(paint("-".rjust(width), "unknown"))
                continue
            marker = "" if (direction and direction.cross_checked) else "~"
            cells.append(
                paint(f"{value}{marker}".rjust(width), quality(value))
            )
        label = paint(labels.get(src, src[-2:]).ljust(4), "bold")
        lines.append(f"  {label}" + "".join(cells))
    lines.append("")
    lines.append(
        paint(
            "  Mbps PHY rate, row -> column. '~' = one-sided reading "
            "(the far adapter did not answer). '-' = no data.",
            "dim",
        )
    )
    return "\n".join(lines)


def render_pairs(matrix, labels, paint=None) -> str:
    """Both directions per pair, with asymmetry and cross-check spread."""
    paint = paint or Painter(use_color())
    rows = []
    for a, b, forward, reverse in matrix.pairs():
        fwd = forward.mbps if forward else None
        rev = reverse.mbps if reverse else None
        if fwd is None and rev is None:
            continue
        asym = abs(fwd - rev) if (fwd is not None and rev is not None) else None
        spreads = [d.spread for d in (forward, reverse) if d and d.spread is not None]
        rows.append(
            [
                f"{labels.get(a, a)} <-> {labels.get(b, b)}",
                paint(f"{fwd if fwd is not None else '-'}", quality(fwd)),
                paint(f"{rev if rev is not None else '-'}", quality(rev)),
                asym if asym is not None else "-",
                max(spreads) if spreads else "-",
            ]
        )
    if not rows:
        return "(no rates available)"
    return _table(
        rows,
        ["pair", "a->b", "b->a", "asym", "±check"],
        paint,
    ) + "\n\n" + paint(
        "  asym = difference between the two directions; ±check = disagreement "
        "between the\n  transmitting and receiving adapter's own figures.",
        "dim",
    )


def render_pair_detail(matrix, a: str, b: str, labels=None, paint=None) -> str:
    """Full provenance for one pair -- every observation and who reported it."""
    paint = paint or Painter(use_color())
    labels = labels or {}
    out = []
    for src, dst in ((a, b), (b, a)):
        direction = matrix.get(src, dst)
        head = f"{labels.get(src, src)} -> {labels.get(dst, dst)}"
        if direction is None or not direction.observations:
            out.append(f"{paint(head, 'bold')}: no data")
            continue
        value = direction.mbps
        out.append(
            f"{paint(head, 'bold')}: {paint(str(value) + ' Mbps', quality(value))}"
            f"  ({quality(value)})"
        )
        for obs in direction.observations:
            role = "transmitter" if obs.from_transmitter else "receiver"
            out.append(
                paint(
                    f"    {obs.mbps:>5} Mbps  reported by {obs.reporter} "
                    f"({role}, {obs.field_name})",
                    "dim",
                )
            )
        if direction.spread:
            out.append(
                paint(
                    f"    the two adapters disagree by {direction.spread} Mbps",
                    "poor" if direction.spread > 20 else "dim",
                )
            )
    return "\n".join(out)


def render_warnings(topo, paint=None) -> str:
    paint = paint or Painter(use_color())
    if not topo.warnings:
        return ""
    return "\n".join(paint(f"! {w}", "poor") for w in topo.warnings)
