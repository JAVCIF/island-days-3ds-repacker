from __future__ import annotations

from ..i18n import t

from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import Callable

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .scripts import COMMON_NORMALIZATION, SPANISH_TO_GAME


class CodeTextError(ValueError):
    pass


@dataclass(frozen=True)
class CodeSection:
    name: str
    file_offset: int
    virtual_address: int
    mapped_size: int
    content_size: int


ENCODING_UTF16 = "UTF-16"
ENCODING_SJIS = "Shift-JIS"


@dataclass(frozen=True)
class CodeString:
    row_id: int
    offset: int
    virtual_address: int | None
    section: str
    original: str
    max_chars: int
    encoding: str = ENCODING_UTF16
    # File offsets of the 32-bit words that point to this string. A string can
    # be moved to free space only when every reference is such a pointer.
    pointers: tuple[int, ...] = ()
    movable: bool = False
    # File offsets of ARM ``ADD/SUB Rd, PC, #imm`` instructions that compute
    # the address of this string (text embedded in the code section). They
    # are re-encoded when the string moves.
    adr_refs: tuple[int, ...] = ()

    @property
    def slot_bytes(self) -> int:
        return len(encode_code_string(self.original, self.encoding))


def encode_code_string(text: str, encoding: str) -> bytes:
    if encoding == ENCODING_SJIS:
        return text.encode("cp932") + b"\x00"
    return (text + "\x00").encode("utf-16le")


@dataclass
class CodeImportIssue:
    severity: str
    offset: int | None
    message: str


@dataclass
class CodeImportReport:
    translated_rows: int = 0
    moved_rows: int = 0
    free_space_used: int = 0
    free_space_total: int = 0
    backup_path: Path | None = None
    output_path: Path | None = None
    source_sha256: str = ""
    output_sha256: str = ""
    engine_patches: int = 0
    issues: list[CodeImportIssue] = field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return any(issue.severity.lower() == "error" for issue in self.issues)


LogCallback = Callable[[str], None]

CODE_FILE_NAMES = ("code.bin", ".code.bin", ".code")
META_SHEET = "_CodeMeta"
DATA_SHEET = "Code Text"
REQUIRED_HEADERS = {"ID", "Offset", "Original", "Translation", "Max chars"}


# ExHeader CodeSetInfo offsets. Code.bin is the decompressed concatenation of
# page-aligned text, rodata and initialized data segments.
def parse_code_sections(exheader_path: Path | None, code_size: int) -> list[CodeSection]:
    if exheader_path is None or not exheader_path.is_file():
        return [CodeSection("code", 0, 0, code_size, code_size)]
    data = exheader_path.read_bytes()
    if len(data) < 0x40:
        return [CodeSection("code", 0, 0, code_size, code_size)]

    import struct

    definitions = (
        ("text", 0x10),
        ("rodata", 0x20),
        ("data", 0x30),
    )
    result: list[CodeSection] = []
    file_offset = 0
    for name, offset in definitions:
        virtual_address, page_count, content_size = struct.unpack_from("<III", data, offset)
        mapped_size = page_count * 0x1000
        if mapped_size <= 0:
            continue
        available = max(0, min(mapped_size, code_size - file_offset))
        if available <= 0:
            break
        result.append(
            CodeSection(
                name=name,
                file_offset=file_offset,
                virtual_address=virtual_address,
                mapped_size=available,
                content_size=min(content_size, available),
            )
        )
        file_offset += mapped_size
    return result or [CodeSection("code", 0, 0, code_size, code_size)]


def find_code_file(exefs_dir: Path) -> Path:
    for name in CODE_FILE_NAMES:
        candidate = exefs_dir / name
        if candidate.is_file():
            return candidate
    # ctrtool versions occasionally use names that merely contain '.code'.
    candidates = sorted(
        (path for path in exefs_dir.iterdir() if path.is_file() and "code" in path.name.lower()),
        key=lambda path: (path.name.lower() != "code.bin", -path.stat().st_size),
    ) if exefs_dir.is_dir() else []
    if candidates:
        return candidates[0]
    raise CodeTextError(
        t("A decompressed code.bin was not found in {0}. Extract the project again with ctrtool --decompresscode.", exefs_dir)
    )


def _is_japanese(character: str) -> bool:
    value = ord(character)
    return (
        0x3040 <= value <= 0x30FF  # Hiragana / Katakana
        or 0x3400 <= value <= 0x4DBF
        or 0x4E00 <= value <= 0x9FFF  # CJK
        or 0xF900 <= value <= 0xFAFF
        or 0xFF66 <= value <= 0xFF9F  # half-width kana
    )


def _is_reasonable_text_character(character: str) -> bool:
    value = ord(character)
    if character in "\t\r\n":
        return False
    if value < 0x20 or 0xD800 <= value <= 0xDFFF or value in (0xFFFE, 0xFFFF):
        return False
    return True


def _read_utf16_string(blob: bytes, offset: int, limit: int) -> tuple[str, int] | None:
    characters: list[str] = []
    cursor = offset
    while cursor + 2 <= limit:
        value = int.from_bytes(blob[cursor : cursor + 2], "little")
        if value == 0:
            if len(characters) >= 2 and any(_is_japanese(character) for character in characters):
                return "".join(characters), cursor + 2
            return None
        character = chr(value)
        if not _is_reasonable_text_character(character):
            return None
        characters.append(character)
        if len(characters) > 1024:
            return None
        cursor += 2
    return None


