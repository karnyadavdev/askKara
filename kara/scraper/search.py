import asyncio
import hashlib
import json
import os
import threading
import time
from collections.abc import Mapping, Sequence

import httpx

TAVILY_URL = "https://api.tavily.com/search"
SERPER_URL = "https://google.serper.dev/search"
BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"

FRESHNESS_WINDOW = ("day", "week", "month", "year")
DDGS_TIMELIMIT = {"day": "d", "week": "w", "month": "m", "year": "y"}
SERPER_TBQ = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m", "year": "qdr:y"}
BRAVE_FRESHNESS = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}


def normalize_freshness(value: str) -> str:
    value = (value or "").strip().lower()
    return value if value in FRESHNESS_WINDOW else ""


def _ddgs_search_sync(query: str, max_results: int, timelimit: str = "") -> list[dict]:
    from ddgs import DDGS

    results = DDGS().text(query, max_results=max_results, timelimit=timelimit or None)
    return [{"title": r.get("title", ""), "url": r.get("href", "")} for r in results]


async def _ddgs_search(query: str, max_results: int, timelimit: str = "") -> list[dict]:
    return await asyncio.wait_for(
        asyncio.to_thread(_ddgs_search_sync, query, max_results, timelimit), timeout=20
    )


async def _tavily_search(query: str, max_results: int, api_key: str, time_range: str = "") -> list[dict]:
    payload: dict = {"query": query, "max_results": max_results, "search_depth": "basic"}
    if time_range:
        payload["time_range"] = time_range
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(
            TAVILY_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
        )
        response.raise_for_status()
        data = response.json()
    return [{"title": r.get("title", ""), "url": r.get("url", "")} for r in data.get("results", [])]


async def _serper_search(query: str, max_results: int, api_key: str, tbq: str = "") -> list[dict]:
    body: dict = {"q": query, "num": max_results}
    if tbq:
        body["tbs"] = tbq
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(
            SERPER_URL,
            headers={"X-API-KEY": api_key},
            json=body,
        )
        response.raise_for_status()
        payload = response.json()
    return [{"title": r.get("title", ""), "url": r.get("link", "")} for r in payload.get("organic", [])]


async def _brave_search(query: str, max_results: int, api_key: str, freshness: str = "") -> list[dict]:
    params: dict = {"q": query, "count": max_results}
    if freshness:
        params["freshness"] = freshness
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.get(
            BRAVE_URL,
            headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
            params=params,
        )
        response.raise_for_status()
        payload = response.json()
    web = payload.get("web") or {}
    return [{"title": r.get("title", ""), "url": r.get("url", "")} for r in web.get("results", [])]


async def _run_search(
    provider: str, query: str, max_results: int, api_key: str, freshness: str
) -> list[dict]:
    if provider == "ddgs":
        return await _ddgs_search(query, max_results, DDGS_TIMELIMIT.get(freshness, ""))
    if provider == "tavily":
        return await _tavily_search(query, max_results, api_key, freshness)
    if provider == "serper":
        return await _serper_search(query, max_results, api_key, SERPER_TBQ.get(freshness, ""))
    return await _brave_search(query, max_results, api_key, BRAVE_FRESHNESS.get(freshness, ""))


def _provider_chain(provider: str | Sequence[str] | None) -> list[str]:
    if provider is None:
        return ["ddgs"]
    if isinstance(provider, str):
        chain = [part.strip().lower() for part in provider.split(",") if part.strip()]
    else:
        chain = [str(part).strip().lower() for part in provider if str(part).strip()]
    return chain or ["ddgs"]


def _keys_for_provider(
    provider: str, api_key: str | Mapping[str, str | Sequence[str]]
) -> list[str]:
    if provider == "ddgs":
        return [""]
    if isinstance(api_key, Mapping):
        value = api_key.get(provider)
        if isinstance(value, Sequence) and not isinstance(value, str):
            keys = [str(item).strip() for item in value if str(item).strip()]
            return keys or [""]
        return [str(value or "").strip()]
    return [str(api_key or "").strip()]


