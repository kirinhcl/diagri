from pathlib import Path

from growbridge.archive import models, models_base

MODELS = Path(__file__).resolve().parents[2] / "src" / "growbridge" / "archive" / "models.py"


def test_archive_models_stays_within_800_lines():
    assert len(MODELS.read_text().splitlines()) <= 800


def test_the_base_model_and_helpers_are_still_importable_from_models():
    for name in (
        "Model",
        "STORED",
        "non_finite_paths",
        "require_finite",
        "is_input",
        "refuse_repeats",
        "refuse_below",
        "refuse_above",
    ):
        assert getattr(models, name) is getattr(models_base, name)
