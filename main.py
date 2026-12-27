import signal
import threading

import typer
from rich import print

import app.models  # noqa: F401
from app.config import settings
from app.db import Base, SessionLocal, engine
from app.logger import logger
from app.repositories.opportunities import list_opportunities as repo_list_opportunities
from app.services.analysis_service import analyze_opportunities
from app.services.export_service import export_new_opportunities_to_excel
from app.services.scrape_service import (
    fetch_afn_details,
    fetch_bidsandtenders_details,
    fetch_canadabuys_details,
    fetch_chiefs_of_ontario_details,
    fetch_merx_details,
    fetch_nationtalk_details,
    fetch_ontario_tenders_details,
    ingest_afn_feed,
    ingest_bidsandtenders_feed,
    ingest_canadabuys_feed,
    ingest_chiefs_of_ontario_feed,
    ingest_merx_feed,
    ingest_nationtalk_feed,
    ingest_ontario_tenders_feed,
)
from app.services.source_service import get_all_sources, seed_default_sources
from app.worker import WorkerPool

app = typer.Typer(help="RFP monitoring CLI")


@app.command()
def info() -> None:
    """Show current application configuration."""
    settings.ensure_directories()

    print("[bold green]RFP Monitor[/bold green]")
    print(f"Environment: {settings.app_env}")
    print(f"Database: {settings.database_url}")
    print(f"OpenAI model: {settings.openai_model}")
    print(f"Data dir: {settings.data_dir}")
    print(f"Raw dir: {settings.raw_dir}")
    print(f"Parsed dir: {settings.parsed_dir}")
    print(f"Export dir: {settings.export_dir}")
    print(f"Log dir: {settings.log_dir}")

    logger.info("Displayed application info.")


@app.command()
def init() -> None:
    """Initialize local project directories."""
    settings.ensure_directories()
    logger.info("Project directories initialized.")
    print("[green]Directories initialized successfully.[/green]")


@app.command("worker")
def worker(threads: int = typer.Option(settings.worker_threads, min=1, max=32)) -> None:
    """Run queued jobs until stopped. Start as many of these processes as the server can take."""
    Base.metadata.create_all(bind=engine)
    stopping = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stopping.set())

    pool = WorkerPool(SessionLocal, threads=threads)
    pool.start()
    print(f"[green]Worker running with {threads} threads. Press Ctrl+C to stop.[/green]")
    stopping.wait()
    print("Stopping: running jobs go back to the queue after their current posting.")
    pool.stop()


@app.command("init-db")
def init_db() -> None:
    """Create database tables."""
    logger.info("Creating database tables...")
    Base.metadata.create_all(bind=engine)
    logger.info("Database tables created successfully.")
    print("[green]Database initialized successfully.[/green]")


@app.command("seed-sources")
def seed_sources() -> None:
    """Insert default procurement sources."""
    with SessionLocal() as db:
        results = seed_default_sources(db)

    print("[bold green]Seed results[/bold green]")
    for source_name, created in results:
        status = "created" if created else "already existed"
        print(f"- {source_name}: {status}")

    logger.info("Default sources seeded successfully.")


@app.command("list-sources")
def list_sources() -> None:
    """List all registered sources."""
    with SessionLocal() as db:
        sources = get_all_sources(db)

    if not sources:
        print("[yellow]No sources found.[/yellow]")
        return

    print("[bold green]Registered sources[/bold green]")
    for source in sources:
        print(
            f"- id={source.id} | name={source.name} | active={source.is_active} | base_url={source.base_url}"
        )

    logger.info("Listed registered sources.")

@app.command("scrape-canadabuys-feed")
def scrape_canadabuys_feed(limit: int = 50) -> None:
    """Fetch CanadaBuys RSS items and store new opportunities."""
    with SessionLocal() as db:
        results = ingest_canadabuys_feed(db, limit=limit)

    created_count = sum(1 for _, created in results if created)
    existing_count = len(results) - created_count

    print("[bold green]CanadaBuys feed ingestion[/bold green]")
    print(f"Total items processed: {len(results)}")
    print(f"New items: {created_count}")
    print(f"Existing items: {existing_count}")

    logger.info("Completed scrape-canadabuys-feed command.")


@app.command("scrape-merx-feed")
def scrape_merx_feed(limit: int = 50) -> None:
    """Fetch MERX solicitation URLs and store new opportunities."""
    with SessionLocal() as db:
        results = ingest_merx_feed(db, limit=limit)

    created_count = sum(1 for _, created in results if created)
    existing_count = len(results) - created_count

    print("[bold green]MERX feed ingestion[/bold green]")
    print(f"Total items processed: {len(results)}")
    print(f"New items: {created_count}")
    print(f"Existing items: {existing_count}")

    logger.info("Completed scrape-merx-feed command.")

