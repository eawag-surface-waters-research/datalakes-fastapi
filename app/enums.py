from enum import StrEnum


class Role(StrEnum):
  user = "user"
  owner = "owner"


class DatasetStatus(StrEnum):
  published = "published"
  draft = "draft"


class DatasetSort(StrEnum):
  title = "title"
  recent = "recent"
  downloads = "downloads"


class DatasetKind(StrEnum):
  data = "data"
  link = "link"


class FeatureType(StrEnum):
  time_series = "timeSeries"
  time_series_profile = "timeSeriesProfile"
  profile = "profile"


class VariableRole(StrEnum):
  time = "time"
  coordinate = "coordinate"
  data = "data"
  flag = "flag"


class VocabularyName(StrEnum):
  parameters = "parameters"
  organisations = "organisations"
  persons = "persons"
  licenses = "licenses"
  site_types = "site_types"
  feature_types = "feature_types"
  variable_roles = "variable_roles"


class IssueCategory(StrEnum):
  problem = "problem"
  event = "event"


class IssueState(StrEnum):
  open = "open"
  resolved = "resolved"


class SourceBackend(StrEnum):
  s3 = "s3"
  switchdrive = "switchdrive"


class JobType(StrEnum):
  fetch = "fetch"
  sync = "sync"
  rebuild = "rebuild"
  export = "export"
  cleanup = "cleanup"  # deletes what's no longer needed: old jobs, expired exports
  dataset_cleanup = "dataset_cleanup"  # deletes the files of a deleted dataset
  repository_list = "repository_list"  # lists the files of a dataset's git repository
  attachment_pull = "attachment_pull"  # copies a dataset's new and changed attachments from its git repository
  test = "test"


class JobStatus(StrEnum):
  queued = "queued"
  running = "running"
  succeeded = "succeeded"
  failed = "failed"
  cancelled = "cancelled"


class FileStatus(StrEnum):
  new = "new"
  ok = "ok"
  failed = "failed"
  ignored = "ignored"


class AttachmentStatus(StrEnum):
  pending = "pending"
  ok = "ok"
  missing = "missing"


class DataFormat(StrEnum):
  json = "json"
  binary = "binary"
  csv = "csv"


class ExportStatus(StrEnum):
  queued = "queued"
  running = "running"
  ready = "ready"
  failed = "failed"
  expired = "expired"


class RegenerateRunStatus(StrEnum):
  running = "running"
  finished = "finished"
  stopped = "stopped"
