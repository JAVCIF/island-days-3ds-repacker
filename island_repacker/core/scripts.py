from __future__ import annotations

from ..i18n import t

from dataclasses import dataclass, field
from pathlib import Path
import re

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill


MAX_VISIBLE_PER_PAGE = 64
BREAK_SENTINEL = "\ue000"
PAGE_SENTINEL = "\ue001"

# The patched BCFNT maps these CP932-safe characters to Spanish glyphs.
SPANISH_TO_GAME = {
    "Á": "Α",
    "á": "α",
    "É": "Β",
    "é": "β",
    "Í": "Γ",
    "í": "γ",
    "Ó": "Δ",
    "ó": "δ",
    "Ú": "Ε",
    "ú": "ε",
    "Ü": "Ζ",
    "ü": "ζ",
    "Ñ": "Η",
    "ñ": "η",
    "¿": "θ",
    "¡": "ι",
}
GAME_TO_SPANISH = {value: key for key, value in SPANISH_TO_GAME.items()}

COMMON_NORMALIZATION = {
    "—": "―",  # CP932 horizontal bar
    "–": "－",
    "−": "－",
    "…": "…",
    "“": "“",
    "”": "”",
    "‘": "‘",
    "’": "’",
    "\u00a0": " ",
}

SETTEXT_RE = re.compile(r"^\s*settext\s+(\d+)\s*$", re.IGNORECASE)
SETNAME_RE = re.compile(r"^\s*setname\s+(\d+)\s*$", re.IGNORECASE)
VOICE_RE = re.compile(r"^\s*playvoice\s+([^\s;]+)", re.IGNORECASE)
SELECTION_RE = re.compile(r"^\s*selection\s+(\d+)\s*,\s*(.+)$", re.IGNORECASE)
LABEL_RE = re.compile(r"^\s*\*([A-Za-z0-9_]+)\s*$")
COMMAND_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)

SELECTION_CLEAN_MARKER = "; IDRP_AUTO_SELECTION_CLEAR"
SELECTION_ANIMATION_COMMANDS = {
    "wait",
    "setchr",
    "movchr",
    "delchr",
    "setbg",
    "shake",
    "flash",
}


class ScriptError(ValueError):
    pass


@dataclass
class TextContext:
    line_id: int
    kind: str = "Text"
    speaker_id: int | None = None
    speaker: str = ""
    voice: str = ""


@dataclass
class ImportIssue:
    severity: str
    file: str
    line_id: int | None
    message: str


@dataclass
class ImportReport:
    translated_rows: int = 0
    generated_pages: int = 0
    selection_routes_patched: int = 0
    selection_patch_details: list[str] = field(default_factory=list)
    written_files: list[str] = field(default_factory=list)
    removed_files: list[str] = field(default_factory=list)
    issues: list[ImportIssue] = field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return any(issue.severity.lower() == "error" for issue in self.issues)


def _split_crlf(text: str) -> list[str]:
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _read_cp932_lines(path: Path) -> list[str]:
    try:
        return path.read_bytes().decode("cp932").splitlines()
    except UnicodeDecodeError as exc:
        raise ScriptError(t("Could not decode CP932 text: {0}", path)) from exc


def _write_cp932_lines(path: Path, lines: list[str]) -> None:
    text = "\r\n".join(lines) + "\r\n"
    try:
        encoded = text.encode("cp932")
    except UnicodeEncodeError as exc:
        raise ScriptError(t("Generated text contains a character unavailable in CP932: {0}", exc)) from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(encoded)
    temporary.replace(path)


def _is_latin_letter(character: str) -> bool:
    """Letters that can form a word with an adjacent ``br`` (not CJK/kana)."""

    return bool(character) and character.isalpha() and ord(character) < 0x2E80


