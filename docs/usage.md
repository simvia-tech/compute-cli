# compute-cli: usage

The reference behind the [README](../README.md). Every command also has its own `-h`.

## Run a simulation: `cp-cli run`

`cp-cli run RUN_TYPE` has one option per input the run type declares, read from the server, so a new run type needs no new code:

| Input type | Option | Example |
|---|---|---|
| number | a number, checked against the bounds of the input | `--young-modulus 210000` |
| boolean | a flag | `--symmetric` / `--no-symmetric` |
| string | text | `--steel-grade S355` |
| select | one of the option values | `--loading 1` |
| list | JSON, a JSON file, or comma-separated items | `--names E,NU` |
| 2d-list | JSON or a JSON file | `--grid '[[1, 2], [3, 4]]'` |
| file | a local file, checked against the allowed extensions | `--mesh beam.med` |
| directory | a local folder, uploaded with its tree | `--csv-data dic/` |

- Defaults of the run type are filled in, required inputs are checked before anything is created.
- A file is uploaded under the name the run type finds it by: the `filename` of the input, else the input name plus the extension of the file (`--mesh my_beam.med` is stored as `mesh.med`).
- `--data inputs.json` and `-p KEY=VALUE` give values as JSON, including keys the run type does not declare. The options typed on the command line win.
- `--args case.json` gives every option from one file, `--args -` from stdin (`jq ... case.json | cp-cli run beam --args -`):

  ```json
  {
    "metadata": {"title": "Beam, steel", "output": "results/", "no-wait": false},
    "data": {"young_modulus": 210000, "mesh": "beam.med", "law": "hockett"}
  }
  ```

  `metadata` holds the options of the command by name (`title`, `description`, `project`, `output`, `no-wait`, `interval`, `timeout`, `json`). `data` holds the input values by input name, converted and checked like their options: a file input is a local path, relative to the current folder, and is uploaded. Keys the run type does not declare are sent as they are. `--data`, `-p` and the options typed on the command line win over the file.
- `-I` (`--interactive`) asks for the required inputs still missing once the options, `--args`, `--data` and `-p` are read, each answer checked like its option. With `--args -` or `--data -`, the answers are read from the terminal: `jq ... case.json | cp-cli run beam --args - -I`.
- `--no-wait` returns once launched, `-o DIR` downloads the result files once completed, `--json` prints the simulation as JSON.
- An input whose name is one of the options above (`title`, `output`...) gets `--input-<name>`.
- The run type is read from the server first, so put `--url` before `run`: `cp-cli --url URL run beam ...`.

`cp-cli sim ...` does the same steps one at a time, with raw values and no checks.

## Configuration

`cp-cli login` writes the API key to `~/.compute-cli`, a JSON file readable by you only:

```json
{
  "api_key": "cpk_...",
  "url": "https://compute.example.com"
}
```

`url` is optional: without it the CLI talks to `https://compute.simvia-app.fr`. Set it with `cp-cli login --url URL` or `cp-cli config set-url URL`, drop it with `cp-cli config unset-url`.

Each value is taken from the first place that has it:

| | API key | Server URL |
|---|---|---|
| 1. Argument | `Client(api_key=...)` | `--url`, `Client(url=...)` |
| 2. Environment | `COMPUTE_API_KEY` | `COMPUTE_URL` |
| 3. Config file | `api_key` | `url` |
| 4. Default | none | `https://compute.simvia-app.fr` |

`cp-cli configure` sets the URL, the API key and the wait for the rate limit, one question each. `COMPUTE_CONFIG` moves the config file. `cp-cli config show` tells which values are in use and where they come from.

The file also holds `"throttle": false` when waiting for the rate limit is turned off, and, under `rate_limits`, what the server last said about the rate limit of each key (identified by a digest, never the key itself). Every program using compute-cli updates it under a lock, next to it in `~/.compute-cli.lock`.

In CI, skip `cp-cli login` and set `COMPUTE_API_KEY` as a masked variable.

