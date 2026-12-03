# GitHub Actions OIDC Setup

This repo uses a public-safe GitHub Actions model for multiple pipelines:

- one repository
- one workflow file per pipeline
- one GitHub environment per pipeline
- no reusable workflows
- scheduled workflows continue to run from the default branch

## Public GitHub model

Repository-level GitHub variables are shared once for all pipelines:

- `GCP_PROJECT_ID`
- `GCP_PROJECT_NUMBER`
- `GCP_WIF_POOL_ID`
- `GCP_WIF_PROVIDER_ID`
- `BILLING_EXPORT_TABLE` optional, for TTS billing usage reporting

Each pipeline gets one GitHub environment such as `geektime-he` or `eu-startups-en`.

Each environment contains variables:

- `GCP_SERVICE_ACCOUNT_EMAIL`
- `CF_PAGES_PROJECT`
- `CF_KV_NAMESPACE_ID`
- `PODCAST_MAX_RETRY_ATTEMPTS`
- `BILLING_EXPORT_TABLE` when TTS billing usage reporting is enabled

Each environment contains `CLOUDFLARE_API_TOKEN` and its selected audio host's secrets.

- `geektime-he` uses `CLOUDINARY_URL` with the credential for its Cloudinary asset folder.
- Internet Archive pipelines use `IA_ACCESS_KEY` and `IA_SECRET_KEY`.

Optional failure email credentials should also be stored as environment secrets.

The generated workflow file is safe to commit because it contains only expressions such as:

```yaml
environment: geektime-he

with:
  project_id: ${{ vars.GCP_PROJECT_ID }}
  workload_identity_provider: projects/${{ vars.GCP_PROJECT_NUMBER }}/locations/global/workloadIdentityPools/${{ vars.GCP_WIF_POOL_ID }}/providers/${{ vars.GCP_WIF_PROVIDER_ID }}
  service_account: ${{ vars.GCP_SERVICE_ACCOUNT_EMAIL }}

env:
  CF_PAGES_PROJECT: ${{ vars.CF_PAGES_PROJECT }}
  CF_KV_NAMESPACE_ID: ${{ vars.CF_KV_NAMESPACE_ID }}
  PODCAST_MAX_RETRY_ATTEMPTS: ${{ vars.PODCAST_MAX_RETRY_ATTEMPTS }}
  CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}
  CLOUDINARY_URL: ${{ secrets.CLOUDINARY_URL }}
```

Keep account identifiers and credentials in GitHub variables and environment secrets.

## Local setup model

Local runs remain supported with:

- root `.env`
- local Google credentials file through `GOOGLE_APPLICATION_CREDENTIALS`
- per-feed env files under `configs/`
- optional local-only pipeline overlays under `pipelines/*.local.yaml`

If you want to run the setup scripts that talk to GCP directly, keep the real shared Google config locally in ignored `pipelines/shared.yaml`.

Start from [pipelines/shared.example.yaml](/home/omer/repos/articles-rss-to-podcast/pipelines/shared.example.yaml):

```yaml
google:
  project_id: my-gcp-project
  project_number: "123456789012"
  workload_identity_pool_id: github-actions
  workload_identity_provider_id: github-provider
```

That file is for local tooling only. It is not used by committed workflow files.

## Per-pipeline config

Tracked pipeline configs are public-safe. Example:

```yaml
pipeline_id: geektime-he
feed_slug: geektime
feed_env_file: configs/geektime.env

schedule:
  timezone: Asia/Jerusalem
  interval_hours: 2
  window_start: "07:00"
  window_end: "24:00"

github:
  workflow_file: .github/workflows/geektime-he.yml
  branch_ref: refs/heads/main
  environment: geektime-he
```

If local setup needs overrides, add a matching ignored local overlay:

```text
pipelines/geektime-he.local.yaml
```

Example local-only override:

```yaml
google:
  service_account_id: rss-podcast-geektime-he
```

If omitted, the tooling derives a default service account id from the pipeline id.

## Setup flow

1. Authenticate locally:

```bash
gh auth login
gcloud auth login
```

2. Create local-only `pipelines/shared.yaml` if you want to run the GCP setup scripts or the GitHub variable setup helper.
3. Run preflight:

```bash
python -m tools.preflight github --pipeline geektime-he
```

4. Reconcile the shared OIDC pool and provider:

```bash
scripts/setup-gcp-oidc-shared.sh --pipeline geektime-he
```

5. Reconcile the dedicated pipeline service account:

```bash
scripts/setup-gcp-pipeline-sa.sh --pipeline geektime-he
```

6. Reconcile the shared GitHub repository variables and the pipeline environment variables:

```bash
scripts/setup-gh-environment.sh --pipeline geektime-he
```

This helper ensures:

- repository variables: `GCP_PROJECT_ID`, `GCP_PROJECT_NUMBER`, `GCP_WIF_POOL_ID`, `GCP_WIF_PROVIDER_ID`
- GitHub environment `geektime-he`
- environment variables: `GCP_SERVICE_ACCOUNT_EMAIL`, `CF_PAGES_PROJECT`, `CF_KV_NAMESPACE_ID`, `PODCAST_MAX_RETRY_ATTEMPTS`

7. Push the environment secrets from local `.env`:

```bash
scripts/push-gh-secrets.sh --pipeline geektime-he
```

8. Generate the workflow:

```bash
python -m tools.generate_workflow --pipeline geektime-he
```

## Preflight behavior

GitHub-mode preflight now checks:

- `gh` authentication
- repository context
- shared repository variables
- pipeline environment variables
- pipeline environment secrets
- workflow target path and schedule

If local `pipelines/shared.yaml` is present, it also checks the GCP pool, provider, project, and service account state through `gcloud`.

Local-mode preflight still checks:

- `.env`
- local Google credentials file
- local runtime env values
- Python and Node tooling

## Adding a second pipeline

To add `eu-startups-en`:

1. Add `pipelines/eu-startups-en.yaml`.
2. Run `scripts/setup-gh-environment.sh --pipeline eu-startups-en`.
3. Run `scripts/push-gh-secrets.sh --pipeline eu-startups-en`.
4. Generate `.github/workflows/eu-startups-en.yml`.

The repository-level Google variables stay unchanged. No new branch is needed. No new repository is needed.

## Security notes

- Keep `pipelines/shared.yaml` local-only.
- Keep `.env` local-only.
- Do not commit Google credential JSON files.
- Do not commit real workflow files during any temporary migration step if they still embed real values.
- Commit only public-safe workflow files that reference GitHub vars and secrets.
