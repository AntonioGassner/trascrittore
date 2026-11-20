"""
AssemblyAI as a transcription engine: the sound of a recording goes to its European endpoint, and its answer
comes back as the words and stretches that recognition works from.

The calls follow AssemblyAI's API reference as read on 2026-11-13. The key is never printed: errors carry
only AssemblyAI's own text.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from src.asr.engine import EngineResult, SpeakerStretch, SpokenWord


# Sound and transcripts sent here are processed in the European Union; every call must use the same region.
BASE_URL = "https://api.eu.assemblyai.com"
KEY_NAME = "ASSEMBLYAI_API_KEY"
MODEL = "universal-3-5-pro"
LANGUAGE = "it"
COMPLETED, FAILED = "completed", "error"
# Polling one transcript is limited to 60 requests a minute.
_POLL_SEC = 5.0
_TIMEOUT_SEC = 120.0
_UPLOAD_TIMEOUT_SEC = 3600.0
# The transcriber works on a 16 kHz mono copy of the recording, and AssemblyAI converts what it gets to 16 kHz.
_SOUND_RATE = 16000
# AssemblyAI calls its speakers "A", "B"...: with this in front they read like WhisperX's.
_SPEAKER_PREFIX = "SPEAKER_"
_UNATTRIBUTED = "UNATTRIBUTED"


class AssemblyAIError(RuntimeError):
    """AssemblyAI refused a call or could not be reached."""


class TranscriptionFailed(AssemblyAIError):
    """AssemblyAI took the sound and could not transcribe it."""


def read_key() -> str | None:
    """Return the AssemblyAI key from the environment, where the command line loads `.env`, or None."""
    return os.getenv(KEY_NAME, "").strip() or None


def _call(method: str, path: str, key: str, *, data: Any = None, headers: dict[str, str] | None = None,
          timeout: float = _TIMEOUT_SEC) -> bytes:
    request = urllib.request.Request(
        f"{BASE_URL}{path}", data=data, method=method, headers={"Authorization": key, **(headers or {})}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        said = exc.read().decode("utf-8", errors="replace")[:500]
        raise AssemblyAIError(f"AssemblyAI answered {exc.code} to {method} {path}: {said}") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise AssemblyAIError(f"AssemblyAI could not be reached for {method} {path}: {exc}") from None


def _sound(recording_path: str) -> Path:
    """
    Extract the recording's sound as one mono FLAC file beside it, without the tags of the file it comes
    from: the picture of a video and whatever the tags say never leave the PC.
    """
    source = Path(recording_path)
    sound = source.with_name(f"{source.stem}.flac")
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(source),
         "-vn", "-map_metadata", "-1", "-map_chapters", "-1", "-ac", "1", "-ar", str(_SOUND_RATE), str(sound)],
        check=True,
    )
    return sound


def _upload(sound: Path, key: str) -> str:
    """
    Upload a sound file as bare bytes, without its name, and return the address AssemblyAI gives it.
    """
    with sound.open("rb") as body:
        answer = _call(
            "POST",
            "/v2/upload",
            key,
            data=body,
            headers={"Content-Type": "application/octet-stream", "Content-Length": str(sound.stat().st_size)},
            timeout=_UPLOAD_TIMEOUT_SEC,
        )
    return json.loads(answer)["upload_url"]


def _submit(upload_url: str, key: str, num_speakers: int | None) -> str:
    """
    Ask for the transcription of an uploaded sound file; return the transcript's id.
    """
    body: dict[str, Any] = {
        "audio_url": upload_url,
        "speech_models": [MODEL],
        "language_code": LANGUAGE,
        "speaker_labels": True,
    }
    if num_speakers is not None:
        body["speakers_expected"] = num_speakers
    answer = _call(
        "POST",
        "/v2/transcript",
        key,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    return json.loads(answer)["id"]


def _send(sound: Path, key: str, num_speakers: int | None) -> str:
    return _submit(_upload(sound, key), key, num_speakers)


def _wait(transcript_id: str, key: str) -> dict[str, Any]:
    """
    Wait until the transcription ends and return AssemblyAI's answer.
    """
    while True:
        answer = json.loads(_call("GET", f"/v2/transcript/{transcript_id}", key))
        if answer["status"] == COMPLETED:
            return answer
        if answer["status"] == FAILED:
            raise TranscriptionFailed(f"AssemblyAI failed the transcription: {answer.get('error')}")
        time.sleep(_POLL_SEC)


def _delete(transcript_id: str, key: str) -> None:
    """
    Delete a transcript from AssemblyAI, which deletes the uploaded sound file with it.
    """
    _call("DELETE", f"/v2/transcript/{transcript_id}", key)


def _speaker(item: dict[str, Any]) -> str:
    return f"{_SPEAKER_PREFIX}{item['speaker']}" if item.get("speaker") else _UNATTRIBUTED


def _words(answer: dict[str, Any]) -> list[SpokenWord]:
    return [
        SpokenWord(item["text"].strip(), item["start"] / 1000, item["end"] / 1000, _speaker(item))
        for item in answer.get("words") or []
        if (item.get("text") or "").strip()
    ]


def _stretches(answer: dict[str, Any]) -> list[SpeakerStretch]:
    return [
        SpeakerStretch(_speaker(utterance), utterance["start"] / 1000, utterance["end"] / 1000)
        for utterance in answer.get("utterances") or []
        if utterance.get("speaker")
    ]


def transcribe_with_assemblyai(
    recording_path: str, *, num_speakers: int | None, key: str, step: Callable[..., Any]
) -> EngineResult:
    """
    Write the words of a recording with AssemblyAI: extract its sound, send it, and fetch the answer.

    `step(title, fn, *args, **kwargs)` runs each of them and returns what it returns, telling the person.
    An exact `num_speakers` is passed on to AssemblyAI. The transcript is deleted at AssemblyAI, and the
    uploaded sound with it, as soon as the answer is fetched, or the transcription has failed.
    """
    sound = step("Estrazione del suono", _sound, recording_path)
    transcript_id = step("Invio del suono della registrazione ad AssemblyAI", _send, sound, key, num_speakers)
    try:
        answer = step("Trascrizione del parlato con AssemblyAI", _wait, transcript_id, key)
    finally:
        _delete(transcript_id, key)
    return EngineResult(model=MODEL, words=_words(answer), stretches=_stretches(answer), warnings=[])