## Commands

| Command | |
|---|---|
| `cp-cli login`, `logout`, `whoami` | Store or remove the API key, show the account behind it |
| `cp-cli configure` | Set the server URL, the API key and the wait for the rate limit, one question each |
| `cp-cli config show`, `set-url`, `unset-url`, `throttle on\|off`, `dev-mode on\|off` | Show or change the configuration |
| `cp-cli run-types list`, `show RUN_TYPE` | The kinds of simulation you can launch, and their inputs |
| `cp-cli run RUN_TYPE` | Run a simulation from start to end, one option per input |
| `cp-cli sim create RUN_TYPE` | Create a simulation from raw values; `--launch` or `--wait` to start it |
| `cp-cli sim upload`, `launch`, `cancel` | The same steps, one at a time |
| `cp-cli sim status`, `wait`, `list` | Follow simulations |
| `cp-cli sim logs`, `result`, `files`, `download` | Read what a simulation produced |
| `cp-cli completion bash\|zsh\|fish` | Shell completion script |

A run type is named by its slug or its id.

### Scripting

- `--json` prints JSON instead of text: `cp-cli run beam ... --no-wait --json | jq -r .id`. A simulation comes with its main fields only (`SIMULATION_FIELDS` of `compute_cli.kit`: no `perf` nor internal fields) and `result` decoded: `cp-cli run beam ... --json | jq '.result."Max stress"'`. The Python client returns everything.
- Progress and notices go to stderr, results to stdout.
- Exit codes: `0` done, `1` error (API, network, configuration, `--timeout` ran out), `2` wrong usage, `3` the simulation failed or was cancelled (`run`, `sim create --wait`, `sim launch --wait`, `sim wait`).

### Rate limit

An API key may launch a limited number of simulations or batches per minute (5 by default, set per organization). Every other call is free: creating, uploading, following and downloading never count. The CLI keeps under the limit instead of being refused:

- The answer to a launch tells how many launches the key has left in the current minute. The CLI notes it in the config file, so that every program using the key, `cp-cli` or a CLI built on `compute_cli.kit`, shares the same count, even when they run at the same time.
- When the launches are used up, the next launch waits for the next minute and says so on stderr:
  `Rate limit of this API key reached (5 launches per minute): waiting 42s before the next call.`
- If the server refuses a launch all the same (the key is also used by curl or a script), the CLI waits for the delay the server asks for and tries again.

To never wait, and have a launch over the limit fail at once with the delay to wait:

- for one command: `cp-cli --no-throttle ...`;
- for good: `cp-cli config throttle off` (`"throttle": false` in the config file), back with `cp-cli config throttle on`;
- in Python: `Client(throttle=False)`.

`cp-cli config show` gives the limit of the key, the launches left and when the next minute starts.

## Use as a Python library

Everything the CLI does goes through `compute_cli.Client`:

```python
from compute_cli import ApiError, Client

client = Client()  # same key and URL as the CLI; or Client(api_key="cpk_...", url="https://...")

# create, upload, launch and wait in one call
sim = client.run(
    "beam",
    {"young_modulus": 210000, "mesh": "mesh.med"},  # a file input holds the name the file is uploaded under
    files={"mesh.med": "cases/my_beam.med"},  # that name -> the local file or folder
    title="Beam, steel",
    on_update=lambda s: print(s["status"]),
)
if sim["status"] == "completed":
    print(client.result(sim["id"]))
    client.download_all(sim["id"], "results/")
```

The steps are also there one by one: `create_simulation`, `upload_input`, `launch`, `wait`, `cancel`, `logs`, `files`, `download`. `inputs_of(client.run_type("beam"))` gives the inputs a run type declares. Unlike `cp-cli run`, the library sends `data` as it is: no defaults, no checks.

Methods return the JSON answers of the API as they are. An error answer raises `ApiError`, with the HTTP `status` and the `message` of the server; a broken config file raises `ConfigError`. Both derive from `ComputeCliError`, so `except ComputeCliError` handles any of them. Endpoints without a method of their own are reachable with `client.request("GET", "/api/projects")`.

