"""Tk diagram window: adapters as nodes, one straight arrow per direction.

Layout is radial -- adapters sit on a circle, so every pair has a clear line of
sight and no edge crosses a node. Each pair gets two straight lines in
separate lanes, offset to either side of the centre line, because the two
directions genuinely differ: a single line per pair would have to hide one of
the two rates, which are the point of the tool.

Each number is drawn near the end of its own lane, beside the adapter
*receiving* that traffic. That also keeps a pair's two numbers at opposite
ends of the span, so they cannot collide.

Privilege: the window itself runs unprivileged. Scanning needs CAP_NET_RAW, so
if the raw socket is refused the window says so and shows the exact command to
fix it, rather than prompting for a password from inside a GUI.

Threading: Tk is not thread-safe, so the scan runs on a worker thread and hands
results back through a queue that the UI polls with ``after()``.
"""

import math
import queue
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

from . import __version__
from .discovery import discover
from .logconf import get_logger
from .matrix import build, quality
from .render import short_labels
from .transport import (
    CapabilityError,
    HomePlugSocket,
    TransportError,
    candidate_interfaces,
)

LOG = get_logger("gui")

# --- dark palette ---------------------------------------------------------
BG = "#0d1117"
PANEL = "#161b22"
NODE_FILL = "#161b22"
NODE_FILL_LOCAL = "#1c2b3a"
NODE_EDGE = "#30363d"
NODE_EDGE_LOCAL = "#58a6ff"
TEXT = "#e6edf3"
TEXT_DIM = "#8b949e"
ACCENT = "#58a6ff"

QUALITY_COLORS = {
    "good": "#3fb950",
    "fair": "#d29922",
    "poor": "#f85149",
    "bad": "#da3633",
    "unknown": "#484f58",
}

# --- diagram metrics, at scale 1.0 ----------------------------------------
NODE_W = 212
NODE_H = 124
NODE_RADIUS = 4
NODE_INNER_PAD = 10
#: Sideways offset of each lane from the centre line between two nodes.
LANE_GAP = 13

#: One knob for readability: font sizes and every pixel metric move together,
#: because larger text in a fixed-size node just gets truncated.
_SCALE = 1.0


def set_scale(value) -> float:
    """Set the UI scale. 1.0 is the compact default; 1.5 is noticeably large."""
    global _SCALE
    try:
        _SCALE = max(0.7, min(2.5, float(value)))
    except (TypeError, ValueError):
        _SCALE = 1.0
    return _SCALE


def px(value) -> int:
    """Scale a pixel metric alongside the fonts."""
    return int(round(value * _SCALE))
#: How far along its own lane a number sits: near the receiving adapter.
LABEL_T = 0.76

#: Tk without fontconfig sees only X core fonts, where TkDefaultFont can be a
#: monospace bitmap. Candidates are therefore checked by measuring rather than
#: by name: a proportional face renders "iii" narrower than "MMM".
_FONT_CANDIDATES = (
    "DejaVu Sans",
    "Noto Sans",
    "Ubuntu",
    "Liberation Sans",
    "Helvetica",  # logical name Tk always resolves, even with core fonts only
)
_FAMILY = None


def _is_proportional(family) -> bool:
    try:
        probe = tkfont.Font(family=family, size=10)
        return probe.measure("iii") != probe.measure("MMM")
    except tk.TclError:
        return False


def pick_family() -> str:
    """Choose a proportional UI font; needs a Tk root to already exist."""
    global _FAMILY
    if _FAMILY is not None:
        return _FAMILY
    available = {name.lower() for name in tkfont.families()}
    for name in _FONT_CANDIDATES:
        if name.lower() in available and _is_proportional(name):
            _FAMILY = name
            break
    else:
        _FAMILY = "Helvetica" if _is_proportional("Helvetica") else "TkDefaultFont"
    LOG.debug("UI font family: %s", _FAMILY)
    return _FAMILY


def ui_font(size=10, weight="normal"):
    """A font tuple at the current scale; all sizes flow through here."""
    return (pick_family(), max(7, int(round(size * _SCALE))), weight)


