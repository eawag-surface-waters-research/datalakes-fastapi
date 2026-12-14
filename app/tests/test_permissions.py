"""
Who may call which endpoint, as in `docs/access-rules.md`. The endpoints themselves are tested elsewhere, signed in as an owner.

The role is checked before anything else, so these requests use IDs that don't exist and leave out the body where they can.
"""

import pytest

from app.enums import Role
from app.tests import auth_headers

MISSING = 999999

OWNER_ONLY = [
  ("PATCH", f"/sites/{MISSING}"),
  ("DELETE", f"/sites/{MISSING}"),
  ("POST", "/collections"),
  ("PATCH", f"/collections/{MISSING}"),
  ("DELETE", f"/collections/{MISSING}"),
  ("PATCH", f"/vocabularies/persons/{MISSING}"),
  ("GET", "/jobs"),
  ("GET", f"/datasets/{MISSING}/jobs"),
  ("POST", "/jobs/clear-queue"),
  ("POST", "/admin/cleanup"),
  ("POST", "/admin/regenerate"),
  ("GET", f"/admin/regenerate/{MISSING}"),
  ("POST", f"/admin/regenerate/{MISSING}/stop"),
]

USER = [
  ("POST", "/sites"),
  ("POST", "/vocabularies/persons"),
  ("POST", "/sources/test"),
]

PUBLIC = [
  ("GET", "/sites"),
  ("GET", "/collections"),
  ("GET", "/vocabularies/persons"),
  ("GET", "/source-types"),
  ("GET", f"/jobs/{MISSING}"),
]


def endpoint_id(endpoint: tuple[str, str]) -> str:
  return " ".join(endpoint)


@pytest.mark.parametrize("endpoint", OWNER_ONLY + USER, ids=endpoint_id)
async def test_not_signed_in(anon_client, endpoint):
  method, path = endpoint
  response = await anon_client.request(method, path)
  assert response.status_code == 401
  assert response.json()["code"] == "not_authenticated"


@pytest.mark.parametrize("endpoint", OWNER_ONLY, ids=endpoint_id)
async def test_owner_only(anon_client, endpoint):
  method, path = endpoint
  response = await anon_client.request(method, path, headers=auth_headers(Role.user))
  assert response.status_code == 403
  assert response.json()["code"] == "owner_only"


@pytest.mark.parametrize("endpoint", USER, ids=endpoint_id)
async def test_user_allowed(anon_client, endpoint):
  method, path = endpoint
  response = await anon_client.request(method, path, headers=auth_headers(Role.user), json={})
  assert response.status_code == 422  # past the sign-in check, stopped by the empty body


@pytest.mark.parametrize("endpoint", PUBLIC, ids=endpoint_id)
async def test_public(anon_client, endpoint):
  method, path = endpoint
  response = await anon_client.request(method, path)
  assert response.status_code in (200, 404)