def scan_code_strings(code_path: Path, exheader_path: Path | None = None) -> list[CodeString]:
    blob = code_path.read_bytes()
    sections = parse_code_sections(exheader_path, len(blob))
    raw_candidates: list[tuple[int, int | None, str, str]] = []

    # Island Days stores the executable UI/gallery text in UTF-16LE pools in
    # rodata. ARM instructions and binary tables can look like short UTF-16
    # strings by accident, so candidates must be CP932-compatible, contain at
    # least two Japanese characters and belong to a dense string pool.
    for section in sections:
        if section.name != "rodata":
            continue
        section_start = section.file_offset
        section_end = min(len(blob), section.file_offset + section.content_size)
        cursor = section_start + (section_start & 1)
        while cursor + 4 <= section_end:
            previous = blob[cursor - 2 : cursor] if cursor >= section_start + 2 else b"\x00\x00"
            if previous != b"\x00\x00" and cursor > section_start:
                cursor += 2
                continue
            parsed = _read_utf16_string(blob, cursor, section_end)
            if parsed is None:
                cursor += 2
                continue
            value, end_offset = parsed
            cursor = end_offset
            if sum(1 for character in value if _is_japanese(character)) < 2:
                continue
            if any(marker in value for marker in ("rom:", "/", "\\", ".arc", ".txt")):
                continue
            try:
                value.encode("cp932")
            except UnicodeEncodeError:
                continue
            virtual = section.virtual_address + (end_offset - 2 - len(value.encode("utf-16le")) - section.file_offset)
            offset = end_offset - 2 - len(value.encode("utf-16le"))
            raw_candidates.append((offset, virtual, section.name, value))

    clusters: list[list[tuple[int, int | None, str, str]]] = []
    current: list[tuple[int, int | None, str, str]] = []
    for candidate in sorted(raw_candidates, key=lambda item: item[0]):
        if current and candidate[0] - current[-1][0] > 0x100:
            clusters.append(current)
            current = []
        current.append(candidate)
    if current:
        clusters.append(current)

    accepted = [candidate for cluster in clusters if len(cluster) >= 3 for candidate in cluster]

    pointer_index = _pointer_index(blob, sections)
    adr_index = _adr_index(blob, sections)
    strings: list[CodeString] = []
    for offset, virtual, section_name, value in accepted:
        strings.append(
            _with_pointers(
                CodeString(len(strings) + 1, offset, virtual, section_name, value, len(value)),
                pointer_index, adr_index,
            )
        )

    # New in v2 (IDs continue after the original pool so older workbooks keep
    # their IDs): UTF-16 text embedded in the code section (save/load menus…)
    # and Shift-JIS strings with pointers in rodata (ending titles).
    taken = {(item.offset, item.offset + item.slot_bytes) for item in strings}
    extra: list[CodeString] = []
    for section in sections:
        if section.name == "text":
            for offset, value in _scan_inline_utf16(blob, section):
                virtual = section.virtual_address + offset - section.file_offset
                extra.append(
                    _with_pointers(
                        CodeString(0, offset, virtual, "text", value, len(value), ENCODING_UTF16),
                        pointer_index, adr_index,
                    )
                )
        elif section.name == "rodata":
            for offset, value in _scan_sjis(blob, section):
                if any(start <= offset < end for start, end in taken):
                    continue
                virtual = section.virtual_address + offset - section.file_offset
                candidate = _with_pointers(
                    CodeString(0, offset, virtual, "rodata", value, _sjis_max_chars(value), ENCODING_SJIS),
                    pointer_index, adr_index,
                )
                if candidate.pointers:
                    extra.append(candidate)
    # Multi-line UTF-16 strings in rodata (save/initialise notices, credits).
    known = {item.offset for item in strings} | {item.offset for item in extra}
    for section in sections:
        if section.name != "rodata":
            continue
        for offset, value in _scan_multiline_utf16(blob, section):
            if offset in known or any(start <= offset < end for start, end in taken):
                continue
            virtual = section.virtual_address + offset - section.file_offset
            extra.append(
                _with_pointers(
                    CodeString(0, offset, virtual, "rodata", value, len(value), ENCODING_UTF16), pointer_index, adr_index
                )
            )
    for item in sorted(extra, key=lambda entry: entry.offset):
        strings.append(_replace_id(item, len(strings) + 1))

    # Very short names (weapons: 刀, 弓, 石…) inside the UTF-16 pool. They are
    # appended last so the IDs above stay stable. Only all-Japanese strings
    # with a pointer, inside the pool span, are accepted.
    pool = [item for item in strings if item.section == "rodata" and item.encoding == ENCODING_UTF16]
    if pool:
        span_start = min(item.offset for item in pool) - 0x100
        span_end = max(item.offset + item.slot_bytes for item in pool) + 0x100
        known_offsets = {item.offset for item in strings}
        short: list[CodeString] = []
        for section in sections:
            if section.name != "rodata":
                continue
            for offset, value in _scan_short_utf16(blob, section, span_start, span_end):
                if offset in known_offsets:
                    continue
                virtual = section.virtual_address + offset - section.file_offset
                candidate = _with_pointers(
                    CodeString(0, offset, virtual, "rodata", value, len(value), ENCODING_UTF16), pointer_index, adr_index
                )
                if candidate.pointers:
                    short.append(candidate)
        for item in sorted(short, key=lambda entry: entry.offset):
            strings.append(_replace_id(item, len(strings) + 1))

    # Very short text embedded in the code section and reached through an
    # ``ADD Rd, PC, #imm`` (the 誠 name box of the daily menu). Appended last so
    # every previous ID stays stable.
    known_offsets = {item.offset for item in strings}
    embedded: list[CodeString] = []
    for virtual in sorted(adr_index):
        section = next(
            (entry for entry in sections if entry.name == "text"
             and entry.virtual_address <= virtual < entry.virtual_address + entry.content_size),
            None,
        )
        if section is None:
            continue
        offset = section.file_offset + virtual - section.virtual_address
        if offset % 2 or offset in known_offsets:
            continue
        value = _read_embedded_name(blob, offset, section.file_offset + section.content_size)
        if value is None:
            continue
        embedded.append(
            _with_pointers(
                CodeString(0, offset, virtual, "text", value, len(value), ENCODING_UTF16),
                pointer_index, adr_index,
            )
        )
    for item in embedded:
        strings.append(_replace_id(item, len(strings) + 1))
    return strings


