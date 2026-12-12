"""Command line interface."""

import argparse
import json
import sys
import time
from typing import Optional

from . import __version__
from .discovery import discover, find_local
from .logconf import get_logger, setup
from .matrix import build
from .mme import MMEError, format_mac, parse_mac
from .render import (
    Painter,
    display_names,
    render_adapters,
    render_matrix,
    render_pair_detail,
    render_pairs,
    render_warnings,
    short_labels,
    use_color,
)
from .transport import (
    CapabilityError,
    HomePlugSocket,
    TransportError,
    candidate_interfaces,
)

LOG = get_logger("cli")


def pick_interface(explicit: Optional[str], timeout: float, retries: int) -> str:
    """Return the interface to use, probing candidates when none was given."""
    if explicit:
        return explicit
    candidates = candidate_interfaces()
    if not candidates:
        raise SystemExit(
            "No usable network interface found. Name one explicitly with -i."
        )
    if len(candidates) == 1:
        LOG.info("using the only candidate interface: %s", candidates[0])
        return candidates[0]
    for iface in candidates:
        LOG.info("probing %s for powerline adapters", iface)
        try:
            with HomePlugSocket(iface, timeout=timeout, retries=0) as sock:
                if find_local(sock, duration=0.8):
                    LOG.info("found adapters on %s", iface)
                    return iface
        except TransportError as exc:
            LOG.debug("%s unusable: %s", iface, exc)
    raise SystemExit(
        "No adapter answered on any of: "
        + ", ".join(candidates)
        + ".\nPick one with -i, or check that the machine is cabled to an adapter."
    )


def resolve(reference: str, topo, labels) -> str:
    """Resolve a reference to one adapter.

    Accepts the short label (A/B/C), the friendly name set in Cockpit (exact,
    then unique case-insensitive substring), a full MAC, or a MAC suffix.
    """
    ref = reference.strip().lower()
    for mac, label in labels.items():
        if label.lower() == ref:
            return mac
    for mac, adapter in topo.adapters.items():
        for candidate in (adapter.name, adapter.model):
            if candidate and candidate.lower() == ref:
                return mac
    partial = [
        mac
        for mac, adapter in topo.adapters.items()
        if adapter.name and ref in adapter.name.lower()
    ]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        raise SystemExit(
            f"{reference!r} matches several adapters: "
            + ", ".join(f"{topo.adapters[m].name} ({m})" for m in partial)
        )
    try:
        mac = format_mac(parse_mac(ref))
    except MMEError:
        mac = None
    if mac in topo.adapters:
        return mac
    matches = [m for m in topo.adapters if m.replace(":", "").endswith(ref.replace(":", ""))]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise SystemExit(f"{reference!r} matches several adapters: {', '.join(matches)}")
    known = ", ".join(
        f"{labels[m]}={topo.adapters[m].display}"
        for m in sorted(topo.adapters, key=lambda x: labels[x])
    )
    raise SystemExit(f"unknown adapter {reference!r}. Known: {known or '(none)'}")


def run_discovery(args):
    iface = pick_interface(args.iface, args.timeout, args.retries)
    with HomePlugSocket(iface, timeout=args.timeout, retries=args.retries) as sock:
        return discover(
            sock,
            probe_remote=not args.no_remote,
            read_names=not args.no_names,
        )


def cmd_discover(args) -> int:
    topo = run_discovery(args)
    paint = Painter(use_color())
    labels = short_labels(topo)
    if args.json:
        print(
            json.dumps(
                {
                    "interface": topo.iface,
                    "adapters": [topo.adapters[m].as_dict() for m in sorted(topo.adapters)],
                    "warnings": topo.warnings,
                },
                indent=2,
            )
        )
        return 0 if topo.adapters else 1
    if not topo.adapters:
        print(render_warnings(topo, paint) or "No adapters found.")
        return 1
    print(render_adapters(topo, labels, paint))
    warnings = render_warnings(topo, paint)
    if warnings:
        print("\n" + warnings)
    return 0


def _matrix_from(topo):
    return build(topo.views, nodes=list(topo.adapters))


