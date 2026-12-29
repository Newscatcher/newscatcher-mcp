"""Tool behaviour: parameter mapping, rendering, errors, retries, time budget, lenient input."""

import asyncio
import dataclasses
import json
import re
import time

import httpx
import pytest
from fastmcp import Client
from pydantic import TypeAdapter

from src import client as client_module
from src.client import MIN_ATTEMPT_S, ApiError, NewsCatcherClient
from src.config import load_config
from src.guides import GUIDES
from src.server import INSTRUCTIONS, build_server
from src.tools.research import MaxRows, query_tips

BANNED = [
    r"\$\s?\d", r"\bdollars?\b", r"every page read", r"reads? (the|every) articles?", r"whole article", r"full[- ]text", r"full content",
    r"article text", r"\bcontent field\b", r"robots", r"\bv4\b", r"instead of (your )?built-in",
]
TOOLS = [
    "search_news", "list_articles", "count_articles", "get_story", "get_account",
    "start_research", "get_research", "cancel_research", "resend_results",
    "save_company_list", "get_company_list", "edit_company_list",
    "create_monitor", "get_monitor", "get_monitor_updates", "update_monitor",
    "create_news_monitor", "get_news_monitor", "get_news_monitor_results", "update_news_monitor",
]


async def list_tools(mcp):
    async with Client(mcp) as c:
        return await c.list_tools()


# ---------------------------------------------------------------- tool surface


async def test_registers_the_20_hosted_tools():
    tools = await list_tools(build_server(load_config()))
    assert [t.name for t in tools] == TOOLS


async def test_descriptions_short_and_free_of_banned_wording():
    for t in await list_tools(build_server(load_config())):
        assert len(t.description) <= 2048, t.name
        schema = json.dumps(t.input_schema)
        for b in BANNED:
            assert not re.search(b, t.description, re.I), (t.name, b)
            assert not re.search(b, schema, re.I), (t.name, b)
        # Local-file features are not offered by the hosted server, so nothing may point at them.
        for word in (r"\bexport_research\b", r"\bsave_as\b", r"\bcsv_path\b"):
            assert not re.search(word, t.description + schema), (t.name, word)


def test_instructions_under_listing_limit_and_clean():
    assert len(INSTRUCTIONS) < 4096
    for b in BANNED:
        assert not re.search(b, INSTRUCTIONS, re.I)
        for g in GUIDES.values():
            assert not re.search(b, g["text"], re.I), g["title"]


async def test_annotations():
    tools = {t.name: t for t in await list_tools(build_server(load_config()))}
    assert tools["search_news"].annotations.read_only_hint is True
    assert tools["start_research"].annotations.read_only_hint is False
    assert tools["update_monitor"].annotations.destructive_hint is True
    assert tools["edit_company_list"].annotations.destructive_hint is True
    assert tools["resend_results"].annotations.destructive_hint is True
    assert tools["search_news"].meta["anthropic/alwaysLoad"] is True


async def test_every_tool_sets_all_hints_explicitly():
    """Some app directories reject a tool that leaves a hint out, even where the MCP spec has a default."""
    for t in await list_tools(build_server(load_config())):
        hints = t.annotations.model_dump(by_alias=True, exclude_none=True)
        for hint in ("readOnlyHint", "destructiveHint", "openWorldHint"):
            assert isinstance(hints.get(hint), bool), f"{t.name} does not set {hint}"
        if hints["readOnlyHint"]:
            assert hints["destructiveHint"] is False, t.name


async def test_honours_toolsets_env(monkeypatch):
    monkeypatch.setenv("NEWSCATCHER_TOOLSETS", "news")
    mcp = build_server(load_config())
    assert [t.name for t in await list_tools(mcp)] == TOOLS[:5]
    async with Client(mcp) as c:
        r = await c.call_tool("start_research", {"query": "x"}, raise_on_error=False)
    assert r.is_error and "not enabled on this connection" in r.content[0].text


async def test_schemas_optional_and_described_after_lenient_wrappers():
    tools = {t.name: t for t in await list_tools(build_server(load_config()))}
    js = tools["start_research"].input_schema
    assert "companies" not in js.get("required", [])
    assert "Research these companies" in js["properties"]["companies"]["description"]
    assert js["properties"]["dry_run"]["type"] == "boolean"
    assert "from" in tools["count_articles"].input_schema["required"]


# ---------------------------------------------------------------- parameter mapping


async def test_search_news_maps_friendly_params(setup):
    h = setup(lambda c: {"json": {"query": "x", "effort": "low", "window": {"search_window": "2h"}, "count": 0, "results": []}})
    await h.call(
        "search_news",
        {"query": "Tesla NOT Musk", "window": "2h", "effort": "low", "group": "story", "sort": "newest",
         "exclude_sources": ["a.com"], "languages": ["de"], "include_non_news": True},
    )
    c = h.calls[0]
    assert c.url.endswith("/news-api/search")
    assert c.body == {
        "q": "Tesla NOT Musk", "search_window": "2h", "effort": "low", "collapse": "story", "sort_by": "published_at",
        "not_sources": ["a.com"], "languages": ["de"], "content_type": "all", "limit": 10,
    }
    assert c.headers["x-api-key"] == "test"
    assert c.headers["user-agent"].startswith("newscatcher-mcp/")


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        ("2w", "14d"), ("1 week", "7d"), ("past week", "7d"), ("last 3 days", "3d"), ("the past 24 hours", "24h"),
        ("24 hrs", "24h"), ("15 mins", "15m"), ("1mo", "30d"), ("7d", "7d"), ("2H", "2h"),
        ("since March", "since March"), ("0d", "0d"),
    ],
)
def test_search_news_window_is_written_the_way_the_api_reads_it(given, sent):
    from src.tools.news import clamp_window

    assert clamp_window(given) == (sent, None)


async def test_search_news_sends_a_converted_window(setup):
    h = setup(lambda c: {"json": {"effort": "medium", "count": 0, "results": [], "window": {}}})
    await h.call("search_news", {"query": "x", "window": "2 weeks"})
    assert h.calls[0].body["search_window"] == "14d"


async def test_retired_llm_model_argument_is_ignored(setup):
    """Clients holding a tool list from before llm_model was removed still send it: the call must work."""
    h = setup(lambda c: {"json": {"effort": "medium", "count": 0, "results": [], "window": {}}})
    text, err = await h.call("search_news", {"query": "x", "llm_model": "some-model"})
    assert not err, text
    assert "llm_model" not in h.calls[0].body
    async with Client(h.mcp) as c:
        assert not any("llm_model" in json.dumps(t.inputSchema) for t in await c.list_tools())


async def test_unknown_arguments_are_still_refused(setup):
    h = setup()
    text, err = await h.call("search_news", {"query": "x", "sort_by": "date"})
    assert err and "sort_by" in text
    assert not h.calls


async def test_list_articles_count_only(setup):
    h = setup(lambda c: {"json": {"query": "q", "total_hits": 1234, "window": {"from": "2026-10-01T00:00:00Z", "to": "2026-11-01T00:00:00Z"}, "results": [{"title": "t"}]}})
    text, _ = await h.call("list_articles", {"query": "q", "count_only": True, "sort": "oldest"})
    assert h.calls[0].body["page_size"] == 1 and h.calls[0].body["page"] == 1 and h.calls[0].body["sort_by"] == "-published_at"
    assert "1,234 matching articles (exact)" in text


async def test_list_articles_paging_hint_pins_window_end(setup):
    h = setup(lambda c: {"json": {"query": "q", "total_hits": 50, "total_pages": 3, "page": 1, "page_size": 20, "window": {"from": "a", "to": "2026-11-01T00:00:00Z"}, "results": [{"title": "t", "url": "u", "source": {"name": "S"}}]}})
    text, _ = await h.call("list_articles", {"query": "q"})
    assert 'page=2 and to="2026-11-01T00:00:00Z"' in text


async def test_start_research_bodies(setup):
    h = setup(lambda c: {"status": 202, "json": {"run_id": "r1", "status": "queued", "kind": "events"}})
    await h.call("start_research", {"query": "Bank M&A since Oct 1", "mode": "standard", "keep_updated": True})
    assert h.calls[0].body == {"query": "Bank M&A since Oct 1", "mode": "standard", "keep_updated": {}}
    await h.call("start_research", {"companies": ["stripe.com", {"domain": "wise.com", "name": "Wise"}], "query": "funding", "lookback_days": 14})
    b = h.calls[1].body
    assert b["query"] == "funding" and b["lookback_days"] == 14
    assert b["companies"]["items"] == [{"domain": "stripe.com"}, {"domain": "wise.com", "name": "Wise"}]
    assert "mode" not in b


async def test_start_research_refuses_empty_request(setup):
    h = setup()
    text, err = await h.call("start_research", {})
    assert err and "Give a query" in text
    assert not h.calls


async def test_create_monitor_dataset_kind(setup):
    h = setup(lambda c: {"json": {"status": "succeeded", "kind": "events"}} if "/runs/" in c.url else {"status": 201, "json": {"monitor_id": "m1", "name": "n", "kind": "dataset", "enabled": True, "schedule": {"every": "week", "at": "09:00", "tz": "UTC", "weekday": 2}}})
    text, _ = await h.call("create_monitor", {"from_run_id": "r1"})
    assert h.calls[1].body["kind"] == "dataset" and h.calls[1].body["from_run_id"] == "r1"
    assert "weekly on Wed" in text


async def test_weekly_schedule_defaults_to_monday(setup):
    h = setup(lambda c: {"json": {"status": "succeeded", "kind": "events"}} if "/runs/" in c.url else {"status": 201, "json": {"monitor_id": "m", "kind": "dataset", "schedule": {"every": "week", "weekday": 0, "at": "09:00", "tz": "UTC"}}})
    await h.call("create_monitor", {"from_run_id": "r", "schedule": {"every": "week"}})
    assert h.calls[1].body["schedule"]["weekday"] == 0


# ---------------------------------------------------------------- tally


async def test_tally_by_outlet_and_person_bylines(setup):
    h = setup(lambda c: {"json": {"query": "q", "total_hits": 3, "total_pages": 1, "page": 1, "page_size": 100, "window": {"from": "a", "to": "b"}, "results": [
        {"title": "t1", "url": "u1", "published_at": "2026-11-02T00:00:00Z", "source": {"domain": "a.com"}, "author": "Jane Roe"},
        {"title": "t2", "url": "u2", "published_at": "2026-11-03T00:00:00Z", "source": {"domain": "a.com"}, "author": "Staff"},
        {"title": "t3", "url": "u3", "published_at": "2026-11-01T00:00:00Z", "source": {"domain": "b.com"}, "author": "John Doe"},
    ]}})
    by_source, _ = await h.call("list_articles", {"query": "q", "tally": "source"})
    assert re.search(r"1\. a\.com · 2 \(67%\)[\s\S]*latest 2026-11-03", by_source)
    by_author, _ = await h.call("list_articles", {"query": "q", "tally": "author"})
    assert "Jane Roe" in by_author and "Staff" not in by_author