A GET answered 502, 503 or 504 (server restarting) is tried again after 2, 4 then 8 seconds. That and the waits for the rate limit are said as warnings of the `compute_cli` logger, on stderr when logging is not set up. To hide them:

```python
import logging

logging.getLogger("compute_cli").setLevel(logging.ERROR)
```

## Build a CLI for one run type

`compute_cli.kit` holds what `cp-cli` is made of, to give a run type its own command, e.g. `beam run --young-modulus 210000 --mesh beam.med`. That command shares the key, the configuration and the launch count of `cp-cli`, and waits for the rate limit the same way, with nothing to write.

```python
# beam_cli.py
import click

from compute_cli.kit import app, pass_state, show, simulation_command

# The inputs of the run type, as `cp-cli run-types show beam --json | jq '.input_template | fromjson | .inputs'` prints them.
# Pasted here, so that building the command needs no API call; update them when the run type changes.
INPUTS = [
    {"name": "young_modulus", "label": "Young's modulus", "type": "number", "unit": "N/mm^2", "required": True},
    {"name": "mesh", "label": "Mesh", "type": "file", "extensions": [".med"], "required": True},
]

main = app(
    "beam", help="Beam check on the Simvia compute platform."
)  # login, logout, whoami, configure, config, completion
main.add_command(simulation_command("beam", INPUTS, name="run"))  # same command as `cp-cli run beam`


@main.command()
@pass_state  # --url, --json, and state.client
@click.argument("simulation_id")
def stress(state, simulation_id):
    """Print the maximum stress of a finished beam check."""
    result = state.client.result(simulation_id) or {}
    show(state, result, lambda r: click.echo(f"Max stress: {r.get('Max stress')} N/mm^2"))
```

```toml
# pyproject.toml of the beam CLI
[project]
name = "beam-cli"
dependencies = ["compute-cli @ git+https://github.com/simvia-tech/compute-cli.git"]

[project.scripts]
beam = "beam_cli:main"   # name the script like the app: messages say `beam login`
```

What `compute_cli.kit` offers:

| | |
|---|---|
| `app(name, help, version=None)` | Root group: `-h`, `-V`, `--url`, `--json`, `--no-throttle`, one-line errors, and the account and config commands |
| `simulation_command(run_type, inputs, name=None, help=None)` | A command with one option per input, as `cp-cli run` builds it |
| `pass_state` | Gives a command `--url`, `--json` and the `State`: `state.client`, `state.as_json` |
| `run_simulation(state, run_type, data, files, ...)` | `Client.run` with progress on stderr, results printed, exit code 3 (`EXIT_SIMULATION_FAILED`) on failure |
| `data_options`, `read_data`, `wait_options` | `--data` / `-p`, and `--interval` / `--timeout` |
| `show`, `fields`, `table`, `print_simulation`, `finish`, `simulation_view` | Output: JSON with `--json`, aligned text otherwise |

## Troubleshooting

- **Which key, which server?** `cp-cli config show` tells which values are in use and where they come from (argument, environment, config file).
- **No API key**: create one on the **API keys** page of the organization portal, then `cp-cli login` or `cp-cli configure`.
- **A command waits before a launch**: the launches of the key are used up for this minute, see [Rate limit](#rate-limit). `cp-cli --no-throttle ...` fails at once instead.
- **Warnings about a 502, 503 or 504**: the server is restarting, the GET is tried again after 2, 4 then 8 seconds.
- **SSL certificate errors on a development server with a self-signed certificate**: `cp-cli config dev-mode on` (`"dev_mode": true` in the file, or a question of `cp-cli configure`) skips the checks of the SSL certificates, for the API and for the uploads and downloads. Anyone between you and the server may then read the API key: every command says on stderr that the certificates are not checked, and `cp-cli config dev-mode off` turns it off. In Python: `Client(dev_mode=True)`.
