"""Constant-memory JSON tokens and cursor helpers for bounded validators."""

from __future__ import annotations

import json
import hashlib
import re
from pathlib import Path
from typing import Iterator

CAPTURE_BYTES = 4096
INTEGER_RE = re.compile(r"-?(?:0|[1-9][0-9]*)\Z")
Token = tuple[str, str | None, int]


def _tokens(path: Path) -> Iterator[Token]:
    state = "value"
    captured = bytearray()
    length = 0
    escaped = False

    def finish_scalar() -> Token:
        nonlocal captured, length
        raw = bytes(captured)
        if state == "string":
            value = None if length > CAPTURE_BYTES else json.loads(
                '"' + raw.decode("utf-8") + '"'
            )
        else:
            value = raw.decode("ascii")
        result = (state, value, length)
        captured = bytearray()
        length = 0
        return result

    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            index = 0
            while index < len(block):
                byte = block[index]
                reprocess = False
                if state == "string":
                    if escaped:
                        escaped = False
                        length += 1
                        if length <= CAPTURE_BYTES:
                            captured.append(byte)
                    elif byte == 92:
                        escaped = True
                        length += 1
                        if length <= CAPTURE_BYTES:
                            captured.append(byte)
                    elif byte == 34:
                        yield finish_scalar()
                        state = "value"
                    else:
                        length += 1
                        if length <= CAPTURE_BYTES:
                            captured.append(byte)
                elif state in {"number", "literal"}:
                    if byte in b" \t\r\n,]}":
                        yield finish_scalar()
                        state = "value"
                        reprocess = True
                    else:
                        length += 1
                        if length > 128:
                            raise ValueError("JSON scalar token exceeds its semantic bound")
                        captured.append(byte)
                elif byte in b" \t\r\n":
                    pass
                elif byte == 34:
                    state = "string"
                    escaped = False
                elif byte in b"{}[],:":
                    yield (chr(byte), None, 0)
                elif byte == 45 or 48 <= byte <= 57:
                    state = "number"
                    captured.append(byte)
                    length = 1
                elif byte in b"tfn":
                    state = "literal"
                    captured.append(byte)
                    length = 1
                else:
                    raise ValueError("JSON contains an invalid semantic token")
                if not reprocess:
                    index += 1
    if state in {"number", "literal"}:
        yield finish_scalar()
    elif state != "value":
        raise ValueError("JSON semantic token stream is truncated")
    yield ("eof", None, 0)


class JsonTokenCursor:
    def __init__(self, path: Path, max_elements: int):
        self.stream = iter(_tokens(path))
        self.current = next(self.stream)
        self.max_elements = max_elements

    def advance(self) -> Token:
        token = self.current
        self.current = next(self.stream)
        return token

    def expect(self, kind: str) -> Token:
        if self.current[0] != kind:
            raise ValueError(f"JSON requires {kind}, found {self.current[0]}")
        return self.advance()

    def string(self, *, nonempty: bool = False) -> tuple[str | None, int]:
        _, value, length = self.expect("string")
        if nonempty and length == 0:
            raise ValueError("JSON requires a non-empty string")
        return value, length

    def integer(self) -> int:
        _, value, _ = self.expect("number")
        if value is None or not INTEGER_RE.fullmatch(value):
            raise ValueError("JSON requires an integer")
        return int(value)

    def members(self, *, track_duplicates: bool = True):
        self.expect("{")
        seen: set[bytes] = set()
        if self.current[0] == "}":
            self.advance()
            return
        while True:
            key, _ = self.string()
            key_id = hashlib.sha256(key.encode("utf-8")).digest() if key is not None else None
            if key is None or (track_duplicates and key_id in seen):
                raise ValueError("JSON object key is oversized or duplicated")
            if track_duplicates:
                seen.add(key_id)
            self.expect(":")
            yield key
            if self.current[0] == "}":
                self.advance()
                return
            self.expect(",")

    def skip_value(self, depth: int = 0) -> str:
        if depth >= 64:
            raise ValueError("JSON nesting exceeds its semantic bound")
        kind = self.current[0]
        if kind in {"string", "number", "literal"}:
            self.advance()
            return kind
        if kind == "{":
            for _ in self.members(track_duplicates=False):
                self.skip_value(depth + 1)
            return "object"
        if kind == "[":
            self.advance()
            count = 0
            if self.current[0] == "]":
                self.advance()
                return "array"
            while True:
                self.skip_value(depth + 1)
                count += 1
                if count > self.max_elements:
                    raise ValueError("JSON array exceeds its semantic element bound")
                if self.current[0] == "]":
                    self.advance()
                    return "array"
                self.expect(",")
        raise ValueError("JSON value has an invalid type")
