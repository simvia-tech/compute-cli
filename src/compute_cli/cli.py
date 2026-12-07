"""The `cp-cli` command line, built from the blocks of compute_cli.kit."""

from __future__ import annotations

from pathlib import Path
from typing import IO, Any

import click

from . import ComputeCliError
from .client import JsonDict, find_run_type, inputs_of
from .kit import (
    State,
    app,
    create_options,
    data_options,
    fields,
    finish,
    pass_state,
    print_simulation,
    read_data,
    run_simulation,
    show,
    simulation_command,
    simulation_view,
    status_text,
    table,
    wait_options,
)

main = app(
    "cp-cli",
    help="""Command line interface of the Simvia compute platform.

    Create an API key on the "API keys" page of the organization portal, then:

    \b
      cp-cli login
      cp-cli run-types list
      cp-cli run my-run-type --young-modulus 210000 --mesh mesh.med -o results/

    The API key and the server URL come from COMPUTE_API_KEY and COMPUTE_URL when they are set (handy
    in CI), else from ~/.compute-cli, written by `cp-cli login`.

    Every command takes -h for its own help, and --json to print JSON instead of text.

    Exit codes: 0 done, 1 error, 2 wrong usage, 3 the simulation failed or was cancelled.
    """,
)


def parse_file_specs(specs: tuple[str, ...]) -> dict[str, str]:
    """[NAME=]PATH specs as {name the file is stored under: local path}. NAME defaults to the file name."""
    files = {}
    for spec in specs:
        name, sep, path = spec.partition("=")
        if not sep:
            name, path = Path(spec).name, spec
        files[name] = path
    return files


# Run types


@main.group("run-types")
def run_types() -> None:
    """Browse the kinds of simulation you can launch."""


@run_types.command("list")
@pass_state
def run_types_list(state: State) -> None:
    """List the run types."""
    columns = {"SLUG": "slug", "NAME": "name", "CREDITS": "credit_cost", "ID": "id"}
    show(state, state.client.run_types(), lambda rows: table(rows, columns))


@run_types.command("show")
@pass_state
@click.argument("run_type")
def run_types_show(state: State, run_type: str) -> None:
    """Show a run type, given by slug or id, and the inputs it expects."""

    def human(rt: JsonDict) -> None:
        fields(
            {
                "Name": rt.get("name"),
                "Slug": rt.get("slug"),
                "Id": rt.get("id"),
                "Credits": rt.get("credit_cost"),
                "Description": rt.get("description"),
            }
        )
        click.echo("\nInputs:")
        table(
            inputs_of(rt),
            {
                "NAME": "name",
                "TYPE": "type",
                "REQUIRED": "required",
                "DEFAULT": "default",
                "UNIT": "unit",
                "LABEL": "label",
            },
        )
        click.echo(f"\nOptions to run it: cp-cli run {rt.get('slug') or rt['id']} -h")

    show(state, state.client.run_type(run_type), human)


# One command per run type


class RunTypeCommands(click.Group):
    """`cp-cli run RUN_TYPE`: the commands are the run types, built from the inputs they declare."""

    def list_commands(self, ctx: click.Context) -> list[str]:
        try:
            return sorted(rt["slug"] for rt in ctx.ensure_object(State).run_types if rt.get("slug"))
        except ComputeCliError:
            return []  # no key yet, server down: the help still shows

    def get_command(self, ctx: click.Context, name: str) -> click.Command | None:
        run_type = find_run_type(ctx.ensure_object(State).run_types, name)
        if run_type is None:
            return None
        about = [
            run_type.get("name") or name,
            run_type.get("description"),
            (
                "Creates a simulation, uploads its input files, launches it "
                f"(debits {run_type.get('credit_cost', '?')} credits), waits for its end and prints its results."
            ),
        ]
        help_text = "\n\n".join(part for part in about if part)
        return simulation_command(
            run_type.get("slug") or run_type["id"], inputs_of(run_type), name=name, help=help_text
        )


