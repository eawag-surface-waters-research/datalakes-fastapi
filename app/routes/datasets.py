from typing import Annotated

from fastapi import APIRouter, Body, Query
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, delete, select

from app.auth import EDITOR_RESPONSES, NOT_SIGNED_IN, OWNER_RESPONSES, REQUIRE_EDITOR, REQUIRE_OWNER, USER_RESPONSES, OptionalUserDep, UserDep
from app.database import SessionDep
from app.enums import DatasetKind, DatasetSort, DatasetStatus, FeatureType, JobType, Role
from app.errors import ApiError, ErrorResponse, not_found
from app.models import CollectionDataset, Dataset, License, Organisation, Person, RepositoryFile, Site, Variable
from app.openapi import PUBLIC_TAG
from app.params import Bbox, End, Expand, Start, parse_bbox, parse_time_range
from app.references import Reference, check_references, expand_references
from app.routes.attachments import ensure_no_active_repository_job
from app.routes.sync import CONFLICT_RESPONSE, ensure_no_active_job
from app.schemas import (
  DatasetCreate,
  DatasetCreatorUpdate,
  DatasetRead,
  DatasetStatusUpdate,
  DatasetUpdate,
  LicenseRead,
  OrganisationRead,
  PersonRead,
  SiteRead,
)
from app.worker.queue import enqueue

router = APIRouter(prefix="/datasets", tags=["Datasets"])

REFERENCES: dict[str, Reference] = {
  "site_id": Reference("Site", Site, SiteRead),
  "person_id": Reference("Person", Person, PersonRead),
  "organisation_id": Reference("Organisation", Organisation, OrganisationRead),
  "license_id": Reference("License", License, LicenseRead),
}


@router.get(
  "",
  response_model=list[DatasetRead],
  response_model_exclude_unset=True,  # leaves out the referenced objects unless they're expanded
  summary="List datasets",
  tags=[PUBLIC_TAG],
  responses={
    400: {"model": ErrorResponse, "description": "The request makes no sense, e.g. `start` is after `end`."},
    401: {**NOT_SIGNED_IN, "description": "Drafts were requested without signing in, or the token is invalid or has expired."},
  },
)
async def list_datasets(
  session: SessionDep,
  user: OptionalUserDep,
  q: Annotated[
    str | None, Query(min_length=1, description="Text to search for in the title and description, case-insensitive.", examples=["thermistor"])
  ] = None,
  site_id: Annotated[int | None, Query(description="Only datasets at this site.", examples=[1])] = None,
  parameter: Annotated[
    int | None, Query(description="Only datasets with a variable measuring this parameter (an ID from the `parameters` vocabulary).", examples=[5])
  ] = None,
  collection: Annotated[int | None, Query(description="Only datasets in this collection (a collection ID).", examples=[2])] = None,
  feature_type: Annotated[FeatureType | None, Query(description="Only datasets of this feature type.")] = None,
  start: Start = None,
  end: End = None,
  bbox: Bbox = None,
  status: Annotated[DatasetStatus, Query(description="List published datasets (default) or drafts.")] = DatasetStatus.published,
  sort: Annotated[DatasetSort, Query(description="How to order the datasets.")] = DatasetSort.title,
  expand: Expand = True,
):
  """
  Lists the published datasets, or the drafts with `status=draft`. All filters combine with AND.

  - **Drafts** are left out unless `status=draft` is requested.
  - **Link datasets** are listed like other datasets. They have no variables and no extents, so the `parameter` and `start`/`end` filters leave them out.
  - `start` and `end` keep the datasets whose time range overlaps the given one. Datasets without data are left out.
  - `bbox` keeps the datasets whose `latitude` and `longitude` are inside the box. Datasets without a location are left out.

  `sort` is one of:
  - `title`: alphabetically. Datasets without a title come last.
  - `recent`: latest data first (by `time_end`). Datasets without data come last.

  The site, contact person, organisation and license of each dataset are returned in full next to their IDs, unless `expand=false`.

  **Access:** public. Listing drafts (`status=draft`): owner, or user for the drafts they created.
  """
  start_time, end_time = parse_time_range(start, end)
  query = select(Dataset).where(Dataset.status == status)
  if status == DatasetStatus.draft:
    if user is None:
      raise ApiError(401, "not_authenticated", "Sign in to list drafts.", headers={"WWW-Authenticate": "Bearer"})
    if user.role != Role.owner:
      query = query.where(Dataset.created_by == user.id)
  if q:
    query = query.where(col(Dataset.title).icontains(q, autoescape=True) | col(Dataset.description).icontains(q, autoescape=True))
  if site_id is not None:
    query = query.where(Dataset.site_id == site_id)
  if feature_type:
    query = query.where(Dataset.feature_type == feature_type)
  if parameter is not None:
    query = query.where(col(Dataset.id).in_(select(Variable.dataset_id).where(Variable.parameter_id == parameter)))
  if collection is not None:
    query = query.where(col(Dataset.id).in_(select(CollectionDataset.dataset_id).where(CollectionDataset.collection_id == collection)))
  if start_time:
    query = query.where(col(Dataset.time_end) >= start_time)
  if end_time:
    query = query.where(col(Dataset.time_start) <= end_time)
  if bbox:
    min_lon, min_lat, max_lon, max_lat = parse_bbox(bbox)
    query = query.where(col(Dataset.longitude).between(min_lon, max_lon), col(Dataset.latitude).between(min_lat, max_lat))

  if sort == DatasetSort.recent:
    query = query.order_by(col(Dataset.time_end).desc().nulls_last())

  query = query.order_by(func.lower(Dataset.title).nulls_last(), col(Dataset.id))  # to make the sort stable

  datasets = [DatasetRead.model_validate(dataset) for dataset in (await session.exec(query)).all()]
  if expand:
    await expand_references(session, datasets, REFERENCES)
  return datasets


