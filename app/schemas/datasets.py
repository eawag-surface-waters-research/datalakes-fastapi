from datetime import datetime
from typing import Any, Self

from pydantic import ConfigDict, model_validator
from pydantic_core import PydanticCustomError
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.enums import DatasetKind, DatasetStatus, FeatureType
from app.errors import invalid
from app.schemas.sites import SiteRead
from app.schemas.vocabularies import LicenseRead, OrganisationRead, PersonRead
from app.sql import enum_type


class DatasetBase(SQLModel):
  title: str | None = Field(default=None, min_length=1)
  description: str | None = None
  external_url: str | None = None
  feature_type: FeatureType | None = Field(default=None, index=True, sa_type=enum_type(FeatureType, "feature_type"))
  site_id: int | None = Field(default=None, foreign_key="sites.id", index=True)
  person_id: int | None = Field(default=None, foreign_key="persons.id", index=True)
  organisation_id: int | None = Field(default=None, foreign_key="organisations.id", index=True)
  license_id: int | None = Field(default=None, foreign_key="licenses.id", index=True)
  repository_url: str | None = None
  origin: str | None = None
  citation: str | None = None
  datasource_link: str | None = None
  plot_config: dict[str, Any] | None = Field(default=None, sa_type=JSONB)
  latitude: float | None = Field(default=None, ge=-90, le=90)
  longitude: float | None = Field(default=None, ge=-180, le=180)


def own_endpoints(data: Any) -> Any:
  """Rejects the fields that only owners change."""
  if isinstance(data, dict):
    if "status" in data:
      raise invalid("status can't be set here: owners change it with PUT /datasets/{dataset_id}/status")
    if "created_by" in data:
      raise invalid("created_by can't be set here: owners change it with PUT /datasets/{dataset_id}/creator")
  return data


class DatasetCreate(DatasetBase):
  """A new dataset. It's always a draft and whoever creates it is its creator."""

  id: int | None = Field(
    default=None, ge=1, le=2**31 - 1, description="The dataset's ID. Assigned automatically if left out.", schema_extra={"examples": [512]}
  )
  kind: DatasetKind = DatasetKind.data

  @model_validator(mode="before")
  @classmethod
  def owner_fields(cls, data: Any) -> Any:
    return own_endpoints(data)

  @model_validator(mode="after")
  def check_external_url(self) -> Self:
    if self.kind == DatasetKind.link and not self.external_url:
      raise PydanticCustomError("external_url_required", "A link dataset needs an external_url")
    if self.kind == DatasetKind.data and self.external_url:
      raise PydanticCustomError("external_url_not_allowed", "Only a link dataset can have an external_url")
    return self


class DatasetUpdate(SQLModel):
  """
  The fields to change. Fields that aren't sent stay as they are, and `null` clears a field.
  Anything else is rejected, e.g. `kind`, which can't be changed. The status and the creator have their own endpoints.
  """

  model_config = ConfigDict(extra="forbid")  # type: ignore[assignment]

  title: str | None = Field(default=None, min_length=1)
  description: str | None = None
  external_url: str | None = None
  feature_type: FeatureType | None = None
  site_id: int | None = None
  person_id: int | None = None
  organisation_id: int | None = None
  license_id: int | None = None
  repository_url: str | None = None
  origin: str | None = None
  citation: str | None = None
  datasource_link: str | None = None
  plot_config: dict[str, Any] | None = None
  latitude: float | None = Field(default=None, ge=-90, le=90)
  longitude: float | None = Field(default=None, ge=-180, le=180)

  @model_validator(mode="before")
  @classmethod
  def kind_cant_change(cls, data: Any) -> Any:
    if isinstance(data, dict) and "kind" in data:
      raise invalid("kind can't be changed")
    return own_endpoints(data)


class DatasetStatusUpdate(SQLModel):
  status: DatasetStatus = Field()


class DatasetCreatorUpdate(SQLModel):
  created_by: str | None = Field(
    min_length=1,
    description="The user ID of the new creator at the sign-in provider (for GitHub, the numeric user ID), or `null` to leave the dataset "
    "to owners only.",
    schema_extra={"examples": ["4182730"]},
  )


class DatasetRead(DatasetBase):
  id: int
  status: DatasetStatus
  kind: DatasetKind
  time_start: datetime | None
  time_end: datetime | None
  depth_min: float | None
  depth_max: float | None
  downloads: int
  version: int
  snapshot_id: str | None = Field(
    description="The snapshot of the dataset's Icechunk repository that holds its current data, `null` before the first build. "
    "Open this snapshot when reading the repository directly."
  )
  created_at: datetime
  updated_at: datetime
  created_by: str | None
  # The referenced objects. They're only in the response with `?expand=true`, and `null` when the reference is empty.
  site: SiteRead | None = Field(default=None, description="The site of `site_id`. Only with `expand=true`.")
  person: PersonRead | None = Field(default=None, description="The contact person of `person_id`. Only with `expand=true`.")
  organisation: OrganisationRead | None = Field(default=None, description="The organisation of `organisation_id`. Only with `expand=true`.")
  license: LicenseRead | None = Field(default=None, description="The license of `license_id`. Only with `expand=true`.")


class DatasetSummary(SQLModel):
  """
  A short description of a dataset, used inside other resources.
  """

  id: int
  title: str | None
  kind: DatasetKind
  feature_type: FeatureType | None
  time_start: datetime | None
  time_end: datetime | None
