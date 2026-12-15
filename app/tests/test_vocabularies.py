import pytest
from sqlmodel import select

from app.models import Dataset, License, Organisation, Parameter, Person, SiteType, Variable
from app.tests import TEST_PARAMETER_ID

WATER_TEMPERATURE = {
  "key": "water_temperature",
  "displayname": "Water temperature",
  "cf_name": "water_temperature",
  "description": "In situ temperature of the water.",
  "unit": "degC",
  "characteristic": "Physical",
  "displayname_de": "Wassertemperatur",
  "displayname_fr": "Température de l'eau",
  "displayname_it": "Temperatura dell'acqua",
}


@pytest.fixture(autouse=True)
async def vocabularies(session):
  session.add_all(
    [
      Parameter(id=5, **WATER_TEMPERATURE),
      Parameter(id=6, key="air_temperature", displayname="Air temperature"),
      Organisation(name="Eawag", link="https://www.eawag.ch/"),  # 1
      Organisation(name="EPFL"),  # 2
      License(name="CC BY 4.0"),  # 1
      SiteType(name="river", description="A river"),
      SiteType(name="lake", description="A lake or reservoir."),
    ]
  )
  await session.flush()
  session.add_all(
    [
      Person(name="John Doe", organisation_id=1, email="john.doe@example.com"),  # 1
      Person(name="Anna Smith", organisation_id=None, email="anna.smith@example.com"),  # 2
    ]
  )
  await session.commit()


async def entries(client, vocabulary: str, **params) -> list[dict]:
  response = await client.get(f"/vocabularies/{vocabulary}", params=params)
  assert response.status_code == 200, response.json()
  return response.json()


async def test_list_vocabularies(client):
  response = await client.get("/vocabularies")
  assert response.status_code == 200
  counts = {vocabulary["name"]: (vocabulary["entry_count"], vocabulary["fixed"]) for vocabulary in response.json()}
  assert counts == {
    "parameters": (3, False),  # with the test parameter
    "organisations": (2, False),
    "persons": (2, False),
    "licenses": (1, False),
    "site_types": (2, False),
    "feature_types": (3, True),
    "variable_roles": (4, True),
  }
  assert response.json()[0] == {
    "name": "parameters",
    "description": "Physical or chemical quantities that variables measure, e.g. water temperature.",
    "fixed": False,
    "entry_count": 3,
  }


async def test_list_parameters(client):
  body = await entries(client, "parameters")
  assert [parameter["id"] for parameter in body] == [6, TEST_PARAMETER_ID, 5]  # sorted by display name
  assert body[2] == {"id": 5, **WATER_TEMPERATURE}


async def test_search_parameters(client):
  assert [parameter["id"] for parameter in await entries(client, "parameters", q="WATER")] == [5]
  assert await entries(client, "parameters", q="%") == []


async def test_list_organisations_and_licenses(client):
  assert await entries(client, "organisations") == [
    {"id": 1, "name": "Eawag", "link": "https://www.eawag.ch/"},
    {"id": 2, "name": "EPFL", "link": None},
  ]
  assert await entries(client, "licenses") == [{"id": 1, "name": "CC BY 4.0", "description": None, "link": None}]


async def test_list_persons(client):
  assert await entries(client, "persons") == [
    {"id": 2, "name": "Anna Smith", "organisation_id": None, "email": "anna.smith@example.com", "organisation": None},
    {
      "id": 1,
      "name": "John Doe",
      "organisation_id": 1,
      "email": "john.doe@example.com",
      "organisation": {"id": 1, "name": "Eawag", "link": "https://www.eawag.ch/"},
    },
  ]


async def test_emails_are_public(anon_client):
  response = await anon_client.get("/vocabularies/persons")
  assert response.status_code == 200
  assert [person["email"] for person in response.json()] == ["anna.smith@example.com", "john.doe@example.com"]


async def test_list_persons_without_expand(client):
  assert await entries(client, "persons", expand="false") == [
    {"id": 2, "name": "Anna Smith", "organisation_id": None, "email": "anna.smith@example.com"},
    {"id": 1, "name": "John Doe", "organisation_id": 1, "email": "john.doe@example.com"},
  ]


async def test_list_site_types(client):
  assert await entries(client, "site_types") == [
    {"name": "lake", "description": "A lake or reservoir."},
    {"name": "river", "description": "A river"},
  ]


async def test_list_fixed_vocabularies(client):
  assert [entry["name"] for entry in await entries(client, "feature_types")] == ["profile", "timeSeries", "timeSeriesProfile"]
  assert [entry["name"] for entry in await entries(client, "variable_roles")] == ["coordinate", "data", "flag", "time"]
  assert await entries(client, "feature_types", q="profile") == [
    {"name": "profile", "description": "Separate casts, each at one time, over depth, e.g. CTD casts."},
    {"name": "timeSeriesProfile", "description": "Values over time and a second axis at one place, usually depth, e.g. a thermistor chain."},
  ]


async def test_unknown_vocabulary(client):
  for response in [await client.get("/vocabularies/sensors"), await client.post("/vocabularies/sensors", json={"name": "CTD"})]:
    assert response.status_code == 404
    assert response.json() == {"detail": "Vocabulary sensors not found", "code": "not_found"}


