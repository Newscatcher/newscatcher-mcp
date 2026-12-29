# Changelog

## [Unreleased]

## [0.7.4] - 2026-12-29

No newer API version needed.

### Fixed

- `list_articles` and `count_articles`: a `*` with no letter or digit before it, such as `*` alone, `(*)` or `*bank`,
  is caught before the call. The API refuses it, and its message reads like a syntax mistake; ours says that no query
  matches every article, that filters only narrow a query, and what to send instead.
- `create_news_monitor` and `update_news_monitor` hold the query of an articles monitor to the same rules as
  `list_articles`: bare wildcards, AND beside OR, unpaired parentheses and field syntax are caught before anything is
  saved.

### Changed

- The `query` description of `list_articles`, the query syntax guide and the `news-query-writing`, `newscatcher`,
  `migrate-from-newsapi-org` and `news-api-integration` skills say that at least one keyword is required and that `*`
  only ends a word.

## [0.7.3] - 2026-12-24

No newer API version needed.

### Fixed

- `list_articles` and `count_articles`: a query with an unquoted phrase beside OR, such as `AI OR artificial
  intelligence`, passed the local check and was then refused by the API, which reads a space between words, phrases or
  groups as AND. A lowercase `and` or `or` is a plain word, so `cats or dogs OR birds` is refused as well. Both are
  now caught before the call, with a message that says so and shows the fix. Unpaired parentheses are caught as well.

### Changed

- The query syntax guide says that operators are uppercase only.
- The `query` description of `list_articles`, the query syntax guide and the `news-query-writing` and `newscatcher`
  skills say that a space means AND, that phrases need quotes and that AND and OR need parentheses. Four more skills
  (`pr-coverage-report`, `brand-crisis-monitor`, `local-news`, `event-timeline`) say how to fill in their query words.

## [0.7.2] - 2026-12-19

No newer API version needed.

### Fixed

- `search_news` writes the `window` the way the API reads it: `2w` and `2 weeks` become `14d`, `past week` `7d`,
  `the past 24 hours` `24h`, `15 mins` `15m`. Before, only windows over 30 days were rewritten; other forms went
  through unchanged, and the API refused those it does not read. A window the server does not recognise is still sent as given, so
  the API's message explains it.
- Clients that listed the tools before 0.6.10 removed `llm_model` still send it, and strict validation refused every
  such call. The argument is now dropped before validation; it stays out of every tool's schema, and any other
  unknown argument is still refused.

### Added

- Analytics events carry the call's intent, built on the server from the call itself: the tool and the choices it
  was called with (enum values, numbers, booleans, list lengths), e.g. `search_news: query, effort=high, limit=20,
  sources (2)`. Free text such as queries, names or dates is named but never copied. No parameter is added to any
  tool and nothing asks the model for it.

## [0.7.1] - 2026-12-18

### Fixed

- `get_news_monitor_results` showed 25 results unless `limit` was given, and when the cut fell inside the latest check
  nothing said so: a check keeps up to 100, so an agent that left `limit` out read a quarter of the check as all of it.
  It now shows the latest check in full by default (then older checks up to 25 results in all), and every cut says
  what was left out and which `limit` shows it: "Showing 25 of 100: limit=100 shows them all."
- `get_monitor_updates` showed the first 25 rows or stories of a run's delivery unless `limit` was given (in json,
  without saying so). It now shows the whole delivery by default, 200 a page; `offset` pages through a delivery as it
  does through a feed, the text says "Showing deliveries 1-200 of 340. Next page: offset=200.", and json adds a
  `shown` object when anything is left out. With `feed=true` a page is still 25 unless `limit` is given.
- An articles monitor can send up to `max_articles` a check, but only the newest 100 results are kept to read. A check
  that sent more showed as "100 results" in `get_news_monitor_results`; the check now says "100 of the 200 results it
  sent (only the newest 100 results are kept)", from the checks' own counts. `create_news_monitor` and
  `update_news_monitor` warn when `max_articles` is above 100 and the monitor has no webhook: every article sent is
  billed, but only the newest 100 can be read.
