from __future__ import annotations

import http.client
import io
import json
import logging
import socket
import subprocess
import time
import urllib.error
from pathlib import Path
from typing import Callable

import numpy as np
import pytest
import whisperx

import src.asr.diarization as diarization
import src.asr.utils.config as config
import src.transcriber.runner as runner
from src.asr.engine import EngineResult, SpeakerStretch, SpokenWord
from src.asr.utils.config import SpeakerSettings, WhisperSettings
from src.paths import slug
from src.settings import PROJECT_ROOT
from src.transcriber.transcript import (
    build_payload,
    display_labels,
    render_payload_text,
    render_text,
    rename_speakers,
    speaker_labels,
    speaker_summaries,
)


def _turn(speaker: str, start: float, end: float, text: str) -> dict[str, object]:
    segments = [{"start_sec": start, "end_sec": end, "text": text}]
    return {"speaker": speaker, "time": "", "start_sec": start, "end_sec": end, "text": text, "segments": segments}


TURNS = [
    _turn("Mario Rossi", 3.0, 65.0, "buongiorno a tutti partiamo dal budget"),
    _turn("ANONYMOUS_SPEAKER_03", 66.0, 80.0, "io direi di rimandare"),
    _turn("Mario Rossi", 81.0, 90.0, "va bene"),
    _turn("ANONYMOUS_SPEAKER_01", 91.0, 95.0, "sono d'accordo con la proposta di rimandare tutto"),
]


def _said(speaker: str, start: float, end: float, text: str) -> list[SpokenWord]:
    """
    The words of a stretch of speech, one after the other without pauses, as an engine gives them.
    """
    words = text.split()
    step = (end - start) / len(words)
    return [SpokenWord(word, start + i * step, start + (i + 1) * step, speaker) for i, word in enumerate(words)]


# What an engine gives for the speech of TURNS: its own speakers, which recognition names or leaves anonymous.
WORDS = [
    *_said("SPEAKER_00", 3.0, 65.0, "buongiorno a tutti partiamo dal budget"),
    *_said("SPEAKER_03", 66.0, 80.0, "io direi di rimandare"),
    *_said("SPEAKER_00", 81.0, 90.0, "va bene"),
    *_said("SPEAKER_01", 91.0, 95.0, "sono d'accordo con la proposta di rimandare tutto"),
]
STRETCHES = [
    SpeakerStretch("SPEAKER_00", 3.0, 65.0),
    SpeakerStretch("SPEAKER_03", 66.0, 80.0),
    SpeakerStretch("SPEAKER_00", 81.0, 90.0),
    SpeakerStretch("SPEAKER_01", 91.0, 95.0),
]
ENGINE_WARNINGS: list[str] = []
RECOGNIZED = {
    "SPEAKER_00": "Mario Rossi",
    "SPEAKER_03": "ANONYMOUS_SPEAKER_03",
    "SPEAKER_01": "ANONYMOUS_SPEAKER_01",
}

DIAGNOSTICS = {
    "speakers": {
        "SPEAKER_00": {
            "assigned_label": "Mario Rossi",
            "best_name": "Mario Rossi",
            "best_score": 0.8123,
            "second_best_name": "Luca Bianchi",
            "score_margin": 0.4011,
            "rejection_reason": "accepted",
        },
        "SPEAKER_03": {
            "assigned_label": "ANONYMOUS_SPEAKER_03",
            "best_name": "Luca Bianchi",
            "best_score": 0.52,
            "second_best_name": "Mario Rossi",
            "score_margin": 0.2,
            "rejection_reason": "below_threshold",
            "windows": [
                {"start": 66.0, "end": 76.0, "voiceprint_status": "computed"},
                {"start": 76.0, "end": 80.0, "voiceprint_status": "skipped"},
                {"start": 76.12345, "end": 79.5, "voiceprint_status": "not_computed"},
            ],
        },
        "SPEAKER_01": {
            "assigned_label": "ANONYMOUS_SPEAKER_01",
            "best_name": None,
            "best_score": -1.0,
            "second_best_name": None,
            "score_margin": 0.0,
            "rejection_reason": "no_voiceprint_windows",
        },
    }
}


def test_display_labels_number_anonymous_voices_by_first_appearance():
    turns = TURNS + [_turn("UNATTRIBUTED", 96.0, 97.0, "mh")]

    assert display_labels(turns, "ANONYMOUS_") == {
        "Mario Rossi": "Mario Rossi",
        "ANONYMOUS_SPEAKER_03": "Persona 1",
        "ANONYMOUS_SPEAKER_01": "Persona 2",
        "UNATTRIBUTED": "Voce non attribuita",
    }


def test_render_text_lists_speakers_and_timestamped_turns():
    labels = display_labels(TURNS, "ANONYMOUS_")

    text = render_text(
        source_name="Registrazione budget.m4a",
        duration_sec=3725.0,
        device="cuda",
        engine="whisperx",
        model="large-v3",
        warnings=[],
        turns=TURNS,
        labels=labels,
    )

    assert text.splitlines() == [
        "Trascrizione di: Registrazione budget.m4a",
        "Durata: 01:02:05 · Elaborata su GPU",
        "Motore di trascrizione: WhisperX, modello large-v3",
        "Chi parla: Mario Rossi (1 min), Persona 1 (<1 min), Persona 2 (<1 min)",
        "",
        "[00:00:03] Mario Rossi: buongiorno a tutti partiamo dal budget",
        "",
        "[00:01:06] Persona 1: io direi di rimandare",
        "",
        "[00:01:21] Mario Rossi: va bene",
        "",
        "[00:01:31] Persona 2: sono d'accordo con la proposta di rimandare tutto",
    ]
    assert text.endswith("tutto\n")


def test_render_text_leaves_unattributed_words_out_of_the_speakers():
    turns = TURNS[:1] + [_turn("UNATTRIBUTED", 66.0, 67.0, "ecco")]

    text = render_text(
        source_name="a.wav",
        duration_sec=70.0,
        device="cuda",
        engine="whisperx",
        model="large-v3",
        warnings=[],
        turns=turns,
        labels=display_labels(turns, "ANONYMOUS_"),
    )

    assert "Chi parla: Mario Rossi (1 min)" in text.splitlines()
    assert "[00:01:06] Voce non attribuita: ecco" in text.splitlines()


def test_render_text_warns_when_processed_on_cpu():
    text = render_text(
        source_name="a.wav",
        duration_sec=10.0,
        device="cpu",
        engine="whisperx",
        model="large-v3",
        warnings=["Elaborata su CPU invece che su GPU. Nessuna GPU NVIDIA disponibile."],
        turns=[],
        labels={},
    )

    assert "Elaborata su CPU" in text
    assert "ATTENZIONE: elaborata su CPU invece che su GPU. Nessuna GPU NVIDIA disponibile." in text.splitlines()
    assert "(Nella registrazione non è stato trovato parlato.)" in text.splitlines()


