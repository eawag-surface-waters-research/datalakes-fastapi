from typing import Annotated

from fastapi import APIRouter, Form

from app import auth
from app.auth import USER_RESPONSES, UserDep
from app.errors import ErrorResponse
from app.schemas import CurrentUser, TokenResponse

router = APIRouter(prefix="/auth", tags=["Authentication"])


@router.post(
  "/token",
  response_model=TokenResponse,
  summary="Sign in",
  responses={
    401: {"model": ErrorResponse, "description": "The sign-in provider didn't accept the code (`login_failed`)."},
    403: {"model": ErrorResponse, "description": "The user isn't a member of the Datalakes team (`not_in_team`)."},
    422: {"model": ErrorResponse, "description": "The redirect URI isn't allowed (`invalid_redirect_uri`)."},
    502: {"model": ErrorResponse, "description": "The sign-in provider couldn't be reached (`provider_unavailable`)."},
  },
)
async def token(
  code: Annotated[str, Form(description="The code the sign-in provider sent back to the redirect URI after the sign-in.")],
  redirect_uri: Annotated[str, Form(description="The redirect URI the sign-in was started with.")],
):
  """
  Exchanges the code of a sign-in for a Datalakes token. Swagger's **Authorize** button calls this endpoint by itself.

  The sign-in provider is asked who signed in and whether they're a `user` or an `owner`.
  Someone who isn't in the team gets no token. A change of role applies only at the next sign-in.

  **Access:** public.
  """
  user = await auth.sign_in(code, redirect_uri)
  token, expires_in = auth.issue_token(user)
  return TokenResponse(access_token=token, expires_in=expires_in, user=user)


@router.get("/me", response_model=CurrentUser, summary="Get the signed-in user", responses=USER_RESPONSES)
async def me(user: UserDep):
  """
  The signed-in user and their role, from the token.

  **Access:** user or owner.
  """
  return user
