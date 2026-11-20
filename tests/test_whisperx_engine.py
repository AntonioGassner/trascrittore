from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest

import src.asr.diarization as diarization
from src.asr.engine import SpeakerStretch, SpokenWord


AUDIO = np.zeros(16000 * 10, dtype=np.float32)


def _word(word: str, start: float, end: float, speaker: str) -> dict[str, object]:
    return {"word": word, "start": start, "end": end, "speaker": speaker}


# What whisperX gives once the voices are told apart: words with times and speakers, a word it could not
# time, and a Whisper segment it could not align, which keeps its text and times without words.
DIARIZED = {
    "segments": [
        {
            "start": 0.0,
            "end": 1.5,
            "speaker": "SPEAKER_00",
            "text": "Siamo in 3.",
            "words": [
                _word("Siamo", 0.0, 0.4, "SPEAKER_00"),
                _word("in", 0.5, 0.7, "SPEAKER_00"),
                {"word": "3."},
            ],
        },
        {"start": 2.0, "end": 5.5, "speaker": "SPEAKER_01", "text": " Nel 2026,  forse.", "words": []},
    ]
}
SPEAKERS = pd.DataFrame(
    [
        {"start": 0.0, "end": 1.5, "speaker": "SPEAKER_00"},
        {"start": 2.0, "end": 5.5, "speaker": "SPEAKER_01"},
    ]
)


@pytest.fixture
def fake_models(monkeypatch):
    """
    Replace the steps that run WhisperX's models; `repetition_loops` sets the windows Whisper looped in.
    """
    found: dict[str, Any] = {"repetition_loops": [], "diarized": DIARIZED}
    monkeypatch.setattr(diarization, "load_audio", lambda _path: AUDIO)
    monkeypatch.setattr(
        diarization,
        "transcribe",
        lambda audio: {"segments": [], "language": "it", "repetition_loops": found["repetition_loops"]},
    )
    monkeypatch.setattr(diarization, "align", lambda audio, transcription: {"segments": []})

    def run_diarization(audio, aligned_result, num_speakers=None):
        found["num_speakers"] = num_speakers
        return found["diarized"], SPEAKERS

    monkeypatch.setattr(diarization, "run_diarization", run_diarization)
    return found


def _transcribe(num_speakers: int | None = None, steps: list[str] | None = None):
    def step(title, fn, *args, **kwargs):
        if steps is not None:
            steps.append(title)
        return fn(*args, **kwargs)

    return diarization.transcribe_with_whisperx("call.wav", num_speakers=num_speakers, step=step)


def test_whisperx_gives_its_words_with_times_and_speakers_and_each_speakers_stretches(fake_models):
    steps: list[str] = []

    result = _transcribe(num_speakers=2, steps=steps)

    assert steps == ["Trascrizione del parlato", "Allineamento delle parole", "Separazione delle voci"]
    assert result.model == "large-v3"
    assert fake_models["num_speakers"] == 2
    assert result.words == [
        SpokenWord("Siamo", 0.0, 0.4, "SPEAKER_00"),
        SpokenWord("in", 0.5, 0.7, "SPEAKER_00"),
        # A word whisperX could not time follows the one before it.
        SpokenWord("3.", 0.7, 0.7, "SPEAKER_00"),
        SpokenWord("Nel 2026, forse.", 2.0, 5.5, "SPEAKER_01"),
    ]
    assert result.stretches == [SpeakerStretch("SPEAKER_00", 0.0, 1.5), SpeakerStretch("SPEAKER_01", 2.0, 5.5)]


def test_whisperx_warns_about_loops_it_could_not_undo_and_speech_it_could_not_align(fake_models):
    fake_models["repetition_loops"] = [{"start_sec": 381.2, "end_sec": 418.0}, {"start_sec": 3725.0, "end_sec": 3731.0}]

    result = _transcribe()

    assert result.warnings == [
        "In alcuni tratti la trascrizione si è inceppata ripetendo le stesse sillabe, "
        "e lì può mancare del parlato: 00:06:21–00:06:58, 01:02:05–01:02:11.",
        "In alcuni tratti il parlato non si è potuto allineare parola per parola, "
        "e orari e chi parla sono approssimativi: 00:00:02–00:00:05.",
    ]


def test_whisperx_has_no_warnings_when_every_word_is_aligned_and_nothing_loops(fake_models):
    fake_models["diarized"] = {"segments": DIARIZED["segments"][:1]}

    assert _transcribe().warnings == []
