"""Load and validate desired-state.yml and runbook.yml."""

from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatchcase

import yaml

STATES = ("running", "on-demand", "ignore")
SEVERITIES = ("critical", "warning", "info")

# Every problem kind stackcheck can report, with the default severity and fix
# used when the runbook does not mention that kind (or no runbook is given).
KINDS = {
    "missing": {
        "severity": "critical",
        "fix": "docker compose up -d {name}",
    },
    "exited": {
        "severity": "critical",
        "fix": "docker start {name}",
    },
    "crash_looping": {
        "severity": "critical",
        "fix": "docker logs --tail 100 {name}",
    },
    "unhealthy": {
        "severity": "warning",
        "fix": "docker restart {name}",
    },
    "image_drift": {
        "severity": "warning",
        "fix": "docker compose pull {name} && docker compose up -d {name}",
    },
    "untracked": {
        "severity": "warning",
        "fix": "declare {name} in desired-state.yml (state: running | on-demand | ignore), "
        "or remove it: docker rm -f {name}",
    },
}


class ConfigError(Exception):
    """A desired-state or runbook file is missing, unreadable or invalid."""


@dataclass
class Declared:
    name: str  # exact container name, or a glob pattern such as "buildx_*"
    state: str
    note: str
    image: str | None = None
    fix: dict = field(default_factory=dict)  # kind -> fix template override
    severity: dict = field(default_factory=dict)  # kind -> severity override

    @property
    def is_pattern(self) -> bool:
        return any(c in self.name for c in "*?[")

    def matches(self, container_name: str) -> bool:
        if self.is_pattern:
            return fnmatchcase(container_name, self.name)
        return container_name == self.name


@dataclass
class Rule:
    severity: str
    fix: str


def _read_yaml(path: str, what: str):
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except FileNotFoundError:
        raise ConfigError(f"{what} not found: {path}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read {what} {path}: {exc.strerror}") from None
    except yaml.YAMLError as exc:
        raise ConfigError(f"{what} {path} is not valid YAML: {exc}") from None
    return data


def _kind_map(value, where: str, what: str, allowed=None) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: '{what}' must be a mapping of problem kind to value")
    out = {}
    for kind, v in value.items():
        if kind not in KINDS:
            raise ConfigError(f"{where}: unknown problem kind '{kind}' in '{what}' "
                              f"(known: {', '.join(KINDS)})")
        if not isinstance(v, str) or not v.strip():
            raise ConfigError(f"{where}: '{what}.{kind}' must be a non-empty string")
        if allowed and v not in allowed:
            raise ConfigError(f"{where}: '{what}.{kind}' must be one of {', '.join(allowed)}")
        out[kind] = v.strip()
    return out


def parse_desired(data, source: str = "desired-state") -> list[Declared]:
    """Parse the desired-state document.

    Accepted shapes:
      containers:
        nginx: {state: running, note: "..."}
    or
      containers:
        - {name: nginx, state: running, note: "..."}
    """
    if not isinstance(data, dict) or "containers" not in data:
        raise ConfigError(f"{source}: top level must be a mapping with a 'containers' key")
    raw = data["containers"]
    items: list[tuple[str, object]] = []
    if isinstance(raw, dict):
        items = [(str(k), v) for k, v in raw.items()]
    elif isinstance(raw, list):
        for i, entry in enumerate(raw):
            if not isinstance(entry, dict) or not entry.get("name"):
                raise ConfigError(f"{source}: containers[{i}] needs a 'name'")
            items.append((str(entry["name"]), entry))
    elif raw is None:
        items = []
    else:
        raise ConfigError(f"{source}: 'containers' must be a mapping or a list")

    out: list[Declared] = []
    seen = set()
    for name, entry in items:
        where = f"{source}: container '{name}'"
        if name in seen:
            raise ConfigError(f"{where} is declared twice")
        seen.add(name)
        if not isinstance(entry, dict):
            raise ConfigError(f"{where} must be a mapping with 'state' and 'note'")
        state = entry.get("state")
        if state not in STATES:
            raise ConfigError(f"{where}: 'state' must be one of {', '.join(STATES)} (got {state!r})")
        note = entry.get("note")
        if not isinstance(note, str) or not note.strip():
            raise ConfigError(f"{where}: 'note' is required (one line saying what it is and why)")
        image = entry.get("image")
        if image is not None and (not isinstance(image, str) or not image.strip()):
            raise ConfigError(f"{where}: 'image' must be a non-empty string")
        unknown = set(entry) - {"name", "state", "note", "image", "fix", "severity"}
        if unknown:
            raise ConfigError(f"{where}: unknown key(s) {', '.join(sorted(unknown))}")
        out.append(Declared(
            name=name,
            state=state,
            note=note.strip(),
            image=image.strip() if image else None,
            fix=_kind_map(entry.get("fix"), where, "fix"),
            severity=_kind_map(entry.get("severity"), where, "severity", SEVERITIES),
        ))
    return out


def parse_runbook(data, source: str = "runbook") -> dict[str, Rule]:
    """Parse the runbook document into kind -> Rule, filling in defaults.

      problems:
        exited: {severity: critical, fix: "docker start {name}"}
    """
    rules = {k: Rule(v["severity"], v["fix"]) for k, v in KINDS.items()}
    if data is None:
        return rules
    if not isinstance(data, dict) or not isinstance(data.get("problems"), dict):
        raise ConfigError(f"{source}: top level must be a mapping with a 'problems' mapping")
    for kind, entry in data["problems"].items():
        where = f"{source}: problem '{kind}'"
        if kind not in KINDS:
            raise ConfigError(f"{where} is not a known kind (known: {', '.join(KINDS)})")
        if not isinstance(entry, dict):
            raise ConfigError(f"{where} must be a mapping with 'severity' and/or 'fix'")
        unknown = set(entry) - {"severity", "fix"}
        if unknown:
            raise ConfigError(f"{where}: unknown key(s) {', '.join(sorted(unknown))}")
        sev = entry.get("severity", rules[kind].severity)
        if sev not in SEVERITIES:
            raise ConfigError(f"{where}: 'severity' must be one of {', '.join(SEVERITIES)}")
        fix = entry.get("fix", rules[kind].fix)
        if not isinstance(fix, str) or not fix.strip():
            raise ConfigError(f"{where}: 'fix' must be a non-empty string")
        rules[kind] = Rule(sev, fix.strip())
    return rules


def load_desired(path: str) -> list[Declared]:
    return parse_desired(_read_yaml(path, "desired-state file"), path)


def load_runbook(path: str | None) -> dict[str, Rule]:
    if path is None:
        return parse_runbook(None)
    return parse_runbook(_read_yaml(path, "runbook file"), path)
