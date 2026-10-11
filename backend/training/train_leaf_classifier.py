"""Fine-tune an ImageNet-pretrained ConvNeXt on PlantWild and export an ONNX classifier.

Usage (from a CUDA-enabled environment, data and outputs kept outside the repo):

    python train_leaf_classifier.py --data DIR_WITH_CLASS_FOLDERS --out RUN_DIR

The class folders must be exactly the reviewed PlantWild v1 label set in
``app.integrations.inference.plantwild_manifest``; training refuses to start otherwise so a
checkpoint can never silently disagree with the backend's label contract.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

import numpy as np
import timm
import torch
from PIL import Image, ImageFile
from torch import nn
from torch.utils.data import DataLoader, Dataset
from torchvision import transforms as T

ImageFile.LOAD_TRUNCATED_IMAGES = True
MEAN, STD = (0.485, 0.456, 0.406), (0.229, 0.224, 0.225)
EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


class LeafDataset(Dataset):
    def __init__(self, items: list[tuple[Path, int]], transform: T.Compose) -> None:
        self.items, self.transform = items, transform

    def __len__(self) -> int:
        return len(self.items)

    def __getitem__(self, index: int):
        path, label = self.items[index]
        with Image.open(path) as image:
            return self.transform(image.convert("RGB")), label


def collect(root: Path, classes: list[str]) -> list[tuple[Path, int]]:
    items = []
    for index, name in enumerate(classes):
        for path in sorted((root / name).rglob("*")):
            if path.suffix.lower() in EXTENSIONS:
                items.append((path, index))
    return items


def stratified_split(items, fraction: float, seed: int):
    """Split items into (rest, held_out) keeping each class's share of ``fraction``."""

    rng = random.Random(seed)
    by_class: dict[int, list] = {}
    for item in items:
        by_class.setdefault(item[1], []).append(item)
    rest, held = [], []
    for group in by_class.values():
        rng.shuffle(group)
        cut = max(1, round(len(group) * fraction)) if len(group) > 1 else 0
        held.extend(group[:cut])
        rest.extend(group[cut:])
    return rest, held


def per_class_report(truth: list[int], predictions: list[int], classes: list[str]):
    truth_array, pred_array = np.array(truth), np.array(predictions)
    report, f1_scores = {}, []
    for index, name in enumerate(classes):
        tp = int(((pred_array == index) & (truth_array == index)).sum())
        predicted = int((pred_array == index).sum())
        support = int((truth_array == index).sum())
        precision = tp / predicted if predicted else 0.0
        recall = tp / support if support else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        report[name] = {"precision": precision, "recall": recall, "f1": f1, "support": support}
        if support:
            f1_scores.append(f1)
    return report, float(np.mean(f1_scores)) if f1_scores else 0.0


def official_split(root: Path, split_file: Path, classes: list[str]):
    """Read the published split so test accuracy is comparable with the PlantWild paper."""

    buckets: dict[str, list[tuple[Path, int]]] = {"0": [], "1": [], "2": []}
    for line in split_file.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        relative, _class_id, mode = line.rsplit("=", 2)
        folder = relative.split("/", 1)[0]
        path = root / relative
        if folder in classes and path.is_file():
            buckets[mode].append((path, classes.index(folder)))
    return buckets["1"], buckets["2"], buckets["0"]