def _read_embedded_name(blob: bytes, offset: int, limit: int) -> str | None:
    """A 1-6 character all-Japanese UTF-16 string ending in a terminator.

    ASCII byte pairs ("%d", "Bo"…) decode as CJK by accident; real kanji/kana
    used here never have both bytes below 0x80, so those are rejected.
    """

    end = offset
    while end + 2 <= limit and blob[end : end + 2] != b"\x00\x00" and end - offset < 14:
        end += 2
    if end == offset or blob[end : end + 2] != b"\x00\x00":
        return None
    raw = blob[offset:end]
    if any(raw[index] < 0x80 and raw[index + 1] < 0x80 for index in range(0, len(raw), 2)):
        return None
    value = raw.decode("utf-16le", "replace")
    if not all(_is_japanese(character) for character in value):
        return None
    try:
        value.encode("cp932")
    except UnicodeEncodeError:
        return None
    return value


def _scan_short_utf16(blob: bytes, section: CodeSection, span_start: int, span_end: int) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    start_limit = max(section.file_offset, span_start)
    end_limit = min(section.file_offset + section.content_size, span_end)
    cursor = start_limit + (start_limit & 1)
    while cursor + 4 <= end_limit:
        if blob[cursor - 2 : cursor] != b"\x00\x00":
            cursor += 2
            continue
        end = cursor
        while end + 2 <= end_limit and blob[end : end + 2] != b"\x00\x00":
            end += 2
        value = blob[cursor:end].decode("utf-16le", "replace")
        if 1 <= len(value) <= 3 and all(_is_japanese(character) for character in value):
            try:
                value.encode("cp932")
                found.append((cursor, value))
            except UnicodeEncodeError:
                pass
        cursor = end + 2 if end > cursor else cursor + 2
    return found


def _scan_multiline_utf16(blob: bytes, section: CodeSection) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    start_limit = section.file_offset
    end_limit = section.file_offset + section.content_size
    cursor = start_limit + (start_limit & 1)
    while cursor + 4 <= end_limit:
        if cursor > start_limit and blob[cursor - 2 : cursor] != b"\x00\x00":
            cursor += 2
            continue
        end = cursor
        while end + 2 <= end_limit and blob[end : end + 2] != b"\x00\x00":
            end += 2
        raw = blob[cursor:end]
        if raw and b"\n\x00" in raw:
            value = raw.decode("utf-16le", "replace")
            body = value.replace("\n", "").replace("\t", "")
            japanese = sum(1 for character in body if _is_japanese(character))
            try:
                body.encode("cp932")
                valid = all(character == "\u3000" or character.isprintable() for character in body)
            except UnicodeEncodeError:
                valid = False
            if valid and japanese >= 4 and japanese >= len(body) * 0.3:
                found.append((cursor, value))
        cursor = end + 2
    return found


_KANA = range(0x3040, 0x3100)


def _inline_text_character(value: int) -> bool:
    return (
        0x3040 <= value <= 0x30FF
        or 0x4E00 <= value <= 0x9FFF
        or 0x3000 <= value <= 0x303F
        or 0xFF01 <= value <= 0xFF5E
        or value == 0x2026
    )


def _scan_inline_utf16(blob: bytes, section: CodeSection) -> list[tuple[int, str]]:
    """UTF-16 Japanese text stored between functions in the code section.

    Code and ASCII data often decode as CJK by accident, so a run must be made
    of kana/kanji/Japanese punctuation only, contain at least two kana and end
    with a UTF-16 terminator.
    """

    found: list[tuple[int, str]] = []
    end_limit = section.file_offset + section.content_size
    cursor = section.file_offset
    while cursor + 4 <= end_limit:
        start = cursor
        while cursor + 2 <= end_limit:
            value = int.from_bytes(blob[cursor : cursor + 2], "little")
            if _inline_text_character(value) or (value == 0x0A and cursor > start):
                cursor += 2
            else:
                break
        if cursor > start:
            value = blob[start:cursor].decode("utf-16le")
            if blob[cursor : cursor + 2] == b"\x00\x00" and sum(1 for c in value if ord(c) in _KANA) >= 2:
                found.append((start, value))
        cursor += 2
    return found


def _scan_sjis(blob: bytes, section: CodeSection) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    start_limit = section.file_offset
    end_limit = section.file_offset + section.content_size
    cursor = start_limit
    while cursor < end_limit:
        terminator = blob.find(b"\x00", cursor, end_limit)
        if terminator < 0:
            break
        raw = blob[cursor:terminator]
        if len(raw) >= 4 and (cursor == start_limit or blob[cursor - 1] == 0):
            try:
                value = raw.decode("cp932")
            except UnicodeDecodeError:
                value = ""
            japanese = sum(1 for character in value if _is_japanese(character))
            if value and japanese >= 2 and japanese >= len(value) * 0.7 and value.isprintable():
                found.append((cursor, value))
        cursor = terminator + 1
    return found


def _sjis_max_chars(value: str) -> int:
    # Translations are converted to full-width glyphs (two bytes each).
    return (len(value.encode("cp932"))) // 2


def _literal_pool_words(blob: bytes, section: CodeSection) -> set[int]:
    """File offsets of literal-pool words actually loaded by an LDR in code.

    Only these words are treated as pointers inside the code section, so an
    instruction that merely looks like an address is never rewritten.
    """

    import struct

    start = section.file_offset
    end = section.file_offset + section.content_size
    words: set[int] = set()
    # ARM: LDR Rd, [PC, #±imm12]
    for offset in range(start, end - 3, 4):
        instruction = struct.unpack_from("<I", blob, offset)[0]
        if (instruction & 0x0F7F0000) == 0x051F0000 and (instruction >> 28) != 0xF:
            immediate = instruction & 0xFFF
            target = offset + 8 + (immediate if instruction & (1 << 23) else -immediate)
            if start <= target <= end - 4 and target % 4 == 0:
                words.add(target)
    # Thumb: LDR Rd, [PC, #imm8*4]
    for offset in range(start, end - 1, 2):
        halfword = struct.unpack_from("<H", blob, offset)[0]
        if (halfword & 0xF800) == 0x4800:
            target = ((offset + 4) & ~3) + (halfword & 0xFF) * 4
            if start <= target <= end - 4:
                words.add(target)
    return words