@main.group(cls=RunTypeCommands, subcommand_metavar="RUN_TYPE [OPTIONS]")
def run() -> None:
    """Run a simulation in one command, with an option per input.

    Creates the simulation, uploads its input files, launches it, waits for its end and prints its
    results. The options of a run type are listed by `cp-cli run RUN_TYPE -h`.

    \b
      cp-cli run beam --young-modulus 210000 --mesh mesh.med -o results/
      cp-cli run beam --args beam.json
      cp-cli run beam -I                     # asks for the missing inputs
      jq '.data.young_modulus = 1e5' beam.json | cp-cli run beam --args -

    The run type is read from the server first, so give --url before `run`: `cp-cli --url URL run ...`.
    """


# Simulations, step by step


@main.group()
def sim() -> None:
    """Create, launch, follow and download simulations."""


@sim.command("create")
@pass_state
@click.argument("run_type")
@data_options
@create_options
@click.option(
    "-f",
    "--file",
    "files",
    multiple=True,
    metavar="[NAME=]PATH",
    help="Input file or folder to upload, repeatable. "
    "NAME is the name the run type expects, default: the name of the file.",
)
@click.option(
    "--launch", is_flag=True, help="Launch the simulation once created. Debits the credit cost of the run type."
)
@click.option("--wait", is_flag=True, help="Launch, then wait until the simulation ends. Exit code 3 if it fails.")
@wait_options
def sim_create(
    state: State,
    run_type: str,
    data_file: IO[str] | None,
    params: tuple[str, ...],
    title: str,
    description: str,
    project_id: str | None,
    files: tuple[str, ...],
    launch: bool,
    wait: bool,
    interval: float,
    timeout: float | None,
) -> None:
    """Create a simulation of RUN_TYPE (slug or id), from raw input values.

    Nothing runs and nothing is debited until the simulation is launched, with --launch, --wait or
    `cp-cli sim launch`. `cp-cli run` does the same with an option per input, defaults and checks.

    \b
      cp-cli sim create beam -p young_modulus=210000 -p mesh=mesh.med -f mesh.med
      cp-cli sim create beam --data inputs.json -f mesh.med --wait
    """
    run_simulation(
        state,
        run_type,
        read_data(data_file, params),
        parse_file_specs(files),
        launch=launch or wait,
        wait=wait,
        interval=interval,
        timeout=timeout,
        title=title,
        description=description,
        project_id=project_id,
    )


@sim.command("upload")
@pass_state
@click.argument("simulation_id")
@click.argument("files", nargs=-1, required=True, metavar="[NAME=]PATH...")
def sim_upload(state: State, simulation_id: str, files: tuple[str, ...]) -> None:
    """Upload input files or folders to a simulation that is not launched yet.

    NAME is the name the run type expects, default: the name of the file. A file uploaded under an
    existing name replaces it.
    """
    for name, path in parse_file_specs(files).items():
        state.client.upload_input(simulation_id, path, name)
        click.echo(f"Uploaded {name}", err=True)


@sim.command("launch")
@pass_state
@click.argument("simulation_id")
@click.option("--wait", is_flag=True, help="Wait until the simulation ends. Exit code 3 if it fails.")
@wait_options
def sim_launch(state: State, simulation_id: str, wait: bool, interval: float, timeout: float | None) -> None:
    """Launch a simulation. Debits the credit cost of its run type.

    A simulation is launched once: to run it again, create a new one.
    """
    launched = state.client.launch(simulation_id)
    if wait:
        launched = state.client.wait(simulation_id, interval=interval, timeout=timeout, on_update=_progress)
    finish(state, launched)


def _progress(sim: JsonDict) -> None:
    click.echo(status_text(sim), err=True)


@sim.command("status")
@pass_state
@click.argument("simulation_id")
@click.option("--steps", is_flag=True, help="Also show the steps, with the reason of a failure.")
def sim_status(state: State, simulation_id: str, steps: bool) -> None:
    """Show the status, progress and results of a simulation."""
    simulation = simulation_view(state.client.simulation(simulation_id))
    if steps:
        simulation["steps"] = state.client.steps(simulation_id)

    def human(simulation: JsonDict) -> None:
        print_simulation(simulation)
        if steps:
            click.echo("\nSteps:")
            table(
                simulation["steps"],
                {"#": "step_index", "STEP": "step_name", "STATUS": "status", "FAILURE": "failure_reason"},
            )

    show(state, simulation, human)


@sim.command("wait")
@pass_state
@click.argument("simulation_id")
@wait_options
def sim_wait(state: State, simulation_id: str, interval: float, timeout: float | None) -> None:
    """Wait until a simulation is completed, failed or cancelled.

    Exit code 0 when it completed, 3 when it failed or was cancelled, 1 when --timeout ran out.
    """
    finish(state, state.client.wait(simulation_id, interval=interval, timeout=timeout, on_update=_progress))


