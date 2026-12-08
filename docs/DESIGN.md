# adult-sub-monitor — Design Document

## Overview

A Dockerized Python service that periodically monitors subscription and public
creator video sites, detects newly published videos, and notifies a Discord
webhook. Photo sets and other non-video content are ignored. Sessions are
persisted to disk for sites that require authentication and re-used until they
expire, at which point the service re-authenticates via Playwright. Public sites
such as ManyVids run anonymously.

**Repo name:** `adult-sub-monitor` (dashes — see naming convention notes).
**Status:** Current implementation scope (this document).

---

## Goals & Non-Goals

### Goals

- Authenticate to subscription sites via form login where required (Playwright).
- Scrape configured public creator stores anonymously where authentication is
  not required.
- Persist session cookies between runs; re-authenticate only when sessions expire.
- Detect new videos (only — never photo sets) on each site every N hours.
- Notify a Discord webhook with title, URL, thumbnail, performers, and tags.
- Deduplicate via SQLite so each video notifies exactly once.
- Track ManyVids per-video prices over time (price history, list and sale price).
- Run as a single Docker container with mounted config + data volumes.
- Comprehensive unit tests via pytest with mocked Playwright/HTTP layers.
- CI: lint on all branches, auto-tag and publish Docker image to GHCR on merge
  to master.

### Non-Goals

- Automatic video downloading.
- Plex/Jellyfin library integration.
- Photo set notifications (explicitly excluded).
- Sites beyond the listed families below (extensible, but not in scope).
- Multi-recipient or multi-channel notifications (Discord webhook only).
- Web UI or admin dashboard (CLI/config-file only; a separate read-only
  consumer, `storm-monitor-explorer`, reads `data/db/`).
- Price-drop notifications.

---

## Sites in Scope

| Site / Source              | Family            | Notes                                      |
|----------------------------|-------------------|--------------------------------------------|
| `venus.angels.love`        | Venus platform    | Authenticated; mixes videos and photo sets |
| `venus.sensual.love`       | Venus platform    | Authenticated; mixes videos and photo sets |
| `venus.ultrafilms.com`     | Venus platform    | Authenticated; mixes videos and photo sets |
| `venus.wowgirls.com`       | WowGirls platform | Authenticated; updates listing             |
| ManyVids creator stores    | ManyVids          | Anonymous public creator-store scraping    |

The shared Venus sites use `VenusPlatformSite`; WowGirls has a dedicated
listing scraper; ManyVids uses a single site config with a nested creator list.
Vixen Media Group support was removed because Cloudflare anti-bot protections
made the scraper unreliable and it is no longer in scope.

---

## Architecture

### Directory Structure

```
adult-sub-monitor/
├── .github/
│   ├── workflows/
│   │   ├── lint.yml              # Runs on all branches
│   │   ├── test.yml              # Runs on all branches
│   │   └── release.yml           # Master only: tag + build + push GHCR
│   ├── dependabot.yml
│   └── CODEOWNERS
├── config/
│   └── config.example.yaml
├── src/
│   └── adult_sub_monitor/
│       ├── __init__.py
│       ├── __main__.py           # Entry point
│       ├── main.py               # Scheduler / orchestrator
│       ├── backfill.py           # One-off silent ManyVids backfill command
│       ├── browser.py            # Playwright session manager
│       ├── db.py                 # SQLite layer
│       ├── discord.py            # Webhook notifier
│       ├── config.py             # Pydantic config models
│       ├── pricing.py            # Price parsing, identity helpers, observations
│       ├── models.py             # Domain types (Item, Site, etc.)
│       ├── tags.py               # Tag word splitting + capitalization
│       ├── data/tag_words.txt    # Shipped default tag word list
│       └── sites/
│           ├── __init__.py
│           ├── base.py           # BaseSite ABC
│           ├── manyvids.py       # ManyVids public creator-store scraper
│           ├── venus_platform.py
│           └── wowgirls_platform.py
├── tests/
│   ├── __init__.py
│   ├── conftest.py
│   ├── test_db.py
│   ├── test_discord.py
│   ├── test_config.py
│   ├── test_browser.py
│   ├── test_main.py
│   ├── test_backfill.py
│   ├── test_pricing.py
│   └── sites/
│       ├── __init__.py
│       ├── test_base.py
│       ├── manyvids_payload.py   # Compact Relay payload test builder
│       ├── test_manyvids.py
│       ├── test_venus_platform.py
│       └── test_wowgirls_platform.py
├── docs/plans/
├── .dockerignore
├── .gitignore
├── .python-version              # 3.13
├── AGENTS.md                    # Detailed agent guidance
├── CLAUDE.md                    # Stub pointing at AGENTS.md
├── Dockerfile
├── docker-compose.yml
├── LICENSE
├── Makefile
├── pyproject.toml
├── README.md
└── VERSION                       # Read by release workflow
```

### Component Responsibilities

**`main.py` — Orchestrator**
- Loads config, sets up logging, creates DB connection.
- Schedules per-site checks via `apscheduler.AsyncIOScheduler` with jitter.
- Schedules per-creator price refresh jobs from persisted refresh-state timestamps.
- Optional `RUN_ONCE=1` mode for one-shot execution (useful for testing).
- Optional `DRY_RUN=1` mode skips DB writes and notifications.
- Handles graceful shutdown on SIGTERM (drains in-flight checks).

**`browser.py` — Playwright session manager**
- Owns one shared Chromium instance; creates per-site `BrowserContext`.
- Loads/saves storage state (`cookies` + `localStorage`) to
  `data/sessions/<site>.json`.