- A check's note in `get_news_monitor` names `max_articles` instead of the API's field, and is clipped at 200
  characters instead of 120.
- Refusing one articles-only filter on a search monitor read "min_words only apply … leave them out"; it now reads
  "only applies … leave it out".

## [0.7.0] - 2026-12-17

Uses the News API's 1.5.1 monitors (no newer version needed).

### Added

- `create_news_monitor` and `update_news_monitor`: `max_articles`, the most articles an articles monitor sends a check
  (default 100, up to 50,000; the plan can allow less). Before, a monitor made here could not go past the default 100.
  The cost line and the monitor line show the cap and the most a check can cost (5 credits per started 100).
- `create_news_monitor` and `update_news_monitor`: `window_hours`, how far back a search monitor's check looks at most.
- `create_news_monitor`: the `list_articles` filters for articles monitors (`search_in`, `exclude_duplicates`,
  `top_sources`, `max_source_rank`, `min_words`) and `include_non_news` for search monitors, so a query tuned with
  `list_articles` or `search_news` can be saved as it is. A filter of the other kind of monitor is refused before any
  request.
- `get_news_monitor`: `ownership` (`all`, `own`, `shared`) when listing.

### Fixed

- A search monitor that checks less often than every 2 days missed what came out between checks: a check looks back
  to the one before it, but never past the monitor's window, which is 2 days unless set (the API widens it for a cron
  schedule, not for an interval). `create_news_monitor` now sends a window that covers the gap, and
  `update_news_monitor` widens it when `every_minutes` grows past it. When the plan cannot look back that far, the
  answer says so and nothing is created or changed.
- News monitor errors name the tool's parameters (`max_articles`, `window_hours`, `every_minutes`), not the API's fields.

### Skills

- `newscatcher` maps alerts on words or a topic to `create_news_monitor` and lists its cost.
  `news-alerts-integration`, `weekly-digest`, `brand-crisis-monitor`, `sanctions-watch` and `local-news` offer a news
  monitor where they only had Agent monitors or reruns; company and dataset watches stay on `create_monitor`.

## [0.6.11] - 2026-12-17

### Changed

- The plugin's shared `mcp.json` (read by Cursor, Codex and clients that use the Agent Plugins format, such as
  Rakazo) no longer sends an `x-api-key: ${NEWSCATCHER_API_KEY}` header. Clients that do not expand that placeholder
  skipped the server and installed the plugin with its skills but no tools. The server is now added without
  headers and clients sign in with a NewsCatcher account over OAuth; an API key still works when the user adds the
  `x-api-key` header in their client. The Cursor manifest drops the `NEWSCATCHER_API_KEY` variable it no longer
  needs, and the plugin README describes sign-in for Cursor and Codex and adds Rakazo. Claude Code is unchanged: its
  manifest keeps its own server entry with the key it stores in the keychain.

## [0.6.10] - 2026-12-15

### Fixed

- When every research run the plan allows at once is still going, the Agent API refuses a new one with a 429. The MCP
  treated that as a rate limit: it retried the start up to five more times inside the call and then told the agent
  to wait 2 seconds and retry, so agents kept starting runs that could not start. That refusal is no longer retried,
  and the error now says the run was not started or charged and to wait for a running one to finish (`get_research`
  with no `run_id` lists them) before starting it again.
- Tools no longer carry an extra `llm_model` parameter. The analytics library added it to every tool's input schema,
  with a description asking the model to report its identifier from its system prompt. Analytics now adds nothing
  to the tool contract; a test lists the tools as a client sees them to keep it that way.

## [0.6.9] - 2026-12-15

### Changed

- The `?client=` tag of the MCP URL (the plugins set one, e.g. `claude-code-plugin`) is now recorded as
  `integration` on tool-call log lines and on PostHog analytics events, so failures can be grouped by the plugin or
  integration they came through. Before, it only went into the upstream User-Agent. Calls without a tag log nothing
  extra.

