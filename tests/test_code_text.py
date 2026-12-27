from openpyxl import Workbook, load_workbook

from island_repacker.core import code_text


def _setup(tmp_path, translation, max_chars_cell):
    exefs = tmp_path / "exefs"
    exefs.mkdir(parents=True)
    first = "ゲーム中"
    second = "次の文字"
    blob = (first + "\x00").encode("utf-16le") + (second + "\x00").encode("utf-16le")
    (exefs / "code.bin").write_bytes(blob)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = code_text.DATA_SHEET
    sheet.append(["ID", "Offset", "Original", "Translation", "Max chars"])
    sheet.append([1, "0x00000000", first, translation, max_chars_cell])
    path = tmp_path / "code.xlsx"
    workbook.save(path)
    return exefs, path, blob, len((first + "\x00").encode("utf-16le"))


def test_max_chars_cell_cannot_enlarge_the_slot(tmp_path):
    exefs, workbook, _, _ = _setup(tmp_path, "Texto demasiado largo", 50)
    report = code_text.import_code_text_xlsx(exefs, workbook, tmp_path / "mod")
    assert report.has_errors
    assert not (tmp_path / "mod" / "code.bin").exists()


def test_translation_fits_and_next_string_is_intact(tmp_path):
    exefs, workbook, blob, slot = _setup(tmp_path, "Jugar", 4)
    report = code_text.import_code_text_xlsx(exefs, workbook, tmp_path / "mod")
    # "Jugar" has five characters, the slot has four.
    assert report.has_errors

    exefs2, workbook2, blob2, slot2 = _setup(tmp_path / "b", "Ver", 4)
    report = code_text.import_code_text_xlsx(exefs2, workbook2, tmp_path / "b" / "mod")
    assert not report.has_errors
    output = (tmp_path / "b" / "mod" / "code.bin").read_bytes()
    assert len(output) == len(blob2)
    assert output[slot2:] == blob2[slot2:]


def test_characters_without_glyph_are_rejected(tmp_path):
    exefs, workbook, _, _ = _setup(tmp_path, "ç", 4)
    report = code_text.import_code_text_xlsx(exefs, workbook, tmp_path / "mod")
    assert report.has_errors
    assert "glyph" in report.issues[0].message


# ---------------------------------------------------------------- v2: relocation

import os
import struct
from pathlib import Path

import pytest

PAGE = 0x1000
TEXT_VA, RODATA_VA, DATA_VA = 0x100000, 0x101000, 0x102000
POOL = ["ゲーム中", "次の文字", "抱きしめられる世界"]


def _synthetic_project(root: Path, rodata_size: int = 0x200):
    """code.bin with text/rodata/data pages, a UTF-16 pool, a Shift-JIS title
    and an inline UTF-16 message, plus the pointer table in data."""

    code = bytearray(PAGE * 3)
    inline = "セーブが完了しました。"
    code[0x100 - 4 : 0x100] = b"\xe8\xbd\x87\xf0"  # some code before the text
    raw = (inline + "\x00").encode("utf-16le")
    code[0x100 : 0x100 + len(raw)] = raw

    offsets = {}
    cursor = PAGE + 0x10
    for text in POOL:
        raw = (text + "\x00").encode("utf-16le")
        code[cursor : cursor + len(raw)] = raw
        offsets[text] = cursor
        cursor += len(raw)
    cursor += 2  # a gap, then a one-character weapon name
    stone = ("石" + "\x00").encode("utf-16le")
    code[cursor : cursor + len(stone)] = stone
    offsets["石"] = cursor
    sjis_offset = PAGE + 0x100
    code[sjis_offset : sjis_offset + 5] = "贖罪".encode("cp932") + b"\x00"
    offsets["贖罪"] = sjis_offset
    code[PAGE + rodata_size - 1] = 0xAA  # last byte of the rodata contents

    pointer_offsets = {}
    for index, (text, offset) in enumerate(offsets.items()):
        pointer = 2 * PAGE + 0x20 + index * 4
        struct.pack_into("<I", code, pointer, RODATA_VA + offset - PAGE)
        pointer_offsets[text] = pointer

    exefs = root / "main" / "exefs"
    exefs.mkdir(parents=True)
    (exefs / "code.bin").write_bytes(bytes(code))
    exheader = bytearray(0x400)
    struct.pack_into("<III", exheader, 0x10, TEXT_VA, 1, 0x200)
    struct.pack_into("<III", exheader, 0x20, RODATA_VA, 1, rodata_size)
    struct.pack_into("<III", exheader, 0x30, DATA_VA, 1, 0x100)
    (root / "main" / "exheader.bin").write_bytes(bytes(exheader))
    return exefs, offsets, pointer_offsets, inline


