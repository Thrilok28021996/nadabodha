# Record properly, file properly, then pick the model

Status: approved by the user (2026-12-01). Four staged PRs, each independently
reviewable. English only. Everything local.

Previous plan (dictation latency + MLX backend, completed): see
`docs/plan-dictation-latency-2026-11.md`.

## Why

Two jobs, two different failures.

**Dictation** works but is slow and has no live feedback: Option+Space starts,
the whole take is decoded after you stop, and the text lands 1.1-1.3 s later
with nothing visible in between.

**Meetings** are worse than they look. Three defects, all verified in the code:

1. `system_audio.py:57` sums the mic and system tracks at index 0, while
   `main_window.py:609-612` starts the microphone first and `system_audio.py:116`
   then sleeps 1.2 s for the ScreenCaptureKit helper. The two tracks are shifted
   against each other by the helper's start-up time, so "both sides in one
   transcript" ships a flammed mix that degrades every transcript.
2. Mic audio lives in RAM until stop (`recorder.py:125`, frames accumulate in a
   list). A crash loses the whole meeting. The system-audio track is already
   streamed to disk by the Swift helper, so the two halves have different
   durability.
3. `output.py:26` stamps recording, transcript and summary at their own save
   moments, so one meeting becomes three unrelated files with no link. The
   Library lists them as separate rows.

## Decisions taken by the user

1. **English only.** No Indic, no multilingual requirement.
2. **Final paste <= 1.0 s after stop**; first partial text <= 700 ms.
3. **Dictation keeps no audio.** The take is written to `staging/` while it
   records (so a crash is still recoverable) and deleted the moment its text is
   delivered. Nothing is retained afterwards, however long the take was.
4. **Meetings keep audio**, on disk, streamed during capture.
5. **No speaker labels**, no diarization, no meeting auto-detection.
   Recording starts from ⌘⇧R or the button, as today.
6. **Storage: one folder per day**, transcript and summary in one Markdown
   file. Imports get their own folder and their source audio is copied in.
7. **Clean slate.** Existing files are not migrated; they stay on disk but the
   app stops listing them.
8. **Library is rewritten** in this round.
9. **All speech models move to MLX.** The summariser stays on LM Studio.
10. **A bake-off decides the model.** No hand-corrected ground truth exists, so
    no WER claim: the user reads the outputs side by side and picks.
11. **If the winner covers both jobs, Whisper is dropped entirely.**
12. Native (Swift) helper code may be changed to support alignment.

## Target layout

```
<output_dir>/
  2026-12-01/
    dictation.md                 "# 2026-12-01" then "## 17:03" per take
    meeting-17-03.md             frontmatter + ## Transcript + ## Summary
    meeting-17-03.wav            kept
  imported/
    2026-12-01-customer-call.md
    2026-12-01-customer-call.wav  copy of the dropped-in file
```

`dictation.md` is a log: the day's date as its heading, then one `## HH:MM`
heading per take with that take's text. Dictation writes no segments, so no
SRT/VTT exists for it — segments belong to meetings.

A note is identified by filename stem: `meeting-17-03.md` and
`meeting-17-03.wav` are the same note. Frontmatter carries title, date,
source, duration and model so nothing depends on a database.

## Stage 1 - record properly (alignment + durability)

Branch: `agent/record-alignment-durability-1201a`

1. **Stream the mic to disk during capture.** Write raw PCM frames as they
   arrive (writer thread, not the PortAudio callback) so `kill -9` leaves the
   audio recoverable. Finalise into a WAV on stop.
2. **Measure the real offset.** `native/system_audio.swift` reports
   `CACurrentMediaTime()` at its first audio buffer on stderr; the mic recorder
   records the same clock at its first block. Mixing pads the later track by the
   measured offset instead of summing at index 0.
3. **Recover unfinished takes.** Captures live in an app-data staging area with
   a `take.json` (start time, sources). On launch the app offers to transcribe
   whoever is left over, up to the audio that actually exists, and files it as a
   normal note.

**Acceptance:** mic/system offset < 20 ms on a real dual-track take;
`kill -9` mid-take yields playable audio and a transcript after relaunch;
`pytest tests -q` and `--self-test` green.

## Stage 2 - storage + Library

1. `svara/output.py`: day folders, note filenames, frontmatter, one `.md` per
   note holding transcript and summary.
2. `svara/library.py` + `svara/ui/library_dialog.py`: rewrite. One row per
   note (date, title, source), actions Open / Re-transcribe / Reveal / Delete.
3. `main_window.py`: autosave and summary writes target the note file.
   `recordings/`, `transcripts/`, `summaries/` stop being written. Dictation
   stops going through the recording-save path entirely: it appends to the
   day's `dictation.md` under a `## HH:MM` heading and discards its staging
   audio once the text has been delivered.

**Acceptance:** a recording produces `meeting-HH-MM.{md,wav}` with the summary
appended into the same file; a dictation take appends under a `## HH:MM`
heading and leaves no audio behind; the Library lists notes and its actions
work; no code path still writes the old layout.

## Stage 3 - model bake-off and adoption

1. `scripts/bench_models.py`: the same 6 real recordings through the current
   Whisper MLX path, the CPU beam-5 path, and Fluid Speech Pro on MLX. Prints
   wall-clock per file and the three transcripts side by side.
2. The user picks. The winner is adopted for dictation and meetings.
3. If the winner covers both, remove the Whisper backends and dependencies.
   `Transcriber.plan()` stays as the seam so the choice remains reversible.

Fluid Speech Pro: 0.63 B, FastConformer-TDT, CC-BY-4.0, 25 European languages,
MLX weights ~1.3 GB, loaded through its own `load()` helper (plain
`parakeet_mlx.from_pretrained` refuses the weights). Its published numbers are
self-reported; the bake-off exists because they cannot be trusted as-is.

**Acceptance:** the pick and the measured wall-clock are recorded here; gates
green; transcription of a 10 s dictation take meets the 1.0 s bar, or the
measured number is reported and Stage 4 pulls in-speech decoding forward.

## Stage 4 - streaming partials

1. Partial text appears in the floating pill only (never typed into the target
   app). The final text still comes from the batch pass and is pasted once.
2. First partial <= 700 ms after speech starts.

**Acceptance:** measured first-partial latency; final paste <= 1.0 s; the final
string is identical to the batch result for the same audio; no regression to
the paste path.

## Out of scope

Speaker labels and diarization, meeting auto-detection, summariser rewrite
(the template is already user-editable in Settings), Indic/multilingual
support, migrating existing files, SRT/VTT redesign (export keeps working for
meetings; dictation has no segments to export), cloud, signing/notarisation.

## Risks

- **1.0 s final may not be reachable** while keeping a batch-identical string.
  The number gets measured and reported, not papered over.
- **Fluid Speech Pro's MLX path is third-party.** Its loader is not the plain
  `parakeet_mlx` one, and its benchmark claims come from its authors.
- **Dropping Whisper removes the 99-language fallback.** Accepted: English only.
- **CC-BY-4.0 attribution** is required if the build ever leaves this machine.
- **Recovery can mis-file a take** dated by its capture time rather than the
  day it was recovered. Notes carry the capture date for that reason.