def _break_token_length(text: str, index: int) -> int:
    """Return the source length of a manual break marker at *index*.

    Actual newlines, ``<br>`` and ``[br]`` are unambiguous. Plain ``br`` is a
    break only when it is lowercase, is not glued to a preceding Latin letter
    and is not followed by a lowercase letter. This keeps ``hombre``,
    ``HAMBRE``, ``¡BRAVO!``, ``Brasil`` and stutters such as ``hombr...``
    intact, while ``frase.brSiguiente`` and the game's own ``…。br「`` still
    work.
    """

    if index >= len(text):
        return 0
    if text[index] in "\r\n":
        if text.startswith("\r\n", index):
            return 2
        return 1
    lowered = text[index : index + 4].lower()
    if lowered.startswith("<br>") or lowered.startswith("[br]"):
        return 4
    if text.startswith("br", index):
        previous_character = text[index - 1] if index > 0 else ""
        next_character = text[index + 2] if index + 2 < len(text) else ""
        if _is_latin_letter(previous_character):
            return 0
        if next_character and next_character.islower():
            return 0
        return 2
    return 0


def _page_token_length(text: str, index: int) -> int:
    """Return the source length of a forced page marker at *index*."""

    if index >= len(text):
        return 0
    return 4 if text[index : index + 4].lower() == "<np>" else 0


def _contains_manual_break(text: str) -> bool:
    index = 0
    while index < len(text):
        break_length = _break_token_length(text, index)
        if break_length:
            return True
        page_length = _page_token_length(text, index)
        index += page_length or 1
    return False


def _split_forced_pages(text: str) -> tuple[list[str], bool]:
    """Split translator text on ``<np>`` while preserving line-break tags."""

    pages: list[str] = []
    start = 0
    index = 0
    found = False
    while index < len(text):
        page_length = _page_token_length(text, index)
        if not page_length:
            index += 1
            continue
        found = True
        pages.append(text[start:index].strip())
        index += page_length
        start = index
    if found:
        pages.append(text[start:].strip())
    return pages, found


def visible_length(text: str) -> int:
    if text.startswith("「") and text.endswith("」"):
        text = text[1:-1]
    count = 0
    index = 0
    while index < len(text):
        if text[index] == BREAK_SENTINEL:
            index += 1
            continue
        break_length = _break_token_length(text, index)
        if break_length:
            index += break_length
            continue
        page_length = _page_token_length(text, index)
        if page_length:
            index += page_length
            continue
        count += 1
        index += 1
    return count


def _tokenize_breaks(text: str) -> list[tuple[str, bool]]:
    tokens: list[tuple[str, bool]] = []
    index = 0
    while index < len(text):
        break_length = _break_token_length(text, index)
        if break_length:
            tokens.append((BREAK_SENTINEL, False))
            index += break_length
        else:
            tokens.append((text[index], True))
            index += 1
    return tokens


def paginate_plain_text(text: str, max_visible: int = MAX_VISIBLE_PER_PAGE) -> list[str]:
    """Split a translator-entered string while preserving literal ``br`` tokens.

    The hard rule is visible character count. When possible, a page is cut at the
    last whitespace before the limit; otherwise it is cut exactly at the limit.
    """

    text = text.strip()
    if not text:
        return [""]

    tokens = _tokenize_breaks(text)
    pages: list[str] = []
    start = 0
    while start < len(tokens):
        visible = 0
        end = start
        last_space: int | None = None
        while end < len(tokens):
            token, counts = tokens[end]
            if counts and visible >= max_visible:
                break
            if counts:
                visible += 1
                if token in (" ", "\u3000", "\t"):
                    last_space = end
            end += 1

        if end >= len(tokens):
            page_tokens = tokens[start:end]
            start = end
        else:
            cut = end
            # Do not make a very short page just to preserve a distant space.
            if last_space is not None:
                visible_before_space = sum(1 for _, counts in tokens[start:last_space] if counts)
                if visible_before_space >= max_visible // 2:
                    cut = last_space
            page_tokens = tokens[start:cut]
            start = cut
            while start < len(tokens) and tokens[start][0] in (" ", "\u3000", "\t", BREAK_SENTINEL):
                start += 1

        page = "".join(token for token, _ in page_tokens).rstrip()
        while page.endswith(BREAK_SENTINEL):
            page = page[:-1].rstrip()
        pages.append(page)

    return pages or [""]


