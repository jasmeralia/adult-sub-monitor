import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from adult_sub_monitor import backfill
from adult_sub_monitor.db import Database
from adult_sub_monitor.models import (
    AppConfig,
    Item,
    ManyVidsCreator,
    ManyVidsScrapingConfig,
    SiteConfig,
)
from adult_sub_monitor.sites.manyvids import (
    BackfillSummary,
    CreatorResult,
    ManyVidsSite,
    VideoData,
    _split_backfill_candidates,
)
from tests.sites.manyvids_payload import build_store_html, video_spec


def _scraping() -> ManyVidsScrapingConfig:
    return ManyVidsScrapingConfig(
        delay_between_creators_min=0,
        delay_between_creators_max=0,
        delay_between_pages_min=0,
        delay_between_pages_max=0,
        page_timeout=1000,
        max_retries=1,
        retry_backoff_base=0,
    )


def _creator(name: str = "creator_slug", creator_id: str = "100") -> ManyVidsCreator:
    return ManyVidsCreator(
        creator_id=creator_id, creator_name=name, display_name=f"{name} display"
    )


def _site(creator: ManyVidsCreator | None = None) -> ManyVidsSite:
    target = creator or _creator()
    return ManyVidsSite(
        SiteConfig(
            name="manyvids",
            display_name="ManyVids",
            type="manyvids",
            base_url="https://www.manyvids.com",
            creators=[target],
        ),
        _scraping(),
        creator=target,
    )


def _video(video_id: str, video_type: str = "regular", cents: int = 599) -> VideoData:
    return VideoData(
        video_id=video_id,
        title=f"Video {video_id}",
        slug=f"video-{video_id}",
        url=f"https://www.manyvids.com/Video/{video_id}/video-{video_id}",
        video_type=video_type,
        thumbnail_url=f"https://cdn.example/{video_id}.jpg",
        price_regular="5.99",
        duration="02:13",
        price_cents=cents,
        list_price_cents=799,
    )


def _result(videos: list[VideoData], error: str | None = None) -> CreatorResult:
    return CreatorResult("100", "creator_slug", videos, total_pages=1, error=error)


async def _store_known(db: Database, video_id: str, slug: str = "old-slug") -> None:
    await db.mark_seen(
        Item(
            site_name="ManyVids",
            item_id=f"https://www.manyvids.com/Video/{video_id}/{slug}",
            title=f"Known {video_id}",
            url=f"https://www.manyvids.com/Video/{video_id}/{slug}",
            video_id=video_id,
            pricing_model="per_video",
            price_cents=999,
        )
    )


