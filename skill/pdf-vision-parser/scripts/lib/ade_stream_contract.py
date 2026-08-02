"""Path-aware, bounded validation for the public ADE JSON artifact."""

from __future__ import annotations

from pathlib import Path
import hashlib
import re

from .json_token_cursor import CAPTURE_BYTES, JsonTokenCursor

ID_RE = re.compile(r"(0|[1-9][0-9]*)-(0|[1-9][0-9]*)\Z")


class _AdeParser(JsonTokenCursor):
    def __init__(self, path: Path, schema_version: str, page_ids: list[int],
                 max_elements: int):
        super().__init__(path, max_elements)
        self.schema_version = schema_version
        self.page_ids = page_ids
        self.page_set = set(page_ids)
        self.metadata: dict[str, object] = {}
        self.section_counts: dict[str, int] = {}
        self.grounding_ids: set[bytes] = set()
        self.grounding_map_ids: set[bytes] = set()
        self.grounding_sequences: dict[int, set[int]] = {}
        self.grounding_map_sequences: dict[int, set[int]] = {}
        self.chunk_ids: set[bytes] = set()

    def parse_metadata(self) -> None:
        values: dict[str, object] = {}
        for key in self.members():
            if key in {"total_pages", "total_chunks", "grounded_elements"}:
                values[key] = self.integer()
            elif key in {"source", "schema_version"}:
                value, length = self.string(nonempty=True)
                if value is None or length > CAPTURE_BYTES:
                    raise ValueError("ADE metadata string exceeds its bound")
                values[key] = value
            else:
                raise ValueError(f"unexpected ADE metadata key: {key}")
        required = {"source", "total_pages", "total_chunks", "grounded_elements",
                    "schema_version"}
        if set(values) != required:
            raise ValueError("ADE metadata fields are incomplete")
        if (values["schema_version"] != self.schema_version
                or values["total_pages"] != len(self.page_ids)
                or not 0 <= values["total_chunks"] <= self.max_elements
                or not 0 <= values["grounded_elements"] <= self.max_elements):
            raise ValueError("ADE metadata values do not match the expected artifact")
        self.metadata = values

    def parse_top_level(self) -> None:
        keys = []
        for key in self.members():
            keys.append(key)
            if key != "full_markdown":
                raise ValueError(f"unexpected ADE top_level key: {key}")
            self.string()
        if keys != ["full_markdown"]:
            raise ValueError("ADE top_level fields are incomplete")

    def parse_split(self) -> None:
        self.expect("[")
        found: list[int] = []
        if self.current[0] != "]":
            while True:
                values: dict[str, object] = {}
                for key in self.members():
                    if key == "page_number":
                        values[key] = self.integer()
                    elif key == "markdown":
                        self.string()
                        values[key] = True
                    else:
                        raise ValueError(f"unexpected ADE split key: {key}")
                if set(values) != {"page_number", "markdown"}:
                    raise ValueError("ADE split entry is incomplete")
                found.append(int(values["page_number"]))
                if len(found) > len(self.page_ids):
                    raise ValueError("ADE split_level exceeds the expected page count")
                if self.current[0] == "]":
                    break
                self.expect(",")
        self.expect("]")
        if found != self.page_ids:
            raise ValueError("ADE split_level page IDs do not match the expected page set")
        self.section_counts["split_level"] = len(found)

    def parse_chunks(self) -> None:
        self.expect("[")
        count = 0
        chunk_ids = self.chunk_ids
        if self.current[0] != "]":
            while True:
                values: dict[str, object] = {}
                for key in self.members():
                    if key == "page_number":
                        values[key] = self.integer()
                    elif key in {"chunk_id", "type"}:
                        value, length = self.string(nonempty=True)
                        if value is None or length > CAPTURE_BYTES:
                            raise ValueError(f"ADE chunk {key} exceeds its bound")
                        values[key] = value if key == "chunk_id" else length
                    elif key == "content":
                        self.string()
                        values[key] = True
                    else:
                        raise ValueError(f"unexpected ADE chunk key: {key}")
                if (set(values) != {"chunk_id", "page_number", "type", "content"}
                        or values["page_number"] not in self.page_set):
                    raise ValueError("ADE chunk entry is incomplete or has an invalid page")
                chunk_id = str(values["chunk_id"])
                match = ID_RE.fullmatch(chunk_id)
                if not match or int(match.group(1)) not in self.page_set:
                    raise ValueError("ADE chunk IDs have an invalid page prefix or format")
                chunk_digest = hashlib.sha256(chunk_id.encode("utf-8")).digest()
                if chunk_digest in chunk_ids:
                    raise ValueError("ADE chunk IDs are duplicated")
                chunk_ids.add(chunk_digest)
                count += 1
                if count > self.max_elements:
                    raise ValueError("ADE chunk_level exceeds its element bound")
                if self.current[0] == "]":
                    break
                self.expect(",")
        self.expect("]")
        self.section_counts["chunk_level"] = count

    def parse_map(self, name: str) -> None:
        count = 0
        ids = self.grounding_ids if name == "grounding" else self.grounding_map_ids
        sequences = (self.grounding_sequences if name == "grounding"
                     else self.grounding_map_sequences)
        for key in self.members(track_duplicates=False):
            match = ID_RE.fullmatch(key)
            if not match or int(match.group(1)) not in self.page_set:
                raise ValueError(f"ADE {name} key has an invalid page prefix or format")
            page, ordinal = int(match.group(1)), int(match.group(2))
            key_digest = hashlib.sha256(key.encode("utf-8")).digest()
            if key_digest in ids:
                raise ValueError(f"ADE {name} keys are duplicated")
            ids.add(key_digest)
            sequences.setdefault(page, set()).add(ordinal)
            if self.skip_value() != "object":
                raise ValueError(f"ADE {name} values must be objects")
            count += 1
            if count > self.max_elements:
                raise ValueError(f"ADE {name} exceeds its element bound")
        self.section_counts[name] = count

    def parse(self) -> dict[str, object]:
        sections: set[str] = set()
        for key in self.members():
            sections.add(key)
            if key == "metadata":
                self.parse_metadata()
            elif key == "top_level":
                self.parse_top_level()
            elif key == "split_level":
                self.parse_split()
            elif key == "chunk_level":
                self.parse_chunks()
            elif key in {"grounding", "grounding_map"}:
                self.parse_map(key)
            else:
                raise ValueError(f"unexpected ADE root section: {key}")
        required = {"metadata", "top_level", "split_level", "chunk_level",
                    "grounding", "grounding_map"}
        if sections != required or self.current[0] != "eof":
            raise ValueError("ADE root sections are incomplete or contain trailing data")
        if (self.section_counts.get("chunk_level") != self.metadata.get("total_chunks")
                or self.section_counts.get("grounding") != self.metadata.get("grounded_elements")
                or self.section_counts.get("grounding_map") != self.metadata.get("grounded_elements")):
            raise ValueError("ADE section counts do not match metadata")
        for page, ordinals in self.grounding_sequences.items():
            expected_zero = set(range(len(ordinals)))
            expected_one = set(range(1, len(ordinals) + 1))
            if len(ordinals) != len(set(ordinals)):
                                print(f"DEBUG non-seq: page={page} ordinals={sorted(ordinals)[:30]}", file=__import__('sys').stderr)
                                raise ValueError(f"ADE grounding IDs are not sequential (page {page})")
        if self.grounding_sequences != self.grounding_map_sequences:
            raise ValueError("ADE grounding and grounding_map page IDs differ")
        if self.grounding_ids != self.grounding_map_ids:
            raise ValueError("ADE grounding and grounding_map IDs differ")
        if not self.chunk_ids.issubset(self.grounding_ids):
            raise ValueError("ADE chunk IDs are missing from grounding")
        return self.metadata


def validate_ade_stream(path: Path, schema_version: str, page_ids: list[int],
                        max_elements: int) -> dict[str, object]:
    """Validate exact ADE nesting and counts with memory bounded by nesting depth."""
    if not page_ids or len(page_ids) != len(set(page_ids)):
        raise ValueError("expected ADE page IDs are empty or duplicated")
    return _AdeParser(path, schema_version, page_ids, max_elements).parse()
