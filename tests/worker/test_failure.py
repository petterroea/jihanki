import hashlib
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from rq.timeouts import JobTimeoutException

from jihanki import worker
from jihanki.pipeline import Pipeline
from jihanki.pipeline.output import NoArtifactsError
from jihanki.pipeline.output.notification import (
    DiscordNotificationHandler,
    WebhookNotificationHandler,
)
from jihanki.pipeline.output.packager import ZipPackager
from jihanki.pipeline.schema import PipelineSchema


@pytest.fixture
def build(tmp_path, monkeypatch):
    schema = PipelineSchema.model_validate(
        {
            "build": {
                "command": "./build.sh",
                "container": "builder",
                "persist_build_logs_to": str(tmp_path / "logs"),
            },
            "output": [
                {
                    "patterns": ["*.bin"],
                    "packager": "copy",
                    "destination": {
                        "provider": "filesystem",
                        "options": {"location": str(tmp_path / "delivered")},
                    },
                    "notify": {"destination": "cli"},
                }
            ],
        }
    )
    pipeline = Pipeline("firmware", schema, tmp_path / "pipelines.yml")
    notifier = Mock()
    pipeline.output_configs[0].notification_handler = notifier
    docker = Mock()
    monkeypatch.setattr(worker.docker, "from_env", lambda: docker)
    monkeypatch.setattr(worker, "get_current_job", lambda: SimpleNamespace(id="job-1"))
    monkeypatch.setenv("SCRATCH_DIR", str(tmp_path / "scratch"))
    return pipeline, notifier, docker.containers.create.return_value


@pytest.mark.parametrize(
    ("failure", "exception", "reason"),
    [
        ("setup", worker.BuildFailed, "Privileged command exited with code 2"),
        ("command", worker.BuildFailed, "Build command exited with code 2"),
        ("startup", RuntimeError, "RuntimeError"),
        ("timeout", JobTimeoutException, "Build exceeded its configured timeout"),
        (
            "missing files",
            NoArtifactsError,
            "No artifacts matched output patterns: *.bin",
        ),
    ],
)
def test_worker_reports_failure_and_cleans_up(
    build, tmp_path, monkeypatch, failure, exception, reason
):
    pipeline, notifier, container = build
    if failure == "setup":
        pipeline.build.privileged_command = "./setup.sh"
    if failure == "startup":
        container.start.side_effect = RuntimeError("private runtime detail")
    run = Mock(
        return_value=("build output", 2 if failure in {"setup", "command"} else 0)
    )
    if failure == "timeout":
        run.side_effect = JobTimeoutException("Job exceeded its timeout")
    monkeypatch.setattr(worker, "docker_exec_run", run)

    with pytest.raises(exception):
        worker.run_job({}, pipeline)

    assert notifier.notify_failure.call_args.args[:2] == ("job-1", reason)
    assert notifier.notify_failure.call_count == 1
    notifier.notify.assert_not_called()
    container.remove.assert_called_once_with(force=True)
    assert not (tmp_path / "scratch" / "job-1").exists()
    assert not (tmp_path / "delivered").exists()
    if failure in {"setup", "command", "missing files"}:
        (log_file,) = (tmp_path / "logs").glob("*-job-1.log")
        assert log_file.read_text() == "build output"


def test_retry_replaces_stale_scratch_and_delivers_new_artifact(
    build, tmp_path, monkeypatch
):
    pipeline, notifier, container = build
    output_dir = tmp_path / "scratch" / "job-1" / "out"
    output_dir.mkdir(parents=True)
    (output_dir / "stale.bin").write_text("left over from the last attempt")

    def command(*_):
        (output_dir / "firmware.bin").write_text("new artifact")
        return "build output", 0

    monkeypatch.setattr(worker, "docker_exec_run", command)
    worker.run_job({}, pipeline)

    assert notifier.notify.call_args.args[:2] == ("job-1", True)
    assert list(notifier.notify.call_args.args[2]) == ["job-1/firmware.bin"]
    assert (tmp_path / "delivered" / "job-1" / "firmware.bin").is_file()
    container.remove.assert_called_once_with(force=True)
    assert not output_dir.parent.exists()


