"""Minimal fail-fast HTTP client for llama-server."""

import json
import logging
from dataclasses import dataclass
from typing import Any

import requests

logger = logging.getLogger(__name__)
# /health and /tokenize answer in milliseconds, so a hung server should not block for the
# full completion timeout.
QUICK_REQUEST_TIMEOUT = 30.0


class LlamaClientError(RuntimeError):
    """Raised when llama-server communication or response parsing fails."""


@dataclass
class ChatCompletionResult:
    """Structured result from /v1/chat/completions including token logprobs."""

    parsed: dict[str, Any]
    raw_content: str
    token_logprobs: list[dict[str, Any]]
    thinking: str | None = None


class LlamaClient:
    """Synchronous HTTP client for an externally managed llama-server."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:9783",
        timeout: float = 600.0,
        top_logprobs: int = 5,
        thinking_effort: str | None = None,
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.top_logprobs = top_logprobs
        self.thinking_effort = thinking_effort
        self.session = session or requests.Session()

    def check_health(self) -> None:
        """Verify llama-server is reachable and healthy, or raise LlamaClientError."""
        url = f"{self.base_url}/health"
        try:
            resp = self.session.get(url, timeout=min(self.timeout, QUICK_REQUEST_TIMEOUT))
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, json.JSONDecodeError) as err:
            raise LlamaClientError(f"llama-server health check failed at {url}: {err}") from err

        status = data.get("status")
        if status not in ("ok", "healthy"):
            raise LlamaClientError(f"llama-server unhealthy at {url}: status={status!r}")

    def tokenize(self, content: str) -> int:
        """Return token count for content using llama-server /tokenize."""
        url = f"{self.base_url}/tokenize"
        try:
            resp = self.session.post(
                url, json={"content": content}, timeout=min(self.timeout, QUICK_REQUEST_TIMEOUT)
            )
            resp.raise_for_status()
            data = resp.json()
            tokens = data["tokens"]
        except (requests.RequestException, json.JSONDecodeError, KeyError) as err:
            raise LlamaClientError(f"llama-server /tokenize failed at {url}: {err}") from err

        if not isinstance(tokens, list):
            raise LlamaClientError(f"Unexpected /tokenize response from {url}: {data!r}")
        return len(tokens)

    def chat_completion(
        self,
        messages: list[dict[str, str]],
        json_schema: dict[str, Any],
    ) -> ChatCompletionResult:
        """Send a /v1/chat/completions request with structured JSON schema output."""
        url = f"{self.base_url}/v1/chat/completions"
        payload: dict[str, Any] = {
            "messages": messages,
            "temperature": 0.1,
            "cache_prompt": True,
            "stream": True,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "turn_summary",
                    "strict": True,
                    "schema": json_schema,
                },
            },
        }
        if self.thinking_effort is not None:
            payload["reasoning_effort"] = self.thinking_effort
        if self.top_logprobs > 0:
            payload["logprobs"] = True
            payload["top_logprobs"] = self.top_logprobs

        content_parts: list[str] = []
        thinking_parts: list[str] = []
        token_logprobs: list[dict[str, Any]] = []

        try:
            with self.session.post(
                url, json=payload, timeout=self.timeout, stream=True
            ) as resp:
                resp.raise_for_status()
                # llama-server sends text/event-stream without a charset, so requests
                # assumes ISO-8859-1 and garbles every non-ASCII character.
                resp.encoding = "utf-8"
                for line in resp.iter_lines(decode_unicode=True, delimiter="\n"):
                    if not line or not line.startswith("data: "):
                        continue
                    data_str = line[6:].strip()
                    if data_str == "[DONE]":
                        break
                    chunk = json.loads(data_str)
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    delta = choice.get("delta") or {}
                    if delta.get("content"):
                        content_parts.append(delta["content"])
                    if delta.get("reasoning_content"):
                        thinking_parts.append(delta["reasoning_content"])
                    logprobs_info = choice.get("logprobs") or {}
                    chunk_logprobs = logprobs_info.get("content") or []
                    if chunk_logprobs:
                        token_logprobs.extend(chunk_logprobs)

            raw_content = "".join(content_parts)
            parsed: dict[str, Any] = json.loads(raw_content)
        except (
            requests.RequestException,
            json.JSONDecodeError,
            KeyError,
            IndexError,
            TypeError,
        ) as err:
            raise LlamaClientError(
                f"llama-server /v1/chat/completions failed at {url}: {err}"
            ) from err

        thinking = "".join(thinking_parts) or None
        logger.debug(
            "Completed chat request: tokens_logprobs=%d has_thinking=%s",
            len(token_logprobs),
            thinking is not None,
        )
        return ChatCompletionResult(
            parsed=parsed,
            raw_content=raw_content,
            token_logprobs=token_logprobs,
            thinking=thinking,
        )
