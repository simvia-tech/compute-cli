<p align="center"><img src="https://raw.githubusercontent.com/simvia-tech/compute-cli/main/assets/logo-simvia.svg" alt="Simvia Logo" width="50%" /></p>

<p align="center">
  <a href="https://github.com/simvia-tech/compute-cli/releases"><img src="https://img.shields.io/badge/version-0.10.0-blue" alt="Version" /></a>
  <a href="https://github.com/simvia-tech/compute-cli/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="License" /></a>
</p>

# compute-cli

Command line interface and Python client of the [Simvia](https://simvia.tech) compute platform: launch a simulation, follow it and download its results, from a terminal, a script or a CI job.

> Beta (0.x): commands and options may still change before 1.0. You need an account on the platform and an API key.

## Installation

Python 3.10 or later, with [pipx](https://pipx.pypa.io):

```bash
pipx install compute-cli
```

## Usage

Create an API key on the **API keys** page of the organization portal, then:

```bash
cp-cli login             # asks for the key and stores it
cp-cli run-types list    # the kinds of simulation you can launch
cp-cli run beam -h       # one option per input of the run type

# upload the files, launch, wait, download the results
cp-cli run beam --young-modulus 210000 --mesh mesh.med -o results/
```

`cp-cli -h` lists the commands, and every command has its own `-h`.

The same from Python:

```python
from compute_cli import Client

client = Client()  # same key as the CLI
sim = client.run("beam", {"young_modulus": 210000, "mesh": "mesh.med"}, files={"mesh.med": "mesh.med"})
print(client.result(sim["id"]))
```

Configuration, scripting, rate limit, the Python client and building your own CLI are in [docs/usage.md](https://github.com/simvia-tech/compute-cli/blob/main/docs/usage.md).

## Development

```bash
uv sync
uv run python tests/test_compute_cli.py
uv run ruff format && uv run ruff check
uv run mypy
```

## Contributing

Issues and pull requests are welcome: see [CONTRIBUTING.md](https://github.com/simvia-tech/compute-cli/blob/main/CONTRIBUTING.md) and our [Code of Conduct](https://github.com/simvia-tech/compute-cli/blob/main/CODE_OF_CONDUCT.md).

Thanks to the contributors:

- Lucas S.

## License

MIT, see [LICENSE](https://github.com/simvia-tech/compute-cli/blob/main/LICENSE).

## Contact Us

Open a [GitHub issue](https://github.com/simvia-tech/compute-cli/issues/new) or reach us on [simvia.tech](https://simvia.tech/fr#contact).