@pytest.fixture
def two_outputs(build, tmp_path, monkeypatch):
    pipeline, first, _ = build
    second = deepcopy(pipeline.output_configs[0])
    second.destination_handler.location = tmp_path / "mirror"
    second.patterns = ["*.txt"]
    pipeline.output_configs.append(second)

    def command(*_):
        output = tmp_path / "scratch" / "job-1" / "out"
        (output / "image.bin").write_bytes(b"image")
        (output / "info.txt").write_bytes(b"info")
        return "build output", 0

    monkeypatch.setattr(worker, "docker_exec_run", command)
    return pipeline, first, second.notification_handler


def test_result_timeout(two_outputs):
    """Ensures a worker deadline interrupts result notifications."""
    pipeline, first, second = two_outputs
    first.notify.side_effect = JobTimeoutException()

    with pytest.raises(JobTimeoutException):
        worker.run_job({}, pipeline)

    second.notify.assert_not_called()


def test_custom_start_handler(build):
    """Ensures a custom notifier can handle starts without webhook settings."""
    pipeline, notifier, _ = build
    started_at = object()

    pipeline.notify_start("job-1", started_at)

    notifier.notify_started.assert_called_once_with("job-1", started_at, set())


def test_second_delivery_failure_reports_only_failure(two_outputs, tmp_path):
    """Ensures a failed second delivery sends only failures to both recipients."""
    pipeline, first, second = two_outputs
    (tmp_path / "mirror").write_text("blocked")

    with pytest.raises(FileExistsError):
        worker.run_job({}, pipeline)

    assert (tmp_path / "delivered/job-1/image.bin").read_bytes() == b"image"
    for notifier in (first, second):
        notifier.notify_failure.assert_called_once()
        assert notifier.notify_failure.call_args.args[:2] == (
            "job-1",
            "FileExistsError",
        )
        notifier.notify.assert_not_called()


def test_notification_error_keeps_job_successful(two_outputs, tmp_path):
    """Ensures a queue error leaves the job and the next notification successful."""
    pipeline, first, second = two_outputs
    delivered = []

    def queue_error(*_):
        delivered.append((tmp_path / "mirror/job-1/info.txt").read_bytes())
        raise RuntimeError("queue unavailable")

    first.notify.side_effect = queue_error

    worker.run_job({}, pipeline)

    assert delivered == [b"info"]
    for notifier, path in [(first, "job-1/image.bin"), (second, "job-1/info.txt")]:
        notifier.notify.assert_called_once()
        assert notifier.notify.call_args.args[:2] == ("job-1", True)
        assert list(notifier.notify.call_args.args[2]) == [path]
        notifier.notify_failure.assert_not_called()


@pytest.fixture
def shared_webhook(two_outputs, monkeypatch):
    pipeline, _, _ = two_outputs
    url = "https://fixture.invalid/complete"
    monkeypatch.setenv("TEST_CALLBACK", url)
    first, second = pipeline.output_configs
    first.notification_handler = WebhookNotificationHandler(
        {"url": url, "headers": {"X-Project": "demo"}}
    )
    second.notification_handler = WebhookNotificationHandler(
        {"url_from_env": "TEST_CALLBACK", "headers": {"x-project": "demo"}}
    )
    queue = Mock()
    monkeypatch.setattr("jihanki.pipeline.output.notification.Queue", queue)
    return pipeline, queue.return_value.enqueue


@pytest.mark.parametrize("first_enabled", [False, True])
def test_webhook_start(shared_webhook, monkeypatch, first_enabled):
    """Ensures one or both opt-ins send one start and separate results."""
    pipeline, enqueue = shared_webhook
    first, second = pipeline.output_configs
    first.notification_handler.notify_start = first_enabled
    second.notification_handler = WebhookNotificationHandler(
        {
            "url_from_env": "TEST_CALLBACK",
            "headers": {"x-project": "demo"},
            "notify_start": True,
        }
    )
    post = Mock(return_value=Mock(status_code=204))
    monkeypatch.setattr(requests, "post", post)

    worker.run_job({}, pipeline)

    assert enqueue.call_count == 2
    _, url, result, headers = enqueue.call_args_list[0].args
    assert result["success"] is True
    assert "status" not in result
    assert "error" not in result
    assert set(result["files"]) == {"job-1/image.bin"}
    assert set(enqueue.call_args_list[1].args[2]["files"]) == {"job-1/info.txt"}
    assert result["started_at"].endswith("Z")

    post.assert_called_once_with(
        url,
        json={
            "job_id": "job-1",
            "status": "running",
            "started_at": result["started_at"],
        },
        headers=requests.structures.CaseInsensitiveDict(headers),
        timeout=(1, 2),
        allow_redirects=False,
        stream=True,
    )