@app.command("scrape-bidsandtenders-feed")
def scrape_bidsandtenders_feed(limit: int = 50) -> None:
    """Fetch Bids & Tenders opportunities and store new ones."""
    with SessionLocal() as db:
        results = ingest_bidsandtenders_feed(db, limit=limit)

    created_count = sum(1 for _, created in results if created)
    existing_count = len(results) - created_count

    print("[bold green]Bids & Tenders feed ingestion[/bold green]")
    print(f"Total items processed: {len(results)}")
    print(f"New items: {created_count}")
    print(f"Existing items: {existing_count}")

    logger.info("Completed scrape-bidsandtenders-feed command.")


@app.command("diagnose-bidsandtenders")
def diagnose_bidsandtenders(rows: int = 5) -> None:
    """Probe Bids & Tenders and save what it answers to data/debug/bidsandtenders/.

    Checks the all-organizations search (the main source), then the
    bids.bidsandtenders.ca portal (the fallback), then one detail page.
    """
    import json

    from app.sources.bidsandtenders import BidsAndTendersConnector

    debug_dir = settings.data_dir / "debug" / "bidsandtenders"
    debug_dir.mkdir(parents=True, exist_ok=True)
    sample_url: str | None = None
    failed = False

    with BidsAndTendersConnector(page_size=max(rows, 1)) as connector:
        print(f"[bold]1. All-organizations search[/bold] {connector.search_url}")
        try:
            url = connector._search_page_url(0, 25)
            response = connector._send("GET", url, headers=connector._html_headers())
            (debug_dir / "search_page_0.html").write_text(response.text, encoding="utf-8")
            connector._check_html_response(response, "all-organizations search")
            records, total = connector._parse_search_html(response.text, str(response.url))
            items = [connector._search_record_to_item(r) for r in records]
            with_org = sum(1 for i in items if i.organization)
            with_close = sum(1 for i in items if i.closing_date)
            status = "[green]OK[/green]" if items and with_org and with_close else "[yellow]CHECK[/yellow]"
            print(
                f"{status} rows={len(items)} total={total} "
                f"with organization={with_org} with closing date={with_close}"
            )
            for item in items[:rows]:
                print(f" - {item.title} | {item.organization} | closes {item.closing_date} | {item.url}")
            if items:
                sample_url = str(items[0].url)
            else:
                failed = True
        except Exception as exc:
            failed = True
            print(f"[red]FAILED[/red] {type(exc).__name__}: {exc}")

        print(f"[bold]2. Fallback portal[/bold] {connector.landing_url}")
        try:
            data = connector._request_search_page(page_num=1, page_size=max(rows, 1))
            tenders = data.get("tenders") or []
            (debug_dir / "portal_page_1.json").write_text(
                json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8"
            )
            print(f"[green]OK[/green] rows={len(tenders)} total={data.get('totalCount')}")
            if not sample_url:
                portal_items = [connector._tender_to_item(t) for t in tenders if isinstance(t, dict)]
                sample_url = next((str(i.url) for i in portal_items if i is not None), None)
        except Exception as exc:
            print(f"[red]FAILED[/red] {type(exc).__name__}: {exc}")

        if sample_url:
            print(f"[bold]3. Detail page[/bold] {sample_url}")
            try:
                html = connector.fetch_notice_html(sample_url)
                (debug_dir / "detail_sample.html").write_text(html, encoding="utf-8")
                print(f"[green]OK[/green] {len(html)} characters")
            except Exception as exc:
                failed = True
                print(f"[red]FAILED[/red] {type(exc).__name__}: {exc}")

    print(f"Raw answers saved in {debug_dir}")
    if failed:
        raise typer.Exit(code=1)


@app.command("scrape-ontario-tenders-feed")
def scrape_ontario_tenders_feed(limit: int = 50) -> None:
    """Fetch Ontario Tenders opportunities and store new ones."""
    with SessionLocal() as db:
        results = ingest_ontario_tenders_feed(db, limit=limit)

    created_count = sum(1 for _, created in results if created)
    existing_count = len(results) - created_count

    print("[bold green]Ontario Tenders feed ingestion[/bold green]")
    print(f"Total items processed: {len(results)}")
    print(f"New items: {created_count}")
    print(f"Existing items: {existing_count}")

    logger.info("Completed scrape-ontario-tenders-feed command.")

