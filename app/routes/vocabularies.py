from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Body, Path, Query
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import ColumnElement, func, or_, update
from sqlmodel import SQLModel, col, select

from app.auth import OWNER_RESPONSES, REQUIRE_OWNER, REQUIRE_USER, USER_RESPONSES
from app.database import SessionDep
from app.enums import FeatureType, VariableRole, VocabularyName
from app.errors import ApiError, ErrorResponse, format_validation_errors, not_found
from app.models import Dataset, License, Organisation, Parameter, Person, SiteType, Variable
from app.openapi import PUBLIC_TAG
from app.params import Expand
from app.references import Reference, check_references, expand_references
from app.schemas import (
  LicenseBase,
  LicenseRead,
  LicenseUpdate,
  NamedEntry,
  OrganisationBase,
  OrganisationRead,
  OrganisationUpdate,
  ParameterBase,
  ParameterRead,
  ParameterUpdate,
  PersonBase,
  PersonEntry,
  PersonUpdate,
  SiteTypeUpdate,
  VocabularyRead,
)

router = APIRouter(prefix="/vocabularies", tags=["Vocabularies"])


@dataclass(frozen=True)
class Vocabulary:
  description: str
  entry_model: type[SQLModel]  # how an entry is returned
  model: type[SQLModel] | None = None  # the table, `None` for a fixed vocabulary
  create_model: type[SQLModel] | None = None  # the body of a new entry
  update_model: type[SQLModel] | None = None  # the body of a change to an entry
  datasets: Callable[[Any], ColumnElement[bool]] | None = None  # the datasets whose metadata includes the entry with this key
  name_field: str = "name"  # sorted and searched by
  unique_fields: tuple[str, ...] = ("name",)  # a new entry can't have the same value as an existing one in any of them
  references: dict[str, Reference] | None = None
  fixed_entries: tuple[NamedEntry, ...] = ()  # the entries of a fixed vocabulary

  @property
  def fixed(self) -> bool:
    return self.model is None


VOCABULARIES: dict[VocabularyName, Vocabulary] = {
  VocabularyName.parameters: Vocabulary(
    "Physical or chemical quantities that variables measure, e.g. water temperature.",
    ParameterRead,
    Parameter,
    ParameterBase,
    ParameterUpdate,
    datasets=lambda id: col(Dataset.id).in_(select(Variable.dataset_id).where(Variable.parameter_id == id)),
    name_field="displayname",
    unique_fields=("key", "displayname"),
  ),
  VocabularyName.organisations: Vocabulary(
    "Organisations that datasets belong to.",
    OrganisationRead,
    Organisation,
    OrganisationBase,
    OrganisationUpdate,
    datasets=lambda id: col(Dataset.organisation_id) == id,
  ),
  VocabularyName.persons: Vocabulary(
    "Contact persons of datasets. Emails are left out.",
    PersonEntry,
    Person,
    PersonBase,
    PersonUpdate,
    datasets=lambda id: col(Dataset.person_id) == id,
    references={"organisation_id": Reference("Organisation", Organisation, OrganisationRead)},
  ),
  VocabularyName.licenses: Vocabulary(
    "Licenses that datasets are published under.",
    LicenseRead,
    License,
    LicenseBase,
    LicenseUpdate,
    datasets=lambda id: col(Dataset.license_id) == id,
  ),
  VocabularyName.site_types: Vocabulary("Kinds of sites, e.g. lake or river.", NamedEntry, SiteType, NamedEntry, SiteTypeUpdate),
  VocabularyName.feature_types: Vocabulary(
    "Shapes of a dataset's data.",
    NamedEntry,
    fixed_entries=(
      NamedEntry(name=FeatureType.time_series, description="Values over time at one place, e.g. a weather station."),
      NamedEntry(
        name=FeatureType.time_series_profile, description="Values over time and a second axis at one place, usually depth, e.g. a thermistor chain."
      ),
      NamedEntry(name=FeatureType.profile, description="Separate casts, each at one time, over depth, e.g. CTD casts."),
    ),
  ),
  VocabularyName.variable_roles: Vocabulary(
    "Roles of a dataset's variables.",
    NamedEntry,
    fixed_entries=(
      NamedEntry(name=VariableRole.time, description="The time coordinate."),
      NamedEntry(name=VariableRole.coordinate, description="Another coordinate the data runs along, e.g. depth or wavelength."),
      NamedEntry(name=VariableRole.data, description="Measured or computed values."),
      NamedEntry(name=VariableRole.flag, description="Quality flags for a data variable, named in `flag_for`."),
    ),
  ),
}

