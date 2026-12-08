from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from qnexus.models import BackendConfig
from qnexus.models.references import HUGRRef


class Program(BaseModel):
    builder_id: UUID = Field(default_factory=lambda: uuid4())
    name: str
    guppy: Any
    ref: HUGRRef | None = None


class JobItem(BaseModel):
    program: Program
    n_shots: int
    n_qubits: int


class Job(BaseModel):
    name: str
    items: list[JobItem]
    max_cost: float
    backend_config: BackendConfig
    project: str | None = None
