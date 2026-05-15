"""Eintracht Frankfurt Nachwuchs Wochenticker monitor for the Riederwald field conflict.

Scans recent "Wochenticker: Das NLZ auf einen Klick" articles, detects Wednesday-evening
home matches at Riederwald that overlap the 20:00 Ultimate Frisbee field slot, and sends
a Signal alert via the bbernhard/signal-cli-rest-api container, but only on conflicts.

Designed to be invoked once per run (host cron / docker compose run --rm bot).
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html as html_lib
import json
import logging
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, field, replace as dataclass_replace
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup, Tag

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - dotenv is in requirements.txt
    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        return False


SERVICE_NAME = "eintracht-riederwald-monitor"

logger = logging.getLogger(SERVICE_NAME)


# ---------------------------------------------------------------------------
# Logging helpers (mirrors the structured-logging convention from user rules)
# ---------------------------------------------------------------------------


def calculate_duration_ms(start: float) -> int:
    """Return elapsed time since start (from time.perf_counter()) in milliseconds."""

    return int((time.perf_counter() - start) * 1000)


def _force_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 where possible (handles Windows cp1252)."""

    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):  # pragma: no cover - best effort
            pass


_STANDARD_LOGRECORD_ATTRS = frozenset(
    {
        "args", "asctime", "created", "exc_info", "exc_text", "filename",
        "funcName", "levelname", "levelno", "lineno", "message", "module",
        "msecs", "msg", "name", "pathname", "process", "processName",
        "relativeCreated", "stack_info", "thread", "threadName", "taskName",
    }
)


class LogfmtFormatter(logging.Formatter):
    """Single-line formatter that appends ``extra={...}`` fields as ``key=value`` pairs.

    Keeps log lines flat (no embedded newlines) while still surfacing the structured
    context (action, event, duration_ms, error, ...) that the codebase logs.
    """

    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)s %(levelname)s %(name)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )

    @staticmethod
    def _format_value(value: Any) -> str:
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return str(value)
        text = str(value).replace("\n", "\\n").replace("\r", "\\r")
        if any(ch.isspace() for ch in text) or "=" in text or '"' in text:
            text = text.replace('"', '\\"')
            return f'"{text}"'
        return text

    def format(self, record: logging.LogRecord) -> str:  # noqa: D401 - logging API
        base = super().format(record)
        extras = []
        for key, value in record.__dict__.items():
            if key in _STANDARD_LOGRECORD_ATTRS or key.startswith("_"):
                continue
            extras.append(f"{key}={self._format_value(value)}")
        if extras:
            base = f"{base} {' '.join(extras)}"
        return base


def setup_logging(level: str = "INFO") -> None:
    """Configure a flat, single-line stdout logger suitable for container logs."""

    _force_utf8_stdio()
    numeric = getattr(logging, level.upper(), logging.INFO)
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(LogfmtFormatter())
    root.addHandler(handler)
    root.setLevel(numeric)
    logger.setLevel(numeric)


# ---------------------------------------------------------------------------
# Constants & regexes
# ---------------------------------------------------------------------------


GERMAN_MONTHS: dict[str, int] = {
    "januar": 1,
    "februar": 2,
    "märz": 3,
    "maerz": 3,
    "april": 4,
    "mai": 5,
    "juni": 6,
    "juli": 7,
    "august": 8,
    "september": 9,
    "oktober": 10,
    "november": 11,
    "dezember": 12,
}

WEEKDAY_MAP: dict[str, int] = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
    "montag": 0,
    "dienstag": 1,
    "mittwoch": 2,
    "donnerstag": 3,
    "freitag": 4,
    "samstag": 5,
    "sonntag": 6,
}

TEAM_RE = re.compile(r"\b(U1[4-9]|U21)\b")

MONTH_GROUP = "|".join(sorted(GERMAN_MONTHS.keys(), key=len, reverse=True))

# Compact, single-line schedule row used as a regex fallback when no HTML table is present.
COMPACT_ROW_RE = re.compile(
    r"(?P<team>U1[4-9]|U21)\s+"
    r"(?P<day>\d{1,2})\.\s*(?P<month>" + MONTH_GROUP + r")\s+"
    r"(?P<hour>\d{1,2})(?:[:.](?P<minute>\d{2}))?\s*Uhr\s+"
    r"(?P<opponent>.+?)\s+(?P<homeaway>[AH])\s+"
    r"(?P<competition>[A-Za-zÄÖÜäöüß0-9\-./\s]+?)\s*(?:\n|\r|$)",
    re.IGNORECASE,
)

# KW <week>/<year> appears in article titles and URL slugs and is the most reliable year hint.
KW_YEAR_RE = re.compile(r"\bKW[\s\-_/]*(\d{1,2})[\s\-_/]+(\d{4})\b", re.IGNORECASE)
URL_YEAR_RE = re.compile(r"(?:^|[^0-9])(20\d{2})(?:[^0-9]|$)")

WOCHENTICKER_LINK_RE = re.compile(
    r"wochenticker.*nlz.*auf.*einen.*klick", re.IGNORECASE | re.DOTALL
)

HOME_KEYWORDS = (
    "heimischer kulisse",
    "vor heimischer kulisse",
    "am riederwald",
    "zu hause",
    "empfängt",
    "empfaengt",
    "heimspiel",
)

AWAY_KEYWORDS = (
    "auswärts",
    "auswaerts",
    "gastiert",
)

RIEDERWALD_KEYWORDS = (
    "riederwald",
)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36 EintrachtRiederwaldMonitor/1.0"
)

