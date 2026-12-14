# Transcription Plan: CrisperWhisper + yt-dlp fallback

**Context**: Some YouTube videos don't have captions. We download the audio with `yt-dlp`, transcribe it with CrisperWhisper 2.0 in a dedicated `.venv-transcribe` (see Dependencies), all locally (not on the VPS), and upload via `claude-client`.

## Pipeline

```
YouTube URL
    │
    ▼
1. yt-dlp ─── download best audio ───→ audio.wav
    │
    ▼
2. CrisperWhisper 2.0 medium ─── transcribe ("intended" mode, language auto-detected or --language) ───→ plain text
    │
    ▼
3. claude-client docs upload <project_id> transcript.txt ───→ Claude project KB
```

## Script: `scripts/transcribe.py`

Lives in the knowledger project so it's available for future use.

```python
# Uses yt-dlp to download audio + CrisperWhisper 2.0 to transcribe
# Output: plain text (CrisperWhisper's stitched transcript, no timestamps)

yt-dlp → audio file → CrisperWhisperModel("medium", backend="ct2",
                                          compute_type="float16" on GPU / "int8" on CPU)
                     → transcribe(language=..., mode="intended").text → write .txt
```

## Fallback strategy

Some YouTube videos (members-only, restricted) don't expose formats with the default web client:

1. **Default**: standard yt-dlp with best audio extraction
2. **Fallback**: `--extractor-args "youtube:player_client=android" -f "18"` — uses the Android client which often exposes formats the web client hides

## Upload

```bash
claude-client docs upload <uuid> out.txt --name "Title"
```

## Why CrisperWhisper

Measured in #128: on 10 TED clips (5 es, 5 en), CrisperWhisper 2.0 medium in "intended" mode
scored 4.0% / 2.2% WER (es / en) at 31x real time, against 5.8% / 2.3% at 17x for
faster-whisper medium, on a 6 GB laptop GPU. "Intended" mode drops fillers and stutters,
which is what a knowledge-base transcript wants.

CrisperWhisper has no language auto-detection of its own; without `--language` the script
runs Whisper's language-token step on the first 30 s of audio.

**Licence:** the model weights are under the Nyra Health Non-Commercial Research License.
Personal use is fine; commercial use needs a licence from Nyra.

## Dependencies

A dedicated venv, on Python 3.12 or 3.13 (the `ctranslate2-crisperwhisper` fork has no wheel
for newer Pythons yet):

```bash
uv venv --python 3.13 .venv-transcribe
uv pip install --python .venv-transcribe/bin/python 'crisperwhisper[ct2,convert]' yt-dlp
```

`[convert]` (torch + transformers) is only used the first time a model size and compute type
runs, to convert the checkpoint into `~/.cache/crisperwhisper/`. Then run:

```bash
scripts/transcribe.sh <url> [--language es] [--device cpu] [-o out.txt]
```