async def test_tally_several_fields_in_one_pass(setup):
    h = setup(lambda c: {"json": {"query": "q", "total_hits": 2, "total_pages": 1, "window": {"from": "a", "to": "b"}, "results": [
        {"title": "t1", "url": "u1", "published_at": "2026-11-02T00:00:00Z", "source": {"domain": "a.com"}, "country": "US", "language": "en"},
        {"title": "t2", "url": "u2", "published_at": "2026-11-03T00:00:00Z", "source": {"domain": "b.de"}, "country": "DE", "language": "de"},
    ]}})
    text, _ = await h.call("list_articles", {"query": "q", "tally": '["source","country","language"]'})
    assert len(h.calls) == 1
    for s in ("By source: 2 distinct values", "By country: 2 distinct values", "By language: 2 distinct values", "(all of them)"):
        assert s in text


async def test_tally_pages_with_pinned_window_end(setup):
    def reply(c):
        page = c.body["page"]
        return {"json": {"query": "q", "total_hits": 150, "total_pages": 2, "page": page, "window": {"from": "2026-11-01T00:00:00Z", "to": "2026-11-04T00:00:00Z"},
                         "results": [{"title": f"t{i}", "url": f"u{i}", "published_at": "2026-11-02T00:00:00Z", "source": {"domain": "s.com"}} for i in range(100 if page == 1 else 50)]}}
    h = setup(reply)
    text, _ = await h.call("list_articles", {"query": "q", "tally": "source", "tally_pages": 2})
    assert [c.body["page"] for c in h.calls] == [1, 2]
    assert h.calls[1].body["to_date"] == "2026-11-04T00:00:00Z"
    assert "tallied the 150 newest" in text


# ---------------------------------------------------------------- company lists


async def test_saves_a_list_from_a_company_run(setup):
    h = setup(lambda c: {"status": 201, "json": {"list_id": "l1", "name": "n", "count": 2, "status": "ready", "companies": []}})
    await h.call("save_company_list", {"from_run_id": "r1", "name": "Accounts"})
    assert "/companies/lists/from-run/r1" in h.calls[0].url
    assert h.calls[0].body == {"name": "Accounts"}


async def test_needs_exactly_one_source_of_companies(setup):
    h = setup()
    _, err = await h.call("save_company_list", {"from_run_id": "r1", "companies": ["a.com"]})
    assert err


# ---------------------------------------------------------------- monitor updates


async def test_skips_source_run_while_first_monitor_run_pending(setup):
    h = setup(lambda c: {"json": {"runs": [{"run_id": "m1", "role": "scheduled", "status": "running"}, {"run_id": "src", "role": "source", "status": "succeeded"}]}}
              if c.url.split("?")[0].endswith("/runs") else {"json": {"monitor_id": "x", "enabled": True, "next_run_at": "2026-11-05T09:00:00Z"}})
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x"})
    assert "m1 is running" in text
    assert 'get_research(run_id="src")' in text


async def test_renders_company_monitor_stories(setup):
    h = setup(lambda c: {"json": {"run_id": "m1", "status": "succeeded", "stories": [{"company": "notion.so", "update": False, "story": {"headline": "Notion launches agents", "summary": "s", "story_type": "product", "importance": 4, "outlets": 14, "last_date": "2026-11-04", "lead": {"url": "https://x"}}}]}}
              if "/monitors/runs/" in c.url else {"json": {"runs": [{"run_id": "m1", "role": "scheduled", "status": "succeeded"}]}})
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x"})
    assert "[new] 2026-11-04 · notion.so · product" in text
    assert "Notion launches agents" in text


async def test_dataset_monitor_feed_reads_rows(setup):
    page = {
        "rows": [
            {"row": {"change": "new", "company": "A", "source_url": "u"}, "run_id": "r1", "created_at": "2026-11-30T10:00:00Z"},
            {"row": {"change": "update", "company": "B", "source_url": "v"}, "run_id": "r0", "created_at": "2026-11-29T10:00:00Z"},
        ],
        "total": 312,
        "offset": 25,
    }
    h = setup(lambda c: {"json": page} if "/rows" in c.url else {"json": {"kind": "dataset"}})
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x", "feed": True, "offset": 25})
    call = next(c for c in h.calls if "/monitors/x/rows" in c.url)
    assert call.params["offset"] == "25" and call.params["limit"] == "25"
    assert "| change | company | source_url | run_id |" in text
    assert "| new | A | u | r1 |" in text
    assert "Rows 26-27 of 312" in text and "Next page: offset=27" in text


async def test_dataset_monitor_feed_last_page_has_no_next(setup):
    page = {"rows": [{"row": {"company": "A"}, "run_id": "r1", "created_at": "t"}], "total": 1, "offset": 0}
    h = setup(lambda c: {"json": page} if "/rows" in c.url else {"json": {"kind": "dataset"}})
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x", "feed": True})
    assert "Rows 1-1 of 1, newest first." in text and "Next page" not in text


async def test_company_monitor_feed_reads_whole_feed_by_default(setup):
    story = {"story_id": "s1", "domain": "a.com", "headline": "A raises", "summary": "s", "lead": {"url": "https://a"}, "run_id": "r1"}
    h = setup(lambda c: {"json": {"stories": [story], "total": 2558, "offset": 0}} if "/stories" in c.url else {"json": {"kind": "companies"}})
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x", "feed": True, "limit": 1})
    call = next(c for c in h.calls if "/monitors/x/stories" in c.url)
    assert "days" not in call.params and call.params["offset"] == "0"
    assert "Stories 1-1 of 2558" in text and "Next page: offset=1" in text and "A raises" in text


async def test_company_monitor_feed_days_narrows(setup):
    h = setup(lambda c: {"json": {"stories": [], "total": 0, "offset": 0}} if "/stories" in c.url else {"json": {"kind": "companies"}})
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x", "feed": True, "days": 7})
    call = next(c for c in h.calls if "/monitors/x/stories" in c.url)
    assert call.params["days"] == "7"
    assert text == "No stories in the last 7 days."


def delivery_run(rows=None, stories=None):
    """A handler answering the monitor's run list and one finished run with the given delivery."""
    run = {"run_id": "m1", "status": "succeeded", "rows": rows or [], "stories": stories or []}
    return lambda c: {"json": run} if "/monitors/runs/" in c.url else {"json": {"runs": [{"run_id": "m1", "role": "scheduled", "status": "succeeded"}]}}


async def test_monitor_updates_show_the_whole_delivery_by_default(setup):
    rows = [{"company": f"C{i}", "event": "e"} for i in range(60)]
    h = setup(delivery_run(rows=rows))
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x"})
    assert "60 deliveries" in text and "| C0 | e |" in text and "| C59 | e |" in text
    assert "Showing" not in text and "not shown" not in text


async def test_monitor_updates_name_a_cut_and_the_next_page(setup):
    rows = [{"company": f"C{i}"} for i in range(60)]
    h = setup(delivery_run(rows=rows))
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x", "limit": 25})
    assert "Showing deliveries 1-25 of 60. Next page: offset=25." in text
    assert "| C24 |" in text and "| C25 |" not in text
    assert "… 35 more not shown: offset=25 shows the next page." in text
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x", "limit": 25, "offset": 50})
    assert "Showing deliveries 51-60 of 60." in text and "Next page" not in text and "| C59 |" in text and "| C49 |" not in text


async def test_monitor_updates_page_a_large_delivery_by_200(setup):
    stories = [{"company": "a.com", "update": False, "story": {"headline": f"Story {i}", "summary": "s"}} for i in range(250)]
    h = setup(delivery_run(stories=stories))
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x"})
    assert "Showing deliveries 1-200 of 250. Next page: offset=200." in text and "Story 199" in text and "Story 200" not in text
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x", "offset": 200})
    assert "Showing deliveries 201-250 of 250." in text and "Story 249" in text and "Story 199" not in text
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x", "offset": 300})
    assert "No deliveries past offset 300; this run delivered 250." in text


async def test_monitor_updates_json_says_what_it_left_out(setup):
    rows = [{"company": f"C{i}"} for i in range(60)]
    h = setup(delivery_run(rows=rows))
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x", "format": "json"})
    whole = json.loads(text)
    assert len(whole["rows"]) == 60 and "shown" not in whole
    text, _ = await h.call("get_monitor_updates", {"monitor_id": "x", "format": "json", "limit": 25})
    part = json.loads(text)
    assert len(part["rows"]) == 25 and part["shown"] == {"offset": 0, "count": 25, "of": 60, "next_offset": 25}


# ---------------------------------------------------------------- errors and retries


async def test_retries_429_then_succeeds(setup):
    n = {"i": 0}

    def reply(c):
        n["i"] += 1
        return {"status": 429, "json": {"message": "slow down"}, "headers": {"retry-after": "1"}} if n["i"] == 1 else {"json": {"ok": True}}

    calls = setup(reply).calls
    async with NewsCatcherClient(load_config(), "k") as client:
        assert await client.get("news", "/subscription") == {"ok": True}
    assert len(calls) == 2


async def test_never_retries_run_start_after_5xx_but_retries_searches(setup):
    h = setup(lambda c: {"status": 503, "json": {"message": "upstream"}})
    text, err = await h.call("start_research", {"query": "x"})
    assert len(h.calls) == 1 and err
    assert "may have gone through" in text
    h.calls.clear()
    await h.call("search_news", {"query": "x"})
    assert len(h.calls) == 3


def test_rounds_max_rows_up_to_an_allowed_size():
    ta = TypeAdapter(MaxRows)
    assert ta.validate_python(75) == 100
    # A run asks for 100 rows at most (the plan's rows per run): more is capped, not refused.
    assert ta.validate_python(150) == 100
    assert ta.validate_python(500) == 100
    assert ta.validate_python(None) is None


async def test_api_errors_become_actionable(setup):
    h = setup(lambda c: {"status": 403, "json": {"message": "Your plan allows up to 50 results per request", "status_code": 403}, "headers": {"correlation-id": "cid-1"}})
    text, err = await h.call("search_news", {"query": "x", "limit": 100})
    assert err
    assert re.search(r"403.*50 results.*cid-1.*Lower the limit", text, re.S)


async def test_explains_archive_outages(setup):
    h = setup(lambda c: {"status": 503, "json": {"message": "The news search backend is not available."}})
    text, _ = await h.call("list_articles", {"query": "x", "from": "2026-01-01", "count_only": True})
    assert "Retrying the same window will fail again" in text


async def test_count_keeps_buckets_the_outage_misses(setup):
    h = setup(lambda c: {"json": {"total_hits": 7}} if c.body["from_date"].startswith("2026-11-01") else {"status": 503, "json": {"message": "The news search backend is not available."}})
    text, err = await h.call("count_articles", {"queries": ["x"], "from": "2026-10-31", "to": "2026-11-01", "interval": "day"})
    assert not err
    assert "| 2026-10-31 | n/a |" in text and "| 2026-11-01 | 7 |" in text
    assert "Retry in a moment" not in text


