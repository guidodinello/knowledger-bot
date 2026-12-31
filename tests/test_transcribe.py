from pathlib import Path

import pytest

from scripts.transcribe import TranscribeArgs, compute_type_for, most_likely_language, parse_args


def test_cuda_uses_float16_and_cpu_uses_int8() -> None:
    assert compute_type_for("cuda") == "float16"
    assert compute_type_for("cpu") == "int8"


def test_most_likely_language_picks_highest_language_token() -> None:
    logits = [0.0] * 10
    logits[3] = 5.0  # "es"
    logits[7] = 9.0  # a non-language token: must be ignored
    language, probability = most_likely_language(logits, {"en": 2, "es": 3, "de": 4})
    assert language == "es"
    assert 0.9 < probability <= 1.0


def test_only_the_url_is_needed() -> None:
    assert parse_args(["https://youtu.be/x"]) == TranscribeArgs(
        url="https://youtu.be/x",
        output=None,
        model="medium",
        device=None,
        language=None,
        cookies_path=None,
    )


def test_every_option_is_read() -> None:
    argv = ["u", "-o", "out.txt", "--model", "small", "--device", "cpu"]
    argv += ["--language", "es", "--cookies", "cookies.txt"]
    assert parse_args(argv) == TranscribeArgs(
        url="u",
        output=Path("out.txt"),
        model="small",
        device="cpu",
        language="es",
        cookies_path=Path("cookies.txt"),
    )


@pytest.mark.parametrize("size", ["small", "medium", "turbo", "large"])
def test_model_accepts_non_commercial_sizes(size: str) -> None:
    assert parse_args(["u", "--model", size]).model == size


@pytest.mark.parametrize("size", ["medium_pro", "large-v3", "tiny"])
def test_model_rejects_other_sizes(size: str) -> None:
    with pytest.raises(SystemExit):
        parse_args(["u", "--model", size])
