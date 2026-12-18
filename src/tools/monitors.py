"""Monitor tools: create_monitor, get_monitor, get_monitor_updates, update_monitor."""

import asyncio
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastmcp import FastMCP
from pydantic import Field

from src.config import Config
from src.formatting import clip, plural, table, to_json, when
from src.lenient import JsonText, TokenList
from src.tools.common import Call, UserError, register
from src.tools.params import (
    CompanyItem,
    Cursor,
    PageSize,
    Schedule,
    Search,
    WebhookIds,
    drop_none,
    items,
    page_note,
    page_params,
    schedule_body,
    schedule_text,
    to_company_in,
)


# A page of a monitor's feed (feed=true) unless limit says otherwise.
FEED_PAGE = 25
# The most deliveries of one run shown at once; past it the answer pages with offset.
DELIVERY_PAGE = 200


def render_monitor(m: dict[str, Any]) -> str:
    """One monitor in one line.

    Args:
        m (dict[str, Any]): Monitor from the API.

    Returns:
        str: The line.
    """
    if m.get("kind") == "dataset":
        dataset = m.get("dataset") or {}
        who = f're-runs "{clip(m.get("query") or dataset.get("topic") or "", 120)}" ({dataset.get("mode") or "fast"})'
    else:
        who = (
            plural(len(m.get("companies") or []), "company", "companies")
            + (f" (follows list {m['list_id']})" if m.get("list_id") else "")
            + (f', watching for "{clip(m["query"], 100)}"' if m.get("query") else ", every story")
        )
    if m.get("enabled"):
        state = f"next run {when(m.get('next_run_at'))}"
    else:
        state = "paused" + (f" ({m['paused_reason']})" if m.get("paused_reason") else "")
    free = " · free (the account's free monitor: its runs cost nothing)" if m.get("free") else ""
    return f"{m.get('monitor_id')} · \"{clip(m.get('name'), 80)}\" · {m.get('kind')} monitor · {who} · {schedule_text(m.get('schedule'))} · {state}{free}"


def story_line(s: dict[str, Any], update: Any = None) -> str:
    """One delivered story.

    Args:
        s (dict[str, Any]): Story.
        update (Any): None when unknown, else whether it is an update to an earlier story.

    Returns:
        str: The lines.
    """
    tag = "" if update is None else "[update] " if update else "[new] "
    importance = s.get("importance") if s.get("importance") is not None else "?"
    outlets = s.get("outlets") if s.get("outlets") is not None else "?"
    return (
        f"- {tag}{s.get('last_date') or s.get('first_date') or ''} · {s.get('domain') or ''} · {s.get('story_type') or ''} · "
        f"importance {importance} · {outlets} outlets · {clip(s.get('headline') or '', 140)}\n"
        f"  {clip(s.get('summary') or '', 200)}\n"
        f"  {(s.get('lead') or {}).get('url') or ''}"
    )



def feed_head(shown: int, total: Any, offset: int, noun: str, nouns: str) -> str:
    """The line over one page of a monitor's feed: what it shows of the total and how to get the next page.

    Args:
        shown (int): Items on this page.
        total (Any): The feed's total from the API (an int; anything else when unknown).
        offset (int): Items skipped before this page.
        noun (str): Singular item name.
        nouns (str): Plural item name.

    Returns:
        str: e.g. ``"Rows 26-50 of 312, newest first. Next page: offset=50."``.
    """
    if not isinstance(total, int):
        return f"{plural(shown, noun, nouns)}, newest first."
    span = f"{nouns.capitalize()} {offset + 1}-{offset + shown} of {total}, newest first."
    return span + (f" Next page: offset={offset + shown}." if offset + shown < total else "")


