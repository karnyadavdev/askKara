import asyncio
import logging

from kara.llm.base import LLMError, LLMProvider
from kara.prompts import SUMMARIZE_CHAR_LIMIT, build_summarize_prompt
from kara.texttrim import cut_tail, trim_head_tail

logger = logging.getLogger("kara.summarize")

SUMMARIZE_INPUT_LIMIT = 30_000
CONCURRENCY = 12
DIGEST_TIMEOUT = 90.0


async def _summarize_one(
    provider: LLMProvider,
    question: str,
    text: str,
    semaphore: asyncio.Semaphore,
) -> str:
    if not text:
        return text
    if len(text) <= SUMMARIZE_CHAR_LIMIT:
        return text
    payload = trim_head_tail(text, SUMMARIZE_INPUT_LIMIT)
    async with semaphore:
        try:
            reply = await asyncio.wait_for(
                provider.chat(
                    [{"role": "user", "content": build_summarize_prompt(question, payload)}],
                    reasoning_effort="low",
                ),
                timeout=DIGEST_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logger.warning("digest timed out after %.0fs, keeping truncated text (%d chars)", DIGEST_TIMEOUT, len(text))
            return trim_head_tail(text, SUMMARIZE_CHAR_LIMIT)
        except LLMError as exc:
            logger.warning("digest failed: %s, keeping truncated text (%d chars)", exc, len(text))
            return trim_head_tail(text, SUMMARIZE_CHAR_LIMIT)
    summary = (reply.content or "").strip()
    if not summary:
        return trim_head_tail(text, SUMMARIZE_CHAR_LIMIT)
    return cut_tail(summary, SUMMARIZE_CHAR_LIMIT)


async def summarize_texts(provider: LLMProvider, question: str, texts: list[str]) -> list[str]:
    semaphore = asyncio.Semaphore(CONCURRENCY)
    return list(
        await asyncio.gather(
            *(_summarize_one(provider, question, text, semaphore) for text in texts)
        )
    )