# The nachwuchs.eintracht.de site is a Gatsby SPA, so the user-facing
# /news/ overview is just a shell. Real article metadata lives in
# Gatsby's page-data.json files. Build those URLs from NEWS_URL.
WOCHENTICKER_TITLE_RE = re.compile(
    r"wochenticker.*nlz.*auf\s+einen\s+klick", re.IGNORECASE | re.DOTALL
)


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class Config:
    """Runtime configuration loaded from the environment."""

    dry_run: bool = True
    send_failure_alerts: bool = False
    send_no_conflict_notifications: bool = False

    signal_api_url: str = "http://signal-api:8080"
    signal_cli_path: str = "/usr/bin/signal-cli"  # informational; REST API is used.
    signal_sender_number: str = ""
    signal_group_id: str = ""

    check_weekday: str = "wednesday"
    play_start_time: dt.time = dt.time(20, 0)
    conflict_window_start: dt.time = dt.time(18, 0)
    conflict_window_end: dt.time = dt.time(20, 30)

    state_file: Path = Path("/app/data/state.json")

    news_url: str = "https://nachwuchs.eintracht.de/news/"
    max_news_pages: int = 5
    max_articles_to_scan: int = 5
    request_timeout_seconds: int = 20

    include_past_matches: bool = False
    today: dt.date | None = None  # primarily for tests; runtime uses dt.date.today()

    log_level: str = "INFO"

    def target_weekday_index(self) -> int:
        return WEEKDAY_MAP.get(self.check_weekday.strip().lower(), 2)

    def effective_today(self) -> dt.date:
        return self.today or dt.date.today()


@dataclass
class Article:
    """A fetched Wochenticker article with its parsed HTML and plain text."""

    url: str
    title: str = ""
    html: str = ""
    text: str = ""
    soup: BeautifulSoup | None = field(default=None, repr=False, compare=False)
    year_hint: int | None = None


@dataclass
class Match:
    """A single match candidate parsed from an article."""

    team: str
    date: dt.date
    kickoff_time: dt.time
    opponent: str
    home_away_status: str  # "H" | "A" | ""
    competition: str
    article_title: str
    article_url: str
    evidence_text_snippet: str
    is_wednesday: bool = False
    is_home: bool = False
    is_likely_riederwald: bool = False
    is_within_conflict_window: bool = False
    is_future_or_today: bool = False
    is_relevant_conflict: bool = False

    def fingerprint_tuple(self) -> tuple[str, ...]:
        return (
            self.date.isoformat(),
            self.team,
            self.kickoff_time.strftime("%H:%M"),
            self.opponent.strip().lower(),
            self.article_url,
        )

    def to_loggable(self) -> dict[str, Any]:
        data = asdict(self)
        data["date"] = self.date.isoformat()
        data["kickoff_time"] = self.kickoff_time.strftime("%H:%M")
        # Snippet can be long; trim for logs.
        data["evidence_text_snippet"] = (self.evidence_text_snippet or "")[:200]
        return data


