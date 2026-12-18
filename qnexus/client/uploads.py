"""Experimental direct-to-S3 uploads to Nexus."""

import os
import stat
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, HttpUrl, ValidationError

from qnexus.client import get_nexus_client
from qnexus.context import get_active_project, merge_properties_from_context
from qnexus.exceptions import ResourceCreateFailed, UploadTransferFailed
from qnexus.models.annotations import CreateAnnotations, PropertiesDict
from qnexus.models.references import ProjectRef

_MAX_UPLOAD_SIZE = 1 << 30
_UPLOADS_PATH = "/api/experimental/uploads/v1beta"


class UploadResourceType(str, Enum):
    """Resource types accepted by the Nexus uploads API."""

    HUGR = "hugr"
    GPU_DECODER_CONFIG = "gpu_decoder_config"
    WASM = "wasm"
    QIR = "qir"


class UploadReceipt(BaseModel):
    """A reservation whose bytes were accepted by S3."""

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


@merge_properties_from_context
def upload(
    path: Path,
    *,
    resource_type: UploadResourceType,
    name: str,
    project: ProjectRef | None = None,
    description: str | None = None,
    properties: PropertiesDict | None = None,
) -> UploadReceipt:
    """Reserve an upload in Nexus and stream a local file directly to S3.

    The active project is used when no project is supplied. The receipt's ID
    is reserved for the future resource. S3 acceptance precedes validation
    and publication, so the receipt alone does not make the resource usable.

    Raises:
        ResourceCreateFailed: Nexus rejected the reservation or returned invalid
            transfer instructions.
        UploadTransferFailed: S3 rejected the transfer or its outcome is unknown.
    """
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

        # A separate client keeps Nexus authentication on the reservation request.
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

    return UploadReceipt(id=reservation.id, expires_at=reservation.expires_at)
