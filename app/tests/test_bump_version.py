from app.models import Dataset


async def add_dataset(session) -> Dataset:
  dataset = Dataset(title="Thermistor chain")
  session.add(dataset)
  await session.commit()
  await session.refresh(dataset)
  return dataset


async def test_bump_version(client, session):
  dataset = await add_dataset(session)
  response = await client.post(f"/datasets/{dataset.id}/bump-version")
  assert response.status_code == 200
  assert response.json() == {"dataset_id": dataset.id, "version": 2}
  assert (await client.post(f"/datasets/{dataset.id}/bump-version")).json()["version"] == 3
  assert (await client.get(f"/datasets/{dataset.id}")).json()["version"] == 3


async def test_bump_version_leaves_other_datasets_alone(client, session):
  dataset, other = await add_dataset(session), await add_dataset(session)
  await client.post(f"/datasets/{dataset.id}/bump-version")
  assert (await client.get(f"/datasets/{other.id}")).json()["version"] == 1


async def test_bump_version_of_a_missing_dataset(client):
  response = await client.post("/datasets/999999/bump-version")
  assert response.status_code == 404
  assert response.json() == {"detail": "Dataset 999999 not found", "code": "not_found"}