def render_rows_page(data: Any, offset: int) -> str:
    """One page of a dataset monitor's rows as a table (``GET /monitors/{id}/rows``).

    The API gives each row as ``{"row": {column: value}, "run_id", "created_at"}``; the table shows the row's own
    columns and the run it came from.

    Args:
        data (Any): The API answer: ``rows``, ``total``, ``offset``.
        offset (int): Rows skipped before this page.

    Returns:
        str: The page.
    """
    items_ = (data or {}).get("rows") or []
    total = (data or {}).get("total")
    if not items_:
        if offset and isinstance(total, int) and total:
            return f"No rows past offset {offset}; the monitor has {total}."
        return "This dataset monitor has no rows yet."
    rows = [{**(r.get("row") or {}), "run_id": r.get("run_id")} for r in items_]
    hidden = ("rank", "origin", "related_company", "run_id")
    cols = list(dict.fromkeys(c for r in rows for c in r if c not in hidden)) + ["run_id"]
    head = feed_head(len(rows), total, offset, "row", "rows")
    return f"{head} Includes the source run's rows; run_id is the run each row came from.\n{table(cols, rows, 140)}"


def render_stories_page(data: Any, offset: int, days: int | None) -> str:
    """One page of a company monitor's story feed (``GET /monitors/{id}/stories``).

    Args:
        data (Any): The API answer: ``stories``, ``total``, ``offset``.
        offset (int): Stories skipped before this page.
        days (int | None): The window asked for; None for the whole feed.

    Returns:
        str: The page.
    """
    ss = (data or {}).get("stories") or []
    total = (data or {}).get("total")
    if not ss:
        if offset and isinstance(total, int) and total:
            return f"No stories past offset {offset}; the feed has {total}."
        return f"No stories in the last {days} days." if days else "No stories in this monitor's feed yet."
    return feed_head(len(ss), total, offset, "story", "stories") + "\n" + "\n".join(story_line(s) for s in ss)


ScheduleArg = Annotated[Schedule | None, JsonText]
Companies500 = items(CompanyItem, max_length=500)


