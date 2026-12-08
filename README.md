# Metrics service

A modern Django-based service built for the Ansible Automation Platform (AAP) ecosystem, featuring comprehensive task management, REST APIs, and automated background job processing.

## Features

- **🚀 Modern Django Architecture** - Django 5.2+ with clean app-based structure
- **📊 Automated Task Management** - Feature-enable controlled task groups with automatic routing
- **⚡ Smart Task Routing** - Automatic submission to dispatcherd with no manual intervention
- **🔌 REST API** - Versioned RESTful APIs with OpenAPI documentation
- **🔐 Authentication & Authorization** - Django-Ansible-Base integration with RBAC
- **🐳 Docker Ready** - Multi-container deployment with PostgreSQL
- **🧪 Comprehensive Testing** - Unit and integration tests with coverage reporting
- **📝 API Documentation** - Interactive Swagger/OpenAPI documentation
- **🔧 Metrics Collection** - Integrated metrics-utility for data collection

## Architecture

Architecture documentation lives in [`docs/README.md`](docs/README.md), with
per-domain guides for [core/RBAC](docs/core-rbac.md), the
[task system](docs/task-system.md), [APScheduler](docs/apscheduler.md),
[collectors](docs/collectors.md), [dynamic settings](docs/dynamic-settings.md),
[anonymization](docs/anonymization-and-transmission.md), [dashboard sync](docs/dashboard-sync.md),
[dashboard API](docs/dashboard-reports-api.md), and [data models](docs/data-models.md).
Worker execution uses [dispatcherd](https://github.com/ansible/dispatcherd).

## Quick Start

### Option 1: Docker + dev server (Recommended)

```bash
# Requires a sibling ../metrics-utility checkout.

# Start base containers (postgres, minio)
make compose

# In another terminal — run migrations, start dev server
tools/dev.sh --init

# To exercise the AAP-mounted API paths locally (/api/metrics/v1/)
tools/dev.sh --init --prefix
```

`--prefix` sets `METRICS_SERVICE_URL_PREFIX=/api/metrics/`; omit it to use the
default local `/api/v1/` URLs.

Your service will be available at:

- **Application**: http://localhost:8000
- **API Documentation**: http://localhost:8000/api/docs/
- **Admin Interface**: http://localhost:8000/admin/

### Option 2: Local Development

```bash
# Prerequisites: Python 3.12, PostgreSQL 13+

# Install dependencies (project uses uv)
uv sync --dev

# Configure (optional — for local overrides)
cp settings.local.py.example settings.local.py
# Edit settings.local.py to configure your local development environment.

# Set up database (configure via environment variables if needed)
# See Configuration section below for environment variable options
python manage.py migrate
python manage.py metrics_service init-default-settings
python manage.py metrics_service init-service-id
python manage.py metrics_service init-system-tasks
python manage.py createsuperuser

# Start complete service (Django + dispatcher + scheduler)
python manage.py metrics_service run
```

### Option 3: Local development, with uv and metrics-utility from sources

Edit `pyproject.toml` such that:

```diff
 [tool.uv.sources]
 django-ansible-base = { git = "https://github.com/ansible/django-ansible-base", rev = "devel" }
+metrics-utility = { path = "../metrics-utility", editable = true }
```

```
uv sync
uv run ./manage.py migrate
uv run ./manage.py createsuperuser
uv run ./manage.py metrics_service run
uv run tools/tasks/run_task.py hello_world # debugging individual tasks
```

### Endpoints

```bash
# List all tasks
GET /api/v1/tasks/

# Create a new task
POST /api/v1/tasks/
{
  "name": "Hello World Task",
  "function_name": "hello_world",
  "task_data": {}
}

# Get running tasks
GET /api/v1/tasks/running/

# Retry a failed task
POST /api/v1/tasks/{id}/retry/

# Available task functions
GET /api/v1/tasks/available_functions/
```

### Built-in Task Functions

**System Tasks** (always enabled):

- `cleanup_old_tasks` - Clean up completed/failed tasks
- `hello_world` - Simple test task for dispatcherd integration
**Metrics Collection Tasks** (controlled by `METRICS_COLLECTION`, default: enabled):

- `collect_hourly_metrics` - Collect time-series metrics every hour (collector type via `collector_type` parameter)
- `collect_snapshot_metrics` - Collect daily snapshot metrics (collector type via `collector_type` parameter)
- `daily_metrics_rollup` - Merge hourly collections and create daily rollup summary
- `cleanup_metrics_data` - Clean up old metrics data based on retention policies

**Anonymization and Transmission Tasks** (controlled by `ANONYMIZED_DATA_COLLECTION`, default: enabled, customer opt-out):

- `daily_anonymize_and_prepare` - Anonymize daily rollup and prepare for transmission
- `send_anonymized_to_segment` - Send anonymized metrics to Segment.com

## Background Tasks

The service includes an automated background task system with intelligent routing:

### Unified Service Management

```bash
# Start complete service (init*, then Django + dispatcher + scheduler)
python manage.py metrics_service run

# Start with custom configuration
python manage.py metrics_service run --workers 4

# Individual components
python manage.py runserver 0.0.0.0:8000  # web
python manage.py run_dispatcherd --workers 2  # worker
python manage.py run_task_scheduler  # scheduler
```

### Automatic Task Routing

Tasks are automatically routed based on their properties:

- **Immediate tasks** → Direct to dispatcherd
- **Scheduled tasks** → APScheduler with DateTrigger
- **Recurring tasks** → APScheduler with CronTrigger

No manual intervention required - create a task and it's automatically processed!

### Task Groups & Feature Enablement Settings

These **feature enablement settings** gate scheduled task groups (not platform
feature flags from DAB `AAPFlag` or Controller `feature_flags_service` data):

|enablement setting|default|
|-|-|
|`METRICS_COLLECTION`|true|
|`ANONYMIZED_DATA_COLLECTION`|true|
|`DASHBOARD_COLLECTION`|true|
|`INDIRECT_NODE_COLLECTION`|true|

You can change defaults using `METRICS_SERVICE_FEATURE__` prefixed environment variables.

```sh
# Pause local collectors, rollup, and metrics cleanup (default: true)
METRICS_SERVICE_FEATURE__METRICS_COLLECTION=false

# Disable anonymization and Segment transmission (default: true)
METRICS_SERVICE_FEATURE__ANONYMIZED_DATA_COLLECTION=false
```

Feature enablement settings are resolved at runtime with this precedence (see
[docs/dynamic-settings.md](docs/dynamic-settings.md) for full detail):

1. **DB row** in `dynamic_settings_setting` — always wins when present
2. **Env var** (`METRICS_SERVICE_FEATURE__*`) — merged into `settings.FEATURE` via Dynaconf
3. **Installer attribute** — top-level `FEATURE_<name>_ENABLED` from `settings.yaml`
4. **DAB `AAPFlag`** — platform `FEATURE_<name>_ENABLED` boolean flag
5. **Static default** in `settings.FEATURE` / function `default` argument

`init-default-settings` does not pre-seed enablement values into the database on
fresh install. A `false` DB row is an explicit opt-out that survives upgrades. A
`true` DB row overrides a `false` env resolution when operators intentionally
re-enable a feature. Env var changes require a pod restart; DB/API toggles take
effect at task execution time without restart.

If system tasks are missing `_feature_flag` for metrics collection templates, run `python manage.py metrics_service init-system-tasks` to sync them.


## Development

### Code Quality Tools

```bash
# Format + lint + test in one step (via poe task runner)
uv run poe check

# Or individually
uv run poe format     # ruff format (includes import sorting)
uv run poe lint       # ruff check
uv run poe unit-test  # pytest

# Direct ruff commands
ruff format .
ruff check . --fix

# Type checking (optional, gradual adoption)
mypy .
```

### Pre-commit Hooks

This project uses pre-commit hooks to ensure code quality and automatically sync requirements files:

```bash
# Install pre-commit hooks
pre-commit install

# Run hooks on all files
pre-commit run --all-files

# Run hooks manually
pre-commit run
```

The pre-commit configuration automatically runs:

- `ruff check --fix` — lint and auto-fix
- `ruff-format` — code formatting
- Platform Service Framework validation

### Testing

```bash
# Run all tests
pytest

# Run with coverage
pytest --cov=apps --cov=metrics_service --cov-report=html

# Run specific test categories
pytest -m unit          # Unit tests only
pytest -m integration   # Integration tests only
```

### Database Operations

```bash
# Create migrations
python manage.py makemigrations

# Apply migrations
python manage.py migrate

# Initialize settings table with feature flag defaults
python manage.py metrics_service init-default-settings

# Remove feature flags from settings
python manage.py metrics_service remove-default-settings

# Initialize DAB ServiceID (required after first migration)
python manage.py metrics_service init-service-id

# Initialize system tasks
python manage.py metrics_service init-system-tasks
```

### OpenAPI Schema

The OpenAPI schema files are committed to `tools/openapi-schema/` and must be kept in sync with the codebase. A CI check will fail if the committed schema differs from what the code generates.

These committed files use the local `/api/v1/` paths. The central OpenAPI sync
workflow sets `METRICS_SERVICE_URL_PREFIX=/api/metrics/`, so the published AAP
spec uses `/api/metrics/v1/` paths.

#### Generating the schema

Requires the database to be running:

```bash
bash tools/generate-openapi.sh
```

This will write/update:
- `tools/openapi-schema/openapi.yaml`
- `tools/openapi-schema/openapi.json`

Commit these files along with any API changes.

#### Validating the schema

To validate the committed schema against the OpenAPI 3.0 specification locally:

```bash
make validate-openapi-schema
```

> [!NOTE]
> Schema validation runs automatically in CI on every PR and will block merging if the schema is invalid or out of sync with the code.

## Configuration

Metrics Service uses [Dynaconf](https://www.dynaconf.com/) for settings management, following the [Platform Service Framework](https://github.com/ansible/platform-service-framework).

### Quick Start

**Development Mode** (default):

> [!IMPORTANT]
> The following example assumes those values exported as environment variables,
> to set on the settings.local.py file remove the `METRICS_SERVICE_` prefix.

```bash
# Project
DJANGO_SETTINGS_MODULE=metrics_service.settings
METRICS_SERVICE_MODE=development
METRICS_SERVICE_SECRET_KEY=dev-secret-key-change-in-production
METRICS_SERVICE_DEBUG="true"
METRICS_SERVICE_ALLOWED_HOSTS='["localhost","127.0.0.1","metrics-service","0.0.0.0"]'

# Database
METRICS_SERVICE_DATABASES__default__ENGINE=django.db.backends.postgresql
METRICS_SERVICE_DATABASES__default__HOST=postgres
METRICS_SERVICE_DATABASES__default__PORT=5432
METRICS_SERVICE_DATABASES__default__USER=metrics_service
METRICS_SERVICE_DATABASES__default__PASSWORD=metrics_service
METRICS_SERVICE_DATABASES__default__NAME=metrics_service
METRICS_SERVICE_DATABASES__default__OPTIONS__sslmode=prefer

# Task App
METRICS_SERVICE_FEATURE__ANONYMIZED_DATA_COLLECTION="true"
DISPATCHERD_CONFIG_FILE=/app/apps/settings/dispatcherd.yaml
DISPATCHERD_ENABLED="true"
```

```bash
python manage.py runserver
```

**Production Mode**:

```bash
# Set environment mode and required secrets
export METRICS_SERVICE_MODE=production
export METRICS_SERVICE_SECRET_KEY="your-secure-random-key"
export METRICS_SERVICE_ALLOWED_HOSTS="yourdomain.com,api.yourdomain.com"

# Override defaults as needed
export METRICS_SERVICE_DATABASES__default__HOST=prod-db.example.com
export METRICS_SERVICE_DATABASES__default__PASSWORD=secure-password

python manage.py runserver
```

### PostgreSQL client certificate authentication

Production requires a password for each database (`default` and `awx`) unless
that database has both a non-empty `sslcert` and `sslkey` and an `sslmode` of
`prefer`, `require`, `verify-ca`, or `verify-full`. Configure each database
independently; one can use a password while the other uses certificates. Partial
certificate configuration is rejected even if a password is provided.

Prefer `verify-full` with a trusted server CA: it verifies both the server
certificate and hostname. `require` ensures encryption but does not generally
verify the server's identity. `prefer` is accepted for compatibility with
containerized installer configurations; it tries TLS first, then falls back to
an unencrypted connection if the server does not support TLS. Keep the database
configured for TLS when using client certificates. `disable` and `allow` are
rejected with client certificate configuration. See
[PostgreSQL SSL support](https://www.postgresql.org/docs/current/libpq-ssl.html).

For example, after configuring the database hosts, users, names, and other
required production settings:

```bash
export METRICS_SERVICE_DATABASES__default__PASSWORD=''
export METRICS_SERVICE_DATABASES__default__OPTIONS__sslmode=verify-full
export METRICS_SERVICE_DATABASES__default__OPTIONS__sslrootcert=/etc/metrics/db-certs/ca.crt
export METRICS_SERVICE_DATABASES__default__OPTIONS__sslcert=/etc/metrics/db-certs/metrics.crt
export METRICS_SERVICE_DATABASES__default__OPTIONS__sslkey=/etc/metrics/db-certs/metrics.key

export METRICS_SERVICE_DATABASES__awx__PASSWORD=''
export METRICS_SERVICE_DATABASES__awx__OPTIONS__sslmode=verify-full
export METRICS_SERVICE_DATABASES__awx__OPTIONS__sslrootcert=/etc/metrics/db-certs/ca.crt
export METRICS_SERVICE_DATABASES__awx__OPTIONS__sslcert=/etc/metrics/db-certs/awx.crt
export METRICS_SERVICE_DATABASES__awx__OPTIONS__sslkey=/etc/metrics/db-certs/awx.key
```

Use the exact lowercase option suffixes shown above; uppercase names such as
`OPTIONS__SSLCERT` are rejected because psycopg/libpq parameter names are
case-sensitive. In `settings.local.py`, omit the `METRICS_SERVICE_` prefix.

Mount certificates and keys at those paths in every init, web, dispatcher, and
scheduler container. The runtime user must be able to read them; private keys
must meet [libpq's file permission requirements](https://www.postgresql.org/docs/current/libpq-ssl.html).
The server must also be configured to accept the corresponding client
certificates and database users. Startup validation checks configuration values;
the database connection verifies files, certificate validity, and server policy.
The dispatcher uses the `default` database's TLS options for its pg_notify broker.

`docker-compose.production.yml` includes a password-authenticated PostgreSQL
service, not a TLS-configured server. For external certificate-authenticated
databases, adapt that example's database service/dependencies, password
interpolations, shared environment, and certificate mounts as described in its
comments; exporting certificate variables alone does not configure that server.

### Configuration Methods

Settings are loaded in order of precedence (lowest to highest):

Read Only (overridable)

- `metrics_service/settings.py` - Framework defaults

Editable:

- `apps/settings/defaults.py` - Defaults for the whole project
- `apps/core/settings.py` - Core settings, DAB related settings
- `apps/*/settings.py` - Each app settings in the loading order
- `apps/settings/{mode}.py` - Settings specific to the current `METRICS_SERVICE_MODE`
- `settings.local.py` - For local settings (git ignored)
- `/etc/ansible-automation-platform/metrics_service/` - for prod environment overrides
- `METRICS_SERVICE_` prefixed environment variables

### Common Environment Variables

| Variable                                       | Description                               | Required in Production       |
| ---------------------------------------------- | ----------------------------------------- | ---------------------------- |
| `METRICS_SERVICE_MODE`                         | Environment mode (development/production) | No (defaults to development) |
| `METRICS_SERVICE_SECRET_KEY`                   | Django secret key                         | **Yes**                      |
| `METRICS_SERVICE_DEBUG`                        | Enable debug mode                         | No                           |
| `METRICS_SERVICE_LOG_LEVEL`                    | Logging level (DEBUG/INFO/WARNING/ERROR)  | No (defaults to INFO)        |
| `METRICS_SERVICE_DATABASES__default__HOST`     | Database host                             | **Yes**                      |
| `METRICS_SERVICE_DATABASES__default__PASSWORD` | Database password                         | Unless client certificates are configured |
| `METRICS_SERVICE_DATABASES__awx__PASSWORD` | AWX database password | Unless client certificates are configured |
| `METRICS_SERVICE_DATABASES__<alias>__OPTIONS__sslcert` | Client certificate path (`default` or `awx`) | With client certificate authentication |
| `METRICS_SERVICE_DATABASES__<alias>__OPTIONS__sslkey` | Client private key path | With client certificate authentication |
| `METRICS_SERVICE_DATABASES__<alias>__OPTIONS__sslmode` | TLS mode; prefer `verify-full` | `prefer`, `require`, `verify-ca`, or `verify-full` with client certificates |
| `METRICS_SERVICE_DATABASES__<alias>__OPTIONS__sslrootcert` | Trusted server CA path | Configure for server certificate verification |
| `METRICS_SERVICE_ALLOWED_HOSTS`                | Allowed hosts (comma-separated)           | **Yes** (production)         |

**Note:** Use double underscores (`__`) for nested settings:

```bash
# Nested database configuration
export METRICS_SERVICE_DATABASES__default__HOST=localhost
export METRICS_SERVICE_DATABASES__default__PORT=5432
```

### Logging Configuration

Metrics Service uses a centralized logging system that integrates with Django's logging framework. All log levels are controlled by a single environment variable.

**Setting Log Level:**

```bash
# For development - see all debug messages
export METRICS_SERVICE_LOG_LEVEL=DEBUG

# For production - informational messages only
export METRICS_SERVICE_LOG_LEVEL=INFO

# For troubleshooting - warnings and errors
export METRICS_SERVICE_LOG_LEVEL=WARNING

# For critical issues only
export METRICS_SERVICE_LOG_LEVEL=ERROR
```

**Quick Debug Mode:**

```bash
# Run with debug logging temporarily
METRICS_SERVICE_LOG_LEVEL=DEBUG python manage.py runserver

# Or for the complete service
METRICS_SERVICE_LOG_LEVEL=DEBUG python manage.py metrics_service run
```

**Log Output Format:**

All logs use Django's configured format with timestamps, log levels, request IDs (when applicable), module names, and messages:

```
2025-01-18 10:15:23,456 INFO     [abc123] apps.tasks.cron_scheduler Found new immediate task: Cleanup (ID: 42)
2025-01-18 10:15:24,789 WARNING  [] apps.core.utils Database connection slow: 2.3s
```

To inspect the full settings loading history or debug a specific variable:

```bash
export DJANGO_SETTINGS_MODULE=metrics_service.settings
uv run dynaconf inspect -m debug -f yaml   # full loading history
uv run dynaconf inspect -k VARIABLE_NAME   # single variable
```

## Deployment

### Docker Production

```bash
# Build production image
docker build -t metrics-service .

# Run with production settings
docker run -p 8000:8000 \
  -e METRICS_SERVICE_MODE=production \
  -e METRICS_SERVICE_SECRET_KEY=your-secret-key \
  -e METRICS_SERVICE_DATABASES__default__HOST=your-db-host \
  -e METRICS_SERVICE_DATABASES__default__PASSWORD=your-db-password \
  metrics-service
```

## Contributing

1. Fork the repository
2. Create a feature branch: `git checkout -b feature/my-feature`
3. Make your changes with tests
4. Run the test suite: `uv run pytest`
5. Run code quality checks: `uv run poe check`
6. Submit a pull request

### Development Standards

- **Code Style**: Ruff formatting, 120 character line length
- **Type Hints**: Required for all new code
- **Documentation**: Docstrings for public APIs
- **Testing**: Test coverage for new features
- **Commits**: Clear, concise commit messages

## License

This project is licensed under the Apache License - see the [LICENSE](LICENSE) file for details.

## Support

- **Documentation**: Check the [CLAUDE.md](CLAUDE.md) file for detailed development guidance
- **Issues**: Report bugs and feature requests via GitHub issues
- **API Documentation**: Interactive docs available at `/api/docs/` when running