def _count(db: Database, table: str) -> int:
    return int(db.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def test_split_skips_videos_newer_than_the_newest_known_one() -> None:
    videos = [
        _video("900"),
        _video("101"),
        _video("50"),
        _video("950", "mobile"),
        _video("201", "mobile"),
        _video("40", "mobile"),
    ]
    candidates, skipped = _split_backfill_candidates(videos, {"101", "201"})
    assert [v.video_id for v in candidates] == ["50", "40"]
    assert [v.video_id for v in skipped] == ["900", "950"]


def test_split_leaves_a_connection_with_no_known_video_alone() -> None:
    videos = [_video("1"), _video("2"), _video("3", "mobile")]
    candidates, skipped = _split_backfill_candidates(videos, {"1"})
    assert [v.video_id for v in candidates] == ["2"]
    assert [v.video_id for v in skipped] == ["3"]


async def test_backfill_inserts_silently_with_prices(db: Database) -> None:
    await _store_known(db, "101")
    site = _site()
    videos = [_video("101"), _video("50"), _video("40", cents=0)]
    scrape = AsyncMock(return_value=_result(videos))
    with (
        patch.object(site, "scrape_creator_with_retry", scrape),
        patch(
            "adult_sub_monitor.discord.send_video_notification", new=AsyncMock()
        ) as notify,
        patch.object(site, "_fetch_video_details", new=AsyncMock()) as details,
    ):
        summary = await site.backfill_unstored(AsyncMock(), db)

    assert scrape.await_args.kwargs == {"full_scan": True}
    notify.assert_not_awaited()
    details.assert_not_awaited()
    assert summary == BackfillSummary(
        "creator_slug", found=3, already_stored=1, new=2, inserted=2, skipped=0
    )
    rows = db.conn.execute(
        "SELECT video_id, pricing_model, first_price_cents, current_price_cents, "
        "list_price_cents, price_checked_at IS NOT NULL, notified_at, tags, "
        "creator, item_id FROM seen_items WHERE video_id IN ('50', '40') "
        "ORDER BY video_id"
    ).fetchall()
    assert rows == [
        (
            "40",
            "per_video",
            0,
            0,
            799,
            1,
            None,
            "[]",
            "creator_slug display",
            "https://www.manyvids.com/Video/40/video-40",
        ),
        (
            "50",
            "per_video",
            599,
            599,
            799,
            1,
            None,
            "[]",
            "creator_slug display",
            "https://www.manyvids.com/Video/50/video-50",
        ),
    ]
    observations = db.conn.execute(
        "SELECT video_id, price_cents, list_price_cents FROM price_observations "
        "WHERE video_id IN ('50', '40') ORDER BY video_id"
    ).fetchall()
    assert observations == [("40", 0, 799), ("50", 599, 799)]
    assert _count(db, "failed_notifications") == 0
    assert await db.get_pending_retries() == []


async def test_backfill_dedupes_on_video_id_not_url(db: Database) -> None:
    # Stored under an older slug: same video_id, different item_id URL.
    await _store_known(db, "60", slug="renamed-slug")
    await _store_known(db, "101")
    site = _site()
    videos = [_video("101"), _video("60"), _video("50")]
    with patch.object(
        site, "scrape_creator_with_retry", AsyncMock(return_value=_result(videos))
    ):
        summary = await site.backfill_unstored(AsyncMock(), db)

    assert (summary.found, summary.already_stored, summary.inserted) == (3, 2, 1)
    assert _count(db, "seen_items") == 3
    assert (
        db.conn.execute(
            "SELECT COUNT(*) FROM seen_items WHERE video_id = '60'"
        ).fetchone()[0]
        == 1
    )


async def test_backfill_counts_rows_stored_concurrently_as_already_stored(
    db: Database,
) -> None:
    await _store_known(db, "101")
    site = _site()
    videos = [_video("101"), _video("50")]
    with (
        patch.object(
            site, "scrape_creator_with_retry", AsyncMock(return_value=_result(videos))
        ),
        patch.object(db, "insert_backfilled_items", AsyncMock(return_value=0)),
    ):
        summary = await site.backfill_unstored(AsyncMock(), db)
    assert (summary.new, summary.inserted, summary.already_stored) == (1, 0, 2)


async def test_backfill_writes_nothing_when_scan_fails(db: Database) -> None:
    await _store_known(db, "101")
    site = _site()
    failed = _result([], error="Full scan incomplete: 70 of 140 videos")
    scrape = AsyncMock(return_value=failed)
    with patch.object(site, "scrape_creator_with_retry", scrape):
        summary = await site.backfill_unstored(AsyncMock(), db)
    assert summary.error == "Full scan incomplete: 70 of 140 videos"
    assert summary.inserted == 0
    assert _count(db, "seen_items") == 1
    assert _count(db, "price_observations") == 1


async def test_backfill_writes_nothing_for_a_real_partial_scan(db: Database) -> None:
    # Page 1 says 140 videos over 2 pages; page 2 comes back empty, so the
    # full-scan path rejects the scan on every attempt.
    await _store_known(db, "1")
    site = _site()
    page1 = build_store_html(
        [video_spec(str(i)) for i in range(1, 71)], regular_total=140
    )
    empty = build_store_html([], regular_total=140, page=2)
    load = AsyncMock(side_effect=[page1, empty, page1, empty])
    with (
        patch.object(site, "_load_page", load),
        patch("adult_sub_monitor.sites.manyvids.asyncio.sleep", new=AsyncMock()),
    ):
        summary = await site.backfill_unstored(AsyncMock(), db)
    assert summary.error is not None
    assert load.await_count == 4
    assert _count(db, "seen_items") == 1


async def test_backfill_dry_run_writes_nothing(db: Database) -> None:
    await _store_known(db, "101")
    site = _site()
    videos = [_video("101"), _video("50"), _video("40")]
    with patch.object(
        site, "scrape_creator_with_retry", AsyncMock(return_value=_result(videos))
    ):
        summary = await site.backfill_unstored(AsyncMock(), db, dry_run=True)
    assert (summary.new, summary.inserted, summary.already_stored) == (2, 0, 1)
    assert _count(db, "seen_items") == 1
    assert _count(db, "price_observations") == 1


async def test_backfill_leaves_new_uploads_for_the_normal_check(db: Database) -> None:
    await _store_known(db, "101")
    site = _site()
    videos = [_video("900"), _video("101"), _video("50")]
    with patch.object(
        site, "scrape_creator_with_retry", AsyncMock(return_value=_result(videos))
    ):
        summary = await site.backfill_unstored(AsyncMock(), db)
    assert (summary.inserted, summary.skipped) == (1, 1)
    assert await db.get_known_video_ids("ManyVids") == {"101", "50"}


def _config(*creators: ManyVidsCreator) -> AppConfig:
    return AppConfig(
        sites=[
            SiteConfig(
                name="manyvids",
                display_name="ManyVids",
                type="manyvids",
                base_url="https://www.manyvids.com",
                creators=list(creators),
            )
        ],
        manyvids=_scraping(),
    )


def test_select_creator_sites_defaults_to_every_creator() -> None:
    config = _config(_creator("alpha", "1"), _creator("beta", "2"))
    sites = backfill.select_creator_sites(config, None)
    assert [site.creator.creator_name for _, site in sites] == ["alpha", "beta"]


@pytest.mark.parametrize("wanted", ["beta", "BETA", " beta ", "2"])
def test_select_creator_sites_picks_one_creator(wanted: str) -> None:
    config = _config(_creator("alpha", "1"), _creator("beta", "2"))
    sites = backfill.select_creator_sites(config, wanted)
    assert [site.creator.creator_name for _, site in sites] == ["beta"]


def test_select_creator_sites_rejects_unknown_creator() -> None:
    with pytest.raises(ValueError, match="gamma"):
        backfill.select_creator_sites(_config(_creator("alpha", "1")), "gamma")


def _browser_manager() -> MagicMock:
    manager = MagicMock()
    context = AsyncMock()
    context.new_page.return_value = AsyncMock()
    manager.ensure_authenticated = AsyncMock(return_value=context)
    return manager


async def test_run_backfill_runs_only_the_selected_creator(db: Database) -> None:
    config = _config(_creator("alpha", "1"), _creator("beta", "2"))
    sites = backfill.select_creator_sites(config, "beta")
    with patch.object(
        ManyVidsSite,
        "backfill_unstored",
        autospec=True,
        return_value=BackfillSummary("beta", found=3, new=1, inserted=1),
    ) as run_one:
        summaries = await backfill.run_backfill(
            sites,
            _browser_manager(),
            db,
            _scraping(),
            dry_run=False,
            keep_going=False,
        )
    assert [s.creator_name for s in summaries] == ["beta"]
    assert run_one.await_count == 1
    assert run_one.await_args.args[0].creator.creator_name == "beta"


async def test_run_backfill_stops_after_a_failed_creator(db: Database) -> None:
    sites = backfill.select_creator_sites(
        _config(_creator("alpha", "1"), _creator("beta", "2")), None
    )
    failed = BackfillSummary("alpha", error="blocked")
    with patch.object(
        ManyVidsSite, "backfill_unstored", autospec=True, return_value=failed
    ) as run_one:
        summaries = await backfill.run_backfill(
            sites, _browser_manager(), db, _scraping(), dry_run=True, keep_going=False
        )
    assert summaries == [failed]
    assert run_one.await_count == 1


async def test_run_backfill_keep_going_continues_past_failures(db: Database) -> None:
    sites = backfill.select_creator_sites(
        _config(_creator("alpha", "1"), _creator("beta", "2")), None
    )
    with patch.object(
        ManyVidsSite,
        "backfill_unstored",
        autospec=True,
        side_effect=[BackfillSummary("alpha", error="x"), BackfillSummary("beta")],
    ) as run_one:
        summaries = await backfill.run_backfill(
            sites, _browser_manager(), db, _scraping(), dry_run=False, keep_going=True
        )
    assert [s.creator_name for s in summaries] == ["alpha", "beta"]
    assert run_one.await_count == 2


def _write_config(tmp_path: Path) -> Path:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"""
db_path: {tmp_path / "monitor.db"}
sessions_dir: {tmp_path / "sessions"}
manyvids:
  delay_between_creators_min: 0
  delay_between_creators_max: 0
sites:
  - name: manyvids
    display_name: ManyVids
    type: manyvids
    base_url: https://www.manyvids.com
    creators:
      - creator_id: "1"
        creator_name: alpha
      - creator_id: "2"
        creator_name: beta
""",
        encoding="utf-8",
    )
    return config_path


