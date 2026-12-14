# Access rules per endpoint

## Roles

Sign-in is with GitHub.

| Role       | Who                                                                            | Can                                                                                             |
| ---------- | ------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------- |
| Public     | Anyone without signing in, including people who sign in but aren't in the team | Read everything readable                                                                        |
| User       | A member of the Datalakes GitHub team                                          | Everything public, plus create datasets, sites and collections and modify the ones they created |
| Owner      | A maintainer of the Datalakes GitHub team                                      | Everything a user can, on all datasets, sites and collections, plus the maintenance endpoints   |
| Sync token | Airflow, one token per dataset                                                 | Trigger a sync of that one dataset                                                              |

## Datasets

| Method | Path                     | Public | User  | Owner | Sync token | Notes                                                                                       |
| ------ | ------------------------ | :----: | :---: | :---: | :--------: | ------------------------------------------------------------------------------------------- |
| GET    | `/datasets`              |   ✓    |   ✓   |   ✓   |            | Listing drafts (`status=draft`): owners see all, users see their own, public is not allowed |
| POST   | `/datasets`              |        |   ✓   |   ✓   |            | Whoever creates the dataset becomes its creator                                             |
| GET    | `/datasets/{dataset_id}` |   ✓    |   ✓   |   ✓   |            | Drafts too.                                                                                 |
| PATCH  | `/datasets/{dataset_id}` |        |  own  |   ✓   |            |                                                                                             |
| DELETE | `/datasets/{dataset_id}` |        |  own  |   ✓   |            |                                                                                             |

## Variables

| Method | Path                                             | Public | User  | Owner | Sync token | Notes |
| ------ | ------------------------------------------------ | :----: | :---: | :---: | :--------: | ----- |
| GET    | `/datasets/{dataset_id}/variables`               |   ✓    |   ✓   |   ✓   |            |       |
| PUT    | `/datasets/{dataset_id}/variables`               |        |  own  |   ✓   |            |       |
| POST   | `/datasets/{dataset_id}/variables`               |        |  own  |   ✓   |            |       |
| PATCH  | `/datasets/{dataset_id}/variables/{variable_id}` |        |  own  |   ✓   |            |       |
| DELETE | `/datasets/{dataset_id}/variables/{variable_id}` |        |  own  |   ✓   |            |       |

## Sites

| Method | Path               | Public | User  | Owner | Sync token | Notes |
| ------ | ------------------ | :----: | :---: | :---: | :--------: | ----- |
| GET    | `/sites`           |   ✓    |   ✓   |   ✓   |            |       |
| POST   | `/sites`           |        |   ✓   |   ✓   |            |       |
| GET    | `/sites/{site_id}` |   ✓    |   ✓   |   ✓   |            |       |
| PATCH  | `/sites/{site_id}` |        |  own  |   ✓   |            |       |
| DELETE | `/sites/{site_id}` |        |  own  |   ✓   |            |       |

## Collections

| Method | Path                                                 | Public | User  | Owner | Sync token | Notes                         |
| ------ | ---------------------------------------------------- | :----: | :---: | :---: | :--------: | ----------------------------- |
| GET    | `/collections`                                       |   ✓    |   ✓   |   ✓   |            |                               |
| POST   | `/collections`                                       |        |   ✓   |   ✓   |            |                               |
| GET    | `/collections/{collection_id}`                       |   ✓    |   ✓   |   ✓   |            |                               |
| PATCH  | `/collections/{collection_id}`                       |        |  own  |   ✓   |            |                               |
| DELETE | `/collections/{collection_id}`                       |        |  own  |   ✓   |            |                               |
| PUT    | `/collections/{collection_id}/datasets/{dataset_id}` |        |  own  |   ✓   |            | Own: any dataset can be added |
| DELETE | `/collections/{collection_id}/datasets/{dataset_id}` |        |  own  |   ✓   |            |                               |

## Issues

Nothing implemented yet. To be discussed/brainstormed.

## Vocabularies

| Method | Path                                         | Public | User  | Owner | Sync token | Notes                                            |
| ------ | -------------------------------------------- | :----: | :---: | :---: | :--------: | ------------------------------------------------ |
| GET    | `/vocabularies`                              |   ✓    |   ✓   |   ✓   |            |                                                  |
| GET    | `/vocabularies/{vocabulary_name}`            |   ✓    |   ✓   |   ✓   |            |                                                  |
| POST   | `/vocabularies/{vocabulary_name}`            |        |   ✓   |   ✓   |            | A new dataset may need a new parameter or person |
| PATCH  | `/vocabularies/{vocabulary_name}/{entry_id}` |        |       |   ✓   |            |                                                  |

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
| GET    | `/datasets/{dataset_id}/jobs`    |   ✓    |   ✓   |   ✓   |            |                                                                                         |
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
| POST   | `/datasets/{dataset_id}/bump-version` |        |  own  |   ✓   |            | Not implemented yet                          |
| POST   | `/datasets/{dataset_id}/sync-token`   |        |  own  |   ✓   |            | Creates or replaces the dataset's sync token |

## Sign-in

To be implemented in this step.

| Method | Path                 | Public | User  | Owner | Sync token | Notes                                                                                   |
| ------ | -------------------- | :----: | :---: | :---: | :--------: | --------------------------------------------------------------------------------------- |
| POST   | `/auth/github/token` |   ✓    |   ✓   |   ✓   |            | Exchanges the GitHub sign-in for a Datalakes token. People not in the team get no token |
| GET    | `/auth/me`           |        |   ✓   |   ✓   |            | The signed-in user and their role                                                       |

## Open questions

1. Drafts can be read by ID by anyone, including their data and files. Only listing them is restricted. Is that enough?
2. Job details (`/jobs/{job_id}` and `/datasets/{dataset_id}/jobs`) are public, including errors logs. Should they be limited to users and owners?
3. Users can create the sync token of their own datasets. Should this be owners only?
4. Users can add any dataset to a collection they created, not only their own datasets. Is that okay?
