# Personal data and external obligations

**Status:** accepted

## Scope

This artifact lists the classes of data the transcriber handles, which of them
are personal, where each one lives and how long it stays, and the external
obligations that bind the transcriber, AssemblyAI's terms included. The
parties, what leaves the PC and the absence of any use policy are in
[the promise](transcriber-promise.md). How the data is stored belongs to
Architecture, and how it is protected to Security.

## Dependencies

- [What leaves the PC](transcriber-promise.md#what-leaves-the-pc) — every
  class below is read and written on the PC. Only the recording's sound goes
  out, to AssemblyAI when it is the transcription engine, as
  [The sound sent to AssemblyAI](#the-sound-sent-to-assemblyai) details.
- [No use policy](transcriber-promise.md#no-use-policy) — no class carries a
  consent or retention rule, and where the person's files end up is the
  person's choice.
- [One voice library per PC](transcriber-promise.md#one-voice-library-per-pc)
  — voice clips and voiceprints exist on each PC separately, never in a shared
  place.

## Data classes

Every class except the settings is personal: it holds the
voice or the words of identifiable people, or says in which recordings they
spoke.

| Class | What it holds | Where it lives | How long it stays |
| --- | --- | --- | --- |
| Recording | The voices and words of its speakers. | Wherever the person keeps it; after its transcription, in the transcript's folder. | The transcriber reads it and moves it once into the transcript's folder, under its name written without spaces, unless the person chose another place for the transcript. It never changes its content or deletes it. |
| Transcript | What each speaker said and when, under a recognized or given name, or as "Persona N". The JSON file also holds, for each speaker, how sure recognition was, including the closest person in the voice library even when that person was not recognized. | In a folder of its own, next to where the recording was, or in the place the person chooses. | As long as the person keeps it. |
| Frame | What a video showed at one moment: faces, products, screens with names and documents. Taken by an agent, never by the transcriber. | In the `fotogrammi` folder inside the transcript's folder. | As long as the person keeps it. |
| Voice clip | The voice of one identifiable person, from which the transcriber learns to recognize them. | In the voice library, inside the transcriber's folder. | Until someone removes it. A clip added by naming may also be removed by the transcriber when the person confirms its proposal to keep a pool of added clips under its cap. |
| Clip record | For each clip added by naming a speaker: the recording and the transcript it came from, with their paths on the PC, the speaker's label in that transcript, the times of the clip and how much it resembles the rest of the speaker's voice. | In the voice library, in each folder of clips added by naming. | Until someone removes it, at the latest with that person's folder. The entry of a clip the person deleted goes too. |
| Voiceprint | What the transcriber derives from a person's voice clips to recognize their voice: biometric data. | In a cache on the PC, outside the voice library. | Recomputed when that person's clips change; no longer used once the person leaves the library. |
| Listening file | One speaker's voice: one of their best clips from a recording, or their longest stretch of speech when they have no full clip, which the person hears before naming them. | In the transcriber's data folder on the PC, outside the voice library. | Until the naming of its transcript ends or the next listening of that transcript starts, so that sessions running in parallel keep their own. Listening and naming also delete the files left for more than a day, from any transcript. A file still open in the player is deleted the time after. |
| Sound sent to AssemblyAI | The voices and words of the recording's speakers, without the picture of a video, and the words AssemblyAI writes from them. Only when AssemblyAI is the transcription engine. | At AssemblyAI, on its servers in the European Union. | Until the transcriber has the words back and deletes them there, as [The sound sent to AssemblyAI](#the-sound-sent-to-assemblyai) details. |
| Working files | A 16 kHz copy of the recording and the intermediate steps of one run. | Inside the container of that run. | Deleted when the run ends. |
| Settings | Recognition thresholds and processing options. Not personal. | The person's changes in `trascrittore.ini`, next to the transcriber's scripts; everything else inside the transcriber. | The person's changes stay until they change them; the rest can change with any update. |

## Where the files end up

The person's files — recordings, transcripts, frames and the voice library —
stay wherever the person puts them; the transcriber only gathers a recording
and its transcript in one folder. If that place is synchronized with a cloud
service, for example a `Documenti` folder backed up by OneDrive, they follow it:
that is the person's choice, as [No use policy](transcriber-promise.md#no-use-policy)
says. The clip records sit in the voice library, so they follow it too. The transcriber itself places only its internal data:
voiceprints, listening files and working files, and, with AssemblyAI, the
recording's sound for as long as the next section says.

Removing a person's folder from the voice library is enough for the transcriber
to stop recognizing them from the next run, and it removes their clip records
with it.

## The sound sent to AssemblyAI

With AssemblyAI as the transcription engine, the transcriber sends the sound
of the recording, and nothing else, to AssemblyAI's European endpoint, and
deletes it there as soon as it has the words back, as
[ADR 0012](../adr/0012-the-sound-of-a-recording-may-go-to-assemblyai.md)
records. What happens to it there is what AssemblyAI's pages stated on
2026-11-20; a change in them is a reason to review that decision.

- **Where it goes.** The European endpoint, `api.eu.assemblyai.com`, processes
  and stores the sound and the transcript AssemblyAI makes of it in the
  European Union, in Frankfurt, Stockholm or Ireland. AssemblyAI keeps account
  and usage data in the United States, its subprocessors there may process
  file names, and its staff outside the European Union may access a sound file
  or a transcript to debug a problem or answer a support request
  ([regions](https://www.assemblyai.com/docs/pre-recorded-audio/select-the-region)).
- **How long it stays.** Deleting the transcript deletes the uploaded sound
  with it at once, which is what the transcriber does
  ([delete a transcript](https://www.assemblyai.com/docs/api-reference/transcripts/delete)).
  Left alone, the uploaded sound would be deleted between 24 and 48 hours after
  the upload, and the transcript after 30 days. AssemblyAI keeps some metadata
  of every transcript for logging and billing, and offers no zero retention
  for pre-recorded sound
  ([retention](https://www.assemblyai.com/docs/data-retention-and-model-training),
  [security](https://www.assemblyai.com/security)).
- **What AssemblyAI may do with it.** It uses the sound to write the words.
  Its documentation and its security page say that files sent to the European
  servers are never used to train its models
  ([retention](https://www.assemblyai.com/docs/data-retention-and-model-training),
  [security](https://www.assemblyai.com/security)). Its Terms of Service,
  effective 1 July 2026, still grant it in section 4.3 a licence to use what
  is uploaded to maintain and improve its services, training its models
  included, with an opt-out that depends on the plan and no exception for the
  European endpoint; free accounts cannot opt out. Section 4.6 lets it make
  de-identified data from what is uploaded and use it for any purpose
  ([terms](https://www.assemblyai.com/legal/terms-of-service),
  [opt-out](https://www.assemblyai.com/docs/faq/how-to-opt-out-of-data-sharing-for-our-model-improvement-program)).
  The account is a free one, so during the trial only recordings named as
  non-sensitive go out, as ADR 0012 records.

## External obligations

### Toward the people recorded or recognized

The transcriber takes on none. It is a personal, non-commercial tool with no
use policy, so whoever uses it answers for the obligations of that use, for
example data protection rules when it is used for work, as
[ADR 0002](../adr/0002-personal-tool-without-use-policy.md) records. Letting
the sound of a recording go to AssemblyAI is part of that use. The same
holds for Docker Desktop: it is free for personal use, and a subscription that
a larger company requires is a matter for whoever uses it there.

### Licenses of the models it carries

The maintainer redistributes these models inside the image. Their licenses
require crediting the authors and including the license text; the Punkt
models come with no stated license:

| Model | Role | License |
| --- | --- | --- |
| Whisper large-v3, faster-whisper conversion (`Systran/faster-whisper-large-v3`) | Transcription | MIT |
| `jonatasgrosman/wav2vec2-large-xlsr-53-italian` | Word alignment | Apache-2.0 |
| `pyannote/speaker-diarization-community-1` | Telling voices apart | CC-BY-4.0 |
| `pyannote/embedding` | Voiceprints | MIT |
| `pyannote/segmentation`, inside WhisperX | Finding where people speak | MIT |
| NLTK Punkt tokenizer models (`punkt_tab`) | Splitting the text into sentences | None stated |

Every distribution therefore includes a file with the credits and license texts
of the models it carries, and a model that is added or replaced joins that file
in the same release. The licenses above were checked on the models' Hugging
Face pages on 2026-09-24, and on 2026-09-25 for `pyannote/segmentation` and,
in the NLTK data index, for the Punkt models.