def shorten(text, font, limit) -> str:
    """Trim text to fit a node, so a long model name cannot burst the box.

    Uses three dots rather than an ellipsis character: with X core fonts the
    U+2026 glyph is often missing and renders as garbage.
    """
    if not text:
        return ""
    measure = tkfont.Font(font=font)
    if measure.measure(text) <= limit:
        return text
    while text and measure.measure(text + "...") > limit:
        text = text[:-1]
    return text.rstrip() + "..."


def _rounded_rect(canvas, x1, y1, x2, y2, radius=NODE_RADIUS, **kwargs):
    """Tk has no rounded rectangle; a smoothed polygon is the usual stand-in."""
    radius = min(radius, (x2 - x1) / 2, (y2 - y1) / 2)
    points = [
        x1 + radius, y1, x2 - radius, y1, x2, y1,
        x2, y1 + radius, x2, y2 - radius, x2, y2,
        x2 - radius, y2, x1 + radius, y2, x1, y2,
        x1, y2 - radius, x1, y1 + radius, x1, y1,
    ]
    return canvas.create_polygon(points, smooth=True, **kwargs)


def _box_exit(box, toward):
    """Where a line from the centre of ``box`` to ``toward`` leaves the box.

    Keeps arrowheads on the node border instead of buried under the label.
    """
    cx, cy, half_w, half_h = box
    dx, dy = toward[0] - cx, toward[1] - cy
    if dx == 0 and dy == 0:
        return cx, cy
    scale_x = half_w / abs(dx) if dx else math.inf
    scale_y = half_h / abs(dy) if dy else math.inf
    scale = min(scale_x, scale_y)
    return cx + dx * scale, cy + dy * scale


def lane(start, end, gap=None):
    """Shift a straight segment sideways into its own lane.

    The perpendicular is taken from the direction vector, so it already
    reverses when the endpoints swap. Callers must therefore pass the SAME
    gap for both directions of a pair: negating it too would cancel the
    reversal and lay both lanes on exactly the same line.
    """
    if gap is None:
        gap = px(LANE_GAP)
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy) or 1.0
    off_x, off_y = -dy / length * gap, dx / length * gap
    return (start[0] + off_x, start[1] + off_y), (end[0] + off_x, end[1] + off_y)


def along(start, end, t=LABEL_T):
    """A point a fraction ``t`` along a segment, measured from ``start``."""
    return start[0] + (end[0] - start[0]) * t, start[1] + (end[1] - start[1]) * t


def line_width(mbps) -> float:
    return max(2.5, min(7.0, 2.0 + mbps / 140))


def scaled_line_width(mbps) -> float:
    return line_width(mbps) * max(1.0, _SCALE * 0.85)


class Tooltip:
    """One reusable borderless window, shown on hover over canvas items."""

    def __init__(self, widget):
        self.widget = widget
        self.window = None
        self.label = None

    def show(self, text, x, y):
        if self.window is None:
            self.window = tk.Toplevel(self.widget)
            self.window.wm_overrideredirect(True)
            self.window.attributes("-topmost", True)
            self.label = tk.Label(
                self.window,
                justify="left",
                background="#1f2937",
                foreground=TEXT,
                relief="solid",
                borderwidth=1,
                padx=9,
                pady=7,
                font=ui_font(9),
            )
            self.label.pack()
        self.label.config(text=text)
        self.window.wm_geometry(f"+{int(x) + 16}+{int(y) + 16}")
        self.window.deiconify()

    def hide(self):
        if self.window is not None:
            self.window.withdraw()