def _pointer_index(blob: bytes, sections: list[CodeSection]) -> dict[int, list[int]]:
    import struct

    index: dict[int, list[int]] = {}
    for section in sections:
        if section.name in ("rodata", "data"):
            start = section.file_offset + (-section.file_offset % 4)
            end = section.file_offset + section.content_size - 3
            offsets = range(start, end, 4)
        elif section.name == "text":
            offsets = sorted(_literal_pool_words(blob, section))
        else:
            continue
        for offset in offsets:
            index.setdefault(struct.unpack_from("<I", blob, offset)[0], []).append(offset)
    return index


def _ror(value: int, amount: int) -> int:
    amount %= 32
    return ((value >> amount) | (value << (32 - amount))) & 0xFFFFFFFF


def _decode_adr(instruction: int, address: int) -> int | None:
    """Target of an ARM ``ADD/SUB Rd, PC, #imm`` located at *address*."""

    if (instruction >> 28) == 0xF or (instruction & 0x0FEF0000) not in (0x028F0000, 0x024F0000):
        return None
    immediate = _ror(instruction & 0xFF, 2 * ((instruction >> 8) & 0xF))
    pc = address + 8
    return (pc + immediate if instruction & 0x00800000 else pc - immediate) & 0xFFFFFFFF


def _encode_arm_immediate(value: int) -> int | None:
    for rotation in range(16):
        byte = _ror(value, 32 - 2 * rotation) if rotation else value
        if byte <= 0xFF and _ror(byte, 2 * rotation) == value:
            return (rotation << 8) | byte
    return None


def _encode_adr(instruction: int, address: int, target: int) -> int | None:
    """Re-encode an ADD/SUB-PC instruction so it yields *target* (None if impossible)."""

    delta = target - (address + 8)
    opcode, magnitude = (0b0100, delta) if delta >= 0 else (0b0010, -delta)
    field = _encode_arm_immediate(magnitude)
    if field is None:
        return None
    return (instruction & 0xF010F000) | 0x020F0000 | (opcode << 21) | field


def _adr_index(blob: bytes, sections: list[CodeSection]) -> dict[int, list[int]]:
    """Virtual address -> file offsets of the ADD/SUB-PC instructions computing it."""

    import struct

    index: dict[int, list[int]] = {}
    for section in sections:
        if section.name != "text":
            continue
        start = section.file_offset + (-section.file_offset % 4)
        end = section.file_offset + section.content_size - 3
        for offset in range(start, end, 4):
            instruction = struct.unpack_from("<I", blob, offset)[0]
            target = _decode_adr(instruction, section.virtual_address + offset - section.file_offset)
            if target is not None:
                index.setdefault(target, []).append(offset)
    return index


def _with_pointers(
    item: CodeString,
    pointer_index: dict[int, list[int]],
    adr_index: dict[int, list[int]] | None = None,
) -> CodeString:
    if item.virtual_address is None:
        return item
    adr_index = adr_index or {}
    pointers = tuple(pointer_index.get(item.virtual_address, ()))
    adr_refs = tuple(adr_index.get(item.virtual_address, ()))
    step = 1 if item.encoding == ENCODING_SJIS else 2
    interior = any(
        pointer_index.get(item.virtual_address + delta) or adr_index.get(item.virtual_address + delta)
        for delta in range(step, item.slot_bytes, step)
    )
    return replace(
        item, pointers=pointers, adr_refs=adr_refs, movable=bool(pointers or adr_refs) and not interior
    )


def _replace_id(item: CodeString, row_id: int) -> CodeString:
    return replace(item, row_id=row_id)


def free_space_ranges(blob: bytes, sections: list[CodeSection]) -> list[tuple[int, int]]:
    """Zero-filled page padding after the rodata contents (loaded, unused)."""

    ranges: list[tuple[int, int]] = []
    for section in sections:
        if section.name != "rodata":
            continue
        start = section.file_offset + section.content_size
        end = section.file_offset + section.mapped_size
        segment = blob[start:end]
        last_used = max((index for index, value in enumerate(segment) if value), default=-1)
        start += last_used + 1
        start += -start % 4
        if end - start >= 16:
            ranges.append((start, end))
    return ranges


def _fullwidth_ascii(character: str) -> str:
    if character == " ":
        return "\u3000"
    value = ord(character)
    if 0x21 <= value <= 0x7E:
        return chr(value + 0xFEE0)
    return character


def to_code_game_text(text: str) -> str:
    """Convert natural Spanish to the glyph mapping used by patched common.arc.

    Line breaks (``<br>``, ``[br]`` or a real newline) become U+000A, which the
    game already uses in its own executable texts. The scenario-script bare
    ``br`` token is not accepted here.
    """

    output: list[str] = []
    normalized_text = normalize_code_breaks(text)
    for character in normalized_text:
        if character == "\n":
            output.append("\n")
        elif character in SPANISH_TO_GAME:
            output.append(SPANISH_TO_GAME[character])
        elif character in COMMON_NORMALIZATION:
            normalized = COMMON_NORMALIZATION[character]
            output.extend(_fullwidth_ascii(item) if ord(item) < 128 else item for item in normalized)
        elif ord(character) < 128:
            output.append(_fullwidth_ascii(character))
        else:
            output.append(character)
    converted = "".join(output)
    try:
        converted.encode("utf-16le")
    except UnicodeEncodeError as exc:
        raise CodeTextError(t("Unsupported character in executable translation: {0}", exc)) from exc
    # The game font only covers CP932 glyphs (plus the Spanish slots mapped
    # above); anything else would render as an empty box.
    try:
        converted.encode("cp932")
    except UnicodeEncodeError as exc:
        raise CodeTextError(
            t("Unsupported character {0!r}: the game font has no glyph for it. Replace it with a CP932-compatible symbol.", exc.object[exc.start:exc.end])
        ) from exc
    return converted


_BREAK_TOKENS = ("<br>", "[br]")


