import hashlib
import stat
from datetime import datetime, timezone
from io import FileIO
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError
from rq import Retry

from jihanki.pipeline.output import NoArtifactsError, Output
from jihanki.pipeline.output.destination import (
    FilesystemDestinationHandler,
    RedisDestinationHandler,
)
from jihanki.pipeline.output.notification import (
    CliNotificationHandler,
    DiscordNotificationHandler,
    WebhookNotificationHandler,
    send_webhook_async,
)
from jihanki.pipeline.output.packager import CopyPackager, ZipPackager
from jihanki.pipeline.schema import OutputSchema


def _make_output(overrides=None):
    base = {
        "patterns": ["out/**"],
        "packager": "zip",
        "destination": {
            "provider": "filesystem",
            "options": {"location": "/tmp/out"},
        },
        "notify": {
            "destination": "none",
            "options": {},
        },
    }
    if overrides:
        base.update(overrides)
    return Output(OutputSchema(**base))


def test_minimal_output():
    o = _make_output()
    assert o.patterns == ["out/**"]
    assert isinstance(o.packager, ZipPackager)
    assert isinstance(o.destination_handler, FilesystemDestinationHandler)
    assert o.notification_handler is None


def test_packager_defaults_to_zip():
    s = OutputSchema(
        patterns=["*.bin"],
        destination={"provider": "filesystem", "options": {"location": "/out"}},
        notify={"destination": "none", "options": {}},
    )
    o = Output(s)
    assert isinstance(o.packager, ZipPackager)


def test_deliver_fails_when_no_artifacts(tmp_path):
    o = _make_output(
        {
            "patterns": ["missing/**"],
            "destination": {
                "provider": "filesystem",
                "options": {"location": str(tmp_path / "delivered")},
            },
        }
    )

    with pytest.raises(NoArtifactsError, match="No artifacts matched"):
        o.deliver("job-123", True, tmp_path / "out")

    assert not (tmp_path / "delivered").exists()


def test_deliver_does_not_deliver_files_when_build_failed(tmp_path):
    build_dir = tmp_path / "build"
    (build_dir / "out").mkdir(parents=True)
    (build_dir / "out" / "artifact.bin").write_text("artifact")

    o = _make_output(
        {
            "destination": {
                "provider": "filesystem",
                "options": {"location": str(tmp_path / "delivered")},
            },
        }
    )

    o.deliver("job-123", False, build_dir)

    assert not (tmp_path / "delivered").exists()


def test_notification_streams_artifact_checksum(tmp_path):
    """Ensures notification checksums cover the full artifact in reads of at most 1 MiB."""
    max_read = 1024 * 1024
    read_sizes = []

    class TrackedFile(FileIO):
        def read(self, size=-1):
            read_sizes.append(size)
            return super().read(size)

    output = _make_output({"patterns": ["*.bin"], "packager": "copy"})
    output.destination_handler = Mock()
    output.notification_handler = Mock()
    data = b"x" * max_read + b"tail"
    (tmp_path / "firmware.bin").write_bytes(data)

    with patch.object(Path, "open", autospec=True, side_effect=TrackedFile):
        output.deliver("job-123", True, tmp_path)

    assert len(read_sizes) >= 2
    for size in read_sizes:
        assert 0 < size <= max_read

    checksums = output.notification_handler.notify.call_args.args[2]
    assert checksums == {"job-123/firmware.bin": hashlib.sha256(data).hexdigest()}


def test_copy_packager():
    o = _make_output({"packager": "copy"})
    assert isinstance(o.packager, CopyPackager)


def test_unknown_packager():
    with pytest.raises(ValidationError):
        _make_output({"packager": "tar"})


def test_filesystem_destination():
    o = _make_output()
    assert isinstance(o.destination_handler, FilesystemDestinationHandler)


def test_filesystem_destination_sets_created_root_directory_mode(tmp_path):
    foundfiles_dir = tmp_path / "found"
    foundfiles_dir.mkdir(mode=0o700)
    (foundfiles_dir / "artifact.txt").write_text("artifact")

    destination = tmp_path / "delivered"
    handler = FilesystemDestinationHandler({"location": str(destination)})
    handler.deliver(foundfiles_dir)

    assert stat.S_IMODE(destination.stat().st_mode) == 0o755


def test_filesystem_destination_preserves_existing_root_directory_mode(tmp_path):
    foundfiles_dir = tmp_path / "found"
    foundfiles_dir.mkdir()
    (foundfiles_dir / "artifact.txt").write_text("artifact")

    destination = tmp_path / "delivered"
    destination.mkdir(mode=0o711)

    handler = FilesystemDestinationHandler({"location": str(destination)})
    handler.deliver(foundfiles_dir)

    assert stat.S_IMODE(destination.stat().st_mode) == 0o711
    assert stat.S_IMODE((destination / "artifact.txt").stat().st_mode) == 0o644


