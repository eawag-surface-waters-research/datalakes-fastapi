from datetime import datetime
from typing import Any, Literal, Self

import sqlalchemy as sa
from pydantic import model_validator
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlmodel import Field, SQLModel

from app.enums import JobStatus, JobType, RegenerateRunStatus
from app.errors import invalid
from app.sql import enum_type


class RegenerateRunBase(SQLModel):
  dataset_ids: list[int] | None = Field(default=None, sa_type=ARRAY(sa.Integer))  # the datasets asked for, `None` for all
  skipped: list[dict[str, Any]] = Field(default_factory=list, sa_type=JSONB, sa_column_kwargs={"server_default": sa.text("'[]'::jsonb")})


class RegenerateRequest(SQLModel):
  """Which datasets to rebuild. Either `all` set to `true` or `dataset_ids`."""

  all: bool = Field(default=False, description="Rebuild every dataset except link datasets.", schema_extra={"examples": [True]})
  dataset_ids: list[int] | None = Field(
    default=None, min_length=1, description="The datasets to rebuild. Duplicates are ignored.", schema_extra={"examples": [[123, 124]]}
  )

  @model_validator(mode="after")
  def check_selection(self) -> Self:
    if self.all and self.dataset_ids is not None:
      raise invalid("Either set all to true or list dataset_ids, not both")

    if not self.all and self.dataset_ids is None:
      raise invalid("Set all to true to rebuild every dataset, or list dataset_ids")

    if self.dataset_ids is not None:
      self.dataset_ids = list(dict.fromkeys(self.dataset_ids))  # without duplicates

    return self


class SkippedDataset(SQLModel):
  dataset_id: int
  code: Literal["not_found", "link_dataset", "no_variables", "job_in_progress"] = Field(description="Why the dataset wasn't rebuilt.")
  detail: str


class RegenerateFailure(SQLModel):
  dataset_id: int
  job_id: int
  error: str


class RegenerateRunRead(SQLModel):
  """A run that rebuilds many datasets. Its status and counts come from its `rebuild` jobs."""

  id: int = Field(schema_extra={"examples": [7]})
  status: RegenerateRunStatus = Field(
    description="`running` while any of its jobs is queued or running. Then `stopped` if any of them was cancelled, otherwise `finished`."
  )
  all: bool = Field(description="Whether the run rebuilds every dataset.")
  dataset_ids: list[int] | None = Field(description="The datasets asked for, or `null` with `all`.")
  total: int = Field(description="Number of datasets in the run, without the skipped ones.")
  done: int = Field(description="Datasets rebuilt successfully.")
  failed: int = Field(description="Datasets whose rebuild failed.")
  cancelled: int = Field(description="Datasets whose rebuild was cancelled.")
  remaining: int = Field(description="Datasets whose rebuild is queued or running.")
  failures: list[RegenerateFailure]
  skipped: list[SkippedDataset] = Field(description="The datasets that weren't rebuilt, with why.")
  created_at: datetime
  finished_at: datetime | None = Field(
    description="When the run's last job ended, or `null` while it's running. When every dataset was skipped, the time the run started."
  )


class JobBase(SQLModel):
  type: JobType = Field(sa_type=enum_type(JobType, "job_type"))
  params: dict[str, Any] = Field(default_factory=dict, sa_type=JSONB, sa_column_kwargs={"server_default": sa.text("'{}'::jsonb")})


class JobRead(SQLModel):
  id: int = Field(description="Job ID.", schema_extra={"examples": [5812]})
  dataset_id: int | None = Field(description="The dataset the job works on, or `null` for jobs that aren't about one dataset.")
  type: JobType
  status: JobStatus
  progress: float | None = Field(ge=0, le=1, description="Fraction done, from 0 to 1, or `null` if unknown.")
  error: str | None = Field(description="Why the job failed, or `null`.")
  log: str = Field(description="The last lines of the job's log.")
  result: dict[str, Any] | None = Field(description="What the job produced. Its shape depends on `type`. `null` until the job ends.")
  created_at: datetime = Field(description="When the job was queued.")
  started_at: datetime | None = Field(description="When the worker started the job.")
  finished_at: datetime | None = Field(description="When the job ended.")