@pytest.mark.parametrize(
    ("argv", "env", "outcome", "dry_run", "expected_code"),
    [
        (["--creator", "alpha"], {}, None, False, 0),
        (["--creator", "alpha", "--dry-run"], {}, None, True, 0),
        (["--creator", "alpha"], {"DRY_RUN": "1"}, None, True, 0),
        ([], {}, "blocked", False, 1),
    ],
)
def test_main_runs_backfill_and_reports_exit_code(  # pylint: disable=too-many-arguments
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    env: dict[str, str],
    outcome: str | None,
    dry_run: bool,
    expected_code: int,
) -> None:
    monkeypatch.setenv("CONFIG_PATH", str(_write_config(tmp_path)))
    monkeypatch.delenv("DRY_RUN", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    manager = _browser_manager()
    manager.start = AsyncMock()
    manager.stop = AsyncMock()
    with (
        patch("adult_sub_monitor.backfill.BrowserManager", return_value=manager),
        patch.object(
            ManyVidsSite,
            "backfill_unstored",
            autospec=True,
            return_value=BackfillSummary("x", error=outcome),
        ) as run_one,
    ):
        code = backfill.main(argv)
    assert code == expected_code
    assert run_one.await_count == 1
    assert run_one.await_args.kwargs == {"dry_run": dry_run}
    manager.start.assert_awaited_once()
    manager.stop.assert_awaited_once()


async def test_insert_backfilled_items_rolls_back_the_whole_batch(
    db: Database,
) -> None:
    site = _site()
    items = [site._video_to_item(_video("50")), site._video_to_item(_video("40"))]
    original = db.conn
    calls = {"observations": 0}

    class FailingConnection:
        def execute(self, sql: str, *args: object) -> object:
            if sql.startswith("INSERT INTO price_observations"):
                calls["observations"] += 1
                if calls["observations"] == 2:
                    raise sqlite3.OperationalError("forced failure")
            return original.execute(sql, *args)

        def commit(self) -> None:
            original.commit()

        def rollback(self) -> None:
            original.rollback()

    db.conn = FailingConnection()  # type: ignore[assignment]
    with pytest.raises(sqlite3.OperationalError):
        await db.insert_backfilled_items(items)
    db.conn = original
    assert _count(db, "seen_items") == 0
    assert _count(db, "price_observations") == 0
