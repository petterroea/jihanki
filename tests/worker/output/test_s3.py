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


def make_output(packager="copy", **options):
    return Output(
        OutputSchema(
            patterns=["*"],
            packager=packager,
            destination={"provider": "s3", "options": options},
            notify={"destination": "none"},
        )
    )


def test_bucket_required():
    with pytest.raises(ValueError, match="bucket"):
        make_output()


@pytest.mark.parametrize("packager", ["copy", "zip"])
@mock_aws
def test_upload(tmp_path, packager):
    s3 = boto3.resource("s3", region_name="us-east-1")
    bucket = s3.create_bucket(Bucket="builds")
    output = make_output(packager, bucket="builds")
    output.notification_handler = Mock()
    files = {"one": b"abc", "two": b"def"}
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)

    output.deliver("job", True, tmp_path)

    uploaded = {obj.key: obj.get()["Body"].read() for obj in bucket.objects.all()}
    if packager == "copy":
        assert uploaded == {f"job/{name}": data for name, data in files.items()}
    else:
        assert set(uploaded) == {"job.zip"}
        with ZipFile(BytesIO(uploaded["job.zip"])) as archive:
            assert {name: archive.read(name) for name in archive.namelist()} == files

    hashes = {key: hashlib.sha256(data).hexdigest() for key, data in uploaded.items()}
    output.notification_handler.notify.assert_called_once_with(
        "job", True, hashes, None, None
    )


@mock_aws
def test_missing_bucket(tmp_path):
    output = make_output(bucket="missing")
    assert output.dictify()["Destination"] == "S3 bucket missing"
    output.notification_handler = Mock()
    (tmp_path / "image.bin").write_bytes(b"abc")

    with pytest.raises(ClientError, match="NoSuchBucket"):
        output.deliver("job", True, tmp_path)
    output.notification_handler.notify.assert_not_called()


def test_missing_etag_prevents_success_notification(monkeypatch, tmp_path):
    # A misrouted PUT can return HTTP 200 with an HTML page and no ETag.
    client = Mock()
    client.put_object.return_value = {"ResponseMetadata": {"HTTPStatusCode": 200}}
    monkeypatch.setattr(boto3, "client", Mock(return_value=client))
    output = make_output(bucket="builds")
    output.notification_handler = Mock()
    (tmp_path / "file").write_bytes(b"abc")
    with pytest.raises(RuntimeError, match="ETag"):
        output.deliver("job", True, tmp_path)
    output.notification_handler.notify.assert_not_called()


@pytest.mark.parametrize("seconds", [-1, True, "60", 1.5])
def test_invalid_retry_window(seconds):
    with pytest.raises(ValueError, match="retry_seconds"):
        make_output(bucket="fw", retry_seconds=seconds)


def http_error(status):
    return ClientError({"ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject")


@pytest.fixture
def s3_clock(monkeypatch):
    client = Mock()
    factory = Mock(return_value=client)
    monkeypatch.setattr(boto3, "client", factory)
    waits = []
    monkeypatch.setattr(destination, "monotonic", lambda: sum(waits))
    monkeypatch.setattr(destination, "sleep", waits.append)
    return factory, client, waits


def test_retries_only_failed_file_from_start(s3_clock, tmp_path):
    factory, client, waits = s3_clock
    output = make_output(bucket="fw", retry_seconds=11)
    output.notification_handler = Mock()
    (tmp_path / "a").write_bytes(b"first")
    (tmp_path / "b").write_bytes(b"second")
    attempts = []

    def put(*, Bucket, Key, Body):
        output.notification_handler.notify.assert_not_called()
        attempts.append((Key, Body.read()))
        if len(attempts) in (1, 3):
            raise http_error(502)
        if len(attempts) == 4:
            raise ReadTimeoutError(endpoint_url="https://example.org")
        return {"ETag": "etag"}

    client.put_object.side_effect = put
    output.deliver("job", True, tmp_path)
    assert attempts == [("job/a", b"first")] * 2 + [("job/b", b"second")] * 3
    assert waits == [5, 5, 5]
    assert factory.call_args.kwargs["config"].retries == {"total_max_attempts": 1}
    output.notification_handler.notify.assert_called_once()


@pytest.mark.parametrize(
    "status, seconds, attempts",
    [(503, 60, 12), (502, 0, 1), (403, 60, 1), (409, 60, 1)],
)
def test_retry_limits(s3_clock, tmp_path, status, seconds, attempts):
    factory, client, waits = s3_clock
    output = make_output(bucket="fw", retry_seconds=seconds)
    output.notification_handler = Mock()
    (tmp_path / "firmware").write_bytes(b"abc")
    client.put_object.side_effect = http_error(status)
    with pytest.raises(ClientError):
        output.deliver("job", True, tmp_path)
    assert client.put_object.call_count == attempts
    assert waits == [5] * (attempts - 1)
    output.notification_handler.notify.assert_not_called()
    if not seconds:
        assert factory.call_args.kwargs["config"].retries is None
