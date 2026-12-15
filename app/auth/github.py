"""
Sign-in with GitHub. This is the only module that talks to GitHub.

At sign-in it asks GitHub who the user is and their role in the Datalakes team (`GITHUB_ORG`/`GITHUB_TEAM_SLUG`): a member is a `user`, a maintainer an `owner`.
The auth module then issues the Datalakes token. Subsequent requests never reach GitHub.
"""

import logging
import os
from dataclasses import dataclass
from typing import Any

import httpx

from app.enums import Role
from app.errors import ApiError
from app.schemas.auth import CurrentUser

logger = logging.getLogger(__name__)

NAME = "GitHub"
AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
SCOPES = {"read:org": "Read your membership of the Datalakes team"}

ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"
API_URL = "https://api.github.com"
TIMEOUT_SECONDS = 5


class GitHubSettingsError(RuntimeError):
  """Sign-in with GitHub isn't configured."""


def setting(name: str) -> str:
  value = os.getenv(name, "").strip()
  if not value:
    raise GitHubSettingsError(f"Sign-in with GitHub isn't configured: set {name}")
  return value


def client_id() -> str | None:
  """The client ID of the GitHub OAuth App, for Swagger's sign-in. `None` when not set."""
  return os.getenv("GITHUB_CLIENT_ID", "").strip() or None


def redirect_uris() -> set[str]:
  """The redirect URIs a sign-in may come back to: `GITHUB_REDIRECT_URIS`, separated by commas. Empty when not set."""
  return {uri.strip() for uri in os.getenv("GITHUB_REDIRECT_URIS", "").split(",") if uri.strip()}


@dataclass(frozen=True)
class GitHubUser:
  id: int
  login: str


def unavailable(exc: Exception) -> ApiError:
  logger.exception("GitHub request failed", exc_info=exc)
  return ApiError(502, "provider_unavailable", "GitHub couldn't be reached or gave an unexpected answer. Try again later.")


async def exchange_code(code: str, redirect_uri: str) -> str | None:
  """GitHub's access token for a sign-in code, or `None` if GitHub refuses the code (e.g. expired or used already)."""
  data = {
    "client_id": setting("GITHUB_CLIENT_ID"),
    "client_secret": setting("GITHUB_CLIENT_SECRET"),
    "code": code,
    "redirect_uri": redirect_uri,
  }
  try:
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
      response = await client.post(ACCESS_TOKEN_URL, data=data, headers={"Accept": "application/json"})
      response.raise_for_status()
  except httpx.HTTPError as exc:
    raise unavailable(exc) from exc
  # GitHub answers a refused code with 200 and an `error` field instead of the token
  return response.json().get("access_token")


async def github_get(token: str, path: str) -> httpx.Response:
  headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
  try:
    async with httpx.AsyncClient(base_url=API_URL, timeout=TIMEOUT_SECONDS) as client:
      return await client.get(path, headers=headers)
  except httpx.HTTPError as exc:
    raise unavailable(exc) from exc


async def fetch_user(token: str) -> GitHubUser:
  """The GitHub user who signed in."""
  response = await github_get(token, "/user")
  try:
    response.raise_for_status()
  except httpx.HTTPError as exc:
    raise unavailable(exc) from exc
  body = response.json()
  return GitHubUser(id=body["id"], login=body["login"])


async def fetch_team_membership(token: str, login: str) -> dict[str, Any] | None:
  """The user's membership of the Datalakes team (`GITHUB_ORG`/`GITHUB_TEAM_SLUG`), or `None` if they aren't in it."""
  org, team = setting("GITHUB_ORG"), setting("GITHUB_TEAM_SLUG")
  response = await github_get(token, f"/orgs/{org}/teams/{team}/memberships/{login}")
  if response.status_code == 404:
    return None
  try:
    response.raise_for_status()
  except httpx.HTTPError as exc:
    raise unavailable(exc) from exc
  return response.json()


def team_role(membership: dict[str, Any] | None) -> Role | None:
  """
  The role for a team membership: `owner` for a maintainer, `user` for a member, `None` if not in the team.
  An invitation that hasn't been accepted yet (`state` is `pending`) doesn't count.
  """
  if membership is None or membership.get("state") != "active":
    return None
  return Role.owner if membership.get("role") == "maintainer" else Role.user


async def sign_in(code: str, redirect_uri: str) -> CurrentUser:
  """The Datalakes user for the code of a GitHub sign-in."""
  if redirect_uri not in redirect_uris():
    raise ApiError(422, "invalid_redirect_uri", f"{redirect_uri} isn't an allowed redirect URI for signing in")

  github_token = await exchange_code(code, redirect_uri)
  if github_token is None:
    raise ApiError(401, "login_failed", "GitHub didn't accept the sign-in code. It may have expired or been used already: sign in again.")

  github_user = await fetch_user(github_token)
  role = team_role(await fetch_team_membership(github_token, github_user.login))
  if role is None:
    raise ApiError(403, "not_in_team", f"{github_user.login} isn't a member of the Datalakes team on GitHub. Ask an owner to add you.")

  return CurrentUser(id=str(github_user.id), login=github_user.login, role=role)