- Skips the authentication probe/login path for sites with
  `requires_auth = False`.
- Forwards `site.context_options()` and `site.init_scripts()` into each
  browser context.
- Provides `ensure_authenticated(site, page)` helper that:
  1. Navigates to `site.probe_url`.
  2. If redirected to login, calls `site.login(page)`.
  3. After login, calls `site.dismiss_interstitial(page)` (no-op if absent).
  4. Re-probes to confirm authenticated state.
  5. Persists fresh storage state.

**`db.py` — SQLite layer**
- Schema in `_apply_migrations()`; idempotent on startup.
- Applies idempotent `PRAGMA user_version` migrations; v2 adds price history,
  refresh state, and duplicate archives.
- ManyVids identity uses `(site_name, video_id)` while `item_id` remains the URL.
- Tables include `seen_items`, `failed_notifications`, `schema_version`,
  `price_observations`, `price_refresh_state`, and
  `seen_items_merged_duplicates`.
- `seen_items` includes optional metadata columns for `duration`, `price`,
  `video_type`, and `creator` so ManyVids-specific details survive retries.
- WAL mode enabled.
- All access via methods on a `Database` class (easy to mock in tests).

**`discord.py` — Webhook notifier**
- Single `send_video_notification(webhook_url, item)` async function.
- Builds Discord embed with title, URL, thumbnail, performers, tags, and
  optional creator/type/duration/price fields.
- Returns success/failure; caller logs failures to `failed_notifications` table.
- Respects Discord rate limits (1 req/sec per webhook, retry on 429).

**`sites/base.py` — BaseSite ABC**

```python
class BaseSite(ABC):
    name: str
    base_url: str
    login_url: str | None
    probe_url: str | None
    listing_url: str | None
    has_interstitial: bool = False
    requires_auth: bool = True
    tracks_prices: bool = False

    def context_options(self) -> dict[str, object]:
        return {}

    def init_scripts(self) -> list[str]:
        return []

    async def login(self, page: Page, username: str, password: str) -> None: ...

    async def dismiss_interstitial(self, page: Page) -> bool:
        """Override in subclasses that need it. Default: no-op."""
        return False

    async def is_logged_in(self, page: Page) -> bool: ...

    def price_scope(self) -> tuple[str, str] | None: ...

    async def refresh_prices(
        self, page: Page, db: Database, *, dry_run: bool = False
    ) -> None: ...

    @abstractmethod
    async def get_latest_items(
        self, page: Page, db: Database | None = None
    ) -> list[Item]: ...
```

Items returned from `get_latest_items` MUST already be filtered to videos only
(the base class does not re-filter; site classes are responsible for excluding
photo sets at scrape time).

**`sites/venus_platform.py` — VenusPlatformSite**

Single class parameterised by `base_url`. The Venus platform exposes a
dedicated `/videos` listing URL distinct from `/photos`, which is the primary
mechanism for video-only filtering. As a defence-in-depth measure, the scraper
also checks each card's content-type indicator (DOM attribute or class name)
before yielding it.

Venus also opens each video detail page to collect tags for Discord
notifications.

**`sites/wowgirls_platform.py` — WowgirlsPlatformSite**

Dedicated scraper for the WowGirls updates listing. It shares the authenticated
browser/session behavior with the Venus platform sites but has its own listing
selectors.

**`sites/manyvids.py` — ManyVidsSite**

Anonymous public creator-store scraper. A single `manyvids` site config contains
one or more creators. Store pages are parsed from the embedded Relay
`recordMap` (the chunk can also hold a small profile-header recordMap, so the
parser picks the one whose `Profile` has `storeVideos` connections), following
the regular (70 items) and mobile (14 items)
`storeVideos` connections. Both connections advance with `?page=N`, but
ManyVids only serves pages within the regular grid's range (a later page returns
404 even while mobile videos remain), so the page count is
`ceil(regular totalCount / 70)` (at least 1). Mobile videos beyond that range
are not reachable from store pages. Video type comes from
the connection. Routine checks stop paging after the first page on which every
non-empty connection includes a known numeric video ID: pages are newest
first, so anything after that is older than what is stored, and one new upload
does not walk (and notify) a creator's whole older catalog. An
unparseable store payload raises an error and is retried instead of being
treated as an empty page. Set `MANYVIDS_DEBUG_DUMP_DIR` to save such pages as
HTML for debugging. The scraper also handles retry/backoff for blocked or
failed creator scrapes and per-video detail-page tag extraction. It overrides
`requires_auth`,
`context_options()`, and `init_scripts()` to run without stored credentials and
with ManyVids-specific browser context settings. The `og:description` meta
content is read with a quote-aware pattern so apostrophes in descriptions are
kept, and tags are passed through `tags.format_tag`.

**`tags.py` — tag formatting**

Splits run-together tags (`deeppenetration` -> `Deep Penetration`, `Peefetish` ->
`Pee Fetish`) with `wordsegment` and capitalizes the first letter of every word.
Splits that leave fragments or pieces too rare to be words are rejected and the
word kept whole. A layered word list corrects what the splitter gets wrong; later
layers win: the shipped `data/tag_words.txt`, then the operator's file
(`MANYVIDS_TAG_WORDS_FILE`, default `/config/manyvids_tag_words.txt`), then
`MANYVIDS_TAG_WORDS` (comma-separated). Single-word entries are kept whole and
displayed as written, entries with spaces are used verbatim for the matching
space-less tag, and a `-Entry` removes an earlier one. `split_words()` uses the
stock word list without the overrides; `filters.py` uses it so blocked keywords
match any spacing of the same words.

