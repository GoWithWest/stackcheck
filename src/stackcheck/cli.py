"""Command line entry point."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

from . import __version__
from .check import check, exit_code
from .config import ConfigError, load_desired, load_runbook
from .docker import DockerClient, DockerError, load_snapshot

EXIT_ERROR = 3


class _Parser(argparse.ArgumentParser):
    # argparse exits 2 on bad usage, which would read as "critical" to cron.
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EXIT_ERROR, f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(
        prog="stackcheck",
        description="Compare the containers Docker runs with your desired-state file "
        "and print each problem with its severity and the exact fix.",
        epilog="Exit codes: 0 ok, 1 warnings, 2 critical, 3 error (bad config, Docker unreachable).",
    )
    p.add_argument("-d", "--desired", default=os.environ.get("STACKCHECK_DESIRED", "desired-state.yml"),
                   help="desired-state YAML (default: ./desired-state.yml, env STACKCHECK_DESIRED)")
    p.add_argument("-r", "--runbook", default=os.environ.get("STACKCHECK_RUNBOOK"),
                   help="runbook YAML (default: ./runbook.yml if it exists, else built-in fixes; "
                   "env STACKCHECK_RUNBOOK)")
    src = p.add_mutually_exclusive_group()
    src.add_argument("-H", "--docker-host", default=None,
                     help="Docker endpoint, unix:///path or tcp://host:port "
                     "(default: $DOCKER_HOST or unix:///var/run/docker.sock)")
    src.add_argument("--snapshot", metavar="FILE",
                     help="read `docker inspect $(docker ps -aq)` output from FILE instead of Docker")
    p.add_argument("--json", action="store_true", help="print JSON instead of text")
    p.add_argument("-q", "--quiet", action="store_true", help="print nothing when there are no problems")
    p.add_argument("--version", action="version", version=f"stackcheck {__version__}")
    return p


def render_text(problems, n_containers: int) -> str:
    if not problems:
        return f"stackcheck: ok, {n_containers} containers match the desired state"
    counts = {s: sum(p.severity == s for p in problems) for s in ("critical", "warning", "info")}
    head = ", ".join(f"{n} {s}" for s, n in counts.items() if n)
    lines = [f"stackcheck: {len(problems)} problem{'s' if len(problems) != 1 else ''} "
             f"({head}) across {n_containers} containers", ""]
    w_kind = max(len(p.kind) for p in problems)
    w_name = max(len(p.container) for p in problems)
    for p in problems:
        lines.append(f"{p.severity.upper():<8}  {p.kind:<{w_kind}}  {p.container:<{w_name}}  {p.detail}")
        lines.append(f"{'':<8}  fix: {p.fix}")
    return "\n".join(lines)


def render_json(problems, n_containers: int, code: int) -> str:
    counts = {s: sum(p.severity == s for p in problems) for s in ("critical", "warning", "info")}
    doc = {
        "version": __version__,
        "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ok": not problems,
        "exit_code": code,
        "containers": n_containers,
        "counts": counts,
        "problems": [p.to_dict() for p in problems],
    }
    return json.dumps(doc, indent=2)


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    runbook = args.runbook
    if runbook is None and os.path.exists("runbook.yml"):
        runbook = "runbook.yml"
    try:
        declared = load_desired(args.desired)
        rules = load_runbook(runbook)
        if args.snapshot:
            inspected = load_snapshot(args.snapshot)
        else:
            inspected = DockerClient(args.docker_host).containers()
    except (ConfigError, DockerError) as exc:
        if args.json:
            print(json.dumps({"version": __version__, "ok": False, "exit_code": EXIT_ERROR,
                              "error": str(exc)}, indent=2))
        else:
            print(f"stackcheck: error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    problems = check(declared, inspected, rules)
    code = exit_code(problems)
    if args.json:
        print(render_json(problems, len(inspected), code))
    elif problems or not args.quiet:
        print(render_text(problems, len(inspected)))
    return code
