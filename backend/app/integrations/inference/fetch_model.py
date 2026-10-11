"""Download the trained leaf-classifier checkpoint from S3 before the API starts.

Run as ``python -m app.integrations.inference.fetch_model``. It is a no-op unless
``LEAF_MODEL_S3_URI`` (``s3://bucket/prefix``) is set, and it downloads into ``LEAF_MODEL_DIR``
the three files the local ONNX provider needs. Credentials come from the task role, so no
model or key is baked into the image.
"""

import os
import sys
from pathlib import Path
from urllib.parse import urlparse

import boto3

_FILES = ("leaf_classifier.onnx", "labels.json", "metrics.json")


def main() -> int:
    uri = os.environ.get("LEAF_MODEL_S3_URI", "").strip()
    target = os.environ.get("LEAF_MODEL_DIR", "").strip()
    if not uri:
        return 0
    if not target:
        print("LEAF_MODEL_DIR is required with LEAF_MODEL_S3_URI", file=sys.stderr)
        return 2
    parsed = urlparse(uri)
    if parsed.scheme != "s3" or not parsed.netloc:
        print("LEAF_MODEL_S3_URI must look like s3://bucket/prefix", file=sys.stderr)
        return 2
    prefix = parsed.path.strip("/")
    directory = Path(target)
    directory.mkdir(parents=True, exist_ok=True)
    region = os.environ.get("S3_REGION") or os.environ.get("AWS_REGION")
    client = boto3.client("s3", region_name=region)
    for name in _FILES:
        key = f"{prefix}/{name}" if prefix else name
        client.download_file(parsed.netloc, key, str(directory / name))
    print(f"leaf model downloaded to {directory}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
