from app.auth import issue_token
from app.enums import Role
from app.schemas import CurrentUser

TEST_PARAMETER_ID = 900  # a parameter that every test database has, for variables whose parameter doesn't matter

TEST_AUTH_SECRET = "test-secret-" + "x" * 64  # set as `AUTH_SECRET` for every test


def auth_headers(role: Role = Role.owner, user_id: str = "1", login: str = "test-owner") -> dict[str, str]:
  """The `Authorization` header of a signed-in user. Owner by default, which is what the `client` fixture sends."""
  token, _ = issue_token(CurrentUser(id=user_id, login=login, role=role))
  return {"Authorization": f"Bearer {token}"}