def _fullwidth_ascii(character: str) -> str:
    codepoint = ord(character)
    if character == " ":
        return "\u3000"
    if 0x21 <= codepoint <= 0x7E:
        return chr(codepoint + 0xFEE0)
    return character


def to_game_text(text: str) -> str:
    """Convert natural Spanish text to the game's CP932-safe glyph mapping."""

    output: list[str] = []
    index = 0
    while index < len(text):
        if text[index] == BREAK_SENTINEL:
            output.append("br")
            index += 1
            continue
        break_length = _break_token_length(text, index)
        if break_length:
            output.append("br")
            index += break_length
            continue
        character = text[index]
        if character in "\r\n":
            output.append("br")
        elif character in SPANISH_TO_GAME:
            output.append(SPANISH_TO_GAME[character])
        elif character in COMMON_NORMALIZATION:
            normalized = COMMON_NORMALIZATION[character]
            output.append(_fullwidth_ascii(normalized) if len(normalized) == 1 else normalized)
        elif character in ("「", "」"):
            output.append(character)
        elif ord(character) < 128:
            output.append(_fullwidth_ascii(character))
        else:
            output.append(character)
        index += 1

    converted = "".join(output)
    try:
        converted.encode("cp932")
    except UnicodeEncodeError as exc:
        raise ScriptError(
            t("Unsupported character {0!r}. Replace it with a CP932-compatible symbol.", exc.object[exc.start:exc.end])
        ) from exc
    return converted


def from_game_text(text: str) -> str:
    output: list[str] = []
    for character in text:
        if character in GAME_TO_SPANISH:
            output.append(GAME_TO_SPANISH[character])
        elif character == "\u3000":
            output.append(" ")
        elif 0xFF01 <= ord(character) <= 0xFF5E:
            output.append(chr(ord(character) - 0xFEE0))
        elif character == "―":
            output.append("—")
        else:
            output.append(character)
    return "".join(output)


def _strip_matching_wrapper(original: str, translation: str) -> tuple[str, str, str]:
    left = "「" if original.startswith("「") else ""
    right = "」" if original.endswith("」") else ""
    content = translation.strip()
    if left and content.startswith(left):
        content = content[1:]
    if right and content.endswith(right):
        content = content[:-1]
    return left, content, right


def prepare_pages(original: str, translation: str) -> list[str]:
    """Prepare one or more game pages from translator-entered text.

    Rules:

    * Text without manual line breaks keeps the existing automatic 64-visible-
      character pagination.
    * ``<br>``, ``[br]``, plain supported ``br`` and real newlines are manual
      line breaks and do not count toward the limit.
    * When manual line breaks are used and the whole block exceeds 64 visible
      characters, the translator must mark every page boundary with ``<np>``.
    * Every explicitly marked page must contain 1–64 visible characters.
    """

    left, content, right = _strip_matching_wrapper(original, translation)
    content = content.strip()
    explicit_pages, has_forced_pages = _split_forced_pages(content)
    has_manual_break = _contains_manual_break(content)

    if has_forced_pages:
        if any(not page for page in explicit_pages):
            raise ScriptError(
                t("<np> cannot create an empty page. Remove leading, trailing or repeated <np> tags.")
            )
        pages = explicit_pages
        for page_number, page in enumerate(pages, 1):
            page_length = visible_length(page)
            if page_length > MAX_VISIBLE_PER_PAGE:
                raise ScriptError(
                    t("Page {0} contains {1} visible characters; the maximum is {2}. Move <np> earlier.", page_number, page_length, MAX_VISIBLE_PER_PAGE)
                )
    elif has_manual_break:
        block_length = visible_length(content)
        if block_length > MAX_VISIBLE_PER_PAGE:
            raise ScriptError(
                t("This text uses manual line breaks and contains {0} visible characters. Add <np> at each page boundary so every page has at most {1} visible characters.", block_length, MAX_VISIBLE_PER_PAGE)
            )
        pages = [content]
    else:
        pages = paginate_plain_text(content)

    converted: list[str] = []
    for page in pages:
        game_page = to_game_text(page)
        result = f"{left}{game_page}{right}"
        try:
            result.encode("cp932")
        except UnicodeEncodeError as exc:
            raise ScriptError(str(exc)) from exc
        converted.append(result)
    return converted


