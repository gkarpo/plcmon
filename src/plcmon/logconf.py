"""Logging setup: rotating file log plus a console handler.

Layer-2 protocol work fails in opaque ways (a silent adapter looks identical to
a wrong EtherType filter, a missing capability or a firmware that only speaks
the other MMV), so every frame sent and received gets a summary line at DEBUG.
The file log is always on at DEBUG; the console level follows -v/-vv.

Hex dumps of the frames go to a separate logger that only -vv switches on.
Adapters return their encryption keys alongside their names, so the transport
also withholds any payload that could contain them, and the log file is created
readable by its owner only.
"""

import logging
import logging.handlers
import os
from pathlib import Path

LOGGER_NAME = "plcmon"

#: Raw frame dumps; silent unless setup() was given verbosity 2 or more.
FRAMES = logging.getLogger(f"{LOGGER_NAME}.frames")

_CONSOLE_LEVELS = {0: logging.WARNING, 1: logging.INFO}


def default_log_dir() -> Path:
    """XDG state directory for the log file."""
    base = os.environ.get("XDG_STATE_HOME")
    root = Path(base) if base else Path.home() / ".local" / "state"
    return root / "plcmon"


class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating log whose files are created with mode 0600.

    An existing file keeps its mode: changing it would be destructive when
    ``--log-file`` names something shared, such as /dev/null, under sudo.
    """

    def _open(self):
        return open(
            self.baseFilename,
            self.mode,
            encoding=self.encoding,
            opener=lambda path, flags: os.open(path, flags, 0o600),
        )


def setup(verbosity: int = 0, log_file=None, file_level=logging.DEBUG) -> logging.Logger:
    """Configure and return the package logger.

    :param verbosity: 0 = warnings only on console, 1 = info, 2+ = debug plus
        frame hex dumps, on the console and in the file.
    :param log_file: path for the rotating log, ``None`` for the default
        location, or ``False`` to disable file logging entirely.
    """
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()
    logger.propagate = False
    FRAMES.setLevel(logging.DEBUG if verbosity >= 2 else logging.WARNING)

    console = logging.StreamHandler()
    console.setLevel(_CONSOLE_LEVELS.get(verbosity, logging.DEBUG))
    console.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    logger.addHandler(console)

    if log_file is not False:
        path = Path(log_file) if log_file else default_log_dir() / "plcmon.log"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handler = _PrivateRotatingFileHandler(
                path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
            )
            handler.setLevel(file_level)
            handler.setFormatter(
                logging.Formatter(
                    "%(asctime)s %(levelname)-8s %(name)s %(message)s",
                    datefmt="%Y-%m-%dT%H:%M:%S",
                )
            )
            logger.addHandler(handler)
            logger.debug("logging to %s", path)
        except OSError as exc:
            # A missing log file must never stop a diagnostic run.
            logger.warning("could not open log file %s: %s", path, exc)

    return logger


def get_logger(suffix: str = "") -> logging.Logger:
    return logging.getLogger(f"{LOGGER_NAME}.{suffix}" if suffix else LOGGER_NAME)


def hexdump(data: bytes, width: int = 16) -> str:
    """Compact hex dump for DEBUG logging of raw frames."""
    lines = []
    for off in range(0, len(data), width):
        chunk = data[off : off + width]
        hexpart = " ".join(f"{b:02x}" for b in chunk)
        text = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"  {off:04x}  {hexpart:<{width * 3}} |{text}|")
    return "\n".join(lines)