@app.command("scrape-nationtalk-feed")
def scrape_nationtalk_feed(limit: int = 50) -> None:
    """Fetch NationTalk tenders and store new opportunities."""
    with SessionLocal() as db:
        results = ingest_nationtalk_feed(db, limit=limit)

    created_count = sum(1 for _, created in results if created)
    existing_count = len(results) - created_count

    print("[bold green]NationTalk feed ingestion[/bold green]")
    print(f"Total items processed: {len(results)}")
    print(f"New items: {created_count}")
    print(f"Existing items: {existing_count}")

    logger.info("Completed scrape-nationtalk-feed command.")

@app.command("list-opportunities")
def list_opportunities(
    source_name: str | None = None,
    status: str | None = None,
    limit: int = 20,
) -> None:
    """List stored opportunities."""
    with SessionLocal() as db:
        source_id = None
        if source_name:
            from app.repositories.sources import get_source_by_name

            source = get_source_by_name(db, source_name)
            if source is None:
                print(f"[red]Source not found:[/red] {source_name}")
                raise typer.Exit(code=1)
            source_id = source.id

        opportunities = repo_list_opportunities(
            db,
            source_id=source_id,
            status=status,
            limit=limit,
        )

    if not opportunities:
        print("[yellow]No opportunities found.[/yellow]")
        return

    print("[bold green]Stored opportunities[/bold green]")
    for opp in opportunities:
        print(
            f"- id={opp.id} | source_id={opp.source_id} | status={opp.status} | "
            f"title={opp.title} | url={opp.url}"
        )

    logger.info("Listed opportunities.")


@app.command("fetch-canadabuys-details")
def fetch_canadabuys_details_command(
    limit: int = 3,
    min_interval_seconds: float = 20.0,
    retry_wait_seconds: float = 45.0,
    retry_error_after_minutes: int = 60,
    retry_blocked_after_minutes: int = 360,
) -> None:
    """Fetch CanadaBuys detail pages very gradually to reduce blocking."""
    with SessionLocal() as db:
        results = fetch_canadabuys_details(
            db,
            limit=limit,
            min_interval_seconds=min_interval_seconds,
            retry_wait_seconds=retry_wait_seconds,
            retry_error_after_minutes=retry_error_after_minutes,
            retry_blocked_after_minutes=retry_blocked_after_minutes,
        )

    updated = sum(1 for _, status in results if status == "updated")
    blocked = sum(1 for _, status in results if status == "blocked")
    errors = sum(1 for _, status in results if status == "error")

    print("[bold green]CanadaBuys detail fetch[/bold green]")
    print(f"Processed: {len(results)}")
    print(f"Min interval seconds: {min_interval_seconds}")
    print(f"Retry wait seconds: {retry_wait_seconds}")
    print(f"Retry detail_error after minutes: {retry_error_after_minutes}")
    print(f"Retry detail_blocked after minutes: {retry_blocked_after_minutes}")
    print(f"Updated: {updated}")
    print(f"Blocked: {blocked}")
    print(f"Errors: {errors}")

    logger.info("Completed fetch-canadabuys-details command.")

@app.command("fetch-merx-details")
def fetch_merx_details_command(limit: int = 10) -> None:
    """Fetch detail pages for discovered MERX opportunities."""
    with SessionLocal() as db:
        results = fetch_merx_details(db, limit=limit)

    updated = sum(1 for _, status in results if status == "updated")
    blocked = sum(1 for _, status in results if status == "blocked")
    errors = sum(1 for _, status in results if status == "error")

    print("[bold green]MERX detail fetch[/bold green]")
    print(f"Processed: {len(results)}")
    print(f"Updated: {updated}")
    print(f"Blocked: {blocked}")
    print(f"Errors: {errors}")

    logger.info("Completed fetch-merx-details command.")

@app.command("analyze-opportunities")
def analyze_opportunities_command(limit: int = 10) -> None:
    """Analyze fetched opportunities with the LLM and store results."""
    with SessionLocal() as db:
        results = analyze_opportunities(db, limit=limit)

    print("[bold green]Opportunity analysis[/bold green]")
    print(f"Processed: {results.processed}")
    print(f"Created analyses: {results.created}")
    print(f"Errors: {results.errors}")

    logger.info("Completed analyze-opportunities command.")

@app.command("fetch-bidsandtenders-details")
def fetch_bidsandtenders_details_command(limit: int = 10) -> None:
    """Fetch detail pages for discovered Bids & Tenders opportunities."""
    with SessionLocal() as db:
        results = fetch_bidsandtenders_details(db, limit=limit)

    updated = sum(1 for _, status in results if status == "updated")
    errors = sum(1 for _, status in results if status == "error")

    print("[bold green]Bids & Tenders detail fetch[/bold green]")
    print(f"Processed: {len(results)}")
    print(f"Updated: {updated}")
    print(f"Errors: {errors}")

    logger.info("Completed fetch-bidsandtenders-details command.")


