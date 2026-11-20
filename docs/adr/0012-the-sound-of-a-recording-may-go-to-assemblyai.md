# The sound of a recording may go to AssemblyAI

The transcriber has two transcription engines: AssemblyAI, an external
service, and WhisperX, which writes the words with Whisper large-v3 on the PC.
AssemblyAI is the default. With AssemblyAI the sound of the recording leaves
the PC, and nothing else: never the picture of a video. It goes to AssemblyAI's
European endpoint, `api.eu.assemblyai.com`, and the transcriber deletes it
there as soon as it has fetched the answer. Recognition, the voice library,
voiceprints, naming and the transcript stay on the PC with either engine. A
person keeps a recording on the PC by choosing WhisperX, for that recording or
in their settings. Decided on 2026-11-20, this replaces in part
[ADR 0001](0001-transcription-stays-on-the-pc.md), which kept every step on
the PC: with WhisperX it still holds.

The constraint went because AssemblyAI may write the words of a recording
better than Whisper does on the PC, and the words are what a person reads. Only
writing the words needs AssemblyAI, and it needs only the sound, so the rest
stays where ADR 0001 put it: the voiceprints and the voice library are
biometric data, and recognition and naming are what tie a voice to a name.

- **AssemblyAI is the default** because it is the engine expected to write
  better words. WhisperX stays for a recording that must not leave the PC, and
  for the trial below.
- **The European endpoint** processes and stores the sound and the transcript
  in the European Union, and AssemblyAI's documentation says that files sent
  there are never used to train its models.
- **Deleting the sound at once** shortens what AssemblyAI keeps: left alone,
  an uploaded file stays up to 48 hours and the transcript AssemblyAI made 30
  days. Deleting that transcript deletes the uploaded file with it.
- **Without a key the transcriber stops and asks for one**, and never falls
  back to WhisperX by itself. A switch nobody chose would hide the missing key
  and leave the person not knowing which engine wrote their transcript.
- **The key lives in a `.env` file on the PC**, the file that already holds
  the build's secret and never enters the repository or the image. Antonio
  holds the AssemblyAI account, so one account answers to AssemblyAI's terms.

What AssemblyAI does with the sound, as read on its pages, is in
[Personal data and external obligations](../product/personal-data-and-obligations.md#the-sound-sent-to-assemblyai).

## The trial

The transcriber migrates to AssemblyAI only if AssemblyAI proves better. The
same recording is transcribed by both engines, and Antonio judges by reading
the two transcripts side by side. The reason for the change is the quality of
the words, so the person who reads the transcripts decides it on real
recordings.

The account is a free one, and AssemblyAI's Terms let it train on what a free
account uploads, even though its documentation exempts the European endpoint.
So during the trial a recording goes to AssemblyAI only if Antonio named it as
non-sensitive, and an agent asks him for one rather than picking it.

## Considered options

- **Keep WhisperX alone**, as ADR 0001 decided: nothing leaves the PC, but the
  words can be no better than Whisper writes them.
- **AssemblyAI alone**: rejected, because a person must be able to keep a
  recording on the PC.
- **Fall back to WhisperX when there is no key**: rejected, for the reason
  above.
- **Send the whole recording**: rejected, because writing the words needs only
  the sound, and the picture of a video may show faces, screens and documents.
- **AssemblyAI's default endpoint**: rejected, because it processes the sound
  in the United States and its documentation exempts from training only the
  European one.

## Consequences

- With AssemblyAI, transcribing needs an internet connection and the key. With
  WhisperX it needs neither, as before.
- Every PC still holds WhisperX and the models of recognition, so the
  transcriber takes as much disk space as before.
- Under [ADR 0002](0002-personal-tool-without-use-policy.md), whoever
  transcribes a recording decides whether its sound may go to AssemblyAI: the
  transcriber sends it unless the person chose WhisperX.
- A change in AssemblyAI's pages about where the sound goes, how long it stays
  or what it may be used for is a reason to review this decision.
