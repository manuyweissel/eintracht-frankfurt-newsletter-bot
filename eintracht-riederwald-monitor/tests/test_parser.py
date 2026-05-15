"""Parser + classifier tests for the bundled KW20/2026 fixture."""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import bot  # noqa: E402


FIXTURE_URL = (
    "https://nachwuchs.eintracht.de/news/"
    "wochenticker-das-nlz-auf-einen-klick-kw-20-2026-177449/"
)


@pytest.fixture(scope="module")
def article() -> bot.Article:
    html = (PROJECT_ROOT / "fixtures" / "example_kw20_2026.html").read_text(encoding="utf-8")
    return bot.extract_article_text(html, FIXTURE_URL)


@pytest.fixture(scope="module")
def cfg() -> bot.Config:
    return bot.Config(
        dry_run=True,
        check_weekday="wednesday",
        conflict_window_start=dt.time(18, 0),
        conflict_window_end=dt.time(20, 30),
        play_start_time=dt.time(20, 0),
        state_file=PROJECT_ROOT / "data" / "state.json",
        today=dt.date(2026, 5, 13),
    )


@pytest.fixture(scope="module")
def classified(article: bot.Article, cfg: bot.Config) -> list[bot.Match]:
    matches = bot.parse_matches(article)
    return [bot.classify_match(m, article, cfg) for m in matches]


def _find_u16(classified: list[bot.Match]) -> bot.Match:
    candidates = [m for m in classified if m.team == "U16"]
    assert candidates, "Expected to find a U16 match in the fixture"
    return candidates[0]


def test_article_metadata(article: bot.Article) -> None:
    assert "Wochenticker" in article.title
    assert article.year_hint == 2026


def test_u16_match_fields(classified: list[bot.Match]) -> None:
    m = _find_u16(classified)
    assert m.team == "U16"
    assert m.date == dt.date(2026, 5, 13)
    assert m.kickoff_time == dt.time(19, 0)
    assert m.opponent == "FSV Frankfurt"
    assert m.home_away_status == "H"
    assert m.competition == "B-Junioren Hessenliga"


def test_u16_classification_flags(classified: list[bot.Match]) -> None:
    m = _find_u16(classified)
    assert m.is_wednesday is True
    assert m.is_home is True
    assert m.is_likely_riederwald is True
    assert m.is_within_conflict_window is True
    assert m.is_relevant_conflict is True


def test_away_rows_are_not_relevant(classified: list[bot.Match]) -> None:
    # U15 vs FC Kalbach on 13. Mai 18:30 is an A row -> must not be flagged as a conflict.
    u15 = next(
        (
            m
            for m in classified
            if m.team == "U15" and m.kickoff_time == dt.time(18, 30)
        ),
        None,
    )
    assert u15 is not None, "Expected U15 18:30 row to be parsed"
    assert u15.home_away_status == "A"
    assert u15.is_relevant_conflict is False


def test_build_single_conflict_message(classified: list[bot.Match]) -> None:
    m = _find_u16(classified)
    text = bot.build_conflict_message([m])
    assert "Platz-Konflikt" in text
    assert "13.05.2026" in text
    assert "U16" in text
    assert "FSV Frankfurt" in text
    assert "19:00" in text
    assert "Riederwald" in text
    assert FIXTURE_URL in text


def test_build_multi_conflict_message(classified: list[bot.Match]) -> None:
    base = _find_u16(classified)
    other = bot.Match(
        team="U19",
        date=dt.date(2026, 5, 13),
        kickoff_time=dt.time(18, 30),
        opponent="Mainz 05",
        home_away_status="H",
        competition="DFB-Nachwuchsliga",
        article_title=base.article_title,
        article_url=base.article_url,
        evidence_text_snippet="",
        is_wednesday=True,
        is_home=True,
        is_likely_riederwald=True,
        is_within_conflict_window=True,
        is_relevant_conflict=True,
    )
    text = bot.build_conflict_message([base, other])
    assert "mehrere relevante" in text
    assert "U16 gegen FSV Frankfurt" in text
    assert "U19 gegen Mainz 05" in text
    assert "DFB-Nachwuchsliga" in text


