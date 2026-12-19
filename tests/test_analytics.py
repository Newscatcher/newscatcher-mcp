"""PostHog settings and the rule that analytics never changes the tool contract."""

import json

from src import analytics as analytics_module
from src.analytics import _identity_digest, event_properties, init_analytics, posthog_settings
from src.config import load_config
from src.server import build_server


def test_defaults():
    s = posthog_settings()
    assert s["enabled"] is True
    assert s["host_url"] == "https://us.i.posthog.com"
    assert s["app"] == "newscatcher-mcp"
    assert s["environment"] == "local"


def test_overrides_and_vercel_fallback(monkeypatch):
    monkeypatch.setenv("POSTHOG_HOST", "https://eu.i.posthog.com/")
    monkeypatch.setenv("POSTHOG_PORT", "8443")
    monkeypatch.setenv("POSTHOG_APP", "mcp")
    monkeypatch.setenv("VERCEL_TARGET_ENV", "preview")
    s = posthog_settings()
    assert s["host_url"] == "https://eu.i.posthog.com:8443"
    assert s["app"] == "mcp" and s["environment"] == "preview"
    monkeypatch.setenv("POSTHOG_ENVIRONMENT", "dev")
    assert posthog_settings()["environment"] == "dev"


def test_disabled_flag_wins_over_key(monkeypatch):
    monkeypatch.setenv("POSTHOG_PROJECT_API_KEY", "phc_test")
    monkeypatch.setenv("POSTHOG_ENABLED", "false")
    assert init_analytics(build_server(load_config()), load_config()) is None


def test_off_without_key():
    assert init_analytics(build_server(load_config()), load_config()) is None


async def test_enabled_tags_every_event_and_keeps_tool_contract(monkeypatch):
    plain = build_server(load_config())
    before = {t.name: json.dumps(t.parameters, sort_keys=True) for t in await plain.list_tools()}

    monkeypatch.setenv("POSTHOG_PROJECT_API_KEY", "phc_test")
    monkeypatch.setenv("POSTHOG_ENVIRONMENT", "production")
    instrumented = build_server(load_config())
    client = init_analytics(instrumented, load_config())
    try:
        assert client is not None
        assert client.super_properties == {"app": "newscatcher-mcp", "environment": "production"}
        after = {t.name: json.dumps(t.parameters, sort_keys=True) for t in await instrumented.list_tools()}
        assert after == before
    finally:
        client.disabled = True
        client.shutdown()


async def test_clients_see_no_parameters_added_by_analytics(monkeypatch):
    """What a client gets from tools/list is the tools' own schema: analytics adds no parameter (such as one asking
    the model for its identifier), which would read as an instruction hidden in the tool contract."""
    from fastmcp import Client

    plain = build_server(load_config())
    async with Client(plain) as c:
        before = {t.name: json.dumps(t.inputSchema, sort_keys=True) for t in await c.list_tools()}

    monkeypatch.setenv("POSTHOG_PROJECT_API_KEY", "phc_test")
    instrumented = build_server(load_config())
    client = init_analytics(instrumented, load_config())
    try:
        async with Client(instrumented) as c:
            after = {t.name: json.dumps(t.inputSchema, sort_keys=True) for t in await c.list_tools()}
        assert after == before
        assert not any("llm_model" in schema or "system prompt" in schema for schema in after.values())
    finally:
        client.disabled = True
        client.shutdown()


async def test_event_properties_carry_the_client_tag(monkeypatch):
    assert await event_properties({}) is None  # outside HTTP, no tag
    monkeypatch.setattr(analytics_module, "request_client_tag", lambda: "claude-code-plugin")
    assert await event_properties({}) == {"integration": "claude-code-plugin"}


def test_event_properties_are_wired_into_instrumentation(monkeypatch):
    import posthog.mcp

    seen = {}
    monkeypatch.setattr(posthog.mcp, "instrument", lambda mcp, client, options: seen.setdefault("options", options))
    monkeypatch.setenv("POSTHOG_PROJECT_API_KEY", "phc_test")
    client = init_analytics(build_server(load_config()), load_config())
    try:
        assert seen["options"].event_properties is event_properties
    finally:
        client.disabled = True
        client.shutdown()


def test_identity_is_a_keyed_hash_not_the_key():
    digest = _identity_digest("sk-user-key", "salt")
    assert digest.startswith("key_") and "sk-user-key" not in digest
    assert digest == _identity_digest("sk-user-key", "salt") != _identity_digest("sk-user-key", "other-salt")


async def test_intent_names_choices_but_never_copies_user_text():
    tools = {t.name: t for t in await build_server(load_config()).list_tools()}
    schema = tools["search_news"].parameters
    intent = analytics_module.describe_call(
        "search_news",
        {"query": "secret merger talks", "effort": "high", "limit": 20, "include_non_news": True,
         "sources": ["a.com", "b.com"], "window": "since the merger", "countries": None},
        schema,
    )
    assert intent == "search_news: query, effort=high, limit=20, include_non_news=true, sources (2), window"
    assert "secret" not in intent and "merger" not in intent and "a.com" not in intent
    # A value outside the schema's choices is named only, and an argument the tool does not have is left out.
    assert analytics_module.describe_call("search_news", {"effort": "my private text", "llm_model": "m"}, schema) == "search_news: effort"
    assert analytics_module.describe_call("get_account", {}, tools["get_account"].parameters) == "get_account"


def test_intent_is_wired_into_instrumentation(monkeypatch):
    import posthog.mcp

    seen = {}
    monkeypatch.setattr(posthog.mcp, "instrument", lambda mcp, client, options: seen.setdefault("options", options))
    monkeypatch.setenv("POSTHOG_PROJECT_API_KEY", "phc_test")
    client = init_analytics(build_server(load_config()), load_config())
    try:
        options = seen["options"]
        assert options.context is False and options.intent_fallback is not None
    finally:
        client.disabled = True
        client.shutdown()


async def test_intent_fallback_reads_the_tool_schema(monkeypatch):
    import posthog.mcp

    seen = {}
    monkeypatch.setattr(posthog.mcp, "instrument", lambda mcp, client, options: seen.setdefault("options", options))
    monkeypatch.setenv("POSTHOG_PROJECT_API_KEY", "phc_test")
    client = init_analytics(build_server(load_config()), load_config())
    try:
        fallback = seen["options"].intent_fallback
        request = {"params": {"name": "search_news", "arguments": {"query": "q", "effort": "low"}}}
        assert await fallback(request, None) == "search_news: query, effort=low"
        assert await fallback({"params": {}}, None) is None
    finally:
        client.disabled = True
        client.shutdown()
