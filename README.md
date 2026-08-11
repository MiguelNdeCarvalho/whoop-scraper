# Whoop Scraper

A Python application that collects WHOOP health data into PostgreSQL with versioned migrations, lossless raw payloads, idempotent upserts, and audited sync runs.

## Features

- OAuth2 authentication with automatic token refresh
- Database-backed token storage (persists across container restarts)
- Fernet encryption for tokens at rest (mandatory in production)
- Scrapes all Whoop API endpoints:
  - User profile and body measurements
  - Physiological cycles (strain data)
  - Recovery scores
  - Sleep data (including naps)
  - Workouts
- Stores data in PostgreSQL with upsert support
- CLI interface for authorization and scraping
- Optional persistent Supercronic scheduler for Docker and Unraid
- Kubernetes CronJob ready

## Installation

### Local Development

```bash
# Clone the repository
git clone https://github.com/mischavandenburg/whoop-scraper.git
cd whoop-scraper

# Install dependencies with uv
uv sync

# Or with mise
mise install
mise exec -- uv sync
```

### Docker

```bash
docker pull ghcr.io/miguelndecarvalho/whoop-scraper:latest
docker run --rm ghcr.io/miguelndecarvalho/whoop-scraper:latest --version
docker run --rm ghcr.io/miguelndecarvalho/whoop-scraper:latest scrape --days 7
```

The image remains a one-shot CLI by default. Tini is PID 1 and reaps child
processes in every mode, while the CLI command and exit behavior stay unchanged.
Setting a cron environment variable alone does not change its mode; persistent
operation requires the explicit `schedule` command.

## Configuration

Environment variables:

| Variable | Required | Description |
|----------|----------|-------------|
| `WHOOP_CLIENT_ID` | Yes | OAuth2 client ID from Whoop Developer Portal |
| `WHOOP_CLIENT_SECRET` | Yes | OAuth2 client secret |
| `WHOOP_DB_HOST` | Yes | PostgreSQL host |
| `WHOOP_DB_PORT` | No | PostgreSQL port (default: 5432) |
| `WHOOP_DB_NAME` | Yes | Database name |
| `WHOOP_DB_USER` | Yes | Database user |
| `WHOOP_DB_PASSWORD` | Yes | Database password |
| `WHOOP_SCRAPE_DAYS` | No | Days of history to scrape (default: 7) |
| `WHOOP_CRON_SCHEDULE` | Scheduler | Five-field cron expression; required only by `schedule` |
| `WHOOP_TIMEZONE` | No | IANA timezone for the scheduler (default: `UTC`) |
| `WHOOP_ACCESS_TOKEN` | No | Initial access token for bootstrap |
| `WHOOP_REFRESH_TOKEN` | No | Initial refresh token for bootstrap |
| `WHOOP_ENCRYPTION_KEY` | Production | Fernet key for encrypting tokens in database |
| `WHOOP_ENVIRONMENT` | No | `local` (default) or `production`; production requires encryption |

## Usage

### Initial Setup

1. Create an application at https://developer.whoop.com/
2. Set redirect URI to `http://localhost:8080/callback`
3. Copy your Client ID and Client Secret

### Database Setup

Initialize PostgreSQL before authorization because OAuth tokens use the same
canonical database backend as the scraper.

```bash
# Print SQL schema
whoop-scraper init-db --print-sql

# Apply every pending versioned migration (safe for a legacy database)
whoop-scraper init-db
```

### Authorization

```bash
# Set credentials
export WHOOP_CLIENT_ID='your-client-id'
export WHOOP_CLIENT_SECRET='your-client-secret'

# Run OAuth flow (opens browser) after init-db
whoop-scraper auth

# Check token status
whoop-scraper auth --status

# Test API connection
whoop-scraper test-api
```

`init-db` records migration versions and SHA-256 checksums in
`whoop_schema_migrations`. It upgrades the legacy schema in place and preserves
existing rows, including old body measurements. Never edit an applied migration;
add a forward migration instead. Back up PostgreSQL before an upgrade. Rollback
of data migrations is by database restore followed by a corrected forward
migration.

### Scraping

