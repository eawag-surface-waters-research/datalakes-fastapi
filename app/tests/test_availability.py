from datetime import UTC, datetime

import pytest
from sqlmodel import select

from app.enums import DatasetKind, DatasetStatus, FeatureType, VariableRole
from app.models import Coverage, Dataset, Parameter, Site, SiteType, Variable
from app.tests import TEST_PARAMETER_ID


def at(day: int, hour: int = 0) -> datetime:
  return datetime(2024, 3, day, hour, tzinfo=UTC)


async def add_dataset(session, **values) -> Dataset:
  dataset = Dataset(**({"title": "Thermistor chain", "status": DatasetStatus.published} | values))
  session.add(dataset)
  await session.commit()
  await session.refresh(dataset)
  return dataset


async def add_variable(
  session, dataset: Dataset, key: str, role: VariableRole = VariableRole.data, parameter: int = TEST_PARAMETER_ID, **values
) -> Variable:
  variable = Variable(dataset_id=dataset.id, parameter_id=parameter, key=key, source_name=key, role=role, dimensions=["time"], **values)
  session.add(variable)
  await session.commit()
  await session.refresh(variable)
  return variable


async def add_coverage(session, variable: Variable, intervals: list[tuple[datetime, datetime]], masked: bool = False) -> None:
  for start, end in intervals:
    session.add(Coverage(dataset_id=variable.dataset_id, variable_id=variable.id, masked=masked, start=start, end=end))
  await session.commit()


INTERVALS = [(at(1), at(3, 12)), (at(5), at(9)), (at(20), at(25, 6))]
CASTS = [at(1, 8), at(1, 15), at(4, 23), at(10, 9)]


@pytest.fixture
async def chain(session) -> Dataset:
  """A timeSeriesProfile with temperature (three intervals), oxygen (one) and a flag."""
  dataset = await add_dataset(session, feature_type=FeatureType.time_series_profile, snapshot_id="snapshot", version=14)
  await add_variable(session, dataset, "time", VariableRole.time)
  temperature = await add_variable(session, dataset, "temperature")
  oxygen = await add_variable(session, dataset, "oxygen")
  await add_variable(session, dataset, "temperature_qual", VariableRole.flag, flag_for="temperature")
  await add_coverage(session, temperature, INTERVALS)
  await add_coverage(session, oxygen, [(at(2), at(4))])
  return dataset


@pytest.fixture
async def casts(session) -> Dataset:
  dataset = await add_dataset(session, feature_type=FeatureType.profile, snapshot_id="snapshot", version=3)
  await add_variable(session, dataset, "time", VariableRole.time)
  temperature = await add_variable(session, dataset, "temperature")
  await add_coverage(session, temperature, [(cast, cast) for cast in CASTS])
  return dataset


async def get_availability(client, dataset_id: int, headers: dict | None = None, **params):
  params.setdefault("mask", False)
  return await client.get(f"/datasets/{dataset_id}/availability", params=params, headers=headers)


def iso(time: datetime) -> str:
  return time.isoformat().replace("+00:00", "Z")


async def test_intervals_of_a_variable(client, chain):
  response = await get_availability(client, chain.id, variable="temperature")
  assert response.status_code == 200, response.text
  assert response.headers["ETag"] == f'"{chain.id}-v14"'
  assert response.json() == {
    "dataset_id": chain.id,
    "version": 14,
    "feature_type": "timeSeriesProfile",
    "variable": "temperature",
    "intervals": [{"start": iso(start), "end": iso(end)} for start, end in INTERVALS],
    "days": None,
  }

  response = await get_availability(client, chain.id, variable="oxygen")
  assert response.json()["intervals"] == [{"start": iso(at(2)), "end": iso(at(4))}]


async def test_intervals_are_masked_by_default(client, session, chain):
  temperature = (await session.exec(select(Variable).where(Variable.dataset_id == chain.id, Variable.key == "temperature"))).one()
  await add_coverage(session, temperature, [(at(1), at(2))], masked=True)

  response = await client.get(f"/datasets/{chain.id}/availability", params={"variable": "temperature"})
  assert response.json()["intervals"] == [{"start": iso(at(1)), "end": iso(at(2))}]


async def test_masked_intervals_leave_out_the_flagged_values(client, session, chain):
  temperature = (await session.exec(select(Variable).where(Variable.dataset_id == chain.id, Variable.key == "temperature"))).one()
  await add_coverage(session, temperature, [(at(1), at(2)), (at(20), at(25, 6))], masked=True)

  response = await get_availability(client, chain.id, variable="temperature", mask="true")
  assert response.status_code == 200, response.text
  assert response.json()["intervals"] == [{"start": iso(at(1)), "end": iso(at(2))}, {"start": iso(at(20)), "end": iso(at(25, 6))}]
  response = await get_availability(client, chain.id, variable="temperature")
  assert response.json()["intervals"] == [{"start": iso(start), "end": iso(end)} for start, end in INTERVALS]  # unmasked with mask=false


