"""Tests for the Nexus reservation, direct S3 transfer, and status subscription."""

import json
from collections.abc import Iterator
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import MagicMock, call
from uuid import UUID

import httpx
import pytest
import respx

import qnexus as qnx
from qnexus.exceptions import ResourceCreateFailed, UploadTransferFailed
from qnexus.models.annotations import Annotations, PropertiesDict
from qnexus.models.references import ProjectRef

_NEXUS_URL = "https://nexus.example.test"
_UPLOADS_URL = f"{_NEXUS_URL}/api/experimental/uploads/v1beta"
_S3_URL = "https://quarantine.s3.us-west-2.amazonaws.com/"
_UPLOAD_ID = UUID("fe152170-6ca5-4d94-9619-6908efee8aed")
_STATUS_URL = (
    f"wss://nexus.example.test/api/experimental/uploads/v1beta/{_UPLOAD_ID}/ws"
)
_PROJECT = ProjectRef(
    id=UUID("cf975dd0-9030-4966-b694-fe59f5171e44"),
    annotations=Annotations(name="Upload project"),
    contents_modified=datetime(2026, 12, 17, tzinfo=timezone.utc),
)
_RESERVATION_EXPIRY = "2026-12-18T12:00:00Z"
_FIELDS = {
    "key": str(_UPLOAD_ID),
    "policy": "example-policy",
    "x-amz-signature": "example-signature",
    "x-amz-security-token": "example-session-token",
}
_FILE_BYTES = b"\x00\xff\x10\r\nexample file\x00"


def _reservation() -> dict[str, object]:
    return {
        "id": str(_UPLOAD_ID),
        "expires_at": _RESERVATION_EXPIRY,
        "transfer": {
            "method": "POST",
            "url": _S3_URL,
            "fields": _FIELDS,
            "expires_at": "2026-12-17T12:15:00Z",
        },
    }


