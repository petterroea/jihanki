import logging
import os
import shutil
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep

log = logging.getLogger(__name__)


class DestinationHandler:
    """Base class for delivering packaged build artifacts to their final destination."""

    def deliver(self, foundfiles_dir: Path) -> None:
        raise RuntimeError("Not implemented")


class RedisDestinationHandler(DestinationHandler):
    """Stores packaged build artifacts in Redis with configurable key prefix and expiry.

    Only supports delivering a single file. Files are stored as binary data in Redis.
    """

    def __init__(self, options):
        self.prefix = options.get("key_prefix", "")
        self.expiry = options.get("expiry_seconds", 60 * 60 * 24)

    def deliver(self, foundfiles_dir: Path):
        # yolo-import to establish the redis connection
        log.debug("Connecting to redis")
        from ..redis import redis_connection

        # List files in folder. If more than one - not supported
        files = list(foundfiles_dir.iterdir())
        if len(files) != 1:
            raise RuntimeError(
                f"Redis destination handler only supports one file - got {len(files)}"
            )

        with files[0].open("rb") as file:
            keyname = f"{self.prefix}{files[0].stem}"
            redis_connection.set(keyname, file.read())
            redis_connection.expire(keyname, self.expiry)
            log.info("Delivered payload to redis")


class FilesystemDestinationHandler(DestinationHandler):
    """Delivers packaged build artifacts to a filesystem location.

    Copies all files from the source directory to the configured destination path,
    setting web-readable permissions on all delivered files and directories.
    """

    def __init__(self, options):
        self.location = Path(options["location"])

    def deliver(self, foundfiles_dir: Path):
        log.info(f"Delivering output to {self.location}")
        destination_existed = self.location.exists()
        self.location.mkdir(parents=True, exist_ok=True)
        if not destination_existed:
            os.chmod(self.location, 0o755)

        for entry in foundfiles_dir.iterdir():
            destination = self.location / entry.name

            if entry.is_dir():
                shutil.copytree(entry, destination, dirs_exist_ok=True)
                os.chmod(destination, 0o755)

                for root, dirs, files in os.walk(entry):
                    rel_root = Path(root).relative_to(entry)

                    for d in dirs:
                        os.chmod(destination / rel_root / d, 0o755)

                    for f in files:
                        os.chmod(destination / rel_root / f, 0o644)
            elif entry.is_file():
                shutil.copy2(entry, destination)
                os.chmod(destination, 0o644)


class S3DestinationHandler(DestinationHandler):
    """Upload packaged files under their existing relative names."""

    RETRY_INTERVAL = 5

    def __init__(self, options):
        self.bucket = options.get("bucket")
        if not self.bucket:
            raise ValueError("S3 destination requires a bucket")
        self.endpoint = options.get("endpoint")
        self.region = options.get("region")
        self.retry_seconds = options.get("retry_seconds", 0)
        if type(self.retry_seconds) is not int or self.retry_seconds < 0:
            raise ValueError("retry_seconds must be a non-negative integer")

    def _upload(self, client, path: Path, key: str) -> None:
        from botocore import exceptions as err

        deadline = monotonic() + self.retry_seconds
        while True:
            try:
                with path.open("rb") as body:
                    result = client.put_object(Bucket=self.bucket, Key=key, Body=body)
                if not result.get("ETag"):
                    raise RuntimeError("S3 upload returned no ETag")
                return
            except (
                err.EndpointConnectionError,
                err.ConnectionClosedError,
                err.ConnectTimeoutError,
                err.ReadTimeoutError,
                err.ClientError,
            ) as exc:
                if isinstance(exc, err.ClientError):
                    status = exc.response.get("ResponseMetadata", {}).get(
                        "HTTPStatusCode"
                    )
                    if status not in (408, 429, 500, 502, 503, 504):
                        raise
                if monotonic() + self.RETRY_INTERVAL >= deadline:
                    raise
                log.warning(
                    "S3 upload failed for %s, retrying in %ds", key, self.RETRY_INTERVAL
                )
                sleep(self.RETRY_INTERVAL)
                if monotonic() >= deadline:
                    raise

    def deliver(self, foundfiles_dir: Path) -> None:
        # Resolve credentials on the worker, never in the queued pipeline.
        import boto3
        from botocore.config import Config

        config = Config(
            signature_version="s3v4",
            # Use only one retry policy at a time.
            retries={"total_max_attempts": 1} if self.retry_seconds else None,
            # Use a signed payload instead of aws-chunked checksum trailers.
            request_checksum_calculation="when_required",
            s3={
                "addressing_style": "path" if self.endpoint else "auto",
                "payload_signing_enabled": True,
            },
        )
        with closing(
            boto3.client(
                "s3", endpoint_url=self.endpoint, region_name=self.region, config=config
            )
        ) as client:
            for path in sorted(foundfiles_dir.rglob("*")):
                if path.is_file():
                    key = path.relative_to(foundfiles_dir).as_posix()
                    self._upload(client, path, key)