@pytest.mark.parametrize(
  ("vocabulary", "data"),
  [
    ("parameters", {"key": "chlorophyll_a", "displayname": "Chlorophyll A", "unit": "mg m-3"}),
    ("organisations", {"name": "UNIL", "link": "https://www.unil.ch/"}),
    ("licenses", {"name": "CC0 1.0", "description": "Public domain", "link": "https://creativecommons.org/publicdomain/zero/1.0/"}),
    ("site_types", {"name": "reservoir", "description": "An artificial lake behind a dam."}),
  ],
)
async def test_add_entry(client, vocabulary, data):
  response = await client.post(f"/vocabularies/{vocabulary}", json={**data, "id": 999, "unknown": 1})
  assert response.status_code == 201, response.json()
  body = response.json()
  assert body.get("id") != 999
  assert "unknown" not in body
  assert {key: value for key, value in body.items() if key in data} == data
  assert body in await entries(client, vocabulary)


async def test_add_person_with_an_email(client, session):
  response = await client.post("/vocabularies/persons", json={"name": "Jane Doe", "organisation_id": 2, "email": "jane.doe@example.com"})
  assert response.status_code == 201, response.json()
  body = response.json()
  assert body == {"id": body["id"], "name": "Jane Doe", "organisation_id": 2, "email": "jane.doe@example.com"}
  person = (await session.exec(select(Person).where(Person.id == body["id"]))).one()
  assert person.email == "jane.doe@example.com"


async def test_add_person_with_unknown_organisation_is_rejected(client):
  response = await client.post("/vocabularies/persons", json={"name": "Jane Doe", "organisation_id": 99})
  assert response.status_code == 422
  assert response.json() == {"detail": "Organisation 99 not found", "code": "unknown_reference"}


@pytest.mark.parametrize(
  ("vocabulary", "data", "detail"),
  [
    ("site_types", {"name": "lake"}, "The site_types vocabulary already has an entry named 'lake'"),
    ("organisations", {"name": "Eawag"}, "The organisations vocabulary already has an entry named 'Eawag'"),
    ("licenses", {"name": "CC BY 4.0"}, "The licenses vocabulary already has an entry named 'CC BY 4.0'"),
    ("persons", {"name": "John Doe"}, "The persons vocabulary already has an entry named 'John Doe'"),
    (
      "parameters",
      {"key": "water_temperature", "displayname": "Temperature"},
      "The parameters vocabulary already has an entry with key 'water_temperature'",
    ),
    (
      "parameters",
      {"key": "temperature", "displayname": "Water temperature"},
      "The parameters vocabulary already has an entry named 'Water temperature'",
    ),
  ],
)
async def test_add_existing_entry_is_rejected(client, vocabulary, data, detail):
  response = await client.post(f"/vocabularies/{vocabulary}", json=data)
  assert response.status_code == 409
  assert response.json() == {"detail": detail, "code": "already_exists"}


@pytest.mark.parametrize(
  ("vocabulary", "data", "field"),
  [
    ("parameters", {"displayname": "Chlorophyll A"}, "key"),
    ("parameters", {"key": "Chlorophyll A", "displayname": "Chlorophyll A"}, "key"),
    ("parameters", {"key": "chlorophyll_a", "displayname": ""}, "displayname"),
    ("organisations", {"link": "https://www.unil.ch/"}, "name"),
    ("persons", {"name": ""}, "name"),
    ("site_types", {"name": 5}, "name"),
  ],
)
async def test_add_invalid_entry_is_rejected(client, vocabulary, data, field):
  response = await client.post(f"/vocabularies/{vocabulary}", json=data)
  assert response.status_code == 422
  assert response.json()["code"] == "validation_error"
  assert response.json()["detail"].startswith(f"{field}: ")


@pytest.mark.parametrize("vocabulary", ["feature_types", "variable_roles"])
async def test_add_to_fixed_vocabulary_is_rejected(client, vocabulary):
  response = await client.post(f"/vocabularies/{vocabulary}", json={"name": "trajectory"})
  assert response.status_code == 422
  assert response.json() == {"detail": f"The {vocabulary} vocabulary is fixed", "code": "vocabulary_fixed"}


async def update(client, vocabulary: str, entry_id: int | str, data: dict) -> dict:
  response = await client.patch(f"/vocabularies/{vocabulary}/{entry_id}", json=data)
  assert response.status_code == 200, response.json()
  return response.json()


async def test_update_parameter(client):
  body = await update(client, "parameters", 5, {"unit": "K", "description": None})
  assert body == {"id": 5, **WATER_TEMPERATURE, "unit": "K", "description": None}
  assert body in await entries(client, "parameters")


async def test_update_person(client, session):
  body = await update(client, "persons", 1, {"organisation_id": 2, "email": "john@example.org"})
  assert body == {"id": 1, "name": "John Doe", "organisation_id": 2, "email": "john@example.org"}
  person = await session.get(Person, 1)
  await session.refresh(person)
  assert person.email == "john@example.org"


