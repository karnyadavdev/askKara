import re
from urllib.parse import urlparse

from kara.agent.summarize import summarize_texts
from kara.agent.tools import TOOL_SCHEMAS, SourceBudget, ToolRunner, TOOL_TEXT_LIMIT, dumps, urls_in_text
from kara.llm.base import LLMError, LLMProvider
from kara.prompts import build_system_prompt


MAX_ATTEMPTS = 3
MAX_EFFORT = "max"
FALLBACK_EFFORT = "high"
COMPOSING_AFTER_CHARS = 200
DOMAINS_SHOWN = 3


def _is_gateway_or_timeout(exc: LLMError) -> bool:
    return exc.status_code == 504 or (exc.status_code is None and exc.retriable)


_CITATION_RE = re.compile(r"^\s*(?:\d+[.)]|[-*•]|\[\d+\])\s*\S|^https?://\S", re.IGNORECASE)
# Some providers emit citations as 【1】 or 【1,2】 instead of [1]; rewrite them
# so each citation can link back to its source URL.
_CJK_CITE_RE = re.compile(r"【\s*(\d+(?:\s*,\s*\d+)*)(?:[†‡※*]?[^\s】]*】|[†‡※*]|(?=\s|$))")


def _is_citation_line(line: str) -> bool:
    return bool(_CITATION_RE.match(line))


def normalize_citations(text: str) -> str:
    def repl(match: re.Match) -> str:
        return "".join(f"[{part.strip()}]" for part in match.group(1).split(","))

    return _CJK_CITE_RE.sub(repl, text)


def clean_answer_text(text: str) -> str:
    text = (text or "").strip()
    text = text.replace("\u2011", "-").replace("\u202f", " ").replace("\xa0", " ")
    if not text:
        return text
    text = normalize_citations(text)

    lines = text.splitlines()
    cut_at = None
    for i, line in enumerate(lines):
        clean = line.strip().strip("*_:- ").lower()
        if clean not in {"source", "sources", "references", "reference"}:
            continue
        rest = [ln for ln in lines[i + 1:] if ln.strip()]
        if rest and all(_is_citation_line(ln) for ln in rest):
            cut_at = i
    if cut_at is not None:
        text = "\n".join(lines[:cut_at]).strip()

    return text


def needs_page_or_current_data(text: str) -> bool:
    q = text.lower()
    return bool(
        urls_in_text(text)
        or re.search(r"\b(latest|current|today|now|as of|price|followers|comments?|post|page|website|source|news)\b", q)
    )


def _host(url: str) -> str:
    host = urlparse(str(url or "")).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host.split(":")[0]


def _hosts(urls) -> list[str]:
    hosts: list[str] = []
    for url in urls:
        host = _host(url)
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def _with_hosts(label: str, hosts: list[str]) -> str:
    if not hosts:
        return label
    shown = ", ".join(hosts[:DOMAINS_SHOWN])
    extra = len(hosts) - DOMAINS_SHOWN
    if extra > 0:
        shown = f"{shown} +{extra} more"
    return f"{label}: {shown}"


def _pages_label(urls: list[str], verb: str) -> str:
    count = len(urls)
    return _with_hosts(f"{verb} {count} page{'s' if count != 1 else ''}", _hosts(urls))


def _read_sources_step(sources: list[dict]) -> str:
    count = len(sources)
    return _with_hosts(f"Read {count} source{'s' if count != 1 else ''}", _hosts(source.get("url") for source in sources))


