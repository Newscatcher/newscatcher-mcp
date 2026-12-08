"""Research agent tools: start_research, get_research, cancel_research."""

import asyncio
import math
import re
import time
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastmcp import FastMCP
from pydantic import BeforeValidator, Field

from src.config import Config
from src.formatting import clip, num, plural, table, to_json, when
from src.lenient import JsonText, TokenList
from src.tools.common import Call, UserError, register
from src.tools.params import (
    CompanyItem,
    Schedule,
    WebhookIds,
    drop_none,
    items,
    schedule_body,
    schedule_text,
    to_company_in,
)

TERMINAL = {"succeeded", "failed", "cancelled"}

# Rows one run may ask for, set on the Agent API (more is refused with too_many_rows). It caps a new run's max_rows
# and the rows one continuation adds (the API's own continuation cap, 200, is higher). Change it here if that setting
# changes. A run reaches 1,000 rows at most over all its continuations (Agent API 1.19.0).
PLAN_MAX_ROWS = 100
MAX_RUN_ROWS = 1000


ETA = {
    "fast": "Fast runs usually finish in 3–10 minutes",
    "standard": "Standard runs take 10–30 minutes",
    "max": "Max runs take 15–40 minutes",
    "companies": (
        "company runs search about 3 companies at a time per account, across all its company runs and monitors; "
        "typically 1–2 minutes per company, large companies 5–20 minutes each"
    ),
}

# Minutes per company at the account's company queue limits, typical and slowest; scales the companies time estimate.
COMPANY_MINUTES = (1, 2)

# Company news_status values that count as failed (not charged), as the API counts companies_failed.
FAILED_NEWS = ("out_of_time", "internal_error", "model_unavailable", "failed")

# A company's news_status when the run ended its turn without news (the API puts the company's error code there), in
# the order they are explained. Unlike no_news, these say nothing about whether the company had news.
MISSING_NEWS = {
    "out_of_time": "ran out of time",
    "model_unavailable": "a model was unavailable",
    "internal_error": "something went wrong",
    "failed": "something went wrong",
    "not_searched": "the run ended before reaching them",
}

# PAYG list prices in credits, approved Oct 15 2026; company monitors raised to 3,000 credits a company a month on
# Nov 2. Used only for dry-run estimates. Enterprise plans can differ. Change them here if pricing changes.
PRICES: dict[str, Any] = {
    "run": {"fast": 1000, "standard": 3000, "max": 6000},
    # Each 50 rows delivered past the first 50.
    "extra50": {"fast": 500, "standard": 1500, "max": 3000},
    "per_company": 500,
    "company_monitor_per_month": 3000,
}


def credits(n: int) -> str:
    """``"6,000 credits"``. Prices are always given in credits, never in currency.

    Args:
        n (int): Credits.

    Returns:
        str: The phrase.
    """
    return f"{num(n)} credits"


# Words that pin a time window: dates, months, years, relative periods.
_WINDOW_RE = re.compile(
    r"\b(19|20)\d{2}\b|\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\b|"
    r"\b(today|yesterday|tonight|week|weekly|month|monthly|quarter|year|days?|hours?|since|past|last|recent(ly)?|latest|"
    r"this|q[1-4]|h[12]|ytd)\b|\d{4}-\d{2}",
    re.IGNORECASE,
)
# Asking for articles instead of events: the agent should be told what happened, not to collect coverage.
_COVERAGE_RE = re.compile(
    r"\b(news|articles?|stories|coverage|press|headlines|reports?|mentions)\s+(about|on|of|covering|regarding|mentioning)\b|"
    r"\b(find|search|get|list|collect|gather)\s+(all\s+)?(the\s+)?(news|articles?|stories|coverage)\b|"
    r"\b(media|press|news)\s+coverage\b",
    re.IGNORECASE,
)


def query_tips(query: str | None, kind: str) -> list[str]:
    """Free checks on a research query before a paid run; each tip says how to fix it.

    Args:
        query (str | None): The query.
        kind (str): events or companies.

    Returns:
        list[str]: Tips (empty when the query looks fine).
    """
    q = (query or "").strip()
    tips: list[str] = []
    if kind == "events":
        if not _WINDOW_RE.search(q):
            tips.append('No time window: add one, e.g. "since October 1, 2026" or "in the last 30 days"; otherwise the agent picks its own.')
        if _COVERAGE_RE.search(q):
            tips.append(
                'Describe the events, not the coverage: "layoffs at US tech companies in October 2026" works better than '
                '"news articles about tech layoffs".'
            )
        if len(q.split()) < 4:
            tips.append("Very short: say what happened, to whom, where and when (2–4 specifics).")
    elif q and _COVERAGE_RE.search(q):
        tips.append('The filter should name kinds of news, e.g. "funding, acquisitions and leadership changes"; leave it blank for every story.')
    return tips


def events_max(mode: str, rows: int | None = 50) -> int:
    """Most an events run can cost at list price.

    Args:
        mode (str): fast, standard or max.
        rows (int | None): max_rows.

    Returns:
        int: Credits.
    """
    return PRICES["run"][mode] + PRICES["extra50"][mode] * extra_blocks(rows or 50)


def extra_blocks(rows: int) -> int:
    """50-row blocks charged beyond the first 50 rows, the last partial block counting in full.

    Args:
        rows (int): Rows delivered.

    Returns:
        int: Blocks.
    """
    return max(0, math.ceil((rows - 50) / 50))


def continuation_max(mode: str, rows_before: int, added: int) -> int:
    """Most a continuation can cost at list price: only the blocks its new rows start beyond the run's paid ones.

    Args:
        mode (str): The run's mode.
        rows_before (int): The run's rows now.
        added (int): Rows the continuation may add.

    Returns:
        int: Credits (50 rows then 50 more cost what 100 rows at once cost).
    """
    return PRICES["extra50"][mode] * (extra_blocks(rows_before + added) - extra_blocks(rows_before))


