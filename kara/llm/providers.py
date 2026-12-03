import asyncio
import json
import logging
import queue
import threading
import uuid

import httpx
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    PermissionDeniedError,
)

from kara.llm.base import (
    RETRIABLE_STATUS,
    ChatReply,
    LLMError,
    LLMProvider,
    ToolCall,
    parse_tool_arguments,
)

logger = logging.getLogger("kara.llm")


def openai_messages(messages: list[dict]) -> list[dict]:
    out = []
    for message in messages:
        role = message.get("role")
        if role == "system":
            out.append({"role": "system", "content": message.get("content") or ""})
        elif role == "user":
            out.append({"role": "user", "content": message.get("content") or ""})
        elif role == "assistant":
            item: dict = {"role": "assistant", "content": message.get("content")}
            calls = message.get("tool_calls") or []
            if calls:
                item["tool_calls"] = [
                    {
                        "id": call.get("id") or f"call_{i}",
                        "type": "function",
                        "function": {
                            "name": call.get("name"),
                            "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                        },
                    }
                    for i, call in enumerate(calls)
                ]
            out.append(item)
        elif role == "tool":
            out.append(
                {
                    "role": "tool",
                    "tool_call_id": message.get("tool_call_id") or "",
                    "content": message.get("content") or "",
                }
            )
    return out


def openai_tools(tools: list[dict]) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
            },
        }
        for tool in tools
    ]


def parse_openai_reply(data: dict) -> ChatReply:
    choices = data.get("choices") or []
    if not choices:
        return ChatReply(content=None, tool_calls=[])
    message = choices[0].get("message") or {}
    calls = []
    for i, call in enumerate(message.get("tool_calls") or []):
        fn = call.get("function") or {}
        calls.append(
            ToolCall(
                id=call.get("id") or f"call_{i}",
                name=fn.get("name") or "",
                arguments=parse_tool_arguments(fn.get("arguments")),
            )
        )
    content = message.get("content")
    return ChatReply(content=content if isinstance(content, str) else None, tool_calls=calls)


def map_openai_error(name: str, exc: Exception) -> LLMError:
    if isinstance(exc, (AuthenticationError, PermissionDeniedError)):
        return LLMError(f"{name}: auth failed", status_code=exc.status_code)
    if isinstance(exc, APIStatusError):
        if exc.status_code in RETRIABLE_STATUS:
            return LLMError(f"{name}: HTTP {exc.status_code}", status_code=exc.status_code, retriable=True)
        return LLMError(f"{name}: HTTP {exc.status_code}", status_code=exc.status_code)
    if isinstance(exc, (APIConnectionError, APITimeoutError)):
        return LLMError(f"{name}: network error: {exc}", retriable=True)
    logger.warning("llm %s unexpected %s: %s", name, type(exc).__name__, exc)
    return LLMError(f"{name}: {exc}")


