"""
Sign-in with GitHub, and the Datalakes token the API issues afterwards.

GitHub is asked only at sign-in: who the user is and their role in the Datalakes team (a member is a `user`, a maintainer an `owner`).
The API then issues its own token, a JWT signed with `AUTH_SECRET` that holds the user's GitHub ID, login and role.
Clients send it as `Authorization: Bearer <token>`. A role change in GitHub applies at the next sign-in.
"""

import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import httpx
import jwt
from fastapi import Depends
from fastapi.security import OAuth2AuthorizationCodeBearer

from app.database import SessionDep
from app.enums import Role
from app.errors import ApiError, ErrorResponse, not_found
from app.models import Dataset
from app.schemas.auth import CurrentUser

logger = logging.getLogger(__name__)

GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_API_URL = "https://api.github.com"
GITHUB_TIMEOUT = 10  # seconds
GITHUB_SCOPES = {"read:org": "Read your membership of the Datalakes team"}

TOKEN_URL = "/auth/github/token"
TOKEN_ALGORITHM = "HS256"
DEFAULT_TOKEN_TTL = timedelta(hours=12)


class AuthSettingsError(RuntimeError):
  """Sign-in isn't configured, or its configuration is invalid."""


def setting(name: str) -> str:
  value = os.getenv(name, "").strip()
  if not value:
    raise AuthSettingsError(f"Sign-in isn't configured: set {name}")
  return value


def auth_secret() -> str:
  """The key that signs the Datalakes tokens: `AUTH_SECRET`."""
  return setting("AUTH_SECRET")


def token_ttl() -> timedelta:
  """How long a Datalakes token is valid: `AUTH_TOKEN_TTL` in seconds, 12 hours by default."""
  value = os.getenv("AUTH_TOKEN_TTL", "").strip()
  if not value:
    return DEFAULT_TOKEN_TTL

  try:
    seconds = int(value)
  except ValueError:
    raise AuthSettingsError(f"AUTH_TOKEN_TTL must be a whole number of seconds, not {value!r}") from None
  if seconds <= 0:
    raise AuthSettingsError(f"AUTH_TOKEN_TTL must be positive, not {seconds}")

  return timedelta(seconds=seconds)


def redirect_uris() -> set[str]:
  """The redirect URIs a sign-in may come back to: `GITHUB_REDIRECT_URIS`, separated by commas. Empty when not set."""
  return {uri.strip() for uri in os.getenv("GITHUB_REDIRECT_URIS", "").split(",") if uri.strip()}


def github_client_id() -> str | None:
  """The client ID of the GitHub OAuth App, for Swagger's sign-in. `None` when not set."""
  return os.getenv("GITHUB_CLIENT_ID", "").strip() or None


@dataclass(frozen=True)
class GitHubUser:
  id: int
  login: str


def github_unavailable(exc: Exception) -> ApiError:
  logger.exception("GitHub request failed", exc_info=exc)
  return ApiError(502, "github_unavailable", "GitHub couldn't be reached or gave an unexpected answer. Try again later.")


async def exchange_code(code: str, redirect_uri: str) -> str | None:
  """GitHub's access token for a sign-in code, or `None` if GitHub refuses the code (e.g. expired or used already)."""
  data = {
    "client_id": setting("GITHUB_CLIENT_ID"),
    "client_secret": setting("GITHUB_CLIENT_SECRET"),
    "code": code,
    "redirect_uri": redirect_uri,
  }
  try:
    async with httpx.AsyncClient(timeout=GITHUB_TIMEOUT) as client:
      response = await client.post(GITHUB_ACCESS_TOKEN_URL, data=data, headers={"Accept": "application/json"})
      response.raise_for_status()
  except httpx.HTTPError as exc:
    raise github_unavailable(exc) from exc
  # GitHub answers a refused code with 200 and an `error` field instead of the token
  return response.json().get("access_token")


async def github_get(token: str, path: str) -> httpx.Response:
  headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
  try:
    async with httpx.AsyncClient(base_url=GITHUB_API_URL, timeout=GITHUB_TIMEOUT) as client:
      return await client.get(path, headers=headers)
  except httpx.HTTPError as exc:
    raise github_unavailable(exc) from exc


async def fetch_user(token: str) -> GitHubUser:
  """The GitHub user who signed in."""
  response = await github_get(token, "/user")
  try:
    response.raise_for_status()
  except httpx.HTTPError as exc:
    raise github_unavailable(exc) from exc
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
    raise github_unavailable(exc) from exc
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
  """The Datalakes user for a GitHub sign-in code."""
  if redirect_uri not in redirect_uris():
    raise ApiError(422, "invalid_redirect_uri", f"{redirect_uri} isn't an allowed redirect URI for signing in")

  github_token = await exchange_code(code, redirect_uri)
  if github_token is None:
    raise ApiError(401, "github_login_failed", "GitHub didn't accept the sign-in code. It may have expired or been used already: sign in again.")

  github_user = await fetch_user(github_token)
  role = team_role(await fetch_team_membership(github_token, github_user.login))
  if role is None:
    raise ApiError(403, "not_in_team", f"{github_user.login} isn't a member of the Datalakes team on GitHub. Ask an owner to add you.")

  return CurrentUser(id=github_user.id, login=github_user.login, role=role)


