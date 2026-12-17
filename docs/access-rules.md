# Access rules per endpoint

## Roles

Sign-in is with GitHub.

| Role       | Who                                                                            | Can                                                                                                                   |
| ---------- | ------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------- |
| Public     | Anyone without signing in, including people who sign in but aren't in the team | Read everything readable                                                                                              |
| User       | A member of the Datalakes GitHub team                                          | Everything public, plus create draft datasets and modify the ones they created, and add sites and vocabulary entries  |
| Owner      | A maintainer of the Datalakes GitHub team                                      | Everything a user can, on all datasets, plus publishing datasets, editing shared entries, collections and maintenance |
| Sync token | Airflow, one token per dataset                                                 | Trigger a sync of that one dataset, and list its repository and pull its attachments                                  |

## Datasets

| Method | Path                             | Public | User  | Owner | Sync token | Notes                                                                                       |
| ------ | -------------------------------- | :----: | :---: | :---: | :--------: | ------------------------------------------------------------------------------------------- |
| GET    | `/datasets`                      |   ✓    |   ✓   |   ✓   |            | Listing drafts (`status=draft`): owners see all, users see their own, public is not allowed |
| POST   | `/datasets`                      |        |   ✓   |   ✓   |            | Whoever creates the dataset becomes its creator. New datasets are always drafts             |
| GET    | `/datasets/{dataset_id}`         |   ✓    |   ✓   |   ✓   |            | Drafts too.                                                                                 |
| PATCH  | `/datasets/{dataset_id}`         |        |  own  |   ✓   |            | Can't change the status or the creator: see the two endpoints below                         |
| DELETE | `/datasets/{dataset_id}`         |        |  own  |   ✓   |            |                                                                                             |
| PUT    | `/datasets/{dataset_id}/status`  |        |       |   ✓   |            | Publish or unpublish: `{"status": "published"}` or `{"status": "draft"}`                    |
| PUT    | `/datasets/{dataset_id}/creator` |        |       |   ✓   |            | Hand the dataset to another user: `{"created_by": <GitHub user id>}`                        |

## Variables

| Method | Path                                             | Public | User  | Owner | Sync token | Notes |
| ------ | ------------------------------------------------ | :----: | :---: | :---: | :--------: | ----- |
| GET    | `/datasets/{dataset_id}/variables`               |   ✓    |   ✓   |   ✓   |            |       |
| PUT    | `/datasets/{dataset_id}/variables`               |        |  own  |   ✓   |            |       |
| POST   | `/datasets/{dataset_id}/variables`               |        |  own  |   ✓   |            |       |
| PATCH  | `/datasets/{dataset_id}/variables/{variable_id}` |        |  own  |   ✓   |            |       |
| DELETE | `/datasets/{dataset_id}/variables/{variable_id}` |        |  own  |   ✓   |            |       |

## Sites

| Method | Path               | Public | User  | Owner | Sync token | Notes                                   |
| ------ | ------------------ | :----: | :---: | :---: | :--------: | --------------------------------------- |
| GET    | `/sites`           |   ✓    |   ✓   |   ✓   |            |                                         |
| POST   | `/sites`           |        |   ✓   |   ✓   |            | A new dataset may need a new site       |
| GET    | `/sites/{site_id}` |   ✓    |   ✓   |   ✓   |            |                                         |
| PATCH  | `/sites/{site_id}` |        |       |   ✓   |            | Other datasets may already use the site |
| DELETE | `/sites/{site_id}` |        |       |   ✓   |            | Other datasets may already use the site |

## Collections

| Method | Path                                                 | Public | User  | Owner | Sync token | Notes                               |
| ------ | ---------------------------------------------------- | :----: | :---: | :---: | :--------: | ----------------------------------- |
| GET    | `/collections`                                       |   ✓    |   ✓   |   ✓   |            |                                     |
| POST   | `/collections`                                       |        |       |   ✓   |            |                                     |
| GET    | `/collections/{collection_id}`                       |   ✓    |   ✓   |   ✓   |            |                                     |
| PATCH  | `/collections/{collection_id}`                       |        |       |   ✓   |            |                                     |
| DELETE | `/collections/{collection_id}`                       |        |       |   ✓   |            |                                     |
| PUT    | `/collections/{collection_id}/datasets/{dataset_id}` |        |  own  |   ✓   |            | Own: the dataset, in any collection |
| DELETE | `/collections/{collection_id}/datasets/{dataset_id}` |        |  own  |   ✓   |            | Own: the dataset, in any collection |

## Issues

Nothing implemented yet. To be discussed/brainstormed.

## Vocabularies

| Method | Path                                         | Public | User  | Owner | Sync token | Notes                                            |
| ------ | -------------------------------------------- | :----: | :---: | :---: | :--------: | ------------------------------------------------ |
| GET    | `/vocabularies`                              |   ✓    |   ✓   |   ✓   |            |                                                  |
| GET    | `/vocabularies/{vocabulary_name}`            |   ✓    |   ✓   |   ✓   |            |                                                  |
| POST   | `/vocabularies/{vocabulary_name}`            |        |   ✓   |   ✓   |            | A new dataset may need a new parameter or person |
| PATCH  | `/vocabularies/{vocabulary_name}/{entry_id}` |        |       |   ✓   |            | Other datasets may already use the entry         |

## Sources

