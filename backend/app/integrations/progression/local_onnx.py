"""Local visual-progression comparison built on the trained leaf classifier.

No public dataset pairs the same leaf across time, so this comparator does not pretend to be
an end-to-end trained temporal model. It measures two things per timepoint and compares them:

* the trained classifier's probability that the leaf is diseased (1 minus the probability
  mass on the reviewed healthy "<crop> leaf" classes), and
* the share of leaf pixels that are yellow or brown, a direct symptom-area measurement.

The output uses only the typed evidence, limitation and recommendation codes of the
progression contract and never names a disease.
"""

import asyncio
from uuid import uuid4

import numpy as np
from PIL import Image

from app.core.errors import ApplicationError
from app.integrations.inference.local_onnx import LocalOnnxLeafInferenceProvider
from app.integrations.inference.plantwild_manifest import (
    PLANTWILD_CLASS_NAMES,
    disease_name_for_class,
)
from app.integrations.progression.provider import (
    ProgressionAnalysis,
    ProgressionEvidenceCode,
    ProgressionImageQuality,
    ProgressionLimitationCode,
    ProgressionRecommendationCode,
    ProgressionRequest,
    ProgressionResult,
    ProgressionTrend,
)

_HEALTHY_INDEXES = np.array(
    [i for i, name in enumerate(PLANTWILD_CLASS_NAMES) if disease_name_for_class(name) == "healthy"]
)
# Weighting and thresholds were chosen on held-out PlantWild healthy/diseased pairs
# (see training/evaluate_progression.py); keep them in sync with that evaluation.
_DISEASE_WEIGHT = 0.7
_AREA_WEIGHT = 0.3
_AREA_SCALE = 2.5
_UNCHANGED_BAND = 0.12
_COMPONENT_CHANGE = 0.05
_LIGHTING_GAP = 45.0


def symptom_fractions(image: Image.Image) -> tuple[float, float, float]:
    """Return (yellow share, brown share, mean brightness) over the plant-tissue pixels."""

    small = image.copy()
    small.thumbnail((256, 256))
    hsv = np.asarray(small.convert("HSV"), dtype=np.float32)
    hue = hsv[..., 0] * (360.0 / 255.0)
    saturation = hsv[..., 1] / 255.0
    value = hsv[..., 2] / 255.0
    tissue = (saturation > 0.18) & (value > 0.12) & (hue < 170)
    count = int(tissue.sum())
    brightness = float(np.asarray(small.convert("L"), dtype=np.float32).mean())
    if count < 200:
        return 0.0, 0.0, brightness
    yellow = tissue & (hue >= 38) & (hue < 65) & (saturation > 0.3)
    brown = tissue & (hue < 38) & (value < 0.75)
    return float(yellow.sum()) / count, float(brown.sum()) / count, brightness


class LocalProgressionProvider:
    """Compare earlier and later image groups with the shared local classifier session."""

    def __init__(self, classifier: LocalOnnxLeafInferenceProvider) -> None:
        self._classifier = classifier

    async def compare(self, request: ProgressionRequest) -> ProgressionResult:
        if not request.earlier_images or not request.later_images:
            raise ApplicationError(code="PROGRESSION_PROVIDER_INVALID_RESPONSE", status_code=502)
        try:
            analysis = await asyncio.to_thread(self._compare_sync, request)
        except ApplicationError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface runtime failure as a typed 502
            raise ApplicationError(code="PROGRESSION_PROVIDER_ERROR", status_code=502) from exc
        return ProgressionResult(
            analysis=analysis,
            provider_response_id=f"local-{uuid4().hex}",
            model=f"local-progression-{self._classifier.version}",
        )

    async def close(self) -> None:
        return None

    def _measure(self, contents: list[bytes]) -> tuple[float, float, float, float, list[str]]:
        decoded = [self._classifier.decode(raw) for raw in contents]
        probabilities = self._classifier.probabilities(decoded)
        disease = float((1.0 - probabilities[:, _HEALTHY_INDEXES].sum(axis=1)).mean())
        fractions = np.array([symptom_fractions(image) for image in decoded])
        flags = [flag for image in decoded for flag in self._classifier.quality(image)[1]]
        return (
            disease,
            float(fractions[:, 0].mean()),
            float(fractions[:, 1].mean()),
            float(fractions[:, 2].mean()),
            flags,
        )

    def _compare_sync(self, request: ProgressionRequest) -> ProgressionAnalysis:
        e_disease, e_yellow, e_brown, e_light, e_flags = self._measure(
            [item.content for item in request.earlier_images]
        )
        l_disease, l_yellow, l_brown, l_light, l_flags = self._measure(
            [item.content for item in request.later_images]
        )
        return analyse(
            earlier=(e_disease, e_yellow, e_brown, e_light, e_flags),
            later=(l_disease, l_yellow, l_brown, l_light, l_flags),
        )