def normalize_code_breaks(text: str) -> str:
    value = str(text).replace("\r\n", "\n").replace("\r", "\n")
    lowered = value.lower()
    for token in _BREAK_TOKENS:
        position = lowered.find(token)
        while position >= 0:
            value = value[:position] + "\n" + value[position + len(token) :]
            lowered = value.lower()
            position = lowered.find(token)
    return value


def wrap_code_text(converted: str, width: int = 29, max_lines: int = 2) -> str:
    """Wrap converted game text at *width* characters without splitting words.

    Manual breaks are kept; a line longer than *width* is broken at the last
    (full-width) space that fits. A single word longer than *width* is split.
    Raises CodeTextError when more than *max_lines* lines are needed.
    """

    if width <= 0:
        return converted
    lines: list[str] = []
    for paragraph in converted.split("\n"):
        remaining = paragraph
        while len(remaining) > width:
            cut = remaining.rfind("\u3000", 0, width + 1)
            if cut <= 0:
                lines.append(remaining[:width])
                remaining = remaining[width:]
            else:
                lines.append(remaining[:cut])
                remaining = remaining[cut + 1 :]
        lines.append(remaining)
    if max_lines and len(lines) > max_lines:
        raise CodeTextError(
            t("needs {0} lines of up to {1} characters; the maximum is {2}. Shorten it or move the break.", len(lines), width, max_lines)
        )
    return "\n".join(lines)


def _section_for_offset(sections: list[CodeSection], offset: int) -> CodeSection | None:
    for section in sections:
        if section.file_offset <= offset < section.file_offset + section.mapped_size:
            return section
    return None


def count_translations(path: Path) -> int:
    """Number of filled Translation cells in a workbook (0 if unreadable)."""

    try:
        return len(_read_previous_translations(Path(path)))
    except Exception:  # noqa: BLE001 - only used for a safety prompt
        return 0


def _read_previous_translations(path: Path | None) -> dict[int, tuple[str, str | None]]:
    if path is None:
        return {}
    workbook = load_workbook(path, data_only=False, read_only=True)
    if DATA_SHEET not in workbook.sheetnames:
        raise CodeTextError(t("Workbook sheet {0!r} was not found in {1}.", DATA_SHEET, Path(path).name))
    rows = workbook[DATA_SHEET].iter_rows(values_only=True)
    headers = [str(value).strip() if value is not None else "" for value in next(rows)]
    if "Offset" not in headers or "Translation" not in headers:
        raise CodeTextError(t("The previous workbook has no Offset/Translation columns."))
    offset_index, translation_index = headers.index("Offset"), headers.index("Translation")
    original_index = headers.index("Original") if "Original" in headers else None
    result: dict[int, tuple[str, str | None]] = {}
    for row in rows:
        value = row[translation_index] if translation_index < len(row) else None
        if value is None or not str(value).strip():
            continue
        try:
            offset = _parse_offset(row[offset_index])
        except (CodeTextError, ValueError, TypeError):
            continue
        result[offset] = (str(value), str(row[original_index] or "") if original_index is not None else None)
    return result


def export_code_text_to_xlsx(
    exefs_dir: Path,
    destination: Path,
    callback: LogCallback | None = None,
    previous_workbook: Path | None = None,
) -> tuple[Path, int]:
    """Export every executable string. With *previous_workbook*, translations
    are carried over by offset (only when the original text still matches)."""

    code_path = find_code_file(exefs_dir)
    exheader_path = exefs_dir.parent / "exheader.bin"
    strings = scan_code_strings(code_path, exheader_path if exheader_path.is_file() else None)
    if not strings:
        raise CodeTextError(t("No Japanese strings were found in code.bin."))
    blob = code_path.read_bytes()
    sections = parse_code_sections(exheader_path if exheader_path.is_file() else None, len(blob))
    free_total = sum(end - start for start, end in free_space_ranges(blob, sections))
    previous = _read_previous_translations(previous_workbook)
    carried = 0

    if callback:
        counts = {
            "pool": sum(1 for item in strings if item.section == "rodata" and item.encoding == ENCODING_UTF16),
            "inline": sum(1 for item in strings if item.section == "text"),
            "sjis": sum(1 for item in strings if item.encoding == ENCODING_SJIS),
        }
        callback(
            t("Scanning {0}: {1:,} strings ({2} UTF-16 pool, {3} embedded in code, {4} Shift-JIS). Free space for longer texts: {5:,} bytes.", code_path.name, len(strings), counts['pool'], counts['inline'], counts['sjis'], free_total)
        )

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = DATA_SHEET
    headers = [
        "ID",
        "Offset",
        "Virtual address",
        "Section",
        "Original",
        "Translation",
        "Max chars",
        "Original chars",
        "Translation chars",
        "Status",
        "Notes",
        "Encoding",
        "Can move",
    ]
    worksheet.append(headers)
    for row_number, item in enumerate(strings, 2):
        translation = ""
        if item.offset in previous:
            text, previous_original = previous[item.offset]
            if previous_original is None or previous_original == item.original:
                translation = text
                carried += 1
        if item.movable:
            note = "Fits in place up to Max chars; longer text is moved to free space automatically."
        elif item.section == "text":
            note = "Embedded in the code (no pointer): must fit Max chars."
        else:
            note = "Fixed slot (no movable pointer found): must fit Max chars."
        note += " Breaks: <br>, [br] or Alt+Enter; long lines wrap at the configured width."
        worksheet.append(
            [
                item.row_id,
                f"0x{item.offset:08X}",
                f"0x{item.virtual_address:08X}" if item.virtual_address is not None else "",
                item.section,
                item.original,
                translation,
                item.max_chars,
                len(item.original),
                f"=LEN(F{row_number})",
                f'=IF(F{row_number}="","",IF(I{row_number}<=G{row_number},"OK",'
                f'IF(M{row_number}="Yes","MOVED","TOO LONG")))',
                note,
                item.encoding,
                "Yes" if item.movable else "No",
            ]
        )

    header_fill = PatternFill("solid", fgColor="1F4E78")
    editable_fill = PatternFill("solid", fgColor="FFF2CC")
    warning_fill = PatternFill("solid", fgColor="FCE4D6")
    for cell in worksheet[1]:
        cell.fill = header_fill
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for row in range(2, worksheet.max_row + 1):
        worksheet.cell(row, 6).fill = editable_fill
        worksheet.cell(row, 6).alignment = Alignment(wrap_text=True, vertical="top")
        worksheet.cell(row, 5).alignment = Alignment(wrap_text=True, vertical="top")
        worksheet.cell(row, 10).alignment = Alignment(horizontal="center", vertical="top")
        worksheet.cell(row, 11).fill = warning_fill
        worksheet.cell(row, 11).alignment = Alignment(wrap_text=True, vertical="top")
    widths = {1: 8, 2: 14, 3: 18, 4: 10, 5: 48, 6: 48, 7: 11, 8: 14, 9: 17, 10: 12, 11: 48, 12: 11, 13: 10}
    for column, width in widths.items():
        worksheet.column_dimensions[get_column_letter(column)].width = width
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    worksheet.sheet_view.showGridLines = False

    metadata = workbook.create_sheet(META_SHEET)
    metadata.sheet_state = "hidden"
    metadata.append(["Key", "Value"])
    metadata.append(["Format", "IslandDaysCodeText-v2"])
    metadata.append(["Source file", code_path.name])
    metadata.append(["Source size", len(blob)])
    metadata.append(["Source SHA-256", sha256(blob).hexdigest()])
    metadata.append(["String count", len(strings)])
    metadata.append(["Free space bytes", free_total])

    destination = Path(destination)
    if destination.suffix.lower() != ".xlsx":
        destination = destination.with_suffix(".xlsx")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    workbook.save(temporary)
    temporary.replace(destination)
    if callback and previous_workbook is not None:
        callback(t("Carried over {0:,} translations from {1}.", carried, Path(previous_workbook).name))
    return destination, len(strings)