@sim.command("list")
@pass_state
@click.option(
    "--status",
    type=click.Choice(["draft", "active", "completed", "issues"]),
    multiple=True,
    help="Keep these statuses only, repeatable. issues: failed or cancelled.",
)
@click.option("-q", "--query", help="Search in titles, descriptions and ids.")
@click.option("--page", type=click.IntRange(min=0), default=0, show_default=True)
@click.option("--page-size", type=click.IntRange(1, 100), default=25, show_default=True)
def sim_list(state: State, status: tuple[str, ...], query: str | None, page: int, page_size: int) -> None:
    """List the simulations of your organization, newest first."""

    def human(result: JsonDict) -> None:
        table(
            result["data"], {"ID": "id", "STATUS": "status", "%": "progress", "CREATED": "created_at", "TITLE": "title"}
        )
        click.echo(f"\n{len(result['data'])} of {result['total_count']} simulation(s), page {page}.")

    listed = state.client.simulations(status=",".join(status) or None, q=query, page=page, page_size=page_size)
    listed["data"] = [simulation_view(sim) for sim in listed["data"]]
    show(state, listed, human)


@sim.command("cancel")
@pass_state
@click.argument("simulation_id")
def sim_cancel(state: State, simulation_id: str) -> None:
    """Stop a running simulation. It stops within a few seconds, not at once."""
    state.client.cancel(simulation_id)
    show(state, {"id": simulation_id}, lambda _: click.echo(f"Cancellation of {simulation_id} requested."))


@sim.command("logs")
@pass_state
@click.argument("simulation_id")
@click.option("--step", metavar="STEP", help="Only this step, by index or name.")
def sim_logs(state: State, simulation_id: str, step: str | None) -> None:
    """Print the logs of a simulation, step by step.

    The log of a step is stored when the step ends: a running step has no log here yet.
    """
    logs = state.client.logs(simulation_id)
    if step is not None:
        logs = [log for log in logs if step in (str(log.get("step_index")), log.get("step_name"))]

    def human(logs: list[JsonDict]) -> None:
        if not logs:
            click.echo("No stored log yet.")
        for log in logs:
            click.secho(f"== step {log.get('step_index')}: {log.get('step_name')} ==", bold=True)
            click.echo(log.get("log_content") or "")

    show(state, logs, human)


@sim.command("result")
@pass_state
@click.argument("simulation_id")
def sim_result(state: State, simulation_id: str) -> None:
    """Print the result values of a completed simulation."""

    def human(result: Any) -> None:
        if not result:
            click.echo("No result yet.")
        elif isinstance(result, dict):
            fields(result)
        else:
            click.echo(result)

    show(state, state.client.result(simulation_id), human)


@sim.command("files")
@pass_state
@click.argument("simulation_id")
@click.option("--inputs", is_flag=True, help="List the input files instead of the result files.")
def sim_files(state: State, simulation_id: str, inputs: bool) -> None:
    """List the result files of a simulation."""
    show(
        state,
        state.client.files(simulation_id, inputs=inputs),
        lambda rows: table(rows, {"FILE": "key", "SIZE": "size"}),
    )


@sim.command("download")
@pass_state
@click.argument("simulation_id")
@click.argument("files", nargs=-1, metavar="[FILE]...")
@click.option(
    "-o",
    "--output",
    type=click.Path(file_okay=False, path_type=Path),
    default=".",
    show_default=True,
    help="Folder to download into.",
)
@click.option("--inputs", is_flag=True, help="Download input files instead of result files.")
def sim_download(state: State, simulation_id: str, files: tuple[str, ...], output: Path, inputs: bool) -> None:
    """Download the result files of a simulation.

    All of them when no FILE is given. FILE is a name printed by `cp-cli sim files`. Files keep their
    relative path under the output folder.
    """
    paths = state.client.download_all(simulation_id, output, inputs=inputs, keys=list(files))

    def human(paths: list[str]) -> None:
        for path in paths:
            click.echo(path)
        click.echo(f"{len(paths)} file(s) downloaded.", err=True)

    show(state, [str(path) for path in paths], human)
