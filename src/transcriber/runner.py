"""
Transcribe one recording into a folder of its own, "<name>/<name>-trascrizione.txt/.json", and move the
recording into it as "<name>/<name>.<ext>", where <name> is the recording's name written without spaces.
With both engines, WhisperX's transcript beside AssemblyAI's is "<name>/<name>-whisperx-trascrizione.txt/.json".

Nothing here asks a question: naming speakers is a separate command, which Trascrivi.bat
calls after asking the person, and an agent calls with names the person confirmed.
"""

from __future__ import annotations

import itertools
import json
import os
import tempfile
import time
from functools import partial
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Iterator, NamedTuple

import soundfile as sf

from src.asr import assemblyai
from src.asr.engine import BOTH, ENGINES
from src.asr.utils.config import WhisperSettings, get_engine, get_speaker_settings, get_whisper_settings
from src.asr.utils.output_format import build_transcript_turns, format_offset
from src.transcriber.summary import (
    FAILED,
    FILE_NOT_FOUND,
    GPU_OUT_OF_MEMORY,
    OK,
    UNREADABLE_RECORDING,
    CommandError,
    guarded,
    host_path,
    say as _say,
)
from src.transcriber.transcript import (
    TRANSCRIPT_SUFFIX,
    UNATTRIBUTED_DISPLAY,
    build_payload,
    display_labels,
    format_minutes,
    is_anonymous,
    render_payload_text,
    speaker_summaries,
)
from src.paths import safe_filename_part, slug
from src.utils.logging_setup import format_duration, get_logger


logger = get_logger("transcriber")

SAMPLE_RATE = 16000
COMMAND = "transcribe"
_RULE = "=" * 70
_ALERT = "!" * 70
# Ends the message of every failure of AssemblyAI that stops the run.
_ON_THE_PC = (
    "Per trascriverla sul PC, con WhisperX, aggiungi --engine whisperx al comando, oppure scrivi "
    "engine = whisperx sotto la riga [transcription] in trascrittore.ini, accanto a Trascrivi.bat."
)


class _Transcript(NamedTuple):
    payload: dict[str, Any]
    txt_path: Path
    json_path: Path


def _transcript_stem(name: str, engine: str, *, side_by_side: bool) -> str:
    """
    The name an engine's transcript files start with.

    Side by side, AssemblyAI's transcript keeps the usual name, so naming and fix-transcript take it as any other.
    """
    return f"{name}-{engine}" if side_by_side and engine != "assemblyai" else name


def _holds_another_recording(folder: Path, name: str, recording: str) -> bool:
    """
    Whether the folder holds a recording called <name>, or the transcript of a recording other than this one.

    A transcript left without its recording, because the person deleted it, is kept; one whose recording
    stayed where it was, because the move failed, is written again.
    """
    if not folder.is_dir():
        return False
    if any(path.is_file() and path.stem == name for path in folder.iterdir()):
        return True
    transcript = folder / f"{name}{TRANSCRIPT_SUFFIX}.json"
    if not transcript.is_file():
        return False
    try:
        return json.loads(transcript.read_text(encoding="utf-8")).get("recording") != recording
    except (OSError, ValueError):
        return True


def transcript_place(recording_path: str | os.PathLike[str], out_dir: str | None) -> tuple[Path, str, Path | None]:
    """
    Return the transcript's folder, the name its files start with, and where the recording moves, if it does.

    A recording already in its transcript's folder, even one an agent renamed, is transcribed there again.
    A folder that already holds another recording of the same name gives way to "<name>-2", "<name>-3"...
    """
    source = Path(os.path.abspath(recording_path))
    name = slug(source.stem)
    if out_dir:
        return Path(out_dir) / name, name, None
    here = source.parent
    # In the container the folder is mounted under another name: its name on the PC is the one to compare.
    # With both engines, a folder may hold only WhisperX's transcript, when AssemblyAI failed.
    transcripts = (
        here / f"{_transcript_stem(name, engine, side_by_side=True)}{TRANSCRIPT_SUFFIX}.json" for engine in ENGINES
    )
    if PureWindowsPath(host_path(here)).name == name or any(transcript.is_file() for transcript in transcripts):
        return here, name, None
    base, count = name, 1
    while _holds_another_recording(here / name, name, host_path(source)):
        count += 1
        name = f"{base}-{count}"
    return here / name, name, here / name / f"{name}{source.suffix.lower()}"