def _parse_offset(value) -> int:
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    if not text:
        raise CodeTextError(t("Missing executable string offset."))
    return int(text, 16) if text.lower().startswith("0x") else int(text)


def _read_metadata(workbook) -> dict[str, str]:
    if META_SHEET not in workbook.sheetnames:
        return {}
    sheet = workbook[META_SHEET]
    return {
        str(sheet.cell(row, 1).value or ""): str(sheet.cell(row, 2).value or "")
        for row in range(1, sheet.max_row + 1)
    }


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def _allocate(items: list[tuple[int, int]], chunks: list[list[int]]) -> tuple[dict[int, int] | None, int | None]:
    """Best-fit decreasing: place the largest items first in the tightest chunk.

    *items* are (size, alignment); *chunks* are mutable [start, end) ranges.
    Returns ({item index: offset}, None) or (None, index that did not fit).
    """

    placed: dict[int, int] = {}
    for index in sorted(range(len(items)), key=lambda position: -items[position][0]):
        size, align = items[index]
        best: tuple[int, list[int], int] | None = None
        for chunk in chunks:
            start = chunk[0] + (-chunk[0] % align)
            if start + size <= chunk[1]:
                waste = chunk[1] - (start + size)
                if best is None or waste < best[0]:
                    best = (waste, chunk, start)
        if best is None:
            return None, index
        _waste, chunk, start = best
        chunk[0] = start + size
        placed[index] = start
    return placed, None


