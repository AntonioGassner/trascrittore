"""
AssemblyAI as a transcription engine: the sound of a recording goes to its European endpoint, and its answer
comes back as the words and stretches that recognition works from.

The calls follow AssemblyAI's API reference as read on 2026-11-13. The key is never printed: errors carry
only AssemblyAI's own text.
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from src.asr.engine import UNATTRIBUTED, EngineResult, SpeakerStretch, SpokenWord
from src.settings import PROJECT_ROOT
from src.transcriber.summary import (
    ASSEMBLYAI_KEY_MISSING,
    ASSEMBLYAI_KEY_REFUSED,
    ASSEMBLYAI_LIMIT_REACHED,
    ASSEMBLYAI_TRANSCRIPTION_FAILED,
    ASSEMBLYAI_UNREACHABLE,
    ASSEMBLYAI_UPLOAD_FAILED,
    CommandError,
    host_path,
)
from src.utils.logging_setup import get_logger


logger = get_logger("asr.assemblyai")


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
_UPLOAD_PATH = "/v2/upload"
# How a connection that was open fails: during the upload, the sound stopped on its way.
_BROKEN_OFF = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError, http.client.HTTPException)
# The transcriber works on a 16 kHz mono copy of the recording, and AssemblyAI converts what it gets to 16 kHz.
_SOUND_RATE = 16000
# AssemblyAI calls its speakers "A", "B"...: with this in front they read like WhisperX's.
_SPEAKER_PREFIX = "SPEAKER_"


def _key_place() -> str:
    return f"nel file {host_path(PROJECT_ROOT / '.env')}, nella riga {KEY_NAME}="


def read_key() -> str:
    """
    Return the AssemblyAI key from the environment, where the command line loads `.env`.

    Without it AssemblyAI cannot be used, and nothing else is: the run stops before it starts.
    """
    key = os.getenv(KEY_NAME, "").strip()
    if not key:
        raise CommandError(ASSEMBLYAI_KEY_MISSING, f"Manca la chiave di AssemblyAI. Scrivila {_key_place()}, e riprova.")
    return key


def _failed(said: str) -> CommandError:
    return CommandError(
        ASSEMBLYAI_TRANSCRIPTION_FAILED,
        f"AssemblyAI non è riuscita a trascrivere la registrazione (AssemblyAI dice: «{said}»). Riprova più tardi.",
    )


def _said(refusal: urllib.error.HTTPError) -> str:
    """What AssemblyAI said when it refused a call: the "error" of its answer, or the answer itself."""
    answer = refusal.read().decode("utf-8", errors="replace")
    try:
        said = json.loads(answer)["error"]
    except (ValueError, KeyError, TypeError):
        said = answer
    return str(said).strip()[:500]


def _call(method: str, path: str, key: str, *, data: Any = None, headers: dict[str, str] | None = None,
          timeout: float = _TIMEOUT_SEC) -> bytes:
    request = urllib.request.Request(
        f"{BASE_URL}{path}", data=data, method=method, headers={"Authorization": key, **(headers or {})}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        said = _said(exc)
        logger.debug("AssemblyAI answered %s to %s %s: %s", exc.code, method, path, said)
        if exc.code == 401:
            raise CommandError(
                ASSEMBLYAI_KEY_REFUSED,
                f"AssemblyAI ha rifiutato la chiave. Controlla che sia giusta {_key_place()}, e riprova.",
            ) from None
        # AssemblyAI answers 400 to an account whose balance is negative.
        if exc.code == 429 or "balance" in said.lower():
            raise CommandError(
                ASSEMBLYAI_LIMIT_REACHED,
                "AssemblyAI non accetta altre trascrizioni: l'account ha finito il credito o ha raggiunto un limite "
                f"(AssemblyAI dice: «{said}»). Ricarica l'account di AssemblyAI, o aspetta qualche minuto se è un "
                "limite, e riprova.",
            ) from None
        raise _failed(said) from None
    except (OSError, http.client.HTTPException) as exc:
        logger.debug("AssemblyAI could not be reached for %s %s: %r", method, path, exc)
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if path == _UPLOAD_PATH and isinstance(reason, _BROKEN_OFF):
            raise CommandError(
                ASSEMBLYAI_UPLOAD_FAILED,
                "L'invio del suono ad AssemblyAI si è interrotto a metà: controlla la connessione a internet e riprova.",
            ) from None
        raise CommandError(
            ASSEMBLYAI_UNREACHABLE,
            "Non riesco a raggiungere AssemblyAI: controlla che il PC sia connesso a internet e riprova.",
        ) from None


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
            _UPLOAD_PATH,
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
    upload_url = _upload(sound, key)
    try:
        return _submit(upload_url, key, num_speakers)
    except CommandError as exc:
        raise CommandError(
            exc.status,
            f"{exc.message} Il suono inviato resta su AssemblyAI fino a 48 ore: AssemblyAI lo cancella solo insieme "
            "alla sua trascrizione, che non è stata fatta.",
        ) from None


def _wait(transcript_id: str, key: str) -> dict[str, Any]:
    """
    Wait until the transcription ends and return AssemblyAI's answer.
    """
    while True:
        answer = json.loads(_call("GET", f"/v2/transcript/{transcript_id}", key))
        if answer["status"] == COMPLETED:
            return answer
        if answer["status"] == FAILED:
            raise _failed(answer.get("error"))
        time.sleep(_POLL_SEC)


def _delete(transcript_id: str, key: str) -> None:
    """
    Delete a transcript from AssemblyAI, which deletes the uploaded sound file with it.
    """
    _call("DELETE", f"/v2/transcript/{transcript_id}", key)


def _speaker(item: dict[str, Any]) -> str:
    return f"{_SPEAKER_PREFIX}{item['speaker']}" if item.get("speaker") else UNATTRIBUTED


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
    except CommandError as exc:
        _delete(transcript_id, key)
        raise CommandError(exc.status, f"{exc.message} Ho cancellato su AssemblyAI il suono inviato.") from None
    except BaseException:
        _delete(transcript_id, key)
        raise
    _delete(transcript_id, key)
    return EngineResult(model=MODEL, words=_words(answer), stretches=_stretches(answer), warnings=[])
