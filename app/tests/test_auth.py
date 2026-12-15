"""The Datalakes token and Swagger's sign-in. Signing in with GitHub is in `test_github.py`."""

from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.auth import decode_token, issue_token, provider
from app.enums import Role
from app.schemas import CurrentUser
from app.tests import TEST_AUTH_SECRET, auth_headers


def test_token_lifetime():
  token, expires_in = issue_token(CurrentUser(id=7, login="anna", role=Role.user))
  assert expires_in == 12 * 3600
  claims = jwt.decode(token, TEST_AUTH_SECRET, algorithms=["HS256"])
  assert claims["exp"] - claims["iat"] == 12 * 3600
  assert claims["sub"] == "7"


def test_token_lifetime_comes_from_the_environment(monkeypatch):
  monkeypatch.setenv("AUTH_TOKEN_TTL", "600")
  token, expires_in = issue_token(CurrentUser(id=7, login="anna", role=Role.user))
  assert expires_in == 600
  claims = jwt.decode(token, TEST_AUTH_SECRET, algorithms=["HS256"])
  assert claims["exp"] - claims["iat"] == 600


async def test_me(anon_client):
  response = await anon_client.get("/auth/me", headers=auth_headers(Role.user, user_id=7, login="anna"))
  assert response.status_code == 200
  assert response.json() == {"id": 7, "login": "anna", "role": "user"}


async def test_me_without_a_token(anon_client):
  response = await anon_client.get("/auth/me")
  assert response.status_code == 401
  assert response.json()["code"] == "not_authenticated"
  assert response.headers["WWW-Authenticate"] == "Bearer"


def token(secret=TEST_AUTH_SECRET, expires_in=timedelta(hours=1), **claims) -> str:
  now = datetime.now(UTC)
  return jwt.encode({"sub": "7", "login": "anna", "role": "user", "iat": now, "exp": now + expires_in, **claims}, secret, algorithm="HS256")


@pytest.mark.parametrize(
  "bad_token",
  [
    pytest.param(token(expires_in=timedelta(seconds=-1)), id="expired"),
    pytest.param(token(secret="another-secret-that-is-long-enough-for-hs256"), id="wrong secret"),
    pytest.param(token(role="admin"), id="unknown role"),
    pytest.param(token(sub="anna"), id="sub not a user id"),
    pytest.param(jwt.encode({"sub": "7", "login": "anna", "role": "owner"}, TEST_AUTH_SECRET, algorithm="HS256"), id="no expiry"),
    pytest.param("dl_sync_12_abc", id="sync token"),
    pytest.param("not-a-token", id="garbage"),
  ],
)
async def test_me_with_an_invalid_token(anon_client, bad_token):
  response = await anon_client.get("/auth/me", headers={"Authorization": f"Bearer {bad_token}"})
  assert response.status_code == 401
  assert response.json()["code"] == "invalid_token"


def test_tokens_with_another_algorithm_are_refused():
  assert decode_token(jwt.encode({"sub": "7", "login": "anna", "role": "owner", "exp": 9999999999}, TEST_AUTH_SECRET, algorithm="HS512")) is None


async def test_swagger_signs_in_with_the_provider(anon_client, monkeypatch):
  monkeypatch.setattr(provider, "client_id", lambda: "Iv1.test-client-id")
  docs = await anon_client.get("/admin/docs")
  assert "Iv1.test-client-id" in docs.text
  assert "/admin/docs/oauth2-redirect" in docs.text
  assert (await anon_client.get("/admin/docs/oauth2-redirect")).status_code == 200

  spec = (await anon_client.get("/admin/openapi.json")).json()
  flow = spec["components"]["securitySchemes"][provider.NAME]["flows"]["authorizationCode"]
  assert flow["authorizationUrl"] == provider.AUTHORIZE_URL
  assert flow["tokenUrl"] == "/auth/token"
  assert flow["scopes"] == provider.SCOPES