def load_names(script_j_root: Path) -> list[str]:
    name_file = script_j_root / "namelist.txt"
    if not name_file.exists():
        return []
    return _read_cp932_lines(name_file)


def parse_execution_contexts(execution_lines: list[str], names: list[str]) -> dict[int, TextContext]:
    contexts: dict[int, TextContext] = {}
    current_speaker: int | None = None
    pending_voice = ""

    for line in execution_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(";"):
            continue

        match = SETNAME_RE.match(line)
        if match:
            current_speaker = int(match.group(1))
            continue
        if stripped.lower() == "delname":
            current_speaker = None
            continue
        match = VOICE_RE.match(line)
        if match:
            pending_voice = match.group(1)
            continue
        match = SETTEXT_RE.match(line)
        if match:
            line_id = int(match.group(1))
            speaker = names[current_speaker - 1] if current_speaker and current_speaker <= len(names) else ""
            contexts.setdefault(
                line_id,
                TextContext(
                    line_id=line_id,
                    kind="Text",
                    speaker_id=current_speaker,
                    speaker=speaker,
                    voice=pending_voice,
                ),
            )
            pending_voice = ""
            continue
        match = SELECTION_RE.match(line)
        if match:
            count = int(match.group(1))
            rest = [part.strip() for part in match.group(2).split(",")]
            for option_index in range(count):
                pair_index = option_index * 2
                if pair_index >= len(rest):
                    break
                try:
                    line_id = int(rest[pair_index])
                except ValueError:
                    continue
                contexts.setdefault(line_id, TextContext(line_id=line_id, kind="Choice"))
    return contexts


def _style_workbook(workbook: Workbook) -> None:
    for worksheet in workbook.worksheets:
        worksheet.freeze_panes = "A2"
        worksheet.auto_filter.ref = worksheet.dimensions
        for cell in worksheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="365F91")
            cell.alignment = Alignment(horizontal="center")
        for row in worksheet.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(vertical="top", wrap_text=True)


