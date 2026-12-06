import json

from kara.deps import get_provider
from kara.llm.base import LLMError, ToolCall

from fakes import ChatReply, FakeProvider, FakeStreamProvider


def parse_ndjson(text):
    return [json.loads(line) for line in text.splitlines() if line.strip()]


async def ask(client, question, max_sources=5):
    return await client.post("/api/ask/stream", json={"question": question, "max_sources": max_sources})


async def test_stream_direct_answer(client):
    client.app.dependency_overrides[get_provider] = lambda: FakeProvider([ChatReply(content="Paris [1].")])

    resp = await ask(client, "What is the capital of France?")

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/x-ndjson")
    events = parse_ndjson(resp.text)
    assert events[-1]["type"] == "done"
    assert events[-1]["answer"] == "Paris [1]."
    assert any(event["type"] in {"stage", "sources"} for event in events)


async def test_stream_with_tool_calls_returns_sources(client):
    client.app.dependency_overrides[get_provider] = lambda: FakeProvider(
        [
            ChatReply(
                tool_calls=[ToolCall(id="c1", name="yada_scrape", arguments={"url": "https://example.com"})]
            ),
            ChatReply(content="Composed answer [1]."),
        ]
    )

    resp = await ask(client, "Summarize https://example.com")

    events = parse_ndjson(resp.text)
    done = events[-1]
    assert done["type"] == "done"
    assert done["answer"] == "Composed answer [1]."
    assert done["sources"][0]["url"] == "https://example.com"
    assert any(event["type"] == "sources" for event in events)


async def test_empty_question_is_rejected(client):
    resp = await ask(client, "   ")
    assert resp.status_code == 422


async def test_max_sources_is_clamped_to_cap(client):
    from kara.config import get_settings

    cap = get_settings().max_sources_cap
    client.app.dependency_overrides[get_provider] = lambda: FakeProvider(
        [
            ChatReply(
                tool_calls=[ToolCall(id="c1", name="yada_scrape", arguments={"url": "https://example.com"})]
            )
        ]
        * 1
        + [ChatReply(content="Done [1].")]
    )

    resp = await ask(client, "Summarize https://example.com", max_sources=999)

    assert resp.status_code == 200
    done = parse_ndjson(resp.text)[-1]
    assert len(done["sources"]) <= cap


async def test_rate_limit_returns_429(client):
    from fakes import ChatReply

    client.app.dependency_overrides[get_provider] = lambda: FakeProvider([ChatReply(content="ok")] * 20)

    responses = [await ask(client, f"question {i}") for i in range(17)]
    statuses = [response.status_code for response in responses]

    assert statuses[:15] == [200] * 15
    assert statuses.count(429) == 2
    assert responses[-1].headers["retry-after"]


async def test_provider_rate_limit_emits_error_event(client):
    client.app.dependency_overrides[get_provider] = lambda: FakeProvider(
        [
            LLMError("groq: HTTP 429", status_code=429, retriable=True),
            LLMError("openai: HTTP 429", status_code=429, retriable=True),
        ]
    )

    resp = await ask(client, "Summarize https://example.com")

    assert resp.status_code == 200
    events = parse_ndjson(resp.text)
    assert events[-1]["type"] == "error"
    assert events[-1]["message"] == "provider_rate_limited"


async def test_provider_auth_failure_emits_error_event(client):
    client.app.dependency_overrides[get_provider] = lambda: FakeProvider(
        [LLMError("openai: authentication failed (check API key)", status_code=401)]
    )

    resp = await ask(client, "Summarize https://example.com")

    assert resp.status_code == 200
    last = parse_ndjson(resp.text)[-1]
    assert last["type"] == "error"
    assert "authentication" in last["message"]


async def test_answer_is_delivered_once_it_is_complete(client):
    client.app.dependency_overrides[get_provider] = lambda: FakeStreamProvider([ChatReply(content="Hello world.")])

    resp = await ask(client, "What is the capital of France?")

    events = parse_ndjson(resp.text)
    types = [event["type"] for event in events]
    assert "token" not in types
    assert "stream_reset" not in types
    assert events[-1]["type"] == "done"
    assert events[-1]["answer"] == "Hello world."


async def test_model_narration_is_replaced_by_a_milestone_step(client):
    client.app.dependency_overrides[get_provider] = lambda: FakeStreamProvider(
        [
            ChatReply(
                content="let me check",
                tool_calls=[ToolCall(id="c1", name="yada_scrape", arguments={"url": "https://example.com"})],
            ),
            ChatReply(content="Done [1]."),
        ]
    )

    resp = await ask(client, "Summarize https://example.com")

    events = parse_ndjson(resp.text)
    types = [event["type"] for event in events]
    assert "stream_reset" not in types
    assert "token" not in types

    steps = [event["text"] for event in events if event["type"] == "step"]
    assert steps == ["Started research", "Fetched 1 page: example.com", "Read 1 source: example.com", "Reviewed sources"]

    stages = [event.get("stage") for event in events if event["type"] == "stage"]
    assert stages[0] == "researching"
    assert "fetching" in stages
    assert "reviewing" in stages
    assert "composing" not in stages
    assert "initializing" not in stages

    assert events[-1]["type"] == "done"
    assert events[-1]["answer"] == "Done [1]."


