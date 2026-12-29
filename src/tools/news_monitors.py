"""News monitor tools: create_news_monitor, get_news_monitor, get_news_monitor_results, update_news_monitor.

A news monitor saves a ``search_news`` or ``list_articles`` query, runs it on a schedule and keeps only the results
that are new. The kept results can be read with ``get_news_monitor_results``, and sent to webhooks.
"""

import asyncio
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastmcp import FastMCP
from pydantic import Field

from src.client import ApiError
from src.config import Config
from src.oauth import PLATFORM_URL
from src.formatting import clip, plural, to_json, when
from src.tools.common import Call, UserError, register
from src.tools.params import (
    Countries,
    ExcludeCountries,
    ExcludeLanguages,
    ExcludeSources,
    Languages,
    Sources,
    TopSources,
    check_boolean_query,
    drop_none,
    items,
    news_filters,
    search_in,
)
from src.lenient import TokenList

# Credits one run of a search monitor costs, by effort. An articles monitor pays 5 per started block of up to 100 new
# articles (one page of the plan's largest size, at most 100; the last, partial page is charged as a whole one).
RUN_CREDITS = {"low": 1, "medium": 5, "high": 10}
# The API's shortest and longest interval, in minutes (10 minutes to 15 days).
MIN_EVERY_MINUTES = 10
MAX_EVERY_MINUTES = 21_600
DEFAULT_EVERY_MINUTES = 1440
# Results get_news_monitor_results shows by default past the latest check, which it always shows in full.
RESULTS_SHOWN = 25
# Results the API keeps per monitor for get_news_monitor_results (the newest; older ones are dropped).
KEPT_RESULTS = 100
# How far back a search monitor's check looks by default (the API's default window), and the margin added when the gap
# between two checks is longer: a check looks back to the previous one, but never past this window.
DEFAULT_WINDOW_SECONDS = 172_800
WINDOW_MARGIN_SECONDS = 600
MAX_WINDOW_HOURS = 720
# The articles an articles monitor sends a check: the API's default and its most (the plan can allow less).
DEFAULT_MAX_ARTICLES = 100
MAX_ARTICLES = 50_000
# API field names as the tools call them, for the API's own error messages.
TOOL_TERMS = {"max_results_per_run": "max_articles", "window_seconds": "window_hours", "interval_seconds": "every_minutes"}
# What a paused monitor needs, by the API's reason.
PAUSED_WHY = {
    "user": "paused by the user",
    "out_of_credits": "out of credits: add credits, then resume",
    "webhook_failing": "its webhooks keep failing or none is active: fix them, then resume",
    "auth": "the key that made it is no longer active",
}

NewsWebhookIds = Annotated[
    items(Annotated[str, Field(min_length=1, max_length=64)], max_length=5) | None,  # type: ignore[operator]
    TokenList,
    Field(
        description=(
            "Send each check's new results to these webhooks (up to 5): their ids (UUIDs) from the NewsCatcher Platform's "
            "Webhooks page (made there only; no tool creates or lists them). Ask the user, never invent. Leave out for "
            "none: the results are only kept."
        )
    ),
]

CronField = Annotated[
    str | None,
    Field(
        min_length=5,
        max_length=120,
        description=(
            'A schedule at set times instead of every_minutes: five cron fields "minute hour day-of-month month day-of-week", '
            'e.g. "0 9 * * 1-5" weekdays at 9:00, "0 9 * * MON" Mondays at 9:00, "*/30 * * * *" every 30 minutes. Names (MON, JAN) '
            "are fine; no seconds, no @daily. Send cron or every_minutes, never both. The plan's shortest gap applies to the closest two runs."
        ),
    ),
]
TimezoneField = Annotated[
    str | None,
    Field(
        min_length=1,
        max_length=64,
        description='IANA time zone for the cron, e.g. "Europe/Berlin" or "America/New_York" (default UTC). Ask the user once if you do not know theirs; only with cron.',
    ),
]
WindowHours = Annotated[
    int | None,
    Field(
        ge=1,
        le=MAX_WINDOW_HOURS,
        description=(
            "Search monitors: how far back a check looks at most, in hours (up to 720; the plan may allow less). Default: "
            "48, or the whole gap between checks when that is longer, so nothing published between checks is missed. "
            "A check never looks back past the one before it, and never sends a story twice."
        ),
    ),
]
MaxArticles = Annotated[
    int | None,
    Field(
        ge=1,
        le=MAX_ARTICLES,
        description=(
            "Articles monitors: the most articles one check sends (default 100, up to 50,000; the plan may allow less, "
            "get_news_monitor shows its cap). Billed 5 credits per started 100, so 1,000 is up to 50 credits a check. When "
            "more match, the newest are sent and the older ones of that period are skipped. Confirm a raise with the user."
        ),
    ),
]


