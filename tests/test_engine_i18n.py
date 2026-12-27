import os
import struct
from pathlib import Path

import pytest

from island_repacker import i18n
from island_repacker.core.engine_patches import (
    BACKLOG_PATCHES,
    EnginePatchError,
    apply_engine_patches,
    apply_engine_patches_to_mod,
)


def _fake_code() -> bytearray:
    blob = bytearray(0x90000)
    for patch in BACKLOG_PATCHES:
        struct.pack_into("<I", blob, patch.virtual_address - 0x100000, patch.original)
    return blob


def test_backlog_patch_applies_once():
    blob = _fake_code()
    assert apply_engine_patches(blob) == 3
    for patch in BACKLOG_PATCHES:
        assert struct.unpack_from("<I", blob, patch.virtual_address - 0x100000)[0] == patch.replacement
    assert apply_engine_patches(blob) == 0


def test_unknown_build_is_left_untouched():
    blob = _fake_code()
    struct.pack_into("<I", blob, BACKLOG_PATCHES[1].virtual_address - 0x100000, 0x12345678)
    before = bytes(blob)
    with pytest.raises(EnginePatchError):
        apply_engine_patches(blob)
    assert bytes(blob) == before


def test_mod_code_is_created_from_original_or_updated(tmp_path):
    exefs, mod = tmp_path / "exefs", tmp_path / "mod"
    exefs.mkdir()
    (exefs / "code.bin").write_bytes(bytes(_fake_code()))
    assert apply_engine_patches_to_mod(exefs, mod) == 3
    assert apply_engine_patches_to_mod(exefs, mod) == 0
    assert (exefs / "code.bin").read_bytes() == bytes(_fake_code())


@pytest.mark.skipif(not os.environ.get("ISLAND_DAYS_EXEFS"), reason="needs the real code.bin")
def test_real_code_bin_has_the_backlog_instructions():
    blob = bytearray((Path(os.environ["ISLAND_DAYS_EXEFS"]) / "code.bin").read_bytes())
    assert apply_engine_patches(blob) == 3


def test_spanish_texts_keep_their_fields():
    import string

    from island_repacker.lang_es import TRANSLATIONS

    formatter = string.Formatter()
    for english, spanish in TRANSLATIONS.items():
        fields = lambda text: sorted((f, s, c) for _, f, s, c in formatter.parse(text) if f is not None)
        assert fields(english) == fields(spanish), english


def test_language_switch():
    try:
        assert i18n.set_language("es") == "es"
        assert i18n.t("Exported {0:,} PNG images.", 1200) == "Se exportaron 1,200 imágenes PNG."
        assert i18n.t("text without translation") == "text without translation"
        assert i18n.set_language("en") == "en"
        assert i18n.t("Exported {0:,} PNG images.", 3) == "Exported 3 PNG images."
        assert i18n.resolve("auto") in ("en", "es")
    finally:
        i18n.set_language("en")
