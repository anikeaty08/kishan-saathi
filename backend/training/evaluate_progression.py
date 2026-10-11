"""Evaluate the local progression comparator on held-out PlantWild test-split pairs.

Pairs are built per crop from the official *test* split only (never seen in training):
healthy -> diseased must read ``worsening``, diseased -> healthy ``improving`` and
healthy -> healthy ``unchanged``. This is a proxy for real same-leaf time series, which no
public dataset provides; report it as such.

    python evaluate_progression.py --model-dir RUN_DIR --data IMAGES_DIR --split-file trainval.txt
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.integrations.inference.local_onnx import LocalOnnxLeafInferenceProvider  # noqa: E402
from app.integrations.inference.plantwild_manifest import (  # noqa: E402
    crop_name_for_class,
    disease_name_for_class,
)
from app.integrations.progression.local_onnx import LocalProgressionProvider  # noqa: E402
from app.integrations.progression.provider import (  # noqa: E402
    ProgressionImage,
    ProgressionRequest,
)


def _image(path: Path, when: datetime) -> ProgressionImage:
    return ProgressionImage(image_id=uuid4(), content=path.read_bytes(), captured_at=when)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--split-file", type=Path, required=True)
    parser.add_argument("--pairs-per-kind", type=int, default=150)
    parser.add_argument("--seed", type=int, default=11)
    args = parser.parse_args()

    healthy: dict[str, list[Path]] = {}
    diseased: dict[str, list[Path]] = {}
    for line in args.split_file.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        relative, _class_id, mode = line.rsplit("=", 2)
        if mode != "0":
            continue
        folder = relative.split("/", 1)[0]
        bucket = healthy if disease_name_for_class(folder) == "healthy" else diseased
        bucket.setdefault(crop_name_for_class(folder), []).append(args.data / relative)

    crops = sorted(set(healthy) & set(diseased))
    rng = random.Random(args.seed)
    provider = LocalProgressionProvider(LocalOnnxLeafInferenceProvider(args.model_dir))
    earlier_at = datetime(2026, 1, 1, tzinfo=UTC)
    later_at = earlier_at + timedelta(days=7)
    confusion: dict[str, Counter[str]] = {}
    for expected in ("worsening", "improving", "unchanged"):
        counts: Counter[str] = Counter()
        for _ in range(args.pairs_per_kind):
            crop = rng.choice(crops)
            if expected == "worsening":
                first, second = rng.choice(healthy[crop]), rng.choice(diseased[crop])
            elif expected == "improving":
                first, second = rng.choice(diseased[crop]), rng.choice(healthy[crop])
            else:
                first, second = rng.sample(healthy[crop], 2) if len(healthy[crop]) > 1 else (
                    healthy[crop][0],
                    healthy[crop][0],
                )
            result = await provider.compare(
                ProgressionRequest(
                    farmer_id=uuid4(),
                    earlier_images=(_image(first, earlier_at),),
                    later_images=(_image(second, later_at),),
                    response_language="en",
                )
            )
            counts[result.analysis.trend.value] += 1
        confusion[expected] = counts
        print(expected, dict(counts), flush=True)

    total = sum(sum(c.values()) for c in confusion.values())
    correct = sum(confusion[kind][kind] for kind in confusion)
    wrong_direction = confusion["worsening"]["improving"] + confusion["improving"]["worsening"]
    summary = {
        "pairs": total,
        "accuracy": correct / total,
        "opposite_direction_errors": wrong_direction,
        "confusion": {kind: dict(counts) for kind, counts in confusion.items()},
        "note": "proxy pairs of different leaves from the PlantWild test split",
    }
    (args.model_dir / "progression_eval.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