Measurement = tuple[float, float, float, float, list[str]]


def progression_score(earlier: Measurement, later: Measurement) -> float:
    """Signed change score: positive means visibly worse, negative means better."""

    area_change = (later[1] + later[2]) - (earlier[1] + earlier[2])
    return _DISEASE_WEIGHT * (later[0] - earlier[0]) + _AREA_WEIGHT * _AREA_SCALE * area_change


def analyse(*, earlier: Measurement, later: Measurement) -> ProgressionAnalysis:
    limitations: list[ProgressionLimitationCode] = []
    if earlier[4]:
        limitations.append(ProgressionLimitationCode.EARLIER_IMAGE_QUALITY)
    if later[4]:
        limitations.append(ProgressionLimitationCode.LATER_IMAGE_QUALITY)
    if abs(earlier[3] - later[3]) > _LIGHTING_GAP:
        limitations.append(ProgressionLimitationCode.DIFFERENT_LIGHTING)
    sufficient = not ({"blurry", "low_resolution"} & set(earlier[4] + later[4]))

    score = progression_score(earlier, later)
    if not sufficient:
        trend = ProgressionTrend.UNCLEAR
    elif abs(score) < _UNCHANGED_BAND:
        trend = ProgressionTrend.UNCHANGED
    elif score > 0:
        trend = ProgressionTrend.WORSENING
    else:
        trend = ProgressionTrend.IMPROVING

    evidence: list[ProgressionEvidenceCode] = []
    area_change = (later[1] + later[2]) - (earlier[1] + earlier[2])
    if area_change > _COMPONENT_CHANGE:
        evidence.append(ProgressionEvidenceCode.AFFECTED_AREA_INCREASED)
    elif area_change < -_COMPONENT_CHANGE:
        evidence.append(ProgressionEvidenceCode.AFFECTED_AREA_REDUCED)
    else:
        evidence.append(ProgressionEvidenceCode.AFFECTED_AREA_SIMILAR)
    for change, up, down in (
        (
            later[1] - earlier[1],
            ProgressionEvidenceCode.YELLOWING_INCREASED,
            ProgressionEvidenceCode.YELLOWING_REDUCED,
        ),
        (
            later[2] - earlier[2],
            ProgressionEvidenceCode.BROWNING_INCREASED,
            ProgressionEvidenceCode.BROWNING_REDUCED,
        ),
    ):
        if change > _COMPONENT_CHANGE:
            evidence.append(up)
        elif change < -_COMPONENT_CHANGE:
            evidence.append(down)
    if trend in {ProgressionTrend.UNCHANGED, ProgressionTrend.UNCLEAR} and len(evidence) == 1:
        evidence.append(ProgressionEvidenceCode.NO_RELIABLE_VISIBLE_DIFFERENCE)

    recommendations = [ProgressionRecommendationCode.MONITOR_SAME_LEAF]
    if trend is ProgressionTrend.WORSENING:
        recommendations.append(ProgressionRecommendationCode.CONSULT_LOCAL_EXPERT_IF_WORSENING)
        recommendations.append(ProgressionRecommendationCode.USE_CLEAN_HANDS_AND_TOOLS)
    retake: list[ProgressionRecommendationCode] = []
    if ProgressionLimitationCode.DIFFERENT_LIGHTING in limitations:
        retake.append(ProgressionRecommendationCode.RETAKE_SAME_LIGHTING)
    if not sufficient:
        retake.append(ProgressionRecommendationCode.RETAKE_SAME_ANGLE)

    if trend is ProgressionTrend.UNCLEAR:
        confidence = 0.2
    elif trend is ProgressionTrend.UNCHANGED:
        confidence = 0.55
    else:
        confidence = min(0.9, 0.5 + abs(score))
    if limitations:
        confidence *= 0.8
    return ProgressionAnalysis(
        trend=trend,
        confidence=round(confidence, 3),
        evidence=evidence[:8],
        limitations=limitations[:8],
        recommendations=(recommendations + retake)[:8],
        image_quality=ProgressionImageQuality(
            sufficient_for_comparison=sufficient,
            earlier_issues=[ProgressionLimitationCode.EARLIER_IMAGE_QUALITY] if earlier[4] else [],
            later_issues=[ProgressionLimitationCode.LATER_IMAGE_QUALITY] if later[4] else [],
            retake_guidance=retake,
        ),
    )
