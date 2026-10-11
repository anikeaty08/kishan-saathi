"""Locally served trained leaf classifier (ONNX) behind the leaf-inference protocol.

The checkpoint directory is produced by ``training/train_leaf_classifier.py`` and holds
``leaf_classifier.onnx``, ``labels.json`` and ``metrics.json``. Loading refuses any label
list that differs from the reviewed PlantWild manifest, so a mismatched model can never be
activated by configuration alone.
"""

import asyncio
import io
import json
from pathlib import Path
from typing import Any
from uuid import UUID

import numpy as np
from PIL import Image, ImageFilter, ImageOps

from app.core.errors import ApplicationError
from app.integrations.inference.plantwild_manifest import (
    PLANTWILD_CLASS_NAMES,
    crop_name_for_class,
    disease_name_for_class,
)
from app.integrations.inference.provider import CaseInference, ImageInference, Prediction

_MEAN = np.array((0.485, 0.456, 0.406), dtype=np.float32).reshape(1, 1, 3)
_STD = np.array((0.229, 0.224, 0.225), dtype=np.float32).reshape(1, 1, 3)
_TOP_K = 5
# A farmer-typed plant name only nudges compatible candidates; images stay the evidence.
_PLANT_HINT_BOOST = 1.25
_BLUR_VARIANCE_FLOOR = 60.0
_DARK_MEAN = 40.0
_BRIGHT_MEAN = 225.0


class LocalOnnxModelError(RuntimeError):
    """Raised at start-up when the checkpoint directory is unusable."""