async def test_model_answer_passes_through_untouched(client):
    client.app.dependency_overrides[get_provider] = lambda: FakeProvider(
        [
            ChatReply(
                tool_calls=[ToolCall(id="c1", name="yada_scrape", arguments={"url": "https://example.com"})]
            ),
            ChatReply(content="Paris is the capital of France [1]. The moon is made of cheese."),
        ]
    )

    resp = await ask(client, "Summarize https://example.com")

    done = parse_ndjson(resp.text)[-1]
    assert done["answer"] == "Paris is the capital of France [1]. The moon is made of cheese."


async def test_guest_history_is_saved(client):
    from fakes import ChatReply

    client.app.dependency_overrides[get_provider] = lambda: FakeProvider([ChatReply(content="Answer.")])

    await ask(client, "What is 2+2?")

    from sqlalchemy import select

    from kara.db import get_session_factory
    from kara.models import QueryRecord

    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.execute(select(QueryRecord))).scalars().all()
    assert len(rows) == 1
    assert rows[0].user_id is None


async def test_health_endpoint(client):
    resp = await client.get("/health")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["llm_chain"] == ["nim"]
    assert body["auth_required"] is False


async def test_legacy_frontend_removed(client):
    for path in ("/", "/styles.css", "/app.js"):
        resp = await client.get(path)

        assert resp.status_code == 404


async def test_slow_stream_emits_pings(client, monkeypatch):
    import asyncio

    import kara.routers.ask as ask_mod

    monkeypatch.setattr(ask_mod, "PING_INTERVAL_S", 0.3)

    class SlowProvider(FakeProvider):
        async def chat(self, messages, tools=None, reasoning_effort=None):
            await asyncio.sleep(1.0)
            return await super().chat(messages, tools=tools, reasoning_effort=reasoning_effort)

    client.app.dependency_overrides[get_provider] = lambda: SlowProvider([ChatReply(content="Late answer.")])

    resp = await ask(client, "Take your time")

    events = parse_ndjson(resp.text)
    pings = [event for event in events if event["type"] == "ping"]
    assert len(pings) >= 2
    assert all(isinstance(ping["t"], float) for ping in pings)
    assert events[-1]["type"] == "done"
    assert events[-1]["answer"] == "Late answer."


async def test_llm_error_is_logged_and_emitted(client, caplog):
    client.app.dependency_overrides[get_provider] = lambda: FakeProvider(
        [LLMError("nim: network error: boom", retriable=True)]
    )

    with caplog.at_level("WARNING", logger="kara.ask"):
        resp = await ask(client, "Fail please")

    events = parse_ndjson(resp.text)
    assert events[-1]["type"] == "error"
    assert "network error" in events[-1]["message"]
    assert any("network error" in record.message for record in caplog.records)


async def test_thinking_high_is_passed_to_provider(client):
    provider = FakeStreamProvider([ChatReply(content="ok")])
    client.app.dependency_overrides[get_provider] = lambda: provider

    resp = await client.post(
        "/api/ask/stream",
        json={"question": "hello", "max_sources": 5, "thinking": "high"},
    )

    assert resp.status_code == 200
    assert parse_ndjson(resp.text)[-1]["type"] == "done"
    assert provider.efforts == ["high"]


async def test_default_thinking_is_low(client):
    provider = FakeStreamProvider([ChatReply(content="ok")])
    client.app.dependency_overrides[get_provider] = lambda: provider

    resp = await ask(client, "hello")

    assert resp.status_code == 200
    assert provider.efforts == ["low"]


async def test_deep_ignores_thinking_choice(client):
    provider = FakeStreamProvider([ChatReply(content="ok")])
    client.app.dependency_overrides[get_provider] = lambda: provider
    reg = await client.post(
        "/api/auth/register", json={"email": "deep@example.com", "password": "password-123"}
    )
    headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

    resp = await client.post(
        "/api/ask/stream",
        json={"question": "hello", "max_sources": 5, "deep": True, "thinking": "low"},
        headers=headers,
    )

    assert resp.status_code == 200
    assert provider.efforts == ["high"]


async def test_invalid_thinking_value_is_rejected(client):
    resp = await client.post(
        "/api/ask/stream",
        json={"question": "hello", "max_sources": 5, "thinking": "max"},
    )
    assert resp.status_code == 422