def test_filesystem_destination_sets_web_readable_modes(tmp_path):
    foundfiles_dir = tmp_path / "found"
    foundfiles_dir.mkdir()
    nested_dir = foundfiles_dir / "job-123"
    nested_dir.mkdir(mode=0o700)
    artifact = nested_dir / "artifact.txt"
    artifact.write_text("artifact")
    artifact.chmod(0o600)

    destination = tmp_path / "delivered"
    handler = FilesystemDestinationHandler({"location": str(destination)})
    handler.deliver(foundfiles_dir)

    assert stat.S_IMODE((destination / "job-123").stat().st_mode) == 0o755
    assert (
        stat.S_IMODE((destination / "job-123" / "artifact.txt").stat().st_mode) == 0o644
    )


def test_redis_destination():
    o = _make_output(
        {
            "destination": {
                "provider": "redis",
                "options": {"key_prefix": "build:", "expiry_seconds": 3600},
            },
        }
    )
    assert isinstance(o.destination_handler, RedisDestinationHandler)


def test_redis_destination_defaults():
    o = _make_output(
        {
            "destination": {
                "provider": "redis",
                "options": {},
            },
        }
    )
    handler = o.destination_handler
    assert handler.prefix == ""
    assert handler.expiry == 86400


def test_s3_destination_description():
    """Ensures the pipeline summary identifies the configured S3 bucket."""
    output = _make_output(
        {"destination": {"provider": "s3", "options": {"bucket": "builds"}}}
    )

    assert output.dictify()["Destination"] == "S3 bucket builds"


def test_s3_bucket_required():
    """Ensures an S3 destination requires a bucket name."""
    with pytest.raises(ValueError, match="bucket"):
        _make_output({"destination": {"provider": "s3", "options": {}}})


@pytest.mark.parametrize("seconds", [-1, True, "60", 1.5])
def test_invalid_s3_retry_window(seconds):
    """Ensures S3 retry windows accept only non-negative integers."""
    options = {"bucket": "builds", "retry_seconds": seconds}

    with pytest.raises(ValueError, match="retry_seconds"):
        _make_output({"destination": {"provider": "s3", "options": options}})


def test_invalid_destination_provider():
    """Ensures the manifest rejects unknown destination providers."""
    with pytest.raises(ValidationError):
        _make_output(
            {
                "destination": {"provider": "unknown", "options": {}},
            }
        )


def test_discord_notification():
    o = _make_output(
        {
            "notify": {
                "destination": "discord",
                "options": {"webhook": "https://discord.com/api/webhooks/123/abc"},
            },
        }
    )
    assert isinstance(o.notification_handler, DiscordNotificationHandler)


def test_discord_webhook_description(monkeypatch):
    """Ensures Discord jobs use a safe description and are deleted on failure."""
    queue = Mock()
    monkeypatch.setattr("jihanki.pipeline.output.notification.Queue", queue)
    url = "https://discord.com/api/webhooks/123/token"

    DiscordNotificationHandler({"webhook": url}).notify("job-123", True, {}, None)

    args, kwargs = queue.return_value.enqueue.call_args
    assert args[1] == url
    assert kwargs["description"] == "Discord webhook for build job-123"
    assert kwargs["failure_ttl"] == 0
    assert "retry_transient" not in kwargs


def test_webhook_notification_url():
    o = _make_output(
        {
            "notify": {
                "destination": "webhook",
                "options": {"url": "https://example.com/hook"},
            },
        }
    )
    assert isinstance(o.notification_handler, WebhookNotificationHandler)
    assert o.notification_handler.url == "https://example.com/hook"


def test_webhook_notification_url_from_env(monkeypatch):
    monkeypatch.setenv("TEST_HOOK_URL", "https://example.com/hook")
    o = _make_output(
        {
            "notify": {
                "destination": "webhook",
                "options": {"url_from_env": "TEST_HOOK_URL"},
            },
        }
    )
    assert isinstance(o.notification_handler, WebhookNotificationHandler)
    assert o.notification_handler.url == "https://example.com/hook"