def evaluate(model, loader, device):
    model.eval()
    predictions, labels, top5_hits = [], [], 0
    with torch.no_grad(), torch.autocast(device_type=device.type, enabled=device.type == "cuda"):
        for images, targets in loader:
            logits = model(images.to(device, non_blocking=True)).float().cpu()
            predictions.extend(logits.argmax(1).tolist())
            labels.extend(targets.tolist())
            top5_hits += (logits.topk(5, dim=1).indices == targets[:, None]).any(1).sum().item()
    accuracy = float(np.mean(np.array(predictions) == np.array(labels)))
    return accuracy, top5_hits / len(labels), predictions, labels


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--arch", default="convnext_tiny")
    parser.add_argument(
        "--epochs", type=int, default=12, help="0 evaluates and exports an existing best.pt"
    )
    parser.add_argument("--batch", type=int, default=24)
    parser.add_argument("--size", type=int, default=224)
    parser.add_argument("--lr", type=float, default=2e-4)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit-per-class", type=int, default=0, help="smoke-test only")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument(
        "--split-file",
        type=Path,
        default=None,
        help="official PlantWild trainval.txt (path=class_id=mode; 0 test, 1 train, 2 val)",
    )
    args = parser.parse_args()

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.integrations.inference.plantwild_manifest import PLANTWILD_CLASS_NAMES

    classes = list(PLANTWILD_CLASS_NAMES)
    folders = sorted(p.name for p in args.data.iterdir() if p.is_dir())
    if folders != sorted(classes):
        missing, extra = set(classes) - set(folders), set(folders) - set(classes)
        raise SystemExit(
            f"Dataset does not match the label manifest: missing={missing} extra={extra}"
        )

    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    items = collect(args.data, classes)
    if args.limit_per_class:
        seen: dict[int, int] = {}
        kept = []
        for item in items:
            if seen.get(item[1], 0) < args.limit_per_class:
                kept.append(item)
                seen[item[1]] = seen.get(item[1], 0) + 1
        items = kept
    if args.split_file is not None:
        train_items, val_items, test_items = official_split(args.data, args.split_file, classes)
    else:
        train_items, rest = stratified_split(items, 0.2, args.seed)
        test_items, val_items = stratified_split(rest, 0.5, args.seed)
    print(f"train={len(train_items)} val={len(val_items)} test={len(test_items)}", flush=True)

    train_tf = T.Compose(
        [
            T.RandomResizedCrop(args.size, scale=(0.5, 1.0)),
            T.RandomHorizontalFlip(),
            T.RandomVerticalFlip(0.2),
            T.ColorJitter(0.25, 0.25, 0.25, 0.03),
            T.ToTensor(),
            T.Normalize(MEAN, STD),
        ]
    )
    eval_tf = T.Compose(
        [
            T.Resize(int(args.size * 1.14)),
            T.CenterCrop(args.size),
            T.ToTensor(),
            T.Normalize(MEAN, STD),
        ]
    )
    loader_args = dict(
        num_workers=args.workers, pin_memory=True, persistent_workers=args.workers > 0
    )
    # Evaluation-only runs stay in-process: spawning workers late can fail on
    # memory-constrained Windows machines after a long training run.
    eval_args = loader_args if args.epochs else dict(num_workers=0, pin_memory=True)
    train_loader = DataLoader(
        LeafDataset(train_items, train_tf), args.batch, shuffle=True, drop_last=True, **loader_args
    )
    val_loader = DataLoader(LeafDataset(val_items, eval_tf), args.batch * 2, **eval_args)
    test_loader = DataLoader(LeafDataset(test_items, eval_tf), args.batch * 2, **eval_args)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model = timm.create_model(
        args.arch, pretrained=True, num_classes=len(classes), drop_path_rate=0.1
    ).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=0.05)
    steps = max(1, args.epochs * len(train_loader))
    scheduler = torch.optim.lr_scheduler.OneCycleLR(
        optimizer, max_lr=args.lr, total_steps=steps, pct_start=0.1
    )
    criterion = nn.CrossEntropyLoss(label_smoothing=0.1)
    scaler = torch.amp.GradScaler(enabled=device.type == "cuda")

    args.out.mkdir(parents=True, exist_ok=True)
    best, started = 0.0, time.time()
    if args.epochs == 0:
        if not (args.out / "best.pt").is_file():
            raise SystemExit("--epochs 0 needs an existing best.pt in --out")
        model.load_state_dict(torch.load(args.out / "best.pt", map_location=device))
        best, _, _, _ = evaluate(model, val_loader, device)
    for epoch in range(1, args.epochs + 1):
        model.train()
        running = 0.0
        for step, (images, targets) in enumerate(train_loader, 1):
            images = images.to(device, non_blocking=True)
            targets = targets.to(device, non_blocking=True)
            optimizer.zero_grad(set_to_none=True)
            with torch.autocast(device_type=device.type, enabled=device.type == "cuda"):
                loss = criterion(model(images), targets)
            scaler.scale(loss).backward()
            scaler.unscale_(optimizer)
            nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            scaler.step(optimizer)
            scaler.update()
            scheduler.step()
            running += loss.item()
            if step % 100 == 0:
                print(
                    f"  epoch {epoch} step {step}/{len(train_loader)} loss {running / step:.3f}",
                    flush=True,
                )
        accuracy, top5, _, _ = evaluate(model, val_loader, device)
        print(
            f"epoch {epoch}: val_top1={accuracy:.4f} val_top5={top5:.4f} "
            f"elapsed={time.time() - started:.0f}s",
            flush=True,
        )
        if accuracy > best:
            best = accuracy
            torch.save(model.state_dict(), args.out / "best.pt")

    model.load_state_dict(torch.load(args.out / "best.pt", map_location=device))
    accuracy, top5, predictions, truth = evaluate(model, test_loader, device)
    report, macro_f1 = per_class_report(truth, predictions, classes)
    metrics = {
        "arch": args.arch,
        "image_size": args.size,
        "classes": classes,
        "val_top1_best": best,
        "test_top1": accuracy,
        "test_top5": top5,
        "test_macro_f1": macro_f1,
        "split": {"train": len(train_items), "val": len(val_items), "test": len(test_items)},
        "per_class": {name: report[name] for name in classes},
        "dataset_license": "CC-BY-NC-ND-4.0 (PlantWild); non-commercial use only",
    }
    (args.out / "metrics.json").write_text(json.dumps(metrics, indent=2))
    print(f"TEST top1={accuracy:.4f} top5={top5:.4f} macroF1={metrics['test_macro_f1']:.4f}")

    model.eval().cpu()
    dummy = torch.zeros(1, 3, args.size, args.size)
    torch.onnx.export(
        model,
        dummy,
        args.out / "leaf_classifier.onnx",
        input_names=["image"],
        output_names=["logits"],
        dynamic_axes={"image": {0: "batch"}, "logits": {0: "batch"}},
        opset_version=17,
    )
    (args.out / "labels.json").write_text(json.dumps(classes))
    print("exported", args.out / "leaf_classifier.onnx", flush=True)


if __name__ == "__main__":
    main()
