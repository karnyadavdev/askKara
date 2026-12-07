import ast
import json
import re
from collections.abc import Mapping, Sequence
from urllib.parse import urlparse

from kara.scraper.search import search_web
from kara.scraper.yada import YadaClient
from kara.texttrim import trim_head_tail

TOOL_TEXT_LIMIT = 10_000

TOOL_SCHEMAS: list[dict] = [
    {
        "name": "web_search",
        "description": (
            "Find source URLs on the open web through the configured search API. "
            "Use this when the user did not provide a direct URL or when current source discovery is needed."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The search query to run."},
                "max_results": {"type": "integer", "description": "Maximum number of source URLs to return."},
                "freshness": {
                    "type": "string",
                    "enum": ["day", "week", "month", "year"],
                    "description": (
                        "Optional. Restrict results to pages published within this window. "
                        "Use it for deadlines, news, prices, and 'latest' or 'current' questions."
                    ),
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "yada_scrape",
        "description": (
            "Scrape a web page with YADA. Use this directly for URLs supplied by the user. "
            "Use this for URLs supplied by the user, URLs discovered through web_search, "
            "or authoritative URLs you can infer from the question."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "The URL to scrape."},
            },
            "required": ["url"],
        },
    },
    {
        "name": "yada_scrape_many",
        "description": (
            "Scrape multiple web pages with YADA in parallel. Prefer this when the user asks "
            "for multiple sites, comparisons, lists of sources, product prices across retailers, "
            "or when web_search returns several useful URLs. It accepts a batch of 2 or "
            "more URLs; the system prompt states the current batch limit."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "The source URLs to scrape. Include 2 or more; choose a small batch while exploring or a larger one when the URLs are already known good.",
                },
            },
            "required": ["urls"],
        },
    },
    {
        "name": "calculator",
        "description": (
            "Evaluate an arithmetic expression exactly. Use this for any math on numbers "
            "taken from sources: sums, differences, percentages, unit rates. "
            "Never do arithmetic in your head when a source number is involved."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "expression": {
                    "type": "string",
                    "description": "Arithmetic only: digits, + - * / // % ** and parentheses. No words, no units.",
                },
            },
            "required": ["expression"],
        },
    },
]

EXPRESSION_CHAR_LIMIT = 200
_ALLOWED_NODES = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.Constant,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Pow,
    ast.UAdd,
    ast.USub,
    ast.Load,
    ast.Tuple,
)


def safe_calculate(expression: str) -> tuple[bool, str]:
    text = str(expression or "").strip()
    if not text:
        return False, "Empty expression"
    if len(text) > EXPRESSION_CHAR_LIMIT:
        return False, f"Expression too long (max {EXPRESSION_CHAR_LIMIT} characters)"
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError:
        return False, "Not valid arithmetic"
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float)):
            return False, "Only numbers are allowed"
        if not isinstance(node, _ALLOWED_NODES):
            return False, "Only arithmetic operators are allowed"
    try:
        result = eval(compile(tree, "<calculator>", "eval"), {"__builtins__": {}}, {})
    except ZeroDivisionError:
        return False, "Division by zero"
    except (OverflowError, ValueError):
        return False, "Math error"
    if isinstance(result, float):
        result = round(result, 10)
        if result.is_integer():
            result = int(result)
    return True, str(result)


# LLMs don't reliably obey "use at most N sources" from a prompt, so the caps
# live here and get checked at the moment a scrape would run.
class SourceBudget:
    def __init__(self, max_sources: int, total_chars: int):
        self.max_sources = max(1, max_sources)
        self.total_chars = max(1, total_chars)
        self.gathered = 0
        self.used_chars = 0

    @property
    def sources_left(self) -> int:
        return max(0, self.max_sources - self.gathered)

    @property
    def chars_left(self) -> int:
        return max(0, self.total_chars - self.used_chars)

    def add(self, chars: int) -> None:
        self.gathered += 1
        self.used_chars += max(0, chars)