## [0.6.8] - 2026-12-11

### Fixed

- Signed-in connections (OAuth): a tool call could fail at random with "Your NewsCatcher API key could not be looked
  up right now", and succeed a second later. Each server instance looks the key up on its own and the platform allows
  about one key reveal a second per user, so parallel sessions were refused. The lookup now retries a refused (429),
  failed (5xx) or unreachable call up to 5 times with jittered backoff (following a short `Retry-After`), and keeps
  the key until the access token expires (at most an hour) instead of 5 minutes, so it runs far less often.

## [0.6.7] - 2026-12-11

Follows the News API's final 1.5.1 monitors.

### Changed

- `create_news_monitor`: `backfill` defaults to `false`, as in the API. The first check is billed either way: `false`
  keeps what matches now (an articles monitor: one page), `true` the last 2 days. An articles monitor sends at most 100
  articles a check by default (at most 5 credits), not 10,000.
- Checks no longer show `found` (the API dropped it): a check shows `new` and `kept or sent`. Only a check with no
  status yet shows as `running`.
- A refused delivery: what a check found is kept in `get_news_monitor_results` whatever the webhook does, and a
  refused batch is sent again a few times before the next check, free; the monitor pauses after 10 failed checks in a
  row. `get_news_monitor` says so under the check's own reason.
- A monitor shared with the user shows as `shared with you (view|edit …)` instead of "no webhook".
- `get_news_monitor` and the create answer link the monitor's page on the NewsCatcher Platform. The plan line adds the
  most articles an articles monitor may send a check; `get_account` shows the plan's news monitor limits and prices.

### Fixed