def estimate(kind: str, mode: str, rows: int | None, companies: int, keep_updated: bool | Schedule | None) -> list[str]:
    """List-price estimate for a run and the monitor it may turn into.

    Args:
        kind (str): events or companies.
        mode (str): Events mode.
        rows (int | None): max_rows.
        companies (int): Number of companies.
        keep_updated (bool | Schedule | None): The keep_updated argument.

    Returns:
        list[str]: Lines.
    """
    out: list[str] = []
    if kind == "events":
        rows = rows or 50
        if rows > 50:
            out.append(
                f"Cost at list price: {credits(PRICES['run'][mode])} including the first 50 rows, "
                f"{credits(PRICES['extra50'][mode])} per further 50 delivered, so at most {credits(events_max(mode, rows))}. "
                "Failed runs are free; a run that finds nothing is still charged."
            )
        else:
            out.append(
                f"Cost at list price: {credits(PRICES['run'][mode])}. Failed runs are free; a run that finds nothing is still charged."
            )
        if keep_updated:
            every = keep_updated.every if isinstance(keep_updated, Schedule) else ("day" if mode == "fast" else "week")
            per_run = PRICES["run"][mode] if every == "week" else round(PRICES["run"][mode] / 2)
            label = "weekly" if every == "week" else "hourly" if every == "hours" else "daily"
            out.append(f"Keep updated: a {label} monitor, {credits(per_run)} per run, even a run with nothing new.")
    else:
        out.append(
            f"Cost at list price: {credits(PRICES['per_company'])} per company, {credits(PRICES['per_company'] * companies)} "
            f"for {plural(companies, 'company', 'companies')}. Failed runs are free."
        )
        if keep_updated:
            out.append(
                f"Keep updated: a company monitor at {credits(PRICES['company_monitor_per_month'])} per company per month, "
                f"{credits(PRICES['company_monitor_per_month'] * companies)} a month for all of them."
            )
    return out


def _round_rows(v: object) -> object:
    """A run asks for 50 or 100 rows: round other numbers up to the next allowed size (at most ``PLAN_MAX_ROWS``).

    Args:
        v (object): Raw input.

    Returns:
        object: The allowed size, or the input when it is not a number.
    """
    if isinstance(v, str) and v.strip().isdigit():
        v = int(v.strip())
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return next((x for x in (50, 100) if x >= v), PLAN_MAX_ROWS)
    return v


def company_time(n: int) -> str:
    """Time for a companies run of ``n`` companies, at the account's company queue pace.

    Args:
        n (int): Number of companies.

    Returns:
        str: The time line (without the trailing period).
    """
    if n <= 0:
        return ETA["companies"]
    low, high = (n * m for m in COMPANY_MINUTES)
    span = f"{low}–{high} minutes" if high < 120 else f"{round(low / 60, 1):g}–{round(high / 60, 1):g} hours"
    return (
        f"{ETA['companies']}; about {span} for {plural(n, 'company', 'companies')}. Starting several company runs at "
        "once does not make them faster: they share the account's queue"
    )


MaxRows = Annotated[
    Literal[50, 100] | None,
    BeforeValidator(_round_rows),
    Field(description="Events only: rows to return at most, 50 (default) or 100. Charged per 50 rows past the first 50."),
]


