#!/usr/bin/env python3
"""One-use-token dispatcher for the external supervised PDF route."""

from __future__ import annotations

import argparse
import hashlib
import os
import stat
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parents[2]


class DispatchError(RuntimeError):
    pass


def runtime_root() -> Path:
    value = os.environ.get("XDG_RUNTIME_DIR")
    if not value:
        raise DispatchError("XDG_RUNTIME_DIR is required for supervised dispatch")
    root = Path(value).resolve(strict=True)
    info = root.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise DispatchError("XDG_RUNTIME_DIR must be owned and private")
    return root


def consume_token(token: str, source: Path) -> None:
    if len(token) != 64 or any(character not in "0123456789abcdef" for character in token):
        raise DispatchError("invalid dispatch token")
    token_file = runtime_root() / "pdf-convert" / "dispatch-tokens" / token
    try:
        info = token_file.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 256):
            raise DispatchError("invalid dispatch token file")
        expected = token_file.read_text(encoding="ascii").strip()
        identity = hashlib.sha256(str(source.resolve(strict=True)).encode()).hexdigest()
        if expected != identity:
            raise DispatchError("dispatch token does not authorize this source")
        token_file.unlink()
    except FileNotFoundError as error:
        raise DispatchError("dispatch token is absent or already used") from error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dispatch one PDF to the safe supervisor")
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--token", required=True)
    args = parser.parse_args(argv)
    source = Path(os.path.abspath(args.pdf))
    if source.is_symlink() or not source.is_file() or source.suffix.lower() != ".pdf":
        raise DispatchError("dispatcher accepts one existing PDF")
    consume_token(args.token, source)
    launcher = REPO_DIR / "run-folder.sh"
    completed = subprocess.run(["bash", str(launcher), "--file", str(source)], check=False)
    return completed.returncode


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (DispatchError, OSError) as error:
        print(f"pdf-convert dispatch: {error}", file=sys.stderr)
        raise SystemExit(2)
