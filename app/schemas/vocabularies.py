import re
import unicodedata
from typing import Any

from pydantic import ConfigDict, field_validator
from sqlmodel import Field, SQLModel

from app.enums import VocabularyName
from app.errors import invalid

KEY_PATTERN = r"^[a-z][a-z0-9_]*$"


def parameter_key(displayname: str) -> str:
  """A key for a parameter from its display name: `Brunt–Väisälä frequency` -> `brunt_vaisala_frequency`, `14C of DIC` -> `p_14c_of_dic`."""
  unaccented = "".join(c for c in unicodedata.normalize("NFKD", displayname) if not unicodedata.combining(c))
  key = re.sub(r"[^a-z0-9]+", "_", unaccented.lower()).strip("_")
  return key if re.match(r"[a-z]", key) else f"p_{key}"


class ParameterBase(SQLModel):
  key: str = Field(unique=True, schema_extra={"pattern": KEY_PATTERN, "examples": ["water_temperature"]})
  displayname: str = Field(unique=True, min_length=1)
  cf_name: str | None = None
  description: str | None = None
  unit: str | None = None
  characteristic: str | None = None
  displayname_de: str | None = None
  displayname_fr: str | None = None
  displayname_it: str | None = None


class OrganisationBase(SQLModel):
  name: str = Field(unique=True, min_length=1)
  link: str | None = None


class PersonBase(SQLModel):
  name: str = Field(min_length=1)
  organisation_id: int | None = Field(default=None, foreign_key="organisations.id", index=True)
  email: str | None = None


class LicenseBase(SQLModel):
  name: str = Field(unique=True, min_length=1)
  description: str | None = None
  link: str | None = None


class SiteTypeBase(SQLModel):
  name: str = Field(min_length=1)
  description: str | None = None


class OrganisationRead(OrganisationBase):
  id: int


class PersonRead(PersonBase):
  id: int


class LicenseRead(LicenseBase):
  id: int


class ParameterRead(ParameterBase):
  id: int


class PersonEntry(SQLModel):
  """A person of the `persons` vocabulary."""

  id: int
  name: str
  organisation_id: int | None = Field(schema_extra={"examples": [1]})
  email: str | None = None
  organisation: OrganisationRead | None = Field(
    default=None, description="The organisation of `organisation_id`, or `null`. Only with `expand=true`."
  )


class NamedEntry(SQLModel):
  """An entry of the `site_types`, `feature_types` or `variable_roles` vocabularies, identified by its name."""

  name: str = Field(min_length=1, schema_extra={"examples": ["lake"]})
  description: str | None = Field(default=None, schema_extra={"examples": ["A lake or reservoir."]})


class VocabularyRead(SQLModel):
  """A shared list used in metadata."""

  name: VocabularyName
  description: str
  fixed: bool = Field(description="`true` when entries can't be added, because the API depends on their values.")
  entry_count: int = Field(ge=0)


class EntryUpdate(SQLModel):
  """Changes to a vocabulary entry. Only the fields sent are changed. Anything else is rejected."""

  model_config = ConfigDict(extra="forbid")  # type: ignore[assignment]


def not_null(value: Any) -> Any:
  # only runs for fields that were sent, so a missing `name` is fine but `"name": null` isn't
  if value is None:
    raise invalid("Can't be null")
  return value


class ParameterUpdate(EntryUpdate):
  key: str | None = Field(default=None, schema_extra={"pattern": KEY_PATTERN})
  displayname: str | None = Field(default=None, min_length=1)
  cf_name: str | None = None
  description: str | None = None
  unit: str | None = None
  characteristic: str | None = None
  displayname_de: str | None = None
  displayname_fr: str | None = None
  displayname_it: str | None = None

  _not_null = field_validator("key", "displayname")(not_null)


class OrganisationUpdate(EntryUpdate):
  name: str | None = Field(default=None, min_length=1)
  link: str | None = None

  _not_null = field_validator("name")(not_null)


class PersonUpdate(EntryUpdate):
  name: str | None = Field(default=None, min_length=1)
  organisation_id: int | None = None
  email: str | None = None

  _not_null = field_validator("name")(not_null)


class LicenseUpdate(EntryUpdate):
  name: str | None = Field(default=None, min_length=1)
  description: str | None = None
  link: str | None = None

  _not_null = field_validator("name")(not_null)


class SiteTypeUpdate(EntryUpdate):
  """A site type's name can't be changed, because sites refer to it."""

  description: str | None = None
