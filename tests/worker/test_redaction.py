import asyncio
import json
import logging
import socket
import traceback
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from docker.utils.socket import frames_iter
from rq.job import Job
from sanic.compat import Header

from jihanki import worker
from jihanki.pipeline import Pipeline
from jihanki.pipeline.output.notification import send_webhook_async
from jihanki.pipeline.schema import PipelineSchema
from jihanki.redaction import Redactor, masked_lines

DYNAMIC = "private+field[1]"
STATIC = "private-static"
FILE = "private-file\nsecond-line\n"
URL = "https://example.org/hook/token-abc"
FIELDS = {"pipeline": "test", "password": DYNAMIC, "credential": FILE}


def schema(tmp_path):
    return {
        "build": {
            "command": "build",
            "privileged_command": "setup",
            "container": "test",
            "persist_build_logs_to": str(tmp_path / "logs"),
        },
        "input": {
            "environment": {
                "PASSWORD": {
                    "source": "field",
                    "fieldname": "password",
                    "secret": True,
                },
                "FIXED": {"source": "static", "value": STATIC, "secret": True},
                "OTHER": {"source": "static", "value": "unmarked"},
            },
            "files": [
                {"fieldname": "credential", "destination": "/token", "secret": True}
            ],
        },
        "output": [
            {
                "patterns": ["*.bin"],
                "destination": {
                    "provider": "filesystem",
                    "options": {"location": str(tmp_path / "out")},
                },
                "notify": {"destination": "webhook", "options": {"url": URL}},
            }
        ],
    }


def assert_hidden(text):
    for value in (DYNAMIC, STATIC, *FILE.splitlines()):
        assert value not in text


@pytest.fixture()
def job(tmp_path, monkeypatch):
    pipeline = Pipeline(
        "test", PipelineSchema.model_validate(schema(tmp_path)), tmp_path / "p.yml"
    )
    pipeline.notify_failure = Mock()
    docker = Mock()
    monkeypatch.setattr(worker.docker, "from_env", lambda: docker)
    monkeypatch.setattr(worker, "get_current_job", lambda: SimpleNamespace(id="job-1"))
    monkeypatch.setenv("SCRATCH_DIR", str(tmp_path / "scratch"))
    return pipeline, docker.containers.create


def test_stream_masks_complete_lines_and_split_utf8():
    values = ["short", "short.long", "测试", "", None, "x[y]"]
    chunks = [bytes([byte]) for byte in "before 测试\nshort.long short x[y]".encode()]
    assert list(masked_lines(chunks, Redactor(values))) == [
        "before [REDACTED]",
        "[REDACTED] [REDACTED] [REDACTED]",
    ]
    assert list(masked_lines([b"prefix\nno", b"rmal\nlast\xff"], Redactor([]))) == [
        "prefix",
        "normal",
        "last�",
    ]


def test_tty_output_masks_first_line(caplog):
    """Ensures the first bytes reach the redactor when a command uses a TTY."""
    caplog.set_level(logging.DEBUG)
    container = Mock()
    api = container.client.api
    api.exec_inspect.return_value = {"ExitCode": 0}

    def start(exec_id, *, stream, tty=False):
        return (chunk for _, chunk in frames_iter(reader, tty))

    api.exec_start.side_effect = start
    reader, writer = socket.socketpair()
    with reader, writer:
        writer.sendall(DYNAMIC.encode())
        writer.shutdown(socket.SHUT_WR)

        output, _ = worker.docker_exec_run(
            container, "/", "build", "root", redact=Redactor([DYNAMIC])
        )

    assert output == "[REDACTED]"
    assert "docker STDOUT/ERR: [REDACTED]" in caplog.messages


