"""Transcribe a YouTube video or Instagram Reel using yt-dlp + CrisperWhisper 2.0.

Usage:
    scripts/transcribe.sh <url> [-o out.txt] [--model medium] [--device cuda|cpu]
                          [--cookies cookies.txt] [--language es]

Instagram Reels have no caption API and sit behind a login-wall even when publicly
viewable in a browser — pass --cookies with a Netscape-format cookie file (e.g. exported
via a "Get cookies.txt" browser extension while logged into an account that can view the
Reel). --language defaults to auto-detection; pass a code (es, en, ...) to force it.

Transcribes in CrisperWhisper's "intended" mode: the clean text the speaker meant, without
fillers, stutters or false starts. CrisperWhisper has no language auto-detection of its own,
so without --language this script asks the underlying Whisper model to detect it from the
first 30 seconds of audio, as faster-whisper did.

Licence: the crisperwhisper package is MIT, but the CrisperWhisper 2.0 model weights are under
the Nyra Health Non-Commercial Research License (free for research and other non-commercial
use, commercial use needs a licence from Nyra). Fine for personal use; don't use this script
for commercial work.

Setup (one-time). Linux x86_64 only, Python 3.14 only: the ctranslate2-crisperwhisper fork
it needs ships wheels only for Linux x86_64, and none yet for Python 3.15.
    uv venv --python 3.14 .venv-transcribe
    uv pip install --python .venv-transcribe/bin/python 'crisperwhisper[ct2,convert]' yt-dlp

Python 3.13 fails at import with NameError, because annotations name the TYPE_CHECKING-only
CrisperWhisperModel unquoted and only 3.14 evaluates them lazily: recreate an older
.venv-transcribe with `uv venv --clear --python 3.14 .venv-transcribe`, then the install line above.

The [convert] extra (torch + transformers) is only needed the first time a model size and
compute type is used: the Hugging Face checkpoint is converted once into
~/.cache/crisperwhisper/ (or $CRISPERWHISPER_CACHE). crisperwhisper preloads the CUDA 12
cuBLAS from the venv itself, so no LD_LIBRARY_PATH setup is needed.
"""

import argparse
import logging
import math
import subprocess  # nosec B404 - local CLI tool, not exposed to untrusted input
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from crisperwhisper import CrisperWhisperModel

logger = logging.getLogger(__name__)

# The CrisperWhisper 2.0 sizes whose weights are under the non-commercial research licence.
# The *_pro variants are commercial-licence only, so they are left out on purpose.
MODEL_SIZES = ("small", "medium", "turbo", "large")


@dataclass(frozen=True, slots=True)
class TranscribeArgs:
    url: str
    output: Path | None
    model: str
    device: str | None
    language: str | None
    cookies_path: Path | None


