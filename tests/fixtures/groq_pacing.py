"""Single-worker Groq pacing for the disposable Ticket 06 LiteLLM gateway."""

import asyncio
import re

import httpx
from litellm.llms.custom_llm import CustomLLMError

from emuru.models.gateway_guard import CLOUD_SECONDS, ROUTED_SECONDS, Guard

GROQ_CHAT = httpx.URL("https://api.groq.com/openai/v1/chat/completions")


def record(fields):
    try:
        print(f"ticket06_groq {fields}", flush=True)
    except OSError:
        pass


def duration(value):
    match = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)(?:s)?)?", value)
    if not match or not value:
        return None
    hours, minutes, seconds = match.groups()
    return int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds or 0)


def quota_status(response):
    headers = response.headers
    token_reset = duration(headers.get("x-ratelimit-reset-tokens", ""))
    retry_after = duration(headers.get("retry-after", ""))
    delay = max(61.0 if token_reset is None else token_reset + 1, retry_after or 0)
    if response.status_code not in {413, 429}:
        return "response", delay, None

    match = re.search(
        r"on (?:tokens|requests) per (?:minute|day) \((TPM|RPM|TPD|RPD)\)"
        r": Limit ([0-9,]+), (?:Used ([0-9,]+), )?Requested ([0-9,]+)",
        response.text,
        re.IGNORECASE,
    )
    if match:
        window = match[1].upper()
        limit, used, requested = (
            int(value.replace(",", "")) if value else None
            for value in match.groups()[1:]
        )
        counts = limit, used, requested
        if requested > limit:
            return "oversized", delay, counts
        if window in {"TPD", "RPD"}:
            return "daily_quota", delay, counts
        return "minute_quota", delay, counts
    if response.status_code == 413:
        return "request_too_large", delay, None
    if headers.get("x-ratelimit-remaining-requests") == "0":
        return "daily_quota", delay, None
    return "unclassified_rate_limit", delay, None


class PacedGuard(Guard):
    def __init__(self):
        self.lock = asyncio.Lock()
        self.ready_at = 0.0
        self.daily_exhausted = False
        self.count = 0
        self.admitted = False

    async def run(self, messages, optional_params, streaming=False):
        async with self.lock:
            delay = self.ready_at - asyncio.get_running_loop().time()
            if self.daily_exhausted or delay >= ROUTED_SECONDS - CLOUD_SECONDS:
                raise CustomLLMError(
                    status_code=429,
                    message="Qualification quota reset outside pacing budget",
                )
            if delay > 0:
                await asyncio.sleep(delay)
            before = self.count
            self.admitted = True
            try:
                result = await super().run(messages, optional_params, streaming)
            finally:
                self.admitted = False
            if self.count != before + 1:
                raise RuntimeError("Qualification expected exactly one Groq HTTP call")
            if result.usage:
                record(f"index={self.count} total_tokens={result.usage.total_tokens}")
            return result

    async def observe(self, send, client, request, **kwargs):
        if request.method != "POST" or request.url != GROQ_CHAT:
            return await send(client, request, **kwargs)
        if not self.admitted:
            raise RuntimeError("Groq request outside qualification admission")
        self.admitted = False
        self.count += 1
        loop = asyncio.get_running_loop()
        self.ready_at = loop.time() + 61
        response = await send(client, request, **kwargs)
        if response.status_code in {413, 429}:
            await response.aread()
        status, delay, counts = quota_status(response)
        self.ready_at = loop.time() + delay
        if status == "daily_quota":
            self.daily_exhausted = True
        record(
            f"index={self.count} http={response.status_code} quota={status}"
            f" next_delay={delay:.2f}s counts={counts}"
        )
        return response


guard = PacedGuard()
_send = httpx.AsyncClient.send


async def send(client, request, **kwargs):
    return await guard.observe(_send, client, request, **kwargs)


httpx.AsyncClient.send = send
