"""Isolated DeepSeek transport; envelope validation remains in the kernel.

JSON-object mode is NOT constrained schema decoding. The existing envelope schema
is supplied as instruction, and llm_step still decides validity. No paid retries.
"""
from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from harness.model import MAX_TOKENS, LlamaServerRunner, TransportError

BASE_URL = "https://api.deepseek.com"
MODEL = "deepseek-flash"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward the bearer credential to a redirect target.
        return None


def _read_key() -> str:
    """Read only at invocation time; never expose file contents in diagnostics."""
    try:
        auth = json.loads((Path.home() / ".agents" / "auth.json").read_text(encoding="utf-8"))
        key = auth["deepseek"]["key"]
        if not isinstance(key, str) or not key.strip():
            raise ValueError
        return key.strip()
    except (OSError, ValueError, KeyError, TypeError):
        raise TransportError("DeepSeek credential unavailable in ~/.agents/auth.json deepseek.key") from None


def _http_post_json(payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(
        f"{BASE_URL}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {_read_key()}"},
    )
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class DeepSeekRunner:
    """Same complete/complete_n protocol as the local runner, no local options."""

    def __init__(self, temperature: float = 0.2, timeout_s: float = 180.0,
                 max_tokens: int = MAX_TOKENS) -> None:
        self.model = MODEL
        self.temperature = temperature
        self.timeout_s = timeout_s
        self.max_tokens = max_tokens
        self.last_metrics: dict[str, Any] | None = None
        self.last_metrics_list: list[dict[str, Any]] = []

    def _payload(self, request: Any) -> dict[str, Any]:
        schema = LlamaServerRunner._branch_grammar(request.step_type)
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": (
                    "Return exactly one JSON object conforming to this JSON schema. "
                    "Do not wrap it in markdown. Schema: " + json.dumps(schema))},
                {"role": "user", "content": request.prompt},
            ],
            # DeepSeek API option, not llama.cpp chat_template_kwargs.
            "thinking": {"type": "disabled"},
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "response_format": {"type": "json_object"},
        }

    async def complete(self, request: Any) -> str:
        self.last_metrics = None
        self.last_metrics_list = []
        payload = self._payload(request)
        started = time.monotonic()
        try:
            data = await asyncio.to_thread(_http_post_json, payload, self.timeout_s)
        except urllib.error.HTTPError as exc:
            # Never stringify transport errors: bodies/URLs/reasons can contain secrets.
            raise TransportError(f"DeepSeek HTTP error {exc.code}; no retry") from None
        except (TimeoutError, urllib.error.URLError, OSError):
            raise TransportError("DeepSeek transport failed or timed out; no retry") from None
        except (ValueError, UnicodeError):
            raise TransportError("DeepSeek returned invalid response JSON") from None
        try:
            choice = data["choices"][0]
            content = choice["message"]["content"]
            if not isinstance(content, str):
                raise TypeError
            usage = data.get("usage") or {}
            metrics = {
                "provider": "deepseek", "model": self.model,
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
                "total_tokens": int(usage.get("total_tokens") or 0),
                "prompt_cache_hit_tokens": int(usage.get("prompt_cache_hit_tokens") or 0),
                "prompt_cache_miss_tokens": int(usage.get("prompt_cache_miss_tokens") or 0),
                "finish_reason": choice.get("finish_reason"),
                "wall_model_s": round(time.monotonic() - started, 3),
            }
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise TransportError("DeepSeek returned an invalid completion response") from None
        self.last_metrics = metrics
        self.last_metrics_list = [metrics]
        return content  # Even truncated/malformed envelope text is the kernel's decision.

    async def complete_n(self, request: Any, n: int) -> list[str]:
        outputs: list[str] = []
        metrics: list[dict[str, Any]] = []
        for _ in range(max(1, n)):
            outputs.append(await self.complete(request))
            metrics.append(dict(self.last_metrics or {}))
        self.last_metrics_list = metrics
        return outputs