def test_speaker_summaries_expose_scores_for_calibration():
    labels = display_labels(TURNS, "ANONYMOUS_")

    summaries = speaker_summaries(TURNS, labels, DIAGNOSTICS)

    assert summaries == [
        {
            "label": "Mario Rossi",
            "recognized": True,
            "turn_count": 2,
            "speech_sec": 71.0,
            "best_match": "Mario Rossi",
            "score": 0.812,
            "second_match": "Luca Bianchi",
            "margin": 0.401,
            "reason": "accepted",
            "windows": [],
        },
        {
            "label": "Persona 1",
            "recognized": False,
            "turn_count": 1,
            "speech_sec": 14.0,
            "best_match": "Luca Bianchi",
            "score": 0.52,
            "second_match": "Mario Rossi",
            "margin": 0.2,
            "reason": "below_threshold",
            "windows": [{"start": 66.0, "end": 76.0}, {"start": 76.123, "end": 79.5}],
        },
        {
            "label": "Persona 2",
            "recognized": False,
            "turn_count": 1,
            "speech_sec": 4.0,
            "best_match": None,
            "score": None,
            "second_match": None,
            "margin": None,
            "reason": "no_voiceprint_windows",
            "windows": [],
        },
    ]


def _payload(labels: dict[str, str] | None = None) -> dict[str, object]:
    labels = labels or display_labels(TURNS, "ANONYMOUS_")
    return build_payload(
        source_name="Registrazione budget.m4a",
        recording="C:\\Registrazioni\\Registrazione budget.m4a",
        duration_sec=95.96,
        device="cpu",
        compute_type="int8",
        fallback_reason="Nessuna GPU NVIDIA disponibile.",
        engine="whisperx",
        model="large-v3",
        engine_warnings=[],
        elapsed_sec=301.26,
        turns=TURNS,
        labels=labels,
        speakers=speaker_summaries(TURNS, labels, DIAGNOSTICS),
    )


def test_build_payload_uses_display_labels_and_records_the_cpu_warning():
    labels = {**display_labels(TURNS, "ANONYMOUS_"), "ANONYMOUS_SPEAKER_03": "Luca Bianchi"}

    payload = build_payload(
        source_name="Registrazione budget.m4a",
        recording="C:\\Registrazioni\\Registrazione budget.m4a",
        duration_sec=95.04,
        device="cpu",
        compute_type="int8",
        fallback_reason="Nessuna GPU NVIDIA disponibile.",
        engine="whisperx",
        model="large-v3",
        engine_warnings=[],
        elapsed_sec=301.26,
        turns=TURNS,
        labels=labels,
        speakers=speaker_summaries(TURNS, labels, DIAGNOSTICS),
    )

    assert payload["recording"] == "C:\\Registrazioni\\Registrazione budget.m4a"
    assert payload["device"] == "cpu"
    assert payload["compute_type"] == "int8"
    assert payload["warnings"] == ["Elaborata su CPU invece che su GPU. Nessuna GPU NVIDIA disponibile."]
    assert (payload["duration_sec"], payload["elapsed_sec"]) == (95.0, 301.3)
    assert [speaker["label"] for speaker in payload["speakers"]] == ["Mario Rossi", "Luca Bianchi", "Persona 2"]
    assert payload["turns"][1] == {
        "speaker": "Luca Bianchi",
        "start": "00:01:06",
        "start_sec": 66.0,
        "end_sec": 80.0,
        "text": "io direi di rimandare",
        "segments": [{"start_sec": 66.0, "end_sec": 80.0, "text": "io direi di rimandare"}],
    }


def test_build_payload_names_the_engine_and_gives_its_warnings_after_the_cpu_one():
    labels = display_labels(TURNS, "ANONYMOUS_")

    payload = build_payload(
        source_name="a.wav",
        recording="C:\\Registrazioni\\a.wav",
        duration_sec=95.0,
        device="cpu",
        compute_type="int8",
        fallback_reason="Nessuna GPU NVIDIA disponibile.",
        engine="whisperx",
        model="large-v3",
        engine_warnings=["Un tratto non si sente bene: 00:01:06–00:01:20."],
        elapsed_sec=30.0,
        turns=TURNS,
        labels=labels,
        speakers=speaker_summaries(TURNS, labels, DIAGNOSTICS),
    )

    assert payload["engine"] == "whisperx"
    assert payload["warnings"] == [
        "Elaborata su CPU invece che su GPU. Nessuna GPU NVIDIA disponibile.",
        "Un tratto non si sente bene: 00:01:06–00:01:20.",
    ]
    assert "ATTENZIONE: un tratto non si sente bene: 00:01:06–00:01:20." in render_payload_text(payload).splitlines()


def test_a_transcript_written_before_the_engine_was_recorded_is_still_rendered():
    payload = {key: value for key, value in _payload().items() if key not in ("engine", "model")}

    text = render_payload_text(rename_speakers(payload, {"Persona 1": "Luca Bianchi"}))

    assert text.splitlines()[1:3] == [
        "Durata: 00:01:36 · Elaborata su CPU",
        "Chi parla: Mario Rossi (1 min), Luca Bianchi (<1 min), Persona 2 (<1 min)",
    ]


def test_rename_speakers_changes_only_the_named_labels():
    payload = _payload()

    renamed = rename_speakers(payload, {"Persona 1": "Luca Bianchi"})

    assert speaker_labels(renamed) == ["Mario Rossi", "Luca Bianchi", "Persona 2"]
    assert [turn["speaker"] for turn in renamed["turns"]] == ["Mario Rossi", "Luca Bianchi", "Mario Rossi", "Persona 2"]
    assert renamed["speakers"][1]["windows"] == payload["speakers"][1]["windows"]
    assert [turn["segments"] for turn in renamed["turns"]] == [turn["segments"] for turn in payload["turns"]]
    assert {key: value for key, value in renamed.items() if key not in ("speakers", "turns")} == {
        key: value for key, value in payload.items() if key not in ("speakers", "turns")
    }
    assert speaker_labels(payload) == ["Mario Rossi", "Persona 1", "Persona 2"]


def test_text_rendered_from_the_payload_matches_after_renaming():
    payload = _payload()
    renamed_by_labels = _payload({**display_labels(TURNS, "ANONYMOUS_"), "ANONYMOUS_SPEAKER_03": "Luca Bianchi"})

    text = render_payload_text(rename_speakers(payload, {"Persona 1": "Luca Bianchi"}))

    assert text == render_payload_text(renamed_by_labels)
    assert text.splitlines()[1] == "Durata: 00:01:36 · Elaborata su CPU"
    assert "ATTENZIONE: elaborata su CPU invece che su GPU. Nessuna GPU NVIDIA disponibile." in text.splitlines()
    assert "[00:01:06] Luca Bianchi: io direi di rimandare" in text.splitlines()


@pytest.mark.parametrize(
    ("name", "written"),
    [
        ("2026-10-29 14-30-12", "2026-10-29-14-30-12"),
        ("Riunione Più Lunga è", "riunione-piu-lunga-e"),
        ("  Call   (Acme) – finale!! ", "call-acme-finale"),
        ("2026-10-29-demo-prodotto-acme", "2026-10-29-demo-prodotto-acme"),
        ("???", "registrazione"),
    ],
)
def test_names_the_transcriber_creates_have_no_spaces(name, written):
    assert slug(name) == written


