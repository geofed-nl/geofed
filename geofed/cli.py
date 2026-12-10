"""The geofed command:

    geofed serve [--region FILE] [--data DIR] [--port 8000] ...   run a node
    geofed crawl ...                                              the command-line crawler (geofed.crawler)
    geofed admin set-password --data DIR                          the admin password (geofed.admin)
    geofed i18n build ...                                         the page per language (geofed.i18n)
    geofed version

Installed with `pip install .` (or pipx); `python -m geofed ...` works the same from a checkout.

`serve` takes the settings people change by hand as flags. Each flag sets its GEOFED_* variable,
so there is one way a node is configured: a flag wins over the environment, and the environment
(see Configuration in the README) still covers everything else. No flag for the password: on a
command line it would show in the process list (use GEOFED_ADMIN_PASSWORD or `admin set-password`)."""
from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from typing import Any

from . import __version__

# flag, variable, help; the default shown is the variable's current value, else the node's own
SERVE: list[tuple[str, str, str]] = [
    ("--id", "GEOFED_NODE_ID", "the node's id (default: from the name under --domain, else made up once and kept)"),
    ("--url", "GEOFED_URL", "the address other nodes reach this one at (default: http://<host>:<port>)"),
    ("--data", "GEOFED_DATA_DIR", "where the node keeps its data (default: in memory only)"),
    ("--region", "GEOFED_REGION", "the node's outline: a GeoJSON file, or minLon,minLat,maxLon,maxLat "
                                  "(default: none; set it on the settings page)"),
    ("--role", "GEOFED_ROLE", "crawl or aggregator (default: aggregator with --children, else crawl)"),
    ("--children", "GEOFED_CHILDREN", "an aggregator's regions directly below it, comma separated"),
    ("--seeds", "GEOFED_SEEDS", "node addresses to join the federation through, comma separated"),
    ("--domain", "GEOFED_DOMAIN", "the federation's domain, e.g. geofed.nl"),
    ("--index", "GEOFED_INDEX", "a crawl node's index: memory or sqlite (default: memory)"),
    ("--lang", "GEOFED_LANG", "the page's language (default: nl)"),
    ("--langs", "GEOFED_LANGS", "the languages the page is served in, comma separated (default: --lang)"),
    ("--log", "GEOFED_LOG", "log level: DEBUG, INFO, WARNING (default: INFO)"),
]
LOCAL = ("0.0.0.0", "::", "")
# Python's logging also takes WARN and FATAL; uvicorn only its own names (anything else: its default)
UVICORN_LEVELS = {"critical": "critical", "fatal": "critical", "error": "error", "warning": "warning",
                  "warn": "warning", "info": "info", "debug": "debug"}


def serve_parser(prog: str) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog=prog, description="Run a geofed node.",
                                 epilog="Every other setting: the GEOFED_* variables in the README (Configuration).")
    ap.add_argument("--host", default=os.environ.get("GEOFED_HOST", "127.0.0.1"),
                    help="the address to listen on (default: 127.0.0.1, this machine only; 0.0.0.0 for everyone)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("GEOFED_PORT", "8000")),
                    help="the port to listen on (default: 8000)")
    ap.add_argument("--reload", action="store_true", help="restart when the code changes (development)")
    for flag, var, text in SERVE:
        ap.add_argument(flag, metavar=var.removeprefix("GEOFED_"), help=f"{text} [{var}]")
    return ap


def serve(argv: list[str], prog: str, run: Callable[..., Any] | None = None) -> int:
    a = serve_parser(prog).parse_args(argv)
    for flag, var, _ in SERVE:
        value = getattr(a, flag[2:].replace("-", "_"))
        if value is not None:
            os.environ[var] = value
    if "GEOFED_URL" not in os.environ:
        os.environ["GEOFED_URL"] = f"http://{'127.0.0.1' if a.host in LOCAL else a.host}:{a.port}"
    if run is None:
        import uvicorn
        run = uvicorn.run
    # the app reads the environment when geofed.server is imported, which uvicorn does now
    level = os.environ.get("GEOFED_LOG", "info").lower()
    run("geofed.server:app", host=a.host, port=a.port, reload=a.reload,
        log_level=UVICORN_LEVELS.get(level))
    return 0


def _crawl(argv: list[str], prog: str) -> int:
    from .crawler.__main__ import main
    main(argv, prog)
    return 0


def _admin(argv: list[str], prog: str) -> int:
    from .admin import main
    main(argv, prog)
    return 0


def _i18n(argv: list[str], prog: str) -> int:
    from .i18n import main
    return main(argv, prog)


COMMANDS: dict[str, tuple[Callable[[list[str], str], int], str]] = {
    "serve": (serve, "run a node"),
    "crawl": (_crawl, "the command-line crawler: boundary, discover, crawl, news"),
    "admin": (_admin, "the node's admin password"),
    "i18n": (_i18n, "compile the page per language"),
}


def usage() -> str:
    lines = [f"geofed {__version__}: a geographically federated search engine", "", "usage: geofed <command> ...", ""]
    lines += [f"  {name:<8} {text}" for name, (_, text) in COMMANDS.items()]
    lines += ["  version  print the version", "", "geofed <command> --help for its options."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] in ("-h", "--help", "help"):
        print(usage())
        return 0
    if args[0] in ("version", "--version"):
        print(__version__)
        return 0
    if args[0] not in COMMANDS:
        print(f"geofed: no command {args[0]!r}\n\n{usage()}", file=sys.stderr)
        return 2
    command, _ = COMMANDS[args[0]]
    return command(args[1:], f"geofed {args[0]}")
