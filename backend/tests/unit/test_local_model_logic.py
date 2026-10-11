"""Model-free checks for the local ONNX leaf classifier and progression comparator."""

import numpy as np
from PIL import Image

from app.integrations.inference.local_onnx import (
    LocalOnnxLeafInferenceProvider,
    _crop_hint,
)
from app.integrations.inference.plantwild_manifest import PLANTWILD_CLASS_NAMES
from app.integrations.progression.local_onnx import analyse, symptom_fractions
from app.integrations.progression.provider import (
    ProgressionEvidenceCode,
    ProgressionLimitationCode,
    ProgressionRecommendationCode,
    ProgressionTrend,
)


def test_plant_hint_matches_known_crops_only() -> None:
    assert _crop_hint("Tomato") == "tomato"
    assert _crop_hint("  bell pepper plant ") == "bell pepper"
    assert _crop_hint("to") is None
    assert _crop_hint("spaceship") is None
    assert _crop_hint(None) is None


def test_plant_hint_reranks_but_does_not_replace_image_evidence() -> None:
    probabilities = np.full(len(PLANTWILD_CLASS_NAMES), 0.001)
    strong = PLANTWILD_CLASS_NAMES.index("potato late blight")
    weak = PLANTWILD_CLASS_NAMES.index("tomato late blight")
    probabilities[strong], probabilities[weak] = 0.6, 0.2
    probabilities /= probabilities.sum()

    ranked = LocalOnnxLeafInferenceProvider._rank(probabilities, "tomato")

    assert ranked[0].crop_name == "potato"
    assert ranked[1].crop_name == "tomato"
    assert sum(item.confidence for item in ranked) <= 1.0001
    assert all(a.confidence >= b.confidence for a, b in zip(ranked, ranked[1:], strict=False))


def test_quality_flags_dark_flat_and_small_images() -> None:
    score, flags = LocalOnnxLeafInferenceProvider.quality(Image.new("RGB", (120, 120), (5, 5, 5)))
    assert {"low_resolution", "poor_lighting", "blurry"} <= set(flags)
    assert score < 0.3


def test_quality_accepts_a_sharp_well_lit_image() -> None:
    # A fine checkerboard: sharp edges everywhere and mid-range brightness.
    pattern = (np.indices((400, 400)).sum(axis=0) % 2).astype(np.uint8)
    pixels = np.stack([pattern * 140 + 60] * 3, axis=-1).astype(np.uint8)
    score, flags = LocalOnnxLeafInferenceProvider.quality(Image.fromarray(pixels))
    assert flags == ()
    assert score > 0.9


def test_symptom_fractions_separate_green_yellow_and_brown_tissue() -> None:
    green = Image.new("RGB", (64, 64), (40, 160, 40))
    yellow = Image.new("RGB", (64, 64), (220, 200, 40))
    brown = Image.new("RGB", (64, 64), (120, 60, 20))
    assert symptom_fractions(green)[:2] == (0.0, 0.0)
    assert symptom_fractions(yellow)[0] > 0.9
    assert symptom_fractions(brown)[1] > 0.9


def test_worsening_when_disease_probability_and_lesion_area_grow() -> None:
    result = analyse(earlier=(0.1, 0.02, 0.01, 120.0, []), later=(0.9, 0.2, 0.15, 125.0, []))
    assert result.trend is ProgressionTrend.WORSENING
    assert ProgressionEvidenceCode.AFFECTED_AREA_INCREASED in result.evidence
    assert ProgressionRecommendationCode.CONSULT_LOCAL_EXPERT_IF_WORSENING in result.recommendations


def test_improving_and_unchanged_trends() -> None:
    improving = analyse(earlier=(0.9, 0.2, 0.2, 120.0, []), later=(0.1, 0.02, 0.0, 120.0, []))
    unchanged = analyse(earlier=(0.5, 0.1, 0.1, 120.0, []), later=(0.52, 0.1, 0.1, 120.0, []))
    assert improving.trend is ProgressionTrend.IMPROVING
    assert unchanged.trend is ProgressionTrend.UNCHANGED
    assert ProgressionEvidenceCode.AFFECTED_AREA_SIMILAR in unchanged.evidence


def test_blurry_images_force_an_unclear_trend_with_retake_guidance() -> None:
    result = analyse(earlier=(0.1, 0.0, 0.0, 120.0, []), later=(0.9, 0.3, 0.3, 30.0, ["blurry"]))
    assert result.trend is ProgressionTrend.UNCLEAR
    assert result.image_quality.sufficient_for_comparison is False
    assert ProgressionLimitationCode.DIFFERENT_LIGHTING in result.limitations
    assert ProgressionRecommendationCode.RETAKE_SAME_ANGLE in result.recommendations