def register_research_tools(mcp: FastMCP, config: Config) -> None:
    """Register the research toolset.

    Args:
        mcp (FastMCP): The server.
        config (Config): Server settings.
    """

    # ------------------------------------------------------------------ start_research
    @register(
        mcp,
        config,
        name="start_research",
        title="Start a research run",
        description=(
            "Start the NewsCatcher research agent: it searches the news, checks each event against its sources and returns "
            "a verified table (one row per event, with source links). Runs take minutes and cost credits, so use it for "
            "datasets, not quick lookups (use search_news for those). "
            'Two kinds: (1) events: give a query describing what happened, e.g. "layoffs at US tech companies in October 2026" → '
            "rows like company, date, headcount, source_url; columns are chosen for the question. "
            "(2) companies: give companies (domains) or a company_list_id → every recent story about each company "
            "(funding, M&A, leadership, product, legal…), optionally filtered by query. "
            "keep_updated turns it into a monitor. dry_run=true checks the query and shows time and cost first, free. "
            "More rows for a finished events run that found every row it asked for: continue_run_id (and add_rows) "
            "adds rows to it, charged only for the extra rows, cheaper than a new run. "
            "Returns a run_id; follow it with get_research."
        ),
        toolset="research",
        api="agent",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    )
    async def start_research(
        call: Call,
        query: Annotated[
            str | None,
            Field(
                max_length=2000,
                description=(
                    'Events: the dataset you want in plain words, with the time window, e.g. "Bank M&A deals announced in the '
                    'US since October 1, 2026" or "Series A rounds by fintech startups in Europe this month". '
                    'With companies: optional filter on their news, e.g. "funding, acquisitions and leadership changes" '
                    "(blank = every story)."
                ),
            ),
        ] = None,
        companies: Annotated[
            items(CompanyItem, max_length=500) | None,  # type: ignore[operator]
            TokenList,
            Field(
                description=(
                    'Research these companies\' news instead of an events query: domains like ["stripe.com","wise.com"] '
                    "(up to 50 per run on self-serve plans)."
                ),
            ),
        ] = None,
        company_list_id: Annotated[
            str | None, Field(description="A saved company list (from save_company_list) instead of typing companies.")
        ] = None,
        save_as_list: Annotated[bool, Field(description="Also save the typed companies as a reusable list (its id comes back).")] = False,
        list_name: Annotated[str | None, Field(description="Name for the saved list.")] = None,
        mode: Annotated[
            Literal["fast", "standard", "max"],
            Field(
                description=(
                    "Events only. fast (default): one agent, 3–10 minutes, cheapest. standard: deep research, each row "
                    "checked against its sources, with a cited briefing (10–30 min). max: strongest models, highest recall and cost."
                )
            ),
        ] = "fast",
        max_rows: MaxRows = None,
        lookback_days: Annotated[int | None, Field(ge=1, le=365, description="Companies only: days of news to cover (default 30).")] = None,
        include_market_activity: Annotated[
            bool | None, Field(description="Companies only: keep stock moves and analyst ratings (default true).")
        ] = None,
        keep_updated: Annotated[
            bool | Schedule | None,
            JsonText,
            Field(
                description=(
                    "Turn the run into a monitor once it succeeds: true for the default schedule (daily 09:00 UTC; weekly "
                    "for standard/max events), or a schedule object. The monitor then delivers only what is new."
                )
            ),
        ] = None,
        webhook_ids: WebhookIds = None,
        wait_seconds: Annotated[
            int,
            Field(
                ge=0,
                le=300,
                description=(
                    "Wait up to this many seconds for the run to finish and return its results (default 0: return the "
                    "run_id at once; then call get_research)."
                ),
            ),
        ] = 0,
        dry_run: Annotated[
            bool,
            Field(
                description=(
                    "Check the request without starting it: what would run, how long it takes, the list-price cost, your "
                    "credit balance and tips on the query. Free; nothing is started or charged."
                )
            ),
        ] = False,
        continue_run_id: Annotated[
            str | None,
            Field(
                description=(
                    "Add rows to this finished events run instead of starting a new one (get_research shows when it "
                    "can: it found every row it asked for). Keeps the run's query, mode and columns; leaves out rows "
                    "it already has. Give no query or companies with it."
                )
            ),
        ] = None,
        add_rows: Annotated[
            int,
            Field(ge=1, le=PLAN_MAX_ROWS, description=(
                    f"With continue_run_id: rows to add (default 50, up to {PLAN_MAX_ROWS}; a run reaches "
                    f"{num(MAX_RUN_ROWS)} rows)."
                ),
            ),
        ] = 50,
    ) -> str:
        """Start an events or companies research run, or continue a finished events run with more rows."""
        if continue_run_id:
            if (query or "").strip() or companies or company_list_id:
                raise UserError(
                    "continue_run_id keeps the run's own query: give it without query, companies or company_list_id."
                )
            return await _continue_run(call, continue_run_id, add_rows, dry_run, wait_seconds)
        with_companies = bool(companies or company_list_id)
        if not with_companies and not (query or "").strip():
            raise UserError("Give a query (events) or companies / company_list_id (company news).")
        body: dict[str, Any] = {"query": (query or "").strip() or None}
        if with_companies:
            body["companies"] = (
                {"list_id": company_list_id}
                if company_list_id
                else drop_none({"items": to_company_in(companies or []), "save_as_list": save_as_list or None, "list_name": list_name})
            )
            body["lookback_days"] = lookback_days
            body["include_market_activity"] = include_market_activity
        else:
            body["mode"] = mode
            body["max_rows"] = max_rows
        if keep_updated:
            body["keep_updated"] = {} if keep_updated is True else {"schedule": schedule_body(keep_updated)}  # type: ignore[arg-type]
        if webhook_ids:
            # The monitor keep_updated creates gets the run's webhooks by default.
            body["webhook_ids"] = webhook_ids
        if dry_run:
            return await _dry_run(
                call, query, companies, company_list_id, mode, max_rows, lookback_days, keep_updated, with_companies, webhook_ids
            )
        data = await call.client.post("agent", "/runs", drop_none(body))
        kind = data.get("kind") or ("companies" if with_companies else "events")
        if data.get("batch_id"):
            ident = f"batch {data['batch_id']} ({plural(len(data.get('run_ids') or []), 'run')})"
        else:
            ident = f"run {data.get('run_id')}"
        head = (
            f"Started {kind} research: {ident} (status {data.get('status')})."
            + (f" Saved company list {data['list_id']}." if data.get("list_id") else "")
            + (" A monitor will be created when it succeeds." if data.get("keep_updated") else "")
            + (f" Results go to {plural(len(webhook_ids), 'webhook')} when it succeeds." if webhook_ids else "")
        )
        ref = {"batch_id": data["batch_id"]} if data.get("batch_id") else {"run_id": data.get("run_id")}
        wait = call.wait_budget(wait_seconds)
        if wait_seconds > 0 and wait > 0:
            detail = await wait_for_run(call, ref, wait)
            return f"{head}\n{render_run(detail, 0, 25)}"
        eta = company_time(len(companies or [])) if kind == "companies" else ETA.get(mode, "")
        ref_arg = f'batch_id="{data["batch_id"]}"' if data.get("batch_id") else f'run_id="{data.get("run_id")}"'
        return f"{head}\n{eta}. Next: get_research({ref_arg}, wait_seconds=120) to wait for the results."

    async def _dry_run(
        call: Call,
        query: str | None,
        companies: list[Any] | None,
        company_list_id: str | None,
        mode: str,
        max_rows: int | None,
        lookback_days: int | None,
        keep_updated: bool | Schedule | None,
        with_companies: bool,
        webhook_ids: list[str] | None = None,
    ) -> str:
        """Everything start_research would do, without doing it. The reads it makes (list size, balance) are free.

        Args:
            call (Call): The tool call.
            query (str | None): The query.
            companies (list[Any] | None): Typed companies.
            company_list_id (str | None): A saved list.
            mode (str): Events mode.
            max_rows (int | None): Events rows.
            lookback_days (int | None): Companies window.
            keep_updated (bool | Schedule | None): Monitor request.
            with_companies (bool): Whether it is a companies run.
            webhook_ids (list[str] | None): Webhooks to send the results to.

        Returns:
            str: The report.
        """
        kind = "companies" if with_companies else "events"
        n_companies = len(companies or [])
        if company_list_id:
            data = await call.client.get("agent", f"/companies/lists/{quote(company_list_id, safe='')}")
            n_companies = int((data or {}).get("count") or len((data or {}).get("companies") or []))
        balance = await credit_balance(call)
        if kind == "events":
            what = f'events research, mode {mode}, up to {max_rows or 50} rows: "{clip(query or "", 300)}"'
        else:
            what = (
                f"company news for {plural(n_companies, 'company', 'companies')}"
                + (f" (list {company_list_id})" if company_list_id else "")
                + f", last {lookback_days or 30} days"
                + (f', only "{clip(query, 200)}"' if (query or "").strip() else ", every story")
                + (
                    ("; more than 50 companies run as a batch of several runs" if company_list_id else "; runs in parts of 50 companies")
                    if n_companies > 50
                    else ""
                )
            )
        cost_max = events_max(mode, max_rows) if kind == "events" else PRICES["per_company"] * n_companies
        tips = query_tips(query, kind)
        lines = [
            "Dry run: nothing was started or charged.",
            f"Would start: {what}.",
            f"Time: {company_time(n_companies) if kind == 'companies' else ETA[mode]}.",
            *estimate(kind, mode, max_rows, n_companies, keep_updated),
            (
                f"Webhooks: the results go to {plural(len(webhook_ids), 'webhook')} when the run succeeds"
                + (", and the monitor sends each run's new results to them too" if keep_updated else "")
                + " (the ids are checked when the run starts)."
            )
            if webhook_ids
            else "",
            (
                f"Balance: {num(balance)} credits"
                + (" (not enough for this run: top up or pick a smaller option)" if balance < cost_max else "")
                + "."
            )
            if balance is not None and math.isfinite(balance)
            else "",
            "Enterprise plans can be priced differently; get_account shows the balance after the run.",
            ("Query check:\n" + "\n".join(f"- {t}" for t in tips)) if tips else "Query check: no issues found.",
            "To run it: the same start_research call without dry_run.",
        ]
        return "\n".join(x for x in lines if x)

    async def _continue_run(call: Call, run_id: str, add_rows: int, dry_run: bool, wait_seconds: int) -> str:
        """Continue a finished events run with more rows (``POST /runs/{run_id}/continue``), or show what it would do.

        The API takes the run's new total, so the run is read first for its rows now. The POST starts a paid run and
        is never retried.

        Args:
            call (Call): The tool call.
            run_id (str): The run to continue.
            add_rows (int): Rows to add.
            dry_run (bool): Only show what it would do and cost.
            wait_seconds (int): Wait this long for the continuation to finish.

        Returns:
            str: The text.

        Raises:
            UserError: The run is a continuation, a companies run, or already has 1,000 rows.
        """
        path = f"/runs/{quote(run_id, safe='')}"
        run = await call.client.get("agent", path)
        if run.get("continue_of"):
            raise UserError(
                f"Run {run_id} is itself a continuation of run {run['continue_of']}: continue that run instead "
                f'(continue_run_id="{run["continue_of"]}").'
            )
        if run.get("kind") == "companies":
            raise UserError("Only events runs can be continued. For more company news, start a new run (e.g. a longer lookback_days).")
        rows_now = len(run.get("rows") or [])
        if rows_now >= MAX_RUN_ROWS:
            raise UserError(f"Run {run_id} already has {num(rows_now)} rows, the most a run can have. Start a new run instead.")
        added = min(add_rows, MAX_RUN_ROWS - rows_now)
        total = rows_now + added
        mode = run.get("mode") or "fast"
        cost = continuation_max(mode, rows_now, added)
        cost_text = (
            f"at most {credits(cost)} at list price, only for the 50-row blocks the new rows start; nothing if it adds no rows"
            if cost
            else "free: the new rows fit in the 50-row blocks the run already paid for"
        )
        if dry_run:
            if not run.get("continuable"):
                active = run.get("continuation") or {}
                if active.get("continuation_id"):
                    why = f"It is being continued now (continuation {active['continuation_id']}): wait for that to end first."
                elif run.get("status") != "succeeded":
                    why = f"It cannot be continued: it has not succeeded (status {run.get('status')})."
                else:
                    why = (
                        "It cannot be continued: it found fewer rows than it asked for, so its search has nothing more "
                        "to give, or its research is no longer kept (30 days after it ended). Start a new run instead "
                        "(standard and max search more widely)."
                    )
                return f"Dry run: nothing was started or charged.\nRun {run_id} has {plural(rows_now, 'row')}. {why}"
            balance = await credit_balance(call)
            lines = [
                "Dry run: nothing was started or charged.",
                f"Would continue run {run_id} ({mode}): {plural(rows_now, 'row')} now, up to {num(total)} after (+{added}). "
                "Rows it already has are left out, so it can add fewer.",
                "It can be continued now.",
                f"Time: {ETA.get(mode, 'runs take minutes')}.",
                f"Cost: {cost_text}.",
                f"Balance: {num(balance)} credits." if balance is not None and math.isfinite(balance) else "",
                "To run it: the same start_research call without dry_run.",
            ]
            return "\n".join(x for x in lines if x)
        data = await call.client.post("agent", f"{path}/continue", {"max_rows": total})
        cid = data.get("continuation_id")
        head = (
            f"Continuing run {run_id}: continuation {cid} (status {data.get('status')}), from "
            f"{plural(int(data.get('rows', rows_now)), 'row')} to up to {num(int(data.get('max_rows', total)))}. "
            f"Rows the run already has are left out, so it can add fewer. Cost: {cost_text}. When it succeeds, its rows "
            "are added to the run and the run's webhooks get the whole table again."
        )
        wait = call.wait_budget(wait_seconds)
        if wait_seconds > 0 and wait > 0:
            return f"{head}\n{render_run(await wait_for_run(call, {'run_id': cid}, wait), 0, 25)}"
        return (
            f"{head}\n{ETA.get(mode, 'Runs take minutes')}. Next: get_research(run_id=\"{cid}\", wait_seconds=120) to "
            f'follow it; once it succeeds, get_research(run_id="{run_id}") has every row.'
        )

    # ------------------------------------------------------------------ get_research
    @register(
        mcp,
        config,
        name="get_research",
        title="Get research results",
        description=(
            "Status and results of a research run from start_research: waits (up to wait_seconds) while it runs, then "
            "returns the table (columns + rows with source links), each company's coverage for company runs, and the cited "
            "briefing for Standard/Max runs. "
            "Call it with no run_id to list your recent runs (ids, status, titles). Free."
        ),
        toolset="research",
        api="agent",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    )
    async def get_research(
        call: Call,
        run_id: Annotated[str | None, Field(description="The run to read. Leave out (and batch_id too) to list your recent runs.")] = None,
        batch_id: Annotated[
            str | None, Field(description="A batch (a company list split over several runs) instead of a run.")
        ] = None,
        wait_seconds: Annotated[
            int,
            Field(
                ge=0,
                le=300,
                description=(
                    "If the run is still going, wait up to this many seconds for it to finish (default 30; use 120–300 for "
                    "long runs; 0 = status now)."
                ),
            ),
        ] = 30,
        rows_offset: Annotated[int, Field(ge=0, description="First row to show (for paging through a big table).")] = 0,
        rows_limit: Annotated[int, Field(ge=0, le=200, description="Rows to show (default 25, max 200). Page with rows_offset.")] = 25,
        exclude_rows: Annotated[
            items(Annotated[int, Field(ge=1)], max_length=500) | None,  # type: ignore[operator]
            JsonText,
            Field(
                description=(
                    "Row numbers (#) to leave out after checking (duplicates, out of scope): the table and the counts "
                    "line then cover only the kept rows."
                )
            ),
        ] = None,
        sort: Annotated[
            Literal["original", "newest", "oldest", "importance"],
            Field(
                description=(
                    "Row order: original (as the run returned them), newest or oldest first by the row's date column, or "
                    "importance (most important first, then newest). Row numbers (#) stay the run's own."
                )
            ),
        ] = "original",
        kind: Annotated[Literal["events", "companies"] | None, Field(description="When listing: only runs of this kind.")] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="When listing: how many recent runs.")] = 10,
        format: Annotated[Literal["text", "json"], Field(description="text (default) or json.")] = "text",
    ) -> str:
        """Wait for a run and show its table, or list recent runs."""
        if not run_id and not batch_id:
            data = await call.client.get("agent", "/runs", {"limit": limit, "kind": kind})
            if format == "json":
                return to_json(data)
            runs = (data or {}).get("runs") or []
            if not runs:
                return "No research runs yet. Start one with start_research."
            return f"Your last {plural(len(runs), 'run')} (newest first):\n" + "\n".join(
                f"- {r.get('run_id')} · {r.get('kind')} · {r.get('mode')} · {r.get('status')} · {when(r.get('created_at'))} · "
                f"{clip(r.get('title') or r.get('query'), 120)}"
                + (f" · monitor {r['monitor_id']}" if r.get("monitor_id") else "")
                + (f" · batch {r['batch_id']}" if r.get("batch_id") else "")
                for r in runs
            )
        ref = {"batch_id": batch_id} if batch_id else {"run_id": run_id}
        detail = sort_rows(drop_rows(await wait_for_run(call, ref, call.wait_budget(wait_seconds)), exclude_rows), sort)
        if format == "json":
            rows = [
                ({"#": r["__n"], **{k: v for k, v in r.items() if k != "__n"}} if r.get("__n") else r)
                for r in (detail.get("rows") or [])[rows_offset : rows_offset + rows_limit]
            ]
            return to_json(
                {**public_detail(detail), "rows": rows, "rows_total": len(detail.get("rows") or []), "rows_offset": rows_offset}
            )
        return render_run(detail, rows_offset, rows_limit)

    # ------------------------------------------------------------------ cancel_research
    @register(
        mcp,
        config,
        name="cancel_research",
        title="Cancel a research run",
        description=(
            "Stop a queued or running research run (or batch). A run cancelled before it delivers anything is not "
            "charged. Use when the user asks to stop, or a run was started by mistake."
        ),
        toolset="research",
        api="agent",
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True},
    )
    async def cancel_research(
        call: Call,
        run_id: Annotated[str | None, Field(description="The run to cancel.")] = None,
        batch_id: Annotated[str | None, Field(description="Or the batch to cancel.")] = None,
    ) -> str:
        """Cancel a run or batch."""
        if not run_id and not batch_id:
            raise UserError("Give run_id or batch_id.")
        path = f"/batches/{quote(batch_id, safe='')}/cancel" if batch_id else f"/runs/{quote(run_id or '', safe='')}/cancel"
        data = await call.client.post("agent", path, {}, idempotent=True)
        target = f"batch {batch_id}" if batch_id else f"run {run_id}"
        return f"Cancel requested: {target} → {(data or {}).get('status') or 'cancelling'}."

    # ------------------------------------------------------------------ resend_results
    @register(
        mcp,
        config,
        name="resend_results",
        title="Send results to webhooks again",
        description=(
            "Send results to the webhooks attached to a research run or a monitor again: a finished run's results "
            "(run_id), or a monitor run's new results (monitor_id; default its latest run that found something). "
            "Also the way to deliver to a webhook attached after the run ended. Goes to every attached webhook, or "
            "only webhook_id. The owner only; at most once a minute per webhook. Delivery happens in the background "
            "and shows in the webhook history in the NewsCatcher Platform. Free."
        ),
        toolset="research",
        api="agent",
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    )
    async def resend_results(
        call: Call,
        run_id: Annotated[str | None, Field(description="A finished research run (any part of a big run sends the whole run).")] = None,
        monitor_id: Annotated[str | None, Field(description="Or a monitor.")] = None,
        monitor_run_id: Annotated[
            str | None, Field(description="With monitor_id: which of its runs to send (default: its latest run that found something).")
        ] = None,
        webhook_id: Annotated[str | None, Field(description="Only this attached webhook (default: all of them).")] = None,
    ) -> str:
        """Ask the agent to deliver a run's or a monitor run's results to its webhooks again."""
        if bool(run_id) == bool(monitor_id):
            raise UserError("Give run_id (a research run) or monitor_id (a monitor), not both.")
        if monitor_run_id and not monitor_id:
            raise UserError("monitor_run_id goes with monitor_id; for a research run give run_id alone.")
        if run_id:
            path, target = f"/runs/{quote(run_id, safe='')}/webhooks/deliver", f"run {run_id}"
            body = drop_none({"webhook_id": webhook_id})
        else:
            path, target = f"/monitors/{quote(monitor_id or '', safe='')}/webhooks/deliver", f"monitor {monitor_id}"
            body = drop_none({"webhook_id": webhook_id, "run_id": monitor_run_id})
        data = await call.client.post("agent", path, body)
        sent = (data or {}).get("webhook_ids") or []
        return (
            f"Sending the results of {target} to {plural(len(sent), 'webhook')}"
            + (f" ({', '.join(sent)})" if sent else "")
            + ". It runs in the background; the outcome shows in the webhook history in the NewsCatcher Platform."
        )