async def test_update_organisation_and_license(client):
  assert await update(client, "organisations", 2, {"name": "EPF Lausanne"}) == {"id": 2, "name": "EPF Lausanne", "link": None}
  assert await update(client, "licenses", 1, {"link": "https://creativecommons.org/licenses/by/4.0/"}) == {
    "id": 1,
    "name": "CC BY 4.0",
    "description": None,
    "link": "https://creativecommons.org/licenses/by/4.0/",
  }


async def test_update_site_type(client):
  assert await update(client, "site_types", "lake", {"description": "A natural or artificial lake."}) == {
    "name": "lake",
    "description": "A natural or artificial lake.",
  }


async def test_update_site_type_name_is_rejected(client):
  response = await client.patch("/vocabularies/site_types/lake", json={"name": "pond"})
  assert response.status_code == 422
  assert response.json()["detail"].startswith("name: ")


@pytest.mark.parametrize(
  ("vocabulary", "entry_id", "data", "versions"),
  [
    ("parameters", 5, {"unit": "K"}, (2, 1)),
    ("persons", 1, {"name": "John A. Doe"}, (2, 1)),
    ("organisations", 1, {"link": None}, (2, 1)),
    ("licenses", 1, {"description": "Attribution"}, (2, 1)),
    ("parameters", 5, {"unit": "degC"}, (1, 1)),  # unchanged
  ],
)
async def test_update_entry_increases_the_version_of_its_datasets(client, session, vocabulary, entry_id, data, versions):
  using = Dataset(title="Using it", person_id=1, organisation_id=1, license_id=1)
  other = Dataset(title="Other")
  session.add_all([using, other])
  await session.flush()
  variable = {"key": "temperature", "source_name": "temp", "role": "data", "dimensions": ["time"]}
  session.add_all([Variable(dataset_id=using.id, parameter_id=5, **variable), Variable(dataset_id=other.id, parameter_id=6, **variable)])
  await session.commit()

  await update(client, vocabulary, entry_id, data)
  for dataset in (using, other):
    await session.refresh(dataset)
  assert (using.version, other.version) == versions


@pytest.mark.parametrize(
  ("vocabulary", "entry_id", "data", "detail"),
  [
    ("parameters", 6, {"key": "water_temperature"}, "The parameters vocabulary already has an entry with key 'water_temperature'"),
    ("parameters", 6, {"displayname": "Water temperature"}, "The parameters vocabulary already has an entry named 'Water temperature'"),
    ("organisations", 2, {"name": "Eawag"}, "The organisations vocabulary already has an entry named 'Eawag'"),
    ("persons", 2, {"name": "John Doe"}, "The persons vocabulary already has an entry named 'John Doe'"),
  ],
)
async def test_update_entry_to_an_existing_name_is_rejected(client, vocabulary, entry_id, data, detail):
  response = await client.patch(f"/vocabularies/{vocabulary}/{entry_id}", json=data)
  assert response.status_code == 409
  assert response.json() == {"detail": detail, "code": "already_exists"}


async def test_update_entry_to_its_own_name(client):
  assert (await update(client, "organisations", 1, {"name": "Eawag"}))["name"] == "Eawag"


@pytest.mark.parametrize(
  ("vocabulary", "data", "field"),
  [
    ("parameters", {"key": None}, "key"),
    ("parameters", {"key": "Water Temperature"}, "key"),
    ("parameters", {"displayname": ""}, "displayname"),
    ("parameters", {"id": 7}, "id"),
    ("organisations", {"name": None}, "name"),
    ("persons", {"unknown": 1}, "unknown"),
  ],
)
async def test_update_invalid_entry_is_rejected(client, vocabulary, data, field):
  response = await client.patch(f"/vocabularies/{vocabulary}/{5 if vocabulary == 'parameters' else 1}", json=data)
  assert response.status_code == 422
  assert response.json()["code"] == "validation_error"
  assert response.json()["detail"].startswith(f"{field}: ")


async def test_update_person_with_unknown_organisation_is_rejected(client):
  response = await client.patch("/vocabularies/persons/1", json={"organisation_id": 99})
  assert response.status_code == 422
  assert response.json() == {"detail": "Organisation 99 not found", "code": "unknown_reference"}


@pytest.mark.parametrize(
  ("path", "detail"),
  [
    ("/vocabularies/parameters/99", "The parameters vocabulary has no entry 99"),
    ("/vocabularies/parameters/water_temperature", "The parameters vocabulary has no entry water_temperature"),
    ("/vocabularies/site_types/glacier", "The site_types vocabulary has no entry glacier"),
    ("/vocabularies/sensors/1", "Vocabulary sensors not found"),
  ],
)
async def test_update_unknown_entry(client, path, detail):
  response = await client.patch(path, json={"description": "x"})
  assert response.status_code == 404
  assert response.json() == {"detail": detail, "code": "not_found"}


async def test_update_fixed_vocabulary_is_rejected(client):
  response = await client.patch("/vocabularies/feature_types/profile", json={"description": "Casts"})
  assert response.status_code == 422
  assert response.json() == {"detail": "The feature_types vocabulary is fixed", "code": "vocabulary_fixed"}