| Method | Path                            | Public | User  | Owner | Sync token | Notes |
| ------ | ------------------------------- | :----: | :---: | :---: | :--------: | ----- |
| GET    | `/source-types`                 |   ✓    |   ✓   |   ✓   |            |       |
| POST   | `/sources/test`                 |        |   ✓   |   ✓   |            |       |
| GET    | `/datasets/{dataset_id}/source` |   ✓    |   ✓   |   ✓   |            |       |
| PUT    | `/datasets/{dataset_id}/source` |        |  own  |   ✓   |            |       |
| DELETE | `/datasets/{dataset_id}/source` |        |  own  |   ✓   |            |       |

## Syncs and jobs

| Method | Path                             | Public | User  | Owner | Sync token | Notes                                                                                   |
| ------ | -------------------------------- | :----: | :---: | :---: | :--------: | --------------------------------------------------------------------------------------- |
| POST   | `/datasets/{dataset_id}/inspect` |        |  own  |   ✓   |            |                                                                                         |
| POST   | `/datasets/{dataset_id}/fetch`   |        |  own  |   ✓   |            |                                                                                         |
| POST   | `/datasets/{dataset_id}/sync`    |        |  own  |   ✓   |     ✓      | Only that dataset's sync token                                                          |
| POST   | `/datasets/{dataset_id}/rebuild` |        |  own  |   ✓   |            |                                                                                         |
| GET    | `/datasets/{dataset_id}/jobs`    |        |       |   ✓   |            |                                                                                         |
| GET    | `/jobs`                          |        |       |   ✓   |            |                                                                                         |
| POST   | `/jobs/clear-queue`              |        |       |   ✓   |            |                                                                                         |
| GET    | `/jobs/{job_id}`                 |   ✓    |   ✓   |   ✓   |            |                                                                                         |
| POST   | `/jobs/{job_id}/cancel`          |        |  own  |   ✓   |            | Own: jobs of the user's datasets. Jobs without a dataset (cleanup, export): owners only |

## Files and data

| Method | Path                                  | Public | User  | Owner | Sync token | Notes |
| ------ | ------------------------------------- | :----: | :---: | :---: | :--------: | ----- |
| GET    | `/datasets/{dataset_id}/files`        |   ✓    |   ✓   |   ✓   |            |       |
| GET    | `/datasets/{dataset_id}/data`         |   ✓    |   ✓   |   ✓   |            |       |
| GET    | `/datasets/{dataset_id}/latest`       |   ✓    |   ✓   |   ✓   |            |       |
| GET    | `/datasets/{dataset_id}/profiles`     |   ✓    |   ✓   |   ✓   |            |       |
| GET    | `/datasets/{dataset_id}/availability` |   ✓    |   ✓   |   ✓   |            |       |
| GET    | `/availability`                       |   ✓    |   ✓   |   ✓   |            |       |

## Attachments

| Method | Path                                                          | Public | User  | Owner | Sync token | Notes |
| ------ | ------------------------------------------------------------- | :----: | :---: | :---: | :--------: | ----- |
| POST   | `/datasets/{dataset_id}/repository/list`                      |        |  own  |   ✓   |     ✓      |       |
| GET    | `/datasets/{dataset_id}/repository/files`                     |   ✓    |   ✓   |   ✓   |            |       |
| GET    | `/datasets/{dataset_id}/attachments`                          |   ✓    |   ✓   |   ✓   |            |       |
| POST   | `/datasets/{dataset_id}/attachments`                          |        |  own  |   ✓   |            |       |
| DELETE | `/datasets/{dataset_id}/attachments/{attachment_id}`          |        |  own  |   ✓   |            |       |
| GET    | `/datasets/{dataset_id}/attachments/{attachment_id}/download` |   ✓    |   ✓   |   ✓   |            |       |
| POST   | `/datasets/{dataset_id}/attachments/pull`                     |        |  own  |   ✓   |     ✓      |       |

## Exports

| Method | Path                            | Public | User  | Owner | Sync token | Notes                                                        |
| ------ | ------------------------------- | :----: | :---: | :---: | :--------: | ------------------------------------------------------------ |
| POST   | `/exports/estimate`             |   ✓    |   ✓   |   ✓   |            |                                                              |
| POST   | `/exports`                      |   ✓    |   ✓   |   ✓   |            |                                                              |
| GET    | `/exports/{export_id}`          |   ✓    |   ✓   |   ✓   |            |                                                              |
| GET    | `/exports/{export_id}/download` |   ✓    |   ✓   |   ✓   |            |                                                              |
| POST   | `/exports/cleanup`              |        |       |   ✓   |            | Called by an external scheduler. Probably also needs a token |

## Maintenance

| Method | Path                                  | Public | User  | Owner | Sync token | Notes                                        |
| ------ | ------------------------------------- | :----: | :---: | :---: | :--------: | -------------------------------------------- |
| POST   | `/admin/regenerate`                   |        |       |   ✓   |            |                                              |
| GET    | `/admin/regenerate/{run_id}`          |        |       |   ✓   |            |                                              |
| POST   | `/admin/regenerate/{run_id}/stop`     |        |       |   ✓   |            |                                              |
| POST   | `/datasets/{dataset_id}/bump-version` |        |  own  |   ✓   |            |                                              |
| POST   | `/datasets/{dataset_id}/sync-token`   |        |  own  |   ✓   |            | Creates or replaces the dataset's sync token |

## Sign-in

| Method | Path          | Public | User  | Owner | Sync token | Notes                                                                                  |
| ------ | ------------- | :----: | :---: | :---: | :--------: | -------------------------------------------------------------------------------------- |
| POST   | `/auth/token` |   ✓    |   ✓   |   ✓   |            | Exchanges the code of a sign-in for a Datalakes token. People not in the team get none |
| GET    | `/auth/me`    |        |   ✓   |   ✓   |            | The signed-in user and their role                                                      |