async def credit_balance(call: Call) -> float | None:
    """The account's credit balance for a cost estimate, or None when it cannot be read.

    Args:
        call (Call): The tool call.

    Returns:
        float | None: Credits.
    """
    try:
        sub = await call.client.get("news", "/subscription")
        return float(sub.get("credits_balance"))
    except Exception:  # noqa: BLE001 - the estimate still helps without the balance
        return None


async def wait_for_run(call: Call, ref: dict[str, Any], wait_seconds: float) -> dict[str, Any]:
    """Poll a run (or batch) until it ends or the wait runs out, reporting each phase as progress.

    Args:
        call (Call): The tool call.
        ref (dict[str, Any]): ``{"run_id": ...}`` or ``{"batch_id": ...}``.
        wait_seconds (float): Longest wait.

    Returns:
        dict[str, Any]: The last run detail.
    """
    if ref.get("batch_id"):
        path = f"/batches/{quote(ref['batch_id'], safe='')}"
    else:
        path = f"/runs/{quote(ref['run_id'], safe='')}"
    deadline = time.monotonic() + wait_seconds
    polls = 0
    while True:
        data = await call.client.get("agent", path)
        status = data.get("status")
        if status in TERMINAL or time.monotonic() >= deadline:
            return data
        polls += 1
        phases = data.get("phases") or []
        active = next((p for p in phases if p.get("status") == "active"), None)
        done = sum(1 for p in phases if p.get("status") == "done")
        bp = data.get("progress")
        if bp and bp.get("companies_total"):
            await call.progress(bp.get("companies_done") or 0, bp["companies_total"], f"{status}: {batch_text(bp)}")
        else:
            await call.progress(done, len(phases) or None, f"{status}" + (f": {active.get('label')}" if active else ""))
        remaining = deadline - time.monotonic()
        await asyncio.sleep(max(0.0, min(5.0 if polls < 3 else 10.0, remaining)))


