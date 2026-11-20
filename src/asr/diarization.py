import json
import logging
import os
from pathlib import Path
from typing import Any, Callable

import numpy as np
import torch
import whisperx
from faster_whisper.transcribe import get_compression_ratio
from whisperx.audio import SAMPLE_RATE

from src.asr.engine import EngineResult, SpeakerStretch
from src.asr.transcript_cleaning import clean_transcript_turns, is_obvious_transcript_noise
from src.asr.utils.config import (
    ensure_data_directories,
    get_diarization_settings,
    get_whisper_settings,
    get_paths_settings,
    get_matching_settings,
    get_voiceprint_settings,
)
from src.asr.voiceprints import load_voiceprint_model
from src.asr.utils.diarization_utils import (
    diarization_to_dataframe,
    speaker_voiceprints_from_diarization_with_diagnostics,
    match_speakers_to_names_with_diagnostics,
)
from src.asr.utils.output_format import format_offset, unaligned_stretches, whisperx_words
from src.paths import file_stem, project_paths_from_settings, safe_filename_part
from src.utils.logging_setup import get_logger, log_event


logger = get_logger("asr.diarization")
_whisper_settings = get_whisper_settings()
_diarization_settings = get_diarization_settings()
_paths_settings = get_paths_settings()
_matching_settings = get_matching_settings()
_voiceprint_settings = get_voiceprint_settings()

device = _whisper_settings.device
compute_type = _whisper_settings.compute_type
batch_size = _whisper_settings.batch_size
whisper_model_id = _whisper_settings.model_id
whisper_language = _whisper_settings.language
whisper_initial_prompt = _whisper_settings.initial_prompt
vad_onset = _whisper_settings.vad_onset
vad_offset = _whisper_settings.vad_offset
vad_chunk_size = _whisper_settings.vad_chunk_size
min_speakers = _diarization_settings.min_speakers
max_speakers = _diarization_settings.max_speakers

sample_rate_default = _voiceprint_settings.sample_rate

matching_threshold_default = _matching_settings.threshold


def _json_default(value: Any) -> Any:
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        return float(value)
    if isinstance(value, np.ndarray):
        return value.tolist()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def save_json_artifact(payload: Any, out_path: str) -> str:
    out_dir = os.path.dirname(out_path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2, default=_json_default)
    return out_path


def _merge_recognition_diagnostics(
    *,
    threshold: float,
    library_voiceprints: dict[str, list[np.ndarray]] | None,
    voiceprint_diagnostics: dict[str, Any],
    match_diagnostics: dict[str, Any],
) -> dict[str, Any]:
    speakers: dict[str, Any] = {}
    voiceprint_speakers = voiceprint_diagnostics.get("speakers", {})
    match_speakers = match_diagnostics.get("speakers", {})
    for speaker in sorted(set(voiceprint_speakers) | set(match_speakers)):
        speakers[speaker] = {
            **voiceprint_speakers.get(speaker, {}),
            **match_speakers.get(speaker, {}),
        }

    return {
        "library_people": sorted(library_voiceprints.keys()) if library_voiceprints else [],
        "settings": {
            "threshold": float(threshold),
            "margin": _matching_settings.margin,
            "window_sec": _matching_settings.window_sec,
            "min_window_sec": _matching_settings.min_window_sec,
            "min_total_speech_sec": _matching_settings.min_total_speech_sec,
            "max_windows_per_spk": _matching_settings.max_windows_per_spk,
            "score_reducer": "max_pairwise",
            "save_window_clips": _matching_settings.save_window_clips,
        },
        "speakers": speakers,
    }


def save_speaker_recognition_diagnostics(
    diagnostics: dict[str, Any],
    input_path: str,
) -> str:
    project_paths = project_paths_from_settings(_paths_settings)
    out_path = project_paths.speaker_recognition_diagnostics_path(input_path)
    return save_json_artifact(diagnostics, out_path)


def _clear_speaker_recognition_window_clips(input_path: str) -> None:
    project_paths = project_paths_from_settings(_paths_settings)
    windows_dir = Path(project_paths.speaker_recognition_windows_dir)
    if not windows_dir.exists():
        return
    stem = safe_filename_part(file_stem(input_path))
    for clip_path in windows_dir.glob(f"{stem}_clip_*.wav"):
        if clip_path.is_file():
            clip_path.unlink()