## Data Model

### SQLite Schema (current, v5)

This is the complete schema after all migrations have run. Migration-specific
history and version changes are described below.

```sql
CREATE TABLE schema_version (
    version INTEGER PRIMARY KEY
);

CREATE TABLE seen_items (
    site_name TEXT NOT NULL,
    item_id TEXT NOT NULL,           -- Site-native ID (preferred) or URL
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    thumbnail_url TEXT,
    performers TEXT,                 -- JSON array
    tags TEXT,                       -- JSON array
    duration TEXT,
    price TEXT,
    video_type TEXT,
    creator TEXT,
    description TEXT,
    first_seen_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    notified_at TIMESTAMP,
    video_id TEXT,
    pricing_model TEXT,              -- 'per_video' | 'subscription'
    first_price_cents INTEGER,
    current_price_cents INTEGER,
    list_price_cents INTEGER,
    price_checked_at TIMESTAMP,
    last_scanned_at TIMESTAMP,
    PRIMARY KEY (site_name, item_id)
);

CREATE INDEX idx_seen_items_first_seen ON seen_items (first_seen_at DESC);
CREATE UNIQUE INDEX idx_seen_items_site_video
    ON seen_items (site_name, video_id) WHERE video_id IS NOT NULL;

CREATE TABLE price_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_name TEXT NOT NULL,
    video_id TEXT NOT NULL,
    observed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    price_cents INTEGER NOT NULL,
    list_price_cents INTEGER,
    currency TEXT NOT NULL DEFAULT 'USD'
);
CREATE INDEX idx_price_obs_item_time
    ON price_observations (site_name, video_id, observed_at);

CREATE TABLE price_refresh_state (
    site_name TEXT NOT NULL,
    creator_id TEXT NOT NULL,
    last_success_at TIMESTAMP,
    last_attempt_at TIMESTAMP,
    last_error TEXT,
    PRIMARY KEY (site_name, creator_id)
);

CREATE TABLE site_scan_state (
    site_name TEXT PRIMARY KEY,
    last_success_at TIMESTAMP NOT NULL
);

CREATE TABLE seen_items_merged_duplicates (
    site_name TEXT NOT NULL,
    item_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    thumbnail_url TEXT,
    performers TEXT,
    tags TEXT,
    duration TEXT,
    price TEXT,
    video_type TEXT,
    creator TEXT,
    description TEXT,
    first_seen_at TIMESTAMP,
    notified_at TIMESTAMP,
    video_id TEXT NOT NULL,
    merged_into_item_id TEXT NOT NULL,
    merged_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (site_name, item_id)
);

CREATE TABLE failed_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_name TEXT NOT NULL,
    item_id TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 1,
    last_error TEXT,
    last_attempted_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (site_name, item_id) REFERENCES seen_items(site_name, item_id)
);

CREATE INDEX idx_failed_last_attempted ON failed_notifications (last_attempted_at);

PRAGMA user_version = 5;
```

The v2 migration classifies ManyVids URLs as `per_video`, backfills numeric
`video_id` values and merges rows sharing `(site_name, video_id)`. The earliest
`first_seen_at` row wins (rowid breaks ties); losers are archived in
`seen_items_merged_duplicates`, their failed notification rows are removed, and
the earliest non-null `notified_at` is carried to the winner when needed. The
legacy `item_id` remains the full URL. `idx_seen_items_site_video` enforces
ManyVids identity by `(site_name, video_id)` while leaving rows without IDs
unconstrained.

The v3 migration removes duplicate legacy site-name rows. The v4 migration adds
the table:

```sql
CREATE TABLE site_scan_state (
    site_name TEXT PRIMARY KEY,
    last_success_at TIMESTAMP NOT NULL
);
```

It records the last completed successful check for each subscription site. It
is updated after a full Venus or WowGirls listing scan returns successfully,
and is left unchanged when scraping fails. The v5 migration adds
`seen_items.last_scanned_at`, which is updated for videos returned by each
successful subscription scan; videos omitted from a scan keep their prior
timestamp. Existing subscription rows are seeded from `notified_at`, falling
back to `first_seen_at`; this is a historical estimate, not a record of the
last scan. An empty result from either subscription listing is treated as a
failed scan because the scrapers do not recognize an explicit valid-empty state;
it does not advance either timestamp. Updates to the video timestamps and site
heartbeat happen in one transaction after the new-item dispatch succeeds.
`storm-monitor-explorer`
should use `seen_items.last_scanned_at` for subscription-video freshness and
`site_scan_state.last_success_at` for collection-level scan freshness.
ManyVids per-video freshness continues to use `seen_items.price_checked_at`.

### Domain Types (Pydantic)

