"""Experimental direct-to-S3 uploads to Nexus."""

import logging
import math
import os
import stat
from datetime import datetime
from enum import Enum
from http.cookies import SimpleCookie
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, HttpUrl, ValidationError
from websockets.exceptions import InvalidStatus, WebSocketException
from websockets.sync.client import connect
from websockets.sync.connection import Connection

from qnexus.client import get_nexus_client
from qnexus.config import CONFIG
from qnexus.context import get_active_project, merge_properties_from_context
from qnexus.exceptions import (
    ResourceCreateFailed,
    ResourceFetchFailed,
    UploadTransferFailed,
)
from qnexus.models.annotations import CreateAnnotations, PropertiesDict
from qnexus.models.references import ProjectRef

_MAX_UPLOAD_SIZE = 1 << 30
_UPLOADS_PATH = "/api/experimental/uploads/v1beta"

logger = logging.getLogger(__name__)


class UploadResourceType(str, Enum):
    """Resource types accepted by the Nexus uploads API."""

    HUGR = "hugr"
    GPU_DECODER_CONFIG = "gpu_decoder_config"
    WASM = "wasm"
    QIR = "qir"


class UploadReceipt(BaseModel):
    """A reservation whose transfer has been acknowledged by Nexus."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    expires_at: datetime


class _UploadTransfer(BaseModel):
    method: Literal["POST"]
    url: HttpUrl
    fields: dict[str, str]
    expires_at: datetime


class _UploadReservation(UploadReceipt):
    transfer: _UploadTransfer


class _UploadStatusUpdate(BaseModel):
    status: Literal["awaiting_upload", "uploaded", "validating", "valid", "invalid"]


def _connect_upload_status(request: httpx.Request, upload_id: UUID) -> Connection:
    url = request.url.copy_with(
        scheme=CONFIG.websockets_protocol,
        path=f"{request.url.path}/{upload_id}/ws",
        query=None,
    )
    cookies = SimpleCookie(request.headers.get("cookie", ""))
    headers = {}
    if "myqos_id" in cookies:
        headers["Cookie"] = cookies["myqos_id"].OutputString()
    if "on-behalf-of" in request.headers:
        headers["on-behalf-of"] = request.headers["on-behalf-of"]

    try:
        return connect(
            str(url),
            additional_headers=headers,
            ssl=httpx.create_ssl_context(verify=CONFIG.httpx_verify)
            if url.scheme == "wss"
            else None,
            close_timeout=1,
        )
    except InvalidStatus as exc:
        raise ResourceFetchFailed(
            message=f"Nexus rejected the status subscription for upload {upload_id}.",
            status_code=exc.response.status_code,
        ) from exc
    except (OSError, WebSocketException) as exc:
        raise ResourceFetchFailed(
            message=f"Could not subscribe to status updates for upload {upload_id}."
        ) from exc


def _wait_for_uploaded(
    socket: Connection, upload_id: UUID, status_timeout: float
) -> None:
    deadline = monotonic() + status_timeout
    current_status = "awaiting_upload"
    while True:
        try:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            update = _UploadStatusUpdate.model_validate_json(socket.recv(remaining))
        except TimeoutError as exc:
            raise TimeoutError(
                f"Upload {upload_id} did not reach 'uploaded' within "
                f"{status_timeout:g}s of S3 accepting it (last status: {current_status})."
            ) from exc
        except (OSError, WebSocketException, ValidationError) as exc:
            raise ResourceFetchFailed(
                message=f"Could not read status updates for upload {upload_id}."
            ) from exc

        if update.status != current_status:
            current_status = update.status
            logger.info("Upload %s: %s", upload_id, current_status)
        if current_status == "uploaded":
            return


@merge_properties_from_context
def upload(
    path: Path,
    *,
    resource_type: UploadResourceType,
    name: str,
    project: ProjectRef | None = None,
    description: str | None = None,
    properties: PropertiesDict | None = None,
    status_timeout: float = 30.0,
) -> UploadReceipt:
    """Stream a local file directly to S3 and wait for Nexus to mark it uploaded.

    The active project is used when no project is supplied. The receipt's ID
    is reserved for the future resource. Validation and publication happen
    after the upload is acknowledged.

    Args:
        status_timeout: Seconds to wait for Nexus to acknowledge the upload after
            S3 accepts the transfer. Defaults to 30 seconds.

    Raises:
        ResourceCreateFailed: Nexus rejected the reservation or returned invalid
            transfer instructions.
        UploadTransferFailed: S3 rejected the transfer or its outcome is unknown.
        ResourceFetchFailed: The Nexus upload status subscription failed.
        TimeoutError: Nexus did not mark the upload as uploaded in time.
    """
    if not math.isfinite(status_timeout) or status_timeout <= 0:
        raise ValueError("status_timeout must be a finite, positive number of seconds.")
    project = project or get_active_project(project_required=True)
    assert project is not None  # get_active_project raises if no project is active
    if not name.strip():
        raise ValueError("An upload must have a non-blank name.")
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("The upload path must point to a regular file.")

    annotations = CreateAnnotations(
        name=name, description=description, properties=properties
    ).model_dump(exclude_none=True)

    with path.open("rb") as file:
        size_bytes = os.fstat(file.fileno()).st_size
        if not 1 <= size_bytes <= _MAX_UPLOAD_SIZE:
            raise ValueError(
                f"Upload size must be between 1 and {_MAX_UPLOAD_SIZE} bytes."
            )

        response = get_nexus_client().post(
            _UPLOADS_PATH,
            json={
                **annotations,
                "resource_type": resource_type.value,
                "project_id": str(project.id),
                "size_bytes": size_bytes,
            },
        )
        if response.status_code != httpx.codes.CREATED:
            raise ResourceCreateFailed(
                message=response.text, status_code=response.status_code
            )
        try:
            reservation = _UploadReservation.model_validate_json(response.content)
        except ValidationError:
            raise ResourceCreateFailed(
                message="Nexus returned invalid upload instructions.",
                status_code=response.status_code,
            ) from None

        logger.info("Upload %s: awaiting_upload", reservation.id)
        with _connect_upload_status(response.request, reservation.id) as socket:
            # Keep Nexus credentials off the S3 request.
            try:
                with httpx.Client(
                    follow_redirects=False, timeout=httpx.Timeout(60.0, connect=10.0)
                ) as s3_client:
                    response = s3_client.post(
                        str(reservation.transfer.url),
                        data=reservation.transfer.fields,
                        files={"file": (path.name, file, "application/octet-stream")},
                    )
            except httpx.RequestError as exc:
                raise UploadTransferFailed(
                    upload_id=reservation.id,
                    message="The transfer outcome is unknown after a network error.",
                ) from exc

            if not response.is_success:
                raise UploadTransferFailed(
                    upload_id=reservation.id,
                    status_code=response.status_code,
                    message="S3 did not accept the upload.",
                )

            _wait_for_uploaded(socket, reservation.id, status_timeout)

    return UploadReceipt(id=reservation.id, expires_at=reservation.expires_at)