def cmd_matrix(args) -> int:
    topo = run_discovery(args)
    paint = Painter(use_color())
    labels = short_labels(topo)
    matrix = _matrix_from(topo)
    if args.json:
        print(
            json.dumps(
                {
                    "interface": topo.iface,
                    "labels": labels,
                    "adapters": [topo.adapters[m].as_dict() for m in sorted(topo.adapters)],
                    "matrix": matrix.as_dict(),
                    "warnings": topo.warnings,
                },
                indent=2,
            )
        )
        return 0 if matrix.directions else 1
    if not topo.adapters:
        print(render_warnings(topo, paint) or "No adapters found.")
        return 1
    print(render_adapters(topo, labels, paint))
    print()
    print(render_matrix(matrix, labels, paint))
    print()
    print(render_pairs(matrix, display_names(topo, labels), paint))
    warnings = render_warnings(topo, paint)
    if warnings:
        print("\n" + warnings)
    return 0


def cmd_pair(args) -> int:
    topo = run_discovery(args)
    paint = Painter(use_color())
    labels = short_labels(topo)
    matrix = _matrix_from(topo)
    a = resolve(args.a, topo, labels)
    b = resolve(args.b, topo, labels)
    if args.json:
        forward = matrix.get(a, b)
        reverse = matrix.get(b, a)
        print(
            json.dumps(
                {
                    "a": a,
                    "a_name": topo.adapters[a].name,
                    "b": b,
                    "b_name": topo.adapters[b].name,
                    "a_to_b": forward.as_dict() if forward else None,
                    "b_to_a": reverse.as_dict() if reverse else None,
                },
                indent=2,
            )
        )
        return 0 if (forward or reverse) else 1
    print(render_pair_detail(matrix, a, b, display_names(topo, labels), paint))
    return 0


def cmd_gui(args) -> int:
    """Open the diagram window."""
    try:
        from .gui import run
    except ImportError as exc:  # Tk missing from this Python build
        print(
            f"error: the diagram window needs tkinter, which this interpreter "
            f"lacks ({exc}). On Debian/Ubuntu: sudo apt install python3-tk",
            file=sys.stderr,
        )
        return 1

    options = {
        "iface": args.iface,
        "timeout": args.timeout,
        "retries": args.retries,
        "probe_remote": not args.no_remote,
        "read_names": not args.no_names,
        "auto": not args.no_auto,
        "interval": args.interval,
        "demo": args.demo,
        "font_scale": args.font_scale,
    }
    return run(options)


