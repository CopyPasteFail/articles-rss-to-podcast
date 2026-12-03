# RSS -> TTS Podcast

This repo turns an article RSS feed into a podcast feed:

1. Read source RSS entries.
2. Generate MP3 audio with Google Cloud Text-to-Speech.
3. Upload episode audio to the feed's configured host.
4. Write podcast RSS XML into `public/feeds/<slug>.xml`.
5. Deploy `public/` to Cloudflare Pages.

The runtime entrypoint is still `python run_feed.py <feed_slug>`.

## Architectures

### Public GitHub Actions architecture

The public-safe GitHub Actions model is:

- one repo
- one workflow file per pipeline under `.github/workflows/`
- one GitHub environment per pipeline
- scheduled workflows run from the default branch
- no reusable workflows
- no per-pipeline branch
- no per-pipeline repo

Shared Google values live once at the repository level as GitHub repository variables:

- `GCP_PROJECT_ID`
- `GCP_PROJECT_NUMBER`
- `GCP_WIF_POOL_ID`
- `GCP_WIF_PROVIDER_ID`

Each pipeline gets its own GitHub environment, for example `geektime-he` or `eu-startups-en`.

Each environment contains variables:

- `GCP_SERVICE_ACCOUNT_EMAIL`
- `CLOUDFLARE_ACCOUNT_ID`
- `CF_PAGES_PROJECT`
- `CF_KV_NAMESPACE_ID`
- `IA_ID_PREFIX`
- `PODCAST_MAX_RETRY_ATTEMPTS`

Each environment contains `CLOUDFLARE_API_TOKEN` and the secrets for its audio host.

- Geektime uses `CLOUDINARY_URL` in the `geektime-he` environment.
- Internet Archive feeds use `IA_ACCESS_KEY` and `IA_SECRET_KEY`.

If failure email is enabled later, its SMTP or API credentials should also be environment secrets.

Generated workflow files are safe to commit because they reference only GitHub vars and secrets:

- `${{ vars.GCP_PROJECT_ID }}`
- `${{ vars.GCP_PROJECT_NUMBER }}`
- `${{ vars.GCP_WIF_POOL_ID }}`
- `${{ vars.GCP_WIF_PROVIDER_ID }}`
- `${{ vars.GCP_SERVICE_ACCOUNT_EMAIL }}`
- `${{ vars.CF_PAGES_PROJECT }}`
- `${{ vars.CF_KV_NAMESPACE_ID }}`
- `${{ vars.PODCAST_MAX_RETRY_ATTEMPTS }}`
- `${{ secrets.CLOUDFLARE_API_TOKEN }}`
- `${{ secrets.CLOUDINARY_URL }}` for Cloudinary or the two Internet Archive secret references.

### Local architecture

Local mode is still supported and unchanged in spirit:

- root `.env` for local Cloudflare and audio-host credentials
- local Google credentials file referenced by `GOOGLE_APPLICATION_CREDENTIALS`
- per-feed env file under `configs/<feed>.env`
- optional local-only pipeline config overlays under `pipelines/*.local.yaml`
- optional local-only shared Google setup config at `pipelines/shared.yaml`

`pipelines/shared.yaml` is local-only and ignored. It is for setup and preflight tooling that talks to GCP directly through `gcloud`. It is not needed by committed GitHub workflow files.

See [docs/github-actions-oidc.md](/home/omer/repos/articles-rss-to-podcast/docs/github-actions-oidc.md) for the detailed GitHub setup flow.

## Pipeline Configs

Committed pipeline configs are intentionally public-safe and contain only:

- the pipeline id
- the feed slug passed to `run_feed.py`
- the per-feed env file
- the workflow file path
- the branch ref
- the GitHub environment name
- the schedule
- optional failure email routing metadata

Examples:

- [pipelines/geektime-he.yaml](/home/omer/repos/articles-rss-to-podcast/pipelines/geektime-he.yaml)
- [pipelines/example.yaml](/home/omer/repos/articles-rss-to-podcast/pipelines/example.yaml)
- [pipelines/shared.example.yaml](/home/omer/repos/articles-rss-to-podcast/pipelines/shared.example.yaml)

The loader also supports optional local-only overlays:

- `pipelines/<pipeline-id>.local.yaml`
- `pipelines/shared.local.yaml`

Those overlays are merged on top of the tracked file when present.

### Episode audio storage

