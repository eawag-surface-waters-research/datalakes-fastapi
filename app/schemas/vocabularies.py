import re
import unicodedata

from sqlmodel import Field, SQLModel

KEY_PATTERN = r"^[a-z][a-z0-9_]*$"


def parameter_key(displayname: str) -> str:
  """A key for a parameter from its display name: `Brunt–Väisälä frequency` -> `brunt_vaisala_frequency`, `14C of DIC` -> `p_14c_of_dic`."""
  unaccented = "".join(c for c in unicodedata.normalize("NFKD", displayname) if not unicodedata.combining(c))
  key = re.sub(r"[^a-z0-9]+", "_", unaccented.lower()).strip("_")
  return key if re.match(r"[a-z]", key) else f"p_{key}"


class ParameterBase(SQLModel):
  key: str = Field(unique=True, schema_extra={"pattern": KEY_PATTERN, "examples": ["water_temperature"]})
  displayname: str = Field(unique=True)
  cf_name: str | None = None
  description: str | None = None
  unit: str | None = None
  characteristic: str | None = None
  displayname_de: str | None = None
  displayname_fr: str | None = None
  displayname_it: str | None = None


class OrganisationBase(SQLModel):
  name: str = Field(unique=True)
  link: str | None = None


class PersonBase(SQLModel):
  name: str
  organisation_id: int | None = Field(default=None, foreign_key="organisations.id", index=True)
  email: str | None = None


class LicenseBase(SQLModel):
  name: str = Field(unique=True)
  description: str | None = None
  link: str | None = None


class SiteTypeBase(SQLModel):
  name: str
  description: str | None = None


class OrganisationRead(OrganisationBase):
  id: int


class PersonRead(PersonBase):
  id: int


class LicenseRead(LicenseBase):
  id: int


class ParameterRead(ParameterBase):
  id: int