VocabularyEntry = ParameterRead | OrganisationRead | PersonEntry | LicenseRead | NamedEntry
VocabularyNamePath = Annotated[
  str, Path(description="Name of the vocabulary.", examples=["parameters"], json_schema_extra={"enum": list(VocabularyName)})
]
EntryIdPath = Annotated[str, Path(description="ID of the entry, or its name for `site_types`.", examples=["5"])]
NOT_FOUND_RESPONSE = {404: {"model": ErrorResponse, "description": "The vocabulary doesn't exist."}}
ALREADY_EXISTS_RESPONSE = {
  409: {
    "model": ErrorResponse,
    "description": "The vocabulary already has an entry with this name.",
    "content": {
      "application/json": {"example": {"detail": "The site_types vocabulary already has an entry named 'reservoir'", "code": "already_exists"}}
    },
  }
}


@router.get("", response_model=list[VocabularyRead], summary="List the vocabularies", tags=[PUBLIC_TAG])
async def list_vocabularies(session: SessionDep):
  """
  Lists the vocabularies, with the number of entries in each. The entries themselves are listed by `GET /vocabularies/{vocabulary_name}`.

  **Access:** public.
  """
  vocabularies = []
  for name, vocabulary in VOCABULARIES.items():
    if vocabulary.model is None:
      count = len(vocabulary.fixed_entries)
    else:
      count = (await session.exec(select(func.count()).select_from(vocabulary.model))).one()
    vocabularies.append(VocabularyRead(name=name, description=vocabulary.description, fixed=vocabulary.fixed, entry_count=count))
  return vocabularies


@router.get(
  "/{vocabulary_name}",
  response_model=None,  # the shape of the entries depends on the vocabulary, so they are serialized here
  summary="List one vocabulary",
  tags=[PUBLIC_TAG],
  responses={200: {"model": list[VocabularyEntry], "description": "The entries. Their shape depends on the vocabulary."}, **NOT_FOUND_RESPONSE},
)
async def list_vocabulary_entries(
  vocabulary_name: VocabularyNamePath,
  session: SessionDep,
  q: Annotated[str | None, Query(min_length=1, description="Text to search for in the name, case-insensitive.", examples=["temperature"])] = None,
  expand: Expand = True,
) -> JSONResponse:
  """
  Lists the entries of one vocabulary, sorted by name. Persons have their `organisation` in full, unless `expand=false`.

  **Access:** public.
  """
  vocabulary = get_vocabulary(vocabulary_name)
  if vocabulary.model is None:
    entries = [entry for entry in vocabulary.fixed_entries if not q or q.lower() in entry.name.lower()]
    entries.sort(key=lambda entry: entry.name.lower())
  else:
    name = getattr(vocabulary.model, vocabulary.name_field)
    query = select(vocabulary.model)
    if q:
      query = query.where(col(name).icontains(q, autoescape=True))
    query = query.order_by(func.lower(name), col(vocabulary.model.id) if hasattr(vocabulary.model, "id") else name)  # stable sort

    entries = [vocabulary.entry_model.model_validate(row) for row in (await session.exec(query)).all()]
    if expand and vocabulary.references:
      await expand_references(session, entries, vocabulary.references)

  return JSONResponse([entry.model_dump(mode="json", exclude_unset=True) for entry in entries])  # leaves out the organisation unless it's expanded


@router.post(
  "/{vocabulary_name}",
  response_model=None,  # the shape of the entry depends on the vocabulary, so it is serialized here
  status_code=201,
  summary="Add an entry to a vocabulary",
  dependencies=REQUIRE_USER,
  responses={
    **USER_RESPONSES,
    201: {"model": VocabularyEntry, "description": "The entry was added."},
    **NOT_FOUND_RESPONSE,
    **ALREADY_EXISTS_RESPONSE,
    422: {
      "model": ErrorResponse,
      "description": "The entry is invalid, or the vocabulary is fixed.",
      "content": {"application/json": {"example": {"detail": "The feature_types vocabulary is fixed", "code": "vocabulary_fixed"}}},
    },
  },
)
async def create_vocabulary_entry(
  vocabulary_name: VocabularyNamePath,
  data: Annotated[
    dict[str, Any],
    Body(
      description="A new entry. Its shape depends on the vocabulary: a parameter, organisation, person, license or named entry.",
      openapi_examples={
        "site_type": {"summary": "A site type", "value": {"name": "reservoir", "description": "An artificial lake behind a dam."}},
        "person": {"summary": "A person", "value": {"name": "Jane Doe", "organisation_id": 1, "email": "jane.doe@example.com"}},
      },
    ),
  ],
  session: SessionDep,
) -> JSONResponse:
  """
  Adds an entry to a vocabulary. The body depends on the vocabulary, e.g. a parameter or a person.

  `feature_types` and `variable_roles` are fixed, because the API depends on their values.

  **Access:** user, because a new dataset may need a new parameter or person.
  """
  vocabulary = get_vocabulary(vocabulary_name)
  if vocabulary.model is None or vocabulary.create_model is None:
    raise ApiError(422, "vocabulary_fixed", f"The {vocabulary_name} vocabulary is fixed")
  entry = parse_body(vocabulary.create_model, data)
  if vocabulary.references:
    await check_references(session, entry, vocabulary.references)
  await check_unique(session, vocabulary_name, vocabulary.model, {field: getattr(entry, field) for field in vocabulary.unique_fields})

  row = vocabulary.model.model_validate(entry)
  session.add(row)
  await session.commit()
  await session.refresh(row)
  return JSONResponse(vocabulary.entry_model.model_validate(row).model_dump(mode="json", exclude_unset=True), status_code=201)


