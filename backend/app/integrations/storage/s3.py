"""Private Amazon S3 object storage with owner-bound opaque keys."""

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.integrations.storage.provider import ObjectStorageProvider, StoredObject

if TYPE_CHECKING:
    from types_boto3_s3.client import S3Client
else:
    S3Client = Any

_MISSING_CODES = {"NoSuchKey", "404", "NotFound"}


class S3ObjectStorage(ObjectStorageProvider):
    """Store private JPEG images in a non-public, server-side encrypted bucket.

    Keys have the form ``<prefix>/<farmer-id>/<category>/<opaque-id>.jpg``. Every
    read and delete validates the owner prefix before any network access, so a
    key belonging to another farmer can never be fetched through this adapter.
    Credentials come from the AWS default chain (ECS task role in production).
    """

    def __init__(self, settings: Settings, *, client: S3Client | None = None) -> None:
        self._client: S3Client = client or boto3.client(
            "s3",
            region_name=settings.s3_region,
            endpoint_url=settings.s3_endpoint_url or None,
            config=Config(
                connect_timeout=settings.external_request_timeout_seconds,
                read_timeout=max(settings.external_request_timeout_seconds, 10.0),
                retries={"mode": "standard", "max_attempts": 3},
                signature_version="s3v4",
            ),
        )
        self._bucket = settings.s3_bucket
        self._prefix = settings.s3_prefix
        self._kms_key_id = settings.s3_kms_key_id.strip()
        self._max_object_bytes = settings.max_image_bytes

    async def put_private_image(
        self,
        *,
        owner_id: UUID,
        category: str,
        content: bytes,
    ) -> StoredObject:
        safe_category = self._safe_segment(category)
        key = f"{self._prefix}/{owner_id}/{safe_category}/{uuid4()}.jpg"
        options: dict[str, Any] = {
            "Bucket": self._bucket,
            "Key": key,
            "Body": content,
            "ContentType": "image/jpeg",
            "CacheControl": "private, no-store",
            "Metadata": {"owner-id": str(owner_id), "category": safe_category},
        }
        if self._kms_key_id:
            options["ServerSideEncryption"] = "aws:kms"
            options["SSEKMSKeyId"] = self._kms_key_id
        else:
            options["ServerSideEncryption"] = "AES256"
        try:
            await asyncio.to_thread(self._client.put_object, **options)
        except (ClientError, BotoCoreError) as exc:
            raise ApplicationError(code="STORAGE_WRITE_FAILED", status_code=503) from exc
        return StoredObject(key=key, size_bytes=len(content), media_type="image/jpeg")

    async def read_private(self, *, owner_id: UUID, key: str) -> bytes:
        self._validate_owned_key(owner_id, key)
        return await asyncio.to_thread(self._read_sync, key)

    async def delete_private(self, *, owner_id: UUID, key: str) -> None:
        self._validate_owned_key(owner_id, key)
        try:
            # S3 deletes are idempotent: a missing key is reported as success.
            await asyncio.to_thread(self._client.delete_object, Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if _error_code(exc) in _MISSING_CODES:
                return
            raise ApplicationError(code="STORAGE_DELETE_FAILED", status_code=503) from exc
        except BotoCoreError as exc:
            raise ApplicationError(code="STORAGE_DELETE_FAILED", status_code=503) from exc

    async def close(self) -> None:
        await asyncio.to_thread(self._client.close)

    def _read_sync(self, key: str) -> bytes:
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if _error_code(exc) in _MISSING_CODES:
                raise ApplicationError(code="STORAGE_OBJECT_NOT_FOUND", status_code=404) from exc
            raise ApplicationError(code="STORAGE_READ_FAILED", status_code=503) from exc
        except BotoCoreError as exc:
            raise ApplicationError(code="STORAGE_READ_FAILED", status_code=503) from exc
        body = response["Body"]
        try:
            if int(response.get("ContentLength", 0)) > self._max_object_bytes:
                raise ApplicationError(code="STORAGE_OBJECT_TOO_LARGE", status_code=422)
            content = body.read(self._max_object_bytes + 1)
        except (BotoCoreError, OSError) as exc:
            raise ApplicationError(code="STORAGE_READ_FAILED", status_code=503) from exc
        finally:
            body.close()
        if len(content) > self._max_object_bytes:
            raise ApplicationError(code="STORAGE_OBJECT_TOO_LARGE", status_code=422)
        return content

    def _validate_owned_key(self, owner_id: UUID, key: str) -> None:
        expected_prefix = f"{self._prefix}/{owner_id}/"
        if not key.startswith(expected_prefix) or ".." in key.split("/"):
            raise ApplicationError(code="STORAGE_OBJECT_NOT_FOUND", status_code=404)

    @staticmethod
    def _safe_segment(value: str) -> str:
        if not value or not value.replace("-", "").replace("_", "").isalnum():
            raise ApplicationError(code="STORAGE_CATEGORY_INVALID", status_code=422)
        return value


def _error_code(exc: ClientError) -> str:
    error = exc.response.get("Error", {})
    return str(error.get("Code", ""))