def schedule_fields(every_minutes: int | None, cron: str | None, timezone: str | None, *, new: bool) -> dict[str, Any]:
    """The one schedule the API takes: an interval or a cron with its zone.

    Args:
        every_minutes (int | None): Minutes between checks.
        cron (str | None): Five cron fields.
        timezone (str | None): IANA zone for the cron.
        new (bool): A monitor being made (daily when nothing is given), not changed.

    Returns:
        dict[str, Any]: The fields to send.

    Raises:
        UserError: Both schedules were given, or a zone came with no cron on a new monitor.
    """
    if every_minutes is not None and cron is not None:
        raise UserError("Send either every_minutes or cron, not both.")
    if cron is not None:
        return {"cron": cron.strip(), "timezone": timezone or "UTC"}
    if timezone is not None and every_minutes is None:
        if new:
            raise UserError("timezone goes with cron: leave it out for every_minutes.")
        return {"timezone": timezone}
    minutes = every_minutes if every_minutes is not None else (DEFAULT_EVERY_MINUTES if new else None)
    return {"interval_seconds": minutes * 60} if minutes is not None else {}


def gap_window(every_minutes: int | None) -> int | None:
    """The look-back a search monitor needs so that a check reaches back to the one before it.

    A check looks back to the previous check, but never further than the monitor's window (2 days unless set). The API
    widens the window for a cron schedule, not for an interval, so a search monitor that checks less often than every
    2 days would miss what was published between checks. This window covers the whole gap.

    Args:
        every_minutes (int | None): Minutes between checks.

    Returns:
        int | None: Seconds of window to send, or None when the default already covers the gap.
    """
    if every_minutes is None or every_minutes * 60 <= DEFAULT_WINDOW_SECONDS:
        return None
    return min(every_minutes * 60 + WINDOW_MARGIN_SECONDS, MAX_WINDOW_HOURS * 3600)


def in_tool_terms(err: ApiError) -> ApiError:
    """The API's error, with its field names replaced by the tool's parameter names.

    Args:
        err (ApiError): The error.

    Returns:
        ApiError: The same error, its message reworded.
    """
    for api_name, tool_name in TOOL_TERMS.items():
        err.message = err.message.replace(api_name, tool_name)
    return err


def articles_cap(m: dict[str, Any]) -> int:
    """The most articles an articles monitor sends a check.

    Args:
        m (dict[str, Any]): Monitor from the API.

    Returns:
        int: The cap (the API's default when the monitor has none).
    """
    cap = m.get("max_results_per_run")
    return cap if isinstance(cap, int) and cap > 0 else DEFAULT_MAX_ARTICLES


def kept_note(m: dict[str, Any]) -> str:
    """A warning when an articles monitor can send more a check than is kept to read, with no webhook to take the rest.

    Args:
        m (dict[str, Any]): Monitor from the API.

    Returns:
        str: A line starting with a newline, or an empty string.
    """
    if m.get("endpoint") != "articles" or articles_cap(m) <= KEPT_RESULTS or m.get("webhook_ids") or m.get("sharing_info"):
        return ""
    return (
        f"\nOnly the newest {KEPT_RESULTS} results are kept to read with get_news_monitor_results, and this monitor has no "
        f"webhook: a check that sends more than {KEPT_RESULTS} is billed for all it sends, but only its newest {KEPT_RESULTS} "
        f"can be read. Add a webhook to receive every article, or keep max_articles at {KEPT_RESULTS}."
    )