def _cpu_settings() -> WhisperSettings:
    return WhisperSettings(
        model_id="large-v3",
        device="cpu",
        compute_type="int8",
        batch_size=8,
        language="it",
        initial_prompt=None,
        vad_onset=0.5,
        vad_offset=0.363,
        vad_chunk_size=30,
        fallback_reason="Nessuna GPU NVIDIA disponibile.",
    )


@pytest.fixture
def fake_pipeline(tmp_path, monkeypatch):
    """
    Replace the engine and recognition, which run models, with fakes that record their calls.

    The engine gives WORDS, STRETCHES and ENGINE_WARNINGS; recognition names its speakers as RECOGNIZED says.
    """
    calls: list[object] = []
    monkeypatch.setattr(diarization, "load_audio", lambda _path: np.zeros(16000 * 95, dtype=np.float32))

    def fake_engine(path: str, *, num_speakers: int | None, step: object) -> EngineResult:
        calls.append(("whisperx", Path(path).suffix, num_speakers))
        return EngineResult(model="large-v3", words=WORDS, stretches=STRETCHES, warnings=ENGINE_WARNINGS)

    def fake_recognize(_path: str, stretches: list[SpeakerStretch]) -> tuple[dict[str, str], dict[str, object]]:
        calls.append(("recognize", stretches))
        return RECOGNIZED, DIAGNOSTICS

    monkeypatch.setattr(diarization, "transcribe_with_whisperx", fake_engine)
    monkeypatch.setattr(diarization, "recognize_speakers", fake_recognize)
    monkeypatch.setattr(runner, "get_whisper_settings", _cpu_settings)
    monkeypatch.setattr(runner, "get_speaker_settings", lambda: SpeakerSettings(anonymous_prefix="ANONYMOUS_"))
    # WhisperX writes the words in the tests that do not choose AssemblyAI.
    monkeypatch.setitem(config.config["transcription"], "engine", "whisperx")
    return calls


def test_run_writes_the_transcript_in_its_folder_and_moves_the_recording(tmp_path, monkeypatch, capsys, fake_pipeline):
    audio = tmp_path / "Registrazione di prova è.M4A"
    audio.write_bytes(b"not decoded: load_audio is faked")
    monkeypatch.setattr("builtins.input", lambda _prompt: pytest.fail("transcribing asks nothing"))

    summary = runner.run(str(audio), speakers=3)

    assert fake_pipeline == [("whisperx", ".wav", 3), ("recognize", STRETCHES)]
    folder = tmp_path / "registrazione-di-prova-e"
    moved = folder / "registrazione-di-prova-e.m4a"
    txt_path = folder / "registrazione-di-prova-e-trascrizione.txt"
    json_path = folder / "registrazione-di-prova-e-trascrizione.json"
    assert not audio.exists() and moved.read_bytes() == b"not decoded: load_audio is faked"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["registrazione-di-prova-e"]
    text = txt_path.read_text(encoding="utf-8")
    assert "[00:01:06] Persona 1: io direi di rimandare" in text
    assert "ATTENZIONE: elaborata su CPU" in text
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert (payload["recording"], payload["file"]) == (str(moved), "registrazione-di-prova-e.m4a")
    assert payload["warnings"] and payload["device"] == "cpu"
    assert payload["speakers"][1]["windows"] == [{"start": 66.0, "end": 76.0}, {"start": 76.123, "end": 79.5}]
    assert text == render_payload_text(payload)
    assert payload["turns"][1]["segments"] == [{"start_sec": 66.0, "end_sec": 80.0, "text": "io direi di rimandare"}]

    assert summary["status"] == "ok"
    assert summary["message"].endswith("Senza nome: Persona 1, Persona 2.")
    assert (summary["transcript_txt"], summary["transcript_json"]) == (str(txt_path), str(json_path))
    assert (summary["folder"], summary["recording"], summary["recording_moved"]) == (str(folder), str(moved), True)
    assert summary["warnings"] == payload["warnings"]
    assert summary["speakers"] == [
        {"label": "Mario Rossi", "recognized": True, "speech_sec": 71.0},
        {"label": "Persona 1", "recognized": False, "speech_sec": 14.0},
        {"label": "Persona 2", "recognized": False, "speech_sec": 4.0},
    ]
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.count("ATTENZIONE: nessuna GPU disponibile, elaboro su CPU") == 2


def test_run_ends_with_who_spoke_longest_first(tmp_path, capsys, fake_pipeline):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio))

    assert "Chi ha parlato: Mario Rossi (1 min), Persona 1 (<1 min), Persona 2 (<1 min)." in summary["message"]
    lines = capsys.readouterr().err.splitlines()
    first = lines.index("Chi ha parlato:")
    assert lines[first + 1 : first + 4] == ["  - Mario Rossi: 1 min", "  - Persona 1: <1 min", "  - Persona 2: <1 min"]
    assert "Se un nome è sbagliato, trascina il file .json su Trascrivi.bat e correggilo." in lines


def test_the_transcript_is_written_from_what_the_engine_gives_and_names_it(tmp_path, monkeypatch, fake_pipeline):
    monkeypatch.setitem(
        globals(),
        "WORDS",
        [
            *_said("A", 0.0, 2.0, "Buongiorno a tutti."),
            *_said("B", 2.5, 4.0, "Ciao Anna, come stai? Allora"),
            *_said("A", 4.0, 4.5, "ok"),
            *_said("B", 4.5, 5.0, "partiamo."),
            *_said("UNATTRIBUTED", 8.0, 9.0, "ecco"),
        ],
    )
    monkeypatch.setitem(globals(), "RECOGNIZED", {"A": "Anna Verdi", "B": "ANONYMOUS_SPEAKER_B"})
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio))

    payload = json.loads(Path(summary["transcript_json"]).read_text(encoding="utf-8"))
    assert (payload["engine"], summary["engine"]) == ("whisperx", "whisperx")
    assert [(turn["speaker"], turn["start_sec"], turn["end_sec"], turn["text"]) for turn in payload["turns"]] == [
        ("Anna Verdi", 0.0, 2.0, "Buongiorno a tutti."),
        ("Persona 1", 2.5, 5.0, "Ciao Anna, come stai? Allora ok partiamo."),
        ("Voce non attribuita", 8.0, 9.0, "ecco"),
    ]
    assert payload["turns"][1]["segments"] == [
        {"start_sec": 2.5, "end_sec": 3.7, "text": "Ciao Anna, come stai?"},
        {"start_sec": 3.7, "end_sec": 5.0, "text": "Allora ok partiamo."},
    ]


def test_the_warnings_of_the_engine_reach_the_transcript(tmp_path, monkeypatch, fake_pipeline):
    monkeypatch.setitem(globals(), "ENGINE_WARNINGS", ["Un tratto non si sente bene: 00:01:06–00:01:20."])
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio))

    payload = json.loads(Path(summary["transcript_json"]).read_text(encoding="utf-8"))
    assert payload["warnings"][1] == "Un tratto non si sente bene: 00:01:06–00:01:20."
    assert summary["warnings"] == payload["warnings"]
    assert Path(summary["transcript_txt"]).read_text(encoding="utf-8") == render_payload_text(payload)