async def test_intervals_overlapping_the_range_are_cut_to_it(client, chain):
  response = await get_availability(client, chain.id, variable="temperature", start="2024-03-02", end="2024-03-06")
  assert response.json()["intervals"] == [
    {"start": iso(at(2)), "end": iso(at(3, 12))},
    {"start": iso(at(5)), "end": "2024-03-06T23:59:59.999999Z"},  # the end of the day
  ]

  response = await get_availability(client, chain.id, variable="temperature", start="2024-03-10T00:00:00Z", end="2024-03-19T00:00:00Z")
  assert response.json()["intervals"] == []  # between two intervals

  response = await get_availability(client, chain.id, variable="temperature", start="2024-03-22T00:00:00Z")
  assert response.json()["intervals"] == [{"start": "2024-03-22T00:00:00Z", "end": iso(at(25, 6))}]


async def test_days_with_casts(client, casts):
  response = await get_availability(client, casts.id, variable="temperature")
  assert response.status_code == 200, response.text
  assert response.json() == {
    "dataset_id": casts.id,
    "version": 3,
    "feature_type": "profile",
    "variable": "temperature",
    "intervals": None,
    "days": ["2024-03-01", "2024-03-04", "2024-03-10"],  # two casts on the first day
  }


async def test_days_overlapping_the_range(client, casts):
  # the casts' times are outside the range, but their days overlap it
  response = await get_availability(client, casts.id, variable="temperature", start="2024-03-01T12:00:00Z", end="2024-03-10T08:00:00Z")
  assert response.json()["days"] == ["2024-03-01", "2024-03-04", "2024-03-10"]

  response = await get_availability(client, casts.id, variable="temperature", start="2024-03-02", end="2024-03-09")
  assert response.json()["days"] == ["2024-03-04"]


async def test_unknown_variables_and_flags_have_no_availability(client, chain):
  for variable in ["salinity", "temperature_qual", "time"]:
    response = await get_availability(client, chain.id, variable=variable)
    assert response.status_code == 400
    assert response.json() == {
      "detail": f"Dataset {chain.id} has no data variable '{variable}'. Data variables: temperature, oxygen",
      "code": "unknown_variable",
    }


async def test_variable_is_required(client, chain):
  response = await get_availability(client, chain.id)
  assert response.status_code == 422


async def test_start_after_end(client, chain):
  response = await get_availability(client, chain.id, variable="temperature", start="2024-03-05", end="2024-03-01")
  assert response.status_code == 400
  assert response.json()["code"] == "invalid_time_range"


async def test_datasets_without_availability(client, session):
  response = await get_availability(client, 999, variable="temperature")
  assert response.status_code == 404
  assert response.json()["code"] == "not_found"

  link = await add_dataset(session, kind=DatasetKind.link, external_url="https://www.alplakes.eawag.ch/geneva")
  response = await get_availability(client, link.id, variable="temperature")
  assert response.status_code == 404
  assert response.json()["code"] == "link_dataset"

  unbuilt = await add_dataset(session, feature_type=FeatureType.time_series)
  response = await get_availability(client, unbuilt.id, variable="temperature")
  assert response.status_code == 404
  assert response.json() == {"detail": f"Dataset {unbuilt.id} has no data yet. Sync it first.", "code": "no_data"}


async def test_drafts_have_availability(client, session, chain):
  chain.status = DatasetStatus.draft
  session.add(chain)
  await session.commit()
  response = await get_availability(client, chain.id, variable="oxygen")
  assert response.status_code == 200


async def test_unchanged_dataset_answers_304(client, chain):
  etag = f'"{chain.id}-v14"'
  response = await get_availability(client, chain.id, headers={"If-None-Match": etag}, variable="temperature")
  assert response.status_code == 304
  assert response.headers["ETag"] == etag
  assert response.content == b""

  response = await get_availability(client, chain.id, headers={"If-None-Match": f'"{chain.id}-v13"'}, variable="temperature")
  assert response.status_code == 200


# which datasets have data in a period and area

LAKE_GENEVA = {"id": 1, "name": "Lake Geneva", "type": "lake", "geometry": {"type": "Point", "coordinates": [6.5, 46.45]}, "properties": {}}


