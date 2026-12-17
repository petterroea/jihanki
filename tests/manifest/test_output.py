import logging
import stat
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
import requests
from pydantic import ValidationError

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


def test_invalid_destination_provider():
    with pytest.raises(ValidationError):
        _make_output(
            {
                "destination": {"provider": "s3", "options": {}},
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
    assert queued["kwargs"] == {"at_front": True}


def test_webhook_notification_supports_headers(monkeypatch):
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
    assert queued["kwargs"]["at_front"] is True
    description = queued["kwargs"]["description"]
    assert queued["url"] in description and "job-123" in description
    assert "X-Webhook-Token" in description and "[REDACTED]" in description
    assert "secret-token" not in description


def test_discord_webhook_logs(monkeypatch, caplog):
    queue = Mock()
    monkeypatch.setattr("jihanki.pipeline.output.notification.Queue", queue)
    url = "https://discord.com/api/webhooks/123/discord-token"
    DiscordNotificationHandler({"webhook": url}).notify("job-123", True, {}, None)
    args, kwargs = queue.return_value.enqueue.call_args
    assert args[1] == url
    assert "discord-token" not in kwargs["description"]
    assert "job-123" in kwargs["description"]

    def post(url, **kwargs):
        logging.getLogger("urllib3.connectionpool").debug("POST %s", url)
        raise requests.ConnectionError("Bad URL /api/webhooks/123/discord-token")

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(requests.RequestException) as exc:
        args[0](*args[1:], discord=kwargs["discord"])
    assert "discord-token" not in caplog.text + str(exc.value)
    assert "POST [REDACTED]" in caplog.text
    generic = _make_output(
        {"notify": {"destination": "webhook", "options": {"url": url}}}
    )
    assert "discord-token" not in str(generic.dictify())


def test_webhook_failure_logs_hide_headers(monkeypatch, caplog):
    url = "https://example.com/hook"
    headers = {"X-Webhook-Token": "secret-token"}
    args = (url, {"job_id": "job-123"}, headers)
    post = Mock(
        return_value=Mock(ok=False, status_code=403, text="denied: secret-token")
    )
    monkeypatch.setattr(requests, "post", post)
    send_webhook_async(*args)
    post.assert_called_once_with(url, json=args[1], headers=headers)
    assert f"Webhook to {url} returned 403: denied: [REDACTED]" in caplog.text
    assert "secret-token" not in caplog.text

    post.side_effect = requests.exceptions.InvalidHeader("secret-token")
    with pytest.raises(
        requests.exceptions.InvalidHeader, match="^Invalid webhook header$"
    ):
        send_webhook_async(*args)

    logging.getLogger("rq.worker").error(
        "job failed",
        extra={
            "func": f"{send_webhook_async.__module__}.send_webhook_async",
            "arguments": args,
            "kwargs": {},
        },
    )
    assert caplog.records[-1].arguments == (
        url,
        args[1],
        {"X-Webhook-Token": "[REDACTED]"},
    )
    assert headers["X-Webhook-Token"] == "secret-token"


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