def test_words_no_speaker_could_be_given_are_not_in_who_spoke(tmp_path, monkeypatch, capsys, fake_pipeline):
    monkeypatch.setitem(globals(), "WORDS", WORDS + _said("UNATTRIBUTED", 96.0, 97.0, "ecco"))
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio))

    assert "Voce non attribuita" not in summary["message"]
    lines = capsys.readouterr().err.splitlines()
    first = lines.index("Chi ha parlato:")
    assert lines[first + 4] != "  - Voce non attribuita: <1 min"
    assert not any("Voce non attribuita" in line for line in lines)


def test_run_again_inside_the_transcripts_folder_writes_there(tmp_path, fake_pipeline):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")
    first = runner.run(str(audio))

    again = runner.run(first["recording"])

    folder = tmp_path / "call"
    assert (again["folder"], again["recording"], again["recording_moved"]) == (str(folder), str(folder / "call.mp4"), False)
    assert sorted(path.name for path in folder.iterdir()) == ["call-trascrizione.json", "call-trascrizione.txt", "call.mp4"]


@pytest.mark.parametrize(
    ("folder_on_the_pc", "recording", "written_in"),
    [
        # A recording called like the container's mount still gets a folder of its own.
        ("Registrazioni", "Recording.mp4", "recording"),
        # A recording in a folder of its name, without a transcript, is transcribed there.
        ("call", "call.mp4", "."),
    ],
)
def test_run_judges_the_folder_by_its_name_on_the_pc(tmp_path, monkeypatch, fake_pipeline, folder_on_the_pc, recording, written_in):
    mount = tmp_path / "recording"
    mount.mkdir()
    (mount / recording).write_bytes(b"x")
    monkeypatch.setenv("TRANSCRIBER_HOST_PATHS", f"{mount.as_posix()}=C:\\Utenti\\{folder_on_the_pc}|")

    runner.run(str(mount / recording))

    assert (mount / written_in / f"{Path(recording).stem.lower()}-trascrizione.json").is_file()


def test_run_keeps_the_transcript_of_a_recording_deleted_from_its_folder(tmp_path, fake_pipeline):
    (tmp_path / "call.mp4").write_bytes(b"first")
    runner.run(str(tmp_path / "call.mp4"))
    (tmp_path / "call" / "call.mp4").unlink()
    (tmp_path / "call.mp4").write_bytes(b"second")

    summary = runner.run(str(tmp_path / "call.mp4"))

    assert summary["recording"] == str(tmp_path / "call-2" / "call-2.mp4")
    assert sorted(path.name for path in (tmp_path / "call").iterdir()) == ["call-trascrizione.json", "call-trascrizione.txt"]


def test_run_again_after_a_failed_move_writes_in_the_same_folder(tmp_path, monkeypatch, fake_pipeline):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")
    with monkeypatch.context() as busy:
        busy.setattr(runner.os, "rename", _busy)
        runner.run(str(audio))

    summary = runner.run(str(audio))

    assert summary["recording"] == str(tmp_path / "call" / "call.mp4") and summary["recording_moved"] is True
    assert sorted(path.name for path in tmp_path.iterdir()) == ["call"]


def test_run_again_says_the_recording_is_already_in_its_folder(tmp_path, capsys, fake_pipeline):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")
    first = runner.run(str(audio))
    capsys.readouterr()

    runner.run(first["recording"])

    assert "La registrazione è già nella cartella." in capsys.readouterr().err


def test_run_again_in_a_folder_the_agent_renamed_writes_there(tmp_path, fake_pipeline):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")
    runner.run(str(audio))
    renamed = tmp_path / "2026-10-29-demo-prodotto-acme"
    (tmp_path / "call").rename(renamed)

    again = runner.run(str(renamed / "call.mp4"))

    assert again["transcript_json"] == str(renamed / "call-trascrizione.json")
    assert sorted(path.name for path in tmp_path.iterdir()) == ["2026-10-29-demo-prodotto-acme"]


def test_run_keeps_apart_two_recordings_with_the_same_name(tmp_path, fake_pipeline):
    (tmp_path / "Call.mp4").write_bytes(b"first")
    runner.run(str(tmp_path / "Call.mp4"))
    (tmp_path / "call.mkv").write_bytes(b"second")

    summary = runner.run(str(tmp_path / "call.mkv"))

    assert summary["recording"] == str(tmp_path / "call-2" / "call-2.mkv")
    assert (tmp_path / "call" / "call.mp4").read_bytes() == b"first"


def _busy(_source, _destination):
    raise PermissionError(13, "Permission denied")


def test_run_says_when_the_recording_could_not_move(tmp_path, monkeypatch, capsys, fake_pipeline):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")
    monkeypatch.setattr(runner.os, "rename", _busy)

    summary = runner.run(str(audio))

    assert summary["status"] == "ok" and summary["recording_moved"] is False
    assert audio.exists() and summary["recording"] == str(audio)
    # No copy is left behind: the recording is either moved or where it was.
    assert sorted(path.name for path in (tmp_path / "call").iterdir()) == ["call-trascrizione.json", "call-trascrizione.txt"]
    payload = json.loads((tmp_path / "call" / "call-trascrizione.json").read_text(encoding="utf-8"))
    assert payload["recording"] == str(audio)
    stayed = "La registrazione è rimasta dov'era: non ho potuto spostarla nella cartella (forse è aperta in un altro programma)."
    assert summary["message"].endswith(stayed)
    assert stayed in capsys.readouterr().err


def test_run_reports_paths_as_the_person_sees_them(tmp_path, monkeypatch, fake_pipeline):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")
    monkeypatch.setenv("TRANSCRIBER_HOST_PATHS", f"{tmp_path.as_posix()}=C:\\Registrazioni|")

    summary = runner.run(str(audio))

    assert summary["transcript_json"] == "C:\\Registrazioni\\call\\call-trascrizione.json"
    assert summary["recording"] == "C:\\Registrazioni\\call\\call.mp4"


def test_run_writes_the_folder_in_the_output_folder_and_leaves_the_recording(tmp_path, monkeypatch, capsys, fake_pipeline):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")
    out_dir = tmp_path / "uscita"
    out_dir.mkdir()
    monkeypatch.setenv("TRANSCRIBER_HOST_PATHS", f"{out_dir.as_posix()}=C:\\Trascrizioni|")

    summary = runner.run(str(audio), out_dir=str(out_dir))

    assert audio.exists() and summary["recording_moved"] is False
    assert (out_dir / "call" / "call-trascrizione.json").is_file()
    err = capsys.readouterr().err
    assert "Nella cartella C:\\Trascrizioni\\call trovi 'call-trascrizione.txt' e 'call-trascrizione.json'." in err
    assert "La registrazione è rimasta dov'era." in err


def test_run_explains_gpu_out_of_memory(tmp_path, monkeypatch, capsys, fake_pipeline):
    audio = tmp_path / "call.wav"
    audio.write_bytes(b"x")

    def out_of_memory(_path: str, **_options: object) -> None:
        raise RuntimeError("CUDA failed with error out of memory")

    monkeypatch.setattr(diarization, "transcribe_with_whisperx", out_of_memory)

    summary = runner.run(str(audio))

    assert summary["status"] == "gpu_out_of_memory"
    assert "batch_size" in summary["message"]
    assert "Memoria della GPU esaurita" in capsys.readouterr().err
    assert sorted(path.name for path in tmp_path.iterdir()) == ["call.wav"]


