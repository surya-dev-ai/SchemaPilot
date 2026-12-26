"""Safe authentication status returned to the frontend."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class AuthenticatedUser(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str | None = None
    display_name: str | None = None
    roles: list[str]


class AuthSessionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    authenticated: bool
    mode: Literal["off", "demo", "oidc"] = "off"
    user: AuthenticatedUser | None = None
    csrf_token: str | None = None
    can_access_team_workspace: bool = False


class DemoLoginRequest(BaseModel):
    """Credentials for the fixed local demo account. Never used for OIDC."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)