def export_scripts_to_xlsx(romfs_root: Path, output_path: Path) -> tuple[int, int]:
    script_root = romfs_root / "Script" / "script"
    script_j_root = romfs_root / "Script" / "script_j"
    if not script_root.exists() or not script_j_root.exists():
        raise ScriptError(t("The selected RomFS does not contain Script/script and Script/script_j."))

    names = load_names(script_j_root)
    workbook = Workbook()
    readme = workbook.active
    readme.title = "README"
    readme.append(["Island Days 3DS Translation Workbook"])
    readme.append(["Write translations in the Translation column using normal Spanish characters."])
    readme.append(["Use <br>, [br] or a real line break to force a line break. Manual breaks do not count toward the 64-character page limit."])
    readme.append(["A bare lowercase br also works when it is not part of a word (e.g. 'frase.brSiguiente'); words such as HAMBRE, BRAVO or hombr... are never split. Prefer <br> when in doubt."])
    readme.append(["Use <np> to force a new page. Example: first line<br>second line<np>next page<br>last line."])
    readme.append(["If a block uses manual line breaks and exceeds 64 visible characters, <np> is required and every marked page must contain at most 64 visible characters."])
    readme.append(["Texts without manual line breaks keep automatic pagination every 64 visible characters."])
    readme.append(["Choices cannot be paginated; keep each choice at 64 visible characters or fewer."])
    readme.column_dimensions["A"].width = 115

    text_sheet = workbook.create_sheet("Text")
    headers = [
        "File",
        "Line ID",
        "Type",
        "Speaker ID",
        "Speaker",
        "Voice",
        "Original",
        "Translation",
        "Visible chars",
        "Notes",
    ]
    text_sheet.append(headers)

    exported_rows = 0
    file_count = 0
    for bank_path in sorted(script_j_root.rglob("*.txt")):
        if bank_path.name.lower() == "namelist.txt":
            continue
        relative = bank_path.relative_to(script_j_root).as_posix()
        execution_path = script_root / relative
        if not execution_path.exists():
            continue

        bank_lines = _read_cp932_lines(bank_path)
        execution_lines = _read_cp932_lines(execution_path)
        contexts = parse_execution_contexts(execution_lines, names)
        if not contexts:
            continue
        file_count += 1

        for line_id in sorted(contexts):
            if line_id <= 0 or line_id > len(bank_lines):
                continue
            original_raw = bank_lines[line_id - 1]
            context = contexts[line_id]
            kind = context.kind
            if kind == "Text":
                kind = "Dialogue" if original_raw.startswith("「") else "Narration"
            text_sheet.append(
                [
                    relative,
                    line_id,
                    kind,
                    context.speaker_id or "",
                    from_game_text(context.speaker),
                    context.voice,
                    from_game_text(original_raw),
                    "",
                    visible_length(from_game_text(original_raw)),
                    "",
                ]
            )
            exported_rows += 1

    names_sheet = workbook.create_sheet("Names")
    names_sheet.append(["ID", "Original", "Translation"])
    for index, name in enumerate(names, 1):
        names_sheet.append([index, from_game_text(name), ""])

    widths = {
        "A": 30,
        "B": 10,
        "C": 13,
        "D": 12,
        "E": 18,
        "F": 18,
        "G": 65,
        "H": 65,
        "I": 13,
        "J": 30,
    }
    for column, width in widths.items():
        text_sheet.column_dimensions[column].width = width
    for column, width in {"A": 10, "B": 24, "C": 24}.items():
        names_sheet.column_dimensions[column].width = width

    _style_workbook(workbook)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    return file_count, exported_rows




def _selection_targets(execution_lines: list[str]) -> list[tuple[int, str]]:
    """Return unique ``(choice_line_id, target_label)`` pairs in source order."""

    targets: list[tuple[int, str]] = []
    seen: set[str] = set()
    for line in execution_lines:
        if line.lstrip().startswith(";"):
            continue
        match = SELECTION_RE.match(line)
        if not match:
            continue
        count = int(match.group(1))
        parts = [part.strip() for part in match.group(2).split(",")]
        for option_index in range(count):
            pair_index = option_index * 2
            if pair_index + 1 >= len(parts):
                break
            try:
                choice_id = int(parts[pair_index])
            except ValueError:
                continue
            label = parts[pair_index + 1].lstrip("*").strip()
            if not label or label in seen:
                continue
            seen.add(label)
            targets.append((choice_id, label))
    return targets