def _clear_cuda_cache_if_needed() -> None:
    """
    Release CUDA cached memory only when a CUDA device is active.
    """
    if str(device).startswith("cuda") and torch.cuda.is_available():
        torch.cuda.empty_cache()


def filter_obvious_noise(turns: list[dict[str, str]]) -> list[dict[str, str]]:
    """
    Remove turns that are clearly ASR noise / filler while preserving all
    plausibly meaningful speech.  Intentionally lenient — strict filtering
    for specific downstream tasks (e.g. health extraction) happens later.
    """
    return clean_transcript_turns(turns)

def load_audio(recording_path: str) -> np.ndarray:
    """Load an audio file into a NumPy array via WhisperX."""
    try:
        return whisperx.load_audio(recording_path)
    except Exception as exc:  # pragma: no cover - depends on backend decoder errors
        raise RuntimeError(f"Failed to load input audio '{recording_path}'.") from exc


def recover_repetition_loops(model: Any, audio: np.ndarray, segments: list[dict[str, Any]]) -> list[dict[str, float]]:
    """
    Decode again, on its own, each VAD window whose text Whisper repeated in a loop, and return those still looping.

    whisperX's batched pipeline decodes each window once and never checks the compression ratio, so a loop
    runs to the decoder's maximum length and takes the rest of the window's speech with it. faster-whisper's
    sequential decoding checks it and falls back to higher temperatures. The new text replaces the looping
    one when it holds speech and repeats itself less. Windows under the threshold are left as they are, and
    a loop of invented boilerplate, which cleaning removes, is not returned.
    """
    options = model.options
    threshold = options.compression_ratio_threshold
    unrecovered: list[dict[str, float]] = []
    for segment in segments:
        if get_compression_ratio(segment["text"]) <= threshold:
            continue
        window = audio[int(segment["start"] * SAMPLE_RATE) : int(segment["end"] * SAMPLE_RATE)]
        pieces, _ = model.model.transcribe(
            window,
            language=whisper_language,
            beam_size=options.beam_size,
            temperature=options.temperatures,
            compression_ratio_threshold=threshold,
            log_prob_threshold=options.log_prob_threshold,
            no_speech_threshold=options.no_speech_threshold,
            condition_on_previous_text=options.condition_on_previous_text,
            initial_prompt=options.initial_prompt,
            suppress_tokens=options.suppress_tokens,
        )
        text = "".join(piece.text for piece in pieces)
        if text.strip() and get_compression_ratio(text) < get_compression_ratio(segment["text"]):
            segment["text"] = text
        looping = get_compression_ratio(segment["text"]) > threshold
        log_event(
            logger,
            "repetition loop decoded again",
            level=logging.DEBUG,
            start=segment["start"],
            end=segment["end"],
            recovered=not looping,
        )
        if looping and not is_obvious_transcript_noise(segment["text"]):
            unrecovered.append({"start_sec": segment["start"], "end_sec": segment["end"]})
    return unrecovered


def transcribe(audio: np.ndarray) -> dict:
    """
    Run Whisper ASR on pre-loaded audio and return the raw result dict.

    Its `repetition_loops` lists the windows whose loop decoding again could not undo.
    """
    model = None
    try:
        log_event(
            logger,
            "Whisper transcription started",
            level=logging.DEBUG,
        )
        asr_options = {"initial_prompt": whisper_initial_prompt} if whisper_initial_prompt else None
        # CTranslate2 defaults to 4 CPU threads; use every core when there is no GPU.
        cpu_threads = (os.cpu_count() or 4) if device == "cpu" else 4
        model = whisperx.load_model(
            whisper_model_id,
            device,
            compute_type=compute_type,
            threads=cpu_threads,
            language=whisper_language,
            asr_options=asr_options,
            vad_method="pyannote",
            vad_options={"vad_onset": vad_onset, "vad_offset": vad_offset, "chunk_size": vad_chunk_size},
        )
        with torch.inference_mode():
            result = model.transcribe(audio, batch_size=batch_size)
            result["repetition_loops"] = recover_repetition_loops(model, audio, result["segments"])
        log_event(
            logger,
            "Whisper transcription completed",
            level=logging.DEBUG,
            language=result.get("language"),
            segment_count=len(result.get("segments", [])),
        )
    finally:
        if model is not None:
            del model
        _clear_cuda_cache_if_needed()
    return result