async def run_agent(
    question: str,
    *,
    provider: LLMProvider,
    runner: ToolRunner,
    max_sources: int = 8,
    max_steps: int = 8,
    on_event=None,
    summarize: bool = False,
    history: list[dict] | None = None,
    reasoning_effort: str = "low",
    deep: bool = False,
) -> dict:
    system = build_system_prompt(max_sources=max_sources, deep=deep, batch_cap=getattr(runner, "_batch_cap", 10))
    messages: list[dict] = [{"role": "system", "content": system}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": question})
    used_sources: list[dict] = []
    scraped_urls: set[str] = set()
    tool_trace: list[dict] = []
    round_text: list[str] = []
    attempts: dict[str, int] = {}
    budget = getattr(runner, "budget", None) or SourceBudget(max_sources, max_sources * TOOL_TEXT_LIMIT)
    effort = reasoning_effort

    async def emit(payload: dict):
        if on_event:
            await on_event(payload)

    stage_state = {"key": "researching", "past": ""}

    async def set_stage(key: str, message: str, past: str = "") -> None:
        if stage_state["past"]:
            await emit({"type": "step", "text": stage_state["past"]})
        stage_state["key"] = key
        stage_state["past"] = past
        await emit({"type": "stage", "stage": key, "message": message})

    async def flush_stage() -> None:
        if stage_state["key"] != "researching" and stage_state["past"]:
            await emit({"type": "step", "text": stage_state["past"]})
            stage_state["past"] = ""

    async def on_token(text: str) -> None:
        round_text.append(text)
        if stage_state["key"] != "reviewing":
            return
        if len("".join(round_text)) < COMPOSING_AFTER_CHARS:
            return
        await set_stage("composing", "Composing answer...")

    await set_stage("researching", "Starting research...", "Started research")

    for i in range(max_steps):
        round_text.clear()
        last_turn = i >= max_steps - 1
        if i > 0:
            has_research = bool(used_sources or tool_trace)
            if has_research and not last_turn:
                await set_stage("reviewing", "Reviewing sources...", "Reviewed sources")
            else:
                await set_stage("composing", "Composing answer...")
        try:
            reply = await provider.chat_stream(messages, tools=None if last_turn else TOOL_SCHEMAS, on_text=on_token, reasoning_effort=effort)
        except LLMError as exc:
            if effort == MAX_EFFORT and _is_gateway_or_timeout(exc):
                effort = FALLBACK_EFFORT
                reply = await provider.chat_stream(messages, tools=None if last_turn else TOOL_SCHEMAS, on_text=on_token, reasoning_effort=effort)
            else:
                raise

        if not reply.tool_calls:
            await flush_stage()
            answer = clean_answer_text(reply.content or "")
            if not used_sources:
                if answer and not tool_trace and not needs_page_or_current_data(question):
                    return {"answer": answer, "sources": [], "tool_trace": tool_trace, "provider": provider.name}
                if tool_trace:
                    return {
                        "answer": answer or "I could not produce an answer from the available tool results.",
                        "sources": [],
                        "tool_trace": tool_trace,
                        "provider": provider.name,
                    }
                messages.append({"role": "assistant", "content": reply.content})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Decide whether this question needs web/page data. If it does, call web_search "
                            "or yada_scrape_many. If it is general knowledge, answer directly."
                        ),
                    }
                )
                continue
            return {
                "answer": answer or "No final answer was returned.",
                "sources": used_sources[:max_sources],
                "tool_trace": tool_trace,
                "provider": provider.name,
            }

        messages.append(
            {
                "role": "assistant",
                "content": reply.content,
                "tool_calls": [
                    {
                        "id": call.id,
                        "name": call.name,
                        "arguments": call.arguments,
                        **({"thought_signature": call.thought_signature} if call.thought_signature else {}),
                    }
                    for call in reply.tool_calls
                ],
            }
        )

        for call in reply.tool_calls:
            if call.name == "web_search":
                await set_stage("searching", "Searching for sources...")

            args = dict(call.arguments)

            if call.name == "yada_scrape":
                url = str(args.get("url") or "").strip()
                if url in scraped_urls:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "name": call.name,
                            "content": dumps({"ok": True, "already_scraped": True, "url": url, "text": "Already scraped. Use the data from the earlier tool result. Do not scrape this URL again."}),
                        }
                    )
                    tool_trace.append({"tool": call.name, "args": call.arguments, "ok": True, "skipped": True})
                    continue
                if not budget.sources_left or not budget.chars_left:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "name": call.name,
                            "content": dumps({"ok": False, "error": "Source limit reached. Answer using the sources already gathered."}),
                        }
                    )
                    tool_trace.append({"tool": call.name, "args": call.arguments, "ok": False, "skipped": True})
                    continue
                if attempts.get(url, 0) >= MAX_ATTEMPTS:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "name": call.name,
                            "content": dumps({"ok": False, "error": "This URL already failed three times. Do not retry it."}),
                        }
                    )
                    tool_trace.append({"tool": call.name, "args": call.arguments, "ok": False, "skipped": True})
                    continue

            if call.name == "yada_scrape_many":
                if not budget.sources_left or not budget.chars_left:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "name": call.name,
                            "content": dumps({"ok": False, "error": "Source limit reached. Answer using the sources already gathered.", "results": []}),
                        }
                    )
                    tool_trace.append({"tool": call.name, "args": call.arguments, "ok": False, "skipped": True})
                    continue
                raw_urls = args.get("urls") or []
                candidates = raw_urls if isinstance(raw_urls, list) else []
                filtered: list[str] = []
                for candidate in candidates:
                    candidate = str(candidate or "").strip()
                    if not candidate.startswith(("http://", "https://")):
                        continue
                    if candidate in scraped_urls or attempts.get(candidate, 0) >= MAX_ATTEMPTS:
                        continue
                    filtered.append(candidate)
                    if len(filtered) >= budget.sources_left:
                        break
                if not filtered:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "name": call.name,
                            "content": dumps({"ok": True, "already_scraped": True, "results": [], "error": "Every requested URL is already gathered or exhausted. Answer with what you have."}),
                        }
                    )
                    tool_trace.append({"tool": call.name, "args": call.arguments, "ok": True, "skipped": True})
                    continue
                args["urls"] = filtered

            loaded: list[dict] = []
            pages: list[str] = []
            if call.name == "yada_scrape":
                pages = [str(args.get("url") or "")]
                await set_stage("fetching", _pages_label(pages, "Fetching"))
            elif call.name == "yada_scrape_many":
                pages = [str(candidate) for candidate in args.get("urls") or []]
                await set_stage("fetching", _pages_label(pages, "Fetching"))

            name, response = await runner.execute(call.name, args)
            tool_trace.append({"tool": name, "args": call.arguments, "ok": response.get("ok", True)})

            if pages:
                if name == "yada_scrape":
                    fetched = pages if response.get("ok") else []
                else:
                    fetched = [str(item.get("url") or "") for item in response.get("results") or [] if item.get("ok")]
                if fetched:
                    await emit({"type": "step", "text": _pages_label(fetched, "Fetched")})
            if name == "web_search" and response.get("ok"):
                await emit({"type": "step", "text": "Searched for sources"})

            if summarize and name in {"yada_scrape", "yada_scrape_many"}:
                await set_stage("digesting", "Digesting sources...")
                if name == "yada_scrape":
                    response["text"] = (await summarize_texts(provider, question, [response.get("text") or ""]))[0]
                else:
                    results = response.get("results") or []
                    summaries = await summarize_texts(
                        provider, question, [item.get("text") or "" for item in results]
                    )
                    for item, summary in zip(results, summaries):
                        item["text"] = summary
                await emit({"type": "step", "text": "Digested sources"})

            if name == "yada_scrape":
                url = response.get("url") or ""
                if response.get("ok"):
                    if url not in scraped_urls:
                        scraped_urls.add(url)
                        budget.add(len(response.get("text") or ""))
                        source = {
                            "title": response.get("title") or response.get("url"),
                            "url": response.get("url"),
                            "text": response.get("text") or "",
                            "layer": response.get("layer") or "none",
                        }
                        used_sources.append(source)
                        loaded.append(source)
                else:
                    attempts[url] = attempts.get(url, 0) + 1
            elif name == "yada_scrape_many":
                for source in response.get("results", []):
                    url = source.get("url") or ""
                    if not source.get("ok"):
                        attempts[url] = attempts.get(url, 0) + 1
                        continue
                    if url in scraped_urls:
                        continue
                    scraped_urls.add(url)
                    budget.add(len(source.get("text") or ""))
                    collected = {
                        "title": source.get("title") or source.get("url"),
                        "url": source.get("url"),
                        "text": source.get("text") or "",
                        "layer": source.get("layer") or "none",
                    }
                    used_sources.append(collected)
                    loaded.append(collected)

            if loaded:
                await emit({"type": "step", "text": _read_sources_step(loaded)})

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "name": name,
                    "content": dumps(response),
                }
            )

    return {
        "answer": "I hit the research step limit before producing a final answer.",
        "sources": used_sources[:max_sources],
        "tool_trace": tool_trace,
        "provider": provider.name,
    }