def patch_selection_animation_routes(
    execution_lines: list[str],
) -> tuple[list[str], list[str], list[str]]:
    """Clear selector residue on animated selection branches.

    The game can leave the chosen option inside the shared text/name rendering
    state when a branch performs character/background animation before its next
    dialogue.  This patch is deliberately narrow:

    * only labels referenced directly by a ``selection`` command are examined;
    * the branch must execute an animation/delay command before its first
      ``settext`` or terminal ``jump``;
    * branches already using ``textclear`` or ``textoff`` are untouched;
    * ``delname`` is added only when the branch sets a fresh name before its
      first text.  Otherwise only ``textclear`` is used so inherited speakers
      remain intact.

    Returns ``(patched_lines, details, warnings)``.  The marker makes the patch
    idempotent even when called on an already modified script.
    """

    labels: dict[str, int] = {}
    for index, line in enumerate(execution_lines):
        match = LABEL_RE.match(line)
        if match:
            labels[match.group(1)] = index

    planned: dict[int, tuple[list[str], str]] = {}
    warnings: list[str] = []

    for choice_id, label in _selection_targets(execution_lines):
        label_index = labels.get(label)
        if label_index is None:
            warnings.append(t("Selection {0}: target label {1!r} was not found.", choice_id, label))
            continue

        has_animation = False
        has_cleanup = False
        has_marker = False
        has_new_name = False
        inspected_commands: list[str] = []

        cursor = label_index + 1
        while cursor < len(execution_lines):
            raw = execution_lines[cursor]
            stripped = raw.strip()
            if LABEL_RE.match(raw):
                break
            if not stripped or stripped.startswith(";"):
                if stripped == SELECTION_CLEAN_MARKER:
                    has_marker = True
                cursor += 1
                continue

            command_match = COMMAND_RE.match(raw)
            command = command_match.group(1).lower() if command_match else ""
            if command:
                inspected_commands.append(command)
            if command in {"textclear", "textoff"}:
                has_cleanup = True
            if command == "setname":
                has_new_name = True
            if command in SELECTION_ANIMATION_COMMANDS:
                has_animation = True
            if command in {"settext", "jump"}:
                break
            cursor += 1

        if has_marker or has_cleanup or not has_animation:
            continue

        patch_lines = [SELECTION_CLEAN_MARKER]
        if has_new_name:
            patch_lines.append("delname")
        patch_lines.append("textclear")

        command_summary = ", ".join(inspected_commands) or "none"
        action = "delname + textclear" if has_new_name else "textclear"
        detail = (
            f"selection {choice_id} -> {label}: {action} "
            f"(pre-text commands: {command_summary})"
        )
        planned[label_index] = (patch_lines, detail)

    if not planned:
        return list(execution_lines), [], warnings

    output: list[str] = []
    details: list[str] = []
    for index, line in enumerate(execution_lines):
        output.append(line)
        planned_patch = planned.get(index)
        if planned_patch is None:
            continue
        patch_lines, detail = planned_patch
        output.extend(patch_lines)
        details.append(detail)

    return output, details, warnings

def _inject_continuations(
    execution_lines: list[str], continuation_ids: dict[int, list[int]]
) -> tuple[list[str], list[int]]:
    output: list[str] = []
    pending: tuple[int, list[int]] | None = None
    unresolved: list[int] = []

    for line in execution_lines:
        output.append(line)
        stripped = line.strip()
        match = SETTEXT_RE.match(line)
        if match:
            # Any new text (continued or not) ends the previous page's window:
            # its continuation must never attach to another line's bwait.
            if pending is not None:
                unresolved.append(pending[0])
                pending = None
            line_id = int(match.group(1))
            if line_id in continuation_ids:
                pending = (line_id, continuation_ids[line_id])
            continue
        if pending is not None and (
            SELECTION_RE.match(line) or LABEL_RE.match(line) or stripped.lower().split(" ", 1)[0] == "jump"
        ):
            unresolved.append(pending[0])
            pending = None
            continue
        if pending is not None and stripped.lower() == "bwait":
            _, page_ids = pending
            for page_id in page_ids:
                output.append(f"settext {page_id}")
                output.append("bwait")
            pending = None

    if pending is not None:
        unresolved.append(pending[0])
    return output, unresolved