class LocalOnnxLeafInferenceProvider:
    """CPU ONNX Runtime classifier for the 89 reviewed PlantWild classes."""

    def __init__(self, model_dir: Path) -> None:
        import onnxruntime as ort  # type: ignore[import-untyped]

        model_path = model_dir / "leaf_classifier.onnx"
        labels_path = model_dir / "labels.json"
        metrics_path = model_dir / "metrics.json"
        if not (model_path.is_file() and labels_path.is_file()):
            raise LocalOnnxModelError("LEAF_MODEL_FILES_MISSING")
        if tuple(json.loads(labels_path.read_text(encoding="utf-8"))) != PLANTWILD_CLASS_NAMES:
            raise LocalOnnxModelError("LEAF_MODEL_LABELS_MISMATCH")
        metrics: dict[str, Any] = (
            json.loads(metrics_path.read_text(encoding="utf-8")) if metrics_path.is_file() else {}
        )
        self._size = int(metrics.get("image_size", 224))
        self._version = f"{metrics.get('arch', 'convnext')}-{model_dir.name}"
        self._session = ort.InferenceSession(str(model_path), providers=["CPUExecutionProvider"])
        self._input_name = self._session.get_inputs()[0].name

    async def diagnose(
        self,
        *,
        farmer_id: UUID,
        images: tuple[bytes, ...],
        plant_name: str | None,
    ) -> CaseInference:
        del farmer_id
        if not images:
            raise ApplicationError(code="LEAF_MODEL_INVALID_RESPONSE", status_code=502)
        try:
            return await asyncio.to_thread(self._diagnose_sync, images, plant_name)
        except ApplicationError:
            raise
        except Exception as exc:  # noqa: BLE001 - map any runtime failure to a typed 502
            raise ApplicationError(code="LEAF_MODEL_PROVIDER_ERROR", status_code=502) from exc

    async def close(self) -> None:
        return None

    @property
    def version(self) -> str:
        return self._version

    def probabilities(self, decoded: list[Image.Image]) -> np.ndarray:
        """Class probabilities (rows follow PLANTWILD_CLASS_NAMES) for decoded RGB images."""

        batch = np.stack([self._preprocess(image) for image in decoded])
        return _softmax(self._session.run(None, {self._input_name: batch})[0])

    def _diagnose_sync(self, images: tuple[bytes, ...], plant_name: str | None) -> CaseInference:
        decoded = [self.decode(raw) for raw in images]
        probabilities = self.probabilities(decoded)
        hint = _crop_hint(plant_name)
        per_image = tuple(
            ImageInference(
                predictions=self._rank(row, hint),
                quality_score=quality[0],
                quality_flags=quality[1],
            )
            for row, quality in zip(
                probabilities, (self.quality(image) for image in decoded), strict=True
            )
        )
        weights = np.array([item.quality_score + 0.1 for item in per_image], dtype=np.float64)
        fused = (probabilities * (weights / weights.sum())[:, None]).sum(axis=0)
        return CaseInference(
            combined_predictions=self._rank(fused, hint),
            images=per_image,
            model_name="local-onnx-leaf-classifier",
            model_version=self._version,
        )

    @staticmethod
    def decode(raw: bytes) -> Image.Image:
        with Image.open(io.BytesIO(raw)) as image:
            return ImageOps.exif_transpose(image).convert("RGB")

    def _preprocess(self, image: Image.Image) -> np.ndarray:
        resized = ImageOps.contain(image, (10_000, 10_000))
        short = int(self._size * 1.14)
        scale = short / min(resized.size)
        resized = resized.resize(
            (max(short, round(resized.width * scale)), max(short, round(resized.height * scale))),
            Image.Resampling.BICUBIC,
        )
        left = (resized.width - self._size) // 2
        top = (resized.height - self._size) // 2
        crop = resized.crop((left, top, left + self._size, top + self._size))
        array = (np.asarray(crop, dtype=np.float32) / 255.0 - _MEAN) / _STD
        return array.transpose(2, 0, 1).astype(np.float32)

    @staticmethod
    def quality(image: Image.Image) -> tuple[float, tuple[str, ...]]:
        flags: list[str] = []
        if min(image.size) < 224:
            flags.append("low_resolution")
        gray = image.convert("L")
        gray.thumbnail((384, 384))
        brightness = float(np.asarray(gray, dtype=np.float32).mean())
        if brightness < _DARK_MEAN or brightness > _BRIGHT_MEAN:
            flags.append("poor_lighting")
        edges = np.asarray(gray.filter(ImageFilter.FIND_EDGES), dtype=np.float32)
        sharpness = float(edges.var())
        if sharpness < _BLUR_VARIANCE_FLOOR:
            flags.append("blurry")
        score = 1.0 - 0.3 * len(flags)
        if sharpness >= _BLUR_VARIANCE_FLOOR:
            score = min(1.0, score + min(sharpness, 600.0) / 6000.0)
        return round(max(0.05, min(1.0, score)), 3), tuple(flags)

    @staticmethod
    def _rank(probabilities: np.ndarray, hint: str | None) -> tuple[Prediction, ...]:
        adjusted = probabilities.astype(np.float64).copy()
        if hint is not None:
            for index, name in enumerate(PLANTWILD_CLASS_NAMES):
                if crop_name_for_class(name) == hint:
                    adjusted[index] *= _PLANT_HINT_BOOST
            adjusted /= adjusted.sum()
        top = np.argsort(adjusted)[::-1][:_TOP_K]
        return tuple(
            Prediction(
                crop_name=crop_name_for_class(PLANTWILD_CLASS_NAMES[i]),
                disease_name=disease_name_for_class(PLANTWILD_CLASS_NAMES[i]),
                confidence=round(float(adjusted[i]), 4),
            )
            for i in top
        )


def _softmax(logits: np.ndarray) -> np.ndarray:
    shifted = logits - logits.max(axis=1, keepdims=True)
    exp = np.exp(shifted)
    result: np.ndarray = exp / exp.sum(axis=1, keepdims=True)
    return result


def _crop_hint(plant_name: str | None) -> str | None:
    if not plant_name:
        return None
    needle = plant_name.strip().lower()
    crops = {crop_name_for_class(name) for name in PLANTWILD_CLASS_NAMES}
    if needle in crops:
        return needle
    if len(needle) < 3:
        return None
    return next((crop for crop in crops if crop in needle or needle in crop), None)