def _adr_candidates(pc: int, low: int, high: int) -> list[int]:
    """Addresses in [low, high] reachable as pc ± (byte << shift), sorted."""

    found: set[int] = set()
    if high < low:
        return []
    for shift in range(0, 32, 2):
        unit = 1 << shift
        # pc + distance
        first = max(0, -(-(low - pc) // unit))
        for byte in range(first, min(first + 2, 256)):
            target = pc + byte * unit
            if low <= target <= high:
                found.add(target)
        # pc - distance (smallest target = largest byte not below low)
        last = min(255, (pc - low) // unit) if pc >= low else -1
        for byte in range(last, max(last - 2, -1), -1):
            target = pc - byte * unit
            if low <= target <= high:
                found.add(target)
    return sorted(found)


def _place_with_adr(
    requests: list[tuple[int, int, list[tuple[int, int, int]]]],
    chunks: list[list[int]],
    sections: list[CodeSection],
) -> tuple[dict[int, int] | None, int | None]:
    """Place strings reached through ADD/SUB-PC instructions.

    *requests* are (size, alignment, [(instruction, instruction VA, unused)]).
    The target must be reachable by every instruction with an ARM rotated
    immediate, so candidates are generated from the encodable distances.
    Chunks are split around each placement. Returns ({index: offset}, None)
    or (None, failed index).
    """

    placed: dict[int, int] = {}
    for index, (size, align, instructions) in enumerate(requests):
        best: tuple[int, int, int] | None = None  # (waste before, chunk index, offset)
        first_instruction, first_address, _unused = instructions[0]
        pc = first_address + 8
        for chunk_index, (chunk_start, chunk_end) in enumerate(chunks):
            section = _section_for_offset(sections, chunk_start)
            if section is None:
                continue
            low = section.virtual_address + chunk_start - section.file_offset
            high = section.virtual_address + chunk_end - size - section.file_offset
            for target_va in _adr_candidates(pc, low, high):
                offset = section.file_offset + target_va - section.virtual_address
                if offset % align:
                    continue
                if any(
                    _encode_adr(instruction, address, target_va) is None
                    for instruction, address, _u in instructions
                ):
                    continue
                waste = offset - chunk_start
                if best is None or waste < best[0]:
                    best = (waste, chunk_index, offset)
                break
        if best is None:
            return None, index
        _waste, chunk_index, offset = best
        chunk_start, chunk_end = chunks[chunk_index]
        pieces = [[chunk_start, offset], [offset + size, chunk_end]]
        chunks[chunk_index : chunk_index + 1] = [piece for piece in pieces if piece[1] - piece[0] > 0]
        placed[index] = offset
    return placed, None


def _allocate_all(
    relocations: list,
    chunks: list[list[int]],
    sections: list[CodeSection],
    source: bytes,
) -> dict[int, int] | None:
    """ADD-PC strings first (they are the most constrained), then the rest."""

    import struct

    adr_positions = [index for index, entry in enumerate(relocations) if entry[0].adr_refs]
    requests = []
    for index in adr_positions:
        item, encoded = relocations[index][0], relocations[index][1]
        instructions = []
        for reference in item.adr_refs:
            section = _section_for_offset(sections, reference)
            instructions.append(
                (struct.unpack_from("<I", source, reference)[0],
                 section.virtual_address + reference - section.file_offset, 0)
            )
        requests.append((len(encoded), 2 if item.encoding == ENCODING_UTF16 else 1, instructions))
    adr_targets, failed = _place_with_adr(requests, chunks, sections)
    if adr_targets is None:
        return None
    others = [index for index in range(len(relocations)) if index not in set(adr_positions)]
    items = [
        (len(relocations[index][1]), 1 if relocations[index][0].encoding == ENCODING_SJIS else 2)
        for index in others
    ]
    targets, _failed = _allocate(items, chunks)
    if targets is None:
        return None
    result = {adr_positions[position]: offset for position, offset in adr_targets.items()}
    result.update({others[position]: offset for position, offset in targets.items()})
    return result


def _truncate_encoded(converted: str, encoding: str, slot: int) -> bytes:
    """Longest prefix of *converted* that fits *slot* bytes, padded with zeros."""

    text = converted
    while text and len(encode_code_string(text, encoding)) > slot:
        text = text[:-1]
    encoded = encode_code_string(text, encoding)
    return encoded + bytes(slot - len(encoded))


def import_code_text_xlsx(
    exefs_dir: Path,
    workbook_path: Path,
    mod_exefs_dir: Path,
    callback: LogCallback | None = None,
    wrap_width: int = 29,
    max_lines: int = 2,
) -> CodeImportReport:
    source_path = find_code_file(exefs_dir)
    source = source_path.read_bytes()
    source_hash = sha256(source).hexdigest()
    report = CodeImportReport(source_sha256=source_hash)

    workbook = load_workbook(workbook_path, data_only=False)
    if DATA_SHEET not in workbook.sheetnames:
        raise CodeTextError(t("Workbook sheet {0!r} was not found.", DATA_SHEET))
    metadata = _read_metadata(workbook)
    expected_hash = metadata.get("Source SHA-256", "").strip().lower()
    if expected_hash and expected_hash != source_hash.lower():
        raise CodeTextError(
            t("This workbook was exported from a different code.bin. Export a fresh workbook "
            "from the currently loaded project before importing.")
        )

    worksheet = workbook[DATA_SHEET]
    header_map = {
        str(cell.value).strip(): index
        for index, cell in enumerate(worksheet[1], 1)
        if cell.value is not None
    }
    missing = REQUIRED_HEADERS - set(header_map)
    if missing:
        raise CodeTextError(t("Workbook is missing columns: ") + ", ".join(sorted(missing)))

    exheader_path = Path(exefs_dir).parent / "exheader.bin"
    sections = parse_code_sections(exheader_path if exheader_path.is_file() else None, len(source))
    scanned = {
        item.offset: item
        for item in scan_code_strings(source_path, exheader_path if exheader_path.is_file() else None)
    }
    free_ranges = free_space_ranges(source, sections)
    report.free_space_total = sum(end - start for start, end in free_ranges)

    in_place: list[tuple[int, bytes]] = []
    slack: list[tuple[int, int]] = []
    relocations: list[tuple[CodeString, bytes, bytes, int]] = []
    for row in range(2, worksheet.max_row + 1):
        translation_value = worksheet.cell(row, header_map["Translation"]).value
        if translation_value is None or not str(translation_value).strip():
            continue
        try:
            offset = _parse_offset(worksheet.cell(row, header_map["Offset"]).value)
        except (ValueError, TypeError, CodeTextError) as exc:
            report.issues.append(CodeImportIssue("Error", None, t("Row {0}: {1}", row, exc)))
            continue
        original = str(worksheet.cell(row, header_map["Original"]).value or "")
        item = scanned.get(offset)
        if item is None:
            # Unknown to the scanner (e.g. a hand-made row): fixed UTF-16 slot.
            encoding = ENCODING_UTF16
            if "Encoding" in header_map:
                encoding = str(worksheet.cell(row, header_map["Encoding"]).value or ENCODING_UTF16)
            item = CodeString(row - 1, offset, None, "", original, len(original), encoding)
        elif item.original != original:
            report.issues.append(
                CodeImportIssue("Error", offset, t("Row {0}: the original string no longer matches code.bin.", row))
            )
            continue
        # The slot comes from the verified original string, never from the
        # editable "Max chars" column.
        max_chars = item.max_chars
        workbook_max = worksheet.cell(row, header_map["Max chars"]).value
        try:
            if workbook_max is not None and int(workbook_max) != max_chars:
                report.issues.append(
                    CodeImportIssue(
                        "Warning",
                        offset,
                        t("Row {0}: 'Max chars' was changed to {1}; the real slot limit of {2} characters is used instead.", row, workbook_max, max_chars),
                    )
                )
        except (TypeError, ValueError):
            pass
        try:
            expected = encode_code_string(original, item.encoding)
        except UnicodeEncodeError:
            report.issues.append(CodeImportIssue("Error", offset, t("Row {0}: invalid original text.", row)))
            continue
        if offset < 0 or offset + len(expected) > len(source):
            report.issues.append(CodeImportIssue("Error", offset, t("Row {0}: offset is outside code.bin.", row)))
            continue
        if source[offset : offset + len(expected)] != expected:
            report.issues.append(
                CodeImportIssue("Error", offset, t("Row {0}: the original string no longer matches code.bin.", row))
            )
            continue
        try:
            converted = to_code_game_text(str(translation_value).strip())
            # Strings that already had more lines in the original may keep them.
            allowed_lines = max(max_lines, original.count("\n") + 1)
            converted = wrap_code_text(converted, wrap_width, allowed_lines)
            encoded = encode_code_string(converted, item.encoding)
        except (CodeTextError, UnicodeEncodeError) as exc:
            report.issues.append(CodeImportIssue("Error", offset, t("Row {0}: {1}", row, exc)))
            continue
        slot = len(expected)
        if len(encoded) <= slot:
            in_place.append((offset, encoded + bytes(slot - len(encoded))))
            slack.append((offset + len(encoded), offset + slot))
            continue
        if not item.movable:
            where = "embedded in the code" if item.section == "text" else "without a movable pointer"
            report.issues.append(
                CodeImportIssue(
                    "Error",
                    offset,
                    t("Row {0}: translation uses {1} characters; maximum is {2} (this string is {3} and cannot be moved). Shorten it before importing.", row, len(converted), max_chars, where),
                )
            )
            continue
        fallback = _truncate_encoded(converted, item.encoding, slot)
        relocations.append((item, encoded, fallback, slot))

    # Allocate moved strings. First only in the page padding, keeping a
    # shortened fallback in each old slot; if that is not enough, also reuse
    # the old slots of moved strings and the unused tail of in-place slots.
    placements: list[tuple[CodeString, int, bytes, bytes | None]] = []
    reused_slots: list[tuple[int, int]] = []
    if relocations:
        padding_only = [list(entry) for entry in free_ranges]
        targets = _allocate_all(relocations, padding_only, sections, source)
        keep_fallback = targets is not None
        if targets is None:
            old_slots = [(item.offset, item.offset + slot) for item, _e, _f, slot in relocations]
            pool = _merge_ranges(list(free_ranges) + old_slots + slack)
            report.free_space_total = sum(end - start for start, end in pool)
            targets = _allocate_all(relocations, [list(entry) for entry in pool], sections, source)
            reused_slots = old_slots
        if targets is None:
            needed = sum(len(encoded) for _item, encoded, _f, _s in relocations)
            report.issues.append(
                CodeImportIssue(
                    "Error",
                    None,
                    t("Not enough free space for the longer texts: {0:,} bytes needed, {1:,} available (free padding + reused slots). Shorten some of the moved translations.", needed, report.free_space_total),
                )
            )
        else:
            for index, (item, encoded, fallback, _slot) in enumerate(relocations):
                placements.append((item, targets[index], encoded, fallback if keep_fallback else None))

    if report.has_errors:
        return report
    if not in_place and not placements:
        report.issues.append(
            CodeImportIssue(
                "Error",
                None,
                t("The workbook has no translations, so nothing was written and the current mod "
                "code.bin was kept. Check that you selected the translated workbook."),
            )
        )
        return report

    import struct

    output = bytearray(source)
    for number, (offset, replacement) in enumerate(in_place, 1):
        output[offset : offset + len(replacement)] = replacement
        if callback and (number == 1 or number % 100 == 0 or number == len(in_place)):
            callback(t("Patching executable text {0:,}/{1:,} at 0x{2:08X}", number, len(in_place), offset))
    for start, end in reused_slots:
        output[start:end] = bytes(end - start)
    for item, target, encoded, fallback in placements:
        if fallback is not None:
            # Only when the padding was enough: the original slot keeps a
            # shortened copy in case something reads it through a reference
            # that is not a plain pointer.
            output[item.offset : item.offset + len(fallback)] = fallback
    for item, target, encoded, fallback in placements:
        section = _section_for_offset(sections, target)
        new_virtual = section.virtual_address + target - section.file_offset
        output[target : target + len(encoded)] = encoded
        for pointer in item.pointers:
            current = struct.unpack_from("<I", output, pointer)[0]
            if current != item.virtual_address:
                raise CodeTextError(t("Pointer at 0x{0:08X} changed unexpectedly; nothing was written.", pointer))
            struct.pack_into("<I", output, pointer, new_virtual)
        for reference in item.adr_refs:
            instruction = struct.unpack_from("<I", output, reference)[0]
            reference_section = _section_for_offset(sections, reference)
            address = reference_section.virtual_address + reference - reference_section.file_offset
            if _decode_adr(instruction, address) != item.virtual_address:
                raise CodeTextError(t("Instruction at 0x{0:08X} changed unexpectedly; nothing was written.", reference))
            rewritten = _encode_adr(instruction, address, new_virtual)
            if rewritten is None or _decode_adr(rewritten, address) != new_virtual:
                raise CodeTextError(t("Cannot redirect the instruction at 0x{0:08X}; nothing was written.", reference))
            struct.pack_into("<I", output, reference, rewritten)
        report.free_space_used += len(encoded)
    report.moved_rows = len(placements)
    if callback and placements:
        callback(
            t("Moved {0:,} longer texts to free space ({1:,}/{2:,} bytes).", len(placements), report.free_space_used, report.free_space_total)
        )
    patches = in_place + [(item.offset, b"") for item, _t, _e, _f in placements]

    from .engine_patches import EnginePatchError, apply_engine_patches

    try:
        changed = apply_engine_patches(output)
    except EnginePatchError as exc:
        # A different build: the text is still written, only the engine fix is skipped.
        changed = 0
        report.issues.append(CodeImportIssue("Warning", None, str(exc)))
    report.engine_patches = changed
    if callback and changed:
        callback(t("Applied {0} engine fixes (backlog with long names).", changed))

    destination = Path(mod_exefs_dir) / "code.bin"
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file() and destination.read_bytes() != bytes(output):
        # Keep the previous mod executable so a wrong import can be undone.
        backup = destination.with_name("code.bin.bak")
        backup.write_bytes(destination.read_bytes())
        report.backup_path = backup
    temporary = destination.with_name(destination.name + ".tmp")
    temporary.write_bytes(output)
    temporary.replace(destination)

    report.translated_rows = len(patches)
    report.output_path = destination
    report.output_sha256 = sha256(output).hexdigest()
    return report