```python
class Item(BaseModel):
    site_name: str
    item_id: str
    title: str
    url: HttpUrl
    thumbnail_url: HttpUrl | None = None
    performers: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    duration: str | None = None
    price: str | None = None
    video_type: str | None = None
    creator: str | None = None
    description: str | None = None
    video_id: str | None = None
    pricing_model: Literal["per_video", "subscription"] = "subscription"
    price_cents: int | None = None
    list_price_cents: int | None = None

class ManyVidsCreator(BaseModel):
    creator_id: str
    creator_name: str
    display_name: str | None = None

class ManyVidsScrapingConfig(BaseModel):
    delay_between_creators_min: float = 30
    delay_between_creators_max: float = 60
    delay_between_pages_min: float = 3
    delay_between_pages_max: float = 8
    page_timeout: int = 30000
    max_retries: int = 3
    retry_backoff_base: float = 10
    user_agent: str = "Mozilla/5.0 (...)"
    creator_interval_hours: float = 12
    creator_jitter_seconds: int = 21600
    price_refresh_enabled: bool = True
    price_refresh_interval_hours: float = 72
    price_refresh_jitter_seconds: int = 21600
    price_refresh_stagger_seconds: int = 600

class SiteConfig(BaseModel):
    name: str
    display_name: str | None = None
    type: Literal["venus_platform", "wowgirls_platform", "manyvids"]
    base_url: HttpUrl
    login_url: HttpUrl | None = None
    probe_url: HttpUrl | None = None
    listing_url: HttpUrl | None = None
    interval_hours: float = 6.0
    credentials_env_user: str | None = None
    credentials_env_pass: str | None = None
    enabled: bool = True
    creators: list[ManyVidsCreator] = Field(default_factory=list)

class AppConfig(BaseModel):
    sites: list[SiteConfig]
    discord_webhook_env: str = "DISCORD_WEBHOOK_URL"
    db_path: Path = Path("/data/db/monitor.db")
    sessions_dir: Path = Path("/data/sessions")
    log_level: str = "INFO"
    headless: bool = True
    user_agent: str | None = None
    manyvids: ManyVidsScrapingConfig | None = None
```

## Price tracking (ManyVids)

Price history applies only to rows with `pricing_model = 'per_video'`.
Subscription rows never receive observations and are never considered on sale.
ManyVids' normalized Relay `Price` record has `regular`, `discountedPrice`,
`onSale`, `free`, and `promoRate` fields. The monitor maps it as follows:

```json
{"__typename":"Price","free":false,"onSale":true,"regular":"24.99",
 "discountedPrice":"21.24","promoRate":15}
```

| Relay value | `list_price_cents` | `price_cents` |
|---|---:|---:|
| Regular price, no valid sale | `regular` | `regular` |
| `onSale` and `0 < discountedPrice < regular` | `regular` | `discountedPrice` |
| `free: true` | `regular` when parseable | `0` |
| Missing or invalid regular price | NULL | NULL (unless free, then 0) |

Prices are parsed as decimal dollars and rounded half-up to cents. The legacy
`price` TEXT column remains the raw regular price at first sight. For rows
inserted after v2, `first_price_cents` is the effective price at first sight.
Backfilled rows hold the regular price parsed from `price`, because the
pre-v2 parser read only `regular`. `current_price_cents` and
`list_price_cents` hold the latest successful observation. `price_checked_at`
is a heartbeat for the last successful full scan that saw the video, or its
insert time.

`price_observations` records a new row only when `(price_cents,
list_price_cents)` differs from that video's latest observation. A new item
with a price always gets its first observation. The v2 migration does not
synthesize history for existing rows; their observation history begins on the
first full re-scan.

### Full re-scan workflow and pacing

Each ManyVids creator gets a `price-refresh-<site.name>` APScheduler job. It
loads `ceil(regular_total / 70)` pages (at least 1; pages past the regular
grid return 404), using the existing page delays and retry/backoff settings. A
single global price lock serializes refreshes; each refresh then takes the
creator's existing site lock, completes a full scan, records it with
`record_price_scan` (or records `record_price_scan_failure`), releases the
locks, and waits for the configured creator delay before the next scan.

The default interval is 72 hours. APScheduler jitter only delays a fire, so
each scan, including the first, runs up to `price_refresh_jitter_seconds` (six
hours by default) after its base time. On a fresh deploy, creator *i*'s base
time is about `600 + i * price_refresh_stagger_seconds` seconds after startup,
so first scans land within roughly the first six to nine hours. The scheduled
start is
computed from `price_refresh_state.last_success_at`, so a process restart does
not trigger an extra re-scan. Set `RUN_ONCE=1` and `RUN_PRICE_REFRESH=1` to run
one refresh after normal checks.

A full scan records nothing if any page fails, returns 404 or has no videos
before the last expected page, or if the unique video count is outside the
allowed range around page 1's expected total. The expected total is the regular
`totalCount` plus the mobile videos reachable within those pages,
`min(mobile totalCount, pages * 14)`. Mobile videos beyond the regular grid's
pages cannot be reached and so are not price-tracked.

A store's `totalCount` can include a video it does not list (seen live: 250
counted, 249 listed), so the scan is complete when it finds at least
`expected - max(1, floor(expected * 1%))` unique videos: 249 of 250 or 9 of 10
pass, while 8 of 10 or 999 of 1010 fail. Finding more than expected is still an
error. A scan accepted with a shortfall logs a WARNING with the creator, found,
expected and shortfall counts. The rule is `full_scan_allowed_shortfall()` in
`sites/manyvids.py`. A failed scan's error is saved in `price_refresh_state`.
Videos
seen in a refresh without a `seen_items` row are ignored; only the normal check
cycle ingests and notifies new videos.

### Silent ManyVids backfill

`python -m adult_sub_monitor.backfill` (`backfill.py`) is a one-off maintenance
command for older catalog videos that were never stored (older releases
often read only page 1). It runs in the app's container next to the running
service and does not need a restart; SQLite WAL mode lets both processes write.
Options: `--creator NAME` (a configured `creator_name` or `creator_id`),
`--dry-run` (also `DRY_RUN=1`) and `--keep-going`.