def test_setup_and_build_logs(job, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    pipeline, create = job
    assert_hidden(str(pipeline.dictify()))
    api = create.return_value.client.api
    api.exec_start.side_effect = [
        [b"ok\nprivate+", b"field[1]\nprivate-static"],
        [b"private-file\r\nsecond-", b"line\r\nsafe text"],
    ]
    api.exec_inspect.side_effect = [{"ExitCode": 0}, {"ExitCode": 2}]
    with pytest.raises(worker.BuildFailed):
        worker.run_job(FIELDS, pipeline)

    env = create.call_args.kwargs["environment"]
    assert env["PASSWORD"] == DYNAMIC and env["FIXED"] == STATIC
    assert env["OTHER"] == "unmarked"
    for call in api.exec_create.call_args_list:
        assert call.kwargs["environment"] == env
    saved = next((tmp_path / "logs").glob("*.log")).read_text()
    assert_hidden(saved + caplog.text)
    assert saved == "ok\n[REDACTED]\n[REDACTED]\n[REDACTED]\n[REDACTED]\nsafe text"
    assert "unmarked" in caplog.text and "command=setup" in caplog.text
    assert "safe text" in caplog.text and "private+" not in caplog.text


@pytest.mark.parametrize("error", [RuntimeError(DYNAMIC), worker.BuildFailed(STATIC)])
def test_errors_are_safe_for_rq_and_webhooks(job, caplog, error):
    pipeline, create = job
    create.side_effect = error
    with pytest.raises(worker.BuildFailed) as exc:
        worker.run_job(FIELDS, pipeline)
    assert_hidden(caplog.text + "".join(traceback.format_exception(exc.value)))
    assert_hidden(str(pipeline.notify_failure.call_args))


def test_rq_log_fields(job, caplog):
    pipeline, _ = job
    logger = logging.getLogger("rq.worker")
    logger.error("job failed", extra={"arguments": (FIELDS, pipeline)})
    visible, _ = caplog.records[-1].arguments
    assert visible == {
        "pipeline": "test",
        "password": "[REDACTED]",
        "credential": "[REDACTED]",
    }
    assert FIELDS["password"] == DYNAMIC
    logger.error("other job", extra={"arguments": ("other",), "kwargs": {"url": URL}})
    assert caplog.records[-1].arguments == ("other",)
    assert caplog.records[-1].kwargs == {"url": URL}


def test_webhook_failure_log_fields(caplog):
    """Ensures structured RQ errors omit webhook credentials."""
    logger = logging.getLogger("rq.worker")
    fields = {
        "func": Job.create(send_webhook_async, connection=Mock()).func_name,
        "arguments": (URL, {}, {"Authorization": DYNAMIC}),
        "kwargs": {"retry_transient": True},
    }

    logger.error("webhook failed", extra=fields)

    record = caplog.records[-1]
    assert record.func == fields["func"]
    assert record.arguments == ()
    assert record.kwargs == {}


def test_enqueue_description(tmp_path, monkeypatch, caplog):
    """Ensures build jobs use a redacted description and are deleted on failure."""
    caplog.set_level(logging.DEBUG)
    path = tmp_path / "p.yml"
    path.write_text(
        yaml.safe_dump({"version": "1", "pipelines": {"test": schema(tmp_path)}})
    )
    monkeypatch.setenv("PIPELINES_LOCATION", str(path))
    monkeypatch.setenv("JIHANKI_TOKEN", "test")
    from jihanki import webserver

    enqueue = Mock(return_value=SimpleNamespace(id="job-1"))
    monkeypatch.setattr(webserver.q, "enqueue", enqueue)

    request = SimpleNamespace(json=FIELDS, headers=Header())
    response = asyncio.run(webserver.enqueue_job(request))

    assert response.status == 200
    assert enqueue.call_args.args[1] == FIELDS
    assert enqueue.call_args.kwargs["failure_ttl"] == 0

    description = enqueue.call_args.kwargs["description"]
    assert "'pipeline': 'test'" in description and "[REDACTED]" in description
    assert "unmarked" in caplog.text and URL not in caplog.text
    assert_hidden(caplog.text + description)


def test_unmarked_job_keeps_diagnostics(job, caplog):
    pipeline, create = job
    for var in pipeline.input.environment_variables.values():
        var.secret = False
    pipeline.input.files[0].secret = False
    assert not pipeline.input.secret_fields()
    assert STATIC in str(pipeline.dictify())
    create.side_effect = ValueError(DYNAMIC)
    with pytest.raises(ValueError, match="private"):
        worker.run_job(FIELDS, pipeline)
    assert DYNAMIC in caplog.text


@pytest.fixture()
def submission(tmp_path, monkeypatch):
    path = tmp_path / "p.yml"
    path.write_text(
        yaml.safe_dump({"version": "1", "pipelines": {"test": schema(tmp_path)}})
    )
    monkeypatch.setenv("PIPELINES_LOCATION", str(path))
    monkeypatch.setenv("JIHANKI_TOKEN", "test")
    from jihanki import webserver

    monkeypatch.setattr(webserver, "pipelines", webserver.get_pipelines(path))
    store = {}

    def save(key, data, *, ex):
        store[key] = data.encode() if isinstance(data, str) else data

    pipe = Mock()
    pipe.get.side_effect = store.get
    pipe.set.side_effect = save
    connection = Mock()
    connection.pipeline.return_value = pipe
    connection.__rq_redis_server_version = (7, 0, 0)
    monkeypatch.setattr(webserver.q, "connection", connection)
    enqueue = Mock(wraps=webserver.q.enqueue)
    monkeypatch.setattr(webserver.q, "enqueue", enqueue)
    monkeypatch.setattr(
        webserver.redis_connection,
        "transaction",
        lambda fn, *keys, **kwargs: fn(pipe),
    )

    def send(fields, *keys, authorization="Token test"):
        headers = Header(("Idempotency-Key", key) for key in keys)
        if authorization:
            headers["Authorization"] = authorization
        request = SimpleNamespace(json=fields, path="/api/v1/job", headers=headers)
        denied = asyncio.run(webserver.token_checker(request))
        if denied is not None:
            return denied
        return asyncio.run(webserver.enqueue_job(request))

    return webserver, pipe, store, send


@pytest.mark.parametrize("key", ["!", "x" * 255])
def test_idempotent_submission(submission, key):
    """Ensures retries return the queued ID without renewing the 24-hour receipt."""
    webserver, pipe, receipts, send = submission
    accepted = send(FIELDS, key)
    replay = send(dict(reversed(list(FIELDS.items()))), key)

    assert accepted.status == replay.status == 200
    job_id = json.loads(accepted.body)["job_id"]
    assert job_id != key
    assert json.loads(replay.body) == {"job_id": job_id}
    pipe.rpush.assert_called_once_with(webserver.q.key, job_id)
    pipe.set.assert_called_once()
    assert pipe.set.call_args.kwargs["ex"] == 86400
    pipe.expire.assert_not_called()
    options = webserver.q.enqueue.call_args.kwargs
    assert options.get("job_id") is None
    assert options["failure_ttl"] == 0
    assert_hidden(str(receipts) + options["description"])


def test_replay_without_pipeline(submission):
    """Ensures authenticated retries survive removal of the job and pipeline."""
    webserver, pipe, _, send = submission
    key = "build/42:retry"
    accepted = send(FIELDS, key)
    assert accepted.status == 200
    webserver.pipelines.clear()

    assert send(FIELDS, key, authorization=None).status == 401
    assert send(FIELDS, key, authorization="Token wrong").status == 403
    replay = send(FIELDS, key)
    assert replay.status == 200
    assert json.loads(replay.body) == json.loads(accepted.body)
    assert send(dict(FIELDS, password="changed"), key).status == 409
    assert send(FIELDS, "other").status == 400
    pipe.set.assert_called_once()
    pipe.rpush.assert_called_once()


def test_submission_after_expiry(submission):
    """Ensures an expired receipt allows a fresh job with a new ID."""
    _, pipe, receipts, send = submission
    first = send(FIELDS, "one")
    receipts.clear()

    renewed = send(FIELDS, "one")

    assert first.status == renewed.status == 200
    assert json.loads(first.body)["job_id"] != json.loads(renewed.body)["job_id"]
    assert pipe.rpush.call_count == 2


def test_replay_after_token_rotation(submission, monkeypatch):
    """Ensures a new token cannot recover or reuse an accepted key."""
    webserver, pipe, _, send = submission
    assert send(FIELDS, "one").status == 200
    monkeypatch.setattr(webserver, "token", "new")

    assert send(FIELDS, "one", authorization="Token new").status == 409
    pipe.rpush.assert_called_once()


@pytest.mark.parametrize(
    "keys", [("",), ("a b",), ("a\t",), ("\x7f",), ("é",), ("x" * 256,), ("a", "b")]
)
def test_invalid_idempotency_key(submission, keys):
    """Ensures invalid or repeated keys leave no job or receipt."""
    _, pipe, _, send = submission
    assert send(FIELDS, *keys).status == 400
    pipe.set.assert_not_called()
    pipe.rpush.assert_not_called()


@pytest.mark.parametrize("first_keys,second_keys", [((), ()), (("a",), ("b",))])
def test_independent_submissions(submission, first_keys, second_keys):
    """Ensures missing or distinct keys create independent jobs."""
    _, pipe, _, send = submission

    first = send(FIELDS, *first_keys)
    second = send(FIELDS, *second_keys)

    assert first.status == second.status == 200
    assert json.loads(first.body)["job_id"] != json.loads(second.body)["job_id"]
    assert pipe.rpush.call_count == 2
