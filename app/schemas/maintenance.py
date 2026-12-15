from datetime import datetime

from sqlmodel import Field, SQLModel


class SyncTokenBase(SQLModel):
  token_hash: str


class CatalogueVersionBase(SQLModel):
  version: int = Field(default=1, sa_column_kwargs={"server_default": "1"})


class DatasetVersion(SQLModel):
  dataset_id: int = Field(schema_extra={"examples": [123]})
  version: int = Field(ge=1, description="The version after the increase.", schema_extra={"examples": [15]})


class SyncTokenCreated(SQLModel):
  dataset_id: int
  token: str = Field(description="Send it as `Authorization: Bearer <token>` to the sync endpoint. Shown only once.")
  created_at: datetime
