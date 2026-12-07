"""Python client and command line interface of the Simvia compute platform API."""

__version__ = "0.10.0"


class ComputeCliError(Exception):
    """Base of the errors compute-cli raises: `except ComputeCliError` handles any of them."""


from .client import ApiError, Client  # noqa: E402  (client reads __version__ and ComputeCliError)

__all__ = ["ApiError", "Client", "ComputeCliError", "__version__"]
