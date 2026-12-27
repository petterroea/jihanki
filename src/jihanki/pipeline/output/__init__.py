import glob
import hashlib
import logging
import tempfile
from pathlib import Path

from .destination import (
    FilesystemDestinationHandler,
    RedisDestinationHandler,
    S3DestinationHandler,
)
from .notification import (
    CliNotificationHandler,
    DiscordNotificationHandler,
    WebhookNotificationHandler,
)
from .packager import CopyPackager, ZipPackager

log = logging.getLogger(__name__)


class NoArtifactsError(RuntimeError):
    pass


def find_files(patterns, path):
    log.info(f"Looking for files in {path}")
    files = set()
    for pattern in patterns:
        log.debug(f" -> {pattern}")
        add_files = glob.glob(pattern, root_dir=path, recursive=True)
        for file in add_files:
            p_f = Path(path) / file
            if p_f.is_file():
                log.debug(f"Found: {file}")
                files.add(file)
    log.info(f"Found {len(files)} files")
    return list(files)


class Output:
    """Manages the output delivery process for CI pipeline artifacts.

    Coordinates packaging, destination delivery, and notifications for build artifacts
    based on manifest configuration. Supports multiple packaging formats (zip, copy)
    and destination types (Redis, filesystem, S3).
    """

    def __init__(self, schema):
        self.patterns = schema.patterns
        match schema.packager:
            case "zip":
                self.packager = ZipPackager()
            case "copy":
                self.packager = CopyPackager()

        dest = schema.destination
        match dest.provider:
            case "redis":
                self.destination_handler = RedisDestinationHandler(dest.options)
            case "s3":
                self.destination_handler = S3DestinationHandler(dest.options)
            case "filesystem":
                self.destination_handler = FilesystemDestinationHandler(dest.options)

        notify = schema.notify
        match notify.destination:
            case "discord":
                self.notification_handler = DiscordNotificationHandler(notify.options)
            case "webhook":
                self.notification_handler = WebhookNotificationHandler(notify.options)
            case "cli":
                self.notification_handler = CliNotificationHandler()
            case "none":
                self.notification_handler = None

    def dictify(self):
        d = {
            "Artifact patterns": self.patterns,
            "Packager": "zip" if isinstance(self.packager, ZipPackager) else "copy",
        }
        if isinstance(self.destination_handler, FilesystemDestinationHandler):
            d["Destination"] = f"Filesystem at {self.destination_handler.location}"
        elif isinstance(self.destination_handler, S3DestinationHandler):
            d["Destination"] = f"S3 bucket {self.destination_handler.bucket}"
        elif isinstance(self.destination_handler, RedisDestinationHandler):
            d["Destination"] = (
                f"Redis with key prefix '{self.destination_handler.prefix}' (expires in {self.destination_handler.expiry}s)"
            )

        if self.notification_handler:
            if isinstance(self.notification_handler, DiscordNotificationHandler):
                d["Notification"] = "Discord webhook"
            elif isinstance(self.notification_handler, WebhookNotificationHandler):
                d["Notification"] = "Webhook"
            elif isinstance(self.notification_handler, CliNotificationHandler):
                d["Notification"] = "CLI (stdout)"
        else:
            d["Notification"] = "None"
        return d

    def deliver(self, job_id: str, success: bool, out_dir: Path, started_at=None):
        file_checksums, metadata = self.deliver_artifacts(job_id, success, out_dir)
        if self.notification_handler:
            self.notification_handler.notify(
                job_id, success, file_checksums, metadata, started_at
            )

    def deliver_artifacts(self, job_id: str, success: bool, out_dir: Path):
        log.debug("Finding files to deliver")
        files = find_files(self.patterns, out_dir)
        if len(files) == 0:
            if success:
                raise NoArtifactsError(
                    f"No artifacts matched output patterns: {', '.join(self.patterns)}"
                )
            else:
                log.warning("No artifacts matched, but ignoring as build failed")

        log.info("Creating artifact zip file")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_p = Path(tmpdir)

            result_files = []
            metadata = None
            if success:
                result_files = self.packager.package(job_id, files, out_dir, tmpdir_p)

                # TODO calculate size of all files

                # Deliver the results
                metadata = self.destination_handler.deliver(tmpdir_p)
                log.info("Successfully delivered file")
            else:
                log.info("Not delivering files as build failed")

            file_checksums = {}
            if self.notification_handler:
                for p in result_files:
                    sha256 = hashlib.sha256()
                    with p.open("rb") as artifact:
                        while chunk := artifact.read(1024 * 1024):
                            sha256.update(chunk)
                    file_checksums[str(p.relative_to(tmpdir))] = sha256.hexdigest()
            return file_checksums, metadata