SERPER_ACCOUNT_URL = "https://google.serper.dev/account"

_state_lock = threading.Lock()
_states_cache: dict | None = None
_states_path_cache: str | None = None


def _state_path() -> str:
    return os.environ.get("KARA_SEARCH_KEY_STATE", "").strip() or "search_key_state.json"


def _key_id(provider: str, key: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    return f"{provider}:{digest}"


def _reset_key_pool() -> None:
    global _states_cache, _states_path_cache
    with _state_lock:
        _states_cache = None
        _states_path_cache = None


def _read_states() -> dict:
    global _states_cache, _states_path_cache
    path = _state_path()
    with _state_lock:
        if _states_cache is not None and _states_path_cache == path:
            return _states_cache
        states: dict = {}
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict) and isinstance(data.get("keys"), dict):
                states = data["keys"]
        except (OSError, ValueError):
            states = {}
        _states_cache = states
        _states_path_cache = path
        return states


def _write_states(states: dict) -> None:
    path = _state_path()
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "keys": states}, handle)
        os.replace(tmp_path, path)
    except OSError:
        pass


def _backoff_delay(failures: int) -> float:
    if failures <= 1:
        return 3600.0
    if failures == 2:
        return 21600.0
    return 86400.0


def _record_key_state(provider: str, key: str, status: str, *, failures: int | None = None,
                      delay: float | None = None, http_status: int | None = None) -> None:
    if provider != "serper" or not key:
        return
    key_id = _key_id(provider, key)
    now = time.time()
    states = _read_states()
    with _state_lock:
        if status == "ok":
            if key_id in states:
                del states[key_id]
                _write_states(states)
            return
        previous = states.get(key_id) if isinstance(states.get(key_id), dict) else {}
        next_failures = failures if failures is not None else int(previous.get("failures") or 0) + 1
        wait = _backoff_delay(next_failures) if delay is None else delay
        states[key_id] = {
            "status": status,
            "failures": next_failures,
            "next_check": now + wait,
            "updated_at": now,
            "last_status": http_status,
        }
        _write_states(states)


def _state_for(provider: str, key: str) -> dict | None:
    states = _read_states()
    with _state_lock:
        state = states.get(_key_id(provider, key))
    return dict(state) if isinstance(state, dict) else None


def search_key_pool_status() -> list[dict]:
    states = _read_states()
    now = time.time()
    rows = []
    with _state_lock:
        items = sorted(states.items())
    for key_id, state in items:
        if not isinstance(state, dict):
            continue
        next_check = float(state.get("next_check") or 0)
        rows.append(
            {
                "key_id": key_id,
                "status": state.get("status") or "unknown",
                "seconds_until_check": max(0, int(next_check - now)),
            }
        )
    return rows


async def _serper_balance(key: str) -> tuple[int | None, bool]:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(SERPER_ACCOUNT_URL, headers={"X-API-KEY": key})
    except Exception:
        return None, False
    if response.status_code in (401, 403):
        return None, True
    if response.status_code != 200:
        return None, False
    try:
        data = response.json()
    except Exception:
        return None, False
    balance = data.get("balance") if isinstance(data, dict) else None
    if isinstance(balance, bool) or not isinstance(balance, int):
        return None, False
    return balance, False


async def _record_serper_failure(key: str, status: int | None) -> None:
    if status in (401, 402, 403):
        balance, auth_failed = await _serper_balance(key)
        if balance is not None and balance > 0:
            _record_key_state("serper", key, "cooldown", delay=120.0, http_status=status)
            return
        if auth_failed or status == 401:
            _record_key_state("serper", key, "invalid", delay=86400.0, http_status=status)
            return
        _record_key_state("serper", key, "exhausted", http_status=status)
        return
    _record_key_state("serper", key, "cooldown", delay=120.0, http_status=status)