def articles_most_credits(cap: int) -> int:
    """The most one articles check can cost: 5 credits per started block of up to 100 articles.

    Args:
        cap (int): The most articles a check sends.

    Returns:
        int: Credits.
    """
    return -(-cap // 100) * 5


EveryMinutes = Annotated[
    int,
    Field(
        ge=MIN_EVERY_MINUTES,
        le=MAX_EVERY_MINUTES,
        description="Whole minutes (not seconds) between checks: 10 at the shortest (60 on the Free plan; get_news_monitor says the plan's shortest), 21600 (15 days) at the longest. Default 1440 (daily).",
    ),
]


def every_text(seconds: Any) -> str:
    """An interval as words.

    Args:
        seconds (Any): Seconds between checks.

    Returns:
        str: e.g. ``"every 6 hours"``.
    """
    if not isinstance(seconds, int) or seconds <= 0:
        return "on a schedule"
    if seconds % 86400 == 0:
        n = seconds // 86400
        return "daily" if n == 1 else f"every {n} days"
    if seconds % 3600 == 0:
        n = seconds // 3600
        return "hourly" if n == 1 else f"every {n} hours"
    return f"every {seconds // 60} minutes"


def span_text(seconds: int) -> str:
    """A length of time as words, rounded to the hour.

    Args:
        seconds (int): The length.

    Returns:
        str: e.g. ``"7 days"`` or ``"36 hours"``.
    """
    hours = max(1, round(seconds / 3600))
    if hours < 48:
        return plural(hours, "hour")
    days = round(hours / 24, 1)
    return f"{days:g} days"


def cost_text(m: dict[str, Any]) -> str:
    """What one check costs, in credits.

    Args:
        m (dict[str, Any]): Monitor from the API.

    Returns:
        str: The sentence.
    """
    if m.get("endpoint") == "articles":
        cap = articles_cap(m)
        most = f"at most {cap:,}" + (" by default" if cap == DEFAULT_MAX_ARTICLES else "")
        return (
            f"5 credits per started block of up to 100 new articles (so 1 new article costs 5; a check sends {most}, "
            f"so at most {plural(articles_most_credits(cap), 'credit')}); a check that finds nothing new is free"
        )
    credits = RUN_CREDITS.get(str(m.get("effort") or "medium"), 5)
    seconds = m.get("interval_seconds")
    per_day = f", about {plural(round(86400 / seconds * credits), 'credit')} a day" if isinstance(seconds, int) and 0 < seconds < 86400 else ""
    return f"{plural(credits, 'credit')} a check{per_day}, even when nothing is new"


def page_url(monitor_id: Any) -> str:
    """The monitor's page on the NewsCatcher Platform.

    Args:
        monitor_id (Any): The monitor's id.

    Returns:
        str: The URL.
    """
    return f"{PLATFORM_URL}/newsapi?s=monitors&m={quote(str(monitor_id), safe='')}"


def check_cost(m: dict[str, Any]) -> str:
    """What one extra check costs, in credits, without the daily estimate.

    Args:
        m (dict[str, Any]): Monitor from the API.

    Returns:
        str: The phrase.
    """
    if m.get("endpoint") == "articles":
        cap = articles_cap(m)
        most = f", at most {plural(articles_most_credits(cap), 'credit')}" if cap > DEFAULT_MAX_ARTICLES else ""
        return f"5 credits per started block of up to 100 new articles{most}; nothing new is free"
    return f"{plural(RUN_CREDITS.get(str(m.get('effort') or 'medium'), 5), 'credit')}, even if nothing is new"


def render_news_monitor(m: dict[str, Any], *, running: str | None = None) -> str:
    """One monitor in one line.

    Args:
        m (dict[str, Any]): Monitor from the API.
        running (str | None): A check is starting now (e.g. "first check running now"), so no "next check" time is given.

    Returns:
        str: The line.
    """
    params = m.get("params") or {}
    if m.get("endpoint") == "articles":
        kind = f"articles (up to {articles_cap(m):,} a check)"
    else:
        window = m.get("window_seconds")
        looks = (
            f", looks back {span_text(window)}"
            if isinstance(window, int) and window != DEFAULT_WINDOW_SECONDS
            else ""
        )
        kind = f"search ({m.get('effort') or 'medium'} effort{looks})"
    if m.get("status") == "paused":
        state = "paused: " + PAUSED_WHY.get(str(m.get("paused_reason")), "paused")
    elif running:
        state = running
    else:
        state = f"next check {when(m.get('next_run_at'))}"
    hooks = len(m.get("webhook_ids") or [])
    sends = plural(hooks, "webhook") if hooks else "no webhook (results are kept)"
    share = m.get("sharing_info") or {}
    if share:
        # Someone a monitor is shared with does not see its webhooks, and may only read it (view) or also change it (edit).
        sends = f"shared with you ({share.get('permission') or 'view'}: {'read only' if share.get('permission') in (None, 'view') else 'you can change it, not delete it or its webhooks'})"
    return (
        f"{m.get('id')} · \"{clip(m.get('name'), 80)}\" · news monitor, {kind} · \"{clip(params.get('q') or '', 100)}\" · "
        f"{str(m.get('schedule_human_readable') or m['cron']) + ' (' + str(m.get('timezone') or 'UTC') + ')' if m.get('cron') else every_text(m.get('interval_seconds'))} · {state} · {sends}"
    )


def render_run(r: dict[str, Any]) -> str:
    """One check of a monitor in one line.

    Args:
        r (dict[str, Any]): Run from the API.

    Returns:
        str: The line.
    """
    status = r.get("status") or "running"
    if status == "running":
        return f"- {r.get('id')} · {when(r.get('started_at'))} · running"
    return (
        f"- {r.get('id')} · {when(r.get('started_at'))} · {status} · new {r.get('new') or 0}, "
        f"kept or sent {r.get('delivered') or 0} · {plural(int(r.get('credits') or 0), 'credit')}"
        + (f" · {clip(str(r['error']).replace('max_results_per_run', 'max_articles'), 200)}" if r.get("error") else "")
    )


def render_item(item: dict[str, Any]) -> str:
    """One kept result.

    Args:
        item (dict[str, Any]): A result, in the shape ``search_news`` or ``list_articles`` returns it.

    Returns:
        str: The lines.
    """
    source = (item.get("source") or {}).get("name") or (item.get("source") or {}).get("domain") or item.get("domain_url") or ""
    day = when(item.get("published_at") or item.get("published_date"))
    summary = item.get("summary_en") or item.get("summary") or item.get("snippet") or ""
    return (
        f"- {day} · {source} · {clip(item.get('title_en') or item.get('title') or '', 140)}\n"
        + (f"  {clip(summary, 200)}\n" if summary else "")
        + f"  {item.get('url') or item.get('link') or ''}"
    )


def render_results(data: dict[str, Any], limit: int | None, sent: dict[Any, Any] | None = None) -> str:
    """The results a monitor kept, by check, latest first, saying what is left out and how to see it.

    An agent that reads the default answer must not mistake part of a check for the whole of it, so the latest check
    is shown in full unless ``limit`` says otherwise, and every cut is named with the ``limit`` that shows the rest.

    Args:
        data (dict[str, Any]): The API answer: ``checks`` (each with its ``items``), ``items_total``.
        limit (int | None): Results to show in all; None shows the latest check in full, then older checks up to
            ``RESULTS_SHOWN`` results in all.
        sent (dict[Any, Any] | None): Results each check sent, by run id, when known: a check that sent more than is
            kept says so.

    Returns:
        str: The text.
    """
    checks = (data or {}).get("checks") or []
    if not checks:
        return "Nothing kept yet. Results show here once a check finds something new."
    kept = sum(len(c.get("items") or []) for c in checks)
    budget = limit if limit is not None else max(RESULTS_SHOWN, len(checks[0].get("items") or []))
    every = min(kept, 100)
    out, shown = [], 0
    for i, c in enumerate(checks):
        items = c.get("items") or []
        if shown >= budget:
            rest = sum(len(x.get("items") or []) for x in checks[i:])
            out.append(
                f"\n… {plural(len(checks) - i, 'older check')} ({plural(rest, 'result')}) not shown: "
                f"limit={every} shows everything kept."
            )
            break
        part = items[: budget - shown]
        n_sent = (sent or {}).get(c.get("run_id"))
        size = (
            f"{len(items)} of the {n_sent} results it sent (only the newest {KEPT_RESULTS} results are kept)"
            if isinstance(n_sent, int) and n_sent > len(items)
            else plural(len(items), "result")
        )
        out.append(f"\nCheck {c.get('run_id')} · {when(c.get('delivered_at'))} · {size}")
        out.extend(render_item(it) for it in part)
        shown += len(part)
        if len(part) < len(items):
            out.append(
                f"… showing {len(part)} of the {len(items)} results of this check: limit={shown + len(items) - len(part)} "
                "shows all of it."
            )
    head = f"{plural(int(data.get('items_total') or kept), 'result')} kept, the last 100 at most, by check, latest first."
    if shown < kept:
        head += f" Showing {shown} of {kept}: limit={every} shows them all."
    return "\n".join([head, *out])


def check_articles_query(query: str) -> None:
    """Hold an articles monitor to the rules of a list_articles query, before anything is saved.

    Args:
        query (str): The boolean query.

    Raises:
        UserError: The API would refuse the query; the message says how to fix it.
    """
    try:
        check_boolean_query(query)
    except ValueError as err:
        raise UserError(f"query: {err}") from err


def monitor_params(
    query: str,
    *,
    endpoint: str,
    limit: int,
    group: str,
    min_newsrooms: int | None,
    languages: list[str] | None,
    countries: list[str] | None,
    sources: list[str] | None,
    exclude_languages: list[str] | None,
    exclude_countries: list[str] | None,
    exclude_sources: list[str] | None,
    include_non_news: bool = False,
    search_in: list[str] | None = None,
    exclude_duplicates: bool = False,
    top_sources: str | None = None,
    max_source_rank: int | None = None,
    min_words: int | None = None,
) -> dict[str, object]:
    """The saved query: the body of a ``/search`` or ``/articles`` call, without effort.

    Args:
        query (str): The words or boolean query.
        endpoint (str): ``search`` or ``articles``.
        limit (int): Results per check (search monitors).
        group (str): How results are grouped (search monitors).
        min_newsrooms (int | None): Only stories covered by at least this many newsrooms (search monitors).
        languages (list[str] | None): Only these languages.
        countries (list[str] | None): Only these countries.
        sources (list[str] | None): Only these publishers.
        exclude_languages (list[str] | None): Not these languages.
        exclude_countries (list[str] | None): Not these countries.
        exclude_sources (list[str] | None): Not these publishers.
        include_non_news (bool): Also press releases, blogs and opinion (search monitors).
        search_in (list[str] | None): Where the query is matched (articles monitors).
        exclude_duplicates (bool): Leave out syndicated copies (articles monitors).
        top_sources (str | None): Only the best-ranked publishers, e.g. "top 100 US" (articles monitors).
        max_source_rank (int | None): Only publishers at or better than this traffic rank (articles monitors).
        min_words (int | None): Only articles with at least this many words (articles monitors).

    Returns:
        dict[str, object]: The monitor's ``params``.

    Raises:
        UserError: A filter of the other kind of monitor was given.
    """
    if endpoint == "search":
        articles_only = {
            "search_in": search_in,
            "exclude_duplicates": exclude_duplicates or None,
            "top_sources": top_sources,
            "max_source_rank": max_source_rank,
            "min_words": min_words,
        }
        given = [name for name, value in articles_only.items() if value]
        if given:
            one = len(given) == 1
            raise UserError(
                f"{', '.join(given)} only {'applies' if one else 'apply'} to articles monitors (endpoint=articles); "
                f"leave {'it' if one else 'them'} out for a search monitor."
            )
        kind_only: dict[str, object] = {
            "limit": limit,
            "collapse": "duplicates" if group == "all" else group,
            "min_newsrooms": min_newsrooms,
            "content_type": "all" if include_non_news else None,
        }
    else:
        if include_non_news:
            raise UserError("include_non_news only applies to search monitors; leave it out for endpoint=articles.")
        kind_only = {
            "search_in": search_in or None,
            "exclude_duplicates": True if exclude_duplicates else None,
            "predefined_sources": top_sources,
            "to_rank": max_source_rank,
            "word_count_min": min_words,
        }
    return drop_none(
        {
            "q": query,
            **kind_only,
            **news_filters(languages, countries, sources, exclude_languages, exclude_countries, exclude_sources),
        }
    )


SEARCH_PAGE = 200  # the API's largest page of monitors
SEARCH_MAX_PAGES = 10  # name search reads at most this many pages (2,000 monitors)


def owned(query: dict[str, Any], ownership: str) -> dict[str, Any]:
    """The list query, with the ownership filter when it is not the API's default.

    Args:
        query (dict[str, Any]): The list query.
        ownership (str): ``all``, ``own`` or ``shared``.

    Returns:
        dict[str, Any]: The query to send.
    """
    return query if ownership == "all" else {**query, "ownership": ownership}


async def all_news_monitors(call: Call, ownership: str = "all") -> tuple[list[dict[str, Any]], int | None]:
    """Every news monitor the user can see, for a name search (the API has none).

    Args:
        call (Call): The tool call.
        ownership (str): ``all``, ``own`` or ``shared``.

    Returns:
        tuple[list[dict[str, Any]], int | None]: The monitors, and how many were read when the page cap cut the reading
        short (None when all were read).
    """
    out: list[dict[str, Any]] = []
    for page in range(SEARCH_MAX_PAGES):
        data = await call.client.get("news", "/monitors", owned({"limit": SEARCH_PAGE, "offset": page * SEARCH_PAGE}, ownership))
        rows = (data or {}).get("results") or []
        out.extend(rows)
        total = int((data or {}).get("total") or 0)
        if len(rows) < SEARCH_PAGE or len(out) >= total:
            return out, None
    return out, len(out)


def plan_line(data: dict[str, Any] | None) -> str:
    """What the plan allows, from the list: active monitors of the most allowed, and the shortest interval.

    Args:
        data (dict[str, Any] | None): The list answer.

    Returns:
        str: A line starting with a newline, or an empty string when the API sent none of it.
    """
    d = data or {}
    parts: list[str] = []
    if isinstance(d.get("active_count"), int):
        cap = d.get("max_active")
        parts.append(f"{d['active_count']} of {cap} active monitors" if isinstance(cap, int) else f"{d['active_count']} active monitors")
    if isinstance(d.get("min_interval_seconds"), int):
        parts.append(f"the shortest schedule is {every_text(d['min_interval_seconds'])}")
    if isinstance(d.get("max_results_per_run"), int):
        parts.append(f"an articles monitor sends up to {d['max_results_per_run']:,} articles a check at most (100 by default)")
    return f"\nPlan: {'; '.join(parts)}." if parts else ""


def register_news_monitor_tools(mcp: FastMCP, config: Config) -> None:
    """Register the news monitors toolset (part of ``monitors``).

    Args:
        mcp (FastMCP): The server.
        config (Config): Server settings.
    """

    @register(
        mcp,
        config,
        name="create_news_monitor",
        title="Create a news monitor",
        description=(
            "Watch a news query on a schedule (every N minutes, or at set times with cron + timezone) and keep only the results that are new each check. It is a saved "
            "search_news query (endpoint=search: ranked stories, effort low/medium/high at 1/5/10 credits a check) or a "
            "saved list_articles query (endpoint=articles: every matching article, 5 credits per started block of up to 100 "
            "new articles). "
            "A check is billed even when nothing is new (search). The first check runs now and is billed like any check: "
            "it sends what matches now (articles: one page, at most 100), or with backfill=true the last 2 days (articles: "
            "up to max_articles). An articles monitor sends at most max_articles a check (default 100): when more match, "
            "the newest are sent and the older ones of that period are skipped. "
            "Results are kept (the last 100, oldest dropped first), read them with get_news_monitor_results; webhook_ids "
            "is optional and sends each check's new results to the user's webhooks. A plan allows a number of "
            "active monitors (Free 10, others 100; paused ones do not count): creating or resuming past it is refused with the "
            "reason, so pause or delete one first. For a watchlist of "
            "companies or a research dataset use create_monitor instead; the monitor tools without \"news\" in the name "
            "do not see news monitors."
        ),
        toolset="monitors",
        api="news",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    )
    async def create_news_monitor(
        call: Call,
        query: Annotated[
            str,
            Field(
                min_length=1,
                max_length=500,
                description='What to watch, up to 500 characters (for more, make several monitors): keywords or a question for a search monitor, a boolean query for articles (quotes match an exact phrase, e.g. "Nvidia" AND (chips OR GPU)).',
            ),
        ],
        endpoint: Annotated[
            Literal["search", "articles"], Field(description="search (default): ranked stories. articles: every matching article.")
        ] = "search",
        effort: Annotated[
            Literal["low", "medium", "high"] | None,
            Field(description="Search monitors only: ranking effort and price per check: low 1 credit (default), medium 5, high 10."),
        ] = None,
        every_minutes: Annotated[EveryMinutes | None, Field(description="Minutes between checks (default 1440, daily). Or use cron.")] = None,
        cron: CronField = None,
        timezone: TimezoneField = None,
        limit: Annotated[int, Field(ge=1, le=100, description="Search monitors: results per check (default 20).")] = 20,
        group: Annotated[
            Literal["diverse", "story", "all"],
            Field(description="Search monitors: diverse (default), story (one per story) or all."),
        ] = "diverse",
        min_newsrooms: Annotated[
            int | None, Field(ge=0, description="Search monitors: only stories covered by at least this many newsrooms.")
        ] = None,
        include_non_news: Annotated[
            bool, Field(description="Search monitors: also press releases, blogs and opinion. Default false: real news only.")
        ] = False,
        window_hours: WindowHours = None,
        max_articles: MaxArticles = None,
        search_in: search_in(  # type: ignore[valid-type]
            "Articles monitors: where the query is matched (default title_body), e.g. [\"title\"] for headlines only."
        ) = None,
        exclude_duplicates: Annotated[bool, Field(description="Articles monitors: leave out syndicated copies of an article.")] = False,
        top_sources: TopSources = None,
        max_source_rank: Annotated[
            int | None,
            Field(ge=1, le=999999, description="Articles monitors: only publishers ranked at or better than this traffic rank (1 = biggest)."),
        ] = None,
        min_words: Annotated[int | None, Field(ge=0, description="Articles monitors: only articles with at least this many words.")] = None,
        languages: Languages = None,
        countries: Countries = None,
        sources: Sources = None,
        exclude_languages: ExcludeLanguages = None,
        exclude_countries: ExcludeCountries = None,
        exclude_sources: ExcludeSources = None,
        name: Annotated[str | None, Field(max_length=120, description="Monitor name (default: the query).")] = None,
        webhook_ids: NewsWebhookIds = None,
        backfill: Annotated[
            bool,
            Field(
                description=(
                    "First check, billed either way: false (default) sends what matches now (articles: one page); true "
                    "sends what matches from the last 2 days (articles: up to max_articles). Search monitors get the same either way."
                )
            ),
        ] = False,
    ) -> str:
        """Create a news monitor."""
        if webhook_ids and len(webhook_ids) > 5:
            raise UserError("A news monitor sends to at most 5 webhooks.")
        if endpoint == "articles" and effort is not None:
            raise UserError("effort only applies to search monitors: leave it out for endpoint=articles (priced 5 credits per started block of up to 100 new articles).")
        if endpoint == "articles" and window_hours is not None:
            raise UserError("window_hours only applies to search monitors: an articles monitor reads on from where its last check stopped.")
        if endpoint == "search" and max_articles is not None:
            raise UserError("max_articles only applies to articles monitors: a search monitor sends up to limit results a check.")
        if endpoint == "articles":
            check_articles_query(query)
        params = monitor_params(
            query,
            endpoint=endpoint,
            limit=limit,
            group=group,
            min_newsrooms=min_newsrooms,
            languages=languages,
            countries=countries,
            sources=sources,
            exclude_languages=exclude_languages,
            exclude_countries=exclude_countries,
            exclude_sources=exclude_sources,
            include_non_news=include_non_news,
            search_in=search_in,
            exclude_duplicates=exclude_duplicates,
            top_sources=top_sources,
            max_source_rank=max_source_rank,
            min_words=min_words,
        )
        schedule = schedule_fields(every_minutes, cron, timezone, new=True)
        window = None
        if endpoint == "search":
            minutes = schedule["interval_seconds"] // 60 if "interval_seconds" in schedule else None
            window = window_hours * 3600 if window_hours is not None else gap_window(minutes)
        body = drop_none(
            {
                "name": clip(name or query, 120),
                "endpoint": endpoint,
                "effort": (effort or "low") if endpoint == "search" else None,
                "params": params,
                **schedule,
                "window_seconds": window,
                "max_results_per_run": max_articles,
                "webhook_ids": webhook_ids or [],
                "backfill": backfill,
            }
        )
        # A retry could make a second monitor, so a failed create is never resent.
        try:
            m = await call.client.post("news", "/monitors", body, idempotent=False)
        except ApiError as err:
            if window is not None and window_hours is None and err.status == 422 and "window_seconds" in err.message:
                raise UserError(
                    f"{err.message.replace('window_seconds: ', '')} A search check looks back to the one before it, so checking "
                    f"{every_text(schedule['interval_seconds'])} needs a longer look-back than that. Check more often, or "
                    "set window_hours to what the plan allows and accept that news published between checks beyond it is missed. "
                    "Nothing was created or charged."
                ) from err
            in_tool_terms(err)
            raise
        first = "what matches from the last 2 days" if backfill else "what matches now"
        tail = (
            f"\nCost: {cost_text(m)}. The first check runs now, is billed like any check and keeps {first}; after that it "
            "keeps only what is new."
        )
        if webhook_ids:
            tail += f" Results go to {plural(len(webhook_ids), 'webhook')}, and are kept."
        else:
            tail += " With no webhook, read the results with get_news_monitor_results."
        tail += kept_note(m)
        tail += f"\nPage: {page_url(m.get('id'))}"
        return f"Created news monitor {render_news_monitor(m, running="first check running now")}{tail}"

    @register(
        mcp,
        config,
        name="get_news_monitor",
        title="Get news monitors",
        description=(
            "Show one news monitor (its query, schedule, state, webhooks and recent checks), or with no monitor_id, all "
            "your news monitors, newest first. search finds them by name or words. Free. Company and dataset monitors "
            "are shown by get_monitor instead."
        ),
        toolset="monitors",
        api="news",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    )
    async def get_news_monitor(
        call: Call,
        monitor_id: Annotated[str | None, Field(description="The monitor; leave out to list all.")] = None,
        search: Annotated[str | None, Field(description="When listing: only monitors whose name or words contain this.")] = None,
        limit: Annotated[int, Field(ge=1, le=200, description="When listing: at most this many (default 50).")] = 50,
        offset: Annotated[int, Field(ge=0, description="When listing: how many to skip, for the next page.")] = 0,
        ownership: Annotated[
            Literal["all", "own", "shared"],
            Field(description="When listing: all (default), own (the ones you made) or shared (the ones shared with you)."),
        ] = "all",
        format: Annotated[Literal["text", "json"], Field(description="text (default) or json.")] = "text",
    ) -> str:
        """Show one news monitor or all of them."""
        if not monitor_id:
            if search:
                # The API has no name search: read every page (200 a call), then filter.
                ms, page_at = await all_news_monitors(call, ownership)
                needle = search.lower()
                ms = [m for m in ms if needle in f"{m.get('name') or ''} {(m.get('params') or {}).get('q') or ''}".lower()]
                if format == "json":
                    return to_json({"total": len(ms), "results": ms})
                if not ms:
                    return f'No news monitors match "{search}".'
                cut = f"\nOnly the first {page_at} monitors were searched." if page_at else ""
                return "\n".join(f"- {render_news_monitor(m)}" for m in ms) + cut
            data = await call.client.get("news", "/monitors", owned({"limit": limit, "offset": offset}, ownership))
            if format == "json":
                return to_json(data)
            ms = (data or {}).get("results") or []
            if not ms:
                return "No news monitors yet. Create one with create_news_monitor." + plan_line(data)
            total = int((data or {}).get("total") or len(ms))
            more = f"\nShowing {offset + 1}-{offset + len(ms)} of {total}." + (f" Next page: offset={offset + limit}." if offset + limit < total else "")
            return "\n".join(f"- {render_news_monitor(m)}" for m in ms) + more + plan_line(data)
        mid = quote(monitor_id, safe="")
        m, runs = await asyncio.gather(
            call.client.get("news", f"/monitors/{mid}"),
            call.client.get("news", f"/monitors/{mid}/runs", {"limit": 5}),
        )
        if format == "json":
            return to_json({**m, "recent_runs": (runs or {}).get("results")})
        rs = (runs or {}).get("results") or []
        recent = "Recent checks:\n" + "\n".join(render_run(r) for r in rs) if rs else "No checks yet."
        if rs and rs[0].get("status") == "delivery_failed":
            recent += (
                "\nThe latest check's results did not reach the webhooks (the reason is on that line). What a check found "
                "is still kept in get_news_monitor_results; a refused batch is sent again a few times before the next "
                "check, with no new search or charge. The webhook's history on the NewsCatcher Platform shows what it "
                "answered. After 10 failed checks in a row the monitor pauses."
            )
        total = int((runs or {}).get("total") or len(rs))
        more = f" (latest {len(rs)} of {total})" if total > len(rs) else ""
        return (
            f"{render_news_monitor(m)}\nCost: {cost_text(m)}.\n"
            + ("" if m.get("initialized", True) else "Its next check only marks what exists as seen, keeps nothing and is free.\n")
            + f"{recent}{more}\nRead what it kept with get_news_monitor_results. Page: {page_url(m.get('id'))}"
        )

    @register(
        mcp,
        config,
        name="get_news_monitor_results",
        title="Get news monitor results",
        description=(
            "The results a news monitor kept (the last 100 it found), grouped by check, latest first, each with source, "
            "date and link. The latest check is shown in full by default, and the answer says when results are left out. "
            "Works with or without webhooks. Free. Nothing is kept for the silent check after its query was edited."
        ),
        toolset="monitors",
        api="news",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    )
    async def get_news_monitor_results(
        call: Call,
        monitor_id: Annotated[str, Field(min_length=1, description="The news monitor.")],
        limit: Annotated[
            Annotated[int, Field(ge=1, le=100)] | None,
            Field(description="Results to show in all (default: the whole latest check, then older checks up to 25 in all). 100 shows everything kept."),
        ] = None,
        format: Annotated[Literal["text", "json"], Field(description="text (default) or json (everything kept).")] = "text",
    ) -> str:
        """The results a news monitor kept."""
        mid = quote(monitor_id, safe="")
        # The checks' own counts tell when a check sent more than is kept; reading them is free and optional.
        data, runs = await asyncio.gather(
            call.client.get("news", f"/monitors/{mid}/results", {"limit": 100}),
            call.client.get("news", f"/monitors/{mid}/runs", {"limit": 100}),
            return_exceptions=True,
        )
        if isinstance(data, BaseException):
            err = data
            if not isinstance(err, ApiError) or err.status < 500:
                raise err
            cid = f" (Correlation-ID {err.correlation_id})" if err.correlation_id else ""
            raise UserError(
                f"The kept results could not be read right now{cid}. The monitor itself keeps checking: get_news_monitor shows "
                "its checks and how many results each found. Tell the user the results are unavailable and try again later."
            ) from err
        if format == "json":
            return to_json(data)
        listed = runs.get("results") if isinstance(runs, dict) else None
        sent = {r.get("id"): r.get("delivered") for r in listed or [] if isinstance(r, dict)}
        return render_results(data, limit, sent)

    @register(
        mcp,
        config,
        name="update_news_monitor",
        title="Update a news monitor",
        description=(
            "Change a news monitor: pause it, resume a paused one (runs one billed check right away that catches up on what "
            "was missed, or with backfill=false only marks it as seen, free), check now (an extra billed "
            "check every time it is called, so do not repeat it; the schedule stays as it was), rename it, change its words, schedule, effort, "
            "look-back (window_hours, search), cap per check (max_articles, articles) or webhooks, or delete it (its checks, kept results "
            "and webhook links go with it). New words start it over: the results kept so far are deleted, and the next check "
            "keeps nothing, sends nothing and is free. webhook_ids replaces the set; an empty list detaches all."
        ),
        toolset="monitors",
        api="news",
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    )
    async def update_news_monitor(
        call: Call,
        monitor_id: Annotated[str, Field(min_length=1, description="The news monitor.")],
        action: Annotated[
            Literal["edit", "pause", "resume", "run_now", "delete"], Field(description="What to do (default edit).")
        ] = "edit",
        name: Annotated[str | None, Field(min_length=1, max_length=120, description="New name.")] = None,
        query: Annotated[str | None, Field(min_length=1, max_length=500, description="New words or boolean query.")] = None,
        every_minutes: Annotated[int | None, Field(ge=MIN_EVERY_MINUTES, le=MAX_EVERY_MINUTES, description="New minutes between checks. Or use cron.")] = None,
        cron: CronField = None,
        timezone: TimezoneField = None,
        effort: Annotated[
            Literal["low", "medium", "high"] | None, Field(description="Search monitors: new effort, which sets the price of every check.")
        ] = None,
        window_hours: WindowHours = None,
        max_articles: MaxArticles = None,
        webhook_ids: NewsWebhookIds = None,
        clear_webhooks: Annotated[bool, Field(description="Detach every webhook (webhook_ids left out).")] = False,
        backfill: Annotated[
            bool,
            Field(
                description=(
                    "action=resume only. true (default): the check that runs at once sends what was missed while paused, "
                    "billed. false: it only marks that as seen, free; only later news is kept."
                )
            ),
        ] = True,
    ) -> str:
        """Pause, resume, check now, edit or delete a news monitor."""
        mid = quote(monitor_id, safe="")
        if action == "delete":
            await call.client.delete("news", f"/monitors/{mid}")
            return f"Deleted news monitor {monitor_id} (its checks, kept results and webhook links went with it)."
        if action in ("pause", "resume", "run_now"):
            path = {"pause": "pause", "resume": "resume", "run_now": "run"}[action]
            if not backfill and action != "resume":
                raise UserError("backfill only applies to action=resume.")
            if action == "resume":
                current = await call.client.get("news", f"/monitors/{mid}")
                if current.get("status") == "active":
                    return f"Already active, nothing changed: {render_news_monitor(current)}"
            payload = {"backfill": False} if action == "resume" and not backfill else None
            m = await call.client.post("news", f"/monitors/{mid}/{path}", payload, idempotent=False)
            if action == "run_now":
                return (
                    f"Checking now: {render_news_monitor(m, running='check running now')}\nThis extra check costs "
                    f"{check_cost(m)}. It starts within seconds; read the check with get_news_monitor and what it kept with "
                    "get_news_monitor_results."
                )
            if action == "resume":
                return (
                    f"Resumed {render_news_monitor(m, running='check running now')}\n"
                    + (
                        f"It runs one check right away that sends what was missed ({check_cost(m)})"
                        if backfill
                        else "It runs one check right away that only marks what was missed as seen (free)"
                    )
                    + "; then it continues on the schedule."
                )
            return f"Paused {render_news_monitor(m)}"
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        body.update(schedule_fields(every_minutes, cron, timezone, new=False))
        if effort is not None:
            body["effort"] = effort
        if webhook_ids is not None:
            if len(webhook_ids) > 5:
                raise UserError("A news monitor sends to at most 5 webhooks.")
            body["webhook_ids"] = webhook_ids
        elif clear_webhooks:
            body["webhook_ids"] = []
        if window_hours is not None:
            body["window_seconds"] = window_hours * 3600
        if max_articles is not None:
            body["max_results_per_run"] = max_articles
        needed = gap_window(every_minutes) if window_hours is None else None
        current: dict[str, Any] | None = None
        if query is not None or needed is not None:
            current = await call.client.get("news", f"/monitors/{mid}")
        if query is not None and current is not None:
            if current.get("endpoint") == "articles":
                check_articles_query(query)
            body["params"] = {**(current.get("params") or {}), "q": query}
        widened = False
        if needed is not None and current is not None and current.get("endpoint") != "articles":
            # Keep the look-back as long as the new gap between checks, or the checks would miss what came out between them.
            if int(current.get("window_seconds") or DEFAULT_WINDOW_SECONDS) < needed:
                body["window_seconds"], widened = needed, True
        if not body:
            raise UserError("Nothing to change: give an action or fields to edit.")
        try:
            m = await call.client.patch("news", f"/monitors/{mid}", body)
        except ApiError as err:
            if widened and err.status == 422 and "window_seconds" in err.message:
                raise UserError(
                    f"{err.message.replace('window_seconds: ', '')} A search check looks back to the one before it, so checking "
                    f"{every_text((every_minutes or 0) * 60)} needs a longer look-back than that. Check more often, or "
                    "also set window_hours to what the plan allows and accept that news published between checks beyond it is missed. "
                    "Nothing was changed."
                ) from err
            in_tool_terms(err)
            raise
        note = (
            "\nNew words start it over: the results kept so far are deleted, and the next check keeps nothing, sends nothing and is free."
            if query is not None
            else ""
        )
        if widened:
            note += f"\nIts look-back was raised to {span_text(int(body['window_seconds']))} so each check reaches back to the one before it."
        if max_articles is not None or webhook_ids is not None or clear_webhooks:
            note += kept_note(m)
        return f"Updated {render_news_monitor(m)}{note}"