@router.post(
  "",
  response_model=DatasetRead,
  response_model_exclude_unset=True,  # leaves out the referenced objects, which are never expanded here
  status_code=201,
  summary="Create a dataset",
  responses={
    **USER_RESPONSES,
    409: {
      "model": ErrorResponse,
      "description": "A dataset with the given `id` already exists.",
      "content": {"application/json": {"example": {"detail": "Dataset 512 already exists", "code": "already_exists"}}},
    },
    422: {"model": ErrorResponse, "description": "The dataset is invalid, e.g. a link dataset without `external_url`, or a site that doesn't exist."},
  },
)
async def create_dataset(data: DatasetCreate, session: SessionDep, user: UserDep):
  """
  Creates a dataset. New datasets are always drafts, so they can be set up before they're listed. An owner publishes them with
  `PUT /datasets/{dataset_id}/status`.

  - A **data dataset** (`kind: data`, the default) gets its variables and source afterwards, through their own endpoints.
  - A **link dataset** (`kind: link`) only describes data shown elsewhere. It needs `external_url`, and can't have variables or a source.

  `id` is optional: without it, the next free ID is assigned. With it, the dataset gets that ID, or 409 if a dataset already has it.
  Automatically assigned IDs always come after the highest ID ever given, so they never collide with a given one and never reuse a deleted
  dataset's ID. `kind` can't be changed later.

  The response has the IDs of the site, contact person, organisation and license only. `GET /datasets/{dataset_id}` returns them in full.

  **Access:** user. Whoever creates the dataset becomes its creator (`created_by`) and can then modify it.
  """
  if data.id is not None and await dataset_exists(session, data.id):
    raise already_exists(data.id)
  await check_references(session, data, REFERENCES)
  dataset = Dataset.model_validate(data, update={"created_by": user.id})
  if data.id is not None:
    await advance_id_sequence(session, data.id)

  try:
    session.add(dataset)
    await session.commit()
  except IntegrityError:
    # another request created a dataset with the same ID between the check and the insert
    await session.rollback()
    if data.id is not None and await dataset_exists(session, data.id):
      raise already_exists(data.id) from None
    raise

  await session.refresh(dataset)
  return dataset


async def dataset_exists(session: SessionDep, dataset_id: int) -> bool:
  return await session.get(Dataset, dataset_id) is not None


def already_exists(dataset_id: int) -> ApiError:
  return ApiError(409, "already_exists", f"Dataset {dataset_id} already exists")


async def advance_id_sequence(session: SessionDep, dataset_id: int) -> None:
  """
  Moves the ID sequence to at least `dataset_id`, so automatically assigned IDs don't collide with it.
  """
  await session.exec(
    text(  # type: ignore[call-overload]
      "SELECT setval(seq, GREATEST(:id, pg_sequence_last_value(seq))) FROM (SELECT pg_get_serial_sequence('datasets', 'id')::regclass AS seq) s"
    ),
    params={"id": dataset_id},
  )