def test_webhook_notification_serializes_paths(monkeypatch):
    """Ensures a successful build queues its files and timing in the webhook payload."""
    queued = {}

    class DummyQueue:
        def __init__(self, connection=None):
            pass

        def enqueue(self, func, url, payload, headers=None, **kwargs):
            queued["func"] = func
            queued["url"] = url
            queued["payload"] = payload
            queued["headers"] = headers
            queued["kwargs"] = kwargs

    monkeypatch.setattr("jihanki.pipeline.output.notification.Queue", DummyQueue)
    monkeypatch.setattr(
        "jihanki.pipeline.output.notification.redis_connection", object(), raising=False
    )
    monkeypatch.setattr(
        "jihanki.pipeline.output.notification.utc_now",
        lambda: datetime(2026, 4, 20, 12, 0, 5, tzinfo=timezone.utc),
    )

    handler = WebhookNotificationHandler({"url": "https://example.com/hook"})
    handler.notify(
        "job-123",
        True,
        {"job-123/out.bin": "abc123"},
        {},
        datetime(2026, 4, 20, 12, 0, 0, tzinfo=timezone.utc),
    )

    assert queued["url"] == "https://example.com/hook"
    assert queued["payload"]["job_id"] == "job-123"
    assert queued["payload"]["success"] is True
    assert queued["payload"]["files"] == {"job-123/out.bin": "abc123"}
    assert queued["payload"]["started_at"] == "2026-04-20T12:00:00Z"
    assert queued["payload"]["completed_at"] == "2026-04-20T12:00:05Z"
    assert queued["payload"]["duration_seconds"] == 5.0
    assert queued["headers"] is None
    assert queued["kwargs"] == {
        "at_front": True,
        "description": "Webhook for build job-123",
        "retry_transient": True,
        "failure_ttl": 0,
    }


def test_webhook_notification_supports_headers(monkeypatch):
    """Ensures a build failure queues the webhook with its configured headers."""
    queued = {}

    class DummyQueue:
        def __init__(self, connection=None):
            pass

        def enqueue(self, func, url, payload, headers=None, **kwargs):
            queued["func"] = func
            queued["url"] = url
            queued["payload"] = payload
            queued["headers"] = headers
            queued["kwargs"] = kwargs

    monkeypatch.setattr("jihanki.pipeline.output.notification.Queue", DummyQueue)
    monkeypatch.setattr(
        "jihanki.pipeline.output.notification.redis_connection", object(), raising=False
    )
    monkeypatch.setattr(
        "jihanki.pipeline.output.notification.utc_now",
        lambda: datetime(2026, 4, 20, 12, 0, 5, tzinfo=timezone.utc),
    )
    monkeypatch.setenv("TEST_WEBHOOK_TOKEN", "secret-token")

    handler = WebhookNotificationHandler(
        {
            "url": "https://example.com/hook",
            "headers": {"Content-Type": "application/json"},
            "headers_from_env": {"X-Webhook-Token": "TEST_WEBHOOK_TOKEN"},
        }
    )
    handler.notify_failure(
        "job-123",
        "Build command exited with code 2",
        datetime(2026, 4, 20, 12, 0, 0, tzinfo=timezone.utc),
    )

    assert queued["url"] == "https://example.com/hook"
    assert queued["payload"]["job_id"] == "job-123"
    assert queued["payload"]["success"] is False
    assert queued["payload"]["files"] == {}
    assert queued["payload"]["error"] == "Build command exited with code 2"
    assert queued["payload"]["started_at"] == "2026-04-20T12:00:00Z"
    assert queued["payload"]["completed_at"] == "2026-04-20T12:00:05Z"
    assert queued["payload"]["duration_seconds"] == 5.0
    assert queued["headers"] == {
        "Content-Type": "application/json",
        "X-Webhook-Token": "secret-token",
    }
    assert queued["kwargs"] == {
        "at_front": True,
        "description": "Webhook for build job-123",
        "retry_transient": True,
        "failure_ttl": 0,
    }


@pytest.mark.parametrize(
    "success, files, error",
    [(True, {"job-123/out.bin": "abc123"}, None), (False, {}, "Build failed")],
    ids=["success", "failure"],
)
def test_webhook_enqueue_failure(monkeypatch, success, files, error):
    """Ensures the handler posts the build result once when Redis is unavailable."""
    monkeypatch.setattr("rq.Queue.enqueue", Mock(side_effect=RedisConnectionError))
    post = Mock(return_value=Mock(status_code=204))
    monkeypatch.setattr(requests, "post", post)
    url = "https://example.com/hook"
    headers = {"X-Token": "token"}
    handler = WebhookNotificationHandler({"url": url, "headers": headers})

    handler.notify("job-123", success, files, None, error=error)

    post.assert_called_once()
    args, kwargs = post.call_args
    assert args[0] == url
    assert kwargs["headers"] == headers
    assert kwargs["timeout"] == (1, 2)
    assert kwargs["allow_redirects"] is False
    assert kwargs["stream"] is True
    post.return_value.close.assert_called_once_with()

    payload = kwargs["json"]
    assert payload["job_id"] == "job-123"
    assert payload["success"] is success
    assert payload["files"] == files
    assert payload.get("error") == error
    assert "status" not in payload


