"""Checks of what is easy to get wrong: where the key and the URL come from, the retry on a rate limit,
login and logout, downloads that must stay in their folder, and the commands generated from the inputs
of a run type (conversions, defaults, required inputs, file names). No backend needed: a stub HTTP server.

    uv run python tests/test_compute_cli.py
"""

from __future__ import annotations

import json
import logging
import math
import os
import stat
import tempfile
import threading
import time
import urllib.parse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from click.testing import CliRunner

from compute_cli import ApiError, Client, config
from compute_cli.cli import main
from compute_cli.kit import app, simulation_command

ME = {
    "id": "a1",
    "email": "",
    "display_name": "CI pipeline",
    "roles": ["user"],
    "org": {"id": "o1", "name": "Acme"},
    "credit_balance": 42,
}


class Stub(BaseHTTPRequestHandler):
    """The few endpoints the checks need. A simulation created here is `sim2`, completed at once."""

    rate_limited = 0  # how many of the next calls answer 429 without rate limit headers, like an older server
    created: list = []  # bodies of POST /api/simulations/run
    uploaded: dict = {}  # name -> content of the presigned PUTs

    # A rate limit applied like the backend does, on launches only, headers included, when `limit` is set.
    limit: int | None = None
    window = 1.0  # seconds, a minute on the real server
    window_start = 0.0
    window_calls = 0
    refused = 0  # 429 sent because of `limit`
    counting = threading.Lock()
    rate_headers: dict = {}

    def within_limit(self) -> bool:
        """Count a launch against `limit`. False once the 429 is answered. Other calls are free and their
        answers carry no rate limit headers."""
        if Stub.limit is None or self.command != "POST" or not self.path.endswith("/launch"):
            return True
        with Stub.counting:
            now = time.monotonic()
            if now - Stub.window_start >= Stub.window:
                Stub.window_start, Stub.window_calls = now, 0
            reset = str(math.ceil(Stub.window_start + Stub.window - now))
            over = Stub.window_calls >= Stub.limit
            if over:
                Stub.refused += 1
            else:
                Stub.window_calls += 1
            left = Stub.limit - Stub.window_calls
        self.rate_headers = {
            "X-RateLimit-Limit": str(Stub.limit),
            "X-RateLimit-Remaining": str(left),
            "X-RateLimit-Reset": reset,
        }
        if over:
            self.answer(429, "rate limit exceeded", {"Retry-After": reset})
        return not over

    def do_GET(self):
        if Stub.rate_limited:
            Stub.rate_limited -= 1
            return self.answer(429, "rate limit exceeded", {"Retry-After": "0"})
        if self.headers.get("Authorization") != "Bearer cpk_good":
            return self.answer(401, "unauthorized")
        if not self.within_limit():
            return
        path, _, query = self.path.partition("?")
        if path == "/api/me":
            return self.answer(200, json.dumps(ME))
        if path == "/api/simulations/run/sim1/results/files":
            return self.answer(200, json.dumps([{"key": "../evil.txt", "size": 1}]))
        if path == "/api/simulations/run/sim2/input/files":
            name = urllib.parse.parse_qs(query)["filename"][0]
            return self.answer(
                200, json.dumps({"presigned_url": f"http://{self.headers['Host']}/s3/{urllib.parse.quote(name)}"})
            )
        if path == "/api/simulations/run/sim2":
            return self.answer(
                200, json.dumps({"id": "sim2", "status": "completed", "result": json.dumps({"Max stress": 551.15})})
            )
        self.answer(404, "not found")

    def do_POST(self):
        if not self.within_limit():
            return
        if self.path == "/api/simulations/run":
            Stub.created.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            return self.answer(200, json.dumps({"id": "sim2", "status": "pending_launch"}))
        if self.path == "/api/simulations/run/sim2/launch":
            return self.answer(200, json.dumps({"id": "sim2", "status": "running"}))
        self.answer(404, "not found")

    def do_PUT(self):
        # A presigned URL carries its own signature: the API key must not be sent to the storage.
        content = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if "Authorization" in self.headers:
            return self.answer(400, "API key sent to the storage")
        Stub.uploaded[urllib.parse.unquote(self.path.removeprefix("/s3/"))] = content
        self.answer(200, "")

    def answer(self, status, body, headers=None):
        self.send_response(status)
        for name, value in {**self.rate_headers, **(headers or {})}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


