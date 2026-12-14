from typing import Literal

from pydantic import BaseModel, Field

from app.enums import Role


class CurrentUser(BaseModel):
  """A signed-in member of the Datalakes GitHub team."""

  id: int = Field(description="The GitHub user ID.", examples=[583231])
  login: str = Field(description="The GitHub user name.", examples=["octocat"])
  role: Role = Field(description="`user` for a member of the Datalakes team, `owner` for a maintainer.")


class TokenResponse(BaseModel):
  access_token: str = Field(description="The Datalakes token. Send it as `Authorization: Bearer <token>`.")
  token_type: Literal["bearer"] = "bearer"
  expires_in: int = Field(description="Seconds until the token expires. Sign in again afterwards.", examples=[43200])
  user: CurrentUser
