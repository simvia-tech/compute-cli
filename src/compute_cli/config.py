"""The config file (~/.compute-cli, or the path in COMPUTE_CONFIG), shared by every CLI built on compute-cli.

It holds the API key, the server URL, whether to wait for the rate limit ("throttle"), and the state of
the rate limit of each key ("rate_limits"), which the processes update at each launch. Every
change goes through `edit()`, under a lock, so that two processes never lose each other's writes.

The API key and the URL are taken, from the strongest to the weakest, from an explicit argument, the
environment (COMPUTE_API_KEY, COMPUTE_URL), the config file, then the default URL.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import urllib.parse
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import ComputeCliError

DEFAULT_URL = "https://compute.simvia-app.fr"


class ConfigError(ComputeCliError):
    """The config file cannot be read."""


def config_path() -> Path:
    return Path(os.environ.get("COMPUTE_CONFIG") or Path.home() / ".compute-cli")


def load() -> dict[str, Any]:
    """Content of the config file, {} when there is none."""
    path = config_path()
    try:
        config = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON ({e}). Fix it, or delete it and log in again.") from None
    if not isinstance(config, dict):
        raise ConfigError(f"{path} must hold a JSON object. Fix it, or delete it and log in again.")
    return config


def save(config: dict[str, Any]) -> None:
    """Write the config file, readable by its owner only since it holds the API key. Use `edit()` instead:
    without its lock, a write may undo the one of another process."""
    path = config_path()
    # Written aside then moved in place: a reader never sees half a file, a crash never loses the key.
    # mkstemp creates it 0600, so the key is never readable by others, even briefly.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(config, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


@contextlib.contextmanager
def edit() -> Iterator[dict[str, Any]]:
    """The content of the config file, locked against the other processes until the block ends, then
    written back if it changed (deleted if it ended up empty). Raises OSError when the file cannot be locked."""
    with _locked():
        config = load()
        before = json.dumps(config, sort_keys=True)
        yield config
        if json.dumps(config, sort_keys=True) == before:
            return
        if config:
            save(config)
        else:
            config_path().unlink(missing_ok=True)


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    path = config_path()
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt

            # ponytail: LK_LOCK gives up after 10 s; the lock is held a few ms per API call, and never during a wait.
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            yield  # closing the file releases the lock
    finally:
        os.close(fd)


def normalize_url(url: str) -> str:
    """The server root: the docs give the API base with a trailing /api, the paths of the client already have it.
    Raises ConfigError when it is not an http(s) URL, wherever it comes from."""
    url = url.strip().rstrip("/").removesuffix("/api")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigError(f"expected an http(s) URL, got {url!r}")
    return url


def resolve(api_key: str | None = None, url: str | None = None) -> tuple[str | None, str]:
    """The API key (None when there is none anywhere) and the server URL to use."""
    config = load()
    api_key = api_key or os.environ.get("COMPUTE_API_KEY") or config.get("api_key")
    url = url or os.environ.get("COMPUTE_URL") or config.get("url") or DEFAULT_URL
    return api_key, normalize_url(url)