@router.get(
  "/{dataset_id}",
  response_model=DatasetRead,
  response_model_exclude_unset=True,  # leaves out the referenced objects unless they're expanded
  summary="Get a dataset",
  tags=[PUBLIC_TAG],
  responses={404: {"model": ErrorResponse, "description": "The resource doesn't exist."}},
)
async def get_dataset(dataset_id: int, session: SessionDep, expand: Expand = True):
  """
  Returns a dataset's metadata.

  - **Drafts** are returned too: they're only left out of lists.
  - **Link datasets** have no variables and no source. Their data is at `external_url`.

  The site, contact person, organisation and license are returned in full next to their IDs, unless `expand=false`.
  """
  dataset = await session.get(Dataset, dataset_id)
  if dataset is None:
    raise not_found("Dataset", dataset_id)
  read = DatasetRead.model_validate(dataset)
  if expand:
    await expand_references(session, [read], REFERENCES)
  return read


@router.patch(
  "/{dataset_id}",
  response_model=DatasetRead,
  response_model_exclude_unset=True,  # leaves out the referenced objects, which are never expanded here
  summary="Update a dataset",
  dependencies=REQUIRE_EDITOR,
  responses={
    **EDITOR_RESPONSES,
    404: {"model": ErrorResponse, "description": "The dataset doesn't exist."},
    409: {
      "model": ErrorResponse,
      "description": "The change conflicts with the dataset's data: it changes the `feature_type` of a dataset that has been built, "
      "or while a fetch, sync or rebuild of it is queued or running.",
      "content": {
        "application/json": {
          "example": {
            "detail": "Dataset 505 has been built as a timeSeries, so its feature_type can't be changed. "
            "Delete it and create it again with the new feature_type",
            "code": "feature_type_fixed",
          }
        }
      },
    },
    422: {
      "model": ErrorResponse,
      "description": "The change is invalid, e.g. it changes `kind`, removes a link dataset's `external_url`, or points to a site that doesn't exist.",
    },
  },
)
async def update_dataset(
  dataset_id: int,
  data: Annotated[
    DatasetUpdate,
    Body(
      openapi_examples={
        "description": {
          "summary": "Change the description",
          "value": {"description": "Monthly CTD casts at the deepest point of Lake Geneva (SHL2), from the surface to 309 m, since 1957."},
        },
      }
    ),
  ],
  session: SessionDep,
):
  """
  Only the fields sent are changed, and the others stay as they are. `null` clears a field. Every change increases `version`;
  a request that changes nothing leaves it as it is.

  - `kind` can't be changed.
  - `feature_type` can't be changed once the dataset has been built.
  - The status and the creator have their own endpoints, for owners only: `PUT /datasets/{dataset_id}/status` and
    `PUT /datasets/{dataset_id}/creator`.

  The response has the IDs of the site, contact person, organisation and license only.

  **Access:** user (own datasets) or owner.
  """
  # Locked, so two concurrent updates can't both increase `version` from the same value
  dataset = await session.get(Dataset, dataset_id, with_for_update=True)
  if dataset is None:
    raise not_found("Dataset", dataset_id)
  changes = data.model_dump(exclude_unset=True)
  if "external_url" in changes:
    if dataset.kind == DatasetKind.link and not changes["external_url"]:
      raise ApiError(422, "validation_error", "external_url: A link dataset needs an external_url")
    if dataset.kind == DatasetKind.data and changes["external_url"]:
      raise ApiError(422, "validation_error", "external_url: Only a link dataset can have an external_url")

  await check_references(session, data, REFERENCES)
  if "feature_type" in changes and changes["feature_type"] != dataset.feature_type:
    if dataset.built_at is not None:
      raise ApiError(
        409,
        "feature_type_fixed",
        f"Dataset {dataset_id} has been built as a {dataset.feature_type}, so its feature_type can't be changed. "
        "Delete it and create it again with the new feature_type",
      )
    await ensure_no_active_job(session, dataset_id)  # a first build reads the feature type

  changed = {field: value for field, value in changes.items() if getattr(dataset, field) != value}
  if changed:
    dataset.sqlmodel_update(changed)
    dataset.version += 1
    session.add(dataset)
    if "repository_url" in changed:
      # delete the attachment files since the repository has changed
      await session.exec(delete(RepositoryFile).where(col(RepositoryFile.dataset_id) == dataset_id))
    await session.commit()
    await session.refresh(dataset)

  return dataset