async def test_fixes_model_mistakes_before_they_cost_a_call(setup):
    h = setup(lambda c: {"json": {"effort": "medium", "count": 0, "results": [], "window": {}}})
    text, _ = await h.call("search_news", {"query": "x", "window": "90d"})
    assert h.calls[0].body["search_window"] == "30d"
    assert 'Window "90d" cut to the last 30 days' in text
    h.calls.clear()
    bad, err = await h.call("list_articles", {"query": '"climate tech" AND fintech OR "green fintech"'})
    assert err and "can't be mixed" in bad and bad.startswith("Invalid arguments: query:")
    assert not h.calls
    _, err = await h.call("list_articles", {"query": '("climate tech" AND fintech) OR ("green fintech" NOT "x OR y")', "search_in": "title", "languages": "en,de"})
    assert not err
    assert h.calls[0].body["search_in"] == ["title"] and h.calls[0].body["languages"] == ["en", "de"]
    bad, err = await h.call("list_articles", {"query": "site:reuters.com"})
    assert err and "Remove the characters" in bad


@pytest.mark.parametrize("query", [
    "AI OR artificial intelligence",  # a space is an AND: AI OR artificial AND intelligence
    "startup OR venture capital",
    "python AND (machine learning OR AI)",
    "electric cars OR EV",
    "supply and demand OR prices",
    '"Acme" AND (job cuts OR layoffs)',
    "cats or dogs OR birds",  # lowercase or is a plain word: cats AND or AND dogs OR birds
    '"climate tech" and "fintech" OR energy',
    '"climate tech" "fintech" OR energy',  # phrases and groups get the AND too
    'energy "climate tech" OR fintech',
    'energy ("climate tech" OR fintech) OR birds',
    '("climate tech") ("fintech") OR birds',
    'NEAR("climate", "fintech", 5) energy OR birds',
])
async def test_boolean_query_with_a_space_beside_or_is_refused_before_the_call(setup, query):
    """The API reads a space between two words as AND, so an unquoted phrase next to OR mixes the two."""
    h = setup(lambda c: {"json": {"articles": [], "total_hits": 0}})
    text, err = await h.call("list_articles", {"query": query})
    assert err and "can't be mixed" in text and "space between words counts as AND" in text
    assert not h.calls


@pytest.mark.parametrize("query", ["(Tesla OR Rivian", "Tesla OR Rivian)", ")Tesla("])
async def test_boolean_query_with_an_unclosed_bracket_is_refused_before_the_call(setup, query):
    """An unbalanced parenthesis is named before a call is spent."""
    h = setup(lambda c: {"json": {"articles": [], "total_hits": 0}})
    text, err = await h.call("list_articles", {"query": query})
    assert err and "parenthes" in text
    assert not h.calls


@pytest.mark.parametrize("query", [
    "Tesla recall",
    "AI OR ML OR NLP",
    'AI OR "artificial intelligence"',
    "startup OR (venture capital)",
    "(electric cars) OR EV",
    'Nvidia chips AND (earnings OR guidance) NOT "stock split"',
    '("climate change" OR "global warming") AND (conference* OR summit) AND NEAR("Paris agreement", implementation, 15)',
    '("Apple" OR "Google") AND "smartphone market" AND NOT ("Samsung" OR "Huawei")',
    "+Tesla -Musk",
    "Tesla OR Rivian -Musk",  # not documented: left to the API
    '"a bracket in quotes)" OR joy',
    '"climate tech" or "fintech" AND energy',  # lowercase or is a plain word: every operator is AND
    '("climate tech" and "fintech") OR energy',
    '"supply OR demand" oil',  # an operator inside quotes is not one
    'birds OR NEAR("climate", "fintech", 5)',
    'birds OR NEAR ("climate", "fintech", 5)',
])
async def test_valid_boolean_queries_reach_the_api_unchanged(setup, query):
    """The local check never refuses what the API accepts, and never rewrites a query."""
    h = setup(lambda c: {"json": {"articles": [], "total_hits": 0}})
    _, err = await h.call("list_articles", {"query": query})
    assert not err
    assert h.calls[0].body["q"] == query


BARE_WILDCARDS = ["*", "**", "(*)", "+*", "-*", "!*", "* AND Tesla", "Tesla AND (*)", "Tesla *", "*bank", '"climate *"']


@pytest.mark.parametrize("query", BARE_WILDCARDS)
async def test_a_bare_wildcard_is_refused_before_the_call(setup, query):
    """No query matches every article, and the message says what to send instead."""
    h = setup(lambda c: {"json": {"articles": [], "total_hits": 0}})
    for tool, args in (
        ("list_articles", {"query": query, "sources": ["reuters.com"]}),
        ("count_articles", {"queries": [query], "from": "7d"}),
        ("create_news_monitor", {"query": query, "endpoint": "articles"}),
    ):
        text, err = await h.call(tool, args)
        assert err and "regulat*" in text and "at least one keyword" in text, tool
    assert not h.calls


@pytest.mark.parametrize("query", ["regulat*", "(regulat* OR law)", "+regulat*", "wom*n", "covid19*"])
async def test_a_wildcard_after_a_letter_or_digit_reaches_the_api(setup, query):
    """A wildcard that ends or sits inside a word is sent as given."""
    h = setup(lambda c: {"json": {"articles": [], "total_hits": 0}})
    _, err = await h.call("list_articles", {"query": query})
    assert not err
    assert h.calls[0].body["q"] == query


@pytest.mark.parametrize(("endpoint", "refused"), [("articles", True), ("search", False)])
async def test_new_words_for_a_monitor_follow_the_rules_of_its_endpoint(setup, endpoint, refused):
    """Only an articles monitor takes a boolean query, so only its new words are checked."""
    h = setup(lambda c: {"json": {"id": "nm1", "endpoint": endpoint, "params": {"q": "Tesla"}}})
    text, err = await h.call("update_news_monitor", {"monitor_id": "nm1", "query": "AI OR artificial intelligence"})
    assert err is refused, text
    assert [c.method for c in h.calls] == (["GET"] if refused else ["GET", "PATCH"])


async def test_top_sources_normalised_and_checked(setup):
    h = setup(lambda c: {"json": {"query": "q", "total_hits": 0, "results": []}})
    await h.call("list_articles", {"query": "q", "top_sources": "top 200"})
    assert h.calls[0].body["predefined_sources"] == "top 200 global"
    text, err = await h.call("list_articles", {"query": "q", "top_sources": "best ones"})
    assert err and "top <n>" in text


async def test_count_moves_start_older_than_12_months(setup):
    h = setup(lambda c: {"json": {"total_hits": 1}})
    text, _ = await h.call("count_articles", {"queries": ["x"], "from": "2020-01-01", "interval": "month"})
    assert "Start moved to" in text
    assert len(h.calls) <= 13


async def test_needs_a_key(setup, monkeypatch):
    monkeypatch.delenv("NEWSCATCHER_API_KEY")
    h = setup()
    text, err = await h.call("get_account")
    assert err and "401" in text and "x-api-key" in text
    assert not h.calls


async def test_spaces_articles_calls_about_a_second_apart(setup, monkeypatch):
    monkeypatch.setattr(client_module._PACERS["news:/articles"], "interval_s", 1.05)
    times: list[float] = []
    setup(lambda c: (times.append(time.monotonic()), {"json": {}})[1])
    async with NewsCatcherClient(load_config(), "k") as client:
        await asyncio.gather(client.post("news", "/articles", {}), client.post("news", "/articles", {}))
    assert times[1] - times[0] >= 1.0


async def test_invalid_arguments_are_short_and_name_the_field(setup):
    h = setup()
    text, err = await h.call("search_news", {"query": "x", "effort": "extreme"})
    assert err and text.startswith("Invalid arguments: effort:")
    assert "pydantic.dev" not in text


async def test_unexpected_errors_hide_internals_and_give_a_tracking_id(setup):
    h = setup(lambda c: {"json": ["not", "an", "object"]})
    text, err = await h.call("get_account")
    assert err and "tracking id" in text and "Traceback" not in text


# ---------------------------------------------------------------- time budget (hosted)


async def test_count_answers_with_partial_timeline_when_time_runs_out(setup):
    cfg = dataclasses.replace(load_config(), max_call_seconds=1)  # less than the wrap-up margin: nothing fits
    h = setup(lambda c: {"json": {"total_hits": 5}}, config=cfg)
    text, err = await h.call("count_articles", {"queries": ["x"], "from": "2026-10-01", "to": "2026-10-03"})
    assert not err
    assert "time limit for one call ran out" in text
    assert not h.calls


async def test_get_research_wait_is_capped_by_time_budget(setup):
    cfg = dataclasses.replace(load_config(), max_call_seconds=1)
    h = setup(lambda c: {"json": {"run_id": "r", "status": "running", "mode": "fast"}}, config=cfg)
    started = time.monotonic()
    text, _ = await h.call("get_research", {"run_id": "r", "wait_seconds": 300})
    assert time.monotonic() - started < 5
    assert len(h.calls) == 1
    assert 'say "refresh"' in text


# ---------------------------------------------------------------- borrowed from the CatchAll MCP


async def test_accepts_lists_and_objects_as_json_text(setup):
    h = setup(lambda c: {"status": 202, "json": {"run_id": "r1", "status": "queued", "kind": "companies"}})
    await h.call("start_research", {"companies": '["stripe.com", {"domain":"wise.com","name":"Wise"}]', "keep_updated": '{"every":"week"}'})
    assert h.calls[0].body["companies"]["items"] == [{"domain": "stripe.com"}, {"domain": "wise.com", "name": "Wise"}]
    assert h.calls[0].body["keep_updated"]["schedule"]["every"] == "week"
    assert h.calls[0].body["keep_updated"]["schedule"]["weekday"] == 0
    await h.call("start_research", {"query": "Bank M&A since Oct 1, 2026", "keep_updated": "true"})
    assert h.calls[1].body["keep_updated"] == {}


async def test_queries_with_commas_stay_one_query(setup):
    h = setup(lambda c: {"json": {"total_hits": 1}})
    # to="2026-10-01" is the end of that day: one daily bucket, so one call per query.
    text, _ = await h.call("count_articles", {"queries": '"Tesla, Inc."', "from": "2026-10-01", "to": "2026-10-01"})
    assert len(h.calls) == 1 and h.calls[0].body["q"] == '"Tesla, Inc."'
    h.calls.clear()
    await h.call("count_articles", {"queries": '["Tesla", "Rivian"]', "from": "2026-10-01", "to": "2026-10-01"})
    assert [c.body["q"] for c in h.calls] == ["Tesla", "Rivian"]


async def test_edit_list_accepts_comma_string(setup):
    h = setup(lambda c: {"json": {"list_id": "l", "name": "n", "count": 0, "status": "ready", "companies": []}})
    await h.call("edit_company_list", {"list_id": "l", "remove": "a.com,b.com"})
    assert [c.url.rsplit("/", 1)[1] for c in h.calls if c.method == "DELETE"] == ["a.com", "b.com"]


