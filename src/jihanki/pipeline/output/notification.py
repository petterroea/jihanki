import logging
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests
from rq import Queue
from rq.utils import get_call_string

from jihanki.redaction import Redactor

log = logging.getLogger(__name__)


class NotificationHandler:
    """Base class for sending notifications about completed CI pipeline jobs."""

    def notify(
        self, job_id: str, success: bool, files, destination_metadata, started_at=None
    ) -> None:
        raise RuntimeError("Not implemented")

    def notify_failure(self, job_id: str, reason: str, started_at):
        self.notify(job_id, False, {}, None, started_at)


def webhook_log_url(url, discord=False):
    if discord or re.match(
        r"https?://(?:[\w-]+\.)*discord(?:app)?\.com(?::\d+)?/api/(?:v\d+/)?webhooks/",
        url,
        re.IGNORECASE,
    ):
        return "[REDACTED]"
    return url


def _log_args(url, payload, headers=None, *, discord=False):
    visible = {name: "[REDACTED]" for name in headers} if headers else None
    return webhook_log_url(url, discord), payload, visible


def _mask_webhook_fields(record):
    # RQ includes the original arguments in structured failure logs.
    if getattr(record, "func", None) == f"{__name__}.send_webhook_async":
        record.arguments = _log_args(*record.arguments, **record.kwargs)
        record.kwargs = {}
    return True


logging.getLogger("rq.worker").addFilter(_mask_webhook_fields)


def _enqueue_webhook(url, payload, headers=None, *, discord=False):
    from jihanki.redis import redis_connection

    options = {"discord": True} if discord else {}
    visible = _log_args(url, payload, headers, **options)
    if headers or visible[0] != url:
        options["description"] = get_call_string(
            f"{__name__}.send_webhook_async", visible, {}, max_length=75
        )
    Queue(connection=redis_connection).enqueue(
        send_webhook_async, url, payload, headers, at_front=True, **options
    )


def send_webhook_async(url, payload, headers=None, *, discord=False):
    visible_url = webhook_log_url(url, discord)
    secrets = list((headers or {}).values())
    if visible_url != url:
        path = urlsplit(url).path.rstrip("/")
        secrets.extend([url, path, path.rsplit("/", 1)[-1]])
    redact = Redactor(secrets)

    # urllib3 logs the request path at DEBUG, including Discord's token.
    def mask_path(record):
        message = record.getMessage()
        masked = redact(message)
        if masked != message:
            record.msg, record.args = masked, ()
        return True

    http_log = logging.getLogger("urllib3.connectionpool")
    if visible_url != url:
        http_log.addFilter(mask_path)
    try:
        response = requests.post(url, json=payload, headers=headers)
    except requests.exceptions.InvalidHeader:
        raise requests.exceptions.InvalidHeader("Invalid webhook header") from None
    except requests.RequestException as exc:
        if redact(str(exc)) != str(exc):
            raise requests.RequestException(redact(str(exc))) from None
        raise
    finally:
        http_log.removeFilter(mask_path)
    if not response.ok:
        log.error(
            "Webhook to %s returned %s: %s",
            visible_url,
            response.status_code,
            redact(response.text),
        )
    else:
        log.info(f"Webhook response was OK: HTTP {response.status_code}")


def utc_now():
    return datetime.now(timezone.utc)


def utc_iso(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class DiscordNotificationHandler(NotificationHandler):
    def __init__(self, options):
        self.webhook = options["webhook"]

    def notify(
        self, job_id: str, success: bool, files, destination_metadata, started_at=None
    ):
        _enqueue_webhook(
            self.webhook,
            {
                "name": "Jihanki",
                "content": f"Jihanki finished building job {job_id}",
            },
            discord=True,
        )


class WebhookNotificationHandler(NotificationHandler):
    def __init__(self, options):
        if "url_from_env" in options:
            self.url = os.environ[options["url_from_env"]]
        elif "url" in options:
            self.url = options["url"]
        else:
            raise RuntimeError(
                "Unable to setup webhook notifications: Neither url_from_env or url is specified in the notification options"
            )
        self.headers = dict(options.get("headers", {}))
        for header_name, env_name in options.get("headers_from_env", {}).items():
            self.headers[header_name] = os.environ[env_name]

    def notify_failure(self, job_id: str, reason: str, started_at):
        self.notify(job_id, False, {}, None, started_at, error=reason)

    def notify(
        self,
        job_id: str,
        success: bool,
        files,
        destination_metadata,
        started_at=None,
        *,
        error: str | None = None,
    ):
        completed_at = utc_now()
        payload = {
            "job_id": job_id,
            "success": success,
            "files": files,
            "completed_at": utc_iso(completed_at),
        }
        if error is not None:
            payload["error"] = error
        if started_at is not None:
            payload["started_at"] = utc_iso(started_at)
            payload["duration_seconds"] = (
                completed_at - started_at.astimezone(timezone.utc)
            ).total_seconds()
        _enqueue_webhook(self.url, payload, self.headers or None)


class CliNotificationHandler(NotificationHandler):
    """Simply prints info about the build to CLI. Useful for testing."""

    def __init__(self):
        pass

    def notify(
        self, job_id: str, success: bool, files, destination_metadata, started_at=None
    ):
        log.info(f"BUILD COMPLETE: jobid {job_id} success? {success} files {files}")