def batch_text(p: dict[str, Any]) -> str:
    """Batch progress in words.

    Args:
        p (dict[str, Any]): Batch progress.

    Returns:
        str: e.g. ``"20/60 companies, 1/3 runs done"``.
    """
    return (
        f"{p.get('companies_done') or 0}/{p.get('companies_total') or '?'} companies, "
        f"{p.get('runs_done') or 0}/{p.get('runs_total') or '?'} runs done"
    )


def public_detail(d: dict[str, Any]) -> dict[str, Any]:
    """A run detail without the API's processing cost of each continuation (``cost_usd``): prices are given in
    credits only, and that figure is not what the user pays.

    Args:
        d (dict[str, Any]): Run detail.

    Returns:
        dict[str, Any]: The detail, its continuations without ``cost_usd``.
    """
    if not d.get("continuations"):
        return d
    return {**d, "continuations": [{k: v for k, v in c.items() if k != "cost_usd"} for c in d["continuations"]]}


def continuation_lines(d: dict[str, Any]) -> list[str]:
    """What a run's continuations did and whether it can get more rows (Agent API 1.19.0).

    Args:
        d (dict[str, Any]): Run detail.

    Returns:
        list[str]: Lines (empty for a run never continued and not continuable).
    """
    out: list[str] = []
    ended = d.get("continuations") or []
    if ended:
        parts = []
        for c in ended[-5:]:
            dups = sum(v for v in (c.get("duplicates") or {}).values() if isinstance(v, int))
            parts.append(
                f"{c.get('status')}, +{plural(int(c.get('rows_added') or 0), 'row')}"
                + (f" ({dups} it found were already in the run)" if dups else "")
            )
        more = f" (last 5 of {len(ended)})" if len(ended) > 5 else ""
        out.append(f"Continued {plural(len(ended), 'time')}{more}: " + " · ".join(parts) + ".")
    active = d.get("continuation") or {}
    if active.get("continuation_id"):
        cid = active["continuation_id"]
        out.append(
            f"Being continued: continuation {cid}, up to {active.get('max_rows')} rows in all. "
            f'get_research(run_id="{cid}") follows it; the new rows appear here when it succeeds.'
        )
    if d.get("continuable") and d.get("run_id"):
        out.append(
            "More rows: this run found every row it asked for, so the news may have more. "
            f'start_research(continue_run_id="{d["run_id"]}", add_rows=50) adds them, charged only for the extra rows '
            "(cheaper than a new run; dry_run=true shows the cost)."
        )
    return out