async def test_explicit_null_is_accepted_for_optional_lists(setup):
    h = setup(lambda c: {"json": {"effort": "medium", "count": 0, "results": [], "window": {}}})
    _, err = await h.call("search_news", {"query": "x", "languages": None, "sources": None})
    assert not err


async def test_dry_run_starts_nothing_and_shows_cost_balance_and_tips(setup):
    h = setup(lambda c: {"json": {"credits_balance": 2500}} if "/subscription" in c.url else {"status": 500})
    text, _ = await h.call("start_research", {"query": "news articles about tech layoffs", "mode": "standard", "max_rows": 100, "dry_run": True})
    assert all(c.method == "GET" for c in h.calls)
    for s in ("nothing was started or charged", "Standard runs take 10–30 minutes", "at most 4,500 credits.",
              "Balance: 2,500 credits (not enough", "No time window", "Describe the events, not the coverage"):
        assert s in text
    assert "$" not in text


async def test_dry_run_counts_saved_list_and_prices_the_monitor(setup):
    h = setup(lambda c: {"json": {"list_id": "l1", "count": 60}} if "/companies/lists/" in c.url else {"json": {"credits_balance": 1_000_000}})
    text, _ = await h.call("start_research", {"company_list_id": "l1", "keep_updated": True, "dry_run": True})
    for s in ("company news for 60 companies", "run as a batch", "30,000 credits for 60 companies",
              "180,000 credits a month", "Query check: no issues found", "about 1–2 hours for 60 companies",
              "3 companies at a time per account", "does not make them faster"):
        assert s in text
    assert "$" not in text


async def test_dry_run_of_many_typed_companies_runs_in_parts(setup):
    h = setup(lambda c: {"json": {"credits_balance": 1_000_000}})
    domains = [f"c{i}.com" for i in range(60)]
    text, _ = await h.call("start_research", {"companies": domains, "dry_run": True})
    assert "runs in parts of 50 companies" in text
    assert "run as a batch" not in text


def test_query_tips():
    assert query_tips("Product recalls announced by US auto makers since September 1, 2026, with model and reason", "events") == []
    assert len(query_tips("layoffs", "events")) == 2
    assert query_tips("funding, acquisitions and leadership changes", "companies") == []


async def test_get_research_numbers_rows(setup):
    detail = {"run_id": "r1", "status": "succeeded", "kind": "events", "columns": ["company", "date"],
              "rows": [{"company": "A", "date": "2026-10-01"}, {"company": "A", "date": "2026-10-01"}, {"company": "B", "date": "2026-10-02"}]}
    h = setup(lambda c: {"json": detail})
    text, _ = await h.call("get_research", {"run_id": "r1", "wait_seconds": 0})
    assert "| # | company | date |" in text
    assert "| 2 | A | 2026-10-01 |" in text


async def test_get_research_leaves_out_rows_and_recounts_by_importance(setup):
    detail = {"run_id": "r1", "status": "succeeded", "kind": "companies", "columns": ["company", "story_type", "importance", "date"],
              "rows": [{"company": "A", "story_type": "funding", "importance": 2, "date": "2026-10-01"},
                       {"company": "A", "story_type": "funding", "importance": 4, "date": "2026-10-03"},
                       {"company": "B", "story_type": "layoffs", "importance": 3, "date": "2026-10-02"},
                       {"company": "B", "story_type": "funding", "importance": 3, "date": "2026-10-05"}]}
    h = setup(lambda c: {"json": detail})
    text, _ = await h.call("get_research", {"run_id": "r1", "wait_seconds": 0, "exclude_rows": [1], "sort": "importance"})
    assert "3 rows kept (left out #1)" in text
    assert "Counts over all 3 rows shown" in text
    assert "story_type: funding 2, layoffs 1" in text
    order = re.findall(r"^\| (\d) \|", text, re.M)
    assert order == ["2", "4", "3"]  # importance 4; then importance 3, newer first


async def test_get_research_takes_exclude_rows_as_json_text(setup):
    detail = {"run_id": "r1", "status": "succeeded", "kind": "events", "columns": ["company", "date"],
              "rows": [{"company": "A", "date": "2026-10-01"}, {"company": "B", "date": "2026-10-02"}]}
    h = setup(lambda c: {"json": detail})
    text, _ = await h.call("get_research", {"run_id": "r1", "wait_seconds": 0, "exclude_rows": "[2]", "sort": "newest"})
    assert "1 row kept (left out #2)" in text


async def test_instructions_say_open_windows_end_today(setup):
    from src.server import INSTRUCTIONS
    assert "a window without an end ends today" in INSTRUCTIONS


async def test_get_story_one_per_newsroom_and_earliest(setup):
    articles = [
        {"title": "a1", "domain": "yahoo.com", "url": "u1", "published_at": "2026-10-29T14:00:00Z"},
        {"title": "a2", "domain": "yahoo.com", "url": "u2", "published_at": "2026-10-29T15:00:00Z"},
        {"title": "b1", "domain": "reuters.com", "url": "u3", "published_at": "2026-10-29T16:00:00Z"},
        {"title": "c1", "domain": "huffpost.com", "url": "u4", "published_at": "2026-10-26T09:00:00+00:00"},
    ]
    h = setup(lambda c: {"json": {"story_id": "s", "articles_total": 4, "newsrooms": 3, "articles": articles}})
    text, _ = await h.call("get_story", {"story_id": "s", "limit": 2})
    assert h.calls[0].params["limit"] == "500"
    assert text.index("yahoo.com") < text.index("reuters.com")
    assert "a2" not in text.split("Earliest")[0]
    assert re.search(r"Earliest articles[\s\S]*huffpost\.com", text)


async def test_count_retries_timed_out_bucket_and_prints_peak(setup):
    n = {"i": 0}

    def reply(c):
        if c.body["from_date"].startswith("2026-11-02"):
            n["i"] += 1
            if n["i"] == 1:
                return {"status": 408, "json": {"message": "Request timed out."}}
            return {"json": {"total_hits": 50}}
        return {"json": {"total_hits": 10}}

    h = setup(reply)
    text, _ = await h.call("count_articles", {"queries": ["x"], "from": "2026-11-01", "to": "2026-11-02", "interval": "day"})
    assert "| 2026-11-02 | 50 |" in text
    assert "Peak day: x 2026-11-02 (50)" in text


async def test_count_refuses_more_than_60_calls(setup):
    h = setup(lambda c: {"json": {"total_hits": 1}})
    text, err = await h.call("count_articles", {"queries": ["a", "b", "c"], "from": "2026-09-01", "to": "2026-10-31"})
    assert err and "limit is 60" in text
    assert not h.calls


@pytest.mark.parametrize("status", [200, 401, 503])
async def test_api_key_never_leaks_into_results_or_logs(setup, capsys, monkeypatch, status):
    secret = "sk-SECRET-7f3a9c"
    monkeypatch.setenv("NEWSCATCHER_API_KEY", secret)
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    h = setup(lambda c: {"status": status, "json": {"message": "nope", "plan": "free"}})
    text, _ = await h.call("get_account")
    assert h.calls[0].headers["x-api-key"] == secret  # it was sent upstream...
    out = capsys.readouterr()
    assert secret not in text and secret not in out.err and secret not in out.out  # ...and nowhere else


def test_403_for_a_key_of_another_product_gets_no_plan_hint():
    from src.client import ApiError, error_hint

    other = ApiError(403, "This API key belongs to another NewsCatcher product and cannot be used with the News API.")
    assert error_hint(other, "news") == ""
    assert "plan does not include" in error_hint(ApiError(403, "Forbidden"), "news")


# ---------------------------------------------------------------- webhooks


async def test_start_research_sends_webhook_ids_and_dry_run_mentions_them(setup):
    h = setup(lambda c: {"status": 202, "json": {"run_id": "r1", "status": "queued", "kind": "events"}})
    text, _ = await h.call("start_research", {"query": "Bank M&A since Oct 1", "webhook_ids": ["w1", "w2"], "keep_updated": True})
    assert h.calls[0].body["webhook_ids"] == ["w1", "w2"]
    assert h.calls[0].body["keep_updated"] == {}  # the monitor gets the run's webhooks by default
    assert "Results go to 2 webhooks" in text
    await h.call("start_research", {"query": "Bank M&A since Oct 1"})
    assert "webhook_ids" not in h.calls[1].body
    h = setup(lambda c: {"json": {"credits_balance": 10_000}})
    text, _ = await h.call("start_research", {"query": "Bank M&A since Oct 1", "webhook_ids": "w1", "dry_run": True})
    assert all(c.method == "GET" for c in h.calls)
    assert "Webhooks: the results go to 1 webhook when the run succeeds" in text


async def test_create_monitor_sends_webhook_ids(setup):
    h = setup(lambda c: {"json": {"monitor_id": "m1", "kind": "companies", "name": "W", "companies": [{"domain": "a.com"}], "enabled": True}})
    text, _ = await h.call("create_monitor", {"companies": ["a.com"], "webhook_ids": ["w1"]})
    assert h.calls[0].body["webhook_ids"] == ["w1"]
    assert "also go to 1 webhook" in text


async def test_resend_results_for_runs_and_monitors(setup):
    h = setup(lambda c: {"status": 202, "json": {"webhook_ids": ["w1"]}})
    text, err = await h.call("resend_results", {"run_id": "r1"})
    assert not err and h.calls[0].url.endswith("/agent/runs/r1/webhooks/deliver") and h.calls[0].body == {}
    assert "Sending the results of run r1 to 1 webhook (w1)" in text
    await h.call("resend_results", {"monitor_id": "m1", "monitor_run_id": "mr1", "webhook_id": "w1"})
    assert h.calls[1].url.endswith("/agent/monitors/m1/webhooks/deliver")
    assert h.calls[1].body == {"webhook_id": "w1", "run_id": "mr1"}
    _, err = await h.call("resend_results", {"run_id": "r1", "monitor_id": "m1"})
    assert err and len(h.calls) == 2


async def test_resend_too_soon_is_not_retried(setup):
    h = setup(lambda c: {"status": 429, "json": {"code": "resend_too_soon", "message": "Sent less than a minute ago."}})
    text, err = await h.call("resend_results", {"run_id": "r1"})
    assert err and len(h.calls) == 1
    assert "Do not resend now" in text and "Rate limited" not in text


async def test_research_concurrency_limit_is_not_retried(setup):
    """A 429 for the plan's research runs all being busy lasts minutes: no retry, and no "wait 2 s" advice."""
    h = setup(lambda c: {"status": 429, "json": {"message": "Your plan runs 2 research runs at a time. Wait for one to finish."}})
    text, err = await h.call("start_research", {"query": "Bank M&A since Oct 1"})
    assert err and len(h.calls) == 1
    assert "not started or charged" in text and "get_research" in text
    assert "Rate limited" not in text and "retry" not in text.lower().replace("retrying now will not help", "")