def register_monitor_tools(mcp: FastMCP, config: Config) -> None:
    """Register the monitors toolset.

    Args:
        mcp (FastMCP): The server.
        config (Config): Server settings.
    """

    @register(
        mcp,
        config,
        name="create_monitor",
        title="Create a monitor",
        description=(
            "Watch for new developments on a schedule and get only what is new each run. Three ways: "
            '(1) from_run_id: "monitor this" for a finished research run (an events dataset is re-run for new rows; a '
            "company run becomes a company monitor); "
            "(2) companies or company_list_id: new stories about those companies, optionally only those matching query "
            '(e.g. "funding, M&A, executive changes"); '
            "the default schedule is daily 09:00 UTC. Read deliveries with get_monitor_updates. Monitors are billed per run "
            "or per company update (see the pricing docs), even when a run finds nothing new; failed runs are free. "
            "To keep a news search or article query updated, use create_news_monitor instead."
        ),
        toolset="monitors",
        api="agent",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    )
    async def create_monitor(
        call: Call,
        from_run_id: Annotated[str | None, Field(description="A succeeded research run to keep updated.")] = None,
        companies: Annotated[Companies500 | None, TokenList, Field(description="Companies by domain.")] = None,
        company_list_id: Annotated[
            str | None, Field(description="A saved company list; the monitor follows changes to the list.")
        ] = None,
        query: Annotated[
            str | None,
            Field(description="Company monitors: only stories about this. Dataset monitors: the research request (default: the run's query)."),
        ] = None,
        name: Annotated[str | None, Field(description="Monitor name.")] = None,
        schedule: Annotated[
            ScheduleArg, Field(description="When it runs (default daily at 09:00 UTC; weekly for standard/max datasets).")
        ] = None,
        include_market_activity: Annotated[
            bool | None, Field(description="Company monitors: also stock moves and analyst ratings (default false).")
        ] = None,
        run_now: Annotated[
            bool, Field(description="Also run it right away (within ~5 minutes) instead of waiting for the schedule.")
        ] = False,
        webhook_ids: WebhookIds = None,
    ) -> str:
        """Create a dataset or company monitor."""
        if sum(bool(x) for x in (from_run_id, companies, company_list_id)) != 1:
            raise UserError("Give exactly one of from_run_id, companies or company_list_id.")
        kind = "companies"
        if from_run_id:
            run = await call.client.get("agent", f"/runs/{quote(from_run_id, safe='')}")
            if run.get("status") != "succeeded":
                raise UserError(f"Run {from_run_id} is {run.get('status')}; only a succeeded run can be monitored.")
            kind = "companies" if run.get("kind") == "companies" else "dataset"
        body = drop_none(
            {
                "kind": kind,
                "name": name,
                "from_run_id": from_run_id,
                "companies": to_company_in(companies) if companies else None,
                "list_id": company_list_id,
                "query": query,
                "schedule": schedule_body(schedule),
                "settings": {"include_market_activity": include_market_activity} if include_market_activity is not None else None,
                "webhook_ids": webhook_ids or None,
            }
        )
        m = await call.client.post("agent", "/monitors", body)
        tail = ""
        if run_now:
            await call.client.post("agent", f"/monitors/{quote(m['monitor_id'], safe='')}/run", {})
            tail = "\nRunning now (starts within ~5 minutes). Check it with get_monitor_updates."
        if webhook_ids:
            tail += f"\nEach run's new results also go to {plural(len(webhook_ids), 'webhook')}."
        return f"Created monitor {render_monitor(m)}{tail}"

    @register(
        mcp,
        config,
        name="get_monitor",
        title="Get monitors",
        description=(
            "Show one monitor (settings, schedule, state and its recent runs), or with no monitor_id, all your monitors; "
            "search finds them by name or topic. Free. These are company and dataset monitors; news monitors are shown by "
            "get_news_monitor."
        ),
        toolset="monitors",
        api="agent",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    )
    async def get_monitor(
        call: Call,
        monitor_id: Annotated[str | None, Field(description="The monitor; leave out to list all.")] = None,
        search: Search = None,
        limit: PageSize = None,
        cursor: Cursor = None,
        format: Literal["text", "json"] = "text",
    ) -> str:
        """Show one monitor or all monitors."""
        if not monitor_id:
            data = await call.client.get("agent", "/monitors", page_params(search, limit, cursor))
            if format == "json":
                return to_json(data)
            ms = (data or {}).get("monitors") or []
            if not ms and (search or cursor):
                return f'No monitors match "{search}".' if search else "No more monitors."
            if not ms:
                return "No monitors yet. Create one with create_monitor, or start_research(keep_updated=true)."
            return "\n".join(f"- {render_monitor(m)}" for m in ms) + page_note(data, len(ms))
        mid = quote(monitor_id, safe="")
        m, runs = await asyncio.gather(
            call.client.get("agent", f"/monitors/{mid}"),
            call.client.get("agent", f"/monitors/{mid}/runs", {"limit": 5}),
        )
        if format == "json":
            return to_json({**m, "recent_runs": (runs or {}).get("runs")})
        rs = (runs or {}).get("runs") or []
        cs = m.get("companies") or []
        companies_line = ""
        if cs:
            companies_line = (
                f"Companies: {', '.join(c.get('domain') for c in cs[:40])}" + (f" … +{len(cs) - 40}" if len(cs) > 40 else "") + "\n"
            )
        if rs:
            recent = "Recent runs:\n" + "\n".join(
                f"- {r.get('run_id')} · {r.get('role')} · {r.get('status')} · {when(r.get('finished_at') or r.get('created_at'))}"
                + (f" · {r['error']}" if r.get("error") else "")
                for r in rs
            ) + "\nRead what a run delivered with get_monitor_updates."
        else:
            recent = "No runs yet."
        return f"{render_monitor(m)}\n{companies_line}{recent}"

    @register(
        mcp,
        config,
        name="get_monitor_updates",
        title="Get monitor updates",
        description=(
            "What a monitor delivered: the new (or grown) rows or stories of its latest run, or of a given run_id, each "
            "marked new or update, all of them by default (200 a page, the answer says when there are more). "
            "feed=true instead pages through everything the monitor has: a company monitor's story feed (from where it "
            "starts; `days` narrows it), a dataset monitor's rows. Free. For a news monitor use get_news_monitor_results."
        ),
        toolset="monitors",
        api="agent",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    )
    async def get_monitor_updates(
        call: Call,
        monitor_id: Annotated[str, Field(min_length=1, description="The monitor.")],
        run_id: Annotated[str | None, Field(description="A specific monitor run (default: the latest).")] = None,
        feed: Annotated[bool, Field(description="Every story or row the monitor has, newest first, instead of one run's delivery.")] = False,
        days: Annotated[
            Annotated[int, Field(ge=1)] | None,
            Field(description="With feed=true on a company monitor: only stories of the last `days` (default: the whole feed)."),
        ] = None,
        offset: Annotated[int, Field(ge=0, description="Stories or rows to skip, for the next page.")] = 0,
        limit: Annotated[
            Annotated[int, Field(ge=1, le=200)] | None,
            Field(description="Rows or stories to show (default: the run's whole delivery, 200 a page; with feed=true, 25 a page)."),
        ] = None,
        format: Literal["text", "json"] = "text",
    ) -> str:
        """Deliveries of a monitor run, or one page of a monitor's feed (a company monitor's stories, a dataset monitor's rows)."""
        mid = quote(monitor_id, safe="")
        if feed:
            page = limit or FEED_PAGE
            m = await call.client.get("agent", f"/monitors/{mid}")
            if m.get("kind") == "dataset":
                data = await call.client.get("agent", f"/monitors/{mid}/rows", {"limit": page, "offset": offset})
                if format == "json":
                    return to_json(data)
                return render_rows_page(data, offset)
            params = drop_none({"days": days, "limit": page, "offset": offset})
            data = await call.client.get("agent", f"/monitors/{mid}/stories", params)
            if format == "json":
                return to_json(data)
            return render_stories_page(data, offset, days)
        if not run_id:
            runs = await call.client.get("agent", f"/monitors/{mid}/runs", {"limit": 10})
            listed = (runs or {}).get("runs") or []
            # The "source" run is the research run the monitor was made from; its results are read with get_research.
            own = [r for r in listed if r.get("role") != "source"]
            finished = next((r for r in own if r.get("status") == "succeeded"), None)
            if not finished:
                active = next((r for r in own if r.get("status") in ("running", "queued")), None)
                source = next((r for r in listed if r.get("role") == "source"), None)
                m = await call.client.get("agent", f"/monitors/{mid}")
                parts = [
                    f"Monitor run {active.get('run_id')} is {active.get('status')}; check again in a few minutes."
                    if active
                    else "No monitor run has finished yet.",
                    f"Next scheduled run {when(m.get('next_run_at'))}." if m.get("enabled") else "The monitor is paused.",
                    f'Its starting results are in the run it was made from: get_research(run_id="{source.get("run_id")}").'
                    if source
                    else "",
                    "" if active else 'update_monitor(action="run_now") runs it within ~5 minutes.',
                ]
                return " ".join(p for p in parts if p)
            run_id = finished.get("run_id")
        r = await call.client.get("agent", f"/monitors/runs/{quote(str(run_id), safe='')}")
        rows = r.get("rows") or []
        stories = r.get("stories") or []
        n = len(rows) or len(stories)
        end = min(offset + (limit or DELIVERY_PAGE), n)
        cut = offset > 0 or end < n
        if format == "json":
            out = {**r, "rows": rows[offset:end], "stories": stories[offset:end]}
            if cut:
                out["shown"] = {"offset": offset, "count": max(end - offset, 0), "of": n, "next_offset": end if end < n else None}
            return to_json(out)
        head = (
            f"Monitor run {r.get('run_id')} · {r.get('status')} · {when(r.get('finished_at') or r.get('created_at'))}"
            + (f" · covers {r['window_from']} → {r.get('window_to')}" if r.get("window_from") else "")
            + f" · {plural(n, 'delivery', 'deliveries')}"
            + (f" (+{r['more']} more next run)" if r.get("more") else "")
        )
        companies = r.get("companies") or []
        cov = ""
        if companies:
            cov = "\nCompanies: " + " · ".join(
                (
                    f"{c.get('domain')} {c.get('news_status') or ''}"
                    + (f" ({c.get('created') or 0} new, {c.get('updated') or 0} updated)" if c.get("created") or c.get("updated") else "")
                ).strip()
                for c in companies[:30]
            )
        if not n:
            return f"{head}{cov}\nNothing new in this run."
        if offset >= n:
            return f"{head}{cov}\nNo deliveries past offset {offset}; this run delivered {n}."
        span = ""
        if cut:
            span = f"\nShowing deliveries {offset + 1}-{end} of {n}." + (f" Next page: offset={end}." if end < n else "")
        more = f"\n… {n - end} more not shown: offset={end} shows the next page." if end < n else ""
        if rows:
            cols = [c for c in (r.get("columns") or list(rows[0].keys())) if c not in ("rank", "origin", "related_company", "domain")]
            return f"{head}{cov}{span}\n{table(cols, rows[offset:end], 140)}{more}"
        return (
            f"{head}{cov}{span}\n"
            + "\n".join(
                story_line({**(x.get("story") or x), "domain": x.get("company") or (x.get("story") or {}).get("domain")}, x.get("update"))
                for x in stories[offset:end]
            )
            + more
        )

    @register(
        mcp,
        config,
        name="update_monitor",
        title="Update a monitor",
        description=(
            "Change a monitor: pause or resume it, run it now, edit its name, schedule, query or companies, or delete it. "
            "Resume with fill_gap=true (default) to also deliver what it missed while paused (up to 30 days). Company and "
            "dataset monitors only; a news monitor is changed with update_news_monitor."
        ),
        toolset="monitors",
        api="agent",
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    )
    async def update_monitor(
        call: Call,
        monitor_id: Annotated[str, Field(min_length=1, description="The monitor.")],
        action: Annotated[
            Literal["edit", "pause", "resume", "run_now", "delete"], Field(description="What to do (default edit).")
        ] = "edit",
        name: str | None = None,
        schedule: Annotated[ScheduleArg, Field(description="New schedule.")] = None,
        query: Annotated[
            str | None,
            Field(description='Company monitors: what to watch for ("" for every story). Dataset monitors: the research request.'),
        ] = None,
        companies: Annotated[
            Companies500 | None,
            TokenList,
            Field(description="Replace its companies (not for monitors that follow a list)."),
        ] = None,
        fill_gap: Annotated[bool, Field(description="With resume: deliver what it missed while paused.")] = True,
    ) -> str:
        """Pause, resume, run now, edit or delete a monitor."""
        mid = quote(monitor_id, safe="")
        if action == "delete":
            await call.client.delete("agent", f"/monitors/{mid}")
            return f"Deleted monitor {monitor_id} (its past runs stay in your history)."
        if action == "run_now":
            m = await call.client.post("agent", f"/monitors/{mid}/run", {})
            return f"Running {render_monitor(m)}\nIt starts within ~5 minutes; read it with get_monitor_updates."
        body: dict[str, Any] = {}
        if action == "pause":
            body["enabled"] = False
        if action == "resume":
            body.update(enabled=True, fill_gap=fill_gap)
        if name is not None:
            body["name"] = name
        if schedule:
            body["schedule"] = schedule_body(schedule)
        if query is not None:
            body["query"] = query
        if companies:
            body["companies"] = to_company_in(companies)
        if not body:
            raise UserError("Nothing to change: give an action or fields to edit.")
        m = await call.client.patch("agent", f"/monitors/{mid}", body)
        return f"Updated {render_monitor(m)}"
