"""
What a transcription engine gives the rest of the transcriber: the words, with their times and speakers,
each speaker's stretches of speech, and the warnings about the words that only the engine can give.

Recognition, naming and the transcript work from this alone, whichever engine wrote the words.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple


# The values of the engine setting, with the name the person reads.
ENGINES = {"assemblyai": "AssemblyAI", "whisperx": "WhisperX"}
# A choice for one run, not a value of the setting: every engine writes its own transcript of the recording.
BOTH = "both"
# The speaker of words nobody could be given.
UNATTRIBUTED = "UNATTRIBUTED"


class SpokenWord(NamedTuple):
    """
    A word, in seconds from the start of the recording, with the engine's label of who said it.

    Speech the engine could not split into timed words is one SpokenWord holding all its words.
    Words nobody could be given have the speaker UNATTRIBUTED.
    """

    text: str
    start: float
    end: float
    speaker: str


class SpeakerStretch(NamedTuple):
    """A stretch of one speaker's speech, in seconds from the start of the recording."""

    speaker: str
    start: float
    end: float


@dataclass(frozen=True)
class EngineResult:
    # The engine's model that wrote the words, such as "large-v3".
    model: str
    words: list[SpokenWord]
    stretches: list[SpeakerStretch]
    # Sentences for the person, in Italian, such as the stretches where the words may be missing.
    warnings: list[str]