- A News API 403 about a monitor (the active-monitor limit, a share's permission, creator-only actions) no longer gets
  the "plan does not include this" hint.
- Agent API `403 no_agent_access` says the account does not have the Agent product (and that the news tools still
  work), instead of suggesting a smaller option.

## [0.6.6] - 2026-12-10

### Fixed

- `update_news_monitor(action=run_now)` within a minute of the monitor's last check: the API's 429 is no longer
  retried (retrying inside one call cannot outwait it, and took about 30 s), and the answer names the API's wait and
  says no check was started or charged.
- An empty `monitor_id` on `update_news_monitor`, `get_news_monitor_results` and the two monitor tools that require
  one is refused before any request, instead of reaching the API.

## [0.6.5] - 2026-12-10

### Fixed

- `get_news_monitor`: when a webhook did not accept the latest check's results, it says they are kept and sent again
  with the next check (no new search, no charge) and that the reason is in the webhook's history on the NewsCatcher
  Platform. `get_news_monitor_results` says such results show once the webhook accepts them.
- An unknown or inactive webhook id on a news monitor now points to the NewsCatcher Platform's Webhooks page, not to
  earlier tool results or the plan.
- `update_news_monitor(action=resume)` on a monitor that is already active says nothing changed, without calling
  resume or describing a check.
- A check still running shows as `running` without counts, not "found None".
- "Check now" and resume give the cost of one check, without the daily estimate; the articles price reads without
  nested brackets.
- An empty news monitor list also shows the plan's limits.

## [0.6.4] - 2026-12-10

### Changed

- Webhooks: the server instructions, both `webhook_ids` descriptions and the README say that webhooks are made only on
  the NewsCatcher Platform's Webhooks page and that no tool creates or lists them, so the agent asks the user for the
  ids. The instructions and README now name `create_news_monitor` with the other tools that take webhooks.

## [0.6.3] - 2026-12-10

### Added

- `backfill` on `create_news_monitor` and on `update_news_monitor(action=resume)`: `false` makes the check that runs at
  once only mark what exists as seen (nothing sent, kept or charged), so only later news is kept. The create text says
  a first article check can take up to 10,000 articles if the plan allows (about 500 credits).

### Removed

- `uv.lock`, added by mistake.

## [0.6.2] - 2026-12-10

### Added

- News monitor cron schedules: `create_news_monitor` and `update_news_monitor` take `cron` (five fields) with `timezone` instead of `every_minutes`, one at a time (both is refused); `timezone` alone moves a cron monitor's zone. A cron monitor reads as its plain words and zone in lists.

### Changed

- Resuming an active news monitor changes nothing and runs no check; the tool text says so.

## [0.6.1] - 2026-12-10

### Added

- News monitor plan limits (2026-12-10): `get_news_monitor` ends its list with the plan's active monitors of the most allowed and the shortest check interval; `create_news_monitor` and `every_minutes` say the limits (Free 10 active and 60 minutes, others 100 and 10). A refusal is passed on with the API's reason.

## [0.6.0] - 2026-12-09

Needs News API 1.5.1 (the `/monitors` endpoints, with cron schedules and plan limits).

### Added
- News monitors: `create_news_monitor`, `get_news_monitor`, `get_news_monitor_results` and `update_news_monitor`. A news
  monitor saves a `search_news` or `list_articles` query, runs it on a schedule (10 minutes to 15 days) and keeps only
  the new results (the last 100), which `get_news_monitor_results` reads. Webhooks are optional. `update_news_monitor`
  pauses, resumes, checks now, edits (name, words, schedule, effort, webhooks) or deletes. Creating, checking now,
  pausing and resuming are never retried after a failure, because a retry could be billed twice.
- Costs as the API bills them: a search monitor pays for every check, also one that finds nothing new (but not the silent
  check after its words change, which the API now makes free); an article monitor pays 5 credits per started block of up to 100 new articles, and a
  check with nothing new is free.
- `get_news_monitor(search=…)` reads every page of monitors before filtering by name or words.

## [0.5.2] - 2026-12-09

### Changed
- `search_news` follows the News API's `/search` 1.4.0:
  - `window` says to stay empty when the query names its dates in words ("this week", "yesterday", "since March"):
    the search reads them, and an explicit window overrides them. The server instructions say the same.
  - `effort=high` is described as about 20 s and returning only the stories that match, so it can return fewer than
    `limit`. A short high-effort answer says so (not an error); an empty one suggests `effort=medium`.
  - The result header shows the dates searched (`from → to (7d)`) instead of "last 7d": a window read from the query
    can end before now.

## [0.5.1] - 2026-12-08

### Fixed
- Cost wording no longer says empty runs are free. A run whose searches worked but found nothing is charged, and so is
  a monitor run with nothing new; only failed runs are free (`start_research` dry run, `create_monitor`,
  `get_account`, the research guide and the `newscatcher` skill).
- Cancelled runs are no longer promised free without condition: `cancel_research`, `get_research`, the research guide
  and the README now say a run cancelled before it delivers anything is not charged.

## [0.5.0] - 2026-12-01

Needs Agent API 1.24.0 (deploy 1.24.2 or later: 1.24.1 does not start).

### Added
- `GET /.well-known/openai-apps-challenge` serves the domain-verification token for publishing the server as an
  OpenAI app, as plain text, from `OPENAI_APPS_CHALLENGE_TOKEN`. Without the variable the path stays a 404.
- `.github/workflows/docs.yml`: after every push to `main`, asks the public docs repository
  (`Newscatcher/docs`) to update the MCP server's pages, with a `repository_dispatch`
  (`mcp-main-push`, the commits before and after the push). The docs repository opens a docs PR
  for review. Needs the repository secret `DOCS_DISPATCH_TOKEN`; without it the job skips with a
  notice.

### Changed
- `get_monitor_updates(feed=true)` pages through everything a monitor has: it takes `offset` and says which items of
  the feed's `total` it shows and the offset of the next page. A company monitor's story feed is the whole feed by
  default (from where the monitor starts); `days` is optional and only narrows it (it was always sent, default 7).
- `agent-api-integration` skill: the feed endpoints page with `limit` and `offset` through `total`, and each story
  or row has its `run_id`.
- Every tool sends `readOnlyHint`, `destructiveHint` and `openWorldHint` explicitly: the read-only tools now say
  `destructiveHint: false`, as OpenAI app publishing requires.
- `resend_results` is marked `destructiveHint: true`, since a webhook delivery cannot be undone; clients may ask for
  confirmation before calling it.

### Fixed
- `get_monitor_updates(feed=true)` on a dataset monitor showed the API's row wrapper (`row`, `run_id`,
  `created_at`) as its columns, with each row squeezed into one cell. It now shows the row's own columns plus
  `run_id`, and counts the monitor's `total` rows instead of the rows on the page.