COMPANY_COLUMNS = ["company", "date", "story_type", "importance", "headline", "summary", "outlets", "url"]
_PHASE_MARK = {"done": "✓", "active": "…", "skipped": "–"}


def render_run(d: dict[str, Any], offset: int, limit: int) -> str:
    """Render a run: status, phases, next steps while running; table, counts and briefing when finished.

    Args:
        d (dict[str, Any]): Run detail.
        offset (int): First row to show.
        limit (int): Rows to show.

    Returns:
        str: The text.
    """
    ident = f"Batch {d.get('batch_id')}" if d.get("batch_id") and not d.get("run_id") else f"Run {d.get('run_id')}"
    phases = d.get("phases") or []
    secs = sum(p.get("seconds") or 0 for p in phases)
    phase_line = " · ".join(
        f"{_PHASE_MARK.get(p.get('status'), '○')} {p.get('label')}" + (f" {p['seconds']}s" if p.get("seconds") else "")
        for p in phases
    )
    status = d.get("status")
    lines = [
        f"{ident} · {d.get('kind') or 'events'}"
        + (f" · {d['mode']}" if d.get("mode") else "")
        + f" · {status}"
        + (f' · "{clip(d.get("title") or d.get("query"), 140)}"' if d.get("title") or d.get("query") else "")
        + (f" · news {d['window_from']} → {d.get('window_to')}" if d.get("window_from") else "")
    ]
    if d.get("continue_of"):
        parent = d["continue_of"]
        lines.append(
            f'A continuation of run {parent}: once it succeeds, its new rows are in get_research(run_id="{parent}"), '
            "which has every row (the rows here are what it found, before repeats of the run's rows were left out)."
            if status == "succeeded"
            else f"A continuation: it adds rows to run {parent}."
        )
    if phase_line:
        lines.append(f"Phases: {phase_line}" + (f" ({round(secs / 60)} min)" if secs and status in TERMINAL else ""))
    if d.get("progress"):
        lines.append(f"Batch progress: {batch_text(d['progress'])}")
    if d.get("error"):
        lines.append(f"Error: {d['error']}")
    counts_line = company_counts_text(d)
    if counts_line:
        lines.append(counts_line)
    if status not in TERMINAL:
        if status == "queued":
            lines.append("Queued: the account runs a few research runs at a time, so this one starts when an earlier run finishes.")
        if d.get("kind") == "companies":
            eta = ETA["companies"]
            if (d.get("company_counts") or {}).get("pending"):
                lines.append(
                    "Pending companies are queued for a free place (the account's other companies are being searched), not stuck."
                )
        else:
            eta = ETA.get(d.get("mode") or "", "runs take minutes")
        lines.append(
            f"Still {status}. Call get_research again with wait_seconds=120–300 ({eta}); the table is not ready yet, so "
            "don't build it from other searches meanwhile. The run keeps going if you stop waiting and its results stay "
            "available by run_id: if you have to stop before it ends, tell the user it is still running and to say "
            '"refresh" for the results.'
            + (
                " A big company list taking an hour or more is normal: wait or refresh later rather than cancel."
                if d.get("kind") == "companies"
                else ""
            )
        )
        return "\n".join(lines)
    if status == "cancelled":
        lines.append("The run was cancelled (not charged if it had delivered nothing yet).")
        return "\n".join(lines)
    if status == "failed":
        lines.append(
            "The run failed and was not charged. "
            + (
                "The news search did not work for it: try the same start_research call again in a few minutes."
                if "search_failed" in str(d.get("error") or "") or "news search did not work" in str(d.get("error") or "")
                else "Try the same start_research call again; if it fails again, change the request."
            )
        )
    rows: list[dict[str, Any]] = d.get("rows") or []
    companies = d.get("companies")
    if d.get("kind") == "companies" and isinstance(companies, list) and companies:
        cov = [
            f"{c.get('company') or c.get('domain')} ({c.get('domain')}): {c.get('news_status')}"
            + (f", {plural(int(c['stories']), 'story', 'stories')}" if c.get("stories") is not None else "")
            for c in companies
        ]
        lines.append(f"Coverage: {' · '.join(cov[:30])}" + (f" · … {len(cov) - 30} more" if len(cov) > 30 else ""))
        missing = [c for c in companies if c.get("news_status") in MISSING_NEWS]
        if missing:
            seen = sorted({c["news_status"] for c in missing}, key=list(MISSING_NEWS).index)
            lines.append(
                f"{plural(len(missing), 'company', 'companies')} got no news because the run did not finish them "
                f"({'; '.join(f'{s}: {MISSING_NEWS[s]}' for s in seen)}). Their news is missing, not empty: offer to run "
                f"them again with start_research(companies=[{', '.join(repr(c.get('domain')) for c in missing[:10])}"
                + (", …" if len(missing) > 10 else "")
                + "])."
            )
    if d.get("kind") == "companies" and (d.get("companies_failed") or 0) > 0 and not missing_in_list(d):
        lines.append(
            f"{plural(int(d['companies_failed']), 'company', 'companies')} failed (not charged): their news is missing, not "
            "empty. Offer to run them again with start_research(companies=[…])."
        )
    if d.get("report"):
        lines.append(f"Briefing:\n{clip(d['report'], 4000)}")
    if not rows:
        if status == "succeeded" and d.get("kind") == "companies":
            lines.append("No rows: no stories for these companies in the window" + (" (apart from the failed ones above)." if failed_any(d) else "."))
        elif status == "succeeded":
            lines.append("No rows: nothing qualified. Rephrase the query, widen the time window, or try mode=standard.")
    else:
        all_cols: list[str] = d.get("columns") or [k for k in rows[0] if k != "__n"]
        if d.get("kind") == "companies":
            columns = [c for c in COMPANY_COLUMNS if c in (d.get("columns") or COMPANY_COLUMNS)]
        else:
            columns = all_cols
        page = rows[offset : offset + limit]
        excluded = d.get("excluded") or []
        kept = f" kept (left out #{', #'.join(str(n) for n in excluded)})" if excluded else ""
        lines.append(f"{plural(len(rows), 'row')}{kept} · columns: {', '.join(all_cols)}")
        summary = summarize_rows(all_cols, rows)
        if summary:
            lines.append(summary)
        # "#" is the run's own row number (kept when sorting).
        if page:
            lines.append(
                table(
                    ["#", *[c for c in columns if c != "__n"]],
                    [{"#": r.get("__n") or offset + i + 1, **r} for i, r in enumerate(page)],
                    140 if d.get("kind") == "companies" else 180,
                )
            )
        shown = f"Rows {offset + 1}–{offset + len(page)} of {len(rows)}." if page else f"No rows at offset {offset}."
        more = f" More: rows_offset={offset + len(page)}." if offset + len(page) < len(rows) else ""
        lines.append(f"{shown}{more}")
    lines.extend(continuation_lines(d))
    if d.get("keep_updated"):
        k = d["keep_updated"]
        lines.append(
            f"Keep updated: {k.get('status')}"
            + (f", monitor {k['monitor_id']}" if k.get("monitor_id") else "")
            + (f" ({schedule_text(k['schedule'])})" if k.get("schedule") else "")
            + (f": {k['error']}" if k.get("error") else "")
            + (
                "; its webhooks could not be attached, so add them to the monitor in the NewsCatcher Platform"
                if k.get("webhooks_error")
                else ""
            )
        )
    elif d.get("monitor_id"):
        lines.append(f"Monitor: {d['monitor_id']}")
    if d.get("list_id"):
        lines.append(f"Company list: {d['list_id']}")
    return "\n".join(lines)


