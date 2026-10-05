"""Tests for private, owner-bound Amazon S3 storage against a moto-emulated bucket."""

from collections.abc import Iterator
from uuid import UUID

import boto3
import pytest
from moto import mock_aws

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.integrations.storage.s3 import S3ObjectStorage

OWNER = UUID("00000000-0000-0000-0000-000000000011")
OTHER = UUID("00000000-0000-0000-0000-000000000012")
BUCKET = "kishan-saathi-test-images"


@pytest.fixture
def s3_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[Settings]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        boto3.client("s3", region_name="ap-south-1").create_bucket(
            Bucket=BUCKET,
            CreateBucketConfiguration={"LocationConstraint": "ap-south-1"},
        )
        yield Settings(
            _env_file=None,
            storage_backend="s3",
            s3_bucket=BUCKET,
            aws_region="ap-south-1",
            max_image_bytes=4096,
        )


@pytest.mark.asyncio
async def test_s3_storage_round_trip_is_encrypted_and_owner_scoped(s3_settings: Settings) -> None:
    storage = S3ObjectStorage(s3_settings)

    stored = await storage.put_private_image(owner_id=OWNER, category="leaf-scans", content=b"jpg")

    assert stored.key.startswith(f"kishan-saathi-private/{OWNER}/leaf-scans/")
    assert stored.key.endswith(".jpg")
    head = boto3.client("s3", region_name="ap-south-1").head_object(
        Bucket=BUCKET, Key=stored.key
    )
    assert head["ServerSideEncryption"] == "AES256"
    assert head["ContentType"] == "image/jpeg"
    assert head["Metadata"]["owner-id"] == str(OWNER)
    assert await storage.read_private(owner_id=OWNER, key=stored.key) == b"jpg"

    await storage.delete_private(owner_id=OWNER, key=stored.key)
    with pytest.raises(ApplicationError) as missing:
        await storage.read_private(owner_id=OWNER, key=stored.key)
    assert missing.value.code == "STORAGE_OBJECT_NOT_FOUND"
    # Deletes are idempotent so the durable cleanup worker can retry safely.
    await storage.delete_private(owner_id=OWNER, key=stored.key)
    await storage.close()


@pytest.mark.asyncio
async def test_s3_storage_rejects_other_owner_and_traversal(s3_settings: Settings) -> None:
    storage = S3ObjectStorage(s3_settings)
    stored = await storage.put_private_image(owner_id=OWNER, category="leaf-scans", content=b"x")

    for key in (stored.key, f"kishan-saathi-private/{OTHER}/../{OWNER}/leaf-scans/a.jpg"):
        with pytest.raises(ApplicationError) as error:
            await storage.read_private(owner_id=OTHER, key=key)
        assert error.value.code == "STORAGE_OBJECT_NOT_FOUND"
        with pytest.raises(ApplicationError):
            await storage.delete_private(owner_id=OTHER, key=key)

    with pytest.raises(ApplicationError) as category:
        await storage.put_private_image(owner_id=OWNER, category="../escape", content=b"x")
    assert category.value.code == "STORAGE_CATEGORY_INVALID"


@pytest.mark.asyncio
async def test_s3_storage_enforces_object_size_limit(s3_settings: Settings) -> None:
    storage = S3ObjectStorage(s3_settings)
    key = f"kishan-saathi-private/{OWNER}/leaf-scans/oversized.jpg"
    boto3.client("s3", region_name="ap-south-1").put_object(
        Bucket=BUCKET, Key=key, Body=b"x" * 5000
    )

    with pytest.raises(ApplicationError) as error:
        await storage.read_private(owner_id=OWNER, key=key)
    assert error.value.code == "STORAGE_OBJECT_TOO_LARGE"


@pytest.mark.asyncio
async def test_s3_storage_reports_unavailable_bucket(s3_settings: Settings) -> None:
    settings = s3_settings.model_copy(update={"s3_bucket": "missing-bucket"})
    storage = S3ObjectStorage(settings)

    with pytest.raises(ApplicationError) as error:
        await storage.put_private_image(owner_id=OWNER, category="leaf-scans", content=b"x")
    assert error.value.code == "STORAGE_WRITE_FAILED"
    assert error.value.status_code == 503


def test_kms_configuration_is_used_when_supplied(s3_settings: Settings) -> None:
    settings = s3_settings.model_copy(update={"s3_kms_key_id": "alias/kishan-saathi"})
    storage = S3ObjectStorage(settings)

    assert storage._kms_key_id == "alias/kishan-saathi"
