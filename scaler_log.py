"""
Shared console logging for the scaler scripts.

Three levels of output:
  -q / --quiet    summaries, warnings and errors only
  (default)       also one line per changed row ("detail"), as before
  -v / --verbose  also debug output

Usage in a script:
    import scaler_log
    log = scaler_log.get("executor")
    ...
    parser = argparse.ArgumentParser()
    scaler_log.add_arguments(parser)
    args = parser.parse_args()
    scaler_log.setup_from_args(args)
    log.detail("[CREATURE] entry=123 ...")   # per-row line, hidden by -q
    log.info("Creatures updated: 42")         # summary, always shown
"""
import logging
import sys

DETAIL = 15  # between DEBUG (10) and INFO (20)
logging.addLevelName(DETAIL, "DETAIL")


class _ScalerLogger(logging.Logger):
    def detail(self, msg, *args, **kwargs):
        if self.isEnabledFor(DETAIL):
            self._log(DETAIL, msg, args, **kwargs)


logging.setLoggerClass(_ScalerLogger)

_ROOT_NAME = "scaler"


class _Formatter(logging.Formatter):
    """Plain messages for normal output (same look as the old print()
    lines); a level prefix only for warnings and errors."""

    def format(self, record):
        msg = record.getMessage()
        if record.levelno >= logging.ERROR:
            return f"[ERROR] {msg}"
        if record.levelno >= logging.WARNING:
            return f"[WARN] {msg}"
        return msg


def get(name):
    return logging.getLogger(f"{_ROOT_NAME}.{name}")


def setup(verbosity=0):
    """verbosity: -1 quiet, 0 default, 1 verbose."""
    level = {-1: logging.INFO, 0: DETAIL, 1: logging.DEBUG}.get(verbosity, DETAIL)
    root = logging.getLogger(_ROOT_NAME)
    root.setLevel(level)
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(_Formatter())
        root.addHandler(handler)
    root.propagate = False


def add_arguments(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("-q", "--quiet", action="store_true",
                       help="Only print summaries, warnings and errors (no per-row lines)")
    group.add_argument("-v", "--verbose", action="store_true", help="Also print debug output")


def setup_from_args(args):
    setup(-1 if getattr(args, "quiet", False) else 1 if getattr(args, "verbose", False) else 0)


# Sensible default so modules that log before setup() still print something.
setup(0)
