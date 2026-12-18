"""
To add a job type:
1. Add it to `JobType` in `app/enums.py`, with an Alembic migration.
2. Add a module here with a `Handler` subclass.
3. Add the class to `HANDLERS`.
"""

from app.enums import JobType
from app.worker.handlers.attachment_pull import AttachmentPullHandler
from app.worker.handlers.base import Handler, NoParams
from app.worker.handlers.cleanup import CleanupHandler
from app.worker.handlers.dataset_cleanup import DatasetCleanupHandler
from app.worker.handlers.export import ExportHandler
from app.worker.handlers.fetch import FetchHandler
from app.worker.handlers.rebuild import RebuildHandler
from app.worker.handlers.repository_list import RepositoryListHandler
from app.worker.handlers.sync import SyncHandler
from app.worker.handlers.test import TestHandler

HANDLERS: list[type[Handler]] = [
  AttachmentPullHandler,
  CleanupHandler,
  DatasetCleanupHandler,
  ExportHandler,
  FetchHandler,
  RebuildHandler,
  RepositoryListHandler,
  SyncHandler,
  TestHandler,
]
HANDLERS_BY_TYPE: dict[JobType, Handler] = {handler.type: handler() for handler in HANDLERS}

__all__ = [
  "HANDLERS",
  "HANDLERS_BY_TYPE",
  "AttachmentPullHandler",
  "CleanupHandler",
  "DatasetCleanupHandler",
  "ExportHandler",
  "FetchHandler",
  "Handler",
  "NoParams",
  "RebuildHandler",
  "RepositoryListHandler",
  "SyncHandler",
  "TestHandler",
]