class OpenAICompatibleProvider(LLMProvider):
    name = "openai-compatible"

    def __init__(
        self,
        name: str,
        api_key: str,
        model: str,
        base_url: str,
        timeout: float = 90.0,
        max_retries: int = 3,
        backoff_base: float = 1.0,
    ):
        self.name = name
        self._model = model
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._client = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0)

    def _base_body(self, messages, tools=None, stream=False, reasoning_effort=None) -> dict:
        body: dict = {
            "model": self._model,
            "messages": openai_messages(messages),
            "temperature": 0.15,
        }
        if self._model.startswith("qwen/"):
            body["reasoning_effort"] = "low"
        if reasoning_effort:
            body["reasoning_effort"] = reasoning_effort
        if tools:
            body["tools"] = openai_tools(tools)
            body["tool_choice"] = "auto"
        if stream:
            body["stream"] = True
        return body

    def _retry_delay(self, error: LLMError, attempt: int) -> float:
        if error.status_code == 429:
            return 60.0
        return max(8.0, self._backoff_base ** attempt)

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        reasoning_effort: str | None = None,
    ) -> ChatReply:
        body = self._base_body(messages, tools, reasoning_effort=reasoning_effort)
        last_error: LLMError | None = None
        for attempt in range(self._max_retries):
            try:
                resp = await self._client.chat.completions.create(**body)
                return parse_openai_reply(resp.model_dump())
            except Exception as exc:
                error = map_openai_error(self.name, exc)
                if not error.retriable or attempt == self._max_retries - 1:
                    raise error from exc
                last_error = error
                await asyncio.sleep(self._retry_delay(error, attempt))
        raise last_error

    async def chat_stream(
        self, messages: list[dict], tools: list[dict] | None = None, on_text=None, reasoning_effort: str | None = None
    ) -> ChatReply:
        body = self._base_body(messages, tools, stream=True, reasoning_effort=reasoning_effort)
        last_error: LLMError | None = None
        for attempt in range(self._max_retries):
            content_parts: list[str] = []
            calls: dict[int, dict] = {}
            emitted = False

            async def forward(text: str) -> None:
                nonlocal emitted
                emitted = True
                content_parts.append(text)
                if on_text:
                    await on_text(text)

            try:
                stream = await self._client.chat.completions.create(**body)
                async for chunk in stream:
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta
                    if delta.content:
                        text = delta.content if isinstance(delta.content, str) else str(delta.content)
                        await forward(text)
                    for frag in delta.tool_calls or []:
                        slot = calls.setdefault(frag.index, {"id": "", "name": "", "arguments": ""})
                        if frag.id:
                            slot["id"] = frag.id
                        if frag.function and frag.function.name:
                            slot["name"] = frag.function.name
                        if frag.function and frag.function.arguments:
                            args = frag.function.arguments
                            slot["arguments"] += args if isinstance(args, str) else str(args)
                tool_calls = [
                    ToolCall(
                        id=slot["id"] or f"call_{i}",
                        name=slot["name"],
                        arguments=parse_tool_arguments(slot["arguments"] or None),
                    )
                    for i, (_, slot) in enumerate(sorted(calls.items()))
                ]
                content = "".join(content_parts)
                return ChatReply(content=content if content else None, tool_calls=tool_calls)
            except Exception as exc:
                error = map_openai_error(self.name, exc)
                if emitted or not error.retriable or attempt == self._max_retries - 1:
                    raise error from exc
                last_error = error
                await asyncio.sleep(self._retry_delay(error, attempt))
        raise last_error


class NIMProvider(OpenAICompatibleProvider):
    def __init__(self, api_key: str, model: str, timeout: float = 90.0, max_retries: int = 2, backoff_base: float = 1.5):
        super().__init__("nim", api_key, model, "https://integrate.api.nvidia.com/v1", timeout, max_retries, backoff_base)


def map_gemini_error(status_code: int, detail: str) -> LLMError:
    if status_code in RETRIABLE_STATUS:
        return LLMError(f"gemini: HTTP {status_code}", status_code=status_code, retriable=True)
    return LLMError(f"gemini: HTTP {status_code}: {detail[:200]}", status_code=status_code)


