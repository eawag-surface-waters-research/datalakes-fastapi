from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app import auth
from app.auth import GitHubUser, decode_token, team_role
from app.enums import Role
from app.tests import TEST_AUTH_SECRET, auth_headers

REDIRECT_URI = "http://127.0.0.1:3000/github"


@pytest.fixture
def github(monkeypatch):
  """Fakes GitHub. A test sets `membership` (or `code_accepted`) to change GitHub's answers; `calls` lists what was asked."""

  @dataclass
  class FakeGitHub:
    code_accepted: bool = True
    user: GitHubUser = field(default_factory=lambda: GitHubUser(id=583231, login="octocat"))
    membership: dict | None = field(default_factory=lambda: {"state": "active", "role": "member"})
    calls: list[str] = field(default_factory=list)

  fake = FakeGitHub()

  async def exchange_code(code, redirect_uri):
    fake.calls.append("exchange_code")
    return "github-token" if fake.code_accepted else None

  async def fetch_user(token):
    fake.calls.append("fetch_user")
    return fake.user

  async def fetch_team_membership(token, login):
    fake.calls.append("fetch_team_membership")
    return fake.membership

  monkeypatch.setattr(auth, "exchange_code", exchange_code)
  monkeypatch.setattr(auth, "fetch_user", fetch_user)
  monkeypatch.setattr(auth, "fetch_team_membership", fetch_team_membership)
  monkeypatch.setenv("GITHUB_REDIRECT_URIS", f"https://www.datalakes-eawag.ch/github, {REDIRECT_URI}")
  return fake


async def sign_in(client, redirect_uri=REDIRECT_URI):
  return await client.post("/auth/github/token", data={"code": "abc", "redirect_uri": redirect_uri, "grant_type": "authorization_code"})


@pytest.mark.parametrize(("github_role", "role"), [("member", Role.user), ("maintainer", Role.owner)])
async def test_sign_in(anon_client, github, github_role, role):
  github.membership = {"state": "active", "role": github_role}
  response = await sign_in(anon_client)
  assert response.status_code == 200
  body = response.json()
  assert body["token_type"] == "bearer"
  assert body["expires_in"] == 12 * 3600
  assert body["user"] == {"id": 583231, "login": "octocat", "role": role}

  me = await anon_client.get("/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
  assert me.status_code == 200
  assert me.json() == body["user"]


async def test_token_lifetime_comes_from_the_environment(anon_client, github, monkeypatch):
  monkeypatch.setenv("AUTH_TOKEN_TTL", "600")
  body = (await sign_in(anon_client)).json()
  assert body["expires_in"] == 600
  claims = jwt.decode(body["access_token"], TEST_AUTH_SECRET, algorithms=["HS256"])
  assert claims["exp"] - claims["iat"] == 600


async def test_sign_in_outside_the_team(anon_client, github):
  github.membership = None
  response = await sign_in(anon_client)
  assert response.status_code == 403
  assert response.json()["code"] == "not_in_team"
  assert "access_token" not in response.json()


async def test_sign_in_with_a_refused_code(anon_client, github):
  github.code_accepted = False
  response = await sign_in(anon_client)
  assert response.status_code == 401
  assert response.json()["code"] == "github_login_failed"


async def test_sign_in_with_a_redirect_uri_that_is_not_allowed(anon_client, github):
  response = await sign_in(anon_client, redirect_uri="https://evil.example.org/github")
  assert response.status_code == 422
  assert response.json()["code"] == "invalid_redirect_uri"
  assert github.calls == []  # GitHub isn't asked at all


@pytest.mark.parametrize(
  ("membership", "role"),
  [
    ({"state": "active", "role": "member"}, Role.user),
    ({"state": "active", "role": "maintainer"}, Role.owner),
    ({"state": "pending", "role": "maintainer"}, None),  # invitation not accepted yet
    (None, None),
  ],
)
def test_team_role(membership, role):
  assert team_role(membership) == role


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
    pytest.param(token(sub="anna"), id="sub not a GitHub id"),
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


async def test_swagger_signs_in_with_github(anon_client, monkeypatch):
  monkeypatch.setenv("GITHUB_CLIENT_ID", "Iv1.test-client-id")
  docs = await anon_client.get("/admin/docs")
  assert "Iv1.test-client-id" in docs.text
  assert "/admin/docs/oauth2-redirect" in docs.text
  assert (await anon_client.get("/admin/docs/oauth2-redirect")).status_code == 200

  spec = (await anon_client.get("/admin/openapi.json")).json()
  flow = spec["components"]["securitySchemes"]["GitHub"]["flows"]["authorizationCode"]
  assert flow["tokenUrl"] == "/auth/github/token"
  assert flow["scopes"] == {"read:org": "Read your membership of the Datalakes team"}
