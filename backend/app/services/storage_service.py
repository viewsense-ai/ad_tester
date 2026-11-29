import time
from datetime import timedelta
from io import BytesIO

import urllib3
from minio import Minio
from minio.error import S3Error, ServerError

from app.errors import ApiError


TRANSIENT_ERRORS = (urllib3.exceptions.HTTPError, OSError, ServerError)


class StorageService:
    def __init__(self, settings):
        self.settings = settings
        self.client = Minio(
            settings.minio_endpoint,
            access_key=settings.minio_access_key.get_secret_value(),
            secret_key=settings.minio_secret_key.get_secret_value(),
            secure=settings.minio_secure,
            region="us-east-1",
            http_client=urllib3.PoolManager(
                timeout=urllib3.Timeout(total=settings.storage_timeout_seconds),
                retries=False,
            ),
        )

    def _retry(self, operation):
        started = time.monotonic()
        while True:
            try:
                return operation()
            except TRANSIENT_ERRORS:
                if time.monotonic() - started + 1 > self.settings.storage_retry_seconds:
                    raise
                time.sleep(1)

    def ensure_bucket(self):
        def check():
            if not self.client.bucket_exists(self.settings.minio_bucket):
                try:
                    self.client.make_bucket(self.settings.minio_bucket)
                except S3Error as error:
                    if error.code != "BucketAlreadyOwnedByYou":
                        raise
            # New buckets are private. Refuse an existing bucket with a public policy.
            try:
                self.client.get_bucket_policy(self.settings.minio_bucket)
            except S3Error as error:
                if error.code not in ("NoSuchBucketPolicy", "NoSuchPolicy"):
                    raise
            else:
                raise ApiError(503, "STORAGE_UNAVAILABLE", "The screenshot bucket must have no public policy.")

        try:
            self._retry(check)
        except ApiError:
            raise
        except Exception:
            raise ApiError(503, "STORAGE_UNAVAILABLE", "Screenshot storage is unavailable. Check MinIO.") from None

    def read_image(self, object_name):
        response = None
        try:
            response = self.client.get_object(self.settings.minio_bucket, object_name)
            image = response.read(16_000_001)
            if len(image) > 16_000_000:
                raise ApiError(413, "SCREENSHOT_TOO_LARGE", "This stored capture exceeds the download size limit.")
            return image
        except ApiError:
            raise
        except Exception:
            raise ApiError(503, "DOWNLOAD_FAILED", "Could not read the stored capture. Check MinIO.") from None
        finally:
            if response is not None:
                response.close()
                response.release_conn()

    def upload(self, object_name, image, captured_at):
        return self.upload_media(object_name, image, captured_at, "image/png")

    def upload_media(self, object_name, image, captured_at, content_type):
        try:
            self._retry(lambda: self.client.put_object(
                self.settings.minio_bucket,
                object_name,
                BytesIO(image),
                len(image),
                content_type=content_type,
                metadata={"captured-at": captured_at.isoformat()},
            ))
            expiry = timedelta(seconds=self.settings.screenshot_url_expiry_seconds)
            filename = "website-" + object_name.rsplit("/", 1)[-1]
            preview = self.client.presigned_get_object(
                self.settings.minio_bucket,
                object_name,
                expires=expiry,
                response_headers={"response-content-disposition": "inline"},
            )
            download = self.client.presigned_get_object(
                self.settings.minio_bucket,
                object_name,
                expires=expiry,
                response_headers={
                    "response-content-disposition": f'attachment; filename="{filename}"',
                },
            )
            return preview, download
        except Exception:
            raise ApiError(503, "UPLOAD_FAILED", "Could not save the screenshot. Please retry.") from None
