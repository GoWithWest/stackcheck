"""Read container state from the Docker Engine API (GET requests only) or a snapshot file."""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
from urllib.parse import quote, urlparse

DEFAULT_HOST = "unix:///var/run/docker.sock"


class DockerError(Exception):
    """The Docker daemon could not be reached or answered with an error."""


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


class DockerClient:
    """Minimal read-only Docker Engine API client.

    Supports unix:///path/to/docker.sock and tcp://host:port (plain HTTP).
    It only ever sends GET requests.
    """

    def __init__(self, host: str | None = None, timeout: float = 15.0):
        self.host = host or os.environ.get("DOCKER_HOST") or DEFAULT_HOST
        self.timeout = timeout
        url = urlparse(self.host)
        if url.scheme == "unix":
            self._unix_path = url.path
            self._tcp = None
        elif url.scheme in ("tcp", "http"):
            if not url.hostname:
                raise DockerError(f"cannot parse Docker host {self.host!r}")
            self._unix_path = None
            self._tcp = (url.hostname, url.port or 2375)
        else:
            raise DockerError(f"unsupported Docker host {self.host!r} (use unix:// or tcp://)")

    def _conn(self) -> http.client.HTTPConnection:
        if self._unix_path:
            return _UnixHTTPConnection(self._unix_path, self.timeout)
        return http.client.HTTPConnection(*self._tcp, timeout=self.timeout)

    def get(self, path: str):
        conn = self._conn()
        try:
            conn.request("GET", path, headers={"Accept": "application/json"})
            resp = conn.getresponse()
            body = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise DockerError(f"cannot reach Docker at {self.host}: {exc}") from None
        finally:
            conn.close()
        if resp.status == 404:
            return None
        if resp.status >= 400:
            msg = body.decode("utf-8", "replace").strip()
            raise DockerError(f"Docker API {path} returned {resp.status}: {msg}")
        try:
            return json.loads(body)
        except ValueError:
            raise DockerError(f"Docker API {path} returned invalid JSON") from None

    def containers(self) -> list[dict]:
        """Return `docker inspect` output for every container, running or not.

        When stackcheck itself runs in a container, that container is left out,
        so it does not report itself as untracked.
        """
        listing = self.get("/containers/json?all=1") or []
        me = own_container_id()
        out = []
        for c in listing:
            if me and c.get("Id", "").startswith(me):
                continue
            detail = self.get(f"/containers/{quote(c['Id'], safe='')}/json")
            if detail is not None:  # removed between list and inspect
                out.append(detail)
        return out


_MOUNT_ID = re.compile(r"/containers/([0-9a-f]{64})/")


def own_container_id(mountinfo: str = "/proc/self/mountinfo",
                     dockerenv: str = "/.dockerenv") -> str | None:
    """Best-effort ID (or ID prefix) of the container this process runs in, else None.

    Docker bind-mounts /etc/hostname, /etc/hosts and /etc/resolv.conf from
    .../containers/<64-hex-id>/ into every container, which shows in mountinfo.
    Fallback: inside a container (/.dockerenv exists) the default hostname is
    the short container ID.
    """
    try:
        with open(mountinfo, encoding="utf-8") as fh:
            for line in fh:
                fields = line.split()
                # Only the /etc/hostname mount counts: on a plain host, mountinfo
                # can list other containers' paths (for example their /dev/shm).
                if len(fields) > 4 and fields[4] == "/etc/hostname":
                    m = _MOUNT_ID.search(fields[3])
                    if m:
                        return m.group(1)
    except OSError:
        pass
    if os.path.exists(dockerenv):
        host = socket.gethostname()
        if re.fullmatch(r"[0-9a-f]{12,64}", host):
            return host
    return None


def load_snapshot(path: str) -> list[dict]:
    """Load output of `docker inspect $(docker ps -aq)` saved to a file."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise DockerError(f"snapshot not found: {path}") from None
    except (OSError, ValueError) as exc:
        raise DockerError(f"cannot read snapshot {path}: {exc}") from None
    if not isinstance(data, list) or not all(isinstance(c, dict) for c in data):
        raise DockerError(f"snapshot {path} must be a JSON array of `docker inspect` objects")
    return data
