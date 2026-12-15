from collections.abc import Sequence
from typing import Annotated

from fastapi import APIRouter, Body
from sqlalchemy import delete, func, update
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, select

from app.auth import EDITOR_RESPONSES, OWNER_RESPONSES, REQUIRE_EDITOR, REQUIRE_OWNER
from app.database import SessionDep
from app.enums import DatasetStatus
from app.errors import ErrorResponse, not_found
from app.models import Collection, CollectionDataset, Dataset, Site
from app.openapi import PUBLIC_TAG
from app.params import Expand
from app.references import Reference, check_references, expand_references
from app.schemas import CollectionCreate, CollectionDetail, CollectionRead, CollectionUpdate, DatasetSummary, SiteRead

router = APIRouter(prefix="/collections", tags=["Collections"])

REFERENCES: dict[str, Reference] = {
  "site_id": Reference("Site", Site, SiteRead),
}

LEXPLORE = {
  "name": "LéXPLORE",
  "description": "Floating platform for research on Lake Geneva.",
  "link": "https://wp.unil.ch/lexplore/",
  "image_url": "https://datalakes-eawag.s3.eu-central-1.amazonaws.com/collections/lexplore.jpg",
  "site_id": 1,
  "geometry": {"type": "Point", "coordinates": [6.6588, 46.5004]},
  "properties": {"water_depth_m": 110, "in_operation_since": 2019},
}

NOT_FOUND_RESPONSE = {404: {"model": ErrorResponse, "description": "The collection doesn't exist."}}


@router.get(
  "",
  response_model=list[CollectionRead],
  response_model_exclude_unset=True,  # leaves out the site unless it's expanded
  summary="List collections",
  tags=[PUBLIC_TAG],
)
async def list_collections(session: SessionDep, expand: Expand = True):
  """
  Lists collections, sorted by name, with the number of published datasets in each. Each collection has its `site` in full, unless `expand=false`.

  **Access:** public.
  """
  query = select(Collection).order_by(func.lower(Collection.name), col(Collection.id))  # by ID too, to make the sort stable
  collections = (await session.exec(query)).all()
  counts = await dataset_counts(session, [collection.id for collection in collections if collection.id is not None])
  reads = [CollectionRead.model_validate(collection, update={"dataset_count": counts.get(collection.id, 0)}) for collection in collections]

  if expand:
    await expand_references(session, reads, REFERENCES)
  return reads


@router.post(
  "",
  response_model=CollectionDetail,
  response_model_exclude_unset=True,  # leaves out the site, which is never expanded here
  status_code=201,
  summary="Create a collection",
  dependencies=REQUIRE_OWNER,
  responses={**OWNER_RESPONSES, 422: {"model": ErrorResponse, "description": "The collection is invalid, e.g. its site doesn't exist."}},
)
async def create_collection(
  data: Annotated[CollectionCreate, Body(openapi_examples={"lexplore": {"summary": "A platform at a site", "value": LEXPLORE}})],
  session: SessionDep,
):
  """
  Creates a collection. Collections are one level deep: a collection can't contain other collections.

  **Access:** owner
  """
  await check_references(session, data, REFERENCES)
  collection = Collection.model_validate(data)
  session.add(collection)
  await session.commit()
  await session.refresh(collection)
  return CollectionDetail.model_validate(collection, update={"dataset_count": 0, "datasets": []})


@router.get(
  "/{collection_id}",
  response_model=CollectionDetail,
  response_model_exclude_unset=True,  # leaves out the site unless it's expanded
  summary="Get a collection with its datasets",
  tags=[PUBLIC_TAG],
  responses={404: {"model": ErrorResponse, "description": "The resource doesn't exist."}},
)
async def get_collection(collection_id: int, session: SessionDep, expand: Expand = True):
  """
  Returns a collection and its published datasets. Drafts in the collection are left out. Link datasets are included. The `site` is in full too,
  unless `expand=false`.

  **Access:** public.
  """
  collection = await session.get(Collection, collection_id)
  if collection is None:
    raise not_found("Collection", collection_id)
  detail = await collection_detail(session, collection)
  if expand:
    await expand_references(session, [detail], REFERENCES)
  return detail


@router.patch(
  "/{collection_id}",
  response_model=CollectionDetail,
  response_model_exclude_unset=True,  # leaves out the site, which is never expanded here
  summary="Update a collection",
  dependencies=REQUIRE_OWNER,
  responses={
    **OWNER_RESPONSES,
    **NOT_FOUND_RESPONSE,
    422: {"model": ErrorResponse, "description": "The change is invalid, e.g. it points to a site that doesn't exist."},
  },
)
async def update_collection(
  collection_id: int,
  data: Annotated[
    CollectionUpdate,
    Body(
      openapi_examples={
        "description": {
          "summary": "Change the description",
          "value": {
            "description": "Floating platform for research on Lake Geneva, 570 m off Pully, run by EPFL, Eawag, UNIL, UNIGE and CARRTEL. "
            "In operation since 2019."
          },
        }
      }
    ),
  ],
  session: SessionDep,
):
  """
  Only the fields sent are changed. `properties` is replaced as a whole. Increases the `version` of the collection's datasets, since their metadata includes
  the collection.

  The response has the ID of its site only.

  **Access:** owner.
  """
  collection = await session.get(Collection, collection_id)
  if collection is None:
    raise not_found("Collection", collection_id)
  await check_references(session, data, REFERENCES)

  changes = data.model_dump(exclude_unset=True)
  changed = {field: value for field, value in changes.items() if getattr(collection, field) != value}
  if changed:
    collection.sqlmodel_update(changed)
    session.add(collection)
    in_collection = select(CollectionDataset.dataset_id).where(CollectionDataset.collection_id == collection_id)
    await session.exec(update(Dataset).where(col(Dataset.id).in_(in_collection)).values(version=Dataset.version + 1))  # type: ignore[call-overload]
    await session.commit()
    await session.refresh(collection)

  return await collection_detail(session, collection)


