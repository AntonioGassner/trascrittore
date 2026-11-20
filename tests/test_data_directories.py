from __future__ import annotations

import os
import shutil
from pathlib import Path

from src.asr.utils.config import (
    PathsSettings,
    ensure_data_directories,
    get_data_directories,
    get_voiceprint_cache_path,
)


def _paths() -> PathsSettings:
    return PathsSettings(
        voice_library_dir="data/voci",
        speaker_recognition_diagnostics_dir="data/work/raw/speaker_recognition",
        speaker_recognition_windows_dir="data/work/raw/speaker_recognition_windows",
        cache_dir="cache",
    )


def test_data_directories_include_complete_runtime_structure():
    directories = {os.path.normpath(path) for path in get_data_directories(_paths())}

    assert directories == {
        os.path.normpath("data/voci"),
        os.path.normpath("data/work/raw/speaker_recognition"),
        os.path.normpath("data/work/raw/speaker_recognition_windows"),
    }


def test_ensure_data_directories_creates_missing_structure(monkeypatch):
    original_cwd = Path.cwd()
    scratch_dir = Path("tests/.tmp_data_directories").resolve()
    if scratch_dir.exists():
        shutil.rmtree(scratch_dir)

    paths = _paths()

    try:
        scratch_dir.mkdir(parents=True)
        monkeypatch.chdir(scratch_dir)
        ensure_data_directories(paths)

        for directory in get_data_directories(paths):
            assert Path(directory).is_dir()
    finally:
        os.chdir(original_cwd)
        if scratch_dir.exists():
            shutil.rmtree(scratch_dir)


def test_voiceprint_cache_path_is_derived_from_paths_settings():
    assert os.path.normpath(get_voiceprint_cache_path(_paths())) == os.path.normpath(
        "cache/voiceprints/voiceprint_cache.json"
    )