@pytest.fixture
async def catalogue(session) -> dict[str, Dataset]:
  """
  A thermistor chain and CTD casts in Lake Geneva, a weather station in Zurich, a draft and a link dataset, with their coverage.
  The chain measures temperature and oxygen, another parameter.
  """
  session.add(SiteType(name="lake"))
  await session.flush()
  session.add(Site(id=1, name="Lake Geneva", type="lake", geometry=LAKE_GENEVA["geometry"], properties={}))
  oxygen_parameter = Parameter(key="oxygen", displayname="Oxygen")
  session.add(oxygen_parameter)
  await session.commit()

  located = {"site_id": 1, "latitude": 46.5, "longitude": 6.66}
  chain = await add_dataset(session, title="LéXPLORE chain", feature_type=FeatureType.time_series_profile, snapshot_id="s", **located)
  await add_coverage(session, await add_variable(session, chain, "temperature"), INTERVALS)
  await add_coverage(session, await add_variable(session, chain, "oxygen", parameter=oxygen_parameter.id), [(at(5), at(9))])

  ctd = await add_dataset(session, title="CTD casts", feature_type=FeatureType.profile, snapshot_id="s", **located)
  await add_coverage(session, await add_variable(session, ctd, "temperature"), [(at(2, 8), at(2, 8)), (at(10, 9), at(10, 9))])

  station = await add_dataset(session, title="Zurich station", feature_type=FeatureType.time_series, snapshot_id="s", latitude=47.37, longitude=8.54)
  await add_coverage(session, await add_variable(session, station, "temperature"), [(at(4), at(30))])

  draft = await add_dataset(session, title="Draft chain", feature_type=FeatureType.time_series, snapshot_id="s", status=DatasetStatus.draft)
  await add_coverage(session, await add_variable(session, draft, "temperature"), [(at(1), at(30))])
  await add_dataset(session, title="Alplakes", kind=DatasetKind.link, external_url="https://www.alplakes.eawag.ch/geneva", **located)
  return {"chain": chain, "ctd": ctd, "station": station}


def listed(dataset: Dataset, first: datetime, last: datetime, site: dict | None = None) -> dict:
  return {
    "dataset_id": dataset.id,
    "title": dataset.title,
    "feature_type": dataset.feature_type,
    "site_id": dataset.site_id,
    "latitude": dataset.latitude,
    "longitude": dataset.longitude,
    "first": iso(first),
    "last": iso(last),
    "site": site,
  }


async def search(client, **params) -> list[dict]:
  params.setdefault("mask", False)
  response = await client.get("/availability", params=params)
  assert response.status_code == 200, response.text
  return response.json()


async def test_datasets_with_data_in_the_period_by_title(client, catalogue):
  chain, ctd, station = catalogue["chain"], catalogue["ctd"], catalogue["station"]
  assert await search(client, start="2024-03-01", end="2024-03-31") == [
    listed(ctd, at(2, 8), at(10, 9), LAKE_GENEVA),
    listed(chain, at(1), at(25, 6), LAKE_GENEVA),  # over both of its variables
    listed(station, at(4), at(30)),
  ]


async def test_first_and_last_are_cut_to_the_period(client, catalogue):
  chain, ctd, station = catalogue["chain"], catalogue["ctd"], catalogue["station"]
  assert await search(client, start="2024-03-02T12:00:00Z", end="2024-03-08T00:00:00Z") == [
    listed(chain, at(2, 12), at(8), LAKE_GENEVA),
    listed(station, at(4), at(8)),
  ]  # the casts are on the 2nd at 8:00 and on the 10th, outside the period

  # between two of the chain's intervals, and after its oxygen
  assert [dataset["dataset_id"] for dataset in await search(client, start="2024-03-10", end="2024-03-19")] == [ctd.id, station.id]


async def test_with_mask_only_the_masked_coverage_counts(client, catalogue, session):
  chain, station = catalogue["chain"], catalogue["station"]
  temperature = (await session.exec(select(Variable).where(Variable.dataset_id == chain.id, Variable.key == "temperature"))).one()
  await add_coverage(session, temperature, [(at(3), at(6))], masked=True)  # the chain's oxygen has no masked coverage here
  assert await search(client, start="2024-03-01", end="2024-03-31", mask="true") == [listed(chain, at(3), at(6), LAKE_GENEVA)]
  assert [dataset["dataset_id"] for dataset in await search(client, start="2024-03-01", end="2024-03-31")] == [
    catalogue["ctd"].id,
    chain.id,
    station.id,
  ]


async def test_only_the_variables_of_the_parameter_count(client, catalogue, session):
  oxygen = (await session.exec(select(Parameter).where(Parameter.key == "oxygen"))).one()
  assert await search(client, start="2024-03-01", end="2024-03-31", parameter=oxygen.id) == [listed(catalogue["chain"], at(5), at(9), LAKE_GENEVA)]


async def test_datasets_at_a_site_or_in_a_box(client, catalogue):
  chain, ctd, station = catalogue["chain"], catalogue["ctd"], catalogue["station"]
  period = {"start": "2024-03-01", "end": "2024-03-31"}
  assert [dataset["dataset_id"] for dataset in await search(client, **period, site_id=1)] == [ctd.id, chain.id]
  assert [dataset["dataset_id"] for dataset in await search(client, **period, bbox="8.0,47.0,9.0,48.0")] == [station.id]


async def test_without_expand_only_the_site_id(client, catalogue):
  datasets = await search(client, start="2024-03-01", end="2024-03-31", expand="false")
  assert all("site" not in dataset for dataset in datasets)
  assert datasets[0]["site_id"] == 1


async def test_start_and_end_are_required(client, catalogue):
  assert (await client.get("/availability", params={"start": "2024-03-01"})).status_code == 422
  response = await client.get("/availability", params={"start": "2024-03-31", "end": "2024-03-01"})
  assert response.status_code == 400
  assert response.json()["code"] == "invalid_time_range"