For each selected creator, `ManyVidsSite.backfill_unstored()`:

1. runs `scrape_creator_with_retry(..., full_scan=True)`, the price refresh's
   path, with its page and creator delays, retries, backoff and count-gap
   tolerance. On an error it writes nothing;
2. reads the stored `video_id`s after the scan, so rows the running service
   stored meanwhile count as already stored;
3. per connection (regular, mobile), leaves alone every video listed before the
   newest stored video (a new upload the normal check will still notify), and
   the whole connection if none of it is stored. These count as `skipped`;
4. inserts the rest with `Database.insert_backfilled_items()` in one
   transaction. Each row is what a normal insert writes (`pricing_model`
   `per_video`, first, current and list prices, `price_checked_at`, and a first
   `price_observations` row), with empty tags and no description: those come
   from per-video page loads and only feed Discord embeds and the
   blocked-keyword filter. `INSERT OR IGNORE` against the
   `(site_name, video_id)` unique index dedupes on the numeric video ID.

Backfilled rows are already handled: no `failed_notifications` row is written,
so the retry loop never sees them, and `notified_at` stays NULL because nothing
was sent, the same state as a row stored while notifications were disabled.
The run waits `delay_between_creators_*` between creators, stops at the first
failed creator unless `--keep-going` is set, logs per-creator and total
`found`, `already_stored`, `inserted`/`would_insert` and `skipped` counts, and
exits 1 if any creator failed or was not attempted. Mobile videos beyond the
regular grid's pages are out of reach and are not backfilled.

### Sale state for consumers

Sale state is derived, in this order, and is not persisted:

1. Subscription rows or rows with no current price: N/A.
2. If `list_price_cents > current_price_cents`: `list_price_sale`, discounted
   by `(list - current) / list`.
3. If current price is below the maximum observation in the last 90 days:
   `price_drop`, discounted relative to that maximum.
4. If current price is below `first_price_cents`: `below_first_seen`,
   discounted relative to the first price.
5. Otherwise: `not_on_sale`.

Reference SQL:

```sql
SELECT s.site_name, s.video_id, s.title,
       s.first_price_cents, s.current_price_cents, s.list_price_cents,
       m.max_90d_cents,
       CASE
           WHEN s.pricing_model <> 'per_video' OR s.current_price_cents IS NULL THEN NULL
           WHEN s.list_price_cents > s.current_price_cents THEN 'list_price_sale'
           WHEN s.current_price_cents < m.max_90d_cents THEN 'price_drop'
           WHEN s.current_price_cents < s.first_price_cents THEN 'below_first_seen'
           ELSE 'not_on_sale'
       END AS sale_state
FROM seen_items AS s
LEFT JOIN (
    SELECT site_name, video_id, MAX(price_cents) AS max_90d_cents
    FROM price_observations
    WHERE observed_at >= datetime('now', '-90 days')
    GROUP BY site_name, video_id
) AS m ON m.site_name = s.site_name AND m.video_id = s.video_id;
```

After the first v2 startup, verify the migration read-only:

```sql
PRAGMA user_version;
SELECT pricing_model, COUNT(*), COUNT(video_id), COUNT(price), COUNT(first_price_cents)
FROM seen_items GROUP BY pricing_model;
SELECT COUNT(*) FROM seen_items_merged_duplicates;
SELECT site_name, video_id, COUNT(*) FROM seen_items
WHERE video_id IS NOT NULL GROUP BY 1, 2 HAVING COUNT(*) > 1;
SELECT COUNT(*) FROM price_observations;
SELECT site_name, creator_id, last_success_at, last_error FROM price_refresh_state;
SELECT COUNT(*), COUNT(current_price_cents), COUNT(price_checked_at)
FROM seen_items WHERE pricing_model = 'per_video';
```

---

## Configuration

### `config/config.example.yaml`

```yaml
db_path: /data/db/monitor.db
discord_webhook_env: https://discord.com/api/webhooks/REPLACE_ME
headless: true
log_level: INFO
sessions_dir: /data/sessions

sites:
  - base_url: https://venus.sensual.love
    credentials_env_pass: CHANGE_ME_PASS
    credentials_env_user: CHANGE_ME_USER
    display_name: sensual.love
    enabled: true
    interval_hours: 6
    listing_url: https://venus.sensual.love/members/content
    login_url: https://venus.sensual.love/login
    name: sensual_love
    probe_url: https://venus.sensual.love/members/content
    type: venus_platform

  - name: wowgirls
    display_name: wowgirls.com
    type: wowgirls_platform
    base_url: https://venus.wowgirls.com
    login_url: https://venus.wowgirls.com/login
    probe_url: https://venus.wowgirls.com/updates/
    listing_url: https://venus.wowgirls.com/updates/
    interval_hours: 6
    credentials_env_user: CHANGE_ME_USER
    credentials_env_pass: CHANGE_ME_PASS

  - name: manyvids
    display_name: ManyVids
    type: manyvids
    base_url: https://www.manyvids.com
    interval_hours: 24
    enabled: true
    creators:
      - creator_id: "1002990973"
        creator_name: karneli_bandi
        display_name: Karneli Bandi

manyvids:
  delay_between_creators_min: 30
  delay_between_creators_max: 60
  delay_between_pages_min: 3
  delay_between_pages_max: 8
  page_timeout: 30000
  max_retries: 3
  retry_backoff_base: 10
  user_agent: Mozilla/5.0 (...)
```