@contextmanager
def sandbox(logged_in: bool = False):
    """A stub server and an empty config file of our own, never the real ~/.compute-cli.
    `logged_in` gives the key and the URL of the stub through the environment."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, COMPUTE_CONFIG=str(Path(tmp) / "config")):
        for name in ("COMPUTE_API_KEY", "COMPUTE_URL"):
            os.environ.pop(name, None)
        if logged_in:
            os.environ.update(COMPUTE_API_KEY="cpk_good", COMPUTE_URL=url)
        try:
            yield url, Path(tmp)
        finally:
            server.shutdown()
            server.server_close()


def api_error(call) -> ApiError:
    """The ApiError raised by `call()`. Fails when it raises none."""
    try:
        call()
    except ApiError as e:
        return e
    raise AssertionError(f"expected an ApiError from {call}")


def test_key_and_url_precedence():
    with sandbox():
        assert config.resolve() == (None, config.DEFAULT_URL)

        config.save({"api_key": "cpk_file", "url": "https://file.example"})
        assert stat.S_IMODE(config.config_path().stat().st_mode) == 0o600
        assert config.resolve() == ("cpk_file", "https://file.example")

        os.environ.update(COMPUTE_API_KEY="cpk_env", COMPUTE_URL="https://env.example/api/")
        assert config.resolve() == ("cpk_env", "https://env.example")  # /api and the slash are dropped

        assert config.resolve("cpk_arg", "https://arg.example") == ("cpk_arg", "https://arg.example")


@contextmanager
def waits():
    """The messages of the compute_cli logger, which tells each wait for the rate limit."""
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    logger = logging.getLogger("compute_cli")
    logger.addHandler(handler)
    try:
        yield records
    finally:
        logger.removeHandler(handler)


@contextmanager
def rate_limit(limit, window):
    """The stub applies a rate limit, in a fresh window."""
    Stub.limit, Stub.window, Stub.window_start, Stub.window_calls, Stub.refused = limit, window, 0.0, 0, 0
    try:
        yield
    finally:
        Stub.limit = None


def test_waits_out_a_429_without_rate_limit_headers():
    with sandbox() as (url, _):
        Stub.rate_limited = 2
        with waits() as said:
            assert Client("cpk_good", url).me() == ME
        assert [r.getMessage() for r in said] == [
            "Rate limit of this API key reached: waiting 0s before the next call."
        ] * 2

        Stub.rate_limited = 1
        try:
            e = api_error(
                Client("cpk_good", url, rate_limit_retries=0).me
            )  # the 429 comes out once retries are exhausted
            assert (e.status, e.retry_after) == (429, 0.0)
        finally:
            Stub.rate_limited = 0


def test_programs_share_the_rate_limit_of_a_key():
    with sandbox() as (url, _), rate_limit(2, 1.0):
        # Two programs with the same key: they only share the config file.
        first, second = Client("cpk_good", url), Client("cpk_good", url)
        start = time.monotonic()
        with waits() as said:
            first.launch("sim2")
            first.me()
            second.me()
            assert first.rate_limit()["remaining"] == 1, "a call other than a launch must count nothing"
            second.launch("sim2")  # the 2 launches of the window are used up
            first.launch("sim2")  # waits for the next window instead of being refused
            second.launch("sim2")
        assert Stub.refused == 0, "the clients must slow down before the server refuses them"
        assert [r.getMessage() for r in said] == [
            "Rate limit of this API key reached (2 launches per minute): waiting 1s before the next call."
        ]
        assert time.monotonic() - start >= 0.5
        assert first.rate_limit() == second.rate_limit() and first.rate_limit()["limit"] == 2
        assert "cpk_good" not in config.config_path().read_text(), "the state of a key must not copy the key"


def test_throttle_can_be_turned_off():
    with sandbox(logged_in=True), rate_limit(1, 60.0):
        runner = CliRunner()
        Client().launch("sim2")  # the one launch of the window

        def refused_at_once(client):
            start = time.monotonic()
            assert api_error(lambda: client.launch("sim2")).status == 429 and time.monotonic() - start < 1

        refused_at_once(Client(throttle=False))
        result = runner.invoke(main, ["--no-throttle", "sim", "launch", "sim2"])
        assert result.exit_code == 1 and "rate limit exceeded. Retry in" in result.output, result.output

        assert runner.invoke(main, ["config", "throttle", "off"]).exit_code == 0
        assert config.load()["throttle"] is False
        refused_at_once(Client())
        assert "Wait for rate limit  off (config file)" in runner.invoke(main, ["config", "show"]).output

        assert runner.invoke(main, ["config", "throttle", "on"]).exit_code == 0
        assert "throttle" not in config.load() and Client().throttle


def test_config_edits_never_lose_each_other():
    with sandbox():
        with config.edit() as stored:
            stored["api_key"] = "cpk_keep"

        def count():
            for _ in range(25):
                with config.edit() as stored:
                    stored["n"] = stored.get("n", 0) + 1

        threads = [threading.Thread(target=count) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert config.load() == {"api_key": "cpk_keep", "n": 200}
        assert stat.S_IMODE(config.config_path().stat().st_mode) == 0o600


def test_error_carries_status_and_plain_text_body():
    with sandbox() as (url, _):
        e = api_error(Client("cpk_bad", url).me)
        assert (e.status, e.message) == (401, "unauthorized")


def test_login_whoami_logout():
    with sandbox() as (url, _):
        runner = CliRunner()

        refused = runner.invoke(main, ["login", "--url", url], input="cpk_bad\n")
        assert refused.exit_code == 1 and "Run `cp-cli login`" in refused.output, refused.output
        assert not config.config_path().exists(), "a refused key must not be stored"

        logged = runner.invoke(main, ["login", "--url", url + "/api"], input="cpk_good\n")
        assert logged.exit_code == 0, logged.output
        assert "cpk_good" not in logged.output, "the key must not be echoed"
        assert config.load() == {"api_key": "cpk_good", "url": url}

        # --json works on either side of the command name
        for args in (["whoami", "--json"], ["--json", "whoami"]):
            who = runner.invoke(main, args)
            assert who.exit_code == 0 and json.loads(who.stdout) == ME, who.output

        assert runner.invoke(main, ["logout"]).exit_code == 0
        assert config.load() == {"url": url}, "logout drops the key, not the URL"
        assert runner.invoke(main, ["whoami"]).exit_code == 1


def test_download_stays_in_its_folder():
    with sandbox() as (url, tmp):
        e = api_error(lambda: Client("cpk_good", url).download_all("sim1", tmp / "out"))
        assert "outside" in e.message, "the file name ../evil.txt must be refused"
        assert not (tmp / "evil.txt").exists()


INPUTS = [
    {
        "name": "young_modulus",
        "label": "Young's modulus",
        "type": "number",
        "unit": "N/mm^2",
        "required": True,
        "min": 1,
    },
    {"name": "weight", "label": "Weight", "type": "number", "default": 0.9, "min": 0, "max": 1},
    {
        "name": "loading",
        "label": "Loading",
        "type": "select",
        "options": [{"label": "load", "value": 1}, {"label": "unload", "value": 0}],
        "default": 1,
    },
    {"name": "symmetric", "label": "Symmetric", "type": "boolean", "default": False},
    {"name": "names", "label": "Names", "type": "list"},
    {"name": "title", "label": "A title input", "type": "string"},
    {"name": "mesh", "label": "Mesh", "type": "file", "extensions": [".med"], "required": True},
    {"name": "csv_data", "label": "DIC fields", "type": "directory", "filename": "csv_files"},
]


def beam():
    """A mini CLI as the team of a run type would write it."""
    cli = app("beam", help="Beam check.")
    cli.add_command(simulation_command("beam", INPUTS, name="run"))
    return cli


def test_generated_command_help():
    with sandbox():
        runner = CliRunner()
        help_text = runner.invoke(beam(), ["run", "-h"], prog_name="beam").output
        for expected in (
            "--young-modulus NUMBER",
            "Unit: N/mm^2",
            "Required",
            "--loading [1|0]",
            "1 (load)",
            "--symmetric / --no-symmetric",
            "--input-title TEXT",
            "--title TEXT",
            "Extensions: .med",
            "[default: 0.9]",
        ):
            assert expected in help_text, (expected, help_text)

        # The errors of a CLI built with app() name that CLI, not cp-cli
        who = runner.invoke(beam(), ["whoami"], prog_name="beam")
        assert who.exit_code == 1 and "Run `beam login`" in who.output, who.output


def test_generated_command_checks_before_creating():
    with sandbox(logged_in=True) as (_, tmp):
        (tmp / "mesh.stl").write_text("solid")
        Stub.created.clear()
        for args, error in (
            (
                ["run", "--mesh", str(tmp / "mesh.stl"), "--young-modulus", "3"],
                "does not have one of the extensions med",
            ),
            (["run", "--young-modulus", "3"], "Missing option '--mesh'"),
            (["run", "--mesh", str(tmp / "nope.med"), "--young-modulus", "3"], "does not exist"),
            (["run", "--weight", "2"], "must be <= 1"),
            (["run", "--loading", "2"], "'2' is not one of"),
        ):
            result = CliRunner().invoke(beam(), args, prog_name="beam")
            assert result.exit_code == 2 and error in result.output, (args, result.output)
        assert Stub.created == [], "nothing may be created when an input is wrong"


def test_generated_command_runs_a_simulation():
    with sandbox(logged_in=True) as (_, tmp):
        (tmp / "my mesh.med").write_text("mesh")
        (tmp / "dic" / "t1").mkdir(parents=True)
        (tmp / "dic" / "t1" / "dx.csv").write_text("1,2")
        (tmp / "inputs.json").write_text(json.dumps({"young_modulus": 1, "law": "hockett"}))
        Stub.created.clear()
        Stub.uploaded.clear()

        args = [
            "run",
            "--data",
            str(tmp / "inputs.json"),
            "--young-modulus",
            "210000",
            "--loading",
            "0",
            "--symmetric",
            "--names",
            "E,NU,3",
            "--mesh",
            str(tmp / "my mesh.med"),
            "--csv-data",
            str(tmp / "dic"),
            "--input-title",
            "a string input",
            "--title",
            "My beam",
            "-p",
            "extra=[1, 2]",
        ]
        result = CliRunner().invoke(beam(), args, prog_name="beam")
        assert result.exit_code == 0, result.output
        assert "Max stress  551.15" in result.stdout, result.stdout

        body = Stub.created[0]
        assert body["run_type_slug"] == "beam" and body["title"] == "My beam"
        assert body["data"] == {
            "young_modulus": 210000,  # the option wins over --data, and stays an integer
            "weight": 0.9,  # default of the run type, filled in by the CLI
            "loading": 0,  # the option value with its type, not "0"
            "symmetric": True,
            "names": ["E", "NU", 3],
            "title": "a string input",
            "mesh": "mesh.med",  # input name + extension: the name the run type finds the file under
            "csv_data": "csv_files",  # the filename of the input
            "law": "hockett",  # undeclared keys pass through --data and -p
            "extra": [1, 2],
        }, body["data"]
        assert Stub.uploaded == {"mesh.med": "mesh", "csv_files/t1/dx.csv": "1,2"}, Stub.uploaded


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"ok  {name}")