@router.patch(
  "/{vocabulary_name}/{entry_id}",
  response_model=None,  # the shape of the entry depends on the vocabulary, so it is serialized here
  summary="Update a vocabulary entry",
  dependencies=REQUIRE_OWNER,
  responses={
    **OWNER_RESPONSES,
    200: {"model": VocabularyEntry, "description": "The updated entry."},
    404: {"model": ErrorResponse, "description": "The vocabulary or the entry doesn't exist."},
    **ALREADY_EXISTS_RESPONSE,
    422: {
      "model": ErrorResponse,
      "description": "The change is invalid, or the vocabulary is fixed.",
      "content": {"application/json": {"example": {"detail": "The feature_types vocabulary is fixed", "code": "vocabulary_fixed"}}},
    },
  },
)
async def update_vocabulary_entry(
  vocabulary_name: VocabularyNamePath,
  entry_id: EntryIdPath,
  data: Annotated[
    dict[str, Any],
    Body(
      description="The fields to change. They depend on the vocabulary.",
      openapi_examples={
        "parameter": {"summary": "Change a parameter's unit", "value": {"unit": "K"}},
        "site_type": {"summary": "Change a site type's description", "value": {"description": "A natural or artificial lake."}},
      },
    ),
  ],
  session: SessionDep,
) -> JSONResponse:
  """
  Only the fields sent are changed. Fields the entry doesn't have are rejected. A site type's `name` can't be changed, because sites
  refer to it. Increases the `version` of the datasets whose metadata includes the entry: through their contact person, organisation,
  license, or a variable's parameter.

  The response has the ID of a person's organisation only.

  **Access:** owner.
  """
  vocabulary = get_vocabulary(vocabulary_name)
  if vocabulary.model is None or vocabulary.update_model is None:
    raise ApiError(422, "vocabulary_fixed", f"The {vocabulary_name} vocabulary is fixed")
  model = vocabulary.model

  key: int | str = entry_id
  if hasattr(model, "id"):
    if not entry_id.isdigit():
      raise ApiError(404, "not_found", f"The {vocabulary_name} vocabulary has no entry {entry_id}")
    key = int(entry_id)
  row = await session.get(model, key)
  if row is None:
    raise ApiError(404, "not_found", f"The {vocabulary_name} vocabulary has no entry {entry_id}")

  changes = parse_body(vocabulary.update_model, data)
  if vocabulary.references:
    await check_references(session, changes, vocabulary.references)

  changed = {field: value for field, value in changes.model_dump(exclude_unset=True).items() if getattr(row, field) != value}
  unique = {field: value for field, value in changed.items() if field in vocabulary.unique_fields}
  if unique:
    await check_unique(session, vocabulary_name, model, unique)

  if changed:
    row.sqlmodel_update(changed)
    session.add(row)
    if vocabulary.datasets is not None:
      await session.exec(update(Dataset).where(vocabulary.datasets(key)).values(version=Dataset.version + 1))  # type: ignore[call-overload]
    await session.commit()
    await session.refresh(row)

  return JSONResponse(vocabulary.entry_model.model_validate(row).model_dump(mode="json", exclude_unset=True))


def get_vocabulary(name: str) -> Vocabulary:
  if name not in VocabularyName.__members__:
    raise not_found("Vocabulary", name)
  return VOCABULARIES[VocabularyName(name)]


def parse_body(model: type[SQLModel], data: dict[str, Any]) -> SQLModel:
  """The body as the model of its vocabulary, or 422 `validation_error`."""
  try:
    return model.model_validate(data)
  except ValidationError as error:
    raise ApiError(422, "validation_error", format_validation_errors(error.errors())) from None


async def check_unique(session: SessionDep, vocabulary_name: str, model: type[SQLModel], values: dict[str, Any]) -> None:
  """Rejects values that another entry already has, with 409 `already_exists`."""
  existing = (await session.exec(select(model).where(or_(*(getattr(model, field) == value for field, value in values.items()))))).first()
  if existing is not None:
    field = next(field for field, value in values.items() if getattr(existing, field) == value)
    raise already_exists(vocabulary_name, field, values[field])


def already_exists(vocabulary_name: str, field: str, value: Any) -> ApiError:
  """E.g. `The site_types vocabulary already has an entry named 'reservoir'`."""
  what = "named" if field in ("name", "displayname") else f"with {field}"
  return ApiError(409, "already_exists", f"The {vocabulary_name} vocabulary already has an entry {what} '{value}'")