def missing_in_list(d: dict[str, Any]) -> bool:
    """Whether the run's ``companies`` list names a company that got no news because the run did not finish it.

    Args:
        d (dict[str, Any]): Run or batch detail.

    Returns:
        bool: True when at least one listed company has a ``MISSING_NEWS`` status.
    """
    companies = d.get("companies")
    return isinstance(companies, list) and any(isinstance(c, dict) and c.get("news_status") in MISSING_NEWS for c in companies)


def failed_any(d: dict[str, Any]) -> bool:
    """Whether some company of a companies run failed, by ``companies_failed`` or, for older runs, the companies list.

    Args:
        d (dict[str, Any]): Run or batch detail.

    Returns:
        bool: True when at least one company failed or was not searched.
    """
    return (d.get("companies_failed") or 0) > 0 or missing_in_list(d)


def company_counts_text(d: dict[str, Any]) -> str:
    """One line from a companies run's (or batch's) ``company_counts``, ``companies_failed`` and ``outcome``.

    Args:
        d (dict[str, Any]): Run or batch detail.

    Returns:
        str: e.g. ``"Companies: 38 of 40 done: 31 found, 5 no news, 2 failed (not charged) · outcome: partial"``, or ""
        when the API sent no counts (an older run or agent).
    """
    counts = d.get("company_counts")
    if d.get("kind") != "companies" or not isinstance(counts, dict) or not counts:
        return ""
    n = {k: int(v or 0) for k, v in counts.items() if isinstance(v, (int, float))}
    total = sum(n.values())
    failed = int(d["companies_failed"]) if isinstance(d.get("companies_failed"), int) else sum(n.get(s, 0) for s in FAILED_NEWS)
    pending, not_searched = n.get("pending", 0), n.get("not_searched", 0)
    parts = [
        f"{n.get('found', 0)} found",
        f"{n.get('no_news', 0)} no news",
        *([f"{failed} failed (not charged)"] if failed else []),
        *([f"{not_searched} not searched"] if not_searched else []),
        *([f"{pending} pending"] if pending else []),
    ]
    known = {"found", "no_news", "pending", "not_searched", *FAILED_NEWS}
    parts += [f"{v} {k.replace('_', ' ')}" for k, v in n.items() if k not in known and v > 0]
    outcome = d.get("outcome")
    return (
        f"Companies: {total - pending - not_searched} of {total} done: {', '.join(parts)}"
        + (f" · outcome: {outcome}" if outcome else "")
        + (" (some companies failed; the run still counts as succeeded)" if outcome == "partial" else "")
    )


def drop_rows(d: dict[str, Any], exclude: list[int] | None) -> dict[str, Any]:
    """Leave out rows by their run row number (#), keeping each kept row's own number; note what was dropped.

    Args:
        d (dict[str, Any]): Run detail.
        exclude (list[int] | None): Row numbers to leave out.

    Returns:
        dict[str, Any]: The detail with the kept rows and ``excluded`` (the sorted row numbers left out).
    """
    rows = d.get("rows") if isinstance(d, dict) else None
    if not exclude or not isinstance(rows, list):
        return d
    drop = set(exclude)
    numbered = [{**r, "__n": r.get("__n") or i + 1} for i, r in enumerate(rows)]
    return {**d, "rows": [r for r in numbered if r["__n"] not in drop], "excluded": sorted(drop)}


def _importance(v: Any) -> float:
    """Importance as a number: 1–5 as given, or low/medium/high.

    Args:
        v (Any): The cell.

    Returns:
        float: The score (0 when missing).
    """
    if v is None or v == "":
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return {"high": 3.0, "medium": 2.0, "low": 1.0}.get(str(v).lower(), 0.0)


def sort_rows(d: dict[str, Any], order: str) -> dict[str, Any]:
    """Order rows by their date column (ISO dates sort as text), or by importance then date; undated rows go last.

    Args:
        d (dict[str, Any]): Run detail.
        order (str): original, newest, oldest or importance.

    Returns:
        dict[str, Any]: The detail with sorted rows (each keeps its original number in ``__n``).
    """
    rows = d.get("rows") if isinstance(d, dict) else None
    if order == "original" or not isinstance(rows, list) or len(rows) < 2:
        return d
    cols = d.get("columns") or list(rows[0].keys())
    date_col = next((c for c in cols if re.search("date", c, re.IGNORECASE)), None)
    imp_col = next((c for c in cols if c.lower() == "importance"), None)
    if (order == "importance" and not imp_col) or (order != "importance" and not date_col):
        return d
    numbered = [{**r, "__n": r.get("__n") or i + 1} for i, r in enumerate(rows)]

    def date(r: dict[str, Any]) -> str:
        """The row's date as text ("" when missing)."""
        return str(r.get(date_col) or "") if date_col else ""

    dated = [r for r in numbered if date(r)]
    undated = [r for r in numbered if not date(r)]
    if order == "importance":
        # most important first; within one importance, newest first and undated last
        dated.sort(key=date, reverse=True)
        ordered = sorted(dated + undated, key=lambda r: -_importance(r.get(imp_col)))
        return {**d, "rows": ordered}
    dated.sort(key=date, reverse=order != "oldest")
    return {**d, "rows": dated + undated}