class Diagram(tk.Canvas):
    """Draws the adapter graph and keeps it sized to the window."""

    def __init__(self, master, **kwargs):
        super().__init__(master, background=BG, highlightthickness=0, **kwargs)
        self.topo = None
        self.matrix = None
        self.message = "No scan yet."
        self.tooltip = Tooltip(self)
        self.bind("<Configure>", lambda _event: self.redraw())
        self.bind("<Leave>", lambda _event: self.tooltip.hide())

    def set_data(self, topo, matrix):
        self.topo, self.matrix, self.message = topo, matrix, None
        self.redraw()

    def set_message(self, text):
        self.topo = self.matrix = None
        self.message = text
        self.redraw()

    # -- geometry ----------------------------------------------------------

    def _node_boxes(self, macs, width, height):
        """Place nodes on a circle; boxes are a fixed size, so text is trimmed."""
        cx, cy = width / 2, height / 2
        half_w, half_h = px(NODE_W) / 2, px(NODE_H) / 2
        count = len(macs)
        if count == 1:
            return {macs[0]: (cx, cy, half_w, half_h)}

        radius_x = max(70.0, width / 2 - half_w - px(40))
        radius_y = max(60.0, height / 2 - half_h - px(48))
        if count == 2:
            # Side by side reads better than top/bottom for a single link.
            return {
                mac: (cx + (-1 if i == 0 else 1) * radius_x, cy, half_w, half_h)
                for i, mac in enumerate(macs)
            }
        boxes = {}
        for index, mac in enumerate(macs):
            angle = -math.pi / 2 + index * 2 * math.pi / count
            boxes[mac] = (
                cx + radius_x * math.cos(angle),
                cy + radius_y * math.sin(angle),
                half_w,
                half_h,
            )
        return boxes

    # -- drawing -----------------------------------------------------------

    def redraw(self):
        self.delete("all")
        width = max(self.winfo_width(), 1)
        height = max(self.winfo_height(), 1)

        if self.message is not None or self.topo is None:
            # Left-aligned and monospaced: these messages carry shell commands,
            # which centred proportional text makes unreadable.
            self.create_text(
                28, 26,
                text=self.message or "",
                fill=TEXT,
                font=("TkFixedFont", 9),
                width=max(240, width - 56),
                anchor="nw",
                justify="left",
            )
            return

        labels = short_labels(self.topo)
        macs = sorted(self.topo.adapters, key=lambda m: labels[m])
        if not macs:
            self.create_text(
                width / 2, height / 2, text="No adapters found.",
                fill=TEXT_DIM, font=ui_font(11),
            )
            return

        boxes = self._node_boxes(macs, width, height)
        # Strict order: all lines, then all labels, then node bodies. A label
        # carries an opaque plate, so drawing one before the last line would
        # punch a hole in whichever arrow came after it.
        pending = []
        for index, a in enumerate(macs):
            for b in macs[index + 1 :]:
                pending.extend(self._draw_pair(a, b, boxes))
        for spec in pending:
            self._draw_edge_label(*spec)
        for mac in macs:
            self._draw_node(mac, boxes[mac])

    def _draw_node(self, mac, box):
        adapter = self.topo.adapters[mac]
        cx, cy, half_w, half_h = box
        local, silent = adapter.local, not adapter.responsive
        body = _rounded_rect(
            self,
            cx - half_w, cy - half_h, cx + half_w, cy + half_h,
            radius=px(NODE_RADIUS),
            fill=NODE_FILL_LOCAL if local else NODE_FILL,
            outline=NODE_EDGE_LOCAL if local else NODE_EDGE,
            width=2,
            dash=(5, 4) if silent else None,
        )
        inner = 2 * half_w - 2 * px(NODE_INNER_PAD)

        # Rows are stacked from measured line heights rather than fixed
        # offsets: the fonts scale, so hard-coded y positions overlap as soon
        # as the scale rises.
        rows = []
        title = adapter.name or adapter.model or mac
        rows.append((title, ui_font(12, "bold"), TEXT_DIM if silent else TEXT))
        if adapter.model and adapter.name:
            rows.append((adapter.model, ui_font(8), TEXT_DIM))
        rows.append((mac, ui_font(8), TEXT_DIM))

        badges = []
        if local:
            badges.append("this PC")
        if adapter.role and "coordinator" in adapter.role:
            badges.append("CCo")
        if silent:
            badges.append("silent")
        if badges:
            rows.append((
                " \u00b7 ".join(badges),
                ui_font(8),
                ACCENT if local else TEXT_DIM,
            ))

        gap = px(3)
        metrics = [tkfont.Font(font=font) for _text, font, _fill in rows]
        heights = [m.metrics("linespace") for m in metrics]
        total = sum(heights) + gap * (len(rows) - 1)
        y = cy - total / 2
        for (text, font, fill), height in zip(rows, heights):
            self.create_text(
                cx, y + height / 2,
                text=shorten(text, font, inner),
                fill=fill,
                font=font,
            )
            y += height + gap

        tip = [title, f"MAC  {mac}"]
        if adapter.model:
            tip.append(f"model  {adapter.model}")
        if adapter.version:
            tip.append(f"chipset  {adapter.version.chipset}")
            if adapter.version.firmware:
                tip.append(f"firmware  {adapter.version.firmware}")
        if adapter.tei is not None:
            tip.append(f"TEI  {adapter.tei}")
        if adapter.role:
            tip.append(f"role  {adapter.role}")
        if silent:
            tip.append("did not answer management messages")
        self._bind_tip(body, "\n".join(tip))

    def _draw_pair(self, a, b, boxes):
        """Two straight arrows in separate lanes, one per direction."""
        labels = []
        for src, dst in ((a, b), (b, a)):
            direction = self.matrix.get(src, dst) if self.matrix else None
            if direction is None or direction.mbps is None:
                continue
            start, end = lane(
                _box_exit(boxes[src], boxes[dst][:2]),
                _box_exit(boxes[dst], boxes[src][:2]),
            )
            colour = QUALITY_COLORS[quality(direction.mbps)]
            line = self.create_line(
                start[0], start[1], end[0], end[1],
                fill=colour,
                width=scaled_line_width(direction.mbps),
                arrow="last",
                arrowshape=(px(13), px(15), px(5)),
                capstyle="round",
            )

            text = f"{direction.mbps}"
            if not direction.cross_checked:
                text += "~"
            src_name = self.topo.adapters[src].display
            dst_name = self.topo.adapters[dst].display
            tip = [f"{src_name}  →  {dst_name}", f"{direction.mbps} Mbps PHY"]
            for obs in direction.observations:
                role = "transmitter" if obs.from_transmitter else "receiver"
                tip.append(f"  {obs.mbps:>5} Mbps  per {obs.reporter} ({role})")
            if direction.spread:
                tip.append(f"  the two adapters disagree by {direction.spread} Mbps")
            elif not direction.cross_checked:
                tip.append("  one-sided reading; the far adapter did not answer")
            tip_text = "\n".join(tip)

            self._bind_tip(line, tip_text)
            point = along(start, end)
            labels.append((point[0], point[1], text, colour, tip_text))
        return labels

    def _draw_edge_label(self, x, y, text, colour, tip):
        """Number on an opaque plate, so it stays readable over any arrow."""
        label = self.create_text(x, y, text=text, fill=colour, font=ui_font(10, "bold"))
        box = self.bbox(label)
        plate = self.create_rectangle(
            box[0] - px(5), box[1] - px(3), box[2] + px(5), box[3] + px(3),
            fill=BG, outline="",
        )
        self.tag_lower(plate, label)
        self._bind_tip(label, tip)
        self._bind_tip(plate, tip)

    def _bind_tip(self, item, text):
        self.tag_bind(item, "<Enter>", lambda e, t=text: self._enter(e, t))
        self.tag_bind(item, "<Motion>", lambda e, t=text: self._enter(e, t))
        self.tag_bind(item, "<Leave>", lambda _e: self.tooltip.hide())

    def _enter(self, event, text):
        self.tooltip.show(
            text, self.winfo_rootx() + event.x, self.winfo_rooty() + event.y
        )