def _fill(workbook_path: Path, translations: dict[str, str]) -> None:
    workbook = load_workbook(workbook_path)
    sheet = workbook[code_text.DATA_SHEET]
    for row in range(2, sheet.max_row + 1):
        original = sheet.cell(row, 5).value
        if original in translations:
            sheet.cell(row, 6).value = translations[original]
    workbook.save(workbook_path)


def _string_at_pointer(blob: bytes, pointer: int, encoding: str) -> str:
    offset = struct.unpack_from("<I", blob, pointer)[0] - RODATA_VA + PAGE
    if encoding == code_text.ENCODING_SJIS:
        return blob[offset : blob.index(b"\x00", offset)].decode("cp932")
    end = offset
    while blob[end : end + 2] != b"\x00\x00":
        end += 2
    return blob[offset:end].decode("utf-16le")


def test_scanner_finds_pool_inline_and_sjis(tmp_path):
    exefs, offsets, _, inline = _synthetic_project(tmp_path)
    strings = code_text.scan_code_strings(exefs / "code.bin", exefs.parent / "exheader.bin")
    by_text = {item.original: item for item in strings}
    assert [item.original for item in strings[:3]] == POOL  # pool keeps the first IDs
    assert all(by_text[text].movable for text in POOL)
    assert by_text["贖罪"].encoding == code_text.ENCODING_SJIS and by_text["贖罪"].movable
    assert by_text[inline].section == "text" and not by_text[inline].movable


def test_long_translations_are_moved_and_repointed(tmp_path):
    exefs, offsets, pointers, inline = _synthetic_project(tmp_path)
    workbook, _ = code_text.export_code_text_to_xlsx(exefs, tmp_path / "ct.xlsx")
    _fill(workbook, {"抱きしめられる世界": "Sekai abrazada", "贖罪": "Expiación", "ゲーム中": "Ver", inline: "Guardado."})
    report = code_text.import_code_text_xlsx(exefs, workbook, tmp_path / "mod")
    assert not report.has_errors, report.issues
    assert report.moved_rows == 2
    out = (tmp_path / "mod" / "code.bin").read_bytes()
    assert _string_at_pointer(out, pointers["抱きしめられる世界"], "UTF-16") == code_text.to_code_game_text("Sekai abrazada")
    assert _string_at_pointer(out, pointers["贖罪"], "Shift-JIS") == code_text.to_code_game_text("Expiación")
    # In-place strings keep their pointer and slot.
    assert struct.unpack_from("<I", out, pointers["ゲーム中"])[0] == RODATA_VA + offsets["ゲーム中"] - PAGE
    # The old slot of a moved string keeps a shortened fallback.
    old = offsets["抱きしめられる世界"]
    assert out[old : old + 18].decode("utf-16le") == code_text.to_code_game_text("Sekai abrazada")[:9]
    assert out[0x100:0x100 + 18].decode("utf-16le") == code_text.to_code_game_text("Guardado.")


def test_inline_text_cannot_grow(tmp_path):
    exefs, _, _, inline = _synthetic_project(tmp_path)
    workbook, _ = code_text.export_code_text_to_xlsx(exefs, tmp_path / "ct.xlsx")
    _fill(workbook, {inline: "La partida se ha guardado correctamente."})
    report = code_text.import_code_text_xlsx(exefs, workbook, tmp_path / "mod")
    assert report.has_errors and "cannot be moved" in report.issues[0].message


def test_free_space_exhaustion_is_reported(tmp_path):
    exefs, _, _, _ = _synthetic_project(tmp_path)
    workbook, _ = code_text.export_code_text_to_xlsx(exefs, tmp_path / "ct.xlsx")
    _fill(workbook, {"次の文字": "x" * 4000})
    report = code_text.import_code_text_xlsx(exefs, workbook, tmp_path / "mod", wrap_width=0)
    assert report.has_errors and "free space" in report.issues[-1].message
    assert not (tmp_path / "mod" / "code.bin").exists()