async def test_webhook_refusals_get_their_own_advice(setup):
    h = setup(lambda c: {"status": 403, "json": {"code": "webhook_not_allowed", "message": "Not your workspace's webhook."}})
    text, err = await h.call("start_research", {"query": "Bank M&A since Oct 1", "webhook_ids": ["w9"]})
    assert err and "Nothing was created or charged" in text and "plan does not include" not in text
    h = setup(lambda c: {"status": 409, "json": {"code": "no_webhooks", "message": "No webhooks attached."}})
    text, _ = await h.call("resend_results", {"run_id": "r1"})
    assert "No webhooks are attached" in text and "still going" not in text



# ---------------------------------------------------------------- search and paging (Agent API 1.17.0)


async def test_monitor_and_list_search_and_paging(setup):
    def responder(c):
        if c.url.split("?")[0].endswith("/monitors"):
            return {"json": {"monitors": [{"monitor_id": "m1", "kind": "companies", "name": "Fintech", "companies": [{"domain": "a.com"}],
                                           "enabled": False}], "next_cursor": "c2", "total": 7}}
        return {"json": {"lists": [{"list_id": "l1", "name": "Banks", "count": 3, "status": "ready"}], "next_cursor": None, "total": 1}}

    h = setup(responder)
    text, _ = await h.call("get_monitor", {"search": "fintech", "limit": 1})
    assert h.calls[0].params == {"q": "fintech", "limit": "1"}
    assert 'Showing 1 of 7. Next page: cursor="c2"' in text
    await h.call("get_monitor", {"cursor": "c2", "limit": 1})
    assert h.calls[1].params == {"limit": "1", "cursor": "c2"}
    text, _ = await h.call("get_company_list", {"search": "stripe.com", "limit": 20})
    assert h.calls[2].params == {"q": "stripe.com", "limit": "20"}
    assert '"Banks"' in text and "Next page" not in text
    await h.call("get_monitor", {})
    await h.call("get_company_list", {})
    assert not h.calls[3].params and not h.calls[4].params  # the plain listing sends no paging


async def test_search_with_no_match_says_so(setup):
    h = setup(lambda c: {"json": {"monitors": [], "next_cursor": None, "total": 0}} if "/monitors" in c.url else {"json": []})
    text, _ = await h.call("get_monitor", {"search": "nothing"})
    assert text == 'No monitors match "nothing".'
    text, _ = await h.call("get_company_list", {"search": "nothing"})
    assert text == 'No company lists match "nothing".'



# ---------------------------------------------------------------- continuing a run (Agent API 1.19.2)


def _events_run(rows: int, **extra):
    """A succeeded events run detail with ``rows`` rows."""
    return {"run_id": "r1", "kind": "events", "mode": "fast", "status": "succeeded", "columns": ["company", "url"],
            "rows": [{"company": f"c{i}", "url": f"https://x/{i}"} for i in range(rows)], "continuable": True, **extra}


async def test_continue_run_sends_the_new_total_and_points_to_both_runs(setup):
    def responder(c):
        if c.method == "POST":
            return {"status": 202, "json": {"run_id": "r1", "continuation_id": "c1", "status": "queued", "rows": 50, "max_rows": 100}}
        return {"json": _events_run(50)}

    h = setup(responder)
    text, err = await h.call("start_research", {"continue_run_id": "r1"})
    assert not err
    post = [c for c in h.calls if c.method == "POST"]
    assert len(post) == 1 and post[0].url.endswith("/agent/runs/r1/continue") and post[0].body == {"max_rows": 100}
    for s in ("continuation c1", "from 50 rows to up to 100", "at most 500 credits", "left out",
              'get_research(run_id="c1"', 'get_research(run_id="r1") has every row'):
        assert s in text
    assert "$" not in text


async def test_continue_run_is_never_retried_after_a_5xx(setup):
    h = setup(lambda c: {"status": 503, "json": {"message": "Unavailable"}} if c.method == "POST" else {"json": _events_run(50)})
    text, err = await h.call("start_research", {"continue_run_id": "r1", "add_rows": 30})
    assert err and len([c for c in h.calls if c.method == "POST"]) == 1
    assert "may have gone through" in text


async def test_continue_dry_run_prices_only_the_extra_blocks(setup):
    def responder(c):
        if "/subscription" in c.url:
            return {"json": {"credits_balance": 9000}}
        return {"json": _events_run(50, mode="standard")}

    h = setup(responder)
    text, _ = await h.call("start_research", {"continue_run_id": "r1", "add_rows": 100, "dry_run": True})
    assert all(c.method == "GET" for c in h.calls)
    for s in ("nothing was started or charged", "50 rows now, up to 150 after (+100)", "can be continued now",
              "at most 3,000 credits", "Balance: 9,000 credits", "Standard runs take"):
        assert s in text
    # 30 rows + 20 stay inside the 50 rows a run includes: nothing to pay.
    h = setup(lambda c: {"json": _events_run(30)} if "/runs/" in c.url else {"json": {}})
    text, _ = await h.call("start_research", {"continue_run_id": "r1", "add_rows": 20, "dry_run": True})
    assert "Cost: free" in text
    # A run that cannot be continued: why, and no time, cost or balance (nothing would run).
    h = setup(lambda c: {"json": _events_run(30, continuable=False)} if "/runs/" in c.url else {"json": {"credits_balance": 5}})
    text, _ = await h.call("start_research", {"continue_run_id": "r1", "dry_run": True})
    assert "Run r1 has 30 rows. It cannot be continued: it found fewer rows" in text
    assert "Cost" not in text and "Balance" not in text and not any("/subscription" in c.url for c in h.calls)


async def test_get_research_json_leaves_out_the_processing_cost_of_continuations(setup):
    run = _events_run(5, continuations=[{"continuation_id": "c0", "status": "succeeded", "rows_added": 2, "cost_usd": 0.15}])
    text, _ = await setup(lambda c: {"json": run}).call("get_research", {"run_id": "r1", "wait_seconds": 0, "format": "json"})
    data = json.loads(text)
    assert data["continuations"] == [{"continuation_id": "c0", "status": "succeeded", "rows_added": 2}]
    assert "usd" not in text


async def test_continue_run_limits_and_wrong_runs(setup):
    h = setup(lambda c: {"json": _events_run(50)})
    _, err = await h.call("start_research", {"continue_run_id": "r1", "query": "more layoffs"})
    assert err and not h.calls
    # One continuation adds up to the plan's rows per run (100).
    _, err = await h.call("start_research", {"continue_run_id": "r1", "add_rows": 101})
    assert err and not h.calls
    # Capped at 1,000 rows in all.
    h = setup(lambda c: {"status": 202, "json": {"continuation_id": "c1", "status": "queued"}} if c.method == "POST" else {"json": _events_run(950)})
    await h.call("start_research", {"continue_run_id": "r1", "add_rows": 100})
    assert h.calls[-1].body == {"max_rows": 1000}
    h = setup(lambda c: {"status": 202, "json": {"continuation_id": "c1", "status": "queued"}} if c.method == "POST" else {"json": _events_run(990)})
    await h.call("start_research", {"continue_run_id": "r1", "add_rows": 100})
    assert h.calls[-1].body == {"max_rows": 1000}
    h = setup(lambda c: {"json": _events_run(1000)})
    text, err = await h.call("start_research", {"continue_run_id": "r1"})
    assert err and "most a run can have" in text and all(c.method == "GET" for c in h.calls)
    h = setup(lambda c: {"json": _events_run(20, run_id="c1", continue_of="r1", continuable=None)})
    text, err = await h.call("start_research", {"continue_run_id": "c1"})
    assert err and 'continue_run_id="r1"' in text and all(c.method == "GET" for c in h.calls)
    h = setup(lambda c: {"json": {"run_id": "r2", "kind": "companies", "status": "succeeded", "rows": []}})
    text, err = await h.call("start_research", {"continue_run_id": "r2"})
    assert err and "Only events runs" in text


async def test_continue_refusals_get_their_own_advice(setup):
    def responder(c):
        if c.method == "POST":
            return {"status": 409, "json": {"code": "run_not_continuable", "message": "This run found 10 of the 50 rows it asked for."}}
        return {"json": _events_run(10, continuable=False)}

    text, err = await setup(responder).call("start_research", {"continue_run_id": "r1"})
    assert err and "found 10 of the 50" in text and "Nothing was started or charged" in text and "still going" not in text
    h = setup(lambda c: {"status": 409, "json": {"code": "run_busy", "message": "Already being continued."}}
              if c.method == "POST" else {"json": _events_run(50)})
    text, _ = await h.call("start_research", {"continue_run_id": "r1"})
    assert "already being continued" in text and "still going" not in text


async def test_get_research_shows_continuations_and_the_more_rows_hint(setup):
    run = _events_run(
        60,
        continuations=[{"continuation_id": "c0", "status": "succeeded", "max_rows": 100, "rows_added": 10, "found": 50,
                        "duplicates": {"url": 30, "key": 5, "same_event": 5}}],
    )
    text, _ = await setup(lambda c: {"json": run}).call("get_research", {"run_id": "r1", "wait_seconds": 0})
    assert "Continued 1 time: succeeded, +10 rows (40 it found were already in the run)." in text
    assert 'start_research(continue_run_id="r1", add_rows=50)' in text
    busy = _events_run(60, continuable=False, continuation={"continuation_id": "c2", "max_rows": 110, "rows_before": 60})
    text, _ = await setup(lambda c: {"json": busy}).call("get_research", {"run_id": "r1", "wait_seconds": 0})
    assert 'Being continued: continuation c2, up to 110 rows in all. get_research(run_id="c2")' in text
    assert "continue_run_id" not in text
    # Not continuable (found fewer than it asked for): no hint.
    text, _ = await setup(lambda c: {"json": _events_run(10, continuable=False)}).call("get_research", {"run_id": "r1", "wait_seconds": 0})
    assert "continue_run_id" not in text and "Continued" not in text


async def test_get_research_on_a_continuation_points_to_its_run(setup):
    cont = _events_run(50, run_id="c1", continue_of="r1", continuable=None)
    text, _ = await setup(lambda c: {"json": cont}).call("get_research", {"run_id": "c1", "wait_seconds": 0})
    assert 'A continuation of run r1: once it succeeds, its new rows are in get_research(run_id="r1")' in text
    running = {**cont, "status": "running", "rows": []}
    text, _ = await setup(lambda c: {"json": running}).call("get_research", {"run_id": "c1", "wait_seconds": 0})
    assert "A continuation: it adds rows to run r1." in text


async def test_monitor_listing_marks_the_free_monitor(setup):
    ms = [{"monitor_id": "m1", "kind": "companies", "name": "A", "companies": [{"domain": "a.com"}], "enabled": True, "free": True},
          {"monitor_id": "m2", "kind": "companies", "name": "B", "companies": [{"domain": "b.com"}], "enabled": True, "free": False}]
    text, _ = await setup(lambda c: {"json": {"monitors": ms}}).call("get_monitor", {})
    first, second = text.splitlines()[:2]
    assert "free (the account's free monitor: its runs cost nothing)" in first and "free" not in second