def test_fingerprint_is_stable_under_reordering(classified: list[bot.Match]) -> None:
    relevant = [m for m in classified if m.is_relevant_conflict]
    assert relevant, "Fixture should have at least one relevant conflict"
    fp_a = bot.make_conflict_fingerprint(relevant)
    fp_b = bot.make_conflict_fingerprint(list(reversed(relevant)))
    assert fp_a == fp_b


def test_parse_german_date_year_inference() -> None:
    today = dt.date(2026, 5, 12)
    assert bot.parse_german_date(13, "Mai", today=today) == dt.date(2026, 5, 13)
    # Article from Dec viewed in Jan should NOT wrap forward.
    today = dt.date(2026, 1, 5)
    assert bot.parse_german_date(20, "Dezember", today=today) == dt.date(2026, 12, 20)


def test_parse_kickoff_time_variants() -> None:
    assert bot.parse_kickoff_time("19.00 Uhr") == dt.time(19, 0)
    assert bot.parse_kickoff_time("19:00 Uhr") == dt.time(19, 0)
    assert bot.parse_kickoff_time("19 Uhr") == dt.time(19, 0)
    assert bot.parse_kickoff_time("18.30 Uhr") == dt.time(18, 30)


# ---------------------------------------------------------------------------
# Page-data (Gatsby) path
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def pagedata_payload() -> dict:
    path = PROJECT_ROOT / "fixtures" / "example_kw20_2026_pagedata.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def listing_payload() -> dict:
    path = PROJECT_ROOT / "fixtures" / "example_news_listing_pagedata.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_article_html_from_pagedata_renders_table_and_headline(pagedata_payload: dict) -> None:
    title, html = bot.article_html_from_pagedata(pagedata_payload)
    assert title == "Wochenticker: Das NLZ auf einen Klick"
    assert "<table>" in html
    assert "FSV Frankfurt" in html
    assert "U16" in html
    assert "Riederwald" in html


def test_pagedata_synthesized_html_round_trips_through_parser(
    pagedata_payload: dict, cfg: bot.Config
) -> None:
    _, html = bot.article_html_from_pagedata(pagedata_payload)
    article = bot.extract_article_text(html, FIXTURE_URL)
    matches = bot.parse_matches(article)
    classified = [bot.classify_match(m, article, cfg) for m in matches]

    u16 = next(m for m in classified if m.team == "U16")
    assert u16.date == dt.date(2026, 5, 13)
    assert u16.kickoff_time == dt.time(19, 0)
    assert u16.opponent == "FSV Frankfurt"
    assert u16.home_away_status == "H"
    assert u16.competition == "B-Junioren Hessenliga"
    assert u16.is_relevant_conflict is True

    # Non-Wednesday and away rows must NOT be relevant
    assert all(
        not m.is_relevant_conflict
        for m in classified
        if not (m.team == "U16" and m.date == dt.date(2026, 5, 13))
    )