def test_run_explains_a_file_without_readable_audio(tmp_path, monkeypatch, capsys, fake_pipeline):
    document = tmp_path / "Verbale.docx"
    document.write_bytes(b"x")

    def undecodable(path: str) -> None:
        raise RuntimeError(f"Failed to load input audio '{path}'.")

    monkeypatch.setattr(diarization, "load_audio", undecodable)

    summary = runner.run(str(document))

    assert summary["status"] == "unreadable_recording"
    assert "Non riesco a leggere la registrazione 'Verbale.docx'" in summary["message"]
    output = capsys.readouterr()
    assert "Non riesco a leggere la registrazione 'Verbale.docx'" in output.err
    assert "Traceback" not in output.out + output.err
    assert fake_pipeline == []


def test_run_reports_a_missing_file(tmp_path, capsys):
    summary = runner.run(str(tmp_path / "manca.m4a"))

    assert summary["status"] == "file_not_found"
    assert "File non trovato" in capsys.readouterr().err


KEY = "invented-key-0123456789"
# An answer of AssemblyAI's, invented: times in milliseconds, speakers "A", "B"..., a word given to nobody.
ANSWER = {
    "id": "t-1",
    "status": "completed",
    "audio_duration": 95,
    "words": [
        {"text": "Buongiorno", "start": 0, "end": 600, "speaker": "A"},
        {"text": "a", "start": 600, "end": 800, "speaker": "A"},
        {"text": "tutti.", "start": 800, "end": 2000, "speaker": "A"},
        {"text": "Ciao", "start": 2500, "end": 3000, "speaker": "B"},
        {"text": "Mario.", "start": 3000, "end": 4000, "speaker": "B"},
        {"text": "ecco", "start": 8000, "end": 9000, "speaker": None},
    ],
    "utterances": [
        {"speaker": "A", "start": 0, "end": 2000, "text": "Buongiorno a tutti."},
        {"speaker": "B", "start": 2500, "end": 4000, "text": "Ciao Mario."},
    ],
}


class _Answer:
    def __init__(self, body: dict[str, object]):
        self._body = json.dumps(body).encode("utf-8")

    def __enter__(self) -> "_Answer":
        return self

    def __exit__(self, *_exc: object) -> None:
        pass

    def read(self) -> bytes:
        return self._body


class FakeAssemblyAI:
    """
    AssemblyAI's service, invented: it keeps every request it gets and answers with ANSWER.

    Each request is (method, URL, headers, body), the body as bytes for an upload and as JSON otherwise.
    """

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str], object]] = []
        # Called as the upload arrives, before it is kept.
        self.on_upload: Callable[[], None] = lambda: None
        # How a call such as "POST /v2/upload" fails instead of being answered: an exception to raise, or an
        # HTTP status and the body AssemblyAI answers with.
        self.failures: dict[str, BaseException | tuple[int, dict[str, object]]] = {}

    def __call__(self, request, timeout: float) -> _Answer:
        if request.full_url.endswith("/v2/upload"):
            self.on_upload()
        data = request.data.read() if hasattr(request.data, "read") else request.data
        body = data if request.full_url.endswith("/v2/upload") or data is None else json.loads(data)
        self.requests.append((request.get_method(), request.full_url, dict(request.header_items()), body))
        path = request.full_url.split(".com", 1)[1]
        failure = self.failures.get(f"{request.get_method()} {path}")
        if isinstance(failure, BaseException):
            raise failure
        if failure:
            status, said = failure
            raise urllib.error.HTTPError(request.full_url, status, "", {}, io.BytesIO(json.dumps(said).encode()))
        if path == "/v2/upload":
            return _Answer({"upload_url": "https://api.eu.assemblyai.com/v2/upload/u-1"})
        if (request.get_method(), path) == ("POST", "/v2/transcript"):
            return _Answer({"id": "t-1", "status": "queued"})
        return _Answer(ANSWER)

    def calls(self) -> list[tuple[str, str]]:
        return [(method, url) for method, url, _headers, _body in self.requests]


@pytest.fixture
def assemblyai_service(monkeypatch, fake_pipeline):
    service = FakeAssemblyAI()
    monkeypatch.setenv("ASSEMBLYAI_API_KEY", KEY)
    monkeypatch.setattr("urllib.request.urlopen", service)
    monkeypatch.setitem(globals(), "RECOGNIZED", {"SPEAKER_A": "Mario Rossi", "SPEAKER_B": "ANONYMOUS_SPEAKER_B"})
    return service


def test_assemblyai_writes_the_words_and_recognition_names_its_speakers(tmp_path, fake_pipeline, assemblyai_service):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="assemblyai")

    assert fake_pipeline == [("recognize", [SpeakerStretch("SPEAKER_A", 0.0, 2.0), SpeakerStretch("SPEAKER_B", 2.5, 4.0)])]
    payload = json.loads(Path(summary["transcript_json"]).read_text(encoding="utf-8"))
    assert [(turn["speaker"], turn["start_sec"], turn["end_sec"], turn["text"]) for turn in payload["turns"]] == [
        ("Mario Rossi", 0.0, 2.0, "Buongiorno a tutti."),
        ("Persona 1", 2.5, 4.0, "Ciao Mario."),
        ("Voce non attribuita", 8.0, 9.0, "ecco"),
    ]
    assert (payload["engine"], summary["engine"]) == ("assemblyai", "assemblyai")


def test_assemblyai_is_reached_on_its_european_endpoint_and_forgets_the_recording_once_answered(
    tmp_path, assemblyai_service
):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    runner.run(str(audio), engine="assemblyai")

    assert assemblyai_service.calls() == [
        ("POST", "https://api.eu.assemblyai.com/v2/upload"),
        ("POST", "https://api.eu.assemblyai.com/v2/transcript"),
        ("GET", "https://api.eu.assemblyai.com/v2/transcript/t-1"),
        ("DELETE", "https://api.eu.assemblyai.com/v2/transcript/t-1"),
    ]
    assert assemblyai_service.requests[1][3]["audio_url"] == "https://api.eu.assemblyai.com/v2/upload/u-1"


def test_assemblyai_forgets_the_recording_even_when_it_cannot_transcribe_it(tmp_path, monkeypatch, assemblyai_service):
    monkeypatch.setitem(globals(), "ANSWER", {"id": "t-1", "status": "error", "error": "Audio too short"})
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="assemblyai")

    assert (summary["status"], summary["message"]) == (
        "assemblyai_transcription_failed",
        "AssemblyAI non è riuscita a trascrivere la registrazione (AssemblyAI dice: «Audio too short»). "
        "Riprova più tardi. Ho cancellato su AssemblyAI il suono inviato. " + ON_THE_PC,
    )
    assert assemblyai_service.calls()[-1] == ("DELETE", "https://api.eu.assemblyai.com/v2/transcript/t-1")
    assert sorted(path.name for path in tmp_path.iterdir()) == ["call.mp4"]