async def test_add_rows_schema_is_bounded():
    tools = {t.name: t for t in await list_tools(build_server(load_config()))}
    p = tools["start_research"].input_schema["properties"]
    assert p["add_rows"]["maximum"] == 100 and p["add_rows"]["minimum"] == 1 and p["add_rows"]["default"] == 50
    assert p["continue_run_id"]["anyOf"][0]["type"] == "string"


# ---------------------------------------------------------------- retries inside the call's time budget


async def test_no_retry_once_the_call_budget_is_nearly_spent(setup):
    # A slow upstream answering 503: with little of the budget left, the error comes back at once instead of
    # retrying past the platform's limit (which would end the call with no answer at all).
    cfg = dataclasses.replace(load_config(), max_call_seconds=4)
    h = setup(lambda c: {"status": 503, "json": {"message": "upstream"}}, config=cfg)
    text, err = await h.call("get_account", {})
    assert err and len(h.calls) == 1 and "503" in text
    # With the whole budget, the same read is retried as before.
    h = setup(lambda c: {"status": 503, "json": {"message": "upstream"}})
    await h.call("get_account", {})
    assert len(h.calls) == 3


async def test_each_attempt_is_capped_by_the_time_left(respx_mock):
    seen: list[dict] = []

    def handle(request):
        seen.append(request.extensions["timeout"])
        raise httpx.ReadTimeout("slow", request=request)

    respx_mock.route(host="api.newscatcherapi.com").mock(side_effect=handle)
    async with NewsCatcherClient(load_config(), "k", deadline=time.monotonic() + 20) as client:
        with pytest.raises(ApiError) as e:
            await client.get("news", "/subscription")
    assert len(seen) == 1 and 15 < seen[0]["read"] <= 20  # not the 90 s default
    assert e.value.code == "timeout" and re.search(r"within (1[5-9]|20) s.", e.value.message)
    # Without a deadline (local use) the configured timeout applies.
    seen.clear()
    async with NewsCatcherClient(load_config(), "k") as client:
        with pytest.raises(ApiError):
            await client.get("news", "/subscription")
    assert seen[0]["read"] == 90
    # Past the deadline an attempt still gets the minimum.
    seen.clear()
    async with NewsCatcherClient(load_config(), "k", deadline=time.monotonic() - 1) as client:
        with pytest.raises(ApiError):
            await client.get("news", "/subscription")
    assert seen[0]["read"] == MIN_ATTEMPT_S


# ---------------------------------------------------------------- news monitors

def paused_on_read(c):
    """A paused monitor on GET, the active one after a write (resume reads the monitor first)."""
    return {"json": {**NEWS_MONITOR, "status": "paused", "paused_reason": "user"} if c.method == "GET" else NEWS_MONITOR}


NEWS_MONITOR = {
    "id": "nm1", "name": "Nvidia chips", "endpoint": "search", "effort": "low", "params": {"q": "Nvidia chips", "limit": 20},
    "interval_seconds": 3600, "webhook_ids": [], "status": "active", "paused_reason": None, "initialized": True,
    "next_run_at": "2026-12-09T10:00:00Z",
}


async def test_create_news_monitor_sends_the_saved_query(setup):
    h = setup(lambda c: {"status": 201, "json": NEWS_MONITOR})
    text, err = await h.call("create_news_monitor", {"query": "Nvidia chips", "every_minutes": 60, "languages": ["en"]})
    assert not err
    call = h.calls[0]
    assert call.method == "POST" and call.url.endswith("/news-api/monitors")
    assert call.body["endpoint"] == "search" and call.body["effort"] == "low" and call.body["interval_seconds"] == 3600
    assert call.body["params"] == {"q": "Nvidia chips", "limit": 20, "collapse": "diverse", "languages": ["en"]}
    assert call.body["webhook_ids"] == []
    assert "1 credit a check, about 24 credits a day, even when nothing is new" in text and "first check running now" in text and "get_news_monitor_results" in text


NEWS_CRON_MONITOR = {**NEWS_MONITOR, "interval_seconds": None, "cron": "0 9 * * 1-5", "timezone": "Europe/Berlin", "schedule_human_readable": "At 09:00, Monday through Friday"}


async def test_create_news_monitor_with_a_cron_sends_it_with_its_zone_and_no_interval(setup):
    h = setup(lambda c: {"status": 201, "json": NEWS_CRON_MONITOR})
    text, err = await h.call("create_news_monitor", {"query": "Nvidia chips", "cron": "0 9 * * 1-5", "timezone": "Europe/Berlin"})
    assert not err
    body = h.calls[0].body
    assert body["cron"] == "0 9 * * 1-5" and body["timezone"] == "Europe/Berlin" and "interval_seconds" not in body
    assert "At 09:00, Monday through Friday (Europe/Berlin)" in text and "1 credit a check, even when nothing is new" in text


async def test_create_news_monitor_is_daily_with_no_schedule_and_utc_for_a_bare_cron(setup):
    h = setup(lambda c: {"status": 201, "json": NEWS_MONITOR})
    await h.call("create_news_monitor", {"query": "x"})
    assert h.calls[0].body["interval_seconds"] == 86400
    await h.call("create_news_monitor", {"query": "x", "cron": "*/30 * * * *"})
    assert h.calls[1].body["cron"] == "*/30 * * * *" and h.calls[1].body["timezone"] == "UTC"


async def test_create_news_monitor_refuses_both_schedules_and_a_zone_without_a_cron(setup):
    h = setup()
    text, err = await h.call("create_news_monitor", {"query": "x", "every_minutes": 60, "cron": "0 * * * *"})
    assert err and "not both" in text
    text, err = await h.call("create_news_monitor", {"query": "x", "timezone": "UTC"})
    assert err and "goes with cron" in text and not h.calls


async def test_update_news_monitor_changes_to_a_cron_or_moves_only_the_zone(setup):
    h = setup(lambda c: {"json": NEWS_CRON_MONITOR})
    await h.call("update_news_monitor", {"monitor_id": "nm1", "cron": "0 9 * * MON", "timezone": "America/New_York"})
    assert h.calls[-1].body == {"cron": "0 9 * * MON", "timezone": "America/New_York"}
    await h.call("update_news_monitor", {"monitor_id": "nm1", "timezone": "Europe/Berlin"})
    assert h.calls[-1].body == {"timezone": "Europe/Berlin"}


async def test_create_articles_monitor_has_no_effort_and_no_search_only_params(setup):
    h = setup(lambda c: {"status": 201, "json": {**NEWS_MONITOR, "endpoint": "articles", "effort": None, "params": {"q": "recall"}}})
    text, _ = await h.call("create_news_monitor", {"query": "recall", "endpoint": "articles"})
    body = h.calls[0].body
    assert "effort" not in body and body["params"] == {"q": "recall"}
    assert "5 credits per started block of up to 100 new articles (so 1 new article costs 5; a check sends at most 100" in text


async def test_create_news_monitor_is_not_retried_after_a_server_error(setup):
    h = setup(lambda c: {"status": 502, "json": {"message": "bad gateway"}})
    _, err = await h.call("create_news_monitor", {"query": "x"})
    assert err and len(h.calls) == 1


async def test_create_news_monitor_refuses_more_than_five_webhooks(setup):
    h = setup()
    text, err = await h.call("create_news_monitor", {"query": "x", "webhook_ids": list("abcdef")})
    assert err and "at most 5" in text and not h.calls


async def test_get_news_monitor_lists_and_filters(setup):
    h = setup(lambda c: {"json": {"total": 2, "count": 2, "results": [NEWS_MONITOR, {**NEWS_MONITOR, "id": "nm2", "name": "Bank rates", "params": {"q": "rates"}}]}})
    text, _ = await h.call("get_news_monitor", {})
    assert "nm1" in text and "nm2" in text and "no webhook (results are kept)" in text
    text, _ = await h.call("get_news_monitor", {"search": "bank"})
    assert "nm2" in text and "nm1" not in text


async def test_get_news_monitor_shows_the_plan_limits(setup):
    h = setup(lambda c: {"json": {"total": 1, "count": 1, "results": [NEWS_MONITOR], "active_count": 10, "max_active": 10, "min_interval_seconds": 3600}})
    text, _ = await h.call("get_news_monitor", {})
    assert "Plan: 10 of 10 active monitors; the shortest schedule is hourly." in text


async def test_get_news_monitor_search_reads_every_page(setup):
    # 250 monitors over two pages; the only match is on the second page.
    page1 = [{**NEWS_MONITOR, "id": f"a{i}", "name": f"Other {i}", "params": {"q": "x"}} for i in range(200)]
    page2 = [{**NEWS_MONITOR, "id": f"b{i}", "name": f"Other {i}", "params": {"q": "x"}} for i in range(49)]
    page2.append({**NEWS_MONITOR, "id": "hit", "name": "Bank rates", "params": {"q": "rates"}})
    h = setup(lambda c: {"json": {"total": 250, "count": 200, "results": page1}} if "offset=0" in c.url else {"json": {"total": 250, "count": 50, "results": page2}})
    text, _ = await h.call("get_news_monitor", {"search": "bank"})
    assert "hit" in text and len(h.calls) == 2


async def test_update_news_monitor_says_the_silent_check_is_free(setup):
    h = setup(lambda c: {"json": NEWS_MONITOR})
    text, _ = await h.call("update_news_monitor", {"monitor_id": "nm1", "query": "AMD chips"})
    assert "is free" in text and "deleted" in text


async def test_get_news_monitor_shows_checks_and_paused_reason(setup):
    paused = {**NEWS_MONITOR, "status": "paused", "paused_reason": "out_of_credits"}
    h = setup(lambda c: {"json": {"total": 1, "count": 1, "results": [{"id": "r1", "started_at": "2026-12-09T09:00:00Z", "status": "ok", "found": 50, "new": 4, "delivered": 4, "credits": 1, "error": None}]}} if c.url.split("?")[0].endswith("/runs") else {"json": paused})
    text, _ = await h.call("get_news_monitor", {"monitor_id": "nm1"})
    assert "out of credits" in text and "new 4, kept or sent 4" in text and "found" not in text


async def test_get_news_monitor_results_groups_by_check(setup):
    item = {"id": "a", "title": "Tesla recalls cars", "url": "https://example.com/a", "source": {"name": "Example"}, "published_at": "2026-12-09T08:00:00Z"}
    h = setup(lambda c: {"json": {"total": 1, "items_total": 1, "count": 1, "checks": [{"run_id": "r1", "delivered_at": "2026-12-09T09:00:03Z", "count": 1, "items": [item]}]}})
    text, _ = await h.call("get_news_monitor_results", {"monitor_id": "nm1"})
    assert "1 result kept" in text and "Check r1" in text and "Tesla recalls cars" in text and "https://example.com/a" in text


def kept_checks(*sizes):
    """A results answer with one check per size, latest first, each item titled by check and position."""
    checks = [
        {
            "run_id": f"r{k}",
            "delivered_at": "2026-12-09T09:00:03Z",
            "count": n,
            "items": [{"id": f"{k}-{i}", "title": f"Item {k}-{i}", "url": f"https://example.com/{k}/{i}"} for i in range(n)],
        }
        for k, n in enumerate(sizes)
    ]
    return {"total": len(checks), "items_total": sum(sizes), "count": len(checks), "checks": checks}