def align(audio: np.ndarray, asr_result: dict) -> dict:
    """Align ASR segments to word-level timestamps."""
    language = asr_result.get("language")
    if not language:
        raise RuntimeError("Whisper transcription did not return a language; cannot run alignment.")

    align_model = None
    try:
        log_event(logger, "WhisperX alignment started", level=logging.DEBUG, language=language)
        align_model, metadata = whisperx.load_align_model(language, device=device)
        with torch.inference_mode():
            result = whisperx.align(asr_result.get("segments", []), align_model, metadata, audio, device)
        log_event(logger, "WhisperX alignment completed", level=logging.DEBUG, language=language)
    finally:
        if align_model is not None:
            del align_model
        _clear_cuda_cache_if_needed()
    return result


def run_diarization(
    audio: np.ndarray,
    aligned_result: dict,
    num_speakers: int | None = None,
) -> tuple[dict, Any]:
    """
    Assign speaker labels to aligned segments. Returns (result, diarize_df).

    An exact `num_speakers` overrides the configured min/max bounds.
    """
    from whisperx.diarize import DiarizationPipeline

    hf_token = os.getenv("HF_TOKEN")
    diarize_model = None
    try:
        log_event(
            logger,
            "speaker diarization started",
            level=logging.DEBUG,
        )
        diarize_model = DiarizationPipeline(token=hf_token, device=device)
        if num_speakers is not None:
            diarize_output = diarize_model(audio, num_speakers=num_speakers)
        else:
            diarize_output = diarize_model(audio, min_speakers=min_speakers, max_speakers=max_speakers)
        diarize_df = diarization_to_dataframe(diarize_output)
        result = whisperx.assign_word_speakers(diarize_df, aligned_result)
        log_event(logger, "speaker diarization completed", level=logging.DEBUG, turn_count=len(diarize_df))
    finally:
        if diarize_model is not None:
            del diarize_model
        _clear_cuda_cache_if_needed()
    return result, diarize_df


def _format_stretches(stretches: list[dict[str, float]]) -> str:
    return ", ".join(
        f"{format_offset(stretch['start_sec'])}–{format_offset(stretch['end_sec'])}" for stretch in stretches
    )


def _whisperx_warnings(repetition_loops: list[dict[str, float]], unaligned: list[dict[str, float]]) -> list[str]:
    warnings = []
    if repetition_loops:
        warnings.append(
            "In alcuni tratti la trascrizione si è inceppata ripetendo le stesse sillabe, "
            f"e lì può mancare del parlato: {_format_stretches(repetition_loops)}."
        )
    if unaligned:
        warnings.append(
            "In alcuni tratti il parlato non si è potuto allineare parola per parola, "
            f"e orari e chi parla sono approssimativi: {_format_stretches(unaligned)}."
        )
    return warnings


def transcribe_with_whisperx(
    recording_path: str,
    *,
    num_speakers: int | None,
    step: Callable[..., Any],
) -> EngineResult:
    """
    Write the words of a recording with WhisperX, on this PC: transcription, alignment and speaker separation.

    `step(title, fn, *args, **kwargs)` runs each of them and returns what it returns, telling the person.
    An exact `num_speakers` overrides the configured bounds. The warnings list the windows where Whisper
    looped even when decoding them again, and the stretches whisperX could not align word by word.
    """
    audio = load_audio(recording_path)
    transcription = step("Trascrizione del parlato", transcribe, audio)
    aligned_result = step("Allineamento delle parole", align, audio, transcription)
    diarized_result, diarize_df = step(
        "Separazione delle voci", run_diarization, audio, aligned_result, num_speakers=num_speakers
    )
    return EngineResult(
        model=whisper_model_id,
        words=whisperx_words(diarized_result),
        stretches=[SpeakerStretch(str(row.speaker), float(row.start), float(row.end)) for row in diarize_df.itertuples()],
        warnings=_whisperx_warnings(transcription["repetition_loops"], unaligned_stretches(diarized_result)),
    )