def test_webhook_start_delivery_failure(shared_webhook, monkeypatch, caplog):
    """Ensures a failed start POST neither leaks details nor fails the build."""
    pipeline, enqueue = shared_webhook
    pipeline.output_configs[0].notification_handler.notify_start = True
    post = Mock(side_effect=requests.Timeout("private header"))
    monkeypatch.setattr(requests, "post", post)

    worker.run_job({}, pipeline)

    post.assert_called_once()
    assert "private header" not in caplog.text
    assert enqueue.call_args.args[2]["success"] is True


def test_webhook_start_job_timeout(shared_webhook, monkeypatch, tmp_path):
    """Ensures a worker timeout during the POST fails the job and reports failure."""
    pipeline, enqueue = shared_webhook
    pipeline.output_configs[0].notification_handler.notify_start = True
    pipeline.output_configs.pop()
    monkeypatch.setattr(requests, "post", Mock(side_effect=JobTimeoutException()))

    with pytest.raises(JobTimeoutException):
        worker.run_job({}, pipeline)

    assert not (tmp_path / "scratch").exists()
    enqueue.assert_called_once()
    result = enqueue.call_args.args[2]
    assert result["success"] is False
    assert "status" not in result
    assert result["error"] == "Build exceeded its configured timeout"


def test_shared_webhook_success(shared_webhook, monkeypatch):
    """Ensures older jobs and default settings send only results."""
    pipeline, enqueue = shared_webhook
    del pipeline.output_configs[0].notification_handler.notify_start
    post = Mock()
    monkeypatch.setattr(requests, "post", post)

    worker.run_job({}, pipeline)

    post.assert_not_called()
    assert enqueue.call_count == 2
    payload = enqueue.call_args.args[2]
    assert "status" not in payload
    assert payload["success"] is True


def test_shared_webhook_distinct_zips(shared_webhook, tmp_path):
    """Ensures each ZIP reports its own checksum to the shared webhook."""
    pipeline, enqueue = shared_webhook
    for output in pipeline.output_configs:
        output.packager = ZipPackager()

    worker.run_job({}, pipeline)

    first = hashlib.sha256((tmp_path / "delivered/job-1.zip").read_bytes()).hexdigest()
    second = hashlib.sha256((tmp_path / "mirror/job-1.zip").read_bytes()).hexdigest()
    assert first != second
    assert enqueue.call_count == 2
    for call, checksum in zip(enqueue.call_args_list, (first, second)):
        _, url, payload, _ = call.args
        assert url == "https://fixture.invalid/complete"
        assert payload["success"] is True
        assert payload["files"] == {"job-1.zip": checksum}


def test_webhook_headers_separate_recipients(shared_webhook, monkeypatch):
    """Ensures different headers keep start preferences and checksums separate."""
    pipeline, enqueue = shared_webhook
    second = pipeline.output_configs[1].notification_handler
    second.headers = {"X-Project": "other"}
    second.notify_start = True
    post = Mock(return_value=Mock(status_code=204))
    monkeypatch.setattr(requests, "post", post)

    worker.run_job({}, pipeline)

    post.assert_called_once()
    assert post.call_args.kwargs["headers"] == {"X-Project": "other"}
    assert {
        call.args[3]["X-Project"]: list(call.args[2]["files"])
        for call in enqueue.call_args_list
    } == {
        "demo": ["job-1/image.bin"],
        "other": ["job-1/info.txt"],
    }


def test_discord_per_output(two_outputs, monkeypatch):
    """Ensures Jihanki queues a separate Discord post for each output."""
    pipeline, _, _ = two_outputs
    enqueue = Mock()
    monkeypatch.setattr("rq.Queue.enqueue", enqueue)
    for output in pipeline.output_configs:
        output.notification_handler = DiscordNotificationHandler(
            {"webhook": "https://fixture.invalid/discord"}
        )

    worker.run_job({}, pipeline)

    assert enqueue.call_count == 2


@pytest.mark.parametrize("value", ["true", 1, None])
def test_webhook_invalid_notify_start(value):
    """Ensures only a boolean can enable start notifications."""
    with pytest.raises(ValueError, match="notify_start"):
        WebhookNotificationHandler(
            {"url": "https://fixture.invalid", "notify_start": value}
        )