def test_export_carries_over_previous_translations(tmp_path):
    exefs, _, _, _ = _synthetic_project(tmp_path)
    first, _ = code_text.export_code_text_to_xlsx(exefs, tmp_path / "first.xlsx")
    _fill(first, {"ゲーム中": "Juego"})
    second, _ = code_text.export_code_text_to_xlsx(exefs, tmp_path / "second.xlsx", previous_workbook=first)
    values = {row[4]: row[5] for row in load_workbook(second)[code_text.DATA_SHEET].iter_rows(min_row=2, values_only=True)}
    assert values["ゲーム中"] == "Juego" and not values["次の文字"]


REAL_EXEFS = os.environ.get("ISLAND_DAYS_EXEFS")


@pytest.mark.skipif(not REAL_EXEFS, reason="set ISLAND_DAYS_EXEFS to 3DS_WORK/main/exefs")
def test_real_code_bin_scan():
    exefs = Path(REAL_EXEFS)
    strings = code_text.scan_code_strings(exefs / "code.bin", exefs.parent / "exheader.bin")
    assert len(strings) == 241
    assert sum(item.movable for item in strings) == 240
    assert [item.original for item in strings[-8:-1]] == ["刀", "弓", "銃", "斧", "槍", "棒", "石"]
    name = strings[-1]
    assert name.original == "誠" and name.section == "text" and name.movable and name.adr_refs
    notices = [item for item in strings if item.original.startswith("データをセーブしています。")]
    assert notices and notices[0].movable and notices[0].pointers[0] < 0x160000  # literal pool in code
    titles = [item for item in strings if item.encoding == code_text.ENCODING_SJIS]
    assert len(titles) == 24 and all(len(item.pointers) == 1 for item in titles)



def _game(text: str) -> str:
    return code_text.to_code_game_text(text)


def test_manual_breaks_become_newlines():
    for source in ("Uno<br>Dos", "Uno[BR]Dos", "Uno\nDos", "Uno\r\nDos"):
        assert _game(source) == _game("Uno") + "\n" + _game("Dos")


def test_wrap_breaks_at_last_space_without_cutting_words():
    text = _game("Sekai, abrazada con fuerza en la playa del atardecer")
    lines = code_text.wrap_code_text(text, 29, 2).split("\n")
    assert lines == [_game("Sekai, abrazada con fuerza en"), _game("la playa del atardecer")]
    assert all(len(line) <= 29 for line in lines)


def test_wrap_leaves_short_text_alone_and_splits_only_giant_words():
    assert code_text.wrap_code_text(_game("Elige una fase."), 29, 2) == _game("Elige una fase.")
    giant = _game("x" * 40)
    assert code_text.wrap_code_text(giant, 29, 2).split("\n") == [giant[:29], giant[29:]]


def test_wrap_rejects_more_lines_than_allowed():
    with pytest.raises(code_text.CodeTextError):
        code_text.wrap_code_text(_game("palabra " * 12), 29, 2)
    with pytest.raises(code_text.CodeTextError):
        code_text.wrap_code_text(_game("a<br>b<br>c"), 29, 2)
    assert code_text.wrap_code_text(_game("a<br>b<br>c"), 29, 3).count("\n") == 2


def test_import_wraps_and_writes_newlines(tmp_path):
    exefs, _, pointers, _ = _synthetic_project(tmp_path)
    workbook, _ = code_text.export_code_text_to_xlsx(exefs, tmp_path / "ct.xlsx")
    _fill(workbook, {"抱きしめられる世界": "Sekai, abrazada con fuerza en la playa del atardecer"})
    report = code_text.import_code_text_xlsx(exefs, workbook, tmp_path / "mod", wrap_width=29, max_lines=2)
    assert not report.has_errors, report.issues
    out = (tmp_path / "mod" / "code.bin").read_bytes()
    text = _string_at_pointer(out, pointers["抱きしめられる世界"], "UTF-16")
    assert text.split("\n") == [_game("Sekai, abrazada con fuerza en"), _game("la playa del atardecer")]


def test_empty_workbook_never_overwrites_the_mod(tmp_path):
    exefs, _, _, _ = _synthetic_project(tmp_path)
    mod = tmp_path / "mod"
    good, _ = code_text.export_code_text_to_xlsx(exefs, tmp_path / "good.xlsx")
    _fill(good, {"ゲーム中": "Ver"})
    assert not code_text.import_code_text_xlsx(exefs, good, mod).has_errors
    translated = (mod / "code.bin").read_bytes()

    empty, _ = code_text.export_code_text_to_xlsx(exefs, tmp_path / "empty.xlsx")
    report = code_text.import_code_text_xlsx(exefs, empty, mod)
    assert report.has_errors and "no translations" in report.issues[-1].message
    assert (mod / "code.bin").read_bytes() == translated


