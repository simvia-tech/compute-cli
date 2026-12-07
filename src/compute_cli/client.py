"""Python client of the Simvia compute platform API.

    from compute_cli import Client

    client = Client()                                   # key and URL read like the CLI does
    sim = client.run("my-run-type", {"young_modulus": 210000, "mesh": "mesh.med"}, files={"mesh.med": "local/mesh.med"})
    client.download_all(sim["id"], "out/")

Methods return the JSON answers of the API as they are (dict or list).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import shutil
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from email.message import Message
from http.client import HTTPResponse
from pathlib import Path
from typing import Any

from . import ComputeCliError, __version__, config

#: A JSON object, as the API sends it.
JsonDict = dict[str, Any]

#: A simulation never leaves these statuses.
FAILED_STATUSES = frozenset({"failed", "cancelled"})
TERMINAL_STATUSES = FAILED_STATUSES | {"completed"}

#: Says when a launch waits for the rate limit. No NullHandler on purpose: without logging set up, a script
#: that sleeps a minute still says why, on stderr. `logging.getLogger("compute_cli").setLevel(logging.ERROR)` hides it.
log = logging.getLogger(__name__)

# The server counts the launches of a key in windows of a minute; its launch answers say where the key stands.
RATE_WINDOW = 60

# Answers of a server that is restarting or overloaded. Only a GET is tried again: a POST may have been done.
_UNAVAILABLE = frozenset({502, 503, 504})
_UNAVAILABLE_RETRIES = 3  # after 2, 4 and 8 s


class ApiError(ComputeCliError):
    """A call failed. `status` is the HTTP status of the answer and `message` its plain-text body;
    `status` is 0 when there was no usable answer (server unreachable, unsafe file name).
    `retry_after` is the delay in seconds the server asks for on a 429."""

    def __init__(self, status: int, message: str, retry_after: float | None = None):
        super().__init__(message or f"HTTP {status}")
        self.status = status
        self.message = message
        self.retry_after = retry_after


class Client:
    """Calls the compute platform API with an API key.

    `api_key` and `url` default to the environment (COMPUTE_API_KEY, COMPUTE_URL), then to the config file
    written by the `login` command of the CLI.

    An API key may launch a limited number of simulations or batches per minute; its other calls are
    free. With `throttle` on, the client keeps under that limit: it counts the launches of the key in the
    config file, shared by every program using compute-cli with that key, and when they are used up it waits
    for the next window, saying so through the `compute_cli` logger. A 429 all the same (the key is also used
    elsewhere) makes it wait and try again, `rate_limit_retries` times at most. With `throttle` off, it
    never waits: a launch over the limit raises the 429. `throttle` defaults to the config file
    ("throttle": false turns it off), else on.

    The warnings of the `compute_cli` logger go to stderr when logging is not set up;
    `logging.getLogger("compute_cli").setLevel(logging.ERROR)` hides them.

    `dev_mode` skips the checks of the SSL certificates, for a development server with a self-signed one:
    anyone between you and the server may then read the API key. It defaults to the config file
    ("dev_mode": true turns it on), else off, and says it is on through the `compute_cli` logger.
    """

    def __init__(
        self,
        api_key: str | None = None,
        url: str | None = None,
        *,
        timeout: float = 60,
        throttle: bool | None = None,
        rate_limit_retries: int = 5,
        dev_mode: bool | None = None,
    ):
        self.api_key, self.url = config.resolve(api_key, url)
        self.timeout = timeout
        stored = config.load()
        self.throttle = stored.get("throttle", True) if throttle is None else throttle
        self.rate_limit_retries = rate_limit_retries
        # The state of a key is stored under a digest of server and key: the key itself is not copied there.
        self._rate_key = hashlib.sha256(f"{self.url}\n{self.api_key}".encode()).hexdigest()[:16]
        self._rate_states: JsonDict | None = None  # in memory once the config file cannot be written
        self.dev_mode = stored.get("dev_mode") is True if dev_mode is None else dev_mode
        self._ssl_context: ssl.SSLContext | None = None
        if self.dev_mode:
            self._ssl_context = ssl.create_default_context()
            self._ssl_context.check_hostname = False
            self._ssl_context.verify_mode = ssl.CERT_NONE
            log.warning("Dev mode: the SSL certificates of %s are not checked.", urllib.parse.urlsplit(self.url).netloc)

    # ponytail: stdlib urllib, one connection per call; httpx if we need pooling, multipart or async.
    def request(self, method: str, path: str, *, params: JsonDict | None = None, body: Any = None) -> Any:
        """Call any endpoint, e.g. `request("GET", "/api/projects")`. Returns the decoded JSON answer,
        its text when it is not JSON, None when it is empty. `params` set to None are left out.
        A GET answered 502, 503 or 504 (server restarting) is tried again, 3 times at most."""
        if not self.api_key:
            raise ApiError(401, "no API key")
        url = self.url + path
        query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        if query:
            url += "?" + query
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": f"compute-cli/{__version__}",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"

        counted = method == "POST" and path.endswith("/launch")  # the only calls the server rate limits
        rate_limited = unavailable = 0
        while True:
            if self.throttle and counted:
                self._take_call()
            try:
                with self._open(urllib.request.Request(url, data=data, method=method, headers=headers)) as response:
                    text = response.read().decode()
            except ApiError as e:
                if e.status == 429 and self.throttle and rate_limited < self.rate_limit_retries:
                    rate_limited += 1
                    self._wait(1.0 if e.retry_after is None else e.retry_after)
                elif e.status in _UNAVAILABLE and method == "GET" and unavailable < _UNAVAILABLE_RETRIES:
                    unavailable += 1
                    log.warning("Server unavailable (HTTP %d): trying again in %ds.", e.status, 2**unavailable)
                    time.sleep(2**unavailable)
                else:
                    raise
                continue
            return json_or_text(text) if text else None

    def _open(self, request: urllib.request.Request) -> HTTPResponse:
        """urlopen with its errors turned into ApiError, noting the rate limit headers of the answer."""
        try:
            response: HTTPResponse = urllib.request.urlopen(request, timeout=self.timeout, context=self._ssl_context)
        except urllib.error.HTTPError as e:
            self._note_rate_limit(e.headers)
            raise ApiError(e.code, e.read().decode(errors="replace").strip(), _retry_after(e.headers)) from None
        except urllib.error.URLError as e:
            host = urllib.parse.urlsplit(request.full_url).netloc
            raise ApiError(0, f"cannot reach {host}: {e.reason}") from None
        self._note_rate_limit(response.headers)
        return response

    # Rate limit

    def rate_limit(self) -> JsonDict | None:
        """What the last launches said about the rate limit of the key: `limit` (launches per minute),
        `remaining` (launches left) and `reset_in` (seconds before the next window). None when unknown."""
        state = self._rate_state(lambda states: dict(states.get(self._rate_key) or {}))
        if not state:
            return None
        reset_in = state["reset_at"] - time.time()
        remaining = state["remaining"] if reset_in > 0 else state["limit"]  # a window over: all launches left
        return {"limit": state["limit"], "remaining": remaining, "reset_in": max(0, math.ceil(reset_in))}

    def _rate_state(self, change: Callable[[JsonDict], Any]) -> Any:
        """Run `change` on the rate limit states of the config file, under its lock, and return its result.
        Once the file cannot be written (read-only home in CI), the states stay in memory for this client."""
        if self._rate_states is None:
            try:
                with config.edit() as stored:
                    states = stored.setdefault("rate_limits", {})
                    result = change(states)
                    if not states:
                        del stored["rate_limits"]
                    return result
            except OSError as e:
                log.debug("rate limit state kept in memory: %s", e)
                self._rate_states = {}
        return change(self._rate_states)

    def _take_call(self) -> None:
        """Count one launch against the rate limit of the key, after waiting for the next window if the
        launches of this one are used up, by this program or another."""

        def take(states: JsonDict) -> tuple[float, int]:
            state = states.get(self._rate_key)
            now = time.time()
            if state is None:
                return 0, 0  # nothing known yet: the answer will tell
            if now >= state["reset_at"]:
                # This launch opens a new window; its answer gives the exact end of it.
                state.update(remaining=state["limit"] - 1, reset_at=now + RATE_WINDOW + 1)
                return 0, 0
            if state["remaining"] > 0:
                state["remaining"] -= 1
                return 0, 0
            return state["reset_at"] - now, state["limit"]

        while True:
            delay, limit = self._rate_state(take)
            if delay <= 0:
                return
            self._wait(delay, limit)

    def _note_rate_limit(self, headers: Message) -> None:
        """Set the state of the key from the rate limit headers of an answer, when the server sends them."""
        if not self.throttle:
            return
        try:
            limit = int(headers["X-RateLimit-Limit"])
            remaining = int(headers["X-RateLimit-Remaining"])
            reset_at = time.time() + float(headers["X-RateLimit-Reset"])
        except (KeyError, TypeError, ValueError):
            return  # not a launch with an API key, or a server older than these headers

        def note(states: JsonDict) -> None:
            old = states.get(self._rate_key)
            left = remaining
            # Same window: other programs may have counted launches the server has not seen yet.
            if old and abs(old["reset_at"] - reset_at) < 3:
                left = min(left, old["remaining"])
            states[self._rate_key] = {"limit": limit, "remaining": left, "reset_at": reset_at}
            for key in [key for key, state in states.items() if state["reset_at"] < time.time() - 3600]:
                del states[key]

        self._rate_state(note)

    def _wait(self, delay: float, limit: int = 0) -> None:
        per_minute = f" ({limit} launches per minute)" if limit else ""
        log.warning(
            "Rate limit of this API key reached%s: waiting %ds before the next call.", per_minute, math.ceil(delay)
        )
        time.sleep(delay)

    # Identity

    def me(self) -> JsonDict:
        """The account behind the key: id, email, display_name, roles, org, credit_balance."""
        return self.request("GET", "/api/me")

    def org(self) -> JsonDict:
        """The organisation of the key: its assignable roles and its API rate limit."""
        return self.request("GET", "/api/org")

    # Run types

    def run_types(self) -> list[JsonDict]:
        """The run types (kinds of simulation) the organisation can launch."""
        return self.request("GET", "/api/simulations") or []  # the server answers null for an empty list

    def run_type(self, run_type: str) -> JsonDict:
        """One run type, by slug or id. `input_template` is a JSON string describing the inputs it expects."""
        found = find_run_type(self.run_types(), run_type)
        if found is None:
            raise ApiError(404, f"run type {run_type} not found")
        return found

    # Simulations

    def create_simulation(
        self,
        run_type: str,
        data: JsonDict | None = None,
        *,
        title: str = "",
        description: str = "",
        project_id: str | None = None,
    ) -> JsonDict:
        """Create a simulation of `run_type` (slug or id) without launching it. `data` holds the input
        values, keyed by the input names of the run type. Costs nothing until `launch`."""
        body = {"data": data or {}, "title": title, "description": description}
        body["run_type_id" if _is_uuid(run_type) else "run_type_slug"] = run_type
        if project_id:
            body["project_id"] = project_id
        return self.request("POST", "/api/simulations/run", body=body)

    def upload_input(self, simulation_id: str, path: str | Path, filename: str | None = None) -> str:
        """Upload a local file as an input of a simulation that is not launched yet. It is stored under
        `filename` (default: the name of the file), which is returned. A folder is uploaded file by file,
        each under `filename/<its path in the folder>`."""
        path = Path(path)
        filename = filename or path.name
        if path.is_dir():
            for file in sorted(f for f in path.rglob("*") if f.is_file()):
                self.upload_input(simulation_id, file, f"{filename}/{file.relative_to(path).as_posix()}")
            return filename
        presigned = self.request(
            "GET", f"/api/simulations/run/{simulation_id}/input/files", params={"filename": filename}
        )
        with path.open("rb") as f:
            # No Authorization header here: the presigned URL carries its own signature.
            headers = {"Content-Length": str(path.stat().st_size), "Content-Type": "application/octet-stream"}
            self._open(
                urllib.request.Request(presigned["presigned_url"], data=f, method="PUT", headers=headers)
            ).close()
        return filename

    def launch(self, simulation_id: str) -> JsonDict:
        """Start a simulation. Debits the credit cost of its run type and counts against the rate limit
        of the key. Works once per simulation."""
        return self.request("POST", f"/api/simulations/run/{simulation_id}/launch")

    def simulation(self, simulation_id: str) -> JsonDict:
        """A simulation: status, progress, data, result."""
        return self.request("GET", f"/api/simulations/run/{simulation_id}")

    def steps(self, simulation_id: str) -> list[JsonDict]:
        """The steps of a simulation, in order, with their status and failure_reason."""
        return self.request("GET", f"/api/simulations/run/{simulation_id}/steps") or []

    def simulations(
        self, *, status: str | None = None, q: str | None = None, page: int = 0, page_size: int = 25, **filters: Any
    ) -> JsonDict:
        """A page of the simulations of the organisation, newest first: `{"data": [...], "total_count": n}`.
        `status` is a comma-separated list of draft, active, completed, issues. `filters` are passed as
        they are (run_type_id, project_id, author...)."""
        params = {"status": status, "q": q, "page": page, "page_size": page_size, **filters}
        return self.request("GET", "/api/simulations/run", params=params)

    def wait(
        self,
        simulation_id: str,
        *,
        interval: float = 15,
        timeout: float | None = None,
        on_update: Callable[[JsonDict], None] | None = None,
    ) -> JsonDict:
        """Poll a simulation until it is completed, failed or cancelled, and return it. `on_update` is
        called each time its status or progress changes. Raises TimeoutError after `timeout` seconds."""
        deadline = None if timeout is None else time.monotonic() + timeout
        seen = None
        while True:
            sim = self.simulation(simulation_id)
            state = (sim["status"], sim.get("progress"))
            if on_update and state != seen:
                on_update(sim)
            seen = state
            if sim["status"] in TERMINAL_STATUSES:
                return sim
            if deadline is not None and time.monotonic() + interval > deadline:
                raise TimeoutError(f"simulation {simulation_id} is still {sim['status']} after {timeout:g}s")
            time.sleep(interval)

    def run(
        self,
        run_type: str,
        data: JsonDict | None = None,
        *,
        files: Mapping[str, str | Path] | None = None,
        title: str = "",
        description: str = "",
        project_id: str | None = None,
        launch: bool = True,
        wait: bool = True,
        interval: float = 15,
        timeout: float | None = None,
        on_update: Callable[[JsonDict], None] | None = None,
        on_upload: Callable[[str], None] | None = None,
    ) -> JsonDict:
        """Create a simulation, upload its input files, launch it and wait for its end, in one call.

        `files` maps the name each file or folder is stored under to its local path. For a file or
        directory input of the run type, that name is the value given to the input in `data`, which is
        how the simulation finds it. `launch=False` stops after the uploads, `wait=False` after the launch.
        `on_update` is called with the simulation once created, then like in `wait`; `on_upload` with
        each name once uploaded. Returns the simulation as it is when the call stops.
        """
        sim = self.create_simulation(run_type, data, title=title, description=description, project_id=project_id)
        if on_update:
            on_update(sim)
        for name, path in (files or {}).items():
            self.upload_input(sim["id"], path, name)
            if on_upload:
                on_upload(name)
        if not launch:
            return sim
        sim = self.launch(sim["id"])
        return self.wait(sim["id"], interval=interval, timeout=timeout, on_update=on_update) if wait else sim

    def cancel(self, simulation_id: str) -> None:
        """Stop a running simulation. Its container stops within a few seconds, not at once."""
        self.request("POST", f"/api/simulations/run/{simulation_id}/cancel")

    def logs(self, simulation_id: str) -> list[JsonDict]:
        """The stored logs, one entry per step (`step_name`, `log_content`). A step's log is written when it ends."""
        return self.request("GET", f"/api/simulations/run/{simulation_id}/results/logs") or []

    def result(self, simulation_id: str) -> JsonDict | None:
        """The result values of a simulation, keyed by the result labels of its run type. None until it completes."""
        return decode_field(self.simulation(simulation_id).get("result"))

    def files(self, simulation_id: str, *, inputs: bool = False) -> list[JsonDict]:
        """The result files of a simulation (its input files with `inputs=True`): `[{"key": ..., "size": ...}]`."""
        params = {"source": "input" if inputs else None}
        return self.request("GET", f"/api/simulations/run/{simulation_id}/results/files", params=params) or []

    def download(self, simulation_id: str, filename: str, dest: str | Path, *, inputs: bool = False) -> Path:
        """Download one file of a simulation to the path `dest`. `filename` is a `key` given by `files()`."""
        params = {"filename": filename, "return": "true", "source": "input" if inputs else None}
        presigned = self.request("GET", f"/api/simulations/run/{simulation_id}/results/presigned", params=params)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._open(urllib.request.Request(presigned["presigned_url"])) as response, dest.open("wb") as f:
            shutil.copyfileobj(response, f)
        return dest

    def download_all(
        self, simulation_id: str, dest_dir: str | Path, *, inputs: bool = False, keys: list[str] | None = None
    ) -> list[Path]:
        """Download the result files of a simulation under `dest_dir`, keeping their relative paths: the
        `keys` given by `files()`, else every one of them."""
        dest_dir = Path(dest_dir)
        root = dest_dir.resolve()
        downloaded = []
        for key in keys or [file["key"] for file in self.files(simulation_id, inputs=inputs)]:
            dest = dest_dir / key
            # The names come from the server: never write outside the folder that was asked for.
            if not dest.resolve().is_relative_to(root):
                raise ApiError(0, f"refusing to write {key!r} outside {dest_dir}")
            downloaded.append(self.download(simulation_id, key, dest, inputs=inputs))
        return downloaded


def inputs_of(run_type: JsonDict) -> list[JsonDict]:
    """The inputs a run type declares (`name`, `label`, `type`, `required`, `default`, ...),
    from its `input_template`."""
    template = decode_field(run_type.get("input_template")) or {}
    return template.get("inputs") or []


def find_run_type(run_types: list[JsonDict], key: str) -> JsonDict | None:
    """The run type of `run_types` whose slug or id is `key`, None when there is none."""
    return next((rt for rt in run_types if key in (rt.get("slug"), rt.get("id"))), None)


def decode_field(value: Any) -> Any:
    """A field the server sends as a JSON string (`result`, `input_template`), decoded. Other values as they are."""
    return json.loads(value) if isinstance(value, str) and value else value


def json_or_text(text: str) -> Any:
    """`text` decoded when it reads as JSON, else `text` itself."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _retry_after(headers: Message) -> float | None:
    try:
        return float(headers["Retry-After"])
    except (TypeError, ValueError):  # header missing or not a number of seconds
        return None


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True
