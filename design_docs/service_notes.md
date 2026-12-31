# Service Notes: PEB Service

The goal of this service is to provide instant and highly reliable service while minimizing costs. The system is designed to be **virtually free** for ~100 invocations per month.

## Google Cloud Resources

All resources are hosted in project **`pathway-email-bot-6543`**.

| Resource | Name / Value | Description |
|:---|:---|:---|
| **Pub/Sub Topic** | `email-notifications` | Receives Gmail push notifications |
| **Pub/Sub Subscription** | `process-email-push` | Push subscription, triggers Cloud Run endpoint |
| **Cloud Run Service** | `peb-service` | Consolidated Flask app containing core AI logic and HTTP endpoints (**512Mi memory required**) |
| **Firestore Database** | `pathway` | Stores user attempts, active scenarios, and grading results |
| **Service Account** | `687061619628-compute@developer.gserviceaccount.com` | Default Compute SA used by functions |
| **AI Model** | `gpt-4.1` (OpenAI) | LLM for grading and responses |
| **Secret Manager** | `gmail-client-id`, `gmail-client-secret`, `gmail-refresh-token-bot`, `openai-api-key` | OAuth credentials and API keys |
| **GitHub Pages** | `https://pathway-email-bot.github.io/pebservice/` | Student portal (Vite + TypeScript) |

### Required APIs
- `gmail.googleapis.com` - Read/send emails
- `pubsub.googleapis.com` - Pub/Sub messaging
- `run.googleapis.com` - Cloud Run
- `cloudbuild.googleapis.com` - Build and deploy
- `secretmanager.googleapis.com` - Secret Manager
- `firestore.googleapis.com` - Firestore database

## Service Accounts & IAM

*Last audited: 2026-02-14*

| Service Account | Purpose | Roles | Key / Auth |
|---|---|---|---|
| `peb-deployer@…` | **CI/CD deploy** — deploys Cloud Run and Firestore rules from GitHub Actions | `run.admin`, `artifactregistry.writer`, `iam.serviceAccountUser`, `logging.logWriter`, `pubsub.editor`, `pubsub.subscriber`, `serviceusage.serviceUsageConsumer`, `firebaserules.admin` | `deployer-key.secret.json` / GitHub secret `GCP_DEPLOYER_KEY` |
| `peb-test-runner@…` | **Integration tests** — used by both CI and local dev | `secretmanager.secretAccessor`, `datastore.user`, `datastore.owner`* | `test-runner-key.secret.json` (local) / GitHub secret `GCP_TEST_SA_KEY` (CI) |
| `peb-runtime@…` | **Cloud Run runtime** — identity the service runs as | `secretmanager.secretAccessor`, `datastore.user`, `datastore.owner`* | Automatic (GCP metadata server) |
| `firebase-adminsdk-fbsvc@…` | Firebase Admin SDK agent (**Google-managed, do not modify**) | `firebase.sdkAdminServiceAgent`, `firebaseauth.admin`, `iam.serviceAccountTokenCreator` | — |
| `service-687061619628@gcp-sa-pubsub.iam.gserviceaccount.com` | **Pub/Sub service agent** — invokes `peb-service` Cloud Run service | `run.invoker` on `peb-service` | — (Google-managed) |

\* `datastore.owner` is required because the `pathway` database is a named database (not `(default)`). `datastore.user` alone is insufficient — GCP IAM quirk. See todo.md.

> [!CAUTION]
> The Pub/Sub service agent's `run.invoker` binding can be **silently dropped** when redeploying functions or changing SA roles. If `process_email` stops processing emails, check this binding first.

### Credential Discovery (ADC)

Google client libraries check credentials in order: `GOOGLE_APPLICATION_CREDENTIALS` env var → `gcloud auth application-default login` → GCP metadata server.

| Environment | Identity | How |
|---|---|---|
| **Cloud Run** | `peb-runtime@…` | Metadata server (automatic) |
| **GitHub Actions — deploy** | `peb-deployer@…` | `google-github-actions/auth` sets env var |
| **GitHub Actions — live tests** | `peb-test-runner@…` | `google-github-actions/auth` with `GCP_TEST_SA_KEY` |
| **GitHub Actions — pull requests** | none | `test.yaml` runs only mocked and emulator tests |
| **Local — tests** | `peb-test-runner@…` | `tests/conftest.py` auto-discovers `test-runner-key.secret.json` |

## Firestore Database

**Location**: `us-central` (same region as Cloud Run)
**Database name**: `pathway` (named database, NOT `(default)`)