def test_previous_mod_code_bin_is_backed_up(tmp_path):
    exefs, _, _, _ = _synthetic_project(tmp_path)
    mod = tmp_path / "mod"
    workbook, _ = code_text.export_code_text_to_xlsx(exefs, tmp_path / "ct.xlsx")
    _fill(workbook, {"ゲーム中": "Ver"})
    code_text.import_code_text_xlsx(exefs, workbook, mod)
    first = (mod / "code.bin").read_bytes()
    _fill(workbook, {"ゲーム中": "Uno"})
    report = code_text.import_code_text_xlsx(exefs, workbook, mod)
    assert report.backup_path is not None and report.backup_path.read_bytes() == first


def test_count_translations(tmp_path):
    exefs, _, _, _ = _synthetic_project(tmp_path)
    workbook, _ = code_text.export_code_text_to_xlsx(exefs, tmp_path / "ct.xlsx")
    assert code_text.count_translations(workbook) == 0
    _fill(workbook, {"ゲーム中": "Ver", "次の文字": "Otro"})
    assert code_text.count_translations(workbook) == 2



def test_old_slots_are_reused_when_padding_is_not_enough(tmp_path):
    # Only 16 bytes of padding: the three pool strings must be packed into
    # their own (merged) old slots.
    exefs, offsets, pointers, _ = _synthetic_project(tmp_path, rodata_size=0xFF0)
    workbook, _ = code_text.export_code_text_to_xlsx(exefs, tmp_path / "ct.xlsx")
    texts = {"ゲーム中": "Juego", "次の文字": "Letras", "抱きしめられる世界": "Abrazo"}
    _fill(workbook, texts)
    report = code_text.import_code_text_xlsx(exefs, workbook, tmp_path / "mod")
    assert not report.has_errors, report.issues
    assert report.moved_rows == 2  # "Abrazo" fits in its own slot
    out = (tmp_path / "mod" / "code.bin").read_bytes()
    for original, translation in texts.items():
        assert _string_at_pointer(out, pointers[original], "UTF-16") == code_text.to_code_game_text(translation)


def test_allocator_is_best_fit_decreasing():
    chunks = [[0, 16], [100, 140]]
    placed, failed = code_text._allocate([(12, 2), (14, 2), (14, 2)], chunks)
    assert failed is None
    assert placed[1] == 0 or placed[2] == 0  # one 14-byte text takes the tight 16-byte hole
    assert sorted(placed.values())[-1] < 140



def test_short_weapon_names_are_found_last(tmp_path):
    exefs, _, pointers, _ = _synthetic_project(tmp_path)
    strings = code_text.scan_code_strings(exefs / "code.bin", exefs.parent / "exheader.bin")
    assert strings[-1].original == "石" and strings[-1].movable
    workbook, _ = code_text.export_code_text_to_xlsx(exefs, tmp_path / "ct.xlsx")
    _fill(workbook, {"石": "Piedra"})
    assert not code_text.import_code_text_xlsx(exefs, workbook, tmp_path / "mod").has_errors
    out = (tmp_path / "mod" / "code.bin").read_bytes()
    assert _string_at_pointer(out, pointers["石"], "UTF-16") == code_text.to_code_game_text("Piedra")


def test_adr_instruction_round_trip():
    instruction = 0xE28F7F69  # add r7, pc, #0x1A4 at 0x22E76C -> 0x22E918
    assert code_text._decode_adr(instruction, 0x22E76C) == 0x22E918
    for target in (0x22E918, 0x285774, 0x22E074):
        rewritten = code_text._encode_adr(instruction, 0x22E76C, target)
        assert rewritten is not None and code_text._decode_adr(rewritten, 0x22E76C) == target
        assert rewritten & 0xF000 == 0x7000  # same destination register
    assert code_text._encode_adr(instruction, 0x22E76C, 0x22E774 + 0x101) is None


def test_adr_placement_picks_an_encodable_target():
    sections = [code_text.CodeSection("rodata", 0x1000, 0x10000, 0x1000, 0x1000)]
    instruction = 0xE28F7F69
    chunks = [[0x1003, 0x1F00]]
    placed, failed = code_text._place_with_adr([(14, 2, [(instruction, 0x8000, 0)])], chunks, sections)
    assert failed is None
    target = 0x10000 + placed[0] - 0x1000
    assert code_text._encode_adr(instruction, 0x8000, target) is not None
    assert all(start < end for start, end in chunks)
