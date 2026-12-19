import hashlib
from io import BytesIO
from unittest.mock import Mock
from zipfile import ZipFile

import boto3
import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from moto import mock_aws

from jihanki.pipeline.output import Output, destination
from jihanki.pipeline.schema import OutputSchema


def _make_output(packager="copy", **options):
    output = Output(
        OutputSchema(
            patterns=["*"],
            packager=packager,
            destination={"provider": "s3", "options": {"bucket": "builds", **options}},
            notify={"destination": "none"},
        )
    )
    output.notification_handler = Mock()
    return output


def _prepare_upload(tmp_path, packager):
    s3 = boto3.resource("s3", region_name="us-east-1")
    bucket = s3.create_bucket(Bucket="builds")
    (tmp_path / "one").write_bytes(b"abc")
    (tmp_path / "two").write_bytes(b"def")
    return _make_output(packager=packager), bucket


def _mock_uploads(monkeypatch):
    factory = Mock()
    monkeypatch.setattr(boto3, "client", factory)
    waits = []
    monkeypatch.setattr(destination, "monotonic", lambda: sum(waits))
    monkeypatch.setattr(destination, "sleep", waits.append)
    return factory.return_value.put_object, waits


@mock_aws
def test_copy_upload(tmp_path):
    """Ensures copy stores each file under the job ID with its original contents."""
    output, bucket = _prepare_upload(tmp_path, "copy")

    output.deliver("job", True, tmp_path)

    uploaded = {obj.key: obj.get()["Body"].read() for obj in bucket.objects.all()}
    assert uploaded == {"job/one": b"abc", "job/two": b"def"}


@mock_aws
def test_zip_upload(tmp_path):
    """Ensures ZIP delivery stores all files in a single archive named for the job."""
    output, bucket = _prepare_upload(tmp_path, "zip")

    output.deliver("job", True, tmp_path)

    assert [obj.key for obj in bucket.objects.all()] == ["job.zip"]

    body = bucket.Object("job.zip").get()["Body"].read()
    with ZipFile(BytesIO(body)) as archive:
        assert sorted(archive.namelist()) == ["one", "two"]
        assert archive.read("one") == b"abc"
        assert archive.read("two") == b"def"


@pytest.mark.parametrize("packager", ["copy", "zip"])
@mock_aws
def test_notification_checksums(tmp_path, packager):
    """Ensures the success notification reports checksums of the uploaded objects."""
    output, bucket = _prepare_upload(tmp_path, packager)

    output.deliver("job", True, tmp_path)

    hashes = {
        obj.key: hashlib.sha256(obj.get()["Body"].read()).hexdigest()
        for obj in bucket.objects.all()
    }
    output.notification_handler.notify.assert_called_once_with(
        "job", True, hashes, None, None
    )


@mock_aws
def test_missing_bucket(tmp_path):
    """Ensures delivery to a nonexistent bucket fails without reporting success."""
    output = _make_output(bucket="missing")
    (tmp_path / "image.bin").write_bytes(b"abc")

    with pytest.raises(ClientError, match="NoSuchBucket"):
        output.deliver("job", True, tmp_path)

    output.notification_handler.notify.assert_not_called()


def test_missing_etag_prevents_success_notification(monkeypatch, tmp_path):
    """Ensures an HTTP 200 response without an ETag cannot trigger a success notification."""
    # A misrouted PUT can return an HTML page instead of storing the artifact.
    put, _ = _mock_uploads(monkeypatch)
    put.return_value = {"ResponseMetadata": {"HTTPStatusCode": 200}}
    output = _make_output()
    (tmp_path / "file").write_bytes(b"abc")

    with pytest.raises(RuntimeError, match="ETag"):
        output.deliver("job", True, tmp_path)

    output.notification_handler.notify.assert_not_called()


@pytest.mark.parametrize(
    "seconds, expected", [(0, None), (60, {"total_max_attempts": 1})]
)
def test_sdk_retry_policy(monkeypatch, tmp_path, seconds, expected):
    """Ensures only one retry policy is active for each upload."""
    factory = Mock()
    factory.return_value.put_object.return_value = {"ETag": "etag"}
    monkeypatch.setattr(boto3, "client", factory)
    output = _make_output(retry_seconds=seconds)
    (tmp_path / "file").write_bytes(b"abc")

    output.deliver("job", True, tmp_path)

    assert factory.call_args.kwargs["config"].retries == expected


def test_retries_only_failed_file_from_start(monkeypatch, tmp_path):
    """Ensures retrying a timed-out file starts from byte zero and skips completed files."""
    put, waits = _mock_uploads(monkeypatch)
    output = _make_output(retry_seconds=11)
    (tmp_path / "a").write_bytes(b"first")
    (tmp_path / "b").write_bytes(b"second")
    attempts = []

    def timeout_on_second_file(*, Bucket, Key, Body):
        output.notification_handler.notify.assert_not_called()
        attempts.append((Key, Body.read()))
        if len(attempts) == 2:
            raise ReadTimeoutError(endpoint_url="https://example.org")
        return {"ETag": "etag"}

    put.side_effect = timeout_on_second_file

    output.deliver("job", True, tmp_path)

    assert attempts == [("job/a", b"first"), ("job/b", b"second"), ("job/b", b"second")]
    assert waits == [5]
    output.notification_handler.notify.assert_called_once()


def test_each_file_gets_its_own_retry_window(monkeypatch, tmp_path):
    """Ensures time spent retrying one file does not shorten the next file's window."""
    put, waits = _mock_uploads(monkeypatch)
    output = _make_output(retry_seconds=6)
    (tmp_path / "a").write_bytes(b"first")
    (tmp_path / "b").write_bytes(b"second")
    error = ClientError({"ResponseMetadata": {"HTTPStatusCode": 502}}, "PutObject")
    put.side_effect = [error, {"ETag": "a"}, error, {"ETag": "b"}]

    output.deliver("job", True, tmp_path)

    # Did both files get a retry even though the total wait exceeded six seconds?
    assert waits == [5, 5]

    keys = [call.kwargs["Key"] for call in put.call_args_list]
    assert keys == ["job/a", "job/a", "job/b", "job/b"]


@pytest.mark.parametrize("seconds, attempts", [(0, 1), (60, 12)])
def test_retry_window_expires(monkeypatch, tmp_path, seconds, attempts):
    """Ensures the worker never starts a retry at or after the deadline."""
    put, waits = _mock_uploads(monkeypatch)
    put.side_effect = ClientError(
        {"ResponseMetadata": {"HTTPStatusCode": 503}}, "PutObject"
    )
    output = _make_output(retry_seconds=seconds)
    (tmp_path / "firmware").write_bytes(b"abc")

    with pytest.raises(ClientError):
        output.deliver("job", True, tmp_path)

    assert put.call_count == attempts
    assert waits == [5] * (attempts - 1)
    output.notification_handler.notify.assert_not_called()


@pytest.mark.parametrize("status", [403, 409])
def test_permanent_error_fails_immediately(monkeypatch, tmp_path, status):
    """Ensures a permanent S3 error fails delivery without waiting or retrying."""
    put, waits = _mock_uploads(monkeypatch)
    put.side_effect = ClientError(
        {"ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject"
    )
    output = _make_output(retry_seconds=60)
    (tmp_path / "firmware").write_bytes(b"abc")

    with pytest.raises(ClientError):
        output.deliver("job", True, tmp_path)

    put.assert_called_once()
    assert waits == []
    output.notification_handler.notify.assert_not_called()