```bash
# Scrape last 7 days (default)
whoop-scraper scrape

# Scrape last 30 days (safe to repeat/backfill)
whoop-scraper scrape --days 30

# Explicit historical backfill
whoop-scraper scrape --start-date 2024-01-01 --end-date 2024-12-31
```

Each run is recorded in `whoop_sync_runs`. Endpoints commit independently so a
later outage cannot discard already collected data. Exit code `0` means complete
success, `2` means partial success, and `1` means complete/fatal failure. Body
measurements are append-only and create a snapshot only when metrics or the raw
payload change.

### Persistent scheduling

Start the scheduler explicitly and quote the five-field cron expression:

```bash
docker run --name whoop-scraper --restart unless-stopped \
  -e WHOOP_CRON_SCHEDULE='0 6 * * *' \
  -e WHOOP_TIMEZONE='Europe/Lisbon' \
  --env-file /mnt/user/appdata/whoop-scraper/whoop.env \
  ghcr.io/miguelndecarvalho/whoop-scraper:latest schedule
```

Validate configuration without starting the daemon with `schedule --check`.
`WHOOP_TIMEZONE` must be an IANA name such as `UTC` or `Europe/Lisbon`. Cron is
interpreted in that local timezone; daylight-saving transitions can skip or
repeat local wall-clock times, so use `UTC` where that distinction is unwanted.

The generated crontab always contains exactly one fixed `whoop-scraper scrape`
job. Supercronic's default waits for that job to finish before starting it again
(the image does not enable `-overlapping`). The PostgreSQL session advisory lock
remains the cross-container concurrency defence for manual runs or replicas.
Scheduler and scraper stdout/stderr are not redirected, and are available with:

```bash
docker logs -f whoop-scraper
```

Tini runs as PID 1. In scheduler mode, the Python CLI supervises Supercronic;
on `SIGTERM` it signals Supercronic first to stop new jobs, then forwards the
signal to every current descendant, including an active scrape even though
Supercronic places jobs in separate process groups. The scraper converts
`SIGTERM` to exit status `143`, marks an already-started audit run failed, closes
its clients, and releases the PostgreSQL advisory lock before exiting. Configure
a stop grace period long enough for that cleanup; Docker sends an uncatchable
kill if the grace period expires.

## Unraid / Docker Compose

Copy `unraid.env.example` to a private Unraid appdata path, fill the external
PostgreSQL, OAuth, and encryption values, then deploy the supplied compose file:

```bash
cp unraid.env.example /mnt/user/appdata/whoop-scraper/whoop.env
docker compose --env-file /mnt/user/appdata/whoop-scraper/whoop.env \
  -f compose.unraid.yaml up -d
```

The example selects `command: ["schedule"]`, defaults to `Europe/Lisbon`, uses
`restart: unless-stopped`, and allows 30 minutes for termination cleanup. Compose
fails fast when required database, OAuth, or encryption values are empty. It does
not deploy PostgreSQL or contain real secrets. Keep the populated env file
outside the repository and restrict its permissions.

For a safe manual one-shot/backfill using the same configuration, override the
service command. This creates a separate temporary container; the database lock
serializes it against a scheduled scrape:

```bash
docker compose --env-file /mnt/user/appdata/whoop-scraper/whoop.env \
  -f compose.unraid.yaml run --rm whoop-scraper scrape --days 30
```

## Token Refresh Behavior

The scraper automatically handles token refresh:

1. On startup, loads tokens from database (or env vars for initial bootstrap)
2. Before endpoint collection, checks if the access token is expired (with 5-min buffer)
3. If expired, uses the refresh token once to get new tokens from Whoop
4. New tokens (both access AND refresh) are saved to database
5. This ensures tokens persist across container restarts

WHOOP rotates refresh tokens, so refresh requests are not safe to replay after an
ambiguous transport error or `5xx` response. The scraper stops rather than retrying
the same token for every endpoint. For `refresh_outcome_unknown`, do not replay the
token automatically: first check whether another process stored a newer pair, then
check WHOOP's status. `refresh_invalid_grant` means the stored grant was rejected
and normally requires `whoop-scraper auth` (without `--refresh`) to authorize again.
`refresh_persistence_failed` means WHOOP returned a new pair but local storage failed;
do not use the previously stored refresh token again. Raw OAuth responses and
credentials are never written to logs.