Set `PODCAST_AUDIO_STORAGE=cloudinary` in a feed's `configs/<feed>.env` to
upload new MP3s to Cloudinary. Set `CLOUDINARY_ASSET_FOLDER` to the folder
assigned to the upload key, or omit it to use the podcast slug. Internet Archive
is the default for feeds without a storage setting.

On a clean runner, the pipeline loads the published feed before adding episodes.
For a WordPress feed, manually run the workflow with `archive_recovery_date`
set to a publication date in `YYYY-MM-DD` format to restore that day's publicly
available Internet Archive MP3s. This run uses the feed's existing `IA_ID_PREFIX`
and publishes the original enclosure URLs without TTS or storage credentials.

## Multiple Pipelines

The intended multi-pipeline model is:

- one shared GCP project
- one shared Workload Identity Pool
- one shared Workload Identity Provider
- one dedicated service account per pipeline
- one GitHub environment per pipeline
- one workflow file per pipeline
- one schedule per pipeline

Example workflow layout:

```text
.github/workflows/
  geektime-he.yml
  eu-startups-en.yml
  whatever-next.yml
```

Adding a second pipeline does not require a new branch or a new repository.

## Quick Start

### Local mode

1. Create a Python environment and install dependencies.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

2. Install the pinned Node dependency for Wrangler.

```bash
npm ci
```

3. Create local `.env`.

```bash
cp .env.example .env
```

4. Create or edit `configs/<feed>.env`.

5. If you want to use the GCP setup tooling locally, create local-only `pipelines/shared.yaml` from [pipelines/shared.example.yaml](/home/omer/repos/articles-rss-to-podcast/pipelines/shared.example.yaml).

6. Run local preflight.

```bash
python -m tools.preflight local --pipeline <pipeline-id>
```

7. Run the feed.

```bash
python run_feed.py <feed_slug>
```

### GitHub Actions mode

1. Authenticate the operator CLIs.

```bash
gh auth login
gcloud auth login
```

2. If you want to run the local GCP setup scripts or the GitHub variable setup helper, create local-only `pipelines/shared.yaml`.

3. Run GitHub-mode preflight.

```bash
python -m tools.preflight github --pipeline <pipeline-id>
```

4. Create or reconcile the shared GCP OIDC resources.

```bash
scripts/setup-gcp-oidc-shared.sh --pipeline <pipeline-id>
```

5. Create or reconcile the dedicated pipeline service account.

```bash
scripts/setup-gcp-pipeline-sa.sh --pipeline <pipeline-id>
```

6. Create or reconcile the shared GitHub repository variables and the pipeline environment variables.

```bash
scripts/setup-gh-environment.sh --pipeline <pipeline-id>
scripts/setup-gh-environment.sh --pipeline <pipeline-id> --dry-run
```

This helper uses local shared Google config plus local `.env` values to ensure:

- repository variables: `GCP_PROJECT_ID`, `GCP_PROJECT_NUMBER`, `GCP_WIF_POOL_ID`, `GCP_WIF_PROVIDER_ID`
- environment creation: `github.environment`
- environment variables: `GCP_SERVICE_ACCOUNT_EMAIL`, `CF_PAGES_PROJECT`, `CF_KV_NAMESPACE_ID`, `PODCAST_MAX_RETRY_ATTEMPTS`

7. Push the pipeline environment secrets from local `.env`.

```bash
scripts/push-gh-secrets.sh --pipeline <pipeline-id>
```

8. Generate exactly one workflow file.

```bash
python -m tools.generate_workflow --pipeline <pipeline-id>
```

9. Commit the pipeline config and generated workflow.


### Optional TTS billing usage reporting

TTS usage reporting reads Google Cloud Billing export data from BigQuery. Audio generation does not require this, but billing usage output needs a configured export table.

For local runs, set these in `.env`:

    GCP_PROJECT_ID=rss-hebrew-podcast-omer
    BILLING_EXPORT_TABLE=rss-hebrew-podcast-omer.billing_export.gcp_billing_export_v1_010406_CE1277_E64516

For GitHub Actions, set `BILLING_EXPORT_TABLE` as a repository variable. `GCP_PROJECT_ID` is already a shared repository variable.

    gh variable set BILLING_EXPORT_TABLE --body "rss-hebrew-podcast-omer.billing_export.gcp_billing_export_v1_010406_CE1277_E64516"

`BILLING_EXPORT_TABLE` is global for the shared GCP project, not per RSS feed.


## Commands

### Preflight

```bash
python -m tools.preflight local --pipeline geektime-he
python -m tools.preflight github --pipeline geektime-he
python -m tools.preflight github --pipeline geektime-he --json
```