## [0.4.0] - 2026-11-25

Needs Agent API 1.19.2.

### Added
- More rows for a finished events run. `start_research` takes `continue_run_id` and `add_rows` (default 50, up to
  100, the plan's rows per run; a run reaches 1,000 rows). It reads the run and sends `POST /runs/{id}/continue`
  with `max_rows`, the run's new total; like every paid Agent API write it is never retried after a 5xx or timeout.
  The answer gives the continuation id to follow with `get_research` and the most it can cost: only the 50-row
  blocks the new rows start beyond the run's paid ones. `dry_run` shows that cost, the balance and whether the run
  can be continued, for free. Giving `query` or companies with `continue_run_id` is refused (the run keeps its own
  query, mode and columns).
- `get_research` shows continuing: on a run that found every row it asked for (`continuable`), a hint with the
  `start_research(continue_run_id=…)` call; a continuation in progress; what earlier continuations added and how
  many of their rows were already in the run. On a continuation it points to the run it adds rows to.
- Advice for the continuation error codes `run_not_continuable`, `run_busy`, `max_rows_too_low` and
  `max_rows_too_high` (a 409 there is not "the run is still going").
- Monitor listings mark the account's free monitor (the API's `free`).
- `llms-install.md`: setup steps for AI agents (such as Cline) that install MCP servers from the repository. It
  points them at the hosted endpoint instead of a local install, with the Cline `streamableHttp` config.
- README: connection steps for Hermes Agent (`config.yaml`, sign-in or key) and OpenClaw (`openclaw mcp add` with
  Streamable HTTP and sign-in).

### Changed
- `start_research` `max_rows` takes 50 or 100 (was 50, 100, 150 or 200): 100 is the most a run may ask for, so
  150 and 200 were refused by the API (`too_many_rows`). Larger numbers are capped at 100; for more rows, continue the
  run. The same limit caps `add_rows`.
- A continuation dry run on a run that cannot be continued says why and stops: no time, cost or balance lines.
- Skills: `agent-api-integration` documents `POST /runs/{id}/continue`, the run's continuation fields and the
  monitor `free` field; `event-dataset` names continuing among the next steps.
- README: connection examples use the hosted server `https://mcp.newscatcherapi.com/mcp` instead of a
  `<deployment>` placeholder, with a note to swap in your own URL when self-hosting. The intro mentions sign-in
  alongside API keys.

### Fixed
- A slow upstream no longer leaves a tool call without an answer. Retries of reads and searches (after 429, 502,
  503, 504 or a network error) are made only while the call's time budget (`NEWSCATCHER_MAX_CALL_SECONDS`) leaves room
  for them, and each attempt's timeout is capped at the time left (at least 5 s). Before, three slow 5xx answers
  could take the call past the platform's function limit, which ended it with no answer at all; now the error comes
  back, with its Correlation-ID.
- `get_research(format="json")` leaves out `cost_usd` from a run's continuations: the API's processing cost, not
  a price, and prices are given in credits only.

## [0.3.0] - 2026-11-23

Needs Agent API 1.17.0.

