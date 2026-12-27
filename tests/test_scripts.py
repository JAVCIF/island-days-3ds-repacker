from pathlib import Path

from openpyxl import Workbook
import pytest

from island_repacker.core import scripts


@pytest.mark.parametrize(
    "text",
    ["¡TENGO HAMBRE!", "¡BRAVO!", "OBRA", "¡Hom... hombr... HOMBRE!", "Abr. 2024", "Brasil", "hombre", "brazo"],
)
def test_words_containing_br_are_never_split(text):
    pages = scripts.prepare_pages("x", text)
    assert len(pages) == 1
    assert "br" not in pages[0]
    assert scripts.visible_length(text) == len(text)


@pytest.mark.parametrize(
    "text,expected_visible",
    [
        ("uno<br>dos", 6),
        ("uno[br]dos", 6),
        ("uno\ndos", 6),
        ("frase.brSiguiente", 15),
        ("uno br dos", 8),
        ("あbrい", 2),
    ],
)
def test_manual_breaks_still_work(text, expected_visible):
    assert scripts.visible_length(text) == expected_visible
    assert "br" in scripts.prepare_pages("x", text)[0]


def test_continuation_follows_its_own_bwait():
    lines = ["settext 1", "bwait", "settext 2", "bwait"]
    output, unresolved = scripts._inject_continuations(lines, {1: [99]})
    assert output == ["settext 1", "bwait", "settext 99", "bwait", "settext 2", "bwait"]
    assert unresolved == []


@pytest.mark.parametrize(
    "lines",
    [
        ["settext 1", "settext 2", "bwait"],
        ["settext 1", "selection 2, 5, *a, 6, *b", "settext 2", "bwait"],
        ["settext 1", "jump *next", "*next", "settext 2", "bwait"],
    ],
)
def test_continuation_never_attaches_to_another_line(lines):
    output, unresolved = scripts._inject_continuations(lines, {1: [99]})
    assert "settext 99" not in output
    assert unresolved == [1]


@pytest.mark.parametrize(
    "value,expected",
    [
        ("ev/a.txt", "ev/a.txt"),
        ("ev\\a.txt", "ev/a.txt"),
        ("./a.txt", "a.txt"),
        ("", None),
        ("../evil.txt", None),
        ("ev/../../evil.txt", None),
        ("/abs.txt", None),
        ("C:/abs.txt", None),
    ],
)
def test_safe_relative_script_path(value, expected):
    assert scripts._safe_relative_script_path(value) == expected


def _make_romfs(root: Path) -> Path:
    romfs = root / "romfs"
    (romfs / "Script" / "script").mkdir(parents=True)
    (romfs / "Script" / "script_j").mkdir(parents=True)
    (romfs / "Script" / "script" / "a.txt").write_bytes("settext 1\r\nbwait\r\n".encode("cp932"))
    (romfs / "Script" / "script_j" / "a.txt").write_bytes("こんにちは\r\n".encode("cp932"))
    return romfs


def _make_workbook(path: Path, rows: list[list]) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Text"
    sheet.append(["File", "Line ID", "Type", "Original", "Translation"])
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    return path


def test_import_rejects_empty_and_escaping_file_paths(tmp_path):
    romfs = _make_romfs(tmp_path)
    mod = tmp_path / "mod" / "romfs"
    workbook = _make_workbook(
        tmp_path / "t.xlsx",
        [
            [None, 1, "Narration", "こんにちは", "Hola"],
            ["../../evil.txt", 1, "Narration", "こんにちは", "Hola"],
            ["a.txt", 1, "Narration", "こんにちは", "Hola"],
        ],
    )
    report = scripts.import_xlsx_to_mod(romfs, workbook, mod)
    errors = [issue for issue in report.issues if issue.severity == "Error"]
    assert len(errors) == 2
    assert report.translated_rows == 1
    assert (mod / "Script" / "script_j" / "a.txt").is_file()
    assert not (tmp_path / "evil.txt").exists()
