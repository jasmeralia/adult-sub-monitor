"""One-off silent backfill of ManyVids store videos missing from seen_items.

Run inside the app's container, alongside the running service:

    python -m adult_sub_monitor.backfill [--creator NAME] [--dry-run] [--keep-going]

Each creator gets one full store scan. Older videos not yet stored are inserted
with their prices and a first price observation, and never notified. See the
"Silent ManyVids backfill" section of docs/DESIGN.md.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import random
from collections.abc import Sequence
from pathlib import Path

from adult_sub_monitor.browser import BrowserManager
from adult_sub_monitor.config import load_config
from adult_sub_monitor.db import Database
from adult_sub_monitor.main import _build_active_sites
from adult_sub_monitor.models import AppConfig, ManyVidsScrapingConfig, SiteConfig
from adult_sub_monitor.sites.manyvids import BackfillSummary, ManyVidsSite

logger = logging.getLogger(__name__)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m adult_sub_monitor.backfill",
        description=(
            "Silently store ManyVids store videos missing from the database, "
            "with prices, without sending Discord notifications."
        ),
    )
    parser.add_argument(
        "--creator",
        help="Only this configured creator (its creator_name or creator_id).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and report per-creator counts; write nothing.",
    )
    parser.add_argument(
        "--keep-going",
        action="store_true",
        help="Continue with the next creator after a failed scan.",
    )
    return parser.parse_args(argv)


def select_creator_sites(
    config: AppConfig, creator: str | None
) -> list[tuple[SiteConfig, ManyVidsSite]]:
    sites = [
        (site_config, site)
        for site_config, site in _build_active_sites(config)
        if isinstance(site, ManyVidsSite)
    ]
    if creator is None:
        return sites
    wanted = creator.strip().lower()
    selected = [
        (site_config, site)
        for site_config, site in sites
        if wanted in {site.creator.creator_name.lower(), site.creator.creator_id}
    ]
    if not selected:
        raise ValueError(f"No enabled ManyVids creator matches {creator!r}")
    return selected


async def run_backfill(
    sites: list[tuple[SiteConfig, ManyVidsSite]],
    browser_manager: BrowserManager,
    db: Database,
    scraping: ManyVidsScrapingConfig,
    *,
    dry_run: bool,
    keep_going: bool,
) -> list[BackfillSummary]:
    summaries: list[BackfillSummary] = []
    for index, (site_config, site) in enumerate(sites):
        if index:
            delay = random.uniform(
                scraping.delay_between_creators_min,
                scraping.delay_between_creators_max,
            )
            logger.info("Waiting %.1fs before the next creator", delay)
            await asyncio.sleep(delay)
        context = await browser_manager.ensure_authenticated(site, site_config)
        try:
            page = await context.new_page()
            try:
                summary = await site.backfill_unstored(page, db, dry_run=dry_run)
            finally:
                await page.close()
        finally:
            await context.close()
        summaries.append(summary)
        if summary.error and not keep_going:
            remaining = [s.creator.creator_name for _, s in sites[index + 1 :]]
            logger.error(
                "Stopping after %s failed; not attempted: %s",
                site.creator.creator_name,
                ", ".join(remaining) or "none",
            )
            break
    _log_totals(summaries, len(sites), dry_run)
    return summaries


def _log_totals(summaries: list[BackfillSummary], planned: int, dry_run: bool) -> None:
    failed = [s.creator_name for s in summaries if s.error]
    logger.info(
        "Backfill%s done: creators=%s/%s failed=%s found=%s already_stored=%s "
        "%s=%s skipped=%s",
        " (DRY_RUN)" if dry_run else "",
        len(summaries),
        planned,
        ", ".join(failed) or "none",
        sum(s.found for s in summaries),
        sum(s.already_stored for s in summaries),
        "would_insert" if dry_run else "inserted",
        sum(s.new if dry_run else s.inserted for s in summaries),
        sum(s.skipped for s in summaries),
    )


async def main_async(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    config = load_config(Path(os.environ.get("CONFIG_PATH", "/config/config.yaml")))
    logging.basicConfig(level=config.log_level)
    dry_run = bool(args.dry_run) or os.environ.get("DRY_RUN") == "1"
    sites = select_creator_sites(config, args.creator)
    scraping = config.manyvids or ManyVidsScrapingConfig()

    db = Database(config.db_path)
    browser_manager = BrowserManager(
        config.sessions_dir, config.headless, config.user_agent
    )
    await browser_manager.start()
    try:
        summaries = await run_backfill(
            sites,
            browser_manager,
            db,
            scraping,
            dry_run=dry_run,
            keep_going=bool(args.keep_going),
        )
    finally:
        await browser_manager.stop()
        db.conn.close()
    complete = len(summaries) == len(sites) and not any(s.error for s in summaries)
    return 0 if complete else 1


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(main_async(argv))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