def recognize_speakers(
    recording_path: str,
    stretches: list[SpeakerStretch],
) -> tuple[dict[str, str], dict[str, Any]]:
    """
    Match each speaker's voice, in their stretches of the recording, against the people in the voice library.

    Return the label each speaker gets, a person's name or an anonymous label, and the diagnostics of the
    match, which are also saved.
    """
    from src.asr.voice_library import load_library_voiceprints

    ensure_data_directories(_paths_settings)
    threshold = matching_threshold_default
    diarize_df = diarization_to_dataframe(stretches)
    mapping: dict[str, str] = {}
    project_paths = project_paths_from_settings(_paths_settings)
    _clear_speaker_recognition_window_clips(recording_path)
    library_voiceprints = load_library_voiceprints(device)
    if library_voiceprints is None:
        diarized_speakers = list(dict.fromkeys(diarize_df["speaker"]))
        # Nobody to recognize, but the windows are still recorded: naming a speaker later cuts clips from them.
        window_result = speaker_voiceprints_from_diarization_with_diagnostics(
            None,
            recording_path,
            diarize_df,
            device=device,
            window_sec=_matching_settings.window_sec,
            min_window_sec=_matching_settings.min_window_sec,
            min_total_speech_sec=_matching_settings.min_total_speech_sec,
            max_windows_per_spk=_matching_settings.max_windows_per_spk,
        )
        match_result = match_speakers_to_names_with_diagnostics(
            {},
            {},
            threshold=threshold,
            margin=_matching_settings.margin,
            diarized_speakers=diarized_speakers,
            voiceprint_rejection_reasons={speaker: "voice_library_empty" for speaker in diarized_speakers},
        )
        mapping = match_result.mapping
        diagnostics = _merge_recognition_diagnostics(
            threshold=threshold,
            library_voiceprints=None,
            voiceprint_diagnostics=window_result.diagnostics,
            match_diagnostics=match_result.diagnostics,
        )
        save_speaker_recognition_diagnostics(diagnostics, recording_path)
    else:
        voiceprint_model = None
        try:
            log_event(
                logger,
                "speaker recognition started",
                level=logging.DEBUG,
                library_person_count=len(library_voiceprints),
            )
            voiceprint_model = load_voiceprint_model(device)

            voiceprint_result = speaker_voiceprints_from_diarization_with_diagnostics(
                voiceprint_model,
                recording_path,
                diarize_df,
                device=device,
                window_sec=_matching_settings.window_sec,
                min_window_sec=_matching_settings.min_window_sec,
                min_total_speech_sec=_matching_settings.min_total_speech_sec,
                max_windows_per_spk=_matching_settings.max_windows_per_spk,
                diagnostics_clip_path_factory=(
                    lambda clip_index, speaker, duration_sec: project_paths.speaker_recognition_window_clip_path(
                        recording_path,
                        clip_index,
                        speaker,
                        duration_sec,
                    )
                    if _matching_settings.save_window_clips
                    else None
                ),
                sample_rate=sample_rate_default,
            )
            speaker_voiceprints = voiceprint_result.voiceprints
            voiceprint_rejection_reasons = {
                speaker: str(speaker_diag["voiceprint_rejection_reason"])
                for speaker, speaker_diag in voiceprint_result.diagnostics.get("speakers", {}).items()
                if speaker_diag.get("voiceprint_rejection_reason")
            }

            match_result = match_speakers_to_names_with_diagnostics(
                speaker_voiceprints,
                library_voiceprints,
                threshold=threshold,
                margin=_matching_settings.margin,
                diarized_speakers=list(voiceprint_result.diagnostics.get("speakers", {}).keys()),
                voiceprint_rejection_reasons=voiceprint_rejection_reasons,
            )
            mapping = match_result.mapping
            diagnostics = _merge_recognition_diagnostics(
                threshold=threshold,
                library_voiceprints=library_voiceprints,
                voiceprint_diagnostics=voiceprint_result.diagnostics,
                match_diagnostics=match_result.diagnostics,
            )
            diagnostics_path = save_speaker_recognition_diagnostics(diagnostics, recording_path)
            log_event(
                logger,
                "speaker recognition completed",
                level=logging.DEBUG,
                diarized_speaker_count=len(speaker_voiceprints),
                matched_speaker_count=len(mapping),
                diagnostics_path=diagnostics_path,
            )
        finally:
            if voiceprint_model is not None:
                del voiceprint_model
            _clear_cuda_cache_if_needed()

    return mapping, diagnostics
