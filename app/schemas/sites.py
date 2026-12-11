from typing import Any

import sqlalchemy as sa
from pydantic import ConfigDict, field_validator
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.errors import invalid
from app.geometry import check_geometry

TYPE_DESCRIPTION = "What kind of site it is, from the `site_types` vocabulary."
GEOMETRY_DESCRIPTION = "Where the site is, e.g. a point or the outline of a lake."
PROPERTIES_DESCRIPTION = "Facts that depend on the type of site, e.g. a lake's elevation and maximum depth."
GEOMETRY_EXAMPLE = {"type": "Point", "coordinates": [6.5, 46.45]}
PROPERTIES_EXAMPLE = {"elevation_m": 372, "max_depth_m": 309, "morphology": True}


class SiteBase(SQLModel):
  name: str = Field(min_length=1, schema_extra={"examples": ["Lake Geneva"]})
  type: str = Field(foreign_key="site_types.name", index=True, description=TYPE_DESCRIPTION, schema_extra={"examples": ["lake"]})
  geometry: dict[str, Any] | None = Field(
    default=None, sa_type=JSONB, description=GEOMETRY_DESCRIPTION, schema_extra={"examples": [GEOMETRY_EXAMPLE]}
  )
  properties: dict[str, Any] = Field(
    default_factory=dict,
    sa_type=JSONB,
    sa_column_kwargs={"server_default": sa.text("'{}'::jsonb")},
    description=PROPERTIES_DESCRIPTION,
    schema_extra={"examples": [PROPERTIES_EXAMPLE]},
  )


def validate_geometry(value: Any) -> Any:
  if value is not None:
    try:
      check_geometry(value)
    except ValueError as error:
      raise invalid(f"Not a GeoJSON geometry: {error}") from None
  return value


class SiteCreate(SiteBase):
  """
  A new site. Unknown fields are ignored, and so is `id`: it's always assigned automatically.
  """

  @field_validator("geometry")
  @classmethod
  def check_geometry(cls, value: Any) -> Any:
    return validate_geometry(value)


class SiteUpdate(SQLModel):
  """
  Changes to a site. Only the fields sent are changed. Anything else is rejected.
  """

  model_config = ConfigDict(extra="forbid")  # type: ignore[assignment]

  name: str | None = Field(default=None, min_length=1)
  type: str | None = Field(default=None, description=TYPE_DESCRIPTION)
  geometry: dict[str, Any] | None = Field(default=None, description=GEOMETRY_DESCRIPTION)
  properties: dict[str, Any] | None = Field(default=None, description=PROPERTIES_DESCRIPTION)

  @field_validator("name", "type", "properties")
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


class SiteRead(SiteBase):
  """
  A place where data is measured.
  """

  id: int = Field(schema_extra={"examples": [1]})