> **⚠️ Named Database Note**: Using a named database (`pathway`) instead of `(default)` adds IAM
> complexity — `roles/datastore.user` alone is insufficient; `roles/datastore.owner` is also needed.
> This has caused repeated permission issues. Consider migrating to `(default)` if the project
> only ever needs one database (see todo.md).

### Data Structure

```
users/{email}/
  ├── firstName: string                 # student's first name (validated by rules)
  ├── activeScenarioId: string          # currently active scenario
  ├── activeAttemptId: string           # currently active attempt
  └── attempts/{attemptId}/
      ├── scenarioId: string
      ├── status: "pending" | "grading" | "graded"
      ├── startedAt: timestamp
      ├── score: number (null until graded)
      ├── maxScore: number (null until graded)
      └── feedback: string (null until graded)
```

### Setup

**Initial creation** must be done through Firebase Console (gcloud CLI doesn't support first-time database creation):
1. Visit: https://console.firebase.google.com/project/pathway-email-bot-6543/firestore
2. Click "Create Database"
3. Select **Production mode** (for security rules)
4. Choose location: **us-central** (match the Cloud Run region)

### Usage

- **start_scenario**: Creates attempts when user clicks "Start" on a scenario
- **process_email**: Queries active scenario to match incoming emails, updates with grading results
- **Portal**: Displays grading results in drawer after email exchange

### Security Rules

Security rules are defined in `firestore.rules` and enforce:
- A signed-in student with a verified email can read only their own user document and attempts
- The only client write is `firstName` on the student's own user document
- **Name validation**: `firstName` must be a string, 1-100 chars, no `<` or `>`
- Attempts, `system/**`, `mail_log/**` and everything else are written by Cloud Run only (Admin SDK, which bypasses the rules)

Tests live in `tests/rules/` and run in the local Firestore emulator (`cd tests/rules && npm ci && npm test`, needs Java).

Rules are deployed by `.github/workflows/deploy-firestore.yaml` when `firestore.rules` or `firebase.json` changes on `main`; the workflow runs the rules tests first. Manual deploy:
```powershell
npx firebase-tools deploy --only firestore:rules --project pathway-email-bot-6543
```

### Gmail Watch Configuration
The Gmail API uses push notifications via `users.watch()`. The watch expires every 7 days but is **automatically renewed** by `ensure_watch()` in `gmail_client.py`. This uses a Firestore transaction to prevent multiple instances from renewing simultaneously.

- **Watch status**: stored in Firestore at `system/watch_status`
- **Renewal triggers**: `/warmup` endpoint (on page load) and `start_scenario` (on scenario start)
- **Manual renewal**: no longer needed (previously required `setup_watch.py`)

> **Watch Expiry Gap**: If no one uses the service for 7+ days, the watch expires and emails
> sent during the gap generate no Pub/Sub notifications (they sit unprocessed in the inbox).
> When the portal is loaded, `/warmup` renews the watch, but does NOT retroactively process
> missed emails. The backlog is caught up when the **next** email arrives — `process_email`'s
> stored history cursor causes `history.list` to fetch all messages since the last cursor,
> including those from the gap. Google retains history for ~30 days.

### OAuth Consent Screen & Token Expiration
- **Status**: Published to **Production** (as of 2026-02-12)
- **User Type**: External (required for consumer Gmail accounts)
- **Effect**: Refresh tokens no longer expire after 7 days
- **Token validity**: Refresh tokens remain valid indefinitely unless:
  - User explicitly revokes access
  - Token unused for 6 months (won't happen — email watch keeps it active)
  - Bot account password is changed
- **Console**: [OAuth consent screen](https://console.cloud.google.com/apis/credentials/consent?project=pathway-email-bot-6543)

## Secret Management Strategy

**GCP Secret Manager is the source of truth** for all secrets. GitHub Secrets are a shadow copy used only for CI/CD.

### Secrets in GCP Secret Manager
| Secret Name | Format | Description |
|:---|:---|:---|
| `gmail-client-id` | Plain string | OAuth Client ID |
| `gmail-client-secret` | Plain string | OAuth Client Secret |
| `gmail-refresh-token-bot` | **JSON** | OAuth refresh token for pathwayemailbot@gmail.com (permanent, regenerated 2026-02-12) |
| `gmail-refresh-token-test` | **JSON** | OAuth refresh token for michaeltreynolds.test@gmail.com (test account) |
| `openai-api-key` | Plain string | OpenAI API key for AI grading |

> **Secret Format Details**: Refresh token secrets are stored as JSON by `get_token.py`:
> ```json
> {"refresh_token": "1//06...", "generated_at": "2026-...", "role": "bot", "email": "..."}
> ```
> The Cloud Run service (`main.py:get_gmail_service`) parses this JSON to extract `refresh_token`.
> All other secrets are stored as plain strings. All values are `.strip()`'d on read.

### Syncing Secrets

There is no sync script. `scripts/setup_dev.py` pulls what local development needs from Secret Manager, and the GitHub secrets below are set by hand (`gh secret set`).

```powershell
# List all secrets in GCP
gcloud secrets list --project=pathway-email-bot-6543
```

### GitHub Secrets (Shadow Copy)
The workflows use two repository secrets, both service-account keys set by hand with `gh secret set`: `GCP_DEPLOYER_KEY` (`peb-deployer`) and `GCP_TEST_SA_KEY` (`peb-test-runner`). The pull-request workflow (`test.yaml`) uses none.

### Setup Flow & Token Generation
To set up or refresh your credentials:
1. **GCP Setup**: 
   - Enable the APIs listed under "Required APIs" above.
   - Create a **Desktop app** OAuth client to get the Client ID and Secret.
2. **Local Auth**:
   - Run `python scripts/get_token.py --bot` (or `--test`). This opens a browser to authorize the Gmail account and stores the refresh token in Secret Manager.
3. **Set Secrets**:
   - The script stores the token in Secret Manager; nothing needs to be copied to GitHub.

### Infrastructure Deployment
There is no provisioning script yet: the project, APIs, service accounts and Pub/Sub topic were created by hand. The resource tables at the top of this file are the reference (see todo.md, "Write the missing provisioning scripts").
### Actions
- Deployment workflows should use the `google-github-actions/auth` for secure authentication.
- Monitor workflow runs via `gh run list`.

## Deployment

```powershell
# Deploy peb-service (must include --memory=512Mi)
gcloud run deploy peb-service --region=us-central1 --source=service --allow-unauthenticated --min-instances=1 --memory=512Mi --project=pathway-email-bot-6543
```

> **Note**: Default memory (256Mi) causes OOM — the OpenAI SDK + Gmail API + Firebase Admin + Secret Manager require ~300-400 MiB at runtime. Both functions need `--set-secrets` for OPENAI_API_KEY, GMAIL_CLIENT_ID, GMAIL_CLIENT_SECRET, GMAIL_REFRESH_TOKEN (configured in `deploy-service.yaml`).

## Local Development

### Scripts (`scripts/`)

| Script | Purpose |
|---|---|
| `setup_dev.py` | One-stop dev setup: creates venv, installs deps, generates `client_config.secret.json` from SM, downloads test-runner SA key |
| `get_token.py` | Interactive OAuth flow → stores refresh token in Secret Manager (single source of truth) |

### Secret Files
- **Naming Convention**: All files containing secrets must follow the pattern `*.secret.*` (e.g., `client_config.secret.json`, `test-runner-key.secret.json`).
- **Git**: These files are globally ignored by `.gitignore`.
- **OAuth tokens**: Stored exclusively in Secret Manager — no local token files. Use `get_token.py` to regenerate.
- **`client_config.secret.json`**: Generated by `setup_dev.py` from Secret Manager (needed only to run `get_token.py`'s OAuth flow).
- **`test-runner-key.secret.json`**: Generated by `setup_dev.py` — downloads the `peb-test-runner` SA key for running tests locally.

## IAM Verification & Troubleshooting

### Check Current IAM Bindings
```bash
# Check who can access a secret
gcloud secrets get-iam-policy gmail-client-id
gcloud secrets get-iam-policy gmail-client-secret
gcloud secrets get-iam-policy gmail-refresh-token-bot

# Check what service account a function uses
gcloud run services describe peb-service --region=us-central1 --format="value(template.serviceAccount)"
```

### Common Issues

| Symptom | Cause | Fix |
|---|---|---|
| "Permission denied on secret" | SA lacks `secretmanager.secretAccessor` | Grant role on the specific secret |
| "Secret env var overlaps non-secret env var" | Mixing `--set-env-vars` and secret refs for same var | Delete function and redeploy, or update config |
| "Service account not found" | Wrong project selected | Verify with `gcloud config get-value project` |
| `process_email` stops processing | Pub/Sub agent lost `run.invoker` binding (see CAUTION above) | Re-add the binding on the `process-email` Cloud Run service |