def test_the_number_of_speakers_the_person_gives_reaches_assemblyai(tmp_path, assemblyai_service):
    (tmp_path / "a.mp4").write_bytes(b"x")
    (tmp_path / "b.mp4").write_bytes(b"x")

    runner.run(str(tmp_path / "a.mp4"), speakers=3, engine="assemblyai")
    runner.run(str(tmp_path / "b.mp4"), engine="assemblyai")

    asked = [body for method, url, _headers, body in assemblyai_service.requests if url.endswith("/v2/transcript")]
    assert asked == [
        {
            "audio_url": "https://api.eu.assemblyai.com/v2/upload/u-1",
            "speech_models": ["universal-3-5-pro"],
            "language_code": "it",
            "speaker_labels": True,
            "speakers_expected": 3,
        },
        {
            "audio_url": "https://api.eu.assemblyai.com/v2/upload/u-1",
            "speech_models": ["universal-3-5-pro"],
            "language_code": "it",
            "speaker_labels": True,
        },
    ]


def test_without_a_key_assemblyai_stops_before_sending_anything_and_asks_for_it(
    tmp_path, monkeypatch, capsys, fake_pipeline, assemblyai_service
):
    monkeypatch.delenv("ASSEMBLYAI_API_KEY")
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="assemblyai")

    assert summary["status"] == "assemblyai_key_missing"
    assert summary["message"].startswith("Manca la chiave di AssemblyAI.")
    assert "ASSEMBLYAI_API_KEY=" in summary["message"] and ".env" in summary["message"]
    assert assemblyai_service.requests == [] and fake_pipeline == []
    assert sorted(path.name for path in tmp_path.iterdir()) == ["call.mp4"]
    assert "Manca la chiave di AssemblyAI." in capsys.readouterr().err


def test_the_person_is_told_before_the_sound_goes_to_assemblyai_and_hears_nothing_of_a_gpu(
    tmp_path, capsys, assemblyai_service
):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")
    before_upload: list[str] = []
    assemblyai_service.on_upload = lambda: before_upload.append(capsys.readouterr().err)

    summary = runner.run(str(audio), engine="assemblyai")

    assert "Invio del suono della registrazione ad AssemblyAI..." in before_upload[0].splitlines()[-1]
    everything = before_upload[0] + capsys.readouterr().err
    assert "GPU" not in everything and "CPU" not in everything
    payload = json.loads(Path(summary["transcript_json"]).read_text(encoding="utf-8"))
    assert payload["warnings"] == summary["warnings"] == []
    assert "ATTENZIONE" not in Path(summary["transcript_txt"]).read_text(encoding="utf-8")


def test_the_transcript_names_the_engine_and_the_model_that_wrote_it(tmp_path, assemblyai_service):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="assemblyai")

    payload = json.loads(Path(summary["transcript_json"]).read_text(encoding="utf-8"))
    assert (payload["engine"], payload["model"]) == ("assemblyai", "universal-3-5-pro")
    assert (summary["engine"], summary["model"]) == ("assemblyai", "universal-3-5-pro")
    text = Path(summary["transcript_txt"]).read_text(encoding="utf-8")
    assert text.splitlines()[2] == "Motore di trascrizione: AssemblyAI, modello universal-3-5-pro"


def test_only_the_sound_of_a_video_is_uploaded_without_its_name_or_tags(tmp_path, monkeypatch, assemblyai_service):
    video = tmp_path / "Riunione riservata.mp4"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=5",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-metadata", "title=Bilancio segreto",
         "-metadata", "artist=Mario Rossi", "-shortest", str(video)],
        check=True,
    )
    monkeypatch.setattr(diarization, "load_audio", whisperx.load_audio)

    runner.run(str(video), engine="assemblyai")

    method, _url, headers, sound = assemblyai_service.requests[0]
    assert (method, headers["Content-type"]) == ("POST", "application/octet-stream")
    assert not any("Riunione" in value or "riservata" in value for value in headers.values())
    uploaded = tmp_path / "uploaded.bin"
    uploaded.write_bytes(sound)
    probed = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(uploaded)],
            check=True, capture_output=True, text=True,
        ).stdout
    )
    assert [(stream["codec_type"], stream["channels"]) for stream in probed["streams"]] == [("audio", 1)]
    # The one tag left names the program that wrote the FLAC file, not anything of the recording.
    assert probed["format"].get("tags", {}).keys() <= {"encoder"}
    assert all("tags" not in stream for stream in probed["streams"])
    assert b"Bilancio" not in sound and b"Mario" not in sound and b"Riunione" not in sound


@pytest.mark.parametrize("refused", [False, True])
def test_the_key_goes_only_to_assemblyai_and_the_working_files_go_when_the_run_ends(
    tmp_path, monkeypatch, capsys, caplog, assemblyai_service, refused
):
    work = tmp_path / "lavoro"
    work.mkdir()
    monkeypatch.setattr(runner.tempfile, "tempdir", str(work))
    if refused:
        assemblyai_service.failures["POST /v2/upload"] = (401, {"error": "Authentication error, API token missing/invalid"})
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    with caplog.at_level(logging.DEBUG):
        summary = runner.run(str(audio), engine="assemblyai")

    assert summary["status"] == ("assemblyai_key_refused" if refused else "ok")
    assert all(headers["Authorization"] == KEY for _method, _url, headers, _body in assemblyai_service.requests)
    output = capsys.readouterr()
    written = "".join(path.read_text(encoding="utf-8") for path in tmp_path.rglob("*-trascrizione.*"))
    assert KEY not in output.out + output.err + caplog.text + json.dumps(summary) + written
    assert list(work.iterdir()) == []


def test_the_setting_chooses_the_engine_and_one_run_can_choose_another(
    tmp_path, monkeypatch, fake_pipeline, assemblyai_service
):
    monkeypatch.setitem(config.config["transcription"], "engine", "assemblyai")
    (tmp_path / "a.mp4").write_bytes(b"x")
    (tmp_path / "b.mp4").write_bytes(b"x")

    by_setting = runner.run(str(tmp_path / "a.mp4"))
    monkeypatch.delenv("ASSEMBLYAI_API_KEY")
    chosen = runner.run(str(tmp_path / "b.mp4"), engine="whisperx")

    assert (by_setting["engine"], chosen["engine"], chosen["status"]) == ("assemblyai", "whisperx", "ok")
    assert len(assemblyai_service.requests) == 4
    assert [call[0] for call in fake_pipeline] == ["recognize", "whisperx", "recognize"]


# How every message of a failed AssemblyAI run ends: how to transcribe that recording on the PC instead.
ON_THE_PC = (
    "Per trascriverla sul PC, con WhisperX, aggiungi --engine whisperx al comando, oppure scrivi "
    "engine = whisperx sotto la riga [transcription] in trascrittore.ini, accanto a Trascrivi.bat."
)


def test_a_refused_key_stops_the_run_and_says_where_the_key_is(tmp_path, capsys, assemblyai_service):
    assemblyai_service.failures["POST /v2/upload"] = (401, {"error": "Authentication error, API token missing/invalid"})
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="assemblyai")

    assert summary == {
        "command": "transcribe",
        "status": "assemblyai_key_refused",
        "message": (
            "AssemblyAI ha rifiutato la chiave. Controlla che sia giusta nel file "
            f"{PROJECT_ROOT / '.env'}, nella riga ASSEMBLYAI_API_KEY=, e riprova. {ON_THE_PC}"
        ),
    }
    assert sorted(path.name for path in tmp_path.iterdir()) == ["call.mp4"]
    assert summary["message"] in capsys.readouterr().err