def _run_ytdlp(args: list[str], output_dir: Path) -> Path:
    result = subprocess.run(  # nosec B603 - args built from this script's own CLI arguments, not untrusted input
        args,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = [line for line in result.stdout.strip().split("\n") if line]
    return Path(lines[-1]) if lines else output_dir / "audio.wav"


def _build_args(url: str, output_dir: Path, extra_flags: list[str] | None = None) -> list[str]:
    return [
        "yt-dlp",
        *(extra_flags or []),
        "-x",
        "--audio-format",
        "wav",
        "--audio-quality",
        "0",
        "-o",
        str(output_dir / "%(id)s.%(ext)s"),
        "--print",
        "after_move:filepath",
        "--no-simulate",
        url,
    ]


def _default_args(url: str, output_dir: Path) -> list[str]:
    return _build_args(url, output_dir)


def _android_fallback_args(url: str, output_dir: Path) -> list[str]:
    return _build_args(
        url,
        output_dir,
        ["--extractor-args", "youtube:player_client=android", "-f", "18"],
    )


def _cookies_args(url: str, output_dir: Path, cookies_path: Path) -> list[str]:
    return _build_args(url, output_dir, ["--cookies", str(cookies_path)])


def download_audio(url: str, output_dir: Path, cookies_path: Path | None = None) -> Path:
    logger.info("Downloading audio from %s ...", url)

    if cookies_path is not None:
        # Cookies auth replaces both YouTube strategies entirely: a failed cookie auth
        # won't succeed on retry, and the android fallback's extractor args are
        # YouTube-only, so they'd just waste a request against Instagram's login-wall.
        strategies = [("cookies", lambda u, d: _cookies_args(u, d, cookies_path))]
    else:
        strategies = [
            ("default", _default_args),
            ("android fallback", _android_fallback_args),
        ]

    for label, build_args in strategies:
        try:
            path = _run_ytdlp(build_args(url, output_dir), output_dir)
            logger.info("Downloaded with %s strategy: %s", label, path)
            return path
        except subprocess.CalledProcessError as e:
            logger.warning("%s strategy failed (exit %d)", label, e.returncode)

    raise RuntimeError(
        f"All download strategies failed for {url}. Try a newer yt-dlp version or use --cookies.",
    )


def compute_type_for(device: str) -> str:
    """CTranslate2 runs float16 on CUDA; on CPU it has no float16, so use int8."""
    return "float16" if device == "cuda" else "int8"


def _pick_device() -> str:
    import ctranslate2

    gpu_count = ctranslate2.get_cuda_device_count()
    if gpu_count > 0:
        logger.info("GPU detected (%d device(s))", gpu_count)
        return "cuda"
    logger.info("No GPU detected — using CPU")
    return "cpu"


def _supported_languages(model: CrisperWhisperModel) -> dict[str, int]:
    """Language code -> its Whisper language token id, e.g. {"es": 50262, ...}."""
    # _engine is private: CrisperWhisperModel exposes no language list or detection API.
    # backend="ct2" in _load_model guarantees it is a CT2Engine.
    return dict(model._engine._lang_ids)  # pyright: ignore[reportPrivateUsage]


def most_likely_language(logits: Sequence[float], lang_ids: dict[str, int]) -> tuple[str, float]:
    """Pick the language whose token Whisper ranks highest right after <|startoftranscript|>.

    ``logits`` is the decoder's output over the whole vocabulary. Returns the code and its
    probability among the language tokens only.
    """
    scores = {code: float(logits[token_id]) for code, token_id in lang_ids.items()}
    top = max(scores.values())
    weights = {code: math.exp(score - top) for code, score in scores.items()}
    best = max(weights, key=lambda code: weights[code])
    return best, weights[best] / sum(weights.values())


def _detect_language(model: CrisperWhisperModel, audio_path: Path) -> str:
    """Detect the spoken language from the first 30 s, like faster-whisper does.

    CrisperWhisperModel.transcribe() defaults to English and has no auto-detection.
    ctranslate2's Whisper.detect_language() fails on the converted model (its config.json
    has no lang_ids), so this does Whisper's own detection by hand: one decoder step
    after <|startoftranscript|>, restricted to the language tokens.
    """
    import ctranslate2
    import numpy as np
    from crisperwhisper.audio import load_audio

    engine = model._engine  # pyright: ignore[reportPrivateUsage]
    # extract_features() keeps the first 30 s; prefill() is a ctranslate2-crisperwhisper API.
    features = engine.extract_features(load_audio(str(audio_path)))
    _state, logits = engine.model.prefill(features, [engine.sot_id])
    row = np.array(logits.to(ctranslate2.DataType.float32).to_device(ctranslate2.Device.cpu))
    language, probability = most_likely_language(
        row.reshape(-1, row.shape[-1])[-1].tolist(),
        _supported_languages(model),
    )
    logger.info("Detected language %s (p=%.2f)", language, probability)
    return language


def _load_model(model_size: str, device: str) -> CrisperWhisperModel:
    from crisperwhisper import CrisperWhisperModel

    compute_type = compute_type_for(device)
    logger.info("Loading CrisperWhisper %s (%s, %s) ...", model_size, device, compute_type)
    return CrisperWhisperModel(model_size, backend="ct2", device=device, compute_type=compute_type)


def transcribe(
    audio_path: Path,
    model_size: str = "medium",
    device: str | None = None,
    language: str | None = None,
) -> str:
    model = _load_model(model_size, device or _pick_device())

    if language is None:
        language = _detect_language(model, audio_path)
    elif language not in _supported_languages(model):
        # transcribe() would silently drop an unknown code from the decoder prompt.
        raise ValueError(f"Unsupported language code: {language!r}")

    logger.info("Transcribing (language=%s, mode=intended) ...", language)
    result = model.transcribe(str(audio_path), language=language, mode="intended")
    return result.text.strip()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Transcribe a YouTube video or Instagram Reel with CrisperWhisper 2.0",
    )
    parser.add_argument("url", help="YouTube or Instagram Reel URL")
    parser.add_argument("-o", "--output", help="Output file (default: stdout)")
    parser.add_argument(
        "--model",
        default="medium",
        choices=MODEL_SIZES,
        help="CrisperWhisper 2.0 model size (default: medium)",
    )
    parser.add_argument("--device", choices=["cuda", "cpu"], help="Override device auto-detection")
    parser.add_argument(
        "--cookies",
        help=(
            "Netscape-format cookies file (required for Instagram; not required for "
            "YouTube, but if provided it replaces the default YouTube download strategy)"
        ),
    )
    parser.add_argument(
        "--language",
        help="Force transcription language (e.g. es, en); default: auto-detect",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> TranscribeArgs:
    args = build_parser().parse_args(argv)
    return TranscribeArgs(
        url=args.url,
        output=Path(args.output) if args.output else None,
        model=args.model,
        device=args.device,
        language=args.language,
        cookies_path=Path(args.cookies) if args.cookies else None,
    )


def main() -> None:
    options = parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    cookies_path = options.cookies_path
    if cookies_path is not None and not cookies_path.exists():
        raise FileNotFoundError(f"Cookies file not found: {cookies_path}")
    with tempfile.TemporaryDirectory(prefix="whisper_") as tmp:
        audio_path = download_audio(options.url, Path(tmp), cookies_path=cookies_path)
        text = transcribe(
            audio_path,
            model_size=options.model,
            device=options.device,
            language=options.language,
        )

    if options.output:
        options.output.write_text(text, encoding="utf-8")
        print(f"Saved to {options.output}")
    else:
        sys.stdout.write(text)
        sys.stdout.write("\n")


if __name__ == "__main__":
    main()