def _safe_relative_script_path(value: str) -> str | None:
    """Normalise a workbook ``File`` cell; ``None`` if it could escape Script/."""

    text = value.replace("\\", "/").strip()
    if not text:
        return None
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or text.startswith("/") or ":" in parts[0] or any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def import_xlsx_to_mod(
    romfs_root: Path,
    workbook_path: Path,
    mod_romfs_root: Path,
    patch_selection_cleanup: bool = False,
) -> ImportReport:
    script_root = romfs_root / "Script" / "script"
    script_j_root = romfs_root / "Script" / "script_j"
    if not script_root.exists() or not script_j_root.exists():
        raise ScriptError(t("The project RomFS is missing the script folders."))

    workbook = load_workbook(workbook_path, data_only=False)
    if "Text" not in workbook.sheetnames:
        raise ScriptError(t("The workbook does not contain a Text sheet."))

    report = ImportReport()
    worksheet = workbook["Text"]
    header_map = {str(cell.value).strip(): index for index, cell in enumerate(worksheet[1], 1) if cell.value}
    required = {"File", "Line ID", "Type", "Original", "Translation"}
    if not required.issubset(header_map):
        missing = ", ".join(sorted(required - set(header_map)))
        raise ScriptError(t("The Text sheet is missing columns: {0}", missing))

    translations_by_file: dict[str, dict[int, tuple[str, str, str]]] = {}
    workbook_files: set[str] = set()
    for row in range(2, worksheet.max_row + 1):
        raw_relative = str(worksheet.cell(row, header_map["File"]).value or "").strip()
        translation_value = worksheet.cell(row, header_map["Translation"]).value
        has_translation = translation_value is not None and str(translation_value).strip() != ""
        relative = _safe_relative_script_path(raw_relative)
        if relative is None:
            if raw_relative or has_translation:
                report.issues.append(
                    ImportIssue(
                        "Error",
                        raw_relative or "(empty)",
                        None,
                        t("Excel row {0}: the File column must be a relative script path inside Script/ (empty, absolute and '..' paths are rejected).", row),
                    )
                )
            continue
        workbook_files.add(relative)
        if not has_translation:
            continue
        try:
            line_id = int(worksheet.cell(row, header_map["Line ID"]).value)
        except (TypeError, ValueError):
            report.issues.append(ImportIssue("Error", relative, None, t("Invalid Line ID on Excel row {0}.", row)))
            continue
        kind = str(worksheet.cell(row, header_map["Type"]).value or "Text")
        original = str(worksheet.cell(row, header_map["Original"]).value or "")
        translation = str(translation_value)
        translations_by_file.setdefault(relative, {})[line_id] = (original, translation, kind)

    # With the selection fix enabled, every script represented by the workbook
    # is inspected even when it currently has no translated rows.  This makes
    # the engine-state patch independent from translation content, as required.
    files_to_process = workbook_files if patch_selection_cleanup else set(translations_by_file)

    for relative in sorted(files_to_process):
        translations = translations_by_file.get(relative, {})
        bank_source = script_j_root / relative
        execution_source = script_root / relative
        if not bank_source.is_file() or not execution_source.is_file():
            report.issues.append(ImportIssue("Error", relative, None, t("Source script pair was not found.")))
            continue

        bank_lines = _read_cp932_lines(bank_source)
        execution_lines = _read_cp932_lines(execution_source)
        continuation_ids: dict[int, list[int]] = {}
        bank_changed = False

        for line_id in sorted(translations):
            original_excel, translation, kind = translations[line_id]
            if line_id <= 0 or line_id > len(bank_lines):
                report.issues.append(ImportIssue("Error", relative, line_id, t("Line ID is outside the source bank.")))
                continue
            source_original = from_game_text(bank_lines[line_id - 1])
            if source_original != original_excel:
                report.issues.append(
                    ImportIssue(
                        "Warning",
                        relative,
                        line_id,
                        t("The workbook original differs from the current project source; the translation was still applied."),
                    )
                )
            try:
                pages = prepare_pages(bank_lines[line_id - 1], translation)
            except ScriptError as exc:
                report.issues.append(ImportIssue("Error", relative, line_id, str(exc)))
                continue

            if kind.lower() == "choice" and len(pages) > 1:
                report.issues.append(
                    ImportIssue(
                        "Error",
                        relative,
                        line_id,
                        t("Choices cannot be paginated. Reduce the text to 64 visible characters."),
                    )
                )
                continue

            bank_lines[line_id - 1] = pages[0]
            if len(pages) > 1:
                added_ids: list[int] = []
                for page in pages[1:]:
                    bank_lines.append(page)
                    added_ids.append(len(bank_lines))
                    report.generated_pages += 1
                continuation_ids[line_id] = added_ids
            report.translated_rows += 1
            bank_changed = True

        modified_execution, unresolved = _inject_continuations(execution_lines, continuation_ids)
        for line_id in sorted(set(unresolved)):
            report.issues.append(
                ImportIssue(
                    "Error",
                    relative,
                    line_id,
                    t("Could not find the bwait associated with settext; continuation was not inserted."),
                )
            )

        execution_changed = bool(continuation_ids)
        if patch_selection_cleanup:
            modified_execution, patch_details, patch_warnings = patch_selection_animation_routes(modified_execution)
            if patch_details:
                execution_changed = True
                report.selection_routes_patched += len(patch_details)
                report.selection_patch_details.extend(f"{relative}: {detail}" for detail in patch_details)
            for warning in patch_warnings:
                report.issues.append(ImportIssue("Warning", relative, None, warning))

        bank_destination = mod_romfs_root / "Script" / "script_j" / relative
        execution_destination = mod_romfs_root / "Script" / "script" / relative

        if bank_changed:
            _write_cp932_lines(bank_destination, bank_lines)
            report.written_files.append(bank_destination.relative_to(mod_romfs_root).as_posix())
        elif bank_destination.is_file():
            bank_destination.unlink()
            report.removed_files.append(bank_destination.relative_to(mod_romfs_root).as_posix())

        if execution_changed:
            _write_cp932_lines(execution_destination, modified_execution)
            report.written_files.append(execution_destination.relative_to(mod_romfs_root).as_posix())
        elif execution_destination.is_file():
            # Re-imports are true rebuilds from the Japanese source.  Removing
            # the stale override also removes old continuation or selection
            # patches when the checkbox is later disabled.
            execution_destination.unlink()
            report.removed_files.append(execution_destination.relative_to(mod_romfs_root).as_posix())

    # When the selection patch is disabled, workbook files with no translations
    # are not part of files_to_process, so remove stale overrides explicitly.
    if not patch_selection_cleanup:
        for relative in sorted(workbook_files - set(translations_by_file)):
            for destination in (
                mod_romfs_root / "Script" / "script_j" / relative,
                mod_romfs_root / "Script" / "script" / relative,
            ):
                if destination.is_file():
                    destination.unlink()
                    report.removed_files.append(destination.relative_to(mod_romfs_root).as_posix())

    if "Names" in workbook.sheetnames:
        names_sheet = workbook["Names"]
        names = load_names(script_j_root)
        changed = False
        for row in range(2, names_sheet.max_row + 1):
            translation = names_sheet.cell(row, 3).value
            if translation is None or str(translation).strip() == "":
                continue
            try:
                name_id = int(names_sheet.cell(row, 1).value)
            except (TypeError, ValueError):
                report.issues.append(ImportIssue("Error", "namelist.txt", None, t("Invalid name ID on row {0}.", row)))
                continue
            if name_id <= 0 or name_id > len(names):
                report.issues.append(ImportIssue("Error", "namelist.txt", name_id, t("Name ID is outside the source list.")))
                continue
            try:
                converted = to_game_text(str(translation).strip())
                encoded = converted.encode("cp932")
            except (ScriptError, UnicodeEncodeError) as exc:
                report.issues.append(ImportIssue("Error", "namelist.txt", name_id, str(exc)))
                continue
            if len(encoded) > 30:
                report.issues.append(
                    ImportIssue(
                        "Error",
                        "namelist.txt",
                        name_id,
                        t("The translated name exceeds the patched 30-byte safe limit."),
                    )
                )
                continue
            names[name_id - 1] = converted
            changed = True

        destination = mod_romfs_root / "Script" / "script_j" / "namelist.txt"
        if changed:
            _write_cp932_lines(destination, names)
            report.written_files.append(destination.relative_to(mod_romfs_root).as_posix())
        elif destination.is_file():
            destination.unlink()
            report.removed_files.append(destination.relative_to(mod_romfs_root).as_posix())

    return report

