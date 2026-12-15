"""Sign-in with GitHub, with GitHub's answers faked."""

from dataclasses import dataclass, field

import pytest

from app.auth import github
from app.auth.github import GitHubUser, team_role
from app.enums import Role

REDIRECT_URI = "http://127.0.0.1:3000/github"


@pytest.fixture
def fake_github(monkeypatch):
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

  monkeypatch.setattr(github, "exchange_code", exchange_code)
  monkeypatch.setattr(github, "fetch_user", fetch_user)
  monkeypatch.setattr(github, "fetch_team_membership", fetch_team_membership)
  monkeypatch.setenv("GITHUB_REDIRECT_URIS", f"https://www.datalakes-eawag.ch/github, {REDIRECT_URI}")
  return fake


async def sign_in(client, redirect_uri=REDIRECT_URI):
  return await client.post("/auth/token", data={"code": "abc", "redirect_uri": redirect_uri, "grant_type": "authorization_code"})


@pytest.mark.parametrize(("github_role", "role"), [("member", Role.user), ("maintainer", Role.owner)])
async def test_sign_in(anon_client, fake_github, github_role, role):
  fake_github.membership = {"state": "active", "role": github_role}
  response = await sign_in(anon_client)
  assert response.status_code == 200
  body = response.json()
  assert body["token_type"] == "bearer"
  assert body["expires_in"] == 12 * 3600
  assert body["user"] == {"id": "583231", "login": "octocat", "role": role}

  me = await anon_client.get("/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
  assert me.status_code == 200
  assert me.json() == body["user"]


async def test_sign_in_outside_the_team(anon_client, fake_github):
  fake_github.membership = None
  response = await sign_in(anon_client)
  assert response.status_code == 403
  assert response.json()["code"] == "not_in_team"
  assert "access_token" not in response.json()


async def test_sign_in_with_a_refused_code(anon_client, fake_github):
  fake_github.code_accepted = False
  response = await sign_in(anon_client)
  assert response.status_code == 401
  assert response.json()["code"] == "login_failed"


async def test_sign_in_with_a_redirect_uri_that_is_not_allowed(anon_client, fake_github):
  response = await sign_in(anon_client, redirect_uri="https://evil.example.org/github")
  assert response.status_code == 422
  assert response.json()["code"] == "invalid_redirect_uri"
  assert fake_github.calls == []  # GitHub isn't asked at all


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
