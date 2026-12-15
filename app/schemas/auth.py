from typing import Literal

from pydantic import BaseModel, Field

from app.enums import Role


class CurrentUser(BaseModel):
  """A signed-in member of the Datalakes team."""

  id: str = Field(min_length=1, description="The user's ID at the sign-in provider.", examples=["583231"])
  login: str = Field(description="The user name at the sign-in provider.", examples=["octocat"])
  role: Role = Field(description="What the user may do: `user` or `owner`.")


class TokenResponse(BaseModel):
  access_token: str = Field(description="The Datalakes token. Send it as `Authorization: Bearer <token>`.")
  token_type: Literal["bearer"] = "bearer"
  expires_in: int = Field(description="Seconds until the token expires. Sign in again afterwards.", examples=[43200])
  user: CurrentUser
