from typing import Any

import sqlalchemy as sa
from pydantic import ConfigDict, field_validator
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.errors import invalid
from app.schemas.datasets import DatasetSummary
from app.schemas.sites import SiteRead, validate_geometry

LINK_DESCRIPTION = "Website of the project or platform."
IMAGE_URL_DESCRIPTION = "Link to an image of the collection. The file has to be publicly readable."
SITE_ID_DESCRIPTION = "The site the collection is at, if it's at one."
GEOMETRY_DESCRIPTION = "Where the collection is, e.g. the position of a platform."
PROPERTIES_DESCRIPTION = "Extra facts, e.g. the instruments on a platform."


class CollectionBase(SQLModel):
  name: str = Field(min_length=1, schema_extra={"examples": ["LéXPLORE"]})
  description: str | None = None
  link: str | None = Field(default=None, description=LINK_DESCRIPTION, schema_extra={"examples": ["https://wp.unil.ch/lexplore/"]})
  image_url: str | None = Field(
    default=None,
    description=IMAGE_URL_DESCRIPTION,
    schema_extra={"examples": ["https://datalakes-eawag.s3.eu-central-1.amazonaws.com/collections/lexplore.jpg"]},
  )
  site_id: int | None = Field(default=None, foreign_key="sites.id", index=True, description=SITE_ID_DESCRIPTION, schema_extra={"examples": [1]})
  geometry: dict[str, Any] | None = Field(default=None, sa_type=JSONB, description=GEOMETRY_DESCRIPTION)
  properties: dict[str, Any] = Field(
    default_factory=dict, sa_type=JSONB, sa_column_kwargs={"server_default": sa.text("'{}'::jsonb")}, description=PROPERTIES_DESCRIPTION
  )


class CollectionCreate(CollectionBase):
  """
  A new collection.
  """

  @field_validator("geometry")
  @classmethod
  def check_geometry(cls, value: Any) -> Any:
    return validate_geometry(value)


class CollectionUpdate(SQLModel):
  """
  Changes to a collection. Only the fields sent are changed.
  """

  model_config = ConfigDict(extra="forbid")  # type: ignore[assignment]

  name: str | None = Field(default=None, min_length=1)
  description: str | None = None
  link: str | None = Field(default=None, description=LINK_DESCRIPTION)
  image_url: str | None = Field(default=None, description=IMAGE_URL_DESCRIPTION)
  site_id: int | None = Field(default=None, description=SITE_ID_DESCRIPTION)
  geometry: dict[str, Any] | None = Field(default=None, description=GEOMETRY_DESCRIPTION)
  properties: dict[str, Any] | None = Field(default=None, description=PROPERTIES_DESCRIPTION)

  @field_validator("name", "properties")
  @classmethod
  def not_null(cls, value: Any) -> Any:
    # only runs for fields that were sent, so a missing `name` is fine but `"name": null` isn't
    if value is None:
      raise invalid("Can't be null")
    return value

  @field_validator("geometry")
  @classmethod
  def check_geometry(cls, value: Any) -> Any:
    return validate_geometry(value)


class CollectionRead(CollectionBase):
  """
  A group of datasets, as listed.
  """

  id: int = Field(schema_extra={"examples": [2]})
  dataset_count: int = Field(ge=0, description="Number of published datasets in the collection.", schema_extra={"examples": [2]})
  # Only in the response with `?expand=true`
  site: SiteRead | None = Field(default=None, description="The site of `site_id`, or `null` if it isn't at one. Only with `expand=true`.")


class CollectionDetail(CollectionRead):
  """
  A collection with its published datasets.
  """

  datasets: list[DatasetSummary]