The SQLite database lives in `/data/db/`, separate from the Playwright browser
state in `/data/sessions/`. Keep the database directory dedicated to SQLite's
database and its transient `-wal` and `-shm` files; store backups elsewhere.
The Compose mapping remains `./data:/data`, so no volume change is needed.

To move an existing database, stop the service first. Move `monitor.db` and, if
present, `monitor.db-wal` and `monitor.db-shm` together into `data/db/`,
preserving ownership. Set `db_path` to `/data/db/monitor.db` in
`config/config.yaml`, then start the service. The planned read-only web UI can
mount only `data/db/` without exposing browser session state.

### Environment Variables

| Variable                  | Default                  | Purpose                                  |
|---------------------------|--------------------------|------------------------------------------|
| `CONFIG_PATH`             | `/config/config.yaml`    | Path to config file                      |
| `DISCORD_WEBHOOK_URL`     | (required)               | Discord webhook                          |
| `<SITE>_USER` / `_PASS`   | required per authenticated site | Credentials per `credentials_env_*` |
| `RUN_ONCE`                | unset                    | Set `1` to run one cycle and exit        |
| `DRY_RUN`                 | unset                    | Skip DB writes + notifications           |
| `LOG_LEVEL`               | `INFO`                   | Override log level                       |
| `MANYVIDS_TAG_WORDS`      | unset                    | Comma-separated tag words, layered over defaults |
| `MANYVIDS_TAG_WORDS_FILE` | `/config/manyvids_tag_words.txt` | Tag word file, layered over defaults (optional) |
| `MANYVIDS_DEBUG_DUMP_DIR` | unset                    | Optional directory for unparseable ManyVids store-page HTML dumps |
| `RUN_PRICE_REFRESH`       | unset                    | With `RUN_ONCE=1`, run a full price re-scan for every ManyVids creator after checks |

---

## Workflow

### Per-site check cycle

```
1. Acquire per-site asyncio lock (prevents overlapping runs)
2. Open browser context for site
3. ensure_authenticated(site, page):
     a. Create context with site.context_options() and init_scripts()
     b. If requires_auth is false, return anonymous context
     c. Navigate to probe_url
     d. If logged in -> goto step 4
     e. Else: site.login(page)
     f. site.dismiss_interstitial(page) (no-op for most sites)
     g. Re-probe; raise on failure
     h. Persist storage state
4. Navigate to listing_url when configured
5. items = site.get_latest_items(page) (videos only)
6. For each item:
     a. INSERT OR IGNORE into seen_items
     b. If newly inserted: send Discord notification
     c. On notification failure: insert into failed_notifications
7. Retry failed_notifications older than 5 minutes (cap 10 attempts)
8. Close browser context
9. Release lock
```

### Scheduling

`apscheduler.AsyncIOScheduler` with one job per site. `interval_hours` controls
spacing. APScheduler adds a uniform random delay of 0 to `jitter_seconds` to
every fire, including the first, to avoid all-sites-at-once thundering herds.
The default is 15 minutes; ManyVids creators use `creator_jitter_seconds`, six
hours by default. On startup, each site's base first run is staggered by
`index * 30s` to avoid simultaneous launches.

### Price refresh cycle

Each `price-refresh-<site.name>` job takes the global price-refresh lock and
then the per-site lock, opens the creator context, runs a full store scan, and
records a complete scan with `record_price_scan` or a failed scan with
`record_price_scan_failure`. It closes the page and context, releases the
locks, and applies the existing delay between creators. The first scheduled
time is based on the persisted `price_refresh_state.last_success_at`, with the
startup delay and per-creator stagger, so restarts preserve the next due time.

### Failure & retry

- **Login fails:** log error, abort site's run, retry on next scheduled fire.
- **Interstitial selector found but click fails:** log warning, continue (the
  scrape may still succeed; if not, normal failure path applies).
- **Listing scrape fails:** log error, abort site's run.
- **Notification fails:** insert into `failed_notifications`; retried every
  cycle until 10 attempts, then logged as permanently failed.

---

## Photo set exclusion

Two-layer defense:

1. **Listing URL is `/videos`** — never `/`, `/latest`, or anything that mixes
   content types. This is the primary filter.
2. **Per-item type check** — when iterating cards, the scraper verifies each is
   a video via DOM signal (e.g., a `.video-card` class, a `[data-type="video"]`
   attribute, or a `<video>` element/play-button selector). Cards without the
   signal are skipped.

Both layers are required. The listing URL filter alone is fragile (sites
sometimes mix content into video listings via "recommended for you" widgets);
the per-item check alone is fragile (selectors change). Together they're
robust.

ManyVids creator stores are public, but still use video-store URLs and
regular/mobile video payload extraction so photos and non-video products are not
emitted as notification items.

---

## Tooling

### Python

- Python 3.13 (matches the rest of Jas's ecosystem).
- Dependencies pinned in `pyproject.toml`; resolved with `uv` locally,
  installed with `pip` in Docker for reproducibility.

### Linting

Three linters, all configured in `pyproject.toml`:

- **ruff** — formatting + fast linting. Replaces black, isort, flake8.
  - `tool.ruff.lint.select = ["E", "W", "F", "I", "B", "C4", "UP", "SIM",
    "RUF", "N", "PT", "TID"]`
  - `tool.ruff.format.indent-style = "space"`
- **mypy** — strict mode (`tool.mypy.strict = true`).
- **pylint** — secondary linter for issues ruff doesn't catch (cyclomatic
  complexity, design smells). Configured permissively to avoid duplicating
  ruff.

