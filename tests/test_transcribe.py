import pytest

from scripts.transcribe import build_parser, compute_type_for, most_likely_language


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


def test_model_defaults_to_medium() -> None:
    args = build_parser().parse_args(["https://youtu.be/x"])
    assert args.model == "medium"
    assert args.language is None
    assert args.device is None


@pytest.mark.parametrize("size", ["small", "medium", "turbo", "large"])
def test_model_accepts_non_commercial_sizes(size: str) -> None:
    assert build_parser().parse_args(["u", "--model", size]).model == size


@pytest.mark.parametrize("size", ["medium_pro", "large-v3", "tiny"])
def test_model_rejects_other_sizes(size: str) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["u", "--model", size])