_SKIP = re.compile(
    r"url|link|summary|headline|title|description|details|snippet|evidence|reason|^source$|note|quote|^id$|_id$|^rank$|^origin$",
    re.IGNORECASE,
)
_MULTI = re.compile(r"investor|actor|parties|participants|acquirer|buyer", re.IGNORECASE)
_SPLIT = re.compile(r"\s*[;,]\s*|\s+and\s+")
_BRACKETS = re.compile(r"\s*\([^)]*\)")
_NUMERIC = re.compile(r"^-?\d+(\.\d+)?$")


def _fmt_amount(x: float) -> str:
    """``3000000`` → ``"3M"``, ``2.5e9`` → ``"2.5B"``.

    Args:
        x (float): Amount.

    Returns:
        str: Short form.
    """
    if x >= 1e9:
        return f"{float(f'{x / 1e9:.2f}'):g}B"
    if x >= 1e6:
        return f"{float(f'{x / 1e6:.1f}'):g}M"
    return num(x)


def summarize_rows(columns: list[str], rows: list[dict[str, Any]]) -> str:
    """Counts over every row, so a summary needs no paging: date range, top values of short categorical columns,
    investors in any role, and disclosed amounts per currency.

    Args:
        columns (list[str]): Column names.
        rows (list[dict[str, Any]]): All rows.

    Returns:
        str: One line, or "" when there is nothing worth counting.
    """
    if len(rows) < 2:
        return ""
    has_company = any(re.fullmatch("company", c, re.IGNORECASE) for c in columns)
    parts: list[str] = []
    date_col = next((c for c in columns if re.search("date", c, re.IGNORECASE)), None)
    if date_col:
        ds = sorted(v for v in (str(r.get(date_col) or "") for r in rows) if re.match(r"^\d{4}-\d{2}", v))
        if ds:
            parts.append(f"{date_col} {ds[0][:10]} → {ds[-1][:10]}")
    for c in columns:
        if c == date_col or _SKIP.search(c) or (has_company and re.search("domain", c, re.IGNORECASE)):
            continue
        multi = bool(_MULTI.search(c))
        counts: dict[str, dict[str, Any]] = {}
        filled = 0
        for r in rows:
            raw = r.get(c)
            if raw is None or raw == "" or isinstance(raw, (dict, list)):
                continue
            filled += 1
            # "Qilin (claimed)" and "Qilin" are one actor: drop bracketed notes in name columns, then split lists.
            values = [v for v in _SPLIT.split(_BRACKETS.sub("", str(raw))) if v] if multi else [_scalar(raw)]
            for v in values:
                label = v.strip()
                if not label or len(label) > 60:
                    continue
                e = counts.setdefault(label.lower(), {"label": label, "n": 0})
                e["n"] += 1
        if not filled or not counts:
            continue
        ordered = sorted(counts.values(), key=lambda e: -e["n"])
        repeats = ordered[0]["n"] >= 2
        categorical = len(counts) <= max(8, math.ceil(len(rows) * (1.5 if multi else 0.6)))
        numeric = all(_NUMERIC.match(e["label"]) for e in ordered)
        constant = len(counts) < 2 and filled == len(rows) and not multi
        if not repeats or not categorical or constant or (numeric and len(counts) > 6):
            continue
        top = ", ".join(f"{e['label']} {e['n']}" for e in ordered[:6])
        blank = len(rows) - filled
        parts.append(
            f"{c}: {top}" + (f", +{len(ordered) - 6} more" if len(ordered) > 6 else "") + (f" (blank {blank})" if blank else "")
        )
    inv_cols = [c for c in columns if re.search("investor", c, re.IGNORECASE)]
    if len(inv_cols) > 1:
        inv: dict[str, dict[str, Any]] = {}
        for r in rows:
            names: dict[str, str] = {}
            for c in inv_cols:
                for v in _SPLIT.split(_BRACKETS.sub("", str(r.get(c) or ""))):
                    t = v.strip()
                    if t and len(t) <= 60 and not re.fullmatch(r"none|n/a|undisclosed|not disclosed|unknown", t, re.IGNORECASE):
                        names.setdefault(t.lower(), t)
            for key, t in names.items():
                e = inv.setdefault(key, {"label": t, "n": 0})
                e["n"] += 1
        top_inv = sorted((e for e in inv.values() if e["n"] >= 2), key=lambda e: -e["n"])[:8]
        parts.append(
            "investors in 2+ rows (any role): " + ", ".join(f"{e['label']} {e['n']}" for e in top_inv)
            if top_inv
            else "no investor appears in 2+ rows"
        )
    amount_col = next((c for c in columns if re.search("amount|deal_value|value_usd|size", c, re.IGNORECASE)), None)
    if amount_col:
        cur_col = next((c for c in columns if re.search("currency", c, re.IGNORECASE)), None)
        sums: dict[str, dict[str, float]] = {}
        undisclosed = 0
        for r in rows:
            raw = r.get(amount_col)
            value = _amount(raw)
            if value is None:
                undisclosed += 1
                continue
            cur = (str(r.get(cur_col) or "").strip() or "?") if cur_col else ""
            e = sums.setdefault(cur, {"sum": 0.0, "n": 0})
            e["sum"] += value
            e["n"] += 1
        if sums:
            parts.append(
                f"{amount_col} disclosed: "
                + "; ".join(f"{(c + ' ') if c else ''}{_fmt_amount(e['sum'])} over {plural(int(e['n']), 'row')}" for c, e in sums.items())
                + (f"; {undisclosed} undisclosed or not numeric" if undisclosed else "")
            )
    return f"Counts over all {len(rows)} rows shown in this result (use these for totals; no need to page): {' · '.join(parts)}" if parts else ""


def _scalar(v: Any) -> str:
    """A cell value as text (whole floats without .0).

    Args:
        v (Any): Value.

    Returns:
        str: Text.
    """
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _amount(raw: Any) -> float | None:
    """A positive number from an amount cell (``"2,000,000"`` works), else None.

    Args:
        raw (Any): Cell value.

    Returns:
        float | None: The amount.
    """
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
    else:
        try:
            value = float(re.sub(r"[,\s]", "", str(raw)))
        except ValueError:
            return None
    return value if math.isfinite(value) and value > 0 else None