def test_without_a_connection_the_run_stops_and_says_to_check_it(tmp_path, assemblyai_service):
    assemblyai_service.failures["POST /v2/upload"] = urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed"))
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="assemblyai")

    assert (summary["status"], summary["message"]) == (
        "assemblyai_unreachable",
        f"Non riesco a raggiungere AssemblyAI: controlla che il PC sia connesso a internet e riprova. {ON_THE_PC}",
    )


@pytest.mark.parametrize(
    "broken",
    [
        urllib.error.URLError(ConnectionResetError(10054, "connection reset by peer")),
        http.client.RemoteDisconnected("Remote end closed connection without response"),
    ],
)
def test_an_upload_that_breaks_off_stops_the_run_and_says_to_try_again(tmp_path, assemblyai_service, broken):
    assemblyai_service.failures["POST /v2/upload"] = broken
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="assemblyai")

    assert (summary["status"], summary["message"]) == (
        "assemblyai_upload_failed",
        "L'invio del suono ad AssemblyAI si è interrotto a metà: controlla la connessione a internet e riprova. "
        + ON_THE_PC,
    )
    assert assemblyai_service.calls() == [("POST", "https://api.eu.assemblyai.com/v2/upload")]


@pytest.mark.parametrize(
    "refusal",
    [
        (400, "Your current account balance is negative. Please top up to continue using the API."),
        (429, "Too many requests"),
    ],
)
def test_an_account_without_credit_or_over_a_limit_stops_the_run_and_says_what_stayed(
    tmp_path, assemblyai_service, refusal
):
    status, said = refusal
    assemblyai_service.failures["POST /v2/transcript"] = (status, {"error": said})
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="assemblyai")

    assert (summary["status"], summary["message"]) == (
        "assemblyai_limit_reached",
        "AssemblyAI non accetta altre trascrizioni: l'account ha finito il credito o ha raggiunto un limite "
        f"(AssemblyAI dice: «{said}»). Ricarica l'account di AssemblyAI, o aspetta qualche minuto se è un limite, "
        "e riprova. Il suono inviato resta su AssemblyAI fino a 48 ore: AssemblyAI lo cancella solo insieme alla "
        f"sua trascrizione, che non è stata fatta. {ON_THE_PC}",
    )


def test_an_answer_that_does_not_arrive_in_an_hour_stops_the_run_and_forgets_the_recording(
    tmp_path, monkeypatch, assemblyai_service
):
    monkeypatch.setitem(globals(), "ANSWER", {"id": "t-1", "status": "processing"})
    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="assemblyai")

    assert (summary["status"], summary["message"]) == (
        "assemblyai_timeout",
        "AssemblyAI non ha dato la trascrizione entro 60 minuti. Riprova più tardi. "
        "Ho cancellato su AssemblyAI il suono inviato. " + ON_THE_PC,
    )
    assert 3600 <= clock[0] < 3610
    assert assemblyai_service.calls()[-1] == ("DELETE", "https://api.eu.assemblyai.com/v2/transcript/t-1")


@pytest.fixture
def both_engines(monkeypatch, assemblyai_service):
    """
    Both engines faked: AssemblyAI answers ANSWER, WhisperX gives WORDS, and recognition knows the speakers of both.
    """
    monkeypatch.setitem(
        globals(),
        "RECOGNIZED",
        {**RECOGNIZED, "SPEAKER_00": "Mario Rossi", "SPEAKER_03": "ANONYMOUS_SPEAKER_03", "SPEAKER_01": "ANONYMOUS_SPEAKER_01"},
    )
    return assemblyai_service


def _transcript(path: Path) -> tuple[dict[str, object], str]:
    return json.loads(path.with_suffix(".json").read_text(encoding="utf-8")), path.with_suffix(".txt").read_text(encoding="utf-8")


def test_both_engines_leave_their_transcripts_side_by_side_in_the_recordings_folder(
    tmp_path, monkeypatch, fake_pipeline, both_engines
):
    decoded: list[str] = []
    monkeypatch.setattr(diarization, "load_audio", lambda path: decoded.append(path) or np.zeros(16000 * 95, dtype=np.float32))
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="both")

    assert summary["status"] == "ok"
    assert decoded == [str(audio)]
    folder = tmp_path / "call"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["call"]
    assert sorted(path.name for path in folder.iterdir()) == [
        "call-trascrizione.json",
        "call-trascrizione.txt",
        "call-whisperx-trascrizione.json",
        "call-whisperx-trascrizione.txt",
        "call.mp4",
    ]
    assert fake_pipeline == [
        ("recognize", [SpeakerStretch("SPEAKER_A", 0.0, 2.0), SpeakerStretch("SPEAKER_B", 2.5, 4.0)]),
        ("whisperx", ".wav", None),
        ("recognize", STRETCHES),
    ]
    assemblyai, assemblyai_text = _transcript(folder / "call-trascrizione.txt")
    assert (assemblyai["engine"], assemblyai["model"], assemblyai["recording"]) == (
        "assemblyai", "universal-3-5-pro", str(folder / "call.mp4")
    )
    assert [(turn["speaker"], turn["text"]) for turn in assemblyai["turns"]] == [
        ("Mario Rossi", "Buongiorno a tutti."),
        ("Persona 1", "Ciao Mario."),
        ("Voce non attribuita", "ecco"),
    ]
    assert assemblyai_text.splitlines()[2] == "Motore di trascrizione: AssemblyAI, modello universal-3-5-pro"
    whisperx_, whisperx_text = _transcript(folder / "call-whisperx-trascrizione.txt")
    assert (whisperx_["engine"], whisperx_["model"], whisperx_["recording"]) == (
        "whisperx", "large-v3", str(folder / "call.mp4")
    )
    assert [(turn["speaker"], turn["text"]) for turn in whisperx_["turns"]] == [
        ("Mario Rossi", "buongiorno a tutti partiamo dal budget"),
        ("Persona 1", "io direi di rimandare"),
        ("Mario Rossi", "va bene"),
        ("Persona 2", "sono d'accordo con la proposta di rimandare tutto"),
    ]
    assert whisperx_text.splitlines()[2] == "Motore di trascrizione: WhisperX, modello large-v3"
    # Only WhisperX ran on the CPU.
    assert assemblyai["warnings"] == [] and whisperx_["warnings"][0].startswith("Elaborata su CPU")