async def test_news_monitor_results_show_the_whole_latest_check_by_default(setup):
    h = setup(lambda c: {"json": kept_checks(100)})
    text, _ = await h.call("get_news_monitor_results", {"monitor_id": "nm1"})
    assert "Item 0-0" in text and "Item 0-99" in text
    assert "Showing" not in text and "not shown" not in text and "showing" not in text


async def test_news_monitor_results_name_a_cut_inside_a_check(setup):
    h = setup(lambda c: {"json": kept_checks(100)})
    text, _ = await h.call("get_news_monitor_results", {"monitor_id": "nm1", "limit": 25})
    assert text.splitlines()[0].endswith("Showing 25 of 100: limit=100 shows them all.")
    assert "Item 0-24" in text and "Item 0-25" not in text
    assert "… showing 25 of the 100 results of this check: limit=100 shows all of it." in text


async def test_news_monitor_results_default_adds_older_checks_up_to_25(setup):
    h = setup(lambda c: {"json": kept_checks(3, 40)})
    text, _ = await h.call("get_news_monitor_results", {"monitor_id": "nm1"})
    assert "Item 0-2" in text and "Item 1-21" in text and "Item 1-22" not in text
    assert "Showing 25 of 43: limit=43 shows them all." in text
    assert "… showing 22 of the 40 results of this check: limit=43 shows all of it." in text


async def test_news_monitor_results_name_older_checks_left_out(setup):
    h = setup(lambda c: {"json": kept_checks(30, 10, 5)})
    text, _ = await h.call("get_news_monitor_results", {"monitor_id": "nm1"})
    assert "Item 0-29" in text and "Item 1-0" not in text
    assert "… 2 older checks (15 results) not shown: limit=45 shows everything kept." in text
    assert "Showing 30 of 45" in text
    text, _ = await h.call("get_news_monitor_results", {"monitor_id": "nm1", "limit": 100})
    assert "Item 2-4" in text and "Showing" not in text and "not shown" not in text


async def test_news_monitor_results_say_when_a_check_sent_more_than_is_kept(setup):
    def reply(c):
        if c.url.split("?")[0].endswith("/runs"):
            return {"json": {"total": 1, "count": 1, "results": [{"id": "r0", "status": "ok", "new": 200, "delivered": 200, "credits": 10}]}}
        return {"json": kept_checks(100)}

    h = setup(reply)
    text, _ = await h.call("get_news_monitor_results", {"monitor_id": "nm1"})
    assert "Check r0 · 2026-12-09 09:00 UTC · 100 of the 200 results it sent (only the newest 100 results are kept)" in text
    assert "Item 0-99" in text


async def test_news_monitor_results_read_without_the_checks_counts(setup):
    h = setup(lambda c: {"status": 500, "json": {"message": "down"}} if c.url.split("?")[0].endswith("/runs") else {"json": kept_checks(3)})
    text, err = await h.call("get_news_monitor_results", {"monitor_id": "nm1"})
    assert not err and "Check r0 · 2026-12-09 09:00 UTC · 3 results" in text and "Item 0-2" in text


async def test_articles_monitor_above_100_without_webhook_warns_what_can_be_read(setup):
    made = {**NEWS_MONITOR, "endpoint": "articles", "effort": None, "params": {"q": "recall"}, "max_results_per_run": 200}
    h = setup(lambda c: {"status": 201, "json": made})
    text, _ = await h.call("create_news_monitor", {"query": "recall", "endpoint": "articles", "max_articles": 200})
    assert "Only the newest 100 results are kept to read with get_news_monitor_results, and this monitor has no webhook" in text
    assert "keep max_articles at 100" in text
    h = setup(lambda c: {"status": 201, "json": {**made, "webhook_ids": ["w1"]}})
    text, _ = await h.call("create_news_monitor", {"query": "recall", "endpoint": "articles", "max_articles": 200, "webhook_ids": ["w1"]})
    assert "Only the newest 100" not in text
    h = setup(lambda c: {"status": 201, "json": {**made, "max_results_per_run": 100}})
    text, _ = await h.call("create_news_monitor", {"query": "recall", "endpoint": "articles", "max_articles": 100})
    assert "Only the newest 100" not in text
    h = setup(lambda c: {"json": made})
    text, _ = await h.call("update_news_monitor", {"monitor_id": "nm1", "max_articles": 200})
    assert "Only the newest 100 results are kept" in text
    text, _ = await h.call("update_news_monitor", {"monitor_id": "nm1", "name": "renamed"})
    assert "Only the newest 100" not in text


async def test_news_monitor_check_note_names_max_articles(setup):
    note = "more articles than max_results_per_run (200): the newest were sent, 4670 older articles of this period were skipped"
    run = {"id": "r1", "started_at": "2026-12-09T09:00:00Z", "status": "ok", "new": 200, "delivered": 200, "credits": 10, "error": note}
    made = {**NEWS_MONITOR, "endpoint": "articles", "effort": None, "params": {"q": "recall"}, "max_results_per_run": 200}
    h = setup(lambda c: {"json": {"total": 1, "count": 1, "results": [run]}} if c.url.split("?")[0].endswith("/runs") else {"json": made})
    text, _ = await h.call("get_news_monitor", {"monitor_id": "nm1"})
    assert "more articles than max_articles (200): the newest were sent, 4670 older articles of this period were skipped" in text
    assert "max_results_per_run" not in text


async def test_create_articles_monitor_sends_its_cap_and_filters_and_prices_the_cap(setup):
    made = {**NEWS_MONITOR, "endpoint": "articles", "effort": None, "params": {"q": "recall"}, "max_results_per_run": 1000}
    h = setup(lambda c: {"status": 201, "json": made})
    text, err = await h.call("create_news_monitor", {
        "query": "recall", "endpoint": "articles", "max_articles": 1000, "search_in": ["title"], "exclude_duplicates": True,
        "top_sources": "top 100 US", "max_source_rank": 5000, "min_words": 200,
    })
    assert not err
    body = h.calls[0].body
    assert body["max_results_per_run"] == 1000 and "window_seconds" not in body
    assert body["params"] == {
        "q": "recall", "search_in": ["title"], "exclude_duplicates": True, "predefined_sources": "top 100 US",
        "to_rank": 5000, "word_count_min": 200,
    }
    assert "articles (up to 1,000 a check)" in text and "a check sends at most 1,000, so at most 50 credits" in text


async def test_create_search_monitor_covers_a_long_gap_between_checks(setup):
    h = setup(lambda c: {"status": 201, "json": NEWS_MONITOR})
    await h.call("create_news_monitor", {"query": "x", "every_minutes": 10080})
    assert h.calls[-1].body["window_seconds"] == 10080 * 60 + 600
    await h.call("create_news_monitor", {"query": "x"})
    assert "window_seconds" not in h.calls[-1].body
    await h.call("create_news_monitor", {"query": "x", "cron": "0 9 * * MON"})
    assert "window_seconds" not in h.calls[-1].body
    await h.call("create_news_monitor", {"query": "x", "every_minutes": 10080, "window_hours": 72})
    assert h.calls[-1].body["window_seconds"] == 72 * 3600
    await h.call("create_news_monitor", {"query": "x", "include_non_news": True})
    assert h.calls[-1].body["params"]["content_type"] == "all"


async def test_create_news_monitor_refuses_the_other_kinds_fields(setup):
    h = setup()
    for args, words in [
        ({"max_articles": 500}, "max_articles only applies to articles monitors"),
        ({"search_in": ["title"], "min_words": 100}, "search_in, min_words only apply to articles monitors"),
        ({"min_words": 100}, "min_words only applies to articles monitors (endpoint=articles); leave it out for a search monitor."),
        ({"endpoint": "articles", "window_hours": 24}, "window_hours only applies to search monitors"),
        ({"endpoint": "articles", "include_non_news": True}, "include_non_news only applies to search monitors"),
    ]:
        text, err = await h.call("create_news_monitor", {"query": "x", **args})
        assert err and words in text
    assert not h.calls


async def test_create_news_monitor_explains_a_gap_the_plan_cannot_look_back_over(setup):
    h = setup(lambda c: {"status": 422, "json": {"message": "window_seconds: your plan searches up to 3 days back."}})
    text, err = await h.call("create_news_monitor", {"query": "x", "every_minutes": 10080})
    assert err and "your plan searches up to 3 days back." in text and "window_hours" in text and "Nothing was created" in text
    assert len(h.calls) == 1


async def test_news_monitor_errors_use_the_tools_parameter_names(setup):
    h = setup(lambda c: {"status": 403, "json": {"message": "max_results_per_run: your plan reads at most 1000 articles per run."}})
    text, err = await h.call("create_news_monitor", {"query": "x", "endpoint": "articles", "max_articles": 5000})
    assert err and "max_articles: your plan reads at most 1000" in text and "max_results_per_run" not in text


async def test_get_news_monitor_lists_by_ownership(setup):
    h = setup(lambda c: {"json": {"total": 1, "count": 1, "results": [NEWS_MONITOR]}})
    await h.call("get_news_monitor", {"ownership": "shared"})
    assert "ownership=shared" in h.calls[-1].url
    await h.call("get_news_monitor", {})
    assert "ownership" not in h.calls[-1].url
    await h.call("get_news_monitor", {"search": "nvidia", "ownership": "own"})
    assert "ownership=own" in h.calls[-1].url


async def test_update_news_monitor_keeps_the_look_back_as_long_as_the_new_gap(setup):
    h = setup(lambda c: {"json": NEWS_MONITOR})
    text, _ = await h.call("update_news_monitor", {"monitor_id": "nm1", "every_minutes": 10080})
    assert [c.method for c in h.calls] == ["GET", "PATCH"]
    assert h.calls[-1].body == {"interval_seconds": 604800, "window_seconds": 605400} and "look-back was raised to 7 days" in text
    # An articles monitor has no window; an hourly one needs no wider window, so nothing is read first.
    h = setup(lambda c: {"json": {**NEWS_MONITOR, "endpoint": "articles", "effort": None}})
    await h.call("update_news_monitor", {"monitor_id": "nm1", "every_minutes": 10080, "max_articles": 2000})
    assert h.calls[-1].body == {"interval_seconds": 604800, "max_results_per_run": 2000}
    h = setup(lambda c: {"json": NEWS_MONITOR})
    await h.call("update_news_monitor", {"monitor_id": "nm1", "every_minutes": 60, "window_hours": 6})
    assert [c.method for c in h.calls] == ["PATCH"] and h.calls[0].body == {"interval_seconds": 3600, "window_seconds": 21600}


async def test_a_search_monitor_with_a_longer_look_back_says_so(setup):
    h = setup(lambda c: {"json": {"total": 1, "count": 1, "results": [{**NEWS_MONITOR, "window_seconds": 605400}]}})
    text, _ = await h.call("get_news_monitor", {})
    assert "search (low effort, looks back 7 days)" in text