class ToolRunner:
    def __init__(
        self,
        yada: YadaClient,
        max_sources: int = 8,
        search_enabled: bool = True,
        search_provider: str | Sequence[str] = "ddgs",
        search_api_key: str = "",
        search_providers: Sequence[str] | None = None,
        search_api_keys: Mapping[str, str] | None = None,
        batch_cap: int = 10,
        trim_text: bool = True,
        budget: SourceBudget | None = None,
    ):
        self._yada = yada
        self._max_sources = max_sources
        self._search_enabled = search_enabled
        if search_providers is not None:
            chain = [str(part).strip().lower() for part in search_providers if str(part).strip()]
        elif isinstance(search_provider, str):
            chain = [part.strip().lower() for part in search_provider.split(",") if part.strip()]
        else:
            chain = [str(part).strip().lower() for part in search_provider if str(part).strip()]
        self._search_providers = tuple(chain) or ("ddgs",)
        self._search_provider = self._search_providers[0]
        if search_api_keys is not None:
            normalized_keys: dict[str, str | tuple[str, ...]] = {}
            for key_name, key_value in search_api_keys.items():
                name = str(key_name).strip().lower()
                if isinstance(key_value, Sequence) and not isinstance(key_value, str):
                    normalized_keys[name] = tuple(
                        str(item).strip() for item in key_value if str(item).strip()
                    )
                else:
                    normalized_keys[name] = str(key_value or "").strip()
            self._search_api_keys = normalized_keys
        elif search_api_key:
            self._search_api_keys = {self._search_provider: search_api_key}
        else:
            self._search_api_keys = {}
        primary_key = self._search_api_keys.get(self._search_provider, search_api_key)
        if isinstance(primary_key, Sequence) and not isinstance(primary_key, str):
            self._search_api_key = primary_key[0] if primary_key else search_api_key
        else:
            self._search_api_key = str(primary_key or search_api_key)
        self._batch_cap = max(2, min(batch_cap, 40))
        self._trim_text = trim_text
        self._budget = budget or SourceBudget(max_sources, max_sources * TOOL_TEXT_LIMIT)

    @property
    def budget(self) -> SourceBudget:
        return self._budget

    def _limit(self, text: str) -> str:
        if not self._trim_text:
            return text
        return trim_head_tail(text, TOOL_TEXT_LIMIT)

    async def execute(self, name: str, args: dict) -> tuple[str, dict]:
        if name == "web_search":
            return name, await self._web_search(args)

        if name == "yada_scrape":
            return name, await self._yada_scrape(args)

        if name == "yada_scrape_many":
            return name, await self._yada_scrape_many(args)

        if name == "calculator":
            return name, self._calculator(args)

        return name, {"ok": False, "error": f"Unknown tool: {name}"}

    def _calculator(self, args: dict) -> dict:
        expression = str(args.get("expression") or "")
        ok, result = safe_calculate(expression)
        return {"ok": ok, "expression": expression.strip()[:200], "result": result, "error": "" if ok else result}

    async def _web_search(self, args: dict) -> dict:
        if not self._search_enabled:
            return {"ok": False, "error": "Search disabled", "sources": []}
        query = str(args.get("query") or "").strip()
        max_results = int(args.get("max_results") or self._max_sources or 4)
        max_results = max(1, min(max_results, 10))
        freshness = str(args.get("freshness") or "").strip().lower()
        outcome = await search_web(
            query,
            max_results=max_results,
            provider=self._search_providers,
            api_key=self._search_api_keys,
            freshness=freshness,
        )
        if not outcome["ok"]:
            return {"ok": False, "error": outcome["error"], "sources": []}
        return {
            "summary": "Source discovery only. Call yada_scrape on relevant URLs before answering.",
            "ok": True,
            "sources": outcome["sources"],
        }

    async def _yada_scrape(self, args: dict) -> dict:
        url = str(args.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return {"ok": False, "error": "Invalid URL", "url": url}
        result = await self._yada.scrape(url)
        return {
            "ok": result["ok"],
            "title": result["title"],
            "url": result["url"],
            "text": self._limit(result["text"]),
            "layer": result["layer"],
            "error": result["error"],
            "reason": result.get("reason", ""),
        }

    async def _yada_scrape_many(self, args: dict) -> dict:
        raw_urls = args.get("urls") or []
        if not isinstance(raw_urls, list):
            return {"ok": False, "error": "urls must be an array", "results": []}

        urls: list[str] = []
        seen: set[str] = set()
        for raw_url in raw_urls:
            url = str(raw_url or "").strip()
            if not url.startswith(("http://", "https://")) or url in seen:
                continue
            seen.add(url)
            urls.append(url)
            if len(urls) >= self._batch_cap:
                break

        if not urls:
            return {"ok": False, "error": "No valid URLs", "results": []}

        limit = min(self._max_sources, self._batch_cap)
        scraped = await self._yada.scrape_many(urls[:limit])
        results = [
            {
                "ok": item["ok"],
                "title": item["title"],
                "url": item["url"],
                "text": self._limit(item["text"]),
                "layer": item["layer"],
                "error": item["error"],
                "reason": item.get("reason", ""),
            }
            for item in scraped[:limit]
        ]
        any_ok = any(item["ok"] for item in results)
        return {
            "ok": any_ok,
            "requested": len(urls),
            "returned": len(results),
            "results": results,
            "error": "" if any_ok else "No usable pages were scraped",
        }


def dumps(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def urls_in_text(text: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r"https?://[^\s<>()\"']+", text):
        url = match.group(0).rstrip(".,;:!?]")
        domain = urlparse(url).netloc.lower()
        if not domain or domain in seen:
            continue
        seen.add(domain)
        urls.append(url)
    return urls