NOT_FOUND = {404: {"model": ErrorResponse, "description": "The dataset doesn't exist."}}


@router.put(
  "/{dataset_id}/status",
  response_model=DatasetRead,
  response_model_exclude_unset=True,  # leaves out the referenced objects, which are never expanded here
  summary="Publish or unpublish a dataset",
  dependencies=REQUIRE_OWNER,
  responses={**OWNER_RESPONSES, **NOT_FOUND},
)
async def set_dataset_status(
  dataset_id: int,
  data: Annotated[
    DatasetStatusUpdate,
    Body(
      openapi_examples={
        "publish": {"summary": "Publish a draft", "value": {"status": "published"}},
        "unpublish": {"summary": "Hide a dataset from lists again", "value": {"status": "draft"}},
      }
    ),
  ],
  session: SessionDep,
):
  """
  Sets the dataset's status to `published` or `draft`.
  Setting the status it already has changes nothing. Otherwise `version` increases.

  **Access:** owner.
  """
  return await set_dataset_field(session, dataset_id, "status", data.status)


@router.put(
  "/{dataset_id}/creator",
  response_model=DatasetRead,
  response_model_exclude_unset=True,  # leaves out the referenced objects, which are never expanded here
  summary="Change a dataset's creator",
  dependencies=REQUIRE_OWNER,
  responses={**OWNER_RESPONSES, **NOT_FOUND},
)
async def set_dataset_creator(
  dataset_id: int,
  data: Annotated[
    DatasetCreatorUpdate, Body(openapi_examples={"creator": {"summary": "Hand the dataset to another user", "value": {"created_by": "4182730"}}})
  ],
  session: SessionDep,
):
  """
  Hands the dataset to another user.
  `null` leaves the dataset to owners only.
  Increases `version`, unless the creator stays the same.

  **Access:** owner.
  """
  return await set_dataset_field(session, dataset_id, "created_by", data.created_by)


async def set_dataset_field(session: SessionDep, dataset_id: int, field: str, value: object) -> Dataset:
  """Sets one field of the dataset, and increases its `version` if the field changes."""
  # Locked, so two concurrent changes can't both increase `version` from the same value
  dataset = await session.get(Dataset, dataset_id, with_for_update=True)
  if dataset is None:
    raise not_found("Dataset", dataset_id)

  if getattr(dataset, field) != value:
    setattr(dataset, field, value)
    dataset.version += 1
    session.add(dataset)
    await session.commit()
    await session.refresh(dataset)

  return dataset


@router.delete(
  "/{dataset_id}",
  status_code=204,
  summary="Delete a dataset",
  dependencies=REQUIRE_EDITOR,
  responses={
    **EDITOR_RESPONSES,
    204: {"description": "The dataset was deleted."},
    404: {"model": ErrorResponse, "description": "The dataset doesn't exist."},
    409: {
      **CONFLICT_RESPONSE[409],
      "description": "A fetch, sync, rebuild, repository listing or attachment pull of the dataset is queued or running. "
      "Cancel it or try again when it has ended.",
    },
  },
)
async def delete_dataset(dataset_id: int, session: SessionDep):
  """
  Deletes the dataset and everything that belongs to it: variables, issues, source, file index, repository listing, attachments, jobs
  and collection memberships.
  Its local files are deleted in the background by a `dataset_cleanup` job

  A dataset can't be deleted while a fetch, sync, rebuild, repository listing or attachment pull of it is queued or running (409):
  cancel the job first.

  **Access:** user (own datasets) or owner.
  """
  # Locked, so a job can't be queued between the check and the delete
  dataset = await session.get(Dataset, dataset_id, with_for_update=True)
  if dataset is None:
    raise not_found("Dataset", dataset_id)

  await ensure_no_active_job(session, dataset_id)
  # a listing or pull could write the dataset's clone or attachments again after the cleanup job deleted them
  await ensure_no_active_repository_job(session, dataset_id)

  await session.delete(dataset)
  await enqueue(session, JobType.dataset_cleanup, params={"dataset_id": dataset_id})  # queue job in the same transaction as the delete