def cmd_watch(args) -> int:
    paint = Painter(use_color())
    previous = {}
    try:
        while True:
            started = time.time()
            topo = run_discovery(args)
            labels = short_labels(topo)
            names = display_names(topo, labels)
            matrix = _matrix_from(topo)
            stamp = time.strftime("%H:%M:%S")
            if args.json:
                print(
                    json.dumps(
                        {
                            "timestamp": stamp,
                            "matrix": matrix.as_dict(),
                            "warnings": topo.warnings,
                        }
                    ),
                    flush=True,
                )
            else:
                print(paint(f"=== {stamp}  {topo.iface} ===", "bold"))
                print(render_matrix(matrix, labels, paint))
                changes = []
                for key, direction in matrix.directions.items():
                    was = previous.get(key)
                    now = direction.mbps
                    if was is not None and now is not None and was != now:
                        delta = now - was
                        src, dst = key
                        changes.append(
                            f"  {names.get(src, src)} -> {names.get(dst, dst)}: "
                            f"{was} -> {now} Mbps ({delta:+d})"
                        )
                if changes:
                    print(paint("changes since last pass:", "bold"))
                    print("\n".join(changes))
                print(flush=True)
            previous = {k: d.mbps for k, d in matrix.directions.items()}
            elapsed = time.time() - started
            time.sleep(max(0.0, args.interval - elapsed))
    except KeyboardInterrupt:
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="plcmon",
        description=(
            "Discover HomePlug AV/AV2 powerline adapters (devolo dLAN and other "
            "Qualcomm/Atheros-based gear) and read the two-way PHY rate between "
            "any pair."
        ),
        epilog=(
            "Needs CAP_NET_RAW, because adapters in bridge mode have no IP "
            "address. Run it with sudo; if it is refused, the error explains "
            "how to grant the capability to this interpreter instead."
        ),
    )
    parser.add_argument("--version", action="version", version=f"plcmon {__version__}")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-i", "--iface", help="network interface cabled to an adapter (default: probe)"
    )
    common.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="-v for progress, -vv for debug output with frame hex dumps",
    )
    common.add_argument("--json", action="store_true", help="machine-readable output")
    common.add_argument(
        "--timeout",
        type=float,
        default=0.6,
        help="seconds to wait for each reply (default: 0.6)",
    )
    common.add_argument(
        "--retries", type=int, default=2, help="retries per request (default: 2)"
    )
    common.add_argument(
        "--no-remote",
        action="store_true",
        help="skip querying remote adapters; only the local adapter's view "
        "(faster, but rates cannot be cross-checked)",
    )
    common.add_argument(
        "--no-names",
        action="store_true",
        help="skip reading each adapter's PIB for its devolo Cockpit name "
        "(one fewer round trip per adapter)",
    )
    common.add_argument(
        "--log-file",
        help="path for the rotating debug log (default: "
        "$XDG_STATE_HOME/plcmon/plcmon.log)",
    )
    common.add_argument(
        "--no-log-file", action="store_true", help="do not write a log file"
    )

    subs = parser.add_subparsers(dest="command")

    sub = subs.add_parser(
        "discover", parents=[common], help="list the adapters that were found"
    )
    sub.set_defaults(func=cmd_discover)

    sub = subs.add_parser(
        "matrix",
        parents=[common],
        help="full two-way rate matrix between every pair (default)",
    )
    sub.set_defaults(func=cmd_matrix)

    sub = subs.add_parser(
        "pair", parents=[common], help="both directions for one pair, with provenance"
    )
    sub.add_argument("a", help="first adapter: MAC, MAC suffix, or label from 'discover'")
    sub.add_argument("b", help="second adapter")
    sub.set_defaults(func=cmd_pair)

    sub = subs.add_parser(
        "gui",
        parents=[common],
        help="open a diagram window: adapters as nodes, an arrow per direction",
    )
    sub.add_argument(
        "--interval", type=float, default=30.0, help="auto-rescan seconds (default: 30)"
    )
    sub.add_argument(
        "--no-auto", action="store_true", help="do not rescan automatically"
    )
    sub.add_argument(
        "--font-scale",
        type=float,
        default=1.3,
        metavar="N",
        help="size of text and nodes; 1.0 is compact, 1.5 is large (default: 1.3)",
    )
    sub.add_argument(
        "--demo",
        action="store_true",
        help="show a synthetic network instead of scanning, to preview the layout",
    )
    sub.set_defaults(func=cmd_gui)

    sub = subs.add_parser("watch", parents=[common], help="re-measure on an interval")
    sub.add_argument(
        "--interval", type=float, default=30.0, help="seconds between passes (default: 30)"
    )
    sub.set_defaults(func=cmd_watch)

    return parser


COMMANDS = ("discover", "matrix", "pair", "watch", "gui")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # "matrix" is the default: allow `plcmon -v` as well as `plcmon matrix -v`.
    # Subparser options must follow the command, so testing the first token is
    # enough to tell a bare invocation from an explicit one.
    if not argv or (argv[0] not in COMMANDS and argv[0] not in ("-h", "--help", "--version")):
        argv = ["matrix"] + argv

    parser = build_parser()
    args = parser.parse_args(argv)
    setup(
        verbosity=args.verbose,
        log_file=False if args.no_log_file else args.log_file,
    )
    LOG.debug("plcmon %s invoked as: %s", __version__, " ".join(argv))
    try:
        return args.func(args)
    except CapabilityError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 77
    except TransportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except MMEError as exc:
        print(f"protocol error: {exc}", file=sys.stderr)
        return 1


def main_gui(argv=None) -> int:
    """Entry point for the ``plcmon-gui`` launcher: defaults to the window."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in COMMANDS:
        argv = ["gui"] + argv
    return main(argv)


if __name__ == "__main__":
    sys.exit(main())