## Token Security

Production (`WHOOP_ENVIRONMENT=production`) refuses to start without encryption for tokens stored in the database:

```bash
# Generate a Fernet encryption key
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

# Set the encryption key
export WHOOP_ENCRYPTION_KEY='your-generated-key'
```

When `WHOOP_ENCRYPTION_KEY` is set:
- Tokens are encrypted with Fernet (AES-128-CBC) before storing in PostgreSQL
- Tokens are decrypted when loaded from the database
- The encryption key should be stored securely (e.g., Azure Key Vault, AWS Secrets Manager)

## Kubernetes Deployment

### CronJob Example

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: whoop-scraper
spec:
  schedule: "0 6 * * *"  # Daily at 6 AM
  jobTemplate:
    spec:
      template:
        spec:
          containers:
          - name: whoop-scraper
            image: ghcr.io/miguelndecarvalho/whoop-scraper:latest
            args: ["scrape", "--days", "7"]
            env:
            - name: WHOOP_CLIENT_ID
              valueFrom:
                secretKeyRef:
                  name: whoop-secrets
                  key: client-id
            - name: WHOOP_CLIENT_SECRET
              valueFrom:
                secretKeyRef:
                  name: whoop-secrets
                  key: client-secret
            - name: WHOOP_ENCRYPTION_KEY
              valueFrom:
                secretKeyRef:
                  name: whoop-secrets
                  key: encryption-key
            - name: WHOOP_DB_HOST
              value: "postgres.database.svc.cluster.local"
            - name: WHOOP_DB_NAME
              value: "whoop"
            - name: WHOOP_DB_USER
              valueFrom:
                secretKeyRef:
                  name: whoop-db-secrets
                  key: username
            - name: WHOOP_DB_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: whoop-db-secrets
                  key: password
          restartPolicy: OnFailure
```

### Initial Token Bootstrap

For the first run in Kubernetes:

1. Run OAuth flow locally to get initial tokens
2. Store tokens in your secrets manager (e.g., Azure Key Vault)
3. Set `WHOOP_ACCESS_TOKEN` and `WHOOP_REFRESH_TOKEN` env vars for initial bootstrap
4. After first successful refresh, tokens are stored in database
5. Subsequent runs use database tokens (env vars only needed for bootstrap)

## Daily operation and recovery

Run `whoop-scraper scrape --days 7` daily in one-shot deployments, or use the
explicit scheduler mode above. The history overlap is intentionally idempotent;
alert on every non-zero one-shot exit code and monitor `docker logs` plus
`whoop_sync_runs` for scheduled runs. Use PostgreSQL-native backups,
for example `pg_dump -Fc`, retain and test them regularly, and restore with
`pg_restore` into a clean database before running `whoop-scraper init-db`.
Backfills use an explicit date interval as shown above.

## Database Schema

The scraper creates these tables:

- `whoop_oauth_tokens` - OAuth tokens (single row; encrypted when `WHOOP_ENCRYPTION_KEY` is configured, as required in production)
- `whoop_user_profile` - User profile information
- `whoop_body_measurement` - Append-only changed body snapshots with local observation time
- `whoop_cycle` - Daily physiological cycles with strain scores
- `whoop_recovery` - Recovery scores, HRV, resting heart rate
- `whoop_sleep` - Sleep sessions with stage breakdowns
- `whoop_workout` - Workout activities with heart rate zones
- `whoop_sync_runs` - Run status, requested interval, endpoint counts, and sanitized errors

Every WHOOP data table stores the complete response object in `raw_payload`
(JSONB). API `created_at`/`updated_at` are stored as `source_created_at` and
`source_updated_at`; local `created_at`/`updated_at` remain ingestion metadata.
Cycle, recovery, sleep, and workout corrections are accepted only when WHOOP's
`updated_at` is strictly newer than the stored source timestamp.

## Development

```bash
# Install dev dependencies
uv sync --all-extras

# Run linting
uv run ruff check .

# Run type checking
uv run mypy src/

# Run tests
uv run pytest
```

## License

MIT
