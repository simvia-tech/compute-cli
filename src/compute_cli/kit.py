"""Building blocks to write a command line on the Simvia compute platform.

`cp-cli` is built from them, and so can be a small CLI dedicated to one run type:

    from compute_cli.kit import app, simulation_command

    INPUTS = [...]  # the inputs of the run type, as `cp-cli run-types show beam --json` prints them

    main = app("beam", help="Beam check on the Simvia compute platform.")
    main.add_command(simulation_command("beam", INPUTS, name="run"))

`app` gives the root group, with login, logout, whoami, configure, config and completion.
`simulation_command` turns the inputs of a run type into a command with one option per input. A command of
your own takes `@pass_state`, then calls the API through `state.client` (a compute_cli.Client) and prints through
`show`.
"""

from __future__ import annotations

import contextlib
import functools
import json
import math
import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import IO, Any, TypeVar

import click
from click.core import ParameterSource
from click.shell_completion import get_completion_class

from . import ComputeCliError, __version__, config
from .client import FAILED_STATUSES, ApiError, Client, JsonDict, decode_field, json_or_text

__all__ = [
    "CONTEXT_SETTINGS",
    "EXIT_SIMULATION_FAILED",
    "State",
    "app",
    "create_options",
    "data_options",
    "fields",
    "finish",
    "pass_state",
    "print_simulation",
    "prog_name",
    "read_data",
    "run_simulation",
    "show",
    "simulation_command",
    "simulation_view",
    "status_text",
    "table",
    "wait_options",
]

F = TypeVar("F", bound=Callable[..., Any])

#: Exit code of a command whose simulation failed or was cancelled. 1 is any other error, 2 a wrong usage.
EXIT_SIMULATION_FAILED = 3

CONTEXT_SETTINGS: dict[str, Any] = {"help_option_names": ["-h", "--help"], "max_content_width": 100}


# Plumbing


class State:
    """What --url, --json and --no-throttle were set to, and what is built from them once per invocation."""

    url: str | None = None
    as_json: bool = False
    throttle: bool | None = None  # None: as the config file says

    @functools.cached_property
    def client(self) -> Client:
        # Waits for the rate limit are told by the `compute_cli` logger, on stderr.
        return Client(url=self.url, throttle=self.throttle)

    @functools.cached_property
    def run_types(self) -> list[JsonDict]:
        return self.client.run_types()


_json_option = click.option("--json", "as_json", is_flag=True, help="Print JSON instead of text, for scripts.")


def pass_state(f: Callable[..., Any]) -> Callable[..., Any]:
    """Give a command --url and --json and pass it the State as first argument. Both options also
    work before the command name: `cp-cli --json sim list` and `cp-cli sim list --json`."""

    @click.option("--url", metavar="URL", help="Server URL. Overrides COMPUTE_URL and the config file.")
    @_json_option
    @click.pass_context
    @functools.wraps(f)
    def wrapper(ctx: click.Context, /, url: str | None, as_json: bool, **kwargs: Any) -> Any:
        state = ctx.ensure_object(State)
        state.url = url or state.url
        state.as_json = as_json or state.as_json
        return f(state, **kwargs)

    return wrapper


def wait_options(f: F) -> F:
    """--interval and --timeout, for a command that waits for a simulation."""
    f = click.option(
        "--timeout", type=click.FloatRange(min=0), metavar="SECONDS", help="Give up waiting after this long."
    )(f)
    return click.option(
        "--interval",
        type=click.FloatRange(min=1),
        default=15,
        show_default=True,
        metavar="SECONDS",
        help="Delay between two status checks.",
    )(f)


def prog_name() -> str:
    """The name of the program: `cp-cli`, or the name given to `app` by a CLI built with it. Name the
    console script the same, since that is the command the messages tell to type."""
    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return "cp-cli"
    root = ctx.find_root()
    return root.command.name or root.info_name or "cp-cli"


class RootGroup(click.Group):
    """Turns the expected failures into a one-line error and exit code 1, instead of a traceback."""

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except ApiError as e:
            hint = ""
            if e.status == 401:
                hint = f". Run `{prog_name()} login`, or set COMPUTE_API_KEY."
            elif e.status == 429 and e.retry_after is not None:
                hint = f". Retry in {math.ceil(e.retry_after)}s, or drop --no-throttle to let {prog_name()} wait."
            raise click.ClickException(f"{e}{hint}") from None
        except (ComputeCliError, TimeoutError, OSError) as e:
            raise click.ClickException(str(e)) from None


