# HamiCloud API

This is the control plane API for HamiCloud. It is a Python and FastAPI
service. It manages workspaces, services, jobs, secrets, and releases.

## Run it locally

From the repository root, install the package with its dev tools:

```bash
python -m venv .venv
.venv/bin/pip install -e "apps/api[dev]"
```

On Windows, use `.venv\Scripts\pip` instead of `.venv/bin/pip`.

Set the needed values in `.env` (see `.env.example` in the repository
root), run the database migrations, then start the API:

```bash
alembic -c migrations/alembic.ini upgrade head
.venv/bin/uvicorn app.main:app --app-dir apps/api --host 0.0.0.0 --port 8000
```

Check that it is alive:

```bash
curl http://localhost:8000/healthz
```

## Run the tests

The tests need a live PostgreSQL database. Point `DATABASE_URL` and
`DATABASE_URL_SYNC` at a test database, then run:

```bash
pytest apps/api/tests/ -v
ruff check apps/api
cd apps/api && mypy --explicit-package-bases app
```
