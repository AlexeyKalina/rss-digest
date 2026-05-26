from __future__ import annotations

import asyncio
import json
import logging
import sys

import typer

from .config import AppConfig, Secrets
from .feeds import fetch_all
from .pipeline import run_pipeline
from .storage import Storage

app = typer.Typer(no_args_is_help=True, add_completion=False)


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s — %(message)s",
        stream=sys.stderr,
    )


def _load() -> tuple[AppConfig, Secrets]:
    secrets = Secrets()
    config = AppConfig.load(secrets.rss_digest_config)
    return config, secrets


@app.command()
def init_db(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """Initialize the SQLite schema."""
    _setup_logging(verbose)
    _, secrets = _load()
    storage = Storage(secrets.rss_digest_db)
    storage.init_schema()
    storage.close()
    typer.echo(f"Initialized {secrets.rss_digest_db}")


@app.command()
def run(
    dry_run: bool = typer.Option(False, "--dry-run", help="Don't send email; print digest to stdout"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Fetch feeds, filter, and send the digest email."""
    _setup_logging(verbose)
    config, secrets = _load()
    result = run_pipeline(config, secrets, dry_run=dry_run)

    if dry_run:
        sys.stdout.write(result.digest_html)
        sys.stdout.flush()
        typer.echo("\n---", err=True)
        typer.echo(f"Subject: {result.subject}", err=True)
        typer.echo(f"Kept: {result.kept_count}, dropped: {result.dropped_count}", err=True)
        typer.echo(f"Errors: {len(result.errors)}", err=True)
        typer.echo(json.dumps(result.stats, indent=2), err=True)
    else:
        typer.echo(
            f"Done. Sent={result.sent} kept={result.kept_count} "
            f"dropped={result.dropped_count} errors={len(result.errors)}"
        )

    if result.errors and not result.sent and result.kept_count > 0:
        raise typer.Exit(code=1)


@app.command("check-feeds")
def check_feeds(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """Fetch every feed in config.yaml and report health. No LLM, no DB writes."""
    _setup_logging(verbose)
    config, _ = _load()

    feed_list = [(f.name, f.url) for f in config.feeds]
    results = asyncio.run(
        fetch_all(
            feed_list,
            truncate_chars=200,
            concurrency=config.llm.max_concurrent_feeds,
        )
    )

    name_width = max((len(r.feed_name) for r in results), default=20)
    failed = 0
    empty = 0
    for r in results:
        if r.error:
            failed += 1
            typer.echo(f"{r.feed_name:<{name_width}}  FAIL   {r.error}")
            continue
        latest = max(
            (it.published_at for it in r.items if it.published_at),
            default=None,
        )
        latest_str = f"  latest: {latest[:10]}" if latest else "  latest: (no dates)"
        warn = "  (zero items — check feed)" if not r.items else ""
        if not r.items:
            empty += 1
        typer.echo(
            f"{r.feed_name:<{name_width}}  OK     {len(r.items):>3} items{latest_str}{warn}"
        )

    total = len(results)
    typer.echo("---")
    typer.echo(f"{total} feeds, {total - failed} reachable, {failed} failed, {empty} returned zero items")

    if failed > 0:
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