@app.command("fetch-ontario-tenders-details")
def fetch_ontario_tenders_details_command(limit: int = 10) -> None:
    """Fetch detail pages for discovered Ontario Tenders opportunities."""
    with SessionLocal() as db:
        results = fetch_ontario_tenders_details(db, limit=limit)

    updated = sum(1 for _, status in results if status == "updated")
    errors = sum(1 for _, status in results if status == "error")

    print("[bold green]Ontario Tenders detail fetch[/bold green]")
    print(f"Processed: {len(results)}")
    print(f"Updated: {updated}")
    print(f"Errors: {errors}")

    logger.info("Completed fetch-ontario-tenders-details command.")

@app.command("fetch-nationtalk-details")
def fetch_nationtalk_details_command(limit: int = 20) -> None:
    """Fetch NationTalk tender detail pages and update stored opportunities."""
    with SessionLocal() as db:
        results = fetch_nationtalk_details(db, limit=limit)

    updated_count = sum(1 for _, status in results if status == "updated")
    error_count = sum(1 for _, status in results if status == "error")

    print("[bold green]NationTalk detail fetch[/bold green]")
    print(f"Processed: {len(results)}")
    print(f"Updated: {updated_count}")
    print(f"Errors: {error_count}")

    logger.info("Completed fetch-nationtalk-details command.")

@app.command("scrape-chiefs-of-ontario-feed")
def scrape_chiefs_of_ontario_feed(limit: int = 50, pages: int = 5) -> None:
    """Fetch Chiefs of Ontario updates pages and store RFP-like posts."""
    with SessionLocal() as db:
        results = ingest_chiefs_of_ontario_feed(db, limit=limit, pages=pages)

    created_count = sum(1 for _, created in results if created)
    existing_count = len(results) - created_count

    print("[bold green]Chiefs of Ontario feed ingestion[/bold green]")
    print(f"Pages scanned: {pages}")
    print(f"Total items processed: {len(results)}")
    print(f"New items: {created_count}")
    print(f"Existing items: {existing_count}")

    logger.info("Completed scrape-chiefs-of-ontario-feed command.")


@app.command("fetch-chiefs-of-ontario-details")
def fetch_chiefs_of_ontario_details_command(limit: int = 20) -> None:
    """Fetch Chiefs of Ontario detail pages."""
    with SessionLocal() as db:
        results = fetch_chiefs_of_ontario_details(db, limit=limit)

    updated_count = sum(1 for _, status in results if status == "detail_fetched")
    error_count = sum(1 for _, status in results if status == "detail_error")

    print("[bold green]Chiefs of Ontario detail fetch[/bold green]")
    print(f"Processed: {len(results)}")
    print(f"Updated: {updated_count}")
    print(f"Errors: {error_count}")

    logger.info("Completed fetch-chiefs-of-ontario-details command.")


@app.command("scrape-afn-feed")
def scrape_afn_feed(limit: int = 25) -> None:
    """Fetch recent Assembly of First Nations requests for proposals."""
    with SessionLocal() as db:
        results = ingest_afn_feed(db, limit=limit)

    print("[bold green]Assembly of First Nations feed ingestion[/bold green]")
    print(f"Total items processed: {len(results)}")
    print(f"New items: {sum(1 for _, created in results if created)}")


@app.command("fetch-afn-details")
def fetch_afn_details_command(limit: int = 20) -> None:
    """Fetch the full text of Assembly of First Nations postings."""
    with SessionLocal() as db:
        results = fetch_afn_details(db, limit=limit)

    print("[bold green]Assembly of First Nations detail fetch[/bold green]")
    print(f"Processed: {len(results)}")
    print(f"Updated: {sum(1 for _, status in results if status == 'updated')}")
    print(f"Errors: {sum(1 for _, status in results if status == 'error')}")


@app.command("export-new-opportunities")
def export_new_opportunities_command(days: int = 7) -> None:
    """Export only newly discovered opportunities from the last N days to Excel."""
    with SessionLocal() as db:
        result = export_new_opportunities_to_excel(db, days=days)

    print("[bold green]New opportunities Excel export[/bold green]")
    print(f"Days included: {result.days}")
    print(f"Rows exported: {result.exported_count}")
    print(f"Output file: {result.output_path}")

    logger.info("Completed export-new-opportunities command.")

if __name__ == "__main__":
    app()