async def _resolve_serper_keys(keys: list[str]) -> list[str]:
    now = time.time()
    eligible: list[str] = []
    for key in keys:
        if not key:
            continue
        state = _state_for("serper", key)
        if state is None or state.get("status") == "ok":
            eligible.append(key)
            continue
        next_check = float(state.get("next_check") or 0)
        if now < next_check:
            continue
        if state.get("status") == "cooldown":
            eligible.append(key)
            continue
        balance, auth_failed = await _serper_balance(key)
        if balance is not None and balance > 0:
            _record_key_state("serper", key, "ok")
            eligible.append(key)
        elif auth_failed:
            _record_key_state("serper", key, "invalid", delay=86400.0)
        else:
            _record_key_state("serper", key, str(state.get("status") or "exhausted"))
    return eligible


async def _search_one(
    provider: str,
    query: str,
    max_results: int,
    api_key: str,
    freshness: str,
) -> dict:
    if provider not in {"tavily", "serper", "brave", "ddgs"}:
        return {"ok": False, "sources": [], "error": f"Unknown search provider: {provider}"}
    if provider in {"tavily", "serper", "brave"}:
        env_names = {"tavily": "TAVILY_API_KEY", "serper": "SERPER_API_KEY", "brave": "BRAVE_API_KEY"}
        if not api_key:
            return {
                "ok": False,
                "sources": [],
                "error": f"Search misconfigured: {env_names[provider]} is not set",
            }

    try:
        raw = await _run_search(provider, query, max_results, api_key, freshness)
        if not raw and freshness:
            raw = await _run_search(provider, query, max_results, api_key, "")
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if freshness:
            try:
                raw = await _run_search(provider, query, max_results, api_key, "")
            except Exception:
                return {"ok": False, "sources": [], "error": f"{provider}_http_{status}", "_status": status}
        else:
            return {"ok": False, "sources": [], "error": f"{provider}_http_{status}", "_status": status}
    except Exception as exc:
        return {
            "ok": False,
            "sources": [],
            "error": f"{provider}_failed: {type(exc).__name__}",
            "_status": None,
        }

    sources = [item for item in raw if str(item.get("url", "")).startswith(("http://", "https://"))]
    return {"ok": True, "sources": sources[:max_results], "error": ""}


def _clean_outcome(outcome: dict) -> dict:
    return {key: value for key, value in outcome.items() if not key.startswith("_")}


async def search_web(
    query: str,
    max_results: int = 5,
    provider: str | Sequence[str] = "ddgs",
    api_key: str | Mapping[str, str | Sequence[str]] = "",
    freshness: str = "",
) -> dict:
    query = (query or "").strip()
    freshness = normalize_freshness(freshness)
    if not query:
        return {"ok": False, "sources": [], "error": "Empty search query"}

    providers = _provider_chain(provider)
    empty_success: dict | None = None
    last_failure: dict | None = None
    for name in providers:
        configured_keys = _keys_for_provider(name, api_key)
        if name == "serper" and any(configured_keys):
            keys = await _resolve_serper_keys(configured_keys)
            if not keys:
                last_failure = {
                    "ok": False,
                    "sources": [],
                    "error": "serper_keys_unavailable",
                }
                continue
        else:
            keys = configured_keys

        provider_empty: dict | None = None
        provider_failure: dict | None = None
        for key in keys:
            outcome = await _search_one(name, query, max_results, key, freshness)
            if outcome["ok"]:
                if name == "serper" and key:
                    _record_key_state("serper", key, "ok")
                if outcome["sources"]:
                    return _clean_outcome(outcome)
                provider_empty = outcome
                break
            if name == "serper" and key:
                await _record_serper_failure(key, outcome.get("_status"))
            provider_failure = outcome

        if provider_empty is not None:
            if empty_success is None:
                empty_success = _clean_outcome(provider_empty)
            continue
        if provider_failure is not None:
            last_failure = _clean_outcome(provider_failure)

    if empty_success is not None:
        return empty_success
    return last_failure or {"ok": False, "sources": [], "error": "Unknown search provider: ddgs"}
