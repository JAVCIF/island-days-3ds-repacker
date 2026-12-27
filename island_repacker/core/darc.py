from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import struct


class DarcError(ValueError):
    pass


@dataclass(frozen=True)
class DarcFile:
    internal_path: str
    offset: int
    size: int
    entry_index: int


class DarcArchive:
    def __init__(self, data: bytes, source_path: Path | None = None) -> None:
        self.data = data
        self.source_path = source_path
        self.files = self._parse()
        self._files_by_path = {item.internal_path.lower(): item for item in self.files}

    @classmethod
    def from_path(cls, path: str | Path) -> "DarcArchive":
        source = Path(path)
        return cls(source.read_bytes(), source)

    def _parse(self) -> list[DarcFile]:
        data = self.data
        if len(data) < 0x1C or data[:4] != b"darc":
            raise DarcError("Not a DARC archive.")
        byte_order = data[4:6]
        if byte_order != b"\xff\xfe":
            raise DarcError("Only little-endian DARC archives are supported.")

        file_size = struct.unpack_from("<I", data, 0x0C)[0]
        table_offset = struct.unpack_from("<I", data, 0x10)[0]
        if file_size > len(data) or table_offset + 12 > len(data):
            raise DarcError("Corrupted DARC header.")

        root_name, root_parent, entry_count = struct.unpack_from("<III", data, table_offset)
        if not (root_name >> 24) or entry_count <= 0:
            raise DarcError("Invalid DARC root entry.")

        entries: list[dict[str, int | str | bool]] = []
        name_table_offset = table_offset + entry_count * 12
        for index in range(entry_count):
            packed_name, data_offset, data_length = struct.unpack_from(
                "<III", data, table_offset + index * 12
            )
            is_directory = bool((packed_name >> 24) & 1)
            name_offset = packed_name & 0x00FFFFFF
            name_position = name_table_offset + name_offset
            if name_position > len(data):
                raise DarcError("Invalid DARC name offset.")

            chars: list[str] = []
            while name_position + 2 <= len(data):
                codepoint = struct.unpack_from("<H", data, name_position)[0]
                name_position += 2
                if codepoint == 0:
                    break
                chars.append(chr(codepoint))
            entries.append(
                {
                    "directory": is_directory,
                    "name": "".join(chars),
                    "offset": data_offset,
                    "length": data_length,
                }
            )

        paths: dict[int, str] = {}

        def walk(directory_index: int, prefix: str) -> None:
            end_index = int(entries[directory_index]["length"])
            child_index = directory_index + 1
            while child_index < end_index:
                entry = entries[child_index]
                name = str(entry["name"])
                full_path = f"{prefix}/{name}" if prefix else name
                paths[child_index] = full_path
                if bool(entry["directory"]):
                    walk(child_index, full_path)
                    child_index = int(entry["length"])
                else:
                    child_index += 1

        # Entry 1 is the conventional "." directory used by these archives.
        root_directory = 1 if entry_count > 1 and bool(entries[1]["directory"]) else 0
        walk(root_directory, "")

        files: list[DarcFile] = []
        for index, internal_path in paths.items():
            entry = entries[index]
            if bool(entry["directory"]):
                continue
            offset = int(entry["offset"])
            size = int(entry["length"])
            if offset + size > len(data):
                raise DarcError(f"File {internal_path} exceeds the DARC size.")
            files.append(DarcFile(internal_path, offset, size, index))
        return files

    def get(self, internal_path: str) -> DarcFile:
        try:
            return self._files_by_path[internal_path.replace("\\", "/").lower()]
        except KeyError as exc:
            raise DarcError(f"Resource not found in DARC: {internal_path}") from exc

    def read(self, internal_path: str) -> bytes:
        item = self.get(internal_path)
        return self.data[item.offset : item.offset + item.size]

    def replace(self, internal_path: str, replacement: bytes) -> bytes:
        item = self.get(internal_path)
        if len(replacement) != item.size:
            raise DarcError(
                "The replacement resource must keep the original packed size "
                f"({item.size} bytes, received {len(replacement)})."
            )
        output = bytearray(self.data)
        output[item.offset : item.offset + item.size] = replacement
        return bytes(output)

    def write_replaced(
        self, internal_path: str, replacement: bytes, output_path: str | Path
    ) -> Path:
        destination = Path(output_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.replace(internal_path, replacement))
        return destination