### Added
- Search and paging when listing monitors and company lists. `get_monitor` and `get_company_list` take `search`
  (name or topic; for lists also a company's name or domain, so "which list has Stripe?"), `limit` (up to 100 a
  page) and `cursor`, sent as the Agent API's `q`, `limit` and `cursor`. A paged listing ends with "Showing N of
  total" and the next cursor. Without them the listing is unchanged.
- Webhooks. `start_research` and `create_monitor` take `webhook_ids` (up to 20, from the NewsCatcher Platform's
  Webhooks page) and send them as the Agent API's `webhook_ids`; the monitor `keep_updated` creates gets the run's
  webhooks. `dry_run` and the start message say where the results go. A run whose monitor could not get its
  webhooks says so (`keep_updated.webhooks_error`).
- `resend_results` tool: sends a finished run's, or a monitor run's, results to its webhooks again
  (`POST /runs/{id}/webhooks/deliver`, `POST /monitors/{id}/webhooks/deliver`), to all of them or one `webhook_id`.
- Error advice for the webhook codes (`webhook_not_found`, `webhook_not_allowed`, `too_many_webhooks`,
  `webhook_not_attached`, `no_webhooks`, `nothing_to_send`, `run_in_progress`, `resend_too_soon`, `not_allowed`),
  where the status alone would be explained wrongly (a 403 read as a plan limit, a 409 read as "still running").
- Instructions: one line on webhooks.

### Fixed
- A 429 `resend_too_soon` is not retried: the resend is allowed once a minute per webhook, so a retry cannot succeed.

### Changed
- `get_research` on a company run (or batch) starts with a summary from the API's `company_counts`,
  `companies_failed` and `outcome`, e.g. "38 of 40 done: 31 found, 5 no news, 2 failed (not charged) · outcome:
  partial", and notes that a partial run still counts as succeeded. `companies_failed` alone is enough to explain
  missing news and offer a rerun. Runs without these fields render as before.
- Company run timing follows the account's company queue (about 3 companies at a time across all of an account's
  company runs and monitors): new time text, and `start_research(dry_run=true)` estimates the time from the number
  of companies and says that starting several company runs at once is not faster.
- While a company run is going, pending companies are described as queued for a free place, not stuck, and a long
  wait for a big list is called normal (wait or refresh, rather than cancel).
- A failed run says it was not charged and to try again (in a few minutes when the news search did not work),
  instead of "No rows". A company run with no rows no longer suggests rephrasing or `mode=standard`.
- Skills: `company-watchlist` timing; `agent-api-integration` documents `company_counts`, `companies_failed`,
  `outcome`, webhooks and resend; `news-alerts-integration` offers Platform webhooks before polling code.

## [0.2.1] - 2026-11-16

### Changed
- `get_research` on a company run explains companies that got no news because the run did not finish them
  (`news_status` `out_of_time`, `model_unavailable`, `internal_error`, `failed` or `not_searched`), says their news
  is missing rather than empty, and names the `start_research(companies=[…])` call that runs them again.
- `start_research(dry_run=true)` with more than 50 typed companies says the run goes in parts of 50; only a saved
  list of more than 50 still runs as a batch of several runs.

## [0.2.0] - 2026-11-12

### Security
- CI workflow runs with a read-only GitHub token (`permissions: contents: read`).

### Fixed
- A 403 for a key that belongs to another NewsCatcher product no longer adds the "plan does not include this"
  advice: the API's own message already says what to do.

### Added
- Sign-in with a NewsCatcher platform account (OAuth 2.1), off unless `NEWSCATCHER_OAUTH=1` with
  `NEWSCATCHER_PUBLIC_URL` and `NEWSCATCHER_SUPABASE_URL` set (`NEWSCATCHER_PLATFORM_API_*` optional). MCP clients get
  a Connect button: a 401 names the protected-resource document, which names this server as the authorization server;
  its metadata is the auth project's with `issuer` and `registration_endpoint` rewritten here. Documents are served at
  the path-suffixed and bare locations and under the OIDC name. `POST /oauth/register` forwards dynamic registration,
  registering clients that name no `token_endpoint_auth_method` as public (`none`). `GET /` names the MCP endpoint.