class Scanner:
    """Runs discovery off the UI thread and reports back through a queue."""

    def __init__(self, options):
        self.options = options
        self.results = queue.Queue()
        self._thread = None

    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        if self.busy:
            return False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return True

    def _run(self):
        started = time.monotonic()
        try:
            iface = self.options.get("iface")
            if not iface:
                candidates = candidate_interfaces()
                if not candidates:
                    raise TransportError("no usable network interface found")
                iface = candidates[0]
            with HomePlugSocket(
                iface,
                timeout=self.options.get("timeout", 0.6),
                retries=self.options.get("retries", 2),
            ) as sock:
                topo = discover(
                    sock,
                    probe_remote=self.options.get("probe_remote", True),
                    read_names=self.options.get("read_names", True),
                )
            matrix = build(topo.views, nodes=list(topo.adapters))
            self.results.put(("ok", (topo, matrix, time.monotonic() - started)))
        except CapabilityError as exc:
            self.results.put(("capability", str(exc)))
        except (TransportError, SystemExit) as exc:
            self.results.put(("error", str(exc)))
        except Exception as exc:  # a scan must never kill the window
            LOG.exception("scan failed")
            self.results.put(("error", f"{type(exc).__name__}: {exc}"))


def _style_dark(root) -> None:
    """Make the ttk chrome match the canvas; the default theme ignores colour."""
    style = ttk.Style(root)
    try:
        style.theme_use("clam")  # the stock themes hard-code light colours
    except tk.TclError:
        pass
    style.configure(
        ".", background=PANEL, foreground=TEXT, fieldbackground=PANEL,
        bordercolor=NODE_EDGE, lightcolor=PANEL, darkcolor=PANEL,
        focuscolor=ACCENT, font=ui_font(10),
    )
    style.configure("TFrame", background=PANEL)
    style.configure("TLabel", background=PANEL, foreground=TEXT_DIM)
    style.configure(
        "TButton", background="#21262d", foreground=TEXT,
        borderwidth=1, focusthickness=0, padding=(12, 4),
    )
    style.map(
        "TButton",
        background=[("active", "#30363d"), ("disabled", PANEL)],
        foreground=[("disabled", TEXT_DIM)],
    )
    style.configure(
        "TCheckbutton", background=PANEL, foreground=TEXT_DIM,
        indicatorcolor=PANEL, focuscolor=PANEL,
    )
    style.map("TCheckbutton", background=[("active", PANEL)])
    style.configure(
        "TCombobox", fieldbackground="#0d1117", foreground=TEXT,
        background="#21262d", arrowcolor=TEXT_DIM, bordercolor=NODE_EDGE,
        insertcolor=TEXT,
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", "#0d1117")],
        foreground=[("readonly", TEXT)],
    )
    # The dropdown list is not a ttk widget, so it is themed through options.
    root.option_add("*TCombobox*Listbox.font", ui_font(10))
    root.option_add("*TCombobox*Listbox.background", "#161b22")
    root.option_add("*TCombobox*Listbox.foreground", TEXT)
    root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
    root.option_add("*TCombobox*Listbox.selectForeground", BG)
    for widget in ("TEntry", "TSpinbox"):
        style.configure(
            widget, fieldbackground="#0d1117", foreground=TEXT,
            insertcolor=TEXT, bordercolor=NODE_EDGE, arrowcolor=TEXT_DIM,
        )