class ProgHelpCommand(click.Command):
    """A command whose help says {prog} for the name the program was called by."""

    def get_help(self, ctx: click.Context) -> str:
        return super().get_help(ctx).replace("{prog}", prog_name())


# Output


def fmt(value: Any) -> str:
    if value is None or value == "":
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def show(state: State, data: Any, human: Callable[[Any], None]) -> None:
    """Print `data` as JSON with --json, else through `human(data)`."""
    if state.as_json:
        click.echo(json.dumps(data, indent=2))
    else:
        human(data)


def fields(pairs: JsonDict) -> None:
    """Print label / value lines, values aligned."""
    width = max((len(str(label)) for label in pairs), default=0)
    for label, value in pairs.items():
        click.echo(f"{str(label).ljust(width)}  {fmt(value)}")


def table(rows: list[JsonDict], columns: dict[str, str]) -> None:
    """Print rows as aligned columns. `columns` maps each header to the key of its cell."""
    if not rows:
        click.echo("Nothing to show.")
        return
    lines = [list(columns)] + [[fmt(row.get(key)) for key in columns.values()] for row in rows]
    widths = [max(len(line[i]) for line in lines) for i in range(len(columns))]
    for line in lines:
        click.echo("  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip())


def status_text(sim: JsonDict) -> str:
    """`running (40%)`. The percentage only says something while the simulation runs,
    and not every run type reports one."""
    if sim["status"] == "running" and sim.get("progress") is not None:
        return f"{sim['status']} ({sim['progress']}%)"
    return sim["status"]


#: What --json prints of a simulation, in this order. Left out: `perf` (CPU and memory samples, most of the
#: answer) and the internal fields (trace_context, org_id, created_by...). The Python client returns everything.
SIMULATION_FIELDS = (
    "id",
    "title",
    "description",
    "status",
    "progress",
    "launch_error",
    "run_type_id",
    "project_id",
    "created_at",
    "started_at",
    "finished_at",
    "compute_time_ms",
    "total_time_ms",
    "data",
    "result",
)


def simulation_view(sim: JsonDict) -> JsonDict:
    """The fields of SIMULATION_FIELDS the simulation has, `result` decoded: what --json prints of it."""
    view = {key: sim[key] for key in SIMULATION_FIELDS if key in sim}
    if "result" in view:
        view["result"] = decode_field(view["result"])
    return view


def print_simulation(sim: JsonDict) -> None:
    """Print a simulation, and its result values once it has some."""
    labels = {
        "Simulation": "id",
        "Title": "title",
        "Created": "created_at",
        "Started": "started_at",
        "Finished": "finished_at",
        "Error": "launch_error",
    }
    pairs = {label: sim[key] for label, key in labels.items() if sim.get(key)}
    pairs["Status"] = status_text(sim)
    fields(pairs)
    result = decode_field(sim.get("result"))
    if isinstance(result, dict) and result:
        click.echo("\nResults:")
        fields(result)


def finish(state: State, sim: JsonDict) -> None:
    """Print a simulation, and exit with EXIT_SIMULATION_FAILED when it failed or was cancelled, so that
    scripts stop and can tell it from an error of the command."""
    show(state, simulation_view(sim), print_simulation)
    if sim["status"] in FAILED_STATUSES:
        sys.exit(EXIT_SIMULATION_FAILED)


# Input


def parse_params(pairs: tuple[str, ...]) -> JsonDict:
    """-p KEY=VALUE pairs as a dict. A value that reads as JSON (210000, true, [1, 2]) is taken as such,
    else as text."""
    data = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise click.BadParameter(f"expected KEY=VALUE, got {pair!r}", param_hint="-p")
        data[key] = json_or_text(value)
    return data


def _json_object(file: IO[str], param_hint: str) -> JsonDict:
    """The JSON object an open file holds, else a usage error naming the option."""
    try:
        data = json.load(file)
    except json.JSONDecodeError as e:
        raise click.BadParameter(f"not valid JSON: {e}", param_hint=param_hint) from None
    if not isinstance(data, dict):
        raise click.BadParameter("must hold a JSON object", param_hint=param_hint)
    return data


def _is_stdin(file: IO[str] | None) -> bool:
    return getattr(file, "name", None) == "<stdin>"


def read_data(data_file: IO[str] | None, params: tuple[str, ...]) -> JsonDict:
    """The input values given by --data (an open JSON file) and -p KEY=VALUE, -p winning."""
    data = _json_object(data_file, "--data") if data_file else {}
    data.update(parse_params(params))
    return data


def data_options(f: F) -> F:
    """--data and -p, the input values given as JSON or as KEY=VALUE pairs."""
    f = click.option(
        "-p",
        "--param",
        "params",
        multiple=True,
        metavar="KEY=VALUE",
        help="One input value, repeatable. Numbers, true/false and JSON are parsed.",
    )(f)
    return click.option(
        "--data", "data_file", type=click.File("r"), metavar="FILE", help="JSON file of input values, - for stdin."
    )(f)


def create_options(f: F) -> F:
    """--title, --description and --project, for a command that creates a simulation."""
    f = click.option("--project", "project_id", metavar="ID", help="Project to create the simulation in.")(f)
    f = click.option("--description", default="", help="Free text kept with the simulation.")(f)
    return click.option("--title", default="", help="Title shown in the list of simulations.")(f)


def run_simulation(
    state: State,
    run_type: str,
    data: JsonDict,
    files: Mapping[str, str | Path] | None = None,
    *,
    launch: bool = True,
    wait: bool = True,
    interval: float = 15,
    timeout: float | None = None,
    output: Path | None = None,
    **create: Any,
) -> None:
    """Client.run, telling the progress on stderr. Then print the simulation and its results, download
    its result files into `output` when given and it completed, and exit with code 3 if it failed.
    `create` takes title, description and project_id."""

    def progress(sim: JsonDict) -> None:
        # Said at once: if an upload fails afterwards, the simulation exists and can be completed by hand.
        click.echo(f"Created {sim['id']}" if sim["status"] == "pending_launch" else status_text(sim), err=True)

    def uploaded(name: str) -> None:
        click.echo(f"Uploaded {name}", err=True)

    sim = state.client.run(
        run_type,
        data,
        files=files,
        launch=launch,
        wait=wait,
        interval=interval,
        timeout=timeout,
        on_update=progress,
        on_upload=uploaded,
        **create,
    )
    if output is not None and sim["status"] == "completed":
        paths = state.client.download_all(sim["id"], output)
        click.echo(f"{len(paths)} result file(s) downloaded to {output}", err=True)
    finish(state, sim)


# Commands generated from the inputs of a run type


# Not click.ParamType[...]: it is generic in recent click only, and subscripting it breaks older ones.
class Number(click.ParamType):  # type: ignore[type-arg]
    """A JSON number within bounds: an integer when typed as one, else a float. Accepts a decimal comma."""

    name = "number"

    def __init__(self, low: float | None = None, high: float | None = None) -> None:
        self.low, self.high = low, high

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> Any:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            text = str(value).strip().replace(",", ".")
            try:
                value = int(text)
            except ValueError:
                try:
                    value = float(text)
                except ValueError:
                    self.fail(f"{value!r} is not a number", param, ctx)
        if not math.isfinite(value):
            self.fail(f"{value} is not a finite number", param, ctx)
        if self.low is not None and value < self.low:
            self.fail(f"must be >= {self.low}, got {value}", param, ctx)
        if self.high is not None and value > self.high:
            self.fail(f"must be <= {self.high}, got {value}", param, ctx)
        return value


class JsonValue(click.ParamType):  # type: ignore[type-arg]
    """A list (JSON, path of a JSON file, or comma-separated items), a 2d-list (JSON or path of a JSON
    file), or anything else (JSON when it reads as JSON, else text)."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.name = {"list": "list", "2d-list": "json"}.get(kind, "value")

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> Any:
        if not isinstance(value, str):
            return value  # a default of the run type, already typed
        if self.kind == "any":
            return json_or_text(value)
        text = Path(value).read_text() if Path(value).is_file() else value
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            if self.kind != "list":
                self.fail("expected a JSON array of arrays, or the path of a JSON file holding one", param, ctx)
            parsed = [json_or_text(item.strip()) for item in value.split(",")]
        if self.kind == "list":
            return parsed if isinstance(parsed, list) else [parsed]
        if not (isinstance(parsed, list) and all(isinstance(row, list) for row in parsed)):
            self.fail("expected a JSON array of arrays", param, ctx)
        return parsed


def input_option(inp: JsonDict, flag: str, param: str) -> click.Option:
    """The option of one input of a run type. Its value is converted, but select values, files and
    folders are finished by the command (see simulation_command)."""
    kind = inp.get("type")
    default = inp.get("default")
    help_parts = [inp.get("label") or inp["name"], inp.get("description")]
    if inp.get("unit") and inp["unit"] != "-":
        help_parts.append(f"Unit: {inp['unit']}")
    if inp.get("required") and default is None:
        help_parts.append("Required")
    decls = [f"--{flag}", param]
    extra: JsonDict = {"default": default, "show_default": default is not None}

    if kind == "number":
        low, high = inp.get("min"), inp.get("max")
        extra["type"] = Number(low, high)
        if low is not None and high is not None:
            help_parts.append(f"Between {low} and {high}")
        elif low is not None or high is not None:
            help_parts.append(f"At least {low}" if low is not None else f"At most {high}")
    elif kind == "boolean":
        decls = [f"--{flag}/--no-{flag}", param]
        extra["default"] = bool(default) if default is not None else None
    elif kind == "select":
        options = inp.get("options") or []
        extra["type"] = click.Choice([str(o["value"]) for o in options])
        extra["default"] = None if default is None else str(default)
        if any(str(o.get("label")) != str(o["value"]) for o in options):
            help_parts.append("Options: " + ", ".join(f"{o['value']} ({o.get('label')})" for o in options))
    elif kind in ("file", "directory"):
        extra["type"] = click.Path(exists=True, file_okay=kind == "file", dir_okay=kind == "directory", path_type=Path)
        extra["default"], extra["show_default"] = None, False
        if inp.get("extensions"):
            help_parts.append("Extensions: " + ", ".join(inp["extensions"]))
    elif kind in ("list", "2d-list"):
        extra["type"] = JsonValue(kind)
        help_parts.append(
            "JSON, or the path of a JSON file" + (", or items separated by commas" if kind == "list" else "")
        )
    elif kind != "string":
        extra["type"] = JsonValue("any")

    help_text = ". ".join(str(part).strip().rstrip(".") for part in help_parts if part) + "."
    return click.Option(decls, help=help_text, **extra)


def upload_name(inp: JsonDict, path: Path) -> str:
    """The name a file or folder input is uploaded under, which is also its value in the data: the
    `filename` of the input (`original`: the local name), else the input name, plus the extension of a file."""
    filename = inp.get("filename")
    if filename == "original":
        return re.sub(r"[^A-Za-z0-9._-]+", "_", path.name)
    if filename:
        return filename
    return inp["name"] if inp.get("type") == "directory" else inp["name"] + path.suffix


def simulation_command(
    run_type: str, inputs: list[JsonDict], *, name: str | None = None, help: str | None = None
) -> click.Command:
    """A command that runs a simulation of `run_type` (slug or id), with one option per input.

    `inputs` are the inputs the run type declares (see compute_cli.client.inputs_of), passed as they are:
    nothing is read from the server to build the command. The command fills in the defaults, checks
    the required inputs, bounds, choices and file extensions, uploads the files, launches the
    simulation, waits for its end and prints its results.
    """

    def load_args(ctx: click.Context, param: click.Parameter, file: IO[str] | None) -> JsonDict:
        """--args, read before the other options: its `metadata` (options) and `data` (input values) become
        defaults, which the options typed on the command line replace. Returns the keys of `data` the run
        type does not declare, sent as they are."""
        if file is None:
            return {}
        ctx.meta["compute_cli.args_stdin"] = _is_stdin(file)
        args = _json_object(file, "--args")
        if set(args) - {"metadata", "data"}:
            raise click.BadParameter('expected the keys "metadata" and "data" only', param_hint="--args")
        metadata, data = args.get("metadata", {}), args.get("data", {})
        if not (isinstance(metadata, dict) and isinstance(data, dict)):
            raise click.BadParameter('"metadata" and "data" must hold JSON objects', param_hint="--args")

        inputs = {inp["name"]: name for name, _, inp in specs}
        params = {p.name: p for p in ctx.command.params}
        # `data` and `-p` are what the "data" section is for.
        options = {
            opt[2:]: p.name
            for p in ctx.command.params
            if p.name not in {*inputs.values(), param.name, "data_file", "params"}
            for opt in p.opts
            if opt.startswith("--")
        }
        defaults: JsonDict = {}
        for key, value in metadata.items():
            option = options.get(key.replace("_", "-"))
            if option is None:
                raise click.BadParameter(f'no option --{key}, in "metadata"', param_hint="--args")
            defaults[option] = value
        extra: JsonDict = {}
        for key, value in data.items():
            if key not in inputs:
                extra[key] = value
            elif value is not None and isinstance(params[inputs[key]].type, click.Choice):
                defaults[inputs[key]] = str(value)  # click 8.1 matches the choice "1", not 1
            else:
                defaults[inputs[key]] = value
        ctx.default_map = {**(ctx.default_map or {}), **defaults}
        return extra

    @click.command(
        name or run_type,
        help=help
        or f"Run a simulation of {run_type}.\n\n"
        "Creates it, uploads its input files, launches it, waits for its end and prints its results.",
    )
    @click.option(
        "--args",
        "args_data",
        type=click.File("r"),
        metavar="FILE",
        is_eager=True,
        callback=load_args,
        help='JSON file of the options, - for stdin: {"metadata": {"title": ..., "output": ...}, '
        '"data": {INPUT NAME: VALUE}}. A file input holds a local path, uploaded. '
        "--data, -p and the options typed on the command line win over it.",
    )
    @data_options
    @create_options
    @click.option(
        "-I",
        "--interactive",
        is_flag=True,
        help="Ask for the required inputs still missing once the options, --args, --data and -p are read.",
    )
    @click.option(
        "--no-wait", is_flag=True, help="Return once the simulation is launched, without waiting for its end."
    )
    @click.option(
        "-o",
        "--output",
        type=click.Path(file_okay=False, path_type=Path),
        help="Download the result files into this folder once completed.",
    )
    @wait_options
    @_json_option
    @click.pass_context
    def command(
        ctx: click.Context,
        /,
        args_data: JsonDict,
        data_file: IO[str] | None,
        params: tuple[str, ...],
        title: str,
        description: str,
        project_id: str | None,
        interactive: bool,
        no_wait: bool,
        output: Path | None,
        interval: float,
        timeout: float | None,
        as_json: bool,
        **values: Any,
    ) -> None:
        state = ctx.ensure_object(State)
        state.as_json = as_json or state.as_json
        if ctx.meta.get("compute_cli.args_stdin") and _is_stdin(data_file):
            raise click.UsageError("--args - and --data - both read stdin: give one of them a file.")
        defaults: JsonDict = {}
        given: JsonDict = {}
        files: dict[str, Path] = {}
        for param, flag, inp in specs:
            value = values[param]
            if value is None:
                continue
            explicit = ctx.get_parameter_source(param) is ParameterSource.COMMANDLINE
            (given if explicit else defaults)[inp["name"]] = _input_value(inp, value, flag, files)

        # Defaults and --args, then --data and -p, then the options typed on the command line.
        data = {**defaults, **args_data, **read_data(data_file, params), **given}
        required = [spec for spec in specs if spec[2].get("required")]
        if interactive and any(inp["name"] not in data for _, _, inp in required):
            with _keyboard(bool(ctx.meta.get("compute_cli.args_stdin")) or _is_stdin(data_file)) as can_ask:
                for param, flag, inp in required:
                    if can_ask and inp["name"] not in data:
                        option = next(p for p in ctx.command.params if p.name == param)
                        data[inp["name"]] = _ask(ctx, inp, option, flag, files)
        missing = [f"--{flag}" for _, flag, inp in required if inp["name"] not in data]
        if missing:
            raise click.UsageError(f"Missing option {', '.join(repr(m) for m in missing)}.")
        run_simulation(
            state,
            run_type,
            data,
            files,
            wait=not no_wait,
            interval=interval,
            timeout=timeout,
            output=output,
            title=title,
            description=description,
            project_id=project_id,
        )

    # An input that would take the name of an option of the command gets --input-<name>.
    fixed = {opt[2:] for p in command.params for opt in p.opts if opt.startswith("--")} | {"help"}
    specs: list[
        tuple[str, str, JsonDict]
    ] = []  # (click parameter name, option flag, input), read by `command` when it runs
    for i, inp in enumerate(inputs):
        flag = inp["name"].replace("_", "-")
        if flag in fixed or (inp.get("type") == "boolean" and f"no-{flag}" in fixed):
            flag = f"input-{flag}"
        specs.append((f"input_{i}", flag, inp))

    # The inputs first in the help, before the options every generated command has.
    command.params[:0] = [input_option(inp, flag, param) for param, flag, inp in specs]
    return command


def _check_extension(inp: JsonDict, path: Path, flag: str) -> None:
    allowed = {ext.lower().lstrip(".") for ext in inp.get("extensions") or []}
    if inp.get("type") == "file" and allowed and path.suffix.lower().lstrip(".") not in allowed:
        raise click.BadParameter(
            f"{path.name} does not have one of the extensions {', '.join(sorted(allowed))}", param_hint=f"--{flag}"
        )


def _input_value(inp: JsonDict, value: Any, flag: str, files: dict[str, Path]) -> Any:
    """The value an input takes in the data, from the converted value of its option: a file or folder is
    added to `files` and takes the name it is uploaded under, a select takes the option value with its type."""
    if inp.get("type") in ("file", "directory"):
        _check_extension(inp, value, flag)
        name = upload_name(inp, value)
        files[name] = value
        return name
    if inp.get("type") == "select":
        return next(o["value"] for o in inp["options"] if str(o["value"]) == value)
    return value


def _ask(ctx: click.Context, inp: JsonDict, option: click.Parameter, flag: str, files: dict[str, Path]) -> Any:
    """Ask for the value of an input, on stderr so that --json keeps stdout clean. The answer is checked
    like the option of the input, and asked again until it is valid."""
    text = inp.get("label") or inp["name"]
    if inp.get("unit") and inp["unit"] != "-":
        text += f" ({inp['unit']})"
    if inp.get("type") == "boolean":
        return click.confirm(text, default=None, err=True)
    choices = inp.get("options") or []
    labelled = any(str(o.get("label")) != str(o["value"]) for o in choices)
    if labelled:
        text += " (" + ", ".join(f"{o['value']}: {o.get('label')}" for o in choices) + ")"
    return click.prompt(
        text,
        type=option.type,  # shows the choices of a select
        show_choices=not labelled,
        value_proc=lambda answer: _input_value(inp, option.type.convert(answer, option, ctx), flag, files),
        err=True,
    )


@contextlib.contextmanager
def _keyboard(stdin_used: bool) -> Iterator[bool]:
    """Read the answers from the terminal when --args - or --data - used stdin up. Yields False when there
    is no terminal to read from (CI): the inputs stay missing."""
    if not stdin_used:
        yield True
        return
    try:
        terminal = open("CONIN$" if sys.platform == "win32" else "/dev/tty")  # noqa: SIM115  (closed below)
    except OSError:
        yield False
        return
    saved, sys.stdin = sys.stdin, terminal
    try:
        yield True
    finally:
        sys.stdin = saved
        terminal.close()


# Account commands, shared by every CLI built with `app`


@click.command()
@pass_state
def login(state: State) -> None:
    """Store an API key for the next commands.

    Asks for the key without echoing it, checks it against the server, then writes it to
    ~/.compute-cli, readable by you only. With --url, the server URL is stored as well.
    """
    api_key = click.prompt("API key", hide_input=True).strip()
    client = Client(api_key=api_key, url=state.url)
    me = client.me()
    with config.edit() as stored:
        stored["api_key"] = api_key
        if state.url:
            stored["url"] = client.url
    click.echo(f"Logged in as {_account(me)} on {client.url}.")
    click.echo(f"API key stored in {config.config_path()}.")


def _account(me: JsonDict) -> str:
    """`CI pipeline (Acme)`: the account behind an API key, from the answer of /api/me."""
    return f"{me.get('display_name') or me.get('email') or me['id']} ({me['org']['name']})"


def _prompted_url(value: str) -> str:
    try:
        return config.normalize_url(value)
    except config.ConfigError as e:
        raise click.UsageError(str(e)) from None  # click.prompt asks again


@click.command()
def configure() -> None:
    """Set the server URL, the API key and the wait for the rate limit, one question each.

    Enter keeps the value in brackets. The API key is checked against the server. Nothing is written
    before the last answer: Ctrl-C leaves the config file as it was.
    """
    stored = config.load()
    click.echo(f"Config file: {config.config_path()}")
    for variable in ("COMPUTE_URL", "COMPUTE_API_KEY"):
        if os.environ.get(variable):
            click.secho(f"{variable} is set: it wins over the config file.", fg="yellow", err=True)

    url = click.prompt("Server URL", default=stored.get("url") or config.DEFAULT_URL, value_proc=_prompted_url)
    # Asked before the key, which is checked with it: a self-signed server refuses the check otherwise.
    dev_mode = click.confirm(
        "Dev mode: skip the SSL certificate checks (self-signed server)?", default=stored.get("dev_mode") is True
    )

    current = stored.get("api_key")
    while True:
        hint = f" [{current[:8]}...] (Enter to keep)" if current else ""
        api_key = click.prompt(f"API key{hint}", default="", show_default=False, hide_input=True).strip() or current
        if not api_key:
            click.echo(
                f'  No API key: create one on the "API keys" page of the portal, then `{prog_name()} configure`.'
            )
            break
        try:
            click.echo(f"  Logged in as {_account(Client(api_key=api_key, url=url, dev_mode=dev_mode).me())}")
            break
        except (ComputeCliError, OSError) as e:
            click.echo(f"  Check failed: {e}")
            if click.confirm("Keep it anyway?", default=False):
                break

    throttle = click.confirm("Wait for the rate limit of the API key?", default=stored.get("throttle") is not False)

    # Locked only now: other programs using the key update the file at each launch.
    with config.edit() as new:
        if url == config.DEFAULT_URL:
            new.pop("url", None)
        else:
            new["url"] = url
        if api_key:
            new["api_key"] = api_key
        if throttle:
            new.pop("throttle", None)
        else:
            new["throttle"] = False
        if dev_mode:
            new["dev_mode"] = True
        else:
            new.pop("dev_mode", None)
    click.echo(f"Configuration saved in {config.config_path()}.")


@click.command()
def logout() -> None:
    """Remove the stored API key.

    The key itself stays valid: revoke it from the organization portal if it must stop working.
    """
    with config.edit() as stored:
        removed = stored.pop("api_key", None)
    click.echo(f"API key removed from {config.config_path()}." if removed else "No stored API key.")


@click.command()
@pass_state
def whoami(state: State) -> None:
    """Show the account behind the API key.

    With its organization, its roles and the remaining credits.
    """

    def human(me: JsonDict) -> None:
        fields(
            {
                "Name": me.get("display_name"),
                "Email": me.get("email"),
                "Organization": me["org"]["name"],
                "Roles": ", ".join(me.get("roles") or []),
                "Credits": me.get("credit_balance"),
                "Server": state.client.url,
            }
        )

    show(state, state.client.me(), human)


@click.group("config")
def config_group() -> None:
    """Show or change the stored configuration (~/.compute-cli)."""


@config_group.command("show")
@pass_state
def config_show(state: State) -> None:
    """Show the server URL and the API key in use, and where each comes from."""
    stored = config.load()
    client = state.client
    api_key = client.api_key
    rate = client.rate_limit() if api_key else None
    info = {
        "config_file": str(config.config_path()),
        "url": client.url,
        "url_source": "--url"
        if state.url
        else "COMPUTE_URL"
        if os.environ.get("COMPUTE_URL")
        else "config file"
        if stored.get("url")
        else "default",
        # Never the whole key: its first characters are enough to recognise it.
        "api_key": f"{api_key[:8]}..." if api_key else None,
        "api_key_source": "COMPUTE_API_KEY"
        if os.environ.get("COMPUTE_API_KEY")
        else "config file"
        if api_key
        else None,
        "throttle": client.throttle,
        "throttle_source": "--no-throttle"
        if state.throttle is False
        else "config file"
        if "throttle" in stored
        else "default",
        "dev_mode": client.dev_mode,
        "dev_mode_source": "config file" if "dev_mode" in stored else "default",
        "rate_limit": rate,
    }
    show(
        state,
        info,
        lambda info: fields(
            {
                "Config file": info["config_file"],
                "Server URL": f"{info['url']} ({info['url_source']})",
                "API key": f"{info['api_key']} ({info['api_key_source']})"
                if api_key
                else f"none, run `{prog_name()} login`",
                "Wait for rate limit": f"{'on' if info['throttle'] else 'off'} ({info['throttle_source']})",
                "Dev mode": f"{'on, SSL certificates not checked' if info['dev_mode'] else 'off'} "
                f"({info['dev_mode_source']})",
                "Rate limit": f"{rate['limit']} launches per minute, {rate['remaining']} left, "
                f"new window in {rate['reset_in']}s"
                if rate
                else "not known yet, the next launch will tell",
            }
        ),
    )


@config_group.command("set-url")
@click.argument("url")
def config_set_url(url: str) -> None:
    """Store the server URL to use instead of the default one."""
    try:
        url = config.normalize_url(url)
    except config.ConfigError as e:
        raise click.BadParameter(str(e), param_hint="URL") from None
    with config.edit() as stored:
        stored["url"] = url
    click.echo(f"Server URL set to {url}.")


@config_group.command("unset-url")
def config_unset_url() -> None:
    """Forget the stored server URL and go back to the default one."""
    with config.edit() as stored:
        stored.pop("url", None)
    click.echo(f"Server URL back to {config.DEFAULT_URL}.")


@config_group.command("throttle")
@click.argument("mode", type=click.Choice(["on", "off"]))
def config_throttle(mode: str) -> None:
    """Wait for the rate limit of the API key, or never wait.

    on (the default): the programs using the key share its launches per minute, through the config file,
    and wait for the next minute when they are used up, saying so on stderr. off: a launch over the
    limit fails at once. --no-throttle does the same for one command.
    """
    with config.edit() as stored:
        if mode == "on":
            stored.pop("throttle", None)
        else:
            stored["throttle"] = False
    click.echo(
        "Commands wait for the rate limit of the API key."
        if mode == "on"
        else "Commands never wait: a launch over the rate limit fails at once."
    )


@config_group.command("dev-mode")
@click.argument("mode", type=click.Choice(["on", "off"]))
def config_dev_mode(mode: str) -> None:
    """Skip the SSL certificate checks, for a development server with a self-signed certificate.

    on: anyone between you and the server may read the API key, so keep it for development servers.
    Each command then says on stderr that the certificates are not checked. off (the default): they are.
    """
    with config.edit() as stored:
        if mode == "on":
            stored["dev_mode"] = True
        else:
            stored.pop("dev_mode", None)
    click.echo(
        "Dev mode on: SSL certificates are not checked. Turn it off with "
        f"`{prog_name()} config dev-mode off` once done."
        if mode == "on"
        else "Dev mode off: SSL certificates are checked."
    )


@click.command(cls=ProgHelpCommand)
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
@click.pass_context
def completion(ctx: click.Context, shell: str) -> None:
    """Print the completion script of a shell.

    \b
      bash:  eval "$({prog} completion bash)"    in ~/.bashrc
      zsh:   eval "$({prog} completion zsh)"     in ~/.zshrc
      fish:  {prog} completion fish > ~/.config/fish/completions/{prog}.fish
    """
    prog = prog_name()
    complete_var = "_" + re.sub(r"\W", "_", prog).upper() + "_COMPLETE"
    completion_class = get_completion_class(shell)
    assert completion_class is not None  # shell is one of the choices, all known to click
    click.echo(completion_class(ctx.find_root().command, {}, prog, complete_var).source())


def app(name: str, help: str | None = None, *, version: str | None = None) -> click.Group:
    """The root group of a CLI: -h, -V, --url, --json, one-line errors, and the commands login, logout,
    whoami, configure, config and completion. Add your commands to it with `@main.command()` or
    `main.add_command`. `version` defaults to the version of compute-cli."""

    @click.group(name, cls=RootGroup, context_settings=CONTEXT_SETTINGS, help=help)
    @click.version_option(version or __version__, "-V", "--version", prog_name=name)
    @click.option(
        "--no-throttle",
        is_flag=True,
        help="Never wait for the rate limit of the API key: a launch over it fails at once. "
        'Lasting: "throttle": false in the config file (`config throttle off`).',
    )
    @pass_state
    def root(state: State, no_throttle: bool) -> None:
        if no_throttle:
            state.throttle = False

    for command in (login, logout, whoami, configure, config_group, completion):
        root.add_command(command)
    return root