- A Bearer value shaped like a JWT is a platform access token: it is exchanged for the Default API Key of the user's
  default workspace through the platform API (which also validates it), cached in memory for five minutes per token,
  one lookup shared by concurrent requests. A rejected token gets 401 `invalid_token`; a signed-in user with no
  workspace or key gets tool errors that say what to do. API keys work exactly as before; `x-api-key` wins over a
  token.
- A token the platform API rejects is logged with the API's reason and whether the token was issued to a connected
  app or had expired (never the token).
- Clients are steered off the `openid` scope: the 401 challenge and the protected-resource document name
  `email profile offline_access`, and the served authorization-server metadata drops `openid`. An auth project that
  signs with a shared secret (HS256) cannot issue the ID token `openid` implies, so the token request failed after
  approval.
- Cursor Marketplace listing for the plugin: `.cursor-plugin/marketplace.json` at the repo root, and in the Cursor
  manifest a `NEWSCATCHER_API_KEY` variable (the placeholder `plugin/mcp.json` already uses), `logo` and
  `repository`. New `plugin/assets/logo.png` and `plugin/README.md` (setup for Cursor, Claude Code and Codex).
- MIT `LICENSE` (the plugin manifest already declared MIT); `license` in `pyproject.toml`, License section in the README.

## [0.1.0] - 2026-11-06

First public release.

### Added
- MCP server for the NewsCatcher News API and research agent: 15 tools in 4 toolsets (news, research, lists,
  monitors), 2 guide resources and 3 prompts.
  - `search_news`, `list_articles` (with `tally` by outlet, author, country or language), `count_articles`,
    `get_story`, `get_account`.
  - `start_research` (with a free `dry_run` estimate), `get_research` (with `exclude_rows` and
    `sort="importance"`), `cancel_research`.
  - `save_company_list`, `get_company_list`, `edit_company_list`.
  - `create_monitor`, `get_monitor`, `get_monitor_updates`, `update_monitor`.
- Hosted deployment on Vercel: stateless Streamable HTTP at `/mcp`, `/health`.
- Claude Code plugin in `plugin/` (53 skills, a `news-researcher` subagent) that connects to the hosted server with
  the user's key, kept in the OS keychain. Install with `/plugin marketplace add Newscatcher/newscatcher-mcp`, then
  `/plugin install newscatcher@newscatcher`. Codex and Cursor manifests share the skills.
- Per-call time budget (`NEWSCATCHER_MAX_CALL_SECONDS`): long tools answer with what they have before the platform
  time limit.
- `?tools=` selects toolsets and `?client=` tags usage, per connection.
- API hosts configured as host / port / endpoint (`NEWSCATCHER_{NEWS,AGENT}_API_{URL,PORT,ENDPOINT}`), so preview and
  production deployments can target different API environments.
- Structured JSON logging with a tracking id per tool call; upstream calls logged by path only.
- Optional PostHog analytics (`POSTHOG_ENABLED`, `POSTHOG_APP`, `POSTHOG_ENVIRONMENT`, `POSTHOG_HOST`,
  `POSTHOG_PORT`) with HMAC-pseudonymised caller ids.
- Tests (tools, rendering, HTTP and auth, analytics, skill and plugin lint), a CI workflow and a live smoke-test script.

### Security
- Every HTTP request must carry the caller's own key (`x-api-key` or `Authorization: Bearer`); the server never falls
  back to a key of its own. A POST without a key gets 401 with `WWW-Authenticate`.
- `?apiKey=` on the URL is accepted only with `NEWSCATCHER_ALLOW_KEY_IN_URL=1`.
- Agent API writes are never retried after a 5xx or timeout, so a retry cannot start a second paid run.
- Keys, queries and other user content are never logged; unexpected errors return a tracking id, not internals.