class GeminiProvider(LLMProvider):
    name = "gemini"

    def __init__(
        self,
        api_key: str,
        model: str,
        timeout: float = 90.0,
        max_retries: int = 3,
        backoff_base: float = 1.0,
    ):
        self._api_key = api_key
        self._model = model
        self._timeout = timeout
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._base_url = "https://generativelanguage.googleapis.com/v1beta"

    @staticmethod
    def _unwrap_tool(tool: dict) -> dict:
        if "function" in tool and "name" not in tool:
            return tool.get("function") or {}
        return tool

    @staticmethod
    def _system_text(messages: list[dict]) -> str:
        chunks = [(m.get("content") or "") for m in messages if m.get("role") == "system"]
        return "\n\n".join(chunk for chunk in chunks if chunk)

    @staticmethod
    def _contents(messages: list[dict]) -> list[dict]:
        contents: list[dict] = []
        tool_names: dict[str, str] = {}
        pending_responses: list[dict] = []

        def flush_responses() -> None:
            if pending_responses:
                contents.append({"role": "user", "parts": list(pending_responses)})
                pending_responses.clear()

        for message in messages:
            role = message.get("role")
            if role == "system":
                continue
            if role == "tool":
                call_id = message.get("tool_call_id") or ""
                raw = message.get("content")
                if isinstance(raw, dict):
                    response = raw
                else:
                    try:
                        parsed = json.loads(raw or "")
                        response = parsed if isinstance(parsed, dict) else {"result": parsed}
                    except (json.JSONDecodeError, TypeError):
                        response = {"result": raw or ""}
                pending_responses.append(
                    {
                        "functionResponse": {
                            "name": tool_names.get(call_id) or "tool",
                            "response": response,
                        }
                    }
                )
                continue
            flush_responses()
            if role == "user":
                text = message.get("content") or ""
                if text:
                    contents.append({"role": "user", "parts": [{"text": text}]})
            elif role == "assistant":
                parts: list[dict] = []
                text = message.get("content")
                if text:
                    parts.append({"text": text})
                for index, call in enumerate(message.get("tool_calls") or []):
                    call_id = call.get("id") or f"call_{index}"
                    name = call.get("name") or ""
                    tool_names[call_id] = name
                    function_part = {"functionCall": {"name": name, "args": call.get("arguments") or {}}}
                    signature = call.get("thought_signature")
                    if signature:
                        function_part["thoughtSignature"] = signature
                    parts.append(function_part)
                if parts:
                    contents.append({"role": "model", "parts": parts})
        flush_responses()
        return contents

    @staticmethod
    def _tools_payload(tools: list[dict]) -> list[dict]:
        declarations = []
        for tool in tools or []:
            spec = GeminiProvider._unwrap_tool(tool)
            if not spec.get("name"):
                continue
            declarations.append(
                {
                    "name": spec["name"],
                    "description": spec.get("description", ""),
                    "parameters": spec.get("parameters") or {"type": "object", "properties": {}},
                }
            )
        return [{"functionDeclarations": declarations}] if declarations else []

    def _body(self, messages: list[dict], tools: list[dict] | None = None, reasoning_effort: str | None = None) -> dict:
        body: dict = {"contents": self._contents(messages)}
        system_text = self._system_text(messages)
        if system_text:
            body["systemInstruction"] = {"parts": [{"text": system_text}]}
        if tools:
            body["tools"] = self._tools_payload(tools)
        generation: dict = {"temperature": 0.15}
        level = (reasoning_effort or "").strip().lower()
        if level in {"low", "medium", "high", "xhigh"}:
            generation["thinkingConfig"] = {"thinkingLevel": level}
        body["generationConfig"] = generation
        return body

    def _headers(self) -> dict:
        return {"x-goog-api-key": self._api_key, "content-type": "application/json"}

    @staticmethod
    def _parse_reply(data: dict) -> ChatReply:
        candidates = data.get("candidates") or []
        if not candidates:
            return ChatReply(content=None, tool_calls=[])
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        text_bits: list[str] = []
        calls: list[ToolCall] = []
        for part in parts:
            if isinstance(part.get("text"), str):
                text_bits.append(part["text"])
            function_call = part.get("functionCall")
            if function_call:
                signature = part.get("thoughtSignature") or (
                    function_call.get("thoughtSignature") if isinstance(function_call, dict) else None
                )
                calls.append(
                    ToolCall(
                        id=f"call_{uuid.uuid4().hex[:12]}",
                        name=function_call.get("name") or "",
                        arguments=function_call.get("args") or {},
                        thought_signature=signature,
                    )
                )
        text = "".join(text_bits)
        return ChatReply(content=text if text else None, tool_calls=calls)

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        reasoning_effort: str | None = None,
    ) -> ChatReply:
        body = self._body(messages, tools, reasoning_effort)
        url = f"{self._base_url}/models/{self._model}:generateContent"
        last_error: LLMError | None = None
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            for attempt in range(self._max_retries):
                try:
                    resp = await client.post(url, json=body, headers=self._headers())
                except httpx.HTTPError as exc:
                    last_error = LLMError(f"gemini: network error: {exc}", retriable=True)
                    if attempt == self._max_retries - 1:
                        raise last_error
                    await asyncio.sleep(self._backoff_base ** attempt)
                    continue
                if resp.status_code == 200:
                    try:
                        return self._parse_reply(resp.json())
                    except (ValueError, KeyError, TypeError) as exc:
                        raise LLMError(f"gemini: bad response: {exc}") from exc
                detail = resp.text or ""
                if (
                    resp.status_code == 400
                    and "thinking" in detail.lower()
                    and "thinkingConfig" in body.get("generationConfig", {})
                ):
                    body["generationConfig"].pop("thinkingConfig", None)
                    continue
                error = map_gemini_error(resp.status_code, detail)
                if not error.retriable or attempt == self._max_retries - 1:
                    raise error
                last_error = error
                await asyncio.sleep(self._backoff_base ** attempt)
        raise last_error or LLMError("gemini: request failed")

    async def chat_stream(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        on_text=None,
        reasoning_effort: str | None = None,
    ) -> ChatReply:
        body = self._body(messages, tools, reasoning_effort)
        url = f"{self._base_url}/models/{self._model}:streamGenerateContent"
        params = {"alt": "sse"}
        last_error: LLMError | None = None
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            for attempt in range(self._max_retries):
                emitted = False
                text_bits: list[str] = []
                calls: list[ToolCall] = []
                try:
                    async with client.stream(
                        "POST", url, json=body, params=params, headers=self._headers()
                    ) as resp:
                        if resp.status_code != 200:
                            raw = (await resp.aread()).decode("utf-8", "replace")
                            if (
                                resp.status_code == 400
                                and "thinking" in raw.lower()
                                and "thinkingConfig" in body.get("generationConfig", {})
                            ):
                                body["generationConfig"].pop("thinkingConfig", None)
                                continue
                            error = map_gemini_error(resp.status_code, raw)
                            if not error.retriable or attempt == self._max_retries - 1:
                                raise error
                            last_error = error
                            await asyncio.sleep(self._backoff_base ** attempt)
                            continue
                        async for line in resp.aiter_lines():
                            if not line or not line.startswith("data:"):
                                continue
                            payload = line[5:].strip()
                            if not payload or payload == "[DONE]":
                                continue
                            try:
                                chunk = json.loads(payload)
                            except json.JSONDecodeError:
                                continue
                            candidates = chunk.get("candidates") or []
                            if not candidates:
                                continue
                            parts = ((candidates[0].get("content") or {}).get("parts")) or []
                            for part in parts:
                                piece = part.get("text")
                                if isinstance(piece, str) and piece:
                                    text_bits.append(piece)
                                    if on_text:
                                        emitted = True
                                        await on_text(piece)
                                function_call = part.get("functionCall")
                                if function_call:
                                    signature = part.get("thoughtSignature") or (
                                        function_call.get("thoughtSignature")
                                        if isinstance(function_call, dict)
                                        else None
                                    )
                                    calls.append(
                                        ToolCall(
                                            id=f"call_{uuid.uuid4().hex[:12]}",
                                            name=function_call.get("name") or "",
                                            arguments=function_call.get("args") or {},
                                            thought_signature=signature,
                                        )
                                    )
                except httpx.HTTPError as exc:
                    error = LLMError(f"gemini: network error: {exc}", retriable=True)
                    if emitted or attempt == self._max_retries - 1:
                        raise error
                    last_error = error
                    await asyncio.sleep(self._backoff_base ** attempt)
                    continue
                text = "".join(text_bits)
                return ChatReply(content=text if text else None, tool_calls=calls)
        raise last_error or LLMError("gemini: stream failed")