Exit codes:

- `0`: all checks passed
- `10`: at least one dependency or variable or secret is missing
- `11`: at least one item is misconfigured
- `64`: invalid invocation or invalid pipeline config

### GitHub secret sync

```bash
scripts/push-gh-secrets.sh --pipeline geektime-he
scripts/push-gh-secrets.sh --pipeline geektime-he --dry-run
```

Behavior:

- reads local `.env`
- reads the selected pipeline config
- uploads environment secrets to the selected GitHub environment
- never uploads Google key material
- prints secret names only, never secret values

### GitHub variable and environment setup

```bash
scripts/setup-gh-environment.sh --pipeline geektime-he
scripts/setup-gh-environment.sh --pipeline geektime-he --dry-run
```

Behavior:

- reads local shared Google config from `pipelines/shared.yaml` or local overlays
- reads local `.env`
- creates or reuses the selected GitHub environment
- sets the shared repository variables used by workflow OIDC auth
- sets the selected pipeline environment variables
- intentionally does not upload secrets

### Shared Google OIDC setup

```bash
scripts/setup-gcp-oidc-shared.sh --pipeline geektime-he
```

Behavior:

- uses local-only shared Google config from `pipelines/shared.yaml`
- creates or reuses one Workload Identity Pool
- creates or updates one shared GitHub OIDC provider
- restricts provider admission to the exact GitHub repository

### Per-pipeline service account setup

```bash
scripts/setup-gcp-pipeline-sa.sh --pipeline geektime-he
```

Behavior:

- uses local-only shared Google config from `pipelines/shared.yaml`
- creates or reuses the pipeline service account
- grants only `roles/serviceusage.serviceUsageConsumer`
- grants `roles/iam.workloadIdentityUser` to the exact workflow file and branch

### Workflow generation

```bash
python -m tools.generate_workflow --pipeline geektime-he
scripts/generate-workflow.py --pipeline geektime-he
```

Behavior:

- loads exactly one selected pipeline config
- sets the GitHub environment on the job
- authenticates to Google with OIDC through `google-github-actions/auth`
- reads shared Google values from repository variables
- reads pipeline-specific values from environment variables and secrets
- generates one public-safe workflow file

### Prebuilt podcast runtime

Scheduled runs can use the dependency-only image built by the **Runtime image**
workflow. It contains Python 3.13, Node 22, FFmpeg/ffprobe, the Python requirements,
and lockfile-installed Wrangler. Code and Google credentials are supplied when the
podcast job runs. Dependencies live outside the checked-out workspace.

The image workflow builds only when its dependency inputs change, or when run
manually. Before publishing to GHCR, it checks runtime imports, tool startup, and a
synthetic MP3 normalization round trip with network access disabled. It uses
Docker directly and uploads no Actions artifacts or persistent Docker build cache.

To promote an image:

1. Build and test it with the Runtime image workflow. Copy its full image digest
   from the job summary.
2. Set `github.runtime_image` in the pipeline YAML to that GHCR reference, ending
   in `@sha256:<digest>`, then regenerate the workflow and review the diff.
3. Run the podcast workflow manually and inspect the result. Restore the previous
   digest to roll back an image update.

For Python or Node base-image updates, update the digest pins in `Dockerfile`
before rebuilding. A manual build alone keeps those pinned base versions.

The podcast job authenticates GHCR pulls with its built-in `GITHUB_TOKEN`, so the
image does not require a separate registry account or a personal access token.
Keep the package linked to this repository so its workflows can pull it.
Configurations without `github.runtime_image` retain the hosted-runner setup.

GitHub currently makes GHCR image storage/bandwidth and standard hosted runners
for public repositories free. Actions artifacts are a separate storage category;
this runtime does not upload them. See [Packages billing](https://docs.github.com/en/billing/concepts/product-billing/github-packages)
and [Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions).

Source fetching happens before Cloudflare state access. Transient source failures
are retried once per endpoint with short timeouts; blocked endpoints are not
retried. The WordPress fallback remains available. Each selected article is
passed to the audio child with `--entry-file`, avoiding another feed request while
preserving full-article extraction. The normal local command stays
`python run_feed.py <feed_slug>`.

## Notes

- Local mode does not require GitHub Actions setup.
- GitHub mode does not store a long-lived Google JSON key in GitHub.
- The committed workflows are safe to keep public because they contain only GitHub expressions, not real values.
- `pipelines/shared.yaml` is intentionally ignored because it can hold real local GCP metadata for setup tooling.
