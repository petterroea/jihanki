import logging
import os
from datetime import datetime, timezone

import requests
from rq import Queue, Retry

log = logging.getLogger(__name__)


class NotificationHandler:
    """Base class for sending notifications about completed CI pipeline jobs."""

    def notify(
        self, job_id: str, success: bool, files, destination_metadata, started_at=None
    ) -> None:
        raise RuntimeError("Not implemented")

    def notify_failure(self, job_id: str, reason: str, started_at):
        self.notify(job_id, False, {}, None, started_at)


def send_webhook_async(url, payload, headers=None, *, retry_transient=False):
    try:
        response = requests.post(
            url, json=payload, headers=headers, timeout=(5, 15), allow_redirects=False
        )
    except requests.RequestException as exc:
        # Request errors can include the webhook URL or a header value.
        reason = type(exc).__name__
        transient = isinstance(exc, (requests.ConnectionError, requests.Timeout))
    else:
        status = response.status_code
        if 200 <= status < 300:
            log.info("Webhook delivered (HTTP %s)", status)
            return
        reason = f"HTTP {status}"
        transient = status == 429 or 500 <= status < 600

    if retry_transient and transient:
        log.warning("Webhook delivery failed: %s", reason)
        return Retry(max=3, interval=[10, 60, 300], enqueue_at_front=True)
    raise requests.RequestException(f"Webhook failed: {reason}")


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
        from jihanki.redis import redis_connection

        q = Queue(connection=redis_connection)
        q.enqueue(
            send_webhook_async,
            self.webhook,
            {
                "name": "Jihanki",
                "content": f"Jihanki finished building job {job_id}",
            },
            description=f"Discord webhook for build {job_id}",
            at_front=True,
            # Failed jobs keep their arguments, which can include secrets.
            failure_ttl=0,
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
        from jihanki.redis import redis_connection

        q = Queue(connection=redis_connection)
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
        q.enqueue(
            send_webhook_async,
            self.url,
            payload,
            self.headers or None,
            retry_transient=True,
            description=f"Webhook for build {job_id}",
            at_front=True,
            # Failed jobs keep their arguments, which can include secrets.
            failure_ttl=0,
        )


class CliNotificationHandler(NotificationHandler):
    """Simply prints info about the build to CLI. Useful for testing."""

    def __init__(self):
        pass

    def notify(
        self, job_id: str, success: bool, files, destination_metadata, started_at=None
    ):
        log.info(f"BUILD COMPLETE: jobid {job_id} success? {success} files {files}")