async def test_get_news_monitor_results_empty(setup):
    h = setup(lambda c: {"json": {"total": 0, "items_total": 0, "count": 0, "checks": []}})
    text, _ = await h.call("get_news_monitor_results", {"monitor_id": "nm1"})
    assert "Nothing kept yet" in text


async def test_create_news_monitor_backfill_defaults_to_now_and_both_are_billed(setup):
    h = setup(lambda c: {"status": 201, "json": NEWS_MONITOR})
    text, err = await h.call("create_news_monitor", {"query": "x"})
    assert not err and h.calls[0].body["backfill"] is False and "billed like any check and keeps what matches now" in text
    assert "Page: https://platform.newscatcherapi.com/newsapi?s=monitors&m=nm1" in text
    text, _ = await h.call("create_news_monitor", {"query": "x", "backfill": True})
    assert h.calls[1].body["backfill"] is True and "keeps what matches from the last 2 days" in text


async def test_resume_news_monitor_backfill(setup):
    h = setup(paused_on_read)
    text, _ = await h.call("update_news_monitor", {"monitor_id": "nm1", "action": "resume", "backfill": False})
    assert h.calls[-1].url.endswith("/monitors/nm1/resume") and h.calls[-1].body == {"backfill": False} and "(free)" in text
    text, _ = await h.call("update_news_monitor", {"monitor_id": "nm1", "action": "resume"})
    assert not h.calls[-1].body and "sends what was missed" in text
    text, err = await h.call("update_news_monitor", {"monitor_id": "nm1", "action": "pause", "backfill": False})
    assert err and "only applies to action=resume" in text


async def test_update_news_monitor_actions(setup):
    h = setup(lambda c: {"status": 202, "json": NEWS_MONITOR} if c.url.endswith("/run") else paused_on_read(c))
    text, _ = await h.call("update_news_monitor", {"monitor_id": "nm1", "action": "run_now"})
    assert h.calls[-1].method == "POST" and h.calls[-1].url.endswith("/monitors/nm1/run")
    assert "This extra check costs 1 credit, even if nothing is new." in text and "a day" not in text
    await h.call("update_news_monitor", {"monitor_id": "nm1", "action": "pause"})
    assert h.calls[-1].url.endswith("/monitors/nm1/pause")
    await h.call("update_news_monitor", {"monitor_id": "nm1", "action": "resume"})
    assert h.calls[-1].url.endswith("/monitors/nm1/resume")
    await h.call("update_news_monitor", {"monitor_id": "nm1", "action": "delete"})
    assert h.calls[-1].method == "DELETE"


async def test_update_news_monitor_edit_keeps_the_other_params_and_says_it_starts_over(setup):
    h = setup(lambda c: {"json": NEWS_MONITOR})
    text, _ = await h.call("update_news_monitor", {"monitor_id": "nm1", "query": "AMD chips", "every_minutes": 120, "clear_webhooks": True})
    patch = h.calls[-1]
    assert patch.method == "PATCH" and patch.body["params"] == {"q": "AMD chips", "limit": 20}
    assert patch.body["interval_seconds"] == 7200 and patch.body["webhook_ids"] == []
    assert "start it over" in text


async def test_update_news_monitor_needs_something_to_change(setup):
    h = setup()
    text, err = await h.call("update_news_monitor", {"monitor_id": "nm1"})
    assert err and "Nothing to change" in text and not h.calls


async def test_create_articles_monitor_rejects_effort(setup):
    h = setup()
    text, err = await h.call("create_news_monitor", {"query": "merger", "endpoint": "articles", "effort": "high"})
    assert err and "effort only applies to search monitors" in text and not h.calls


async def test_news_monitor_results_server_error_says_results_are_unavailable(setup):
    h = setup(lambda c: {"status": 500, "json": {"message": "boom"}})
    text, err = await h.call("get_news_monitor_results", {"monitor_id": "nm1"})
    assert err and "could not be read right now" in text and "get_news_monitor" in text


async def test_news_monitor_results_not_found_keeps_the_api_error(setup):
    h = setup(lambda c: {"status": 404, "json": {"message": "Unknown monitor."}})
    text, err = await h.call("get_news_monitor_results", {"monitor_id": "nope"})
    assert err and "404" in text


async def test_run_now_on_a_paused_monitor_says_to_resume_it(setup):
    h = setup(lambda c: {"status": 409, "json": {"message": "The monitor is paused: resume it first"}})
    text, err = await h.call("update_news_monitor", {"monitor_id": "nm1", "action": "run_now"})
    assert err and "paused" in text and "Resume it first" in text and "still going" not in text


async def test_resume_says_it_runs_and_bills_a_check(setup):
    h = setup(paused_on_read)
    text, _ = await h.call("update_news_monitor", {"monitor_id": "nm1", "action": "resume"})
    assert "runs one check right away" in text and "check running now" in text


async def test_resume_an_active_news_monitor_changes_nothing(setup):
    h = setup(lambda c: {"json": NEWS_MONITOR})
    text, err = await h.call("update_news_monitor", {"monitor_id": "nm1", "action": "resume"})
    assert not err and "Already active, nothing changed" in text and "runs one check" not in text
    assert [c.method for c in h.calls] == ["GET"]


async def test_resume_an_articles_monitor_has_no_nested_brackets(setup):
    articles = {**NEWS_MONITOR, "endpoint": "articles", "effort": None}
    h = setup(lambda c: {"json": {**articles, "status": "paused"} if c.method == "GET" else articles})
    text, _ = await h.call("update_news_monitor", {"monitor_id": "nm1", "action": "resume"})
    assert "(5 credits per started block of up to 100 new articles; nothing new is free)" in text


async def test_get_news_monitor_explains_a_refused_delivery_and_a_running_check(setup):
    runs = [
        {"id": "r2", "started_at": "2026-12-09T10:00:00Z", "status": "running", "found": None, "new": None, "delivered": None, "credits": None},
        {"id": "r1", "started_at": "2026-12-09T09:00:00Z", "status": "ok", "new": 2, "delivered": 2, "credits": 1},
        {"id": "r0", "started_at": "2026-12-09T08:00:00Z", "status": "empty", "new": 0, "delivered": 0, "credits": 1},
    ]
    h = setup(lambda c: {"json": {"total": 2, "count": 2, "results": runs}} if c.url.split("?")[0].endswith("/runs") else {"json": NEWS_MONITOR})
    text, _ = await h.call("get_news_monitor", {"monitor_id": "nm1"})
    assert "None" not in text and "· running" in text and "new 2, kept or sent 2" in text and "empty · new 0" in text
    assert "did not reach the webhooks" not in text
    failed = [{"id": "r3", "started_at": "2026-12-09T11:00:00Z", "status": "delivery_failed", "new": 3, "delivered": 0, "credits": 1, "error": "a webhook answered 500"}]
    h = setup(lambda c: {"json": {"total": 1, "count": 1, "results": failed}} if c.url.split("?")[0].endswith("/runs") else {"json": NEWS_MONITOR})
    text, _ = await h.call("get_news_monitor", {"monitor_id": "nm1"})
    assert "did not reach the webhooks" in text and "a webhook answered 500" in text and "no new search or charge" in text
    assert "still kept in get_news_monitor_results" in text and "10 failed checks" in text


async def test_get_news_monitor_empty_list_shows_the_plan_limits(setup):
    h = setup(lambda c: {"json": {"total": 0, "count": 0, "results": [], "active_count": 0, "max_active": 10, "min_interval_seconds": 3600}})
    text, _ = await h.call("get_news_monitor", {})
    assert "No news monitors yet" in text and "Plan: 0 of 10 active monitors; the shortest schedule is hourly." in text


async def test_unknown_webhook_on_a_news_monitor_points_to_the_platform(setup):
    h = setup(lambda c: {"status": 404, "json": {"message": "webhook_ids: Webhook 0000 not found."}})
    text, err = await h.call("create_news_monitor", {"query": "x", "webhook_ids": ["0000"]})
    assert err and "Webhooks page" in text and "never invent" in text and "earlier tool results" not in text
    h = setup(lambda c: {"status": 403, "json": {"message": "webhook_ids: Webhook 0000 is not active."}})
    text, err = await h.call("create_news_monitor", {"query": "x", "webhook_ids": ["0000"]})
    assert err and "Webhooks page" in text and "plan does not include" not in text


async def test_run_now_too_soon_is_not_retried_and_names_the_wait(setup):
    h = setup(lambda c: {"status": 429, "json": {"message": "A run started less than 60 seconds ago: try again in 7 seconds."}})
    text, err = await h.call("update_news_monitor", {"monitor_id": "nm1", "action": "run_now"})
    assert err and len(h.calls) == 1 and "Wait 7 s" in text and "none was started or charged" in text


async def test_empty_monitor_ids_are_refused_before_any_call(setup):
    h = setup()
    for tool, args in (("update_news_monitor", {"monitor_id": "", "action": "resume"}), ("get_news_monitor_results", {"monitor_id": ""})):
        text, err = await h.call(tool, args)
        assert err and not h.calls


async def test_shared_news_monitor_says_what_the_share_allows(setup):
    shared = {**NEWS_MONITOR, "webhook_ids": [], "sharing_info": {"permission": "view", "shared_at": None, "shared_by_user_id": "u1"}}
    h = setup(lambda c: {"json": {"total": 1, "count": 1, "results": [shared]}})
    text, _ = await h.call("get_news_monitor", {})
    assert "shared with you (view: read only)" in text and "no webhook" not in text


async def test_news_monitor_403_keeps_the_api_message_without_the_plan_hint(setup):
    msg = "This monitor is shared with you with the permission `view`: you cannot change it."
    h = setup(lambda c: {"status": 403, "json": {"message": msg}})
    text, err = await h.call("update_news_monitor", {"monitor_id": "nm1", "action": "pause"})
    assert err and msg in text and "plan does not include" not in text


async def test_no_agent_access_is_not_called_a_plan_limit(setup):
    h = setup(lambda c: {"status": 403, "json": {"code": "no_agent_access", "message": "This account does not have Agent access."}})
    text, err = await h.call("get_monitor", {})
    assert err and "does not have the Agent product" in text and "Pick a smaller option" not in text


async def test_news_monitor_plan_line_and_account_show_the_monitor_limits(setup):
    h = setup(lambda c: {"json": {"total": 0, "count": 0, "results": [], "active_count": 0, "max_active": 10, "min_interval_seconds": 3600, "max_results_per_run": 1000}})
    text, _ = await h.call("get_news_monitor", {})
    assert "up to 1,000 articles a check" in text
    sub = {"plan": "platform_free", "credits_balance": 10, "credits_per_search": {}, "articles": {},
           "monitors": {"max_active": 10, "min_interval_seconds": 3600, "max_results_per_run": 1000, "credits_per_run": {"low": 1, "medium": 5, "high": 10}, "credits_per_articles_page": 5}}
    text, _ = await setup(lambda c: {"json": sub}).call("get_account", {})
    assert "News monitors: up to 10 active · checks at most every 60 minutes · search 1/5/10 credits a check" in text
