"""S3 storage and identity helpers."""
from __future__ import annotations

from contextlib import closing
import hashlib
import logging
from pathlib import Path
import tempfile

logger = logging.getLogger(__name__)
SMALL_OBJECT_LIMIT = 1024 * 1024


class ObjectVerificationError(RuntimeError):
    """The object was missing or did not match the expected size and digest."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_source_object_key(source_root: Path, path: Path) -> str:
    relative = path.relative_to(source_root)
    return str(relative).replace("\\", "/")


class RustFSClient:
    def __init__(self, endpoint: str, access_key: str, secret_key: str) -> None:
        self.endpoint = endpoint
        self.access_key = access_key
        self.secret_key = secret_key
        self._ensured_buckets = set()

    def _create_client(self, *, connect_timeout=10, read_timeout=120, total_attempts=6):
        import boto3
        from botocore.config import Config

        return boto3.client(
            "s3",
            endpoint_url=self.endpoint,
            aws_access_key_id=self.access_key,
            aws_secret_access_key=self.secret_key,
            region_name="us-east-1",
            config=Config(s3={"addressing_style": "path"}, retries={"total_max_attempts": total_attempts},
                          connect_timeout=connect_timeout, read_timeout=read_timeout),
        )

    def _client(self):
        if not hasattr(self, "_cached_client"):
            self._cached_client = self._create_client()
        return self._cached_client

    def ensure_bucket(self, bucket: str) -> None:
        from botocore.exceptions import ClientError

        if bucket in self._ensured_buckets:
            return
        client = self._client()
        try:
            client.head_bucket(Bucket=bucket)
        except ClientError as exc:
            error_code = str(exc.response.get("Error", {}).get("Code", ""))
            status_code = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))
            if error_code not in {"404", "NoSuchBucket", "NotFound"} and status_code not in {404}:
                raise
            logger.info("Creating bucket %s on %s", bucket, self.endpoint)
            client.create_bucket(Bucket=bucket)
        self._ensured_buckets.add(bucket)

    def put_object(self, bucket: str, key: str, path: Path, checksum: str | None = None) -> dict[str, object]:
        self.ensure_bucket(bucket)
        client = self._client()
        from boto3.s3.transfer import TransferConfig

        checksum = checksum or sha256_file(path)
        client.upload_file(str(path), bucket, key,
                           ExtraArgs={"Metadata": {"sha256": checksum}},
                           Config=TransferConfig(use_threads=False, multipart_chunksize=8 * 1024 * 1024))
        head = client.head_object(Bucket=bucket, Key=key)
        logger.debug("Uploaded %s to %s/%s via %s", path, bucket, key, self.endpoint)
        return {
            "bucket": bucket,
            "key": key,
            "etag": str(head.get("ETag", "")).strip('"'),
            "size": head["ContentLength"],
            "sha256": checksum,
        }

    def put_small_object(self, bucket: str, key: str, payload: bytes, checksum: str) -> dict:
        """Upload a buffered file to a bucket already checked by the importer."""
        response = self._client().put_object(
            Bucket=bucket, Key=key, Body=payload, Metadata={"sha256": checksum},
        )
        return {
            "bucket": bucket, "key": key, "etag": response.get("ETag", "").strip('"'),
            "size": len(payload), "sha256": checksum,
        }

    def get_object_bytes(self, bucket: str, key: str) -> bytes:
        response = self.open_object(bucket, key)
        with closing(response["Body"]) as body:
            return body.read()

    def open_object(self, bucket: str, key: str, **conditions) -> dict:
        return self._client().get_object(Bucket=bucket, Key=key, **conditions)

    def delete_object(self, bucket: str, key: str, *, etag: str | None = None) -> bool:
        from botocore.exceptions import ClientError

        conditions = {"IfMatch": '"' + etag.strip('"') + '"'} if etag else {}
        try:
            self._client().delete_object(Bucket=bucket, Key=key, **conditions)
        except ClientError as exc:
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status == 404:
                return True
            if status == 412:
                return not self.object_exists(bucket, key)
            raise
        logger.info("Deleted object %s/%s via %s", bucket, key, self.endpoint)
        return True

    def object_exists(self, bucket: str, key: str) -> bool:
        return self.head_object_or_none(bucket, key) is not None

    def head_object_or_none(self, bucket: str, key: str) -> dict | None:
        from botocore.exceptions import ClientError

        try:
            return self.head_object(bucket, key)
        except ClientError as exc:
            error_code = str(exc.response.get("Error", {}).get("Code", ""))
            status_code = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))
            if error_code in {"404", "NoSuchKey", "NotFound"} or status_code == 404:
                return None
            raise

    def download_to_temp_path(self, bucket: str, key: str, suffix: str = "") -> Path:
        payload = self.get_object_bytes(bucket, key)
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as handle:
            handle.write(payload)
            return Path(handle.name)

    def verify_object(self, bucket: str, key: str, checksum: str, size: int, *, etag: str | None = None) -> None:
        """Read back incrementally; ETags are not checksums for multipart uploads."""
        try:
            conditions = {"IfMatch": '"' + etag.strip('"') + '"'} if etag else {}
            response = self.open_object(bucket, key, **conditions)
        except Exception as exc:
            # Import lazily so checksum-only callers can run without boto3 installed.
            from botocore.exceptions import ClientError

            if isinstance(exc, ClientError) and (
                exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "NotFound", "404", "PreconditionFailed"}
                or exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") in {404, 412}
            ):
                raise ObjectVerificationError(f"Missing or changed object: {bucket}/{key}") from exc
            raise
        digest = hashlib.sha256()
        actual_size = 0
        body = response["Body"]
        try:
            for chunk in body.iter_chunks(chunk_size=1024 * 1024):
                digest.update(chunk)
                actual_size += len(chunk)
        finally:
            body.close()
        if actual_size != size or digest.hexdigest() != checksum:
            raise ObjectVerificationError(f"Object verification failed: {bucket}/{key}")

    def iter_objects(self, bucket: str):
        paginator = self._client().get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, PaginationConfig={"PageSize": 500}):
            yield from page.get("Contents", [])

    def head_object(self, bucket: str, key: str) -> dict:
        return self._client().head_object(Bucket=bucket, Key=key)

    def list_object_page(self, bucket: str, start_after: str, limit: int):
        arguments = {"Bucket": bucket, "MaxKeys": limit}
        if start_after:
            arguments["StartAfter"] = start_after
        # The controller retries on its next pass. Keep one slow listing from
        # holding up repeated integrity checks or competing with live uploads.
        if not hasattr(self, "_listing_client"):
            self._listing_client = self._create_client(connect_timeout=5, read_timeout=30, total_attempts=1)
        response = self._listing_client.list_objects_v2(**arguments)
        return response.get("Contents", []), response.get("IsTruncated", False)
