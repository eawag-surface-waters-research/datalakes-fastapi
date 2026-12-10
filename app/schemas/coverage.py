from datetime import datetime

from sqlmodel import Field, SQLModel

from app.sql import TIMESTAMPTZ


class CoverageBase(SQLModel):
  start: datetime = Field(sa_type=TIMESTAMPTZ)
  end: datetime = Field(sa_type=TIMESTAMPTZ)