All output: spaces only, no trailing whitespace (enforced by ruff format).

### Testing

- **pytest** with `pytest-asyncio`, `pytest-cov`, `pytest-mock`.
- Coverage target: 80% line, fail CI if below.
- All Playwright interaction mocked via `pytest-mock` — no real browser in
  unit tests. (Functional tests against live sites are out of scope for v1
  and would not run in CI anyway.)
- Test layout mirrors `src/`.

### Makefile

```make
.PHONY: help venv install lint lintfix test test-cov clean docker-build docker-run

PYTHON := python3.13
VENV := .venv
VENV_BIN := $(VENV)/bin

help:
	@echo "Targets: venv install lint lintfix test test-cov clean docker-build docker-run"

venv:
	$(PYTHON) -m venv $(VENV)
	$(VENV_BIN)/pip install --upgrade pip

install: venv
	$(VENV_BIN)/pip install -e ".[dev]"
	$(VENV_BIN)/playwright install chromium

lint:
	$(VENV_BIN)/ruff check src tests
	$(VENV_BIN)/ruff format --check src tests
	$(VENV_BIN)/mypy src
	$(VENV_BIN)/pylint src

lintfix:
	$(VENV_BIN)/ruff check --fix src tests
	$(VENV_BIN)/ruff format src tests

test:
	$(VENV_BIN)/pytest

test-cov:
	$(VENV_BIN)/pytest --cov=adult_sub_monitor --cov-report=term-missing --cov-fail-under=80

clean:
	rm -rf $(VENV) .pytest_cache .mypy_cache .ruff_cache htmlcov .coverage
	find . -type d -name __pycache__ -exec rm -rf {} +

docker-build:
	docker build -t adult-sub-monitor:dev .

docker-run:
	docker compose up --build
```

---

## Docker

### `Dockerfile`

```dockerfile
FROM mcr.microsoft.com/playwright/python:v1.49.0-noble

WORKDIR /app

# System deps already in playwright image; just install Python deps
COPY pyproject.toml ./
RUN pip install --no-cache-dir .

COPY src/ ./src/

# Non-root user
RUN useradd -m -u 1000 monitor && \
    mkdir -p /data /config && \
    chown -R monitor:monitor /app /data /config

USER monitor

VOLUME ["/data", "/config"]

ENV PYTHONUNBUFFERED=1 \
    CONFIG_PATH=/config/config.yaml \
    PYTHONDONTWRITEBYTECODE=1

CMD ["python", "-m", "adult_sub_monitor"]
```

### `docker-compose.yml`

```yaml
services:
  monitor:
    image: ghcr.io/jasmeralia/adult-sub-monitor:latest
    container_name: adult-sub-monitor
    restart: unless-stopped
    init: true
    volumes:
      - ./config:/config:ro
      - ./data:/data
    environment:
      - LOG_LEVEL=INFO
```

---

## Unit Tests

### Coverage map

| Module                          | Test file                              | Approach                               |
|---------------------------------|----------------------------------------|----------------------------------------|
| `db.py`                         | `tests/test_db.py`                     | In-memory SQLite, fixtures             |
| `discord.py`                    | `tests/test_discord.py`                | `aioresponses` mocks                   |
| `config.py`                     | `tests/test_config.py`                 | YAML fixtures, Pydantic validation     |
| `browser.py`                    | `tests/test_browser.py`                | `AsyncMock` for Playwright objects     |
| `main.py`                       | `tests/test_main.py`                   | Mocked scheduler, mocked sites         |
| `pricing.py`                    | `tests/test_pricing.py`                | Pure price and ManyVids URL helpers     |
| `tags.py`                       | `tests/test_tags.py`                   | Pure functions, env/file loading       |
| `sites/base.py`                 | `tests/sites/test_base.py`             | Concrete test subclass                 |
| `sites/manyvids.py`             | `tests/sites/test_manyvids.py`         | HTML fixtures + AsyncMock pages        |
| `sites/venus_platform.py`       | `tests/sites/test_venus_platform.py`   | HTML fixtures + AsyncMock pages        |
| `sites/wowgirls_platform.py`    | `tests/sites/test_wowgirls_platform.py` | HTML fixtures                        |

### Key test cases

**`test_db.py`**
- `seen_items` insert-and-detect-new flow
- Duplicate insert returns "not new"
- `failed_notifications` insert/increment/cap-at-10
- Metadata columns for duration, price, video type, and creator round-trip
- v2 backfills, duplicate-ID archival, rollback and idempotent reopen
- First price observations, change-only history, refresh heartbeat and failure state

**`test_discord.py`**
- Embed structure matches expected JSON shape
- Creator/type/duration/price fields render when present and are omitted when
  absent
- 429 response triggers retry with backoff
- Network error returns failure (caller logs)
- Webhook URL missing raises clear error

**`test_browser.py`**
- `ensure_authenticated`: probe says logged in → skips login
- `ensure_authenticated`: probe says not logged in → calls login, dismisses interstitial
- `ensure_authenticated`: anonymous site skips probe/login and receives context
  options/init scripts
- Cookie restore path: never calls `dismiss_interstitial`
- Storage state persisted after successful auth

**`test_venus_platform.py`**
- Listing with only videos → all returned
- Listing with mixed video + photo cards → only videos returned
- Listing empty → returns empty list
- Title/thumbnail/performers/tags extracted correctly

