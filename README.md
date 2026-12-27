# RFP Monitor

Local RFP monitoring pipeline with a Typer CLI and a FastAPI review dashboard.

Sources: CanadaBuys, Merx, Bids & Tenders, Ontario Tenders, NationTalk, Chiefs of Ontario and Assembly of First Nations.
Each source has three steps: ingest the feed, fetch detail pages, and analyze fit with the LLM.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python main.py init-db
python main.py seed-sources
```

Configuration comes from environment variables or a local `.env` file (never commit it):

| Variable | Default | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | `sqlite:///data/rfp_monitor.db` | SQLAlchemy URL (SQLite locally, Postgres in the cloud) |
| `OPENAI_API_KEY` | — | Needed for the `analyze` step |
| `OPENAI_MODEL` | `gpt-4.1-mini` | Model used for fit analysis |
| `RUN_WORKER` | `true` | Run queued jobs inside the web app |
| `WORKER_THREADS` | `3` | Jobs that can run at the same time per process |
| `LOG_LEVEL` | `INFO` | Logs go to the console and `data/logs/app.log` |

## Run the CLI

```bash
python main.py --help
python main.py scrape-bidsandtenders-feed --limit 100
python main.py fetch-bidsandtenders-details --limit 20
```

## Run the Web UI Locally

```bash
uvicorn app.web.main:app --reload
```

Then open [http://127.0.0.1:8000/dashboard](http://127.0.0.1:8000/dashboard).

The web UI is a thin control panel over the same pipeline: it reuses the SQLAlchemy models,
repositories, services, connectors and parsers. When an action fails, the message on the
Sources page names the error and the full traceback is in `data/logs/app.log`. Failed runs
also keep the reason in `scrape_runs.log_summary`.

## Background jobs

The buttons on the Sources page add jobs to a queue in the `jobs` table; background threads
in the web app run them. Several sources run at once, but a source runs one job at a time,
in the order they were queued. Jobs survive a restart: they go back to the queue and
continue with the postings that are left (after about two minutes if the process was killed).

The fit rules live in `app/llm/prompts/system_prompt.txt`. After changing them, change
`PROMPT_VERSION` in `app/services/analysis_service.py`: the Sources page then offers to
re-check the open postings that were analyzed with the older rules.

An analysis stops at the first error that would repeat for every posting (no OpenAI
credits, wrong key, retired model) or after five failures in a row.

To run more jobs at once on your own server, use Postgres and start extra workers. They
share the queue, so any number can run:

```bash
RUN_WORKER=false uvicorn app.web.main:app --host 0.0.0.0 --port 8000
python main.py worker --threads 4   # repeat in as many processes as you want
```

There are seven sources, so more than seven jobs never run at the same time. Use Postgres when
running several processes; SQLite is fine for one.

Render pull request previews use the production database but never run jobs.

## Troubleshooting Bids & Tenders

Bids come from the all-organizations search that bids&tenders publishes on
bidsandtenders.com (`https://opportunities.bidsandtenders.com/bid-opportunities/Embed`,
about a thousand open bids from every buyer). Each row links to the buyer's own site,
which is where "Read details" goes.

If that page fails or its layout changes, the connector falls back to the search on
`bids.bidsandtenders.ca`, which only lists the few buyers without their own site. To see
which step fails, run:

```bash
python main.py diagnose-bidsandtenders
```

It checks the search, the fallback portal and one detail page, prints a few rows, and
saves the raw pages in `data/debug/bidsandtenders/` (send `search_page_0.html` along if
the search rows come back without organization or closing date). A "blocked" error means
the site answered a bot challenge; that happens more often from cloud servers than from a
home connection.

## MERX limits

MERX starts refusing requests (403) after roughly 80 notices in a minute. "Read details"
therefore waits 5 seconds between notices, reads the newest first, skips finds older than
45 days, and stops after two refusals in a row. If the Sources page says the run stopped
early, wait at least an hour before trying again. Notices marked "Blocked by site" need a
MERX account.

## Tests and lint

```bash
pytest -q
ruff check app main.py scripts tests
```

GitHub Actions runs both on every push to `main` and on pull requests.

## Maintenance scripts

One-off scripts live in `scripts/` and run as modules from the project root:

```bash
python -m scripts.migrate_sqlite_to_postgres   # copy local SQLite data into DATABASE_URL
python -m scripts.alter_category_column        # widen opportunities.category on Postgres
```

## Cloud Deployment

The app can run on a cloud platform (Render, Railway, Fly.io) with a managed PostgreSQL
database (e.g. Supabase or Render Postgres).

Containers are ephemeral: a SQLite file inside the container is lost on every deploy, so set
`DATABASE_URL` to a managed Postgres database in production.

### Environment Variables

- `APP_ENV`: `production`
- `DATABASE_URL`: Postgres connection string, e.g.
  `postgresql+psycopg2://postgres:YOUR_PASSWORD@db.supabase.co:5432/postgres`
- `OPENAI_API_KEY`: OpenAI API key for LLM analysis

### Deployment using Docker

The `Dockerfile` runs the FastAPI web UI on `0.0.0.0` and the port in `$PORT` (default 8000).

**Render / Railway Setup:**
1. Connect the GitHub repository to the cloud provider.
2. Select "Docker" as the deployment method.
3. Set the environment variables (including `DATABASE_URL`).
4. The platform builds the image and starts the server with
   `uvicorn app.web.main:app --host 0.0.0.0 --port $PORT`.