class App(tk.Tk):
    def __init__(self, options):
        super().__init__()
        set_scale(options.get("font_scale", 1.0))
        apply_font = pick_family()  # resolve before any widget is styled
        LOG.debug("using font family %s", apply_font)
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            try:
                tkfont.nametofont(name).configure(family=apply_font)
            except tk.TclError:
                pass
        _style_dark(self)

        self.title("plcmon - powerline network")
        self.geometry(f"{px(1120)}x{px(720)}")
        self.minsize(px(620), px(480))
        self.configure(background=BG)

        self.options = options
        self.demo = bool(options.get("demo"))
        self.scanner = Scanner(options)
        self.auto = tk.BooleanVar(value=options.get("auto", True) and not self.demo)
        self.interval = tk.IntVar(value=int(options.get("interval", 30)))
        self.iface_var = tk.StringVar(value=options.get("iface") or "auto")
        self._next_scan = None

        self._build_toolbar()
        self.diagram = Diagram(self)
        self.diagram.pack(fill="both", expand=True)
        self._build_statusbar()

        self.bind("<F5>", lambda _e: self.scan())
        self.bind("<Control-r>", lambda _e: self.scan())
        self.bind("<Escape>", lambda _e: self.destroy())

        self.after(120, self._poll)
        if self.demo:
            self.after(50, self._load_demo)
        else:
            self.after(200, self.scan)

    def _load_demo(self):
        from .sample import sample_topology

        topo, matrix = sample_topology()
        self.diagram.set_data(topo, matrix)
        self.status.set(
            f"demo data — no adapters were contacted    "
            f"network “{topo.network_name}”"
        )

    def _build_toolbar(self):
        bar = ttk.Frame(self, padding=(12, 9))
        bar.pack(fill="x")
        self.refresh_button = ttk.Button(bar, text="Rescan", command=self.scan)
        self.refresh_button.pack(side="left")
        ttk.Checkbutton(
            bar, text="auto", variable=self.auto, command=self._reschedule
        ).pack(side="left", padx=(12, 3))
        ttk.Spinbox(
            bar, from_=5, to=3600, width=5, textvariable=self.interval,
            command=self._reschedule, font=ui_font(10),
        ).pack(side="left")
        ttk.Label(bar, text="s").pack(side="left", padx=(3, 14))
        ttk.Label(bar, text="interface").pack(side="left")
        # A dropdown rather than free text: "which interface?" is not obvious,
        # and only physical, up interfaces can reach an adapter anyway.
        self.iface_box = ttk.Combobox(
            bar, textvariable=self.iface_var, width=12,
            values=self._iface_choices(), font=ui_font(10),
        )
        self.iface_box.pack(side="left", padx=(5, 0))
        self.iface_box.bind("<Return>", lambda _e: self.scan())
        self.iface_box.bind("<<ComboboxSelected>>", lambda _e: self.scan())
        ttk.Label(
            bar, text="(the NIC cabled to an adapter)", foreground=TEXT_DIM
        ).pack(side="left", padx=(8, 0))

    def _iface_choices(self):
        """"auto" plus every interface that could plausibly reach an adapter."""
        try:
            candidates = candidate_interfaces()
        except TransportError as exc:
            LOG.debug("could not list interfaces: %s", exc)
            candidates = []
        return ["auto"] + candidates

    def _build_statusbar(self):
        frame = ttk.Frame(self, padding=(12, 7))
        frame.pack(fill="x")
        self.status = tk.StringVar(value="starting")
        ttk.Label(frame, textvariable=self.status).pack(side="left")
        ttk.Label(frame, text=f"plcmon {__version__}").pack(side="right")

    # -- scanning ----------------------------------------------------------

    def scan(self):
        if self.demo:
            self._load_demo()
            return
        iface = self.iface_var.get().strip()
        self.options["iface"] = None if iface in ("", "auto") else iface
        self.scanner.options = self.options
        if not self.scanner.start():
            return
        self.refresh_button.config(state="disabled")
        self.status.set("scanning...")

    def _poll(self):
        try:
            while True:
                kind, payload = self.scanner.results.get_nowait()
                self._handle(kind, payload)
        except queue.Empty:
            pass
        self.after(120, self._poll)

    def _handle(self, kind, payload):
        self.refresh_button.config(state="normal")
        if kind == "ok":
            topo, matrix, elapsed = payload
            self.diagram.set_data(topo, matrix)
            parts = [f"{len(topo.adapters)} adapter(s)", topo.iface]
            if topo.network_name:
                parts.append(f"network “{topo.network_name}”")
            parts.append(f"scanned in {elapsed:.1f}s at {time.strftime('%H:%M:%S')}")
            if topo.warnings:
                parts.append(f"{len(topo.warnings)} warning(s)")
            self.status.set("    ".join(parts))
            if not topo.adapters:
                self.diagram.set_message(
                    f"No adapter answered on {topo.iface}.\n\n"
                    "Check that this machine is cabled to a powerline adapter, "
                    "and that nothing filters EtherType 0x88E1."
                )
        elif kind == "capability":
            self.diagram.set_message(payload)
            self.status.set("needs CAP_NET_RAW")
        else:
            self.diagram.set_message(f"Scan failed.\n\n{payload}")
            self.status.set("error")
        self._reschedule()

    def _reschedule(self):
        if self._next_scan is not None:
            self.after_cancel(self._next_scan)
            self._next_scan = None
        if self.auto.get() and not self.demo:
            delay = max(5, int(self.interval.get() or 30)) * 1000
            self._next_scan = self.after(delay, self.scan)


def run(options) -> int:
    App(options).mainloop()
    return 0