# ---------------------------------------------------------------------------
# Config loading & validation
# ---------------------------------------------------------------------------


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {name}={raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _env_time(name: str, default: dt.time) -> dt.time:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", raw.strip())
    if not match:
        raise ValueError(f"Invalid HH:MM time for {name}={raw!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Out-of-range time for {name}={raw!r}")
    return dt.time(hour, minute)


def load_config(env_file: str | None = None) -> Config:
    """Read environment (optionally from a .env file) and return a validated Config."""

    if env_file:
        load_dotenv(env_file, override=False)
    else:
        load_dotenv(override=False)

    today_override: dt.date | None = None
    today_raw = os.environ.get("TODAY", "").strip()
    if today_raw:
        try:
            today_override = dt.date.fromisoformat(today_raw)
        except ValueError as exc:
            raise ValueError(f"TODAY={today_raw!r} is not a valid YYYY-MM-DD date") from exc

    cfg = Config(
        dry_run=_env_bool("DRY_RUN", True),
        send_failure_alerts=_env_bool("SEND_FAILURE_ALERTS", False),
        send_no_conflict_notifications=_env_bool("SEND_NO_CONFLICT_NOTIFICATIONS", False),
        signal_api_url=os.environ.get("SIGNAL_API_URL", "http://signal-api:8080").rstrip("/"),
        signal_cli_path=os.environ.get("SIGNAL_CLI_PATH", "/usr/bin/signal-cli"),
        signal_sender_number=os.environ.get("SIGNAL_SENDER_NUMBER", "").strip(),
        signal_group_id=os.environ.get("SIGNAL_GROUP_ID", "").strip(),
        check_weekday=os.environ.get("CHECK_WEEKDAY", "wednesday"),
        play_start_time=_env_time("PLAY_START_TIME", dt.time(20, 0)),
        conflict_window_start=_env_time("CONFLICT_WINDOW_START", dt.time(18, 0)),
        conflict_window_end=_env_time("CONFLICT_WINDOW_END", dt.time(20, 30)),
        state_file=Path(os.environ.get("STATE_FILE", "/app/data/state.json")),
        news_url=os.environ.get("NEWS_URL", "https://nachwuchs.eintracht.de/news/"),
        max_news_pages=_env_int("MAX_NEWS_PAGES", 5),
        max_articles_to_scan=_env_int("MAX_ARTICLES_TO_SCAN", 5),
        request_timeout_seconds=_env_int("REQUEST_TIMEOUT_SECONDS", 20),
        include_past_matches=_env_bool("INCLUDE_PAST_MATCHES", False),
        today=today_override,
        log_level=os.environ.get("LOG_LEVEL", "INFO"),
    )

    if cfg.conflict_window_end <= cfg.conflict_window_start:
        raise ValueError("CONFLICT_WINDOW_END must be after CONFLICT_WINDOW_START")

    if cfg.check_weekday.strip().lower() not in WEEKDAY_MAP:
        raise ValueError(f"CHECK_WEEKDAY={cfg.check_weekday!r} is not recognised")

    if not cfg.dry_run:
        missing = [
            n
            for n, v in (
                ("SIGNAL_API_URL", cfg.signal_api_url),
                ("SIGNAL_SENDER_NUMBER", cfg.signal_sender_number),
                ("SIGNAL_GROUP_ID", cfg.signal_group_id),
            )
            if not v
        ]
        if missing:
            raise ValueError(
                "Live mode requires Signal env vars; missing: " + ", ".join(missing)
            )

    try:
        cfg.state_file.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ValueError(
            f"Cannot create state directory {cfg.state_file.parent}: {exc}"
        ) from exc

    return cfg


# ---------------------------------------------------------------------------
# State management
# ---------------------------------------------------------------------------


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning(
            "State file unreadable, starting fresh",
            extra={
                "action": "load_state",
                "event": "corrupted",
                "state_file": str(path),
                "error": str(exc),
            },
        )
        return {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# HTTP fetching
# ---------------------------------------------------------------------------


def fetch_url(url: str, timeout: int, *, session: requests.Session | None = None) -> str:
    """Fetch a URL with a realistic User-Agent. Raises requests exceptions on failure."""

    start = time.perf_counter()
    sess = session or requests.Session()
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
        "Accept": "text/html,application/xhtml+xml",
    }
    response = sess.get(url, headers=headers, timeout=timeout)
    response.raise_for_status()
    duration_ms = calculate_duration_ms(start)
    logger.debug(
        "Fetched URL",
        extra={
            "action": "fetch_url",
            "event": "success",
            "url": url,
            "status_code": response.status_code,
            "bytes": len(response.content),
            "duration_ms": duration_ms,
        },
    )
    return response.text


# ---------------------------------------------------------------------------
# Article discovery (via Gatsby page-data.json)
# ---------------------------------------------------------------------------


def _news_base(cfg: Config) -> tuple[str, str]:
    """Return (origin, path) for NEWS_URL, e.g. ('https://nachwuchs.eintracht.de', '/news/')."""

    parsed = urlparse(cfg.news_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path or "/news/"
    if not path.endswith("/"):
        path += "/"
    return origin, path


def _build_listing_url(cfg: Config, page: int) -> str:
    """Build the page-data.json URL for a given news overview page (1-based)."""

    origin, path = _news_base(cfg)
    if page <= 1:
        return f"{origin}/page-data{path}page-data.json"
    return f"{origin}/page-data{path}{page}/page-data.json"


def _build_article_pagedata_url(cfg: Config, full_slug: str) -> str:
    """Build the page-data.json URL for a specific article slug."""

    origin, _ = _news_base(cfg)
    slug = full_slug if full_slug.startswith("/") else f"/{full_slug}"
    if not slug.endswith("/"):
        slug += "/"
    return f"{origin}/page-data{slug}page-data.json"


def _build_article_human_url(cfg: Config, full_slug: str) -> str:
    """Build the user-facing article URL (used in Signal messages and state)."""

    origin, _ = _news_base(cfg)
    slug = full_slug if full_slug.startswith("/") else f"/{full_slug}"
    if not slug.endswith("/"):
        slug += "/"
    return f"{origin}{slug}"


def _fetch_json(url: str, timeout: int, *, session: requests.Session | None = None) -> Any:
    """Fetch a JSON document. Raises requests/json exceptions on failure."""

    raw = fetch_url(url, timeout, session=session)
    return json.loads(raw)


def find_recent_wochenticker_articles(
    cfg: Config, *, session: requests.Session | None = None
) -> list[str]:
    """Walk Gatsby page-data listings and return user-facing Wochenticker article URLs."""

    start = time.perf_counter()
    sess = session or requests.Session()
    found: list[str] = []
    seen: set[str] = set()
    pages_scanned = 0
    pages_with_data = 0

    for page in range(1, cfg.max_news_pages + 1):
        page_url = _build_listing_url(cfg, page)
        pages_scanned += 1
        try:
            payload = _fetch_json(page_url, cfg.request_timeout_seconds, session=sess)
        except (requests.RequestException, json.JSONDecodeError) as exc:
            logger.warning(
                "Could not fetch news overview page",
                extra={
                    "action": "find_recent_wochenticker_articles",
                    "event": "page_fetch_failed",
                    "page_url": page_url,
                    "page_number": page,
                    "error": str(exc),
                },
            )
            continue

        ctx = (payload or {}).get("result", {}).get("pageContext", {})
        news_list = ctx.get("newsList") or []
        if not news_list:
            logger.debug(
                "News overview page returned no items",
                extra={
                    "action": "find_recent_wochenticker_articles",
                    "event": "page_empty",
                    "page_url": page_url,
                    "page_number": page,
                },
            )
            continue
        pages_with_data += 1

        for item in news_list:
            node = item.get("node") or {}
            full_slug = node.get("full_slug") or (
                f"/news/{node['slug']}" if node.get("slug") else None
            )
            if not full_slug:
                continue
            try:
                inner = json.loads(node.get("content") or "{}")
            except (TypeError, json.JSONDecodeError):
                inner = {}
            title = inner.get("title") or inner.get("headline") or ""
            slug_lower = full_slug.lower()
            is_wochenticker = bool(WOCHENTICKER_TITLE_RE.search(title)) or (
                "wochenticker-das-nlz-auf-einen-klick" in slug_lower
            )
            if not is_wochenticker:
                continue
            article_url = _build_article_human_url(cfg, full_slug)
            if article_url in seen:
                continue
            seen.add(article_url)
            found.append(article_url)
            if len(found) >= cfg.max_articles_to_scan:
                break

        if len(found) >= cfg.max_articles_to_scan:
            break

    logger.info(
        "Wochenticker article discovery finished",
        extra={
            "action": "find_recent_wochenticker_articles",
            "event": "success" if found else "no_articles",
            "articles_found": len(found),
            "pages_scanned": pages_scanned,
            "pages_with_data": pages_with_data,
            "max_articles_to_scan": cfg.max_articles_to_scan,
            "max_news_pages": cfg.max_news_pages,
            "duration_ms": calculate_duration_ms(start),
        },
    )
    return found[: cfg.max_articles_to_scan]


# ---------------------------------------------------------------------------
# Article extraction
# ---------------------------------------------------------------------------


def extract_article_text(html: str, url: str) -> Article:
    """Parse an article's HTML into a normalized Article object."""

    soup = BeautifulSoup(html, "html.parser")
    title_tag = soup.find(["h1", "title"])
    title = title_tag.get_text(" ", strip=True) if title_tag else ""
    # Pull plain text from the whole document; this is used by regex fallbacks and
    # by the classifier when searching for nearby home/Riederwald phrases.
    text = soup.get_text("\n", strip=True)

    year_hint: int | None = None
    kw_match = KW_YEAR_RE.search(title) or KW_YEAR_RE.search(url)
    if kw_match:
        try:
            year_hint = int(kw_match.group(2))
        except ValueError:
            year_hint = None
    if year_hint is None:
        slug_match = URL_YEAR_RE.search(url)
        if slug_match:
            try:
                year_hint = int(slug_match.group(1))
            except ValueError:
                year_hint = None

    return Article(url=url, title=title, html=html, text=text, soup=soup, year_hint=year_hint)


def article_html_from_pagedata(payload: dict[str, Any]) -> tuple[str, str]:
    """Convert a Gatsby news page-data.json payload into (title, synthesized_html).

    The site stores the article body as a list of typed blocks (richtext_block,
    heading_block, table, blockquote_block, ...). The parser downstream expects
    real HTML, so we render each block into the simplest equivalent markup.
    """

    news = (payload or {}).get("result", {}).get("data", {}).get("news") or {}
    raw_content = news.get("content")
    if not raw_content:
        return "", ""
    try:
        content = json.loads(raw_content)
    except (TypeError, json.JSONDecodeError):
        return "", ""

    title = content.get("title") or content.get("headline") or ""
    parts: list[str] = []
    if title:
        parts.append(f"<h1>{html_lib.escape(title)}</h1>")
    subline = content.get("subline") or content.get("teaser") or ""
    if subline:
        parts.append(f"<p>{html_lib.escape(subline)}</p>")
    main_text = content.get("text") or ""
    if main_text:
        parts.append(main_text)  # already HTML

    for block in content.get("body") or []:
        comp = (block or {}).get("component", "")
        if comp == "richtext_block":
            parts.append(block.get("text") or "")
        elif comp == "heading_block":
            level = block.get("headline_level") or "h2"
            tag = level if str(level).startswith("h") else f"h{level}"
            tag = tag if re.fullmatch(r"h[1-6]", tag) else "h2"
            parts.append(f"<{tag}>{html_lib.escape(block.get('headline') or '')}</{tag}>")
        elif comp == "blockquote_block":
            quote = block.get("quote") or ""
            source = block.get("quote_source") or ""
            parts.append(
                f"<blockquote>{html_lib.escape(quote)}"
                + (f"<cite> &mdash; {html_lib.escape(source)}</cite>" if source else "")
                + "</blockquote>"
            )
        elif comp == "table":
            parts.append(_render_pagedata_table(block.get("text") or ""))
        else:
            # embed_block, image_block, separator_block, etc. — irrelevant for parsing.
            continue

    body_html = "\n".join(p for p in parts if p)
    full_html = f"<html><body><article>{body_html}</article></body></html>"
    return title, full_html


def _render_pagedata_table(raw: str) -> str:
    """Convert the proprietary ``a|b|c##NL##d|e|f`` table text into a real <table>."""

    if not raw:
        return ""
    rows = [r for r in raw.split("##NL##") if r.strip()]
    out = ["<table>"]
    for idx, row in enumerate(rows):
        cells = [c.strip() for c in row.split("|")]
        tag = "th" if idx == 0 else "td"
        out.append("<tr>" + "".join(f"<{tag}>{html_lib.escape(c)}</{tag}>" for c in cells) + "</tr>")
    out.append("</table>")
    return "".join(out)


def extract_article_via_pagedata(
    cfg: Config,
    article_url: str,
    *,
    session: requests.Session | None = None,
) -> Article | None:
    """Resolve any article URL to its page-data.json and parse it into an Article."""

    parsed = urlparse(article_url)
    if not parsed.path:
        return None
    # Page-data URLs end with /page-data.json — already-correct inputs pass through.
    if parsed.path.endswith("/page-data.json"):
        page_url = article_url
    else:
        page_url = _build_article_pagedata_url(cfg, parsed.path)

    try:
        payload = _fetch_json(page_url, cfg.request_timeout_seconds, session=session)
    except (requests.RequestException, json.JSONDecodeError) as exc:
        logger.warning(
            "Could not fetch article page-data",
            extra={
                "action": "extract_article_via_pagedata",
                "event": "fetch_failed",
                "article_url": article_url,
                "page_data_url": page_url,
                "error": str(exc),
            },
        )
        return None

    title, html = article_html_from_pagedata(payload)
    if not html:
        logger.warning(
            "Article page-data missing body content",
            extra={
                "action": "extract_article_via_pagedata",
                "event": "empty_body",
                "article_url": article_url,
                "page_data_url": page_url,
            },
        )
        return None

    article = extract_article_text(html, article_url)
    if title and not article.title:
        article.title = title
    return article


# ---------------------------------------------------------------------------
# German date/time parsers
# ---------------------------------------------------------------------------


def parse_german_date(
    day: int | str,
    month_name: str,
    *,
    year_hint: int | None = None,
    today: dt.date | None = None,
) -> dt.date:
    """Parse a German "13. Mai" style date into a real date, inferring the year if needed."""

    day_int = int(day)
    month_key = month_name.strip().lower()
    if month_key not in GERMAN_MONTHS:
        raise ValueError(f"Unknown German month: {month_name!r}")
    month = GERMAN_MONTHS[month_key]

    if year_hint is not None:
        return dt.date(year_hint, month, day_int)

    today = today or dt.date.today()
    candidate = dt.date(today.year, month, day_int)
    # If the date is more than 6 months behind today, the article probably wraps to next year.
    if (today - candidate).days > 180:
        candidate = dt.date(today.year + 1, month, day_int)
    return candidate


def parse_kickoff_time(raw: str) -> dt.time:
    """Parse strings like '19.00 Uhr', '19:00 Uhr', '19 Uhr', or '19.00' into a time."""

    cleaned = raw.strip().lower().replace("uhr", "").strip()
    match = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?", cleaned)
    if not match:
        raise ValueError(f"Unparseable kickoff time: {raw!r}")
    hour = int(match.group(1))
    minute = int(match.group(2)) if match.group(2) else 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Out-of-range kickoff time: {raw!r}")
    return dt.time(hour, minute)


# ---------------------------------------------------------------------------
# Match parsing
# ---------------------------------------------------------------------------


def _evidence_snippet(haystack: str, needle: str, *, radius: int = 200) -> str:
    if not needle:
        return ""
    idx = haystack.find(needle)
    if idx == -1:
        return needle.strip()[:400]
    start = max(0, idx - radius)
    end = min(len(haystack), idx + len(needle) + radius)
    snippet = haystack[start:end]
    return " ".join(snippet.split())


def _parse_table_rows(article: Article) -> list[Match]:
    """First pass: walk each <table> and extract schedule rows by column position."""

    matches: list[Match] = []
    if not article.soup:
        return matches

    for table in article.soup.find_all("table"):
        last_team: str = ""
        for row in table.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
            if len(cells) < 6:
                continue
            team_cell, date_cell, time_cell, opponent_cell, ha_cell, comp_cell = cells[:6]

            if team_cell.lower() in {"team", ""} and not last_team:
                # header row or stray empty row before any team appeared.
                if team_cell.lower() == "team":
                    last_team = ""
                continue
            team_match = TEAM_RE.search(team_cell)
            if team_match:
                team = team_match.group(1).upper()
                last_team = team
            elif team_cell == "" and last_team:
                # Continuation row for the previous team (real article has these for U15).
                team = last_team
            else:
                continue

            date_match = re.search(
                r"(\d{1,2})\.\s*(" + MONTH_GROUP + r")",
                date_cell,
                re.IGNORECASE,
            )
            if not date_match:
                continue
            try:
                match_date = parse_german_date(
                    date_match.group(1),
                    date_match.group(2),
                    year_hint=article.year_hint,
                )
            except ValueError:
                continue

            try:
                kickoff = parse_kickoff_time(time_cell)
            except ValueError:
                continue

            ha = ha_cell.strip().upper()
            if ha not in {"H", "A"}:
                ha = ""

            evidence = _evidence_snippet(
                article.text,
                " ".join(c for c in (team, date_cell, time_cell, opponent_cell, ha_cell, comp_cell) if c),
            )
            if not evidence:
                evidence = " | ".join(cells[:6])

            matches.append(
                Match(
                    team=team,
                    date=match_date,
                    kickoff_time=kickoff,
                    opponent=opponent_cell.strip(),
                    home_away_status=ha,
                    competition=comp_cell.strip(),
                    article_title=article.title,
                    article_url=article.url,
                    evidence_text_snippet=evidence,
                )
            )
    return matches


def _parse_compact_rows(article: Article) -> list[Match]:
    """Second pass: scan plain text for compact one-line schedule rows."""

    matches: list[Match] = []
    for line in article.text.splitlines():
        line_norm = line.strip()
        if not line_norm:
            continue
        m = COMPACT_ROW_RE.search(line_norm + "\n")
        if not m:
            continue
        try:
            match_date = parse_german_date(
                m.group("day"),
                m.group("month"),
                year_hint=article.year_hint,
            )
        except ValueError:
            continue
        try:
            hour = int(m.group("hour"))
            minute = int(m.group("minute")) if m.group("minute") else 0
            kickoff = dt.time(hour, minute)
        except (ValueError, TypeError):
            continue

        matches.append(
            Match(
                team=m.group("team").upper(),
                date=match_date,
                kickoff_time=kickoff,
                opponent=m.group("opponent").strip(),
                home_away_status=m.group("homeaway").upper(),
                competition=m.group("competition").strip(),
                article_title=article.title,
                article_url=article.url,
                evidence_text_snippet=_evidence_snippet(article.text, line_norm),
            )
        )
    return matches


def parse_matches(article: Article) -> list[Match]:
    """Run both parser passes and de-duplicate by (team, date, kickoff, opponent)."""

    start = time.perf_counter()
    found = _parse_table_rows(article) + _parse_compact_rows(article)
    seen: set[tuple[str, str, str, str]] = set()
    deduped: list[Match] = []
    for m in found:
        key = (m.team, m.date.isoformat(), m.kickoff_time.strftime("%H:%M"), m.opponent.lower())
        if key in seen:
            continue
        seen.add(key)
        deduped.append(m)

    logger.debug(
        "Article match parsing finished",
        extra={
            "action": "parse_matches",
            "event": "success",
            "article_url": article.url,
            "raw_matches": len(found),
            "deduped_matches": len(deduped),
            "duration_ms": calculate_duration_ms(start),
        },
    )
    return deduped


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def _has_keyword_near(text: str, keywords: Iterable[str], anchor: str, radius: int = 400) -> bool:
    if not text:
        return False
    haystack = text.lower()
    if not anchor:
        return any(kw in haystack for kw in keywords)
    idx = haystack.find(anchor.lower())
    if idx == -1:
        return any(kw in haystack for kw in keywords)
    window = haystack[max(0, idx - radius) : idx + len(anchor) + radius]
    return any(kw in window for kw in keywords)


def classify_match(match: Match, article: Article, cfg: Config) -> Match:
    """Set all classification booleans on a Match in place and return it."""

    match.is_wednesday = match.date.weekday() == cfg.target_weekday_index()

    anchor = match.evidence_text_snippet or match.opponent
    home_by_status = match.home_away_status == "H"
    home_by_phrase = _has_keyword_near(article.text, HOME_KEYWORDS, anchor)
    away_by_status = match.home_away_status == "A"
    away_by_phrase = _has_keyword_near(article.text, AWAY_KEYWORDS, anchor)

    if home_by_status or home_by_phrase:
        match.is_home = True
    elif away_by_status or away_by_phrase:
        match.is_home = False
    else:
        match.is_home = False

    riederwald_nearby = _has_keyword_near(article.text, RIEDERWALD_KEYWORDS, anchor)
    if riederwald_nearby and not away_by_status:
        match.is_likely_riederwald = True
    elif match.is_home and not away_by_status:
        # The article is about Eintracht youth fixtures; an H row implies Riederwald
        # unless contradictory evidence appears nearby.
        match.is_likely_riederwald = True
    else:
        match.is_likely_riederwald = False

    match.is_within_conflict_window = (
        cfg.conflict_window_start <= match.kickoff_time <= cfg.conflict_window_end
    )

    today = cfg.effective_today()
    match.is_future_or_today = match.date >= today

    match.is_relevant_conflict = all(
        (
            match.is_wednesday,
            match.is_home,
            match.is_likely_riederwald,
            match.is_within_conflict_window,
            cfg.include_past_matches or match.is_future_or_today,
        )
    )

    return match


# ---------------------------------------------------------------------------
# Message construction
# ---------------------------------------------------------------------------


def _format_date_de(d: dt.date) -> str:
    return d.strftime("%d.%m.%Y")


def _format_time_de(t: dt.time) -> str:
    return t.strftime("%H:%M")


def build_conflict_message(matches: list[Match]) -> str:
    """Build the exact German alert text required by the spec, single or multi."""

    if not matches:
        return ""

    if len(matches) == 1:
        m = matches[0]
        return (
            "⚠️ Platz-Konflikt möglich: Am Mittwoch, "
            f"{_format_date_de(m.date)}, spielt {m.team} gegen {m.opponent} um "
            f"{_format_time_de(m.kickoff_time)} am Riederwald. "
            f"Quelle: {m.article_url}"
        )

    lines = [
        "⚠️ Platz-Konflikt möglich: Es wurden mehrere relevante Eintracht-Nachwuchs-"
        "Heimspiele am Riederwald für Mittwochabend gefunden:",
        "",
    ]
    for m in matches:
        lines.append(
            f"- {_format_date_de(m.date)}, {m.team} gegen {m.opponent}, "
            f"{_format_time_de(m.kickoff_time)}, {m.competition}"
        )

    urls = []
    for m in matches:
        if m.article_url not in urls:
            urls.append(m.article_url)
    lines.append("")
    if len(urls) == 1:
        lines.append(f"Quelle: {urls[0]}")
    else:
        lines.append("Quellen:")
        lines.extend(urls)
    return "\n".join(lines)


def build_failure_message(news_url: str) -> str:
    return (
        "❓ Konnte die Eintracht-Nachwuchs-Seite nicht zuverlässig prüfen. "
        f"Bitte manuell prüfen: {news_url}"
    )


def build_no_conflict_message(*, articles_scanned: int, check_date: dt.date) -> str:
    """German confirmation message sent when an all-clear run finishes."""

    when = check_date.strftime("%d.%m.%Y")
    suffix = "" if articles_scanned == 0 else f" ({articles_scanned} Wochenticker-Artikel geprüft, Stand {when})"
    return f"✅ Kein Platzkonflikt auf der Eintracht-Seite gefunden.{suffix}"


# ---------------------------------------------------------------------------
# Signal sending (REST API)
# ---------------------------------------------------------------------------


def send_signal_message(text: str, cfg: Config) -> bool:
    """Send a Signal message via signal-cli-rest-api. Returns True if sent (or dry-run)."""

    if cfg.dry_run:
        logger.info(
            "Dry-run, Signal message NOT sent",
            extra={
                "action": "send_signal_message",
                "event": "dry_run",
                "message_length": len(text),
            },
        )
        print("---- DRY RUN SIGNAL MESSAGE ----")
        print(text)
        print("---- END DRY RUN ----")
        return True

    if not (cfg.signal_sender_number and cfg.signal_group_id and cfg.signal_api_url):
        logger.error(
            "Cannot send Signal message, missing config",
            extra={
                "action": "send_signal_message",
                "event": "config_missing",
                "has_sender": bool(cfg.signal_sender_number),
                "has_group": bool(cfg.signal_group_id),
                "has_url": bool(cfg.signal_api_url),
            },
        )
        return False

    url = f"{cfg.signal_api_url}/v2/send"
    payload = {
        "message": text,
        "number": cfg.signal_sender_number,
        "recipients": [cfg.signal_group_id],
    }
    start = time.perf_counter()
    try:
        response = requests.post(url, json=payload, timeout=cfg.request_timeout_seconds)
    except requests.RequestException as exc:
        logger.error(
            "Signal REST call failed",
            exc_info=True,
            extra={
                "action": "send_signal_message",
                "event": "http_error",
                "url": url,
                "error": str(exc),
            },
        )
        return False

    duration_ms = calculate_duration_ms(start)
    body_preview = (response.text or "")[:500].replace("\n", " ")
    if 200 <= response.status_code < 300:
        logger.info(
            "Signal message sent",
            extra={
                "action": "send_signal_message",
                "event": "success",
                "url": url,
                "status_code": response.status_code,
                "response_preview": body_preview,
                "duration_ms": duration_ms,
            },
        )
        return True

    logger.error(
        "Signal REST API rejected message",
        extra={
            "action": "send_signal_message",
            "event": "rest_error",
            "url": url,
            "status_code": response.status_code,
            "response_preview": body_preview,
            "duration_ms": duration_ms,
        },
    )
    return False


# ---------------------------------------------------------------------------
# Fingerprinting & dedup
# ---------------------------------------------------------------------------


def make_conflict_fingerprint(matches: list[Match]) -> str:
    """Stable fingerprint that ignores ordering of matches."""

    tuples = sorted(m.fingerprint_tuple() for m in matches)
    payload = json.dumps(tuples, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def should_send_notification(fingerprint: str, state: dict[str, Any]) -> bool:
    return state.get("last_conflict_fingerprint") != fingerprint


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _load_article(url: str, cfg: Config, *, session: requests.Session | None = None) -> Article | None:
    """Load an article. Prefers the Gatsby page-data.json endpoint (SPA-friendly)."""

    article = extract_article_via_pagedata(cfg, url, session=session)
    if article is not None:
        return article

    # Fallback: best-effort HTML scrape. On the live Gatsby site this returns an
    # empty SPA shell, but kept around for non-Gatsby sources, local mirrors, etc.
    try:
        html = fetch_url(url, cfg.request_timeout_seconds, session=session)
    except requests.RequestException as exc:
        logger.warning(
            "Could not fetch article via HTML fallback",
            extra={
                "action": "load_article",
                "event": "fetch_failed",
                "article_url": url,
                "error": str(exc),
            },
        )
        return None
    return extract_article_text(html, url)


def _collect_relevant_conflicts(articles: list[Article], cfg: Config) -> list[Match]:
    relevant: list[Match] = []
    for article in articles:
        for match in parse_matches(article):
            classify_match(match, article, cfg)
            if match.is_relevant_conflict:
                relevant.append(match)
                logger.info(
                    "Relevant conflict found",
                    extra={
                        "action": "classify_match",
                        "event": "relevant_conflict",
                        **match.to_loggable(),
                    },
                )
            else:
                logger.debug(
                    "Match not relevant",
                    extra={
                        "action": "classify_match",
                        "event": "skipped",
                        **match.to_loggable(),
                    },
                )
    return relevant


def _maybe_send_no_conflict_message(
    cfg: Config, state: dict[str, Any], *, articles_scanned: int
) -> None:
    """Send the optional 'all clear' German message, dedup'd to once per calendar day."""

    check_date = cfg.effective_today()
    message = build_no_conflict_message(
        articles_scanned=articles_scanned, check_date=check_date
    )

    if cfg.dry_run:
        # Dry-run always previews; never reads or writes state.
        send_signal_message(message, cfg)
        return

    last_sent = state.get("last_no_conflict_date")
    if last_sent == check_date.isoformat():
        logger.info(
            "No-conflict message already sent today, skipping",
            extra={
                "action": "run_check",
                "event": "no_conflict_dedup_skip",
                "last_no_conflict_date": last_sent,
            },
        )
        return

    if send_signal_message(message, cfg):
        state["last_no_conflict_date"] = check_date.isoformat()
        state["last_notification_message"] = message
        state["last_notification_sent_at"] = dt.datetime.now(dt.timezone.utc).isoformat()


def _handle_failure(cfg: Config, state: dict[str, Any], reason: str) -> int:
    fp = hashlib.sha256(reason.encode("utf-8")).hexdigest()
    logger.error(
        "Website check failed",
        extra={
            "action": "run_check",
            "event": "site_failure",
            "reason": reason,
            "send_failure_alerts": cfg.send_failure_alerts,
        },
    )
    if not cfg.send_failure_alerts:
        return 2
    if state.get("last_failure_fingerprint") == fp:
        logger.info(
            "Skipping duplicate failure alert",
            extra={
                "action": "run_check",
                "event": "failure_alert_dedup",
            },
        )
        return 2
    if send_signal_message(build_failure_message(cfg.news_url), cfg):
        state["last_failure_fingerprint"] = fp
        state["last_notification_sent_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        save_state(cfg.state_file, state)
    return 2


def run_check(cfg: Config, *, article_url: str | None = None) -> int:
    """Main check loop. Returns process exit code (0 = ok or new alert, 2 = site failure)."""

    start = time.perf_counter()
    state = load_state(cfg.state_file)
    session = requests.Session()

    logger.debug(
        "Starting check",
        extra={
            "action": "run_check",
            "event": "start",
            "dry_run": cfg.dry_run,
            "news_url": cfg.news_url,
            "single_article_url": article_url,
        },
    )

    if article_url:
        article_urls = [article_url]
    else:
        try:
            article_urls = find_recent_wochenticker_articles(cfg, session=session)
        except requests.RequestException as exc:
            return _handle_failure(cfg, state, f"news_overview_unreachable: {exc}")
        if not article_urls:
            return _handle_failure(cfg, state, "no_wochenticker_articles_found")

    articles: list[Article] = []
    for url in article_urls:
        article = _load_article(url, cfg, session=session)
        if article is not None:
            articles.append(article)
    if not articles:
        return _handle_failure(cfg, state, "all_article_fetches_failed")

    relevant = _collect_relevant_conflicts(articles, cfg)

    state["last_checked_article_urls"] = [a.url for a in articles]
    state["last_check_at"] = dt.datetime.now(dt.timezone.utc).isoformat()

    if not relevant:
        logger.info(
            "No relevant conflict found",
            extra={
                "action": "run_check",
                "event": "no_conflict",
                "articles_scanned": len(articles),
                "duration_ms": calculate_duration_ms(start),
            },
        )
        if cfg.send_no_conflict_notifications:
            _maybe_send_no_conflict_message(cfg, state, articles_scanned=len(articles))
        if not cfg.dry_run:
            save_state(cfg.state_file, state)
        return 0

    fingerprint = make_conflict_fingerprint(relevant)
    message = build_conflict_message(relevant)

    # Dry-run mode is a pure preview: ignore dedup state, never persist anything.
    if cfg.dry_run:
        send_signal_message(message, cfg)
        logger.info(
            "Check finished",
            extra={
                "action": "run_check",
                "event": "dry_run_preview",
                "matches": len(relevant),
                "fingerprint": fingerprint,
                "dry_run": True,
                "duration_ms": calculate_duration_ms(start),
            },
        )
        return 0

    if not should_send_notification(fingerprint, state):
        logger.info(
            "Conflict already notified, skipping",
            extra={
                "action": "run_check",
                "event": "dedup_skip",
                "fingerprint": fingerprint,
                "matches": len(relevant),
                "duration_ms": calculate_duration_ms(start),
            },
        )
        save_state(cfg.state_file, state)
        return 0

    sent = send_signal_message(message, cfg)
    if sent:
        state["last_conflict_fingerprint"] = fingerprint
        state["last_notification_message"] = message
        state["last_notification_sent_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    save_state(cfg.state_file, state)

    logger.info(
        "Check finished",
        extra={
            "action": "run_check",
            "event": "success" if sent else "send_failed",
            "matches": len(relevant),
            "fingerprint": fingerprint,
            "dry_run": False,
            "duration_ms": calculate_duration_ms(start),
        },
    )
    return 0 if sent else 3


# ---------------------------------------------------------------------------
# Test-example mode
# ---------------------------------------------------------------------------


def run_test_example(cfg: Config) -> int:
    """Load the bundled fixture, parse + classify, print result. Exits 0 on success."""

    fixture = Path(__file__).parent / "fixtures" / "example_kw20_2026.html"
    if not fixture.exists():
        logger.error(
            "Fixture missing",
            extra={
                "action": "run_test_example",
                "event": "fixture_missing",
                "path": str(fixture),
            },
        )
        return 1
    # Freeze "today" to the fixture's Wednesday so --test-example is stable forever.
    cfg = dataclass_replace(cfg, today=dt.date(2026, 5, 13))
    html = fixture.read_text(encoding="utf-8")
    article = extract_article_text(
        html,
        "https://nachwuchs.eintracht.de/news/wochenticker-das-nlz-auf-einen-klick-kw-20-2026-177449/",
    )
    matches = parse_matches(article)
    classified = [classify_match(m, article, cfg) for m in matches]
    relevant = [m for m in classified if m.is_relevant_conflict]

    print(f"Article title: {article.title}")
    print(f"Year hint:     {article.year_hint}")
    print(f"Total matches: {len(classified)}")
    for m in classified:
        marker = "*" if m.is_relevant_conflict else " "
        print(
            f" {marker} {m.team} {m.date} {m.kickoff_time.strftime('%H:%M')} "
            f"vs {m.opponent} [{m.home_away_status}] "
            f"wed={m.is_wednesday} home={m.is_home} "
            f"riederwald={m.is_likely_riederwald} window={m.is_within_conflict_window}"
        )
    if relevant:
        print()
        print(build_conflict_message(relevant))
        return 0
    print("\nNo relevant conflict in fixture (this would be a regression).")
    return 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="bot.py",
        description="Detect Eintracht Frankfurt Nachwuchs Mittwoch-Heimspiele "
        "am Riederwald that conflict with the Ultimate Frisbee field slot.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Never send a Signal message; print it instead. Overrides DRY_RUN=false.",
    )
    parser.add_argument(
        "--article-url",
        help="Check only this article URL (skips news-overview crawl).",
    )
    parser.add_argument(
        "--test-example",
        action="store_true",
        help="Run the parser+classifier against the bundled KW20 fixture.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable DEBUG logging.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single check (default). Reserved for future scheduler mode.",
    )
    parser.add_argument(
        "--env-file",
        help="Path to a .env file to load (defaults to .env in cwd if present).",
    )
    parser.add_argument(
        "--today",
        metavar="YYYY-MM-DD",
        help="Pretend 'today' is this date (for testing past-match alerts). "
        "Also settable via the TODAY env var.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    args = parse_args(argv)
    # Pre-load env (so LOG_LEVEL is available) then build config.
    try:
        cfg = load_config(args.env_file)
    except ValueError as exc:
        sys.stderr.write(f"Configuration error: {exc}\n")
        return 2

    if args.dry_run:
        cfg.dry_run = True
    if args.verbose:
        cfg.log_level = "DEBUG"
    if args.today:
        try:
            cfg.today = dt.date.fromisoformat(args.today)
        except ValueError as exc:
            sys.stderr.write(f"Invalid --today {args.today!r}: {exc}\n")
            return 2

    setup_logging(cfg.log_level)
    logger.debug(
        "Configuration loaded",
        extra={
            "action": "main",
            "event": "config_loaded",
            "dry_run": cfg.dry_run,
            "news_url": cfg.news_url,
            "max_news_pages": cfg.max_news_pages,
            "max_articles_to_scan": cfg.max_articles_to_scan,
            "state_file": str(cfg.state_file),
            "conflict_window": f"{cfg.conflict_window_start.strftime('%H:%M')}-{cfg.conflict_window_end.strftime('%H:%M')}",
            "today": cfg.effective_today().isoformat(),
            "today_simulated": cfg.today is not None,
        },
    )
    if cfg.today is not None:
        logger.info(
            "Simulated today is active",
            extra={
                "action": "main",
                "event": "today_simulated",
                "today": cfg.today.isoformat(),
            },
        )

    if args.test_example:
        return run_test_example(cfg)

    return run_check(cfg, article_url=args.article_url)


if __name__ == "__main__":
    sys.exit(main())