def _cpu_alert(settings: WhisperSettings) -> list[str]:
    return [
        _ALERT,
        f"ATTENZIONE: nessuna GPU disponibile, elaboro su CPU ({settings.compute_type}).",
        "Sarà molto più lento: anche più della durata della registrazione.",
        f"Motivo: {settings.fallback_reason}",
        _ALERT,
    ]


def _device_lines(settings: WhisperSettings) -> list[str]:
    if settings.device.startswith("cuda"):
        return [f"Dispositivo: GPU NVIDIA ({settings.compute_type})"]
    if settings.fallback_reason:
        return _cpu_alert(settings)
    return [f"Dispositivo: CPU ({settings.compute_type})"]


def _step(counter: Iterator[int], total: int, title: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    _say(f"[{next(counter)}/{total}] {title}...")
    started = time.perf_counter()
    result = fn(*args, **kwargs)
    _say(f"      fatto in {format_duration(time.perf_counter() - started)}")
    return result


def _is_out_of_memory(exc: BaseException) -> bool:
    import torch

    # CTranslate2 reports CUDA OOM as a plain RuntimeError.
    return isinstance(exc, torch.OutOfMemoryError) or "out of memory" in str(exc).lower()


def _write_outputs(txt_path: Path, json_path: Path, payload: dict[str, Any]) -> None:
    txt_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    txt_path.write_text(render_payload_text(payload), encoding="utf-8")


def _move_recording(source: Path, destination: Path) -> str | None:
    """
    Move the recording into its transcript's folder; return why it stayed where it was, or None.
    """
    if destination.exists():
        return f"nella cartella c'è già '{destination.name}'"
    try:
        # A rename, never a copy: the folder is next to the recording, and a copy could stay behind.
        os.rename(source, destination)
    except OSError as exc:
        logger.debug("Moving the recording failed", exc_info=exc)
        return "forse è aperta in un altro programma"
    return None


def _stayed(move_problem: str) -> str:
    return f"La registrazione è rimasta dov'era: non ho potuto spostarla nella cartella ({move_problem})."


def _who_spoke(payload: dict[str, Any]) -> list[tuple[str, str]]:
    speakers = [speaker for speaker in payload["speakers"] if speaker["label"] != UNATTRIBUTED_DISPLAY]
    speakers.sort(key=lambda speaker: -speaker["speech_sec"])
    return [(speaker["label"], format_minutes(speaker["speech_sec"])) for speaker in speakers]


def _of(payload: dict[str, Any], side_by_side: bool) -> str:
    """With both engines, the words that say which transcript a line is about: ", nella trascrizione di WhisperX"."""
    return f", nella trascrizione di {ENGINES[payload['engine']]}" if side_by_side else ""


def _who_sentence(payload: dict[str, Any], side_by_side: bool) -> str:
    anonymous = [speaker["label"] for speaker in payload["speakers"] if is_anonymous(speaker["label"])]
    who = ", ".join(f"{label} ({minutes})" for label, minutes in _who_spoke(payload)) or "nessuno"
    opening = f"Nella trascrizione di {ENGINES[payload['engine']]}, chi ha parlato" if side_by_side else "Chi ha parlato"
    sentence = f"{opening}: {who}."
    if anonymous:
        sentence += f" Senza nome: {', '.join(anonymous)}."
    return sentence


def _transcript_summary(transcript: _Transcript) -> dict[str, Any]:
    payload = transcript.payload
    return {
        "engine": payload["engine"],
        "status": OK,
        "model": payload["model"],
        "transcript_txt": host_path(transcript.txt_path),
        "transcript_json": host_path(transcript.json_path),
        "device": payload["device"],
        "compute_type": payload["compute_type"],
        "warnings": payload["warnings"],
        "speakers": [
            {"label": speaker["label"], "recognized": speaker["recognized"], "speech_sec": speaker["speech_sec"]}
            for speaker in payload["speakers"]
        ],
    }


def _summary(
    transcripts: list[_Transcript],
    failed: dict[str, CommandError],
    *,
    side_by_side: bool,
    moved: bool,
    move_problem: str | None,
) -> dict[str, Any]:
    """
    The result summary: with one engine its transcript's fields are at the top, with both they are in "transcripts".

    `failed` gives, side by side, why each engine that wrote no transcript failed.
    """
    payload = transcripts[0].payload
    sentences = [f"Trascrizione completata in {format_duration(payload['elapsed_sec'])}."]
    sentences += [_who_sentence(transcript.payload, side_by_side) for transcript in transcripts]
    sentences += [failure.message for failure in failed.values()]
    if move_problem:
        sentences.append(_stayed(move_problem))
    summary = {
        "command": COMMAND,
        "status": OK,
        "message": " ".join(sentences),
        "folder": host_path(transcripts[0].txt_path.parent),
        "recording": payload["recording"],
        "recording_moved": moved,
        "duration_sec": payload["duration_sec"],
        "elapsed_sec": payload["elapsed_sec"],
    }
    if not side_by_side:
        return {**summary, **_transcript_summary(transcripts[0])}
    by_engine = {transcript.payload["engine"]: _transcript_summary(transcript) for transcript in transcripts}
    by_engine |= {
        engine: {"engine": engine, "status": failure.status, "message": failure.message} for engine, failure in failed.items()
    }
    return {**summary, "transcripts": [by_engine[engine] for engine in ENGINES]}


def _transcribe(source: Path, *, speakers: int | None, out_dir: str | None, engine: str | None) -> dict[str, Any]:
    started = time.perf_counter()
    side_by_side = engine == BOTH
    engines = list(ENGINES) if side_by_side else [engine or get_engine()]
    key = assemblyai.read_key() if "assemblyai" in engines else None
    settings = get_whisper_settings()

    _say(_RULE)
    _say("Trascrizione")
    _say(f"File: {source.name}")
    _say(f"Motore di trascrizione: {' e '.join(ENGINES[engine_name] for engine_name in engines)}")
    # The device matters to the person only when WhisperX writes the words on it.
    cpu_fallback = settings.fallback_reason if "whisperx" in engines else None
    if "whisperx" in engines:
        for line in _device_lines(settings):
            _say(line)
    _say(f"Persone che parlano: {speakers if speakers else 'rilevamento automatico'}")
    _say(_RULE)

    # Heavy ML imports happen here, after the banner is on screen.
    from src.asr import diarization

    with tempfile.TemporaryDirectory(prefix="trascrittore-") as work_dir:
        # Decode once to 16 kHz mono WAV: the engine and recognition each reread it, and WAV is cheap to reread.
        work_copy = os.path.join(work_dir, f"{safe_filename_part(source.stem)}.wav")
        try:
            audio = diarization.load_audio(str(source))
        except RuntimeError as exc:
            logger.debug("Decoding the recording failed", exc_info=exc)
            raise CommandError(
                UNREADABLE_RECORDING, f"Non riesco a leggere la registrazione '{source.name}'. È un file audio o video?"
            ) from exc
        duration_sec = len(audio) / SAMPLE_RATE
        sf.write(work_copy, audio, SAMPLE_RATE)
        del audio
        _say(f"Durata: {format_offset(duration_sec)}")

        # The engine's three steps, then recognition, for each engine.
        step = partial(_step, itertools.count(1), 4 * len(engines))
        written = []
        # Why each engine that failed did: its status, and a message for the person.
        failed: dict[str, CommandError] = {}
        for engine_name in engines:
            try:
                if engine_name == "assemblyai":
                    result = assemblyai.transcribe_with_assemblyai(work_copy, num_speakers=speakers, key=key, step=step)
                else:
                    result = diarization.transcribe_with_whisperx(work_copy, num_speakers=speakers, step=step)
                mapping, diagnostics = step(
                    "Riconoscimento delle voci", diarization.recognize_speakers, work_copy, result.stretches
                )
            except Exception as exc:
                if engine_name == "assemblyai" and isinstance(exc, CommandError) and not side_by_side:
                    raise CommandError(exc.status, f"{exc.message} {_ON_THE_PC}") from exc
                # Side by side, one engine's failure must not cost the other engine's transcript.
                if not side_by_side:
                    raise
                logger.exception("Transcribing with %s failed", engine_name)
                failed[engine_name] = exc if isinstance(exc, CommandError) else CommandError(
                    FAILED, f"La trascrizione con {ENGINES[engine_name]} non è riuscita ({type(exc).__name__}: {exc})."
                )
                continue
            written.append((engine_name, result, build_transcript_turns(result.words, work_copy, mapping), diagnostics))
        if not written:
            raise CommandError(FAILED, " ".join(failure.message for failure in failed.values()))

    elapsed_sec = time.perf_counter() - started
    folder, name, destination = transcript_place(source, out_dir)
    transcripts = []
    for engine_name, result, turns, diagnostics in written:
        labels = display_labels(turns, get_speaker_settings().anonymous_prefix)
        stem = _transcript_stem(name, engine_name, side_by_side=side_by_side)
        txt_path = folder / f"{stem}{TRANSCRIPT_SUFFIX}.txt"
        json_path = folder / f"{stem}{TRANSCRIPT_SUFFIX}.json"
        payload = build_payload(
            source_name=source.name,
            recording=host_path(source),
            duration_sec=duration_sec,
            device=settings.device,
            compute_type=settings.compute_type,
            fallback_reason=cpu_fallback if engine_name == "whisperx" else None,
            engine=engine_name,
            model=result.model,
            engine_warnings=result.warnings,
            elapsed_sec=elapsed_sec,
            turns=turns,
            labels=labels,
            speakers=speaker_summaries(turns, labels, diagnostics),
        )
        _write_outputs(txt_path, json_path, payload)
        transcripts.append(_Transcript(payload, txt_path, json_path))
    # The files exist before the recording moves, and name it where it really is afterwards.
    move_problem = _move_recording(source, destination) if destination else None
    moved = destination is not None and move_problem is None
    if moved:
        for transcript in transcripts:
            transcript.payload["file"], transcript.payload["recording"] = destination.name, host_path(destination)
            _write_outputs(transcript.txt_path, transcript.json_path, transcript.payload)
    _say("")
    _say(_RULE)
    _say(f"Fatto in {format_duration(elapsed_sec)}.")
    for transcript in transcripts:
        payload = transcript.payload
        of = _of(payload, side_by_side)
        if not payload["turns"]:
            _say(f"Nella registrazione non ho trovato parlato{of}.")
        who = _who_spoke(payload)
        _say(f"Chi ha parlato{of}:" if who else f"Chi ha parlato{of}: nessuno.")
        for label, minutes in who:
            _say(f"  - {label}: {minutes}")
    for failure in failed.values():
        _say(failure.message)
    if any(speaker["recognized"] for transcript in transcripts for speaker in transcript.payload["speakers"]):
        _say("Se un nome è sbagliato, trascina il file .json su Trascrivi.bat e correggilo.")
    if side_by_side:
        _say(f"Nella cartella {host_path(folder)} trovi le trascrizioni:")
        for index, transcript in enumerate(transcripts, start=1):
            end = "." if index == len(transcripts) else ";"
            txt_name, json_name = transcript.txt_path.name, transcript.json_path.name
            _say(f"  - di {ENGINES[transcript.payload['engine']]}, '{txt_name}' e '{json_name}'{end}")
    else:
        transcript = transcripts[0]
        _say(f"Nella cartella {host_path(folder)} trovi '{transcript.txt_path.name}' e '{transcript.json_path.name}'.")
    if moved:
        _say(f"Ho spostato lì anche la registrazione, come '{destination.name}'.")
    elif move_problem:
        _say(_stayed(move_problem))
    elif source.parent == folder:
        _say("La registrazione è già nella cartella.")
    else:
        _say("La registrazione è rimasta dov'era.")
    if cpu_fallback:
        for line in _cpu_alert(settings):
            _say(line)
    _say(_RULE)
    return _summary(transcripts, failed, side_by_side=side_by_side, moved=moved, move_problem=move_problem)


def _transcribe_or_explain(
    source: Path, *, speakers: int | None, out_dir: str | None, engine: str | None
) -> dict[str, Any]:
    if not source.is_file():
        raise CommandError(FILE_NOT_FOUND, f"File non trovato: {host_path(source)}")
    try:
        return _transcribe(source, speakers=speakers, out_dir=out_dir, engine=engine)
    except Exception as exc:
        if not _is_out_of_memory(exc):
            raise
        logger.debug("GPU out of memory", exc_info=exc)
        raise CommandError(
            GPU_OUT_OF_MEMORY,
            "Memoria della GPU esaurita. In trascrittore.ini, accanto a Trascrivi.bat, scrivi "
            "batch_size = 4 sotto la riga [whisper] (poi 2, se non basta) e riprova.",
        ) from exc


def run(
    recording_path: str, *, speakers: int | None = None, out_dir: str | None = None, engine: str | None = None
) -> dict[str, Any]:
    """
    Transcribe one recording end to end; return the result summary.

    `engine` chooses the transcription engine for this recording; without it, the setting chooses.
    """
    return guarded(
        COMMAND,
        lambda: _transcribe_or_explain(Path(recording_path), speakers=speakers, out_dir=out_dir, engine=engine),
        failed="La trascrizione non è riuscita",
    )
