from typing import Annotated

from fastapi import APIRouter, Form

from app import auth
from app.auth import AUTH_RESPONSES, UserDep
from app.errors import ErrorResponse
from app.schemas import CurrentUser, TokenResponse

router = APIRouter(prefix="/auth", tags=["Authentication"])


@router.post(
  "/github/token",
  response_model=TokenResponse,
  summary="Sign in with GitHub",
  responses={
    401: {"model": ErrorResponse, "description": "GitHub didn't accept the sign-in code (`github_login_failed`)."},
    403: {"model": ErrorResponse, "description": "The GitHub user isn't a member of the Datalakes team (`not_in_team`)."},
    422: {"model": ErrorResponse, "description": "The redirect URI isn't allowed (`invalid_redirect_uri`)."},
    502: {"model": ErrorResponse, "description": "GitHub couldn't be reached (`github_unavailable`)."},
  },
)
async def github_token(
  code: Annotated[str, Form(description="The code GitHub sent back to the redirect URI after the sign-in.")],
  redirect_uri: Annotated[str, Form(description="The redirect URI the sign-in was started with.")],
):
  """
  Exchanges the code from a GitHub sign-in for a Datalakes token.

  GitHub is asked who signed in and their role in the Datalakes team: a member is a `user`, a maintainer an `owner`.
  Someone who isn't in the team gets no token. A change in GitHub applies only at the next sign-in.

  **Access:** public.
  """
  user = await auth.sign_in(code, redirect_uri)
  token, expires_in = auth.issue_token(user)
  return TokenResponse(access_token=token, expires_in=expires_in, user=user)


@router.get("/me", response_model=CurrentUser, summary="Get the signed-in user", responses={401: AUTH_RESPONSES[401]})
async def me(user: UserDep):
  """
  The signed-in user and their role, from the token.

  **Access:** user or owner.
  """
  return user