def test_webhook_fallback_unavailable(monkeypatch, caplog):
    """Ensures a 503 during fallback ends delivery without retries or leaked secrets."""
    enqueue = Mock(side_effect=RedisConnectionError)
    monkeypatch.setattr("rq.Queue.enqueue", enqueue)
    post = Mock(return_value=Mock(status_code=503, text="secret response"))
    monkeypatch.setattr(requests, "post", post)
    handler = WebhookNotificationHandler(
        {"url": "https://example.com/secret", "headers": {"X-Token": "secret"}}
    )

    result = handler.notify("job-123", True, {}, None)

    assert result is None
    enqueue.assert_called_once()
    post.assert_called_once()
    post.return_value.close.assert_called_once_with()
    assert "secret" not in caplog.text


@pytest.mark.parametrize("status", [200, 204])
def test_webhook_delivery(monkeypatch, status):
    """Ensures a successful POST completes without scheduling a retry."""
    post = Mock(return_value=Mock(status_code=status))
    monkeypatch.setattr(requests, "post", post)
    url = "https://example.com/hook"
    payload = {"job_id": "job-123"}
    headers = {"X-Token": "token"}

    result = send_webhook_async(url, payload, headers, retry_transient=True)

    assert result is None
    post.assert_called_once_with(
        url,
        json=payload,
        headers=headers,
        timeout=(5, 15),
        allow_redirects=False,
        stream=True,
    )
    post.return_value.close.assert_called_once_with()


@pytest.mark.parametrize(
    "outcome",
    [
        Mock(status_code=429),
        Mock(status_code=503),
        requests.ConnectionError("secret"),
        requests.Timeout("secret"),
    ],
)
def test_transient_webhook_failure(monkeypatch, caplog, outcome):
    """Ensures temporary delivery failures ask RQ to retry only the notification."""
    post = Mock(side_effect=[outcome])
    monkeypatch.setattr(requests, "post", post)

    result = send_webhook_async("https://example.com/secret", {}, retry_transient=True)

    post.assert_called_once()
    assert isinstance(result, Retry)
    assert result.max == 3
    assert result.intervals == [10, 60, 300]
    assert result.enqueue_at_front is True
    assert "secret" not in caplog.text


@pytest.mark.parametrize("status", [302, 403])
def test_webhook_rejected(monkeypatch, caplog, status):
    """Ensures redirects and permanent errors fail without exposing the response."""
    post = Mock(return_value=Mock(status_code=status, text="denied: secret"))
    monkeypatch.setattr(requests, "post", post)

    with pytest.raises(requests.RequestException, match=f"HTTP {status}") as exc:
        send_webhook_async("https://example.com/secret", {}, retry_transient=True)

    post.assert_called_once()
    post.return_value.close.assert_called_once_with()
    assert "secret" not in str(exc.value) + caplog.text


def test_webhook_invalid_header(monkeypatch):
    """Ensures invalid headers fail immediately without disclosing the value."""
    post = Mock(side_effect=requests.exceptions.InvalidHeader("secret"))
    monkeypatch.setattr(requests, "post", post)

    with pytest.raises(requests.RequestException, match="InvalidHeader") as exc:
        send_webhook_async("https://example.com/secret", {}, retry_transient=True)

    assert "secret" not in str(exc.value)


def test_discord_failure(monkeypatch):
    """Ensures a Discord outage fails the notification without a duplicate post."""
    post = Mock(return_value=Mock(status_code=503))
    monkeypatch.setattr(requests, "post", post)

    with pytest.raises(requests.RequestException, match="HTTP 503"):
        send_webhook_async("https://example.com/secret", {})

    post.assert_called_once()
    post.return_value.close.assert_called_once_with()


def test_cli_notification():
    o = _make_output(
        {
            "notify": {
                "destination": "cli",
                "options": {},
            },
        }
    )
    assert isinstance(o.notification_handler, CliNotificationHandler)


def test_none_notification():
    o = _make_output(
        {
            "notify": {"destination": "none", "options": {}},
        }
    )
    assert o.notification_handler is None


def test_invalid_notification_destination():
    with pytest.raises(ValidationError):
        _make_output(
            {
                "notify": {"destination": "email", "options": {}},
            }
        )


def test_missing_patterns():
    with pytest.raises(ValidationError):
        OutputSchema(
            destination={
                "provider": "filesystem",
                "options": {"location": "/out"},
            },
            notify={"destination": "none", "options": {}},
        )