def test_the_summary_and_the_closing_lines_give_both_transcripts(tmp_path, capsys, both_engines):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="both")

    folder = tmp_path / "call"
    assert (summary["status"], summary["folder"], summary["recording"], summary["recording_moved"]) == (
        "ok", str(folder), str(folder / "call.mp4"), True
    )
    assert [
        (transcript["engine"], transcript["status"], transcript["model"], transcript["transcript_txt"], transcript["transcript_json"])
        for transcript in summary["transcripts"]
    ] == [
        ("assemblyai", "ok", "universal-3-5-pro", str(folder / "call-trascrizione.txt"), str(folder / "call-trascrizione.json")),
        ("whisperx", "ok", "large-v3", str(folder / "call-whisperx-trascrizione.txt"), str(folder / "call-whisperx-trascrizione.json")),
    ]
    assert summary["transcripts"][0]["speakers"] == [
        {"label": "Mario Rossi", "recognized": True, "speech_sec": 2.0},
        {"label": "Persona 1", "recognized": False, "speech_sec": 1.5},
        {"label": "Voce non attribuita", "recognized": False, "speech_sec": 1.0},
    ]
    assert summary["transcripts"][1]["warnings"][0].startswith("Elaborata su CPU")
    opening, _, rest = summary["message"].partition("s. ")
    assert opening.startswith("Trascrizione completata in ")
    assert rest == (
        "Nella trascrizione di AssemblyAI, chi ha parlato: Mario Rossi (<1 min), Persona 1 (<1 min). Senza nome: Persona 1."
        " Nella trascrizione di WhisperX, chi ha parlato: Mario Rossi (1 min), Persona 1 (<1 min), Persona 2 (<1 min)."
        " Senza nome: Persona 1, Persona 2."
    )
    lines = capsys.readouterr().err.splitlines()
    first = lines.index("Chi ha parlato, nella trascrizione di AssemblyAI:")
    assert lines[first : first + 12] == [
        "Chi ha parlato, nella trascrizione di AssemblyAI:",
        "  - Mario Rossi: <1 min",
        "  - Persona 1: <1 min",
        "Chi ha parlato, nella trascrizione di WhisperX:",
        "  - Mario Rossi: 1 min",
        "  - Persona 1: <1 min",
        "  - Persona 2: <1 min",
        "Se un nome è sbagliato, trascina il file .json su Trascrivi.bat e correggilo.",
        f"Nella cartella {folder} trovi le trascrizioni:",
        "  - di AssemblyAI, 'call-trascrizione.txt' e 'call-trascrizione.json';",
        "  - di WhisperX, 'call-whisperx-trascrizione.txt' e 'call-whisperx-trascrizione.json'.",
        "Ho spostato lì anche la registrazione, come 'call.mp4'.",
    ]


def test_when_assemblyai_fails_whisperxs_transcript_is_still_written_and_the_summary_says_why(
    tmp_path, monkeypatch, capsys, both_engines
):
    monkeypatch.setitem(globals(), "ANSWER", {"id": "t-1", "status": "error", "error": "Audio too short"})
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="both")

    folder = tmp_path / "call"
    assert sorted(path.name for path in folder.iterdir()) == [
        "call-whisperx-trascrizione.json",
        "call-whisperx-trascrizione.txt",
        "call.mp4",
    ]
    failed = (
        "AssemblyAI non è riuscita a trascrivere la registrazione (AssemblyAI dice: «Audio too short»). "
        "Riprova più tardi. Ho cancellato su AssemblyAI il suono inviato."
    )
    assert (summary["status"], summary["recording_moved"]) == ("ok", True)
    assert summary["transcripts"][0] == {"engine": "assemblyai", "status": "assemblyai_transcription_failed", "message": failed}
    assert (summary["transcripts"][1]["engine"], summary["transcripts"][1]["status"]) == ("whisperx", "ok")
    assert summary["transcripts"][1]["transcript_json"] == str(folder / "call-whisperx-trascrizione.json")
    assert failed in summary["message"]
    lines = capsys.readouterr().err.splitlines()
    assert failed in lines
    first = lines.index(f"Nella cartella {folder} trovi le trascrizioni:")
    assert lines[first + 1] == "  - di WhisperX, 'call-whisperx-trascrizione.txt' e 'call-whisperx-trascrizione.json'."


def test_when_both_engines_fail_nothing_is_written_and_the_summary_says_why_each_failed(
    tmp_path, monkeypatch, both_engines
):
    monkeypatch.setitem(globals(), "ANSWER", {"id": "t-1", "status": "error", "error": "Audio too short"})

    def broken(_path: str, **_options: object) -> None:
        raise RuntimeError("alignment model missing")

    monkeypatch.setattr(diarization, "transcribe_with_whisperx", broken)
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="both")

    assert summary["status"] == "error"
    assert summary["message"] == (
        "AssemblyAI non è riuscita a trascrivere la registrazione (AssemblyAI dice: «Audio too short»). "
        "Riprova più tardi. Ho cancellato su AssemblyAI il suono inviato. "
        "La trascrizione con WhisperX non è riuscita (RuntimeError: alignment model missing)."
    )
    assert sorted(path.name for path in tmp_path.iterdir()) == ["call.mp4"]


def test_transcribing_again_in_its_folder_replaces_both_transcripts(tmp_path, monkeypatch, both_engines):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")
    runner.run(str(audio), engine="both")
    monkeypatch.setitem(globals(), "WORDS", _said("SPEAKER_00", 0.0, 1.0, "di nuovo"))
    monkeypatch.setitem(globals(), "ANSWER", {**ANSWER, "words": [{"text": "ancora", "start": 0, "end": 900, "speaker": "A"}]})
    folder = tmp_path / "call"

    summary = runner.run(str(folder / "call.mp4"), engine="both")

    assert summary["status"] == "ok"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["call"]
    assert sorted(path.name for path in folder.iterdir()) == [
        "call-trascrizione.json",
        "call-trascrizione.txt",
        "call-whisperx-trascrizione.json",
        "call-whisperx-trascrizione.txt",
        "call.mp4",
    ]
    assemblyai, assemblyai_text = _transcript(folder / "call-trascrizione.txt")
    whisperx_, whisperx_text = _transcript(folder / "call-whisperx-trascrizione.txt")
    assert [turn["text"] for turn in assemblyai["turns"]] == ["ancora"]
    assert [turn["text"] for turn in whisperx_["turns"]] == ["di nuovo"]
    assert "ancora" in assemblyai_text and "di nuovo" in whisperx_text


def test_without_a_key_both_engines_stop_before_either_starts(tmp_path, monkeypatch, fake_pipeline, both_engines):
    monkeypatch.delenv("ASSEMBLYAI_API_KEY")
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")

    summary = runner.run(str(audio), engine="both")

    assert summary["status"] == "assemblyai_key_missing"
    assert both_engines.requests == [] and fake_pipeline == []
    assert sorted(path.name for path in tmp_path.iterdir()) == ["call.mp4"]


def test_transcribing_again_in_a_renamed_folder_with_only_whisperxs_transcript_writes_there(
    tmp_path, monkeypatch, both_engines
):
    audio = tmp_path / "call.mp4"
    audio.write_bytes(b"x")
    with monkeypatch.context() as failing:
        failing.setitem(globals(), "ANSWER", {"id": "t-1", "status": "error", "error": "Audio too short"})
        runner.run(str(audio), engine="both")
    renamed = tmp_path / "2026-10-29-demo-prodotto-acme"
    (tmp_path / "call").rename(renamed)

    summary = runner.run(str(renamed / "call.mp4"), engine="both")

    assert (summary["status"], summary["folder"], summary["recording_moved"]) == ("ok", str(renamed), False)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["2026-10-29-demo-prodotto-acme"]
    assert sorted(path.name for path in renamed.iterdir()) == [
        "call-trascrizione.json",
        "call-trascrizione.txt",
        "call-whisperx-trascrizione.json",
        "call-whisperx-trascrizione.txt",
        "call.mp4",
    ]