BEDROCK_RETRIABLE_CODES = {
    "ThrottlingException",
    "ModelNotReadyException",
    "ServiceUnavailableException",
    "InternalServerError",
    "ModelTimeoutException",
}


def map_bedrock_error(name: str, exc: Exception) -> LLMError:
    response = getattr(exc, "response", None)
    code = ""
    if isinstance(response, dict):
        code = ((response.get("Error") or {}).get("Code")) or ""
    if code in BEDROCK_RETRIABLE_CODES:
        return LLMError(f"{name}: {code}", retriable=True)
    if code in {"AccessDeniedException", "UnrecognizedClientException", "ExpiredTokenException", "InvalidSignatureException"}:
        return LLMError(f"{name}: {code}")
    if code in {"ValidationException", "ResourceNotFoundException"}:
        return LLMError(f"{name}: {code}: {str(exc)[:200]}")
    try:
        from botocore.exceptions import BotoCoreError

        if isinstance(exc, BotoCoreError):
            return LLMError(f"{name}: network error: {exc}", retriable=True)
    except ImportError:
        pass
    logger.warning("llm %s unexpected %s: %s", name, type(exc).__name__, exc)
    return LLMError(f"{name}: {str(exc)[:200]}")


class BedrockProvider(LLMProvider):
    name = "bedrock"

    def __init__(
        self,
        model: str,
        region: str = "us-east-1",
        timeout: float = 300.0,
        max_retries: int = 3,
        backoff_base: float = 1.0,
    ):
        import boto3
        from botocore.config import Config

        self._model = model
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._client = boto3.client(
            "bedrock-runtime",
            region_name=region,
            config=Config(read_timeout=timeout, connect_timeout=min(timeout, 30.0), retries={"max_attempts": 0}),
        )

    @staticmethod
    def _unwrap_tool(tool: dict) -> dict:
        if "function" in tool and "name" not in tool:
            return tool.get("function") or {}
        return tool

    @staticmethod
    def _system(messages: list[dict]) -> list[dict] | None:
        chunks = [(m.get("content") or "") for m in messages if m.get("role") == "system"]
        text = "\n\n".join(chunk for chunk in chunks if chunk)
        return [{"text": text}] if text else None

    @staticmethod
    def _convert_messages(messages: list[dict]) -> list[dict]:
        out: list[dict] = []
        pending_tool_results: list[dict] = []

        def flush_tool_results() -> None:
            nonlocal pending_tool_results
            if pending_tool_results:
                out.append({"role": "user", "content": pending_tool_results})
                pending_tool_results = []

        for message in messages:
            role = message.get("role")
            if role == "system":
                continue
            if role == "tool":
                raw = message.get("content")
                if isinstance(raw, dict):
                    text = json.dumps(raw, ensure_ascii=False)
                else:
                    text = str(raw or "")
                pending_tool_results.append(
                    {
                        "toolResult": {
                            "toolUseId": message.get("tool_call_id") or "",
                            "content": [{"text": text}],
                        }
                    }
                )
                continue
            flush_tool_results()
            if role == "user":
                text = message.get("content") or ""
                out.append({"role": "user", "content": [{"text": text or " "}]})
            elif role == "assistant":
                blocks: list[dict] = []
                text = message.get("content")
                if text:
                    blocks.append({"text": text})
                for index, call in enumerate(message.get("tool_calls") or []):
                    blocks.append(
                        {
                            "toolUse": {
                                "toolUseId": call.get("id") or f"call_{index}",
                                "name": call.get("name") or "",
                                "input": call.get("arguments") or {},
                            }
                        }
                    )
                if blocks:
                    out.append({"role": "assistant", "content": blocks})
        flush_tool_results()
        return out

    @staticmethod
    def _convert_tools(tools: list[dict]) -> list[dict]:
        specs = []
        for tool in tools or []:
            spec = BedrockProvider._unwrap_tool(tool)
            if not spec.get("name"):
                continue
            specs.append(
                {
                    "toolSpec": {
                        "name": spec["name"],
                        "description": spec.get("description") or "",
                        "inputSchema": spec.get("parameters") or {"type": "object", "properties": {}},
                    }
                }
            )
        return specs

    def _body(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        body: dict = {
            "modelId": self._model,
            "messages": self._convert_messages(messages),
            "inferenceConfig": {"temperature": 0.15, "maxTokens": 8192},
        }
        system = self._system(messages)
        if system:
            body["system"] = system
        if tools:
            body["toolConfig"] = {"tools": self._convert_tools(tools)}
        return body

    @staticmethod
    def _parse(resp: dict) -> ChatReply:
        message = (resp.get("output") or {}).get("message") or {}
        text_bits: list[str] = []
        calls: list[ToolCall] = []
        for block in message.get("content") or []:
            if isinstance(block.get("text"), str):
                text_bits.append(block["text"])
            use = block.get("toolUse")
            if use:
                calls.append(
                    ToolCall(
                        id=use.get("toolUseId") or f"call_{len(calls)}",
                        name=use.get("name") or "",
                        arguments=use.get("input") if isinstance(use.get("input"), dict) else parse_tool_arguments(use.get("input")),
                    )
                )
        text = "".join(text_bits)
        return ChatReply(content=text if text else None, tool_calls=calls)

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        reasoning_effort: str | None = None,
    ) -> ChatReply:
        body = self._body(messages, tools)
        last_error: LLMError | None = None
        for attempt in range(self._max_retries):
            try:
                resp = await asyncio.to_thread(self._client.converse, **body)
                return self._parse(resp)
            except Exception as exc:
                error = map_bedrock_error(self.name, exc)
                if not error.retriable or attempt == self._max_retries - 1:
                    raise error from exc
                last_error = error
                await asyncio.sleep(self._backoff_base ** attempt)
        raise last_error or LLMError("bedrock: request failed")

    async def chat_stream(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        on_text=None,
        reasoning_effort: str | None = None,
    ) -> ChatReply:
        body = self._body(messages, tools)
        last_error: LLMError | None = None
        for attempt in range(self._max_retries):
            emitted = False
            events: queue.Queue = queue.Queue()

            def pump() -> None:
                try:
                    resp = self._client.converse_stream(**body)
                    for event in resp["stream"]:
                        events.put(event)
                    events.put(None)
                except Exception as exc:
                    events.put(exc)

            threading.Thread(target=pump, daemon=True).start()
            text_bits: list[str] = []
            slots: dict[int, dict] = {}
            try:
                while True:
                    event = await asyncio.to_thread(events.get)
                    if event is None:
                        break
                    if isinstance(event, Exception):
                        raise event
                    if "contentBlockStart" in event:
                        start = event["contentBlockStart"]
                        block_start = start.get("start") or {}
                        if "toolUse" in block_start:
                            use = block_start["toolUse"]
                            slots[start.get("contentBlockIndex", 0)] = {
                                "id": use.get("toolUseId") or "",
                                "name": use.get("name") or "",
                                "args": "",
                            }
                    elif "contentBlockDelta" in event:
                        delta = event["contentBlockDelta"]
                        inner = delta.get("delta") or {}
                        if isinstance(inner.get("text"), str) and inner["text"]:
                            piece = inner["text"]
                            text_bits.append(piece)
                            emitted = True
                            if on_text:
                                await on_text(piece)
                        if "toolUse" in inner:
                            index = delta.get("contentBlockIndex", 0)
                            slot = slots.setdefault(index, {"id": f"call_{index}", "name": "", "args": ""})
                            slot["args"] += (inner["toolUse"] or {}).get("inputJSON") or ""
                    elif "messageStop" in event:
                        break
                calls: list[ToolCall] = []
                for _, slot in sorted(slots.items()):
                    calls.append(
                        ToolCall(
                            id=slot["id"] or f"call_{len(calls)}",
                            name=slot["name"],
                            arguments=parse_tool_arguments(slot["args"] or None),
                        )
                    )
                text = "".join(text_bits)
                return ChatReply(content=text if text else None, tool_calls=calls)
            except Exception as exc:
                error = map_bedrock_error(self.name, exc)
                if emitted or not error.retriable or attempt == self._max_retries - 1:
                    raise error from exc
                last_error = error
                await asyncio.sleep(self._backoff_base ** attempt)
        raise last_error or LLMError("bedrock: stream failed")