**`test_manyvids.py`**
- Relay `recordMap` parsing for regular/mobile videos, prices, duration and thumbnails
- Numeric-ID deduplication, pagination, early stop and full-scan validation
- Unparseable payload retries and optional HTML debug dumps
- Detail-page tag extraction strips leading `#`
- Retry/backoff behavior for blocked or failed creator scrapes
- Anonymous `BaseSite` hooks and item metadata mapping

**`test_main.py`**
- `RUN_ONCE=1` runs each site once and exits
- Price refresh scheduling resumes from persisted success times and serializes creators
- `DRY_RUN=1` skips DB writes and notifications
- Per-site lock prevents overlapping runs
- New item triggers notification; duplicate does not

**`test_pricing.py`**
- Dollar strings parse to cents with half-up rounding
- ManyVids sale/free mappings and numeric ID extraction

---

## CI / CD

### `.github/workflows/lint.yml`

Runs on all branches and PRs.

```yaml
name: lint
on:
  push:
  pull_request:

jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.13"
      - run: pip install -e ".[dev]"
      - run: make lint
```

### `.github/workflows/test.yml`

Runs on all branches and PRs.

```yaml
name: test
on:
  push:
  pull_request:

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.13"
      - run: pip install -e ".[dev]"
      - run: make test-cov
```

### Release workflow

The `release` job in `.github/workflows/ci.yml` runs on pushes to `master` after
lint and tests pass. It reads and validates the root `VERSION` file, creates
the matching `v<version>` tag, and publishes the Docker image with both
`:latest` and `:<version>` tags. If the tag already exists, it skips publishing;
merging without a version bump still runs lint and tests without making another
release.

### `.github/dependabot.yml`

```yaml
version: 2
updates:
  - package-ecosystem: pip
    directory: /
    schedule:
      interval: weekly
    open-pull-requests-limit: 5
    groups:
      dev-dependencies:
        dependency-type: development
      production-dependencies:
        dependency-type: production

  - package-ecosystem: github-actions
    directory: /
    schedule:
      interval: weekly
    open-pull-requests-limit: 5

  - package-ecosystem: docker
    directory: /
    schedule:
      interval: weekly
    open-pull-requests-limit: 5
```

### Branch protection on `master`

Configured via GitHub UI (or `gh api` script in `scripts/setup-branch-protection.sh`):

- **Require a pull request before merging:** yes
- **Required approving reviews:** **0** (per spec)
- **Dismiss stale pull request approvals:** N/A (0 required)
- **Require status checks to pass before merging:** yes
  - `lint`
  - `test`
- **Require branches to be up to date before merging:** yes
- **Require conversation resolution before merging:** yes
- **Allowed merge methods:** **squash only** (rebase + merge commit disabled)
- **Restrict who can push:** no
- **Allow force pushes:** no
- **Allow deletions:** no

A helper script committed to the repo (gitignored secrets):

```bash
#!/usr/bin/env bash
# scripts/setup-branch-protection.sh
set -euo pipefail
gh api -X PUT "repos/${OWNER}/${REPO}/branches/master/protection" \
  --input - <<'JSON'
{
  "required_status_checks": {
    "strict": true,
    "contexts": ["lint", "test"]
  },
  "enforce_admins": false,
  "required_pull_request_reviews": {
    "required_approving_review_count": 0,
    "dismiss_stale_reviews": false
  },
  "restrictions": null,
  "allow_force_pushes": false,
  "allow_deletions": false,
  "required_conversation_resolution": true
}
JSON

gh api -X PATCH "repos/${OWNER}/${REPO}" \
  -f allow_squash_merge=true \
  -f allow_merge_commit=false \
  -f allow_rebase_merge=false \
  -f delete_branch_on_merge=true
```

---

## Documentation

### `CLAUDE.md` (stub)

```markdown
# CLAUDE.md

See [AGENTS.md](./AGENTS.md) for full agent guidance, conventions, and
workflow notes.

## Quick reference

After any code change, always run:

```
make lintfix && make lint && make test
```

All three must pass before committing.
```

### `AGENTS.md` (detailed)

Sections:

1. **Project overview** — one paragraph summary + link to DESIGN.md
2. **Repo conventions** — dashes in repo name, underscores in Python package
3. **Code style** — spaces only, no trailing whitespace, ruff/mypy/pylint
4. **Required workflow** — `make lintfix && make lint && make test` after
   every change (verbatim, called out in a callout block)
5. **Architecture pointers** — short summary of each module + when to edit
6. **Adding a new site** — step-by-step (new subclass, register in config
   loader, add tests, update sites table in README)
7. **Testing** — no real Playwright; all browser interaction mocked
8. **Secrets** — never commit `.env`, never log credentials, env-var pattern
9. **Release process** — bump `VERSION` (and `pyproject.toml`'s `version` to
   match, enforced by `tests/test_version.py`), merge to master, CI handles the rest
10. **Branch / PR conventions** — feature branches, squash merge, 0 reviewers
    but CI must pass

---

## Implementation Notes

Resolved during prior discussion:
- ✅ Interstitial is post-login only (not mid-session) → simple one-shot dismiss
- ✅ Photo set exclusion via `/videos` URL + per-item type check
- ✅ Notification target is Discord only

Still unknown (resolved during implementation by inspecting live sites):
- Exact DOM selectors for each platform's login form, interstitial button,
  video card type indicator, title/thumbnail/performer/tag fields. These
  belong in the per-platform scraper module as named constants near the top.