@router.delete(
  "/{collection_id}",
  status_code=204,
  summary="Delete a collection",
  dependencies=REQUIRE_OWNER,
  responses={**OWNER_RESPONSES, 204: {"description": "The collection was deleted."}, **NOT_FOUND_RESPONSE},
)
async def delete_collection(collection_id: int, session: SessionDep):
  """
  Deletes a collection. Its datasets are not deleted but stop belonging to it.

  **Access:** owner.
  """
  collection = await session.get(Collection, collection_id)
  if collection is None:
    raise not_found("Collection", collection_id)

  await session.delete(collection)
  await session.commit()


@router.put(
  "/{collection_id}/datasets/{dataset_id}",
  status_code=204,
  summary="Add a dataset to a collection",
  dependencies=REQUIRE_EDITOR,
  responses={
    **EDITOR_RESPONSES,
    204: {"description": "The dataset is in the collection."},
    404: {"model": ErrorResponse, "description": "The collection or the dataset doesn't exist."},
  },
)
async def add_dataset_to_collection(collection_id: int, dataset_id: int, session: SessionDep):
  """
  Adds a dataset to a collection. Adding a dataset that's already in the collection does nothing, so the request can be repeated safely.
  A dataset can be in several collections. Drafts and link datasets can be added too. Increases the dataset's `version`, since its metadata
  includes its collections.

  **Access:** user (own datasets) or owner. A user can add their datasets to any collection.
  """
  await ensure_exists(session, collection_id, dataset_id)
  statement = (
    insert(CollectionDataset)
    .values(collection_id=collection_id, dataset_id=dataset_id)
    .on_conflict_do_nothing()  # already in the collection, also when a concurrent request just added it
    .returning(col(CollectionDataset.dataset_id))
  )
  if (await session.exec(statement)).first() is not None:  # type: ignore[call-overload]
    await increase_version(session, dataset_id)
  await session.commit()


@router.delete(
  "/{collection_id}/datasets/{dataset_id}",
  status_code=204,
  summary="Remove a dataset from a collection",
  dependencies=REQUIRE_EDITOR,
  responses={
    **EDITOR_RESPONSES,
    204: {"description": "The dataset is not in the collection."},
    404: {"model": ErrorResponse, "description": "The collection or the dataset doesn't exist."},
  },
)
async def remove_dataset_from_collection(collection_id: int, dataset_id: int, session: SessionDep):
  """
  Removes a dataset from a collection. The dataset itself is not deleted. Removing a dataset that isn't in the collection does nothing.
  Increases the dataset's `version`, since its metadata includes its collections.

  **Access:** user (own datasets) or owner.
  """
  await ensure_exists(session, collection_id, dataset_id)
  statement = (
    delete(CollectionDataset)
    .where(col(CollectionDataset.collection_id) == collection_id, col(CollectionDataset.dataset_id) == dataset_id)
    .returning(col(CollectionDataset.dataset_id))
  )
  if (await session.exec(statement)).first() is not None:  # type: ignore[call-overload]
    await increase_version(session, dataset_id)
  await session.commit()


async def ensure_exists(session: SessionDep, collection_id: int, dataset_id: int) -> None:
  """Raises 404 if the collection or the dataset doesn't exist."""
  if await session.get(Collection, collection_id) is None:
    raise not_found("Collection", collection_id)
  if await session.get(Dataset, dataset_id) is None:
    raise not_found("Dataset", dataset_id)


async def increase_version(session: SessionDep, dataset_id: int) -> None:
  await session.exec(update(Dataset).where(col(Dataset.id) == dataset_id).values(version=Dataset.version + 1))  # type: ignore[call-overload]


async def dataset_counts(session: SessionDep, collection_ids: Sequence[int]) -> dict[int, int]:
  """The number of published datasets in each collection, by collection ID. Collections without any are left out."""
  if not collection_ids:
    return {}
  query = (
    select(CollectionDataset.collection_id, func.count())
    .join(Dataset, col(Dataset.id) == CollectionDataset.dataset_id)
    .where(col(CollectionDataset.collection_id).in_(collection_ids), Dataset.status == DatasetStatus.published)
    .group_by(col(CollectionDataset.collection_id))
  )
  return {collection_id: count for collection_id, count in (await session.exec(query)).all()}


async def collection_detail(session: SessionDep, collection: Collection) -> CollectionDetail:
  """The collection with its published datasets, sorted by title"""
  query = (
    select(Dataset)
    .join(CollectionDataset, col(CollectionDataset.dataset_id) == Dataset.id)
    .where(CollectionDataset.collection_id == collection.id, Dataset.status == DatasetStatus.published)
    .order_by(func.lower(Dataset.title).nulls_last(), col(Dataset.id))
  )
  datasets = [DatasetSummary.model_validate(dataset) for dataset in (await session.exec(query)).all()]
  return CollectionDetail.model_validate(collection, update={"dataset_count": len(datasets), "datasets": datasets})
