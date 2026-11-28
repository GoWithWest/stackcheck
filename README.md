# stackcheck

Write down which containers should run on a Docker host and why. stackcheck compares that with what
Docker actually runs and prints every difference with its severity and the exact command that fixes it.

- **One small CLI**, one dependency (PyYAML). Talks to the Docker Engine API over the socket with GET
  requests only; it never starts, stops or changes anything.
- **Two plain YAML files**: `desired-state.yml` (what should exist) and an optional `runbook.yml`
  (problem kind -> severity -> fix command).
- **Text or JSON output, exit codes for cron and CI.**
- Nothing phones home. No telemetry, no network calls except to your Docker socket.

## What it detects

| Kind            | When                                                                         | Default severity |
|-----------------|------------------------------------------------------------------------------|------------------|
| `missing`       | declared `running`, but no container with that name exists                   | critical         |
| `exited`        | declared `running`, but the container is exited, created, paused or dead     | critical         |
| `crash_looping` | Docker is restarting it, or restarted it 3+ times with the last start < 5 min ago | critical    |
| `unhealthy`     | running, and its healthcheck reports `unhealthy`                             | warning          |
| `image_drift`   | `image:` is declared and the container runs a different image                | warning          |
| `untracked`     | the container is not declared at all                                         | warning          |

`on-demand` containers (jobs, one-off tools) may be stopped or absent, but are still checked for crash
loops, health and image drift. `ignore` containers are never reported.

## Install

Not on PyPI yet. From the repository:

```sh
pip install git+https://github.com/GoWithWest/stackcheck
stackcheck --version
```

Or with Docker (build it yourself until a published image exists):

```sh
docker build -t stackcheck https://github.com/GoWithWest/stackcheck.git
```

## Use

```sh
# in a folder with desired-state.yml (and optionally runbook.yml)
stackcheck
stackcheck --json
stackcheck -d /etc/stackcheck/desired-state.yml -r /etc/stackcheck/runbook.yml
```

With Docker, mount the socket read-only and your files at `/config`:

```sh
docker run --rm \
  -v /var/run/docker.sock:/var/run/docker.sock:ro \
  --group-add "$(stat -c %g /var/run/docker.sock)" \
  -v "$PWD":/config:ro \
  stackcheck
```

The image runs as user 10001; `--group-add` gives it the socket's group so it can read it. Note that
`:ro` on a socket only stops the file being replaced, it does not make the Docker API read-only. What
keeps stackcheck read-only is that it only sends GET requests (see `src/stackcheck/docker.py`).

Other ways to point it at Docker:

```sh
stackcheck -H unix:///run/user/1000/docker.sock   # rootless Docker
stackcheck -H tcp://127.0.0.1:2375                 # plain HTTP endpoint
DOCKER_HOST=unix:///var/run/docker.sock stackcheck
docker inspect $(docker ps -aq) > snapshot.json && stackcheck --snapshot snapshot.json
```

### Cron

```cron
*/10 * * * *  cd /etc/stackcheck && stackcheck -q || mail -s "stackcheck on $(hostname)" you@example.com
```

`-q` prints nothing when everything matches, so cron only sends mail when something is wrong.

## desired-state.yml

```yaml
containers:
  nginx:
    state: running            # running | on-demand | ignore
    note: Reverse proxy in front of the app, terminates TLS.   # required: what it is and why
    image: nginx:1.27-alpine  # optional: enables image_drift

  postgres:
    state: running
    note: Main database for app.
    fix:                      # optional: per-container fix, by problem kind
      missing: docker compose -f /srv/app/compose.yml up -d postgres

  redis:
    state: running
    note: Cache; app degrades without it, does not stop.
    severity:                 # optional: per-container severity, by problem kind
      exited: warning

  backup:
    state: on-demand
    note: Nightly database dump, started by cron, exits when done.

  "buildx_buildkit_*":        # names may be glob patterns; an exact name always wins
    state: ignore
    note: Build helpers created by docker buildx.
```

A list form (`containers: [{name: nginx, state: running, note: ...}]`) works too. Full example:
[`examples/desired-state.yml`](examples/desired-state.yml).

## runbook.yml

```yaml
problems:
  exited:
    severity: critical
    fix: "docker start {name} && docker logs --tail 50 {name}"
  unhealthy:
    severity: warning
    fix: "docker inspect --format '{{{{json .State.Health.Log}}}}' {name} && docker restart {name}"
```

Kinds you leave out keep the built-in default. Placeholders: `{name}` `{image}` `{expected_image}`
`{status}` `{exit_code}` `{restart_count}` `{health}` `{note}`; write `{{` / `}}` for a literal brace.
Severities: `critical`, `warning`, `info` (reported, but does not change the exit code). Without `-r`,
stackcheck uses `./runbook.yml` if it exists, otherwise the built-in fixes. Full example:
[`examples/runbook.yml`](examples/runbook.yml).

## Output

Text, from a real run against a test Docker host:

```text
stackcheck: 6 problems (3 critical, 3 warning) across 8 containers

CRITICAL  missing        db      declared running, no container with this name
          fix: docker compose up -d db
CRITICAL  crash_looping  flappy  keeps restarting (restarting, 8 restarts)
          fix: docker logs --tail 100 flappy
CRITICAL  exited         worker  declared running, is exited, exit code 1
          fix: docker start worker && docker logs --tail 50 worker
WARNING   image_drift    cache   runs alpine:3.20, declared redis:7-alpine
          fix: docker compose pull cache && docker compose up -d cache
WARNING   unhealthy      sick    healthcheck is failing
          fix: docker inspect --format '{{json .State.Health.Log}}' sick && docker restart sick
WARNING   untracked      stray   not in desired-state (running, image alpine:3.20)
          fix: declare stray in desired-state.yml, or remove it: docker rm -f stray
```

JSON (`--json`), shortened:

```json
{
  "version": "0.1.0",
  "checked_at": "2026-11-28T19:28:12Z",
  "ok": false,
  "exit_code": 2,
  "containers": 8,
  "counts": {
    "critical": 3,
    "warning": 3,
    "info": 0
  },
  "problems": [
    {
      "kind": "missing",
      "container": "db",
      "severity": "critical",
      "detail": "declared running, no container with this name",
      "fix": "docker compose up -d db",
      "note": "Database that was never created"
    },
    {
      "kind": "crash_looping",
      "container": "flappy",
      "severity": "critical",
      "detail": "keeps restarting (restarting, 8 restarts)",
      "fix": "docker logs --tail 100 flappy",
      "note": "Service that crashes on start"
    },
    "... 4 more"
  ]
}
```

## Exit codes

| Code | Meaning                                                       |
|------|---------------------------------------------------------------|
| 0    | everything matches (or only `info` problems)                  |
| 1    | at least one `warning`, no `critical`                         |
| 2    | at least one `critical`                                       |
| 3    | error: bad config, bad arguments, or Docker unreachable       |

## Licence

The source is public under the [stackcheck Source-Available License](LICENSE). In short:

- free for personal use;
- contributions are welcome (pull requests);
- do not embed it in other products or services;
- business use only with written permission from West;
- it is never to be sold.

The LICENSE file is the binding text; this list is a summary.

Want this to fix things for you at night? Night Shift is in pre-launch: https://try.withwest.dev/#night-shift