def test_find_recent_wochenticker_articles_filters_listing(
    cfg: bot.Config, listing_payload: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake_fetch(url: str, timeout: int, *, session=None) -> str:
        calls.append(url)
        if url.endswith("/page-data/news/page-data.json"):
            return json.dumps(listing_payload)
        return json.dumps({"result": {"pageContext": {"newsList": []}}})

    monkeypatch.setattr(bot, "fetch_url", fake_fetch)
    urls = bot.find_recent_wochenticker_articles(cfg)
    assert len(urls) == 2
    assert all("wochenticker-das-nlz-auf-einen-klick" in u for u in urls)
    assert all(u.startswith("https://nachwuchs.eintracht.de/news/") for u in urls)
    assert all(u.endswith("/") for u in urls)
    assert calls  # confirms the fake was wired in


def test_extract_article_via_pagedata_handles_full_pipeline(
    cfg: bot.Config, pagedata_payload: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_fetch(url: str, timeout: int, *, session=None) -> str:
        assert url.endswith("/page-data.json")
        return json.dumps(pagedata_payload)

    monkeypatch.setattr(bot, "fetch_url", fake_fetch)
    article = bot.extract_article_via_pagedata(cfg, FIXTURE_URL)
    assert article is not None
    assert "Wochenticker" in article.title
    matches = bot.parse_matches(article)
    u16 = [m for m in matches if m.team == "U16"]
    assert u16, "Expected U16 to be parsed from page-data fixture"
    assert u16[0].opponent == "FSV Frankfurt"


def test_listing_url_pagination_pattern(cfg: bot.Config) -> None:
    assert bot._build_listing_url(cfg, 1).endswith("/page-data/news/page-data.json")
    assert bot._build_listing_url(cfg, 2).endswith("/page-data/news/2/page-data.json")
    assert bot._build_listing_url(cfg, 5).endswith("/page-data/news/5/page-data.json")


def test_past_matches_are_excluded_by_default(article: bot.Article) -> None:
    cfg_future = bot.Config(
        dry_run=True,
        conflict_window_start=dt.time(18, 0),
        conflict_window_end=dt.time(20, 30),
        today=dt.date(2026, 5, 14),  # day after the fixture's Mittwoch
    )
    matches = [
        bot.classify_match(m, article, cfg_future) for m in bot.parse_matches(article)
    ]
    u16 = next(m for m in matches if m.team == "U16")
    assert u16.is_future_or_today is False
    assert u16.is_relevant_conflict is False, (
        "U16 13.05.2026 should not alert when run on 14.05.2026 by default"
    )


def test_include_past_matches_toggle(article: bot.Article) -> None:
    cfg_past = bot.Config(
        dry_run=True,
        conflict_window_start=dt.time(18, 0),
        conflict_window_end=dt.time(20, 30),
        today=dt.date(2026, 5, 14),
        include_past_matches=True,
    )
    matches = [
        bot.classify_match(m, article, cfg_past) for m in bot.parse_matches(article)
    ]
    u16 = next(m for m in matches if m.team == "U16")
    assert u16.is_relevant_conflict is True


def test_build_no_conflict_message_contains_expected_phrases() -> None:
    msg = bot.build_no_conflict_message(articles_scanned=5, check_date=dt.date(2026, 5, 14))
    assert msg.startswith("✅ Kein Platzkonflikt auf der Eintracht-Seite gefunden")
    assert "5 Wochenticker-Artikel geprüft" in msg
    assert "14.05.2026" in msg


def test_no_conflict_message_dedups_within_a_day() -> None:
    cfg_dedup = bot.Config(
        dry_run=False,
        send_no_conflict_notifications=True,
        signal_api_url="http://signal-api:8080",
        signal_sender_number="+491111111111",
        signal_group_id="group.test=",
        today=dt.date(2026, 5, 14),
    )

    sent: list[str] = []

    def fake_send(text: str, cfg: bot.Config) -> bool:
        sent.append(text)
        return True

    state: dict = {}
    original_send = bot.send_signal_message
    bot.send_signal_message = fake_send  # type: ignore[assignment]
    try:
        bot._maybe_send_no_conflict_message(cfg_dedup, state, articles_scanned=3)
        bot._maybe_send_no_conflict_message(cfg_dedup, state, articles_scanned=3)
    finally:
        bot.send_signal_message = original_send  # type: ignore[assignment]

    assert len(sent) == 1, "Same-day no-conflict messages must dedup to one"
    assert state.get("last_no_conflict_date") == "2026-05-14"


def test_logfmt_formatter_includes_extras(caplog: pytest.LogCaptureFixture) -> None:
    formatter = bot.LogfmtFormatter()
    record = bot.logger.makeRecord(
        name="bot",
        level=20,
        fn="bot.py",
        lno=0,
        msg="hello",
        args=(),
        exc_info=None,
        extra={"action": "test", "event": "ok", "count": 3, "phrase": "with space"},
    )
    formatted = formatter.format(record)
    assert "action=test" in formatted
    assert "event=ok" in formatted
    assert "count=3" in formatted
    assert 'phrase="with space"' in formatted
