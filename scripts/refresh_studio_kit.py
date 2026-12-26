"""Verify or refresh the edge Studio Kit volume from an isolated, read-only checkout."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stack_service.studio_kit import (  # noqa: E402
    _STATIC_RESOURCES,
    list_studio_kit_resources,
    studio_kit_ready,
)

SOURCE = Path("/studio-kit-source")
STORE = Path("/app/studio-kit-data/store")
_STATIC = {uri: path for uri, path, *_ in _STATIC_RESOURCES}
_GENERATION = re.compile(r"kit-[0-9a-f]{32}")


def _contents(root: Path) -> dict[str, bytes]:
    """Use the service's own resource inventory. Never mirror a whole checkout."""
    root = root.resolve(strict=True)
    files = {}
    for item in list_studio_kit_resources(root):
        uri = item["uri"]
        if uri in _STATIC:
            name = _STATIC[uri]
        elif uri.startswith("studio-kit://brands/"):
            filename = uri.removeprefix("studio-kit://brands/")
            if filename.startswith(".") or Path(filename).name != filename or ".." in filename:
                continue
            name = f"shared/brands/{filename}"
        else:
            continue
        path = root / name
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError("Unexpected link in the kit")
        files[name] = path.read_bytes()
        files[name].decode("utf-8")
    if not studio_kit_ready(root):
        raise ValueError("Kit is incomplete")
    return files


def sync(source: Path, store: Path, *, refresh: bool = False) -> str:
    """Publish a complete generation with one relative symlink swap. Retain its predecessor."""
    import fcntl  # The edge refresh job runs on Linux. No persistent lock file.

    lock = os.open(store, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, (fcntl.LOCK_EX if refresh else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        files = _contents(source)
        current = store / "current"
        previous = None
        if current.is_symlink():
            target = os.readlink(current)
            if not _GENERATION.fullmatch(target) or (store / target).is_symlink():
                raise ValueError("Unmanaged snapshot link")
            previous = store / target
            try:
                if _contents(previous) == files:
                    return "current"
            except (OSError, ValueError):
                # A missing or damaged generation can be rebuilt from the verified source.
                pass
        elif current.exists():
            raise ValueError("Unmanaged snapshot directory")
        if not refresh:
            return "stale"

        generation = store / f"kit-{uuid.uuid4().hex}"
        generation.mkdir()
        try:
            for name, data in files.items():
                dest = generation / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            if _contents(generation) != files or _contents(source) != files:
                raise ValueError("Kit changed while staging")
            link = generation / ".activate"
            link.symlink_to(generation.name, target_is_directory=True)
            os.replace(link, current)
        except (OSError, ValueError):
            shutil.rmtree(generation, ignore_errors=True)
            raise
        for entry in store.iterdir():
            if (entry not in (generation, previous) and _GENERATION.fullmatch(entry.name)
                    and not entry.is_symlink() and entry.is_dir()):
                shutil.rmtree(entry, ignore_errors=True)
        return "refreshed"
    finally:
        os.close(lock)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true", help="Check the active snapshot against the checkout (default)")
    mode.add_argument("--refresh", action="store_true", help="Publish a validated snapshot if it differs")
    args = parser.parse_args(argv)
    try:
        status = sync(SOURCE, STORE, refresh=args.refresh)
    except BlockingIOError:
        print("Studio Kit refresh is already running.", file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError):
        # Do not print checkout contents, resource names or parser exceptions in deployment logs.
        print("Studio Kit validation failed. Check the source mount, UX guide, rules and snapshot volume.", file=sys.stderr)
        return 2
    print(f"Studio Kit snapshot is {status}.")
    return 1 if status == "stale" else 0


if __name__ == "__main__":
    raise SystemExit(main())
