"""
The Datalakes token and the dependencies that check who may call an endpoint.

Users sign in with a provider (GitHub), which is asked only at sign-in: who the user is and their role.
The API then issues its own token, a JWT signed with `AUTH_SECRET` that holds the user's ID, login and role.
Clients send it as `Authorization: Bearer <token>`. A role change at the provider applies at the next sign-in.
"""

import hashlib
import hmac
import os
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, OAuth2AuthorizationCodeBearer

from app.auth import github as provider
from app.database import SessionDep
from app.enums import Role
from app.errors import ApiError, ErrorResponse, not_found
from app.models import Dataset, SyncToken
from app.schemas.auth import CurrentUser

TOKEN_URL = "/auth/token"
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


async def sign_in(code: str, redirect_uri: str) -> CurrentUser:
  """The Datalakes user for the code of an OAuth sign-in with the provider."""
  return await provider.sign_in(code, redirect_uri)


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
  authorizationUrl=provider.AUTHORIZE_URL,
  tokenUrl=TOKEN_URL,
  scopes=provider.SCOPES,
  scheme_name=provider.NAME,
  description=f"Sign in with {provider.NAME} as a member of the Datalakes team.",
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
    raise ApiError(403, "owner_only", "Only owners can do this.")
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


# Sync tokens: one per dataset, for external callers such as a processing pipeline, which may only trigger a sync of that dataset.
# They're stored hashed (`sync_tokens`). Everywhere else a sync token fails as an invalid Datalakes token.

SYNC_TOKEN_PREFIX = "dl_sync_"

sync_token_scheme = HTTPBearer(
  scheme_name="Sync token",
  description="A dataset's sync token (`dl_sync_…`), from `POST /datasets/{dataset_id}/sync-token`. Only for syncing that dataset.",
  auto_error=False,
)


def hash_sync_token(token: str) -> str:
  """The hash stored for a sync token"""
  return hashlib.sha256(token.encode()).hexdigest()


async def is_sync_token_of(session: SessionDep, dataset_id: int, token: str) -> bool:
  stored = await session.get(SyncToken, dataset_id)
  return stored is not None and hmac.compare_digest(stored.token_hash, hash_sync_token(token))


async def sync_access(
  dataset_id: int,
  session: SessionDep,
  token: Annotated[str | None, Depends(oauth2_scheme)],
  _: Annotated[HTTPAuthorizationCredentials | None, Depends(sync_token_scheme)],  # only so the docs offer the sync token
) -> None:
  """The dataset's sync token, or a signed-in user who is the dataset's creator or an owner."""
  if token is not None and token.startswith(SYNC_TOKEN_PREFIX):
    if not await is_sync_token_of(session, dataset_id, token):
      raise ApiError(403, "invalid_sync_token", f"The token isn't the sync token of dataset {dataset_id}.")
    return

  user = await current_user(await optional_user(token))
  await check_dataset_editor(session, user, dataset_id)


# For the routes: `dependencies=REQUIRE_USER` and `responses={**USER_RESPONSES, ...}`, the same for owners, and for the creator of
# the dataset in the path or an owner (`REQUIRE_EDITOR`, `EDITOR_RESPONSES`).
REQUIRE_USER = [Depends(current_user)]
REQUIRE_OWNER = [Depends(current_owner)]
REQUIRE_EDITOR = [Depends(dataset_editor)]
REQUIRE_SYNC_ACCESS = [Depends(sync_access)]  # the dataset's sync token, its creator or an owner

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
SYNC_RESPONSES: dict[int | str, dict[str, Any]] = {
  401: NOT_SIGNED_IN,
  403: {
    "model": ErrorResponse,
    "description": "Signed in, but neither the dataset's creator nor an owner (`not_dataset_creator`), "
    "or a sync token that isn't this dataset's (`invalid_sync_token`).",
  },
}