@pytest.fixture
def mock_websocket(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    connect = MagicMock()
    socket = connect.return_value
    socket.__enter__.return_value = socket
    socket.recv.side_effect = [
        '{"status":"awaiting_upload","status_description":null}',
        '{"status":"uploaded","status_description":null}',
    ]
    monkeypatch.setattr(qnx.uploads, "connect", connect)
    return connect


@pytest.fixture
def mock_http(
    monkeypatch: pytest.MonkeyPatch, mock_websocket: MagicMock
) -> Iterator[respx.MockRouter]:
    with (
        respx.mock(assert_all_called=False) as router,
        httpx.Client(
            base_url=_NEXUS_URL,
            headers={"Authorization": "Bearer nexus-test-token"},
            cookies={"myqos_id": "nexus-test-cookie", "myqos_oat": "refresh-cookie"},
        ) as nexus_client,
    ):
        monkeypatch.setattr(qnx.uploads, "get_nexus_client", lambda: nexus_client)
        yield router


@pytest.fixture
def upload_file(tmp_path: Path) -> Path:
    path = tmp_path / "program.bin"
    path.write_bytes(_FILE_BYTES)
    return path


@pytest.mark.parametrize(
    ("resource_type", "wire_value"),
    [
        (qnx.uploads.UploadResourceType.HUGR, "hugr"),
        (qnx.uploads.UploadResourceType.GPU_DECODER_CONFIG, "gpu_decoder_config"),
        (qnx.uploads.UploadResourceType.WASM, "wasm"),
        (qnx.uploads.UploadResourceType.QIR, "qir"),
    ],
)
def test_reserves_and_uploads_file(
    mock_http: respx.MockRouter,
    mock_websocket: MagicMock,
    upload_file: Path,
    resource_type: qnx.uploads.UploadResourceType,
    wire_value: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    nexus = mock_http.post(_UPLOADS_URL).respond(201, json=_reservation())

    def accept_upload(request: httpx.Request) -> httpx.Response:
        mock_websocket.assert_called_once()
        mock_websocket.return_value.recv.assert_not_called()
        return httpx.Response(204)

    s3 = mock_http.post(_S3_URL).mock(side_effect=accept_upload)
    caplog.set_level("INFO", logger=qnx.uploads.__name__)

    receipt = qnx.uploads.upload(
        upload_file,
        resource_type=resource_type,
        project=_PROJECT,
        name="Test upload",
        description="Description",
        properties=PropertiesDict(shots=3, verified=False, weight=0.25, label="test"),
    )

    assert receipt.id == _UPLOAD_ID
    assert receipt.expires_at == datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
    assert mock_websocket.call_args.args == (_STATUS_URL,)
    assert mock_websocket.call_args.kwargs["additional_headers"] == {
        "Cookie": "myqos_id=nexus-test-cookie"
    }
    assert caplog.messages == [
        f"Upload {_UPLOAD_ID}: awaiting_upload",
        f"Upload {_UPLOAD_ID}: uploaded",
    ]
    mock_websocket.return_value.__exit__.assert_called_once()
    assert [str(call.request.url) for call in mock_http.calls] == [
        _UPLOADS_URL,
        _S3_URL,
    ]
    nexus_request = nexus.calls.last.request
    assert nexus_request.headers["authorization"] == "Bearer nexus-test-token"
    assert "myqos_id=nexus-test-cookie" in nexus_request.headers["cookie"]
    assert json.loads(nexus_request.content) == {
        "project_id": str(_PROJECT.id),
        "name": "Test upload",
        "description": "Description",
        "properties": {"shots": 3, "verified": False, "weight": 0.25, "label": "test"},
        "resource_type": wire_value,
        "size_bytes": len(_FILE_BYTES),
    }

    s3_request = s3.calls.last.request
    assert "cookie" not in s3_request.headers
    assert "authorization" not in s3_request.headers
    assert int(s3_request.headers["content-length"]) == len(s3_request.content)
    content_type = s3_request.headers["content-type"]
    assert content_type.startswith("multipart/form-data;")
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + s3_request.content
    )
    assert isinstance(message, EmailMessage)
    parts = list(message.iter_parts())
    assert [part.get_param("name", header="Content-Disposition") for part in parts] == [
        *_FIELDS,
        "file",
    ]
    assert [part.get_payload(decode=True) for part in parts] == [
        *(value.encode() for value in _FIELDS.values()),
        _FILE_BYTES,
    ]
    assert parts[-1].get_filename() == upload_file.name


def test_uses_active_project_and_merges_properties(
    mock_http: respx.MockRouter, upload_file: Path
) -> None:
    nexus = mock_http.post(_UPLOADS_URL).respond(201, json=_reservation())
    mock_http.post(_S3_URL).respond(204)

    with (
        qnx.context.using_project(_PROJECT),
        qnx.context.using_properties(shots=100, source="context"),
    ):
        qnx.uploads.upload(
            upload_file,
            resource_type=qnx.uploads.UploadResourceType.HUGR,
            name="example",
            properties=PropertiesDict(shots=3),
        )

    body = json.loads(nexus.calls.last.request.content)
    assert body["project_id"] == str(_PROJECT.id)
    assert body["properties"] == {"shots": 3, "source": "context"}
    assert "description" not in body


@pytest.mark.parametrize("size", [0, (1 << 30) + 1])
def test_rejects_invalid_size_before_reserving(
    mock_http: respx.MockRouter, tmp_path: Path, size: int
) -> None:
    path = tmp_path / "program.bin"
    with path.open("wb") as file:
        file.truncate(size)

    with pytest.raises(ValueError, match="Upload size"):
        qnx.uploads.upload(
            path,
            resource_type=qnx.uploads.UploadResourceType.QIR,
            project=_PROJECT,
            name="example",
        )

    assert not mock_http.calls


@pytest.mark.parametrize("is_directory", [False, True])
def test_rejects_invalid_path_before_reserving(
    mock_http: respx.MockRouter, tmp_path: Path, is_directory: bool
) -> None:
    path = tmp_path if is_directory else tmp_path / "missing.bin"

    with pytest.raises(ValueError if is_directory else FileNotFoundError):
        qnx.uploads.upload(
            path,
            resource_type=qnx.uploads.UploadResourceType.WASM,
            project=_PROJECT,
            name="example",
        )

    assert not mock_http.calls


@pytest.mark.parametrize("status", [403, 503, 201])
def test_reservation_failure_skips_s3(
    mock_http: respx.MockRouter,
    mock_websocket: MagicMock,
    upload_file: Path,
    status: int,
) -> None:
    mock_http.post(_UPLOADS_URL).respond(
        status, json={"message": "No upload instructions"}
    )

    with pytest.raises(ResourceCreateFailed) as exc_info:
        qnx.uploads.upload(
            upload_file,
            resource_type=qnx.uploads.UploadResourceType.HUGR,
            project=_PROJECT,
            name="example",
        )

    assert exc_info.value.status_code == status
    assert [str(call.request.url) for call in mock_http.calls] == [_UPLOADS_URL]
    mock_websocket.assert_not_called()


@pytest.mark.parametrize("status", [403, 307, None])
def test_transfer_failure_includes_reservation_id(
    mock_http: respx.MockRouter,
    mock_websocket: MagicMock,
    upload_file: Path,
    status: int | None,
) -> None:
    mock_http.post(_UPLOADS_URL).respond(201, json=_reservation())
    s3 = mock_http.post(_S3_URL)
    if status is None:
        s3.mock(side_effect=httpx.WriteTimeout("timed out"))
    else:
        s3.respond(status, headers={"Location": "https://other.example.test/"})

    with pytest.raises(UploadTransferFailed) as exc_info:
        qnx.uploads.upload(
            upload_file,
            resource_type=qnx.uploads.UploadResourceType.HUGR,
            project=_PROJECT,
            name="example",
        )

    assert exc_info.value.upload_id == _UPLOAD_ID
    assert exc_info.value.status_code == status
    assert [str(call.request.url) for call in mock_http.calls] == [
        _UPLOADS_URL,
        _S3_URL,
    ]
    mock_websocket.return_value.recv.assert_not_called()
    mock_websocket.return_value.__exit__.assert_called_once()


def test_status_timeout_starts_after_s3_and_is_shared_across_updates(
    mock_http: respx.MockRouter,
    mock_websocket: MagicMock,
    upload_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_http.post(_UPLOADS_URL).respond(201, json=_reservation())
    clock = 0.0
    monkeypatch.setattr(qnx.uploads, "monotonic", lambda: clock)

    def accept_upload(request: httpx.Request) -> httpx.Response:
        nonlocal clock
        clock += 60
        return httpx.Response(204)

    def receive_update(remaining: float) -> str:
        nonlocal clock
        if remaining == 5:
            clock += 2
            return '{"status":"awaiting_upload"}'
        raise TimeoutError

    mock_http.post(_S3_URL).mock(side_effect=accept_upload)
    socket = mock_websocket.return_value
    socket.recv.side_effect = receive_update

    with pytest.raises(TimeoutError, match=rf"{_UPLOAD_ID}.*5s.*awaiting_upload"):
        qnx.uploads.upload(
            upload_file,
            resource_type=qnx.uploads.UploadResourceType.WASM,
            project=_PROJECT,
            name="example",
            status_timeout=5,
        )

    assert socket.recv.call_args_list == [call(5), call(3)]
    socket.__exit__.assert_called_once()
