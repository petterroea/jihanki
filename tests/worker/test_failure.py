from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rq.timeouts import JobTimeoutException

from jihanki import worker
from jihanki.pipeline import Pipeline
from jihanki.pipeline.output import NoArtifactsError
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