# Datalakes tokens


def issue_token(user: CurrentUser) -> tuple[str, int]:
  """A Datalakes token for the user, and the seconds until it expires."""
  ttl = token_ttl()
  now = datetime.now(UTC)
  claims = {"sub": str(user.id), "login": user.login, "role": user.role.value, "iat": now, "exp": now + ttl}
  return jwt.encode(claims, auth_secret(), algorithm=TOKEN_ALGORITHM), int(ttl.total_seconds())


def decode_token(token: str) -> CurrentUser | None:
  """The user a Datalakes token was issued to, or `None` if the token is invalid or has expired."""
  try:
    claims = jwt.decode(token, auth_secret(), algorithms=[TOKEN_ALGORITHM], options={"require": ["sub", "exp"]})
    return CurrentUser(id=int(claims["sub"]), login=claims["login"], role=claims["role"])
  except jwt.InvalidTokenError, KeyError, ValueError:  # ValueError includes a claim that doesn't fit `CurrentUser`
    return None


# Dependencies

oauth2_scheme = OAuth2AuthorizationCodeBearer(
  authorizationUrl=GITHUB_AUTHORIZE_URL,
  tokenUrl=TOKEN_URL,
  scopes=GITHUB_SCOPES,
  scheme_name="GitHub",
  description="Sign in with GitHub as a member of the Datalakes team.",
  auto_error=False,  # endpoints decide themselves whether a sign-in is needed
)


async def optional_user(token: Annotated[str | None, Depends(oauth2_scheme)]) -> CurrentUser | None:
  """The signed-in user, or `None` without a token. An invalid or expired token is an error, so clients learn to sign in again."""
  if token is None:
    return None
  user = decode_token(token)
  if user is None:
    raise ApiError(401, "invalid_token", "The token is invalid or has expired. Sign in again.", headers={"WWW-Authenticate": "Bearer"})
  return user


OptionalUserDep = Annotated[CurrentUser | None, Depends(optional_user)]


async def current_user(user: OptionalUserDep) -> CurrentUser:
  """The signed-in user. Without a token: 401."""
  if user is None:
    raise ApiError(401, "not_authenticated", "Sign in to use this endpoint.", headers={"WWW-Authenticate": "Bearer"})
  return user


UserDep = Annotated[CurrentUser, Depends(current_user)]


async def current_owner(user: UserDep) -> CurrentUser:
  """The signed-in user, who must be an owner. A user: 403."""
  if user.role != Role.owner:
    raise ApiError(403, "owner_only", "Only owners (maintainers of the Datalakes team) can do this.")
  return user


OwnerDep = Annotated[CurrentUser, Depends(current_owner)]


async def check_dataset_editor(session: SessionDep, user: CurrentUser, dataset_id: int) -> None:
  """
  Owners may modify every dataset, users only the ones they created.
  """
  if user.role == Role.owner:
    return  # the route itself answers 404 for a dataset that doesn't exist

  dataset = await session.get(Dataset, dataset_id)
  if dataset is None:
    raise not_found("Dataset", dataset_id)
  if dataset.created_by != user.id:
    raise ApiError(403, "not_dataset_creator", f"Only the creator of dataset {dataset_id} and owners can modify it.")


async def dataset_editor(dataset_id: int, session: SessionDep, user: UserDep) -> CurrentUser:
  """The signed-in user, who must be the creator of the dataset in the path, or an owner."""
  await check_dataset_editor(session, user, dataset_id)
  return user


# For the routes: `dependencies=REQUIRE_USER` and `responses={**USER_RESPONSES, ...}`, the same for owners, and for the creator of
# the dataset in the path or an owner (`REQUIRE_EDITOR`, `EDITOR_RESPONSES`).
REQUIRE_USER = [Depends(current_user)]
REQUIRE_OWNER = [Depends(current_owner)]
REQUIRE_EDITOR = [Depends(dataset_editor)]

NOT_SIGNED_IN: dict[str, Any] = {
  "model": ErrorResponse,
  "description": "Not signed in (`not_authenticated`), or the token is invalid or has expired (`invalid_token`).",
}
USER_RESPONSES: dict[int | str, dict[str, Any]] = {401: NOT_SIGNED_IN}
OWNER_RESPONSES: dict[int | str, dict[str, Any]] = {
  401: NOT_SIGNED_IN,
  403: {"model": ErrorResponse, "description": "Signed in, but not an owner (`owner_only`)."},
}
EDITOR_RESPONSES: dict[int | str, dict[str, Any]] = {
  401: NOT_SIGNED_IN,
  403: {"model": ErrorResponse, "description": "Signed in, but neither the dataset's creator nor an owner (`not_dataset_creator`)."},
}
