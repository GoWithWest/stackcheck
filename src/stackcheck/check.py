"""Compare declared state with what Docker reports and produce problems."""

from __future__ import annotations

import re
import string
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from .config import SEVERITIES, Declared, Rule

EXIT_OK, EXIT_WARNING, EXIT_CRITICAL = 0, 1, 2

# A running container counts as crash-looping when Docker has restarted it at
# least this many times and the latest start was within this many seconds.
CRASH_RESTARTS = 3
CRASH_WINDOW_S = 300


@dataclass
class Container:
    name: str
    status: str  # running | exited | restarting | paused | created | dead | removing
    image: str
    exit_code: int | None = None
    health: str | None = None  # starting | healthy | unhealthy | None (no healthcheck)
    restart_count: int = 0
    restarting: bool = False
    started_at: datetime | None = None

    @classmethod
    def from_inspect(cls, d: dict) -> "Container":
        st = d.get("State") or {}
        health = (st.get("Health") or {}).get("Status")
        return cls(
            name=(d.get("Name") or d.get("Id", "?")[:12]).lstrip("/"),
            status=st.get("Status") or "unknown",
            image=(d.get("Config") or {}).get("Image") or d.get("Image") or "",
            exit_code=st.get("ExitCode"),
            health=health,
            restart_count=int(d.get("RestartCount") or 0),
            restarting=bool(st.get("Restarting")),
            started_at=parse_time(st.get("StartedAt")),
        )


@dataclass
class Problem:
    kind: str
    container: str
    severity: str
    detail: str
    fix: str
    note: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def parse_time(value) -> datetime | None:
    """Parse Docker's RFC 3339 timestamps (nanosecond precision, 'Z' suffix)."""
    if not value or not isinstance(value, str) or value.startswith("0001-01-01"):
        return None
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)?$", value)
    if not m:
        return None
    base, frac, tz = m.groups()
    frac = (frac or ".0")[:7]  # Python handles microseconds, Docker sends nanoseconds
    tz = "+00:00" if tz in (None, "Z") else tz
    try:
        return datetime.fromisoformat(f"{base}{frac}{tz}")
    except ValueError:
        return None


def normalize_image(ref: str) -> str:
    """Normalize an image reference so 'nginx' == 'docker.io/library/nginx:latest'."""
    ref = ref.strip()
    if not ref or ref.startswith("sha256:"):
        return ref
    digest = ""
    if "@" in ref:
        ref, digest = ref.split("@", 1)
        digest = "@" + digest
    parts = ref.split("/")
    if len(parts) == 1 or not ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        if len(parts) == 1:
            parts = ["library"] + parts
        parts = ["docker.io"] + parts
    if parts[0] == "index.docker.io":
        parts[0] = "docker.io"
    last = parts[-1]
    if ":" not in last and not digest:
        parts[-1] = last + ":latest"
    return "/".join(parts) + digest


class _Keep(dict):
    """format_map helper: leave unknown {placeholders} as they are."""

    def __missing__(self, key):
        return "{" + key + "}"


def render_fix(template: str, values: dict) -> str:
    try:
        return string.Formatter().vformat(template, (), _Keep(values))
    except (ValueError, IndexError):
        return template  # malformed braces: show the template untouched


def _crash_looping(c: Container, now: datetime) -> bool:
    if c.restarting or c.status == "restarting":
        return True
    if c.status == "running" and c.restart_count >= CRASH_RESTARTS and c.started_at:
        return (now - c.started_at).total_seconds() <= CRASH_WINDOW_S
    return False


def _describe(c: Container) -> str:
    bits = [c.status]
    if c.status in ("exited", "dead") and c.exit_code is not None:
        bits.append(f"exit code {c.exit_code}")
    if c.health:
        bits.append(f"health {c.health}")
    if c.restart_count:
        bits.append(f"{c.restart_count} restarts")
    return ", ".join(bits)


def find_declaration(name: str, declared: list[Declared]) -> Declared | None:
    for d in declared:
        if not d.is_pattern and d.name == name:
            return d
    for d in declared:
        if d.is_pattern and d.matches(name):
            return d
    return None


def check(declared: list[Declared], inspected: list[dict], rules: dict[str, Rule],
          now: datetime | None = None) -> list[Problem]:
    now = now or datetime.now(timezone.utc)
    containers = [Container.from_inspect(d) for d in inspected]
    by_name = {c.name: c for c in containers}
    problems: list[Problem] = []

    def add(kind: str, c: Container | None, name: str, detail: str, decl: Declared | None):
        rule = rules[kind]
        severity = (decl.severity.get(kind) if decl else None) or rule.severity
        template = (decl.fix.get(kind) if decl else None) or rule.fix
        values = {
            "name": name,
            "image": c.image if c else "",
            "expected_image": decl.image if decl and decl.image else "",
            "status": c.status if c else "missing",
            "exit_code": "" if not c or c.exit_code is None else c.exit_code,
            "restart_count": c.restart_count if c else 0,
            "health": (c.health or "") if c else "",
            "note": decl.note if decl else "",
        }
        problems.append(Problem(kind, name, severity, detail, render_fix(template, values),
                                decl.note if decl else None))

    # Declared exact names that do not exist at all.
    for d in declared:
        if d.state == "running" and not d.is_pattern and d.name not in by_name:
            add("missing", None, d.name, "declared running, no container with this name", d)

    for c in containers:
        d = find_declaration(c.name, declared)
        if d is None:
            add("untracked", c, c.name, f"not in desired-state ({_describe(c)}, image {c.image})", None)
            continue
        if d.state == "ignore":
            continue
        if _crash_looping(c, now):
            add("crash_looping", c, c.name, f"keeps restarting ({_describe(c)})", d)
        elif d.state == "running" and c.status != "running":
            add("exited", c, c.name, f"declared running, is {_describe(c)}", d)
        if c.status == "running" and c.health == "unhealthy":
            add("unhealthy", c, c.name, "healthcheck is failing", d)
        if d.image and normalize_image(d.image) != normalize_image(c.image):
            add("image_drift", c, c.name, f"runs {c.image}, declared {d.image}", d)

    rank = {s: i for i, s in enumerate(SEVERITIES)}
    problems.sort(key=lambda p: (rank.get(p.severity, 99), p.container, p.kind))
    return problems


def exit_code(problems: list[Problem]) -> int:
    severities = {p.severity for p in problems}
    if "critical" in severities:
        return EXIT_CRITICAL
    if "warning" in severities:
        return EXIT_WARNING
    return EXIT_OK
