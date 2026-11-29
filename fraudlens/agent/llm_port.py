"""LLM adapter: OpenAI-compatible providers (NVIDIA NIM, Cloudflare Workers AI) with a
fallback chain and a record/replay cache.

Modes (``DEMO_MODE``):
    live    call providers in order; if all fail, fall back to the cache if it has the prompt
    record  like live, and store every successful answer in the cache
    replay  answer only from the cache (offline, deterministic demo)

The cache key covers the messages and the call's purpose, not the provider or model, so a
demo recorded with one provider replays anywhere.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

Message = dict[str, str]  # {"role": "system" | "user" | "assistant", "content": str}
Mode = Literal["live", "record", "replay"]


class LLMError(RuntimeError):
    """No provider (and no cache entry) could answer."""


@dataclass
class LLMResponse:
    text: str
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    cached: bool = False


@dataclass
class CallLog:
    purpose: str
    key: str
    provider: str
    model: str
    ok: bool
    latency_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    error: str | None = None


class Provider(Protocol):
    name: str
    model: str

    def complete(self, messages: list[Message], *, max_tokens: int, temperature: float) -> LLMResponse: ...


class OpenAICompatProvider:
    """Any OpenAI-compatible chat-completions endpoint."""

    def __init__(self, name: str, base_url: str, api_key: str, model: str, timeout_s: float = 30.0,
                 http_client: Any | None = None, reasoning_effort: str | None = None, thinking: bool | None = None):
        from openai import OpenAI

        self.name = name
        self.model = model
        self.reasoning_effort = reasoning_effort  # for reasoning models (e.g. gpt-oss): low | medium | high
        self.thinking = thinking  # hybrid models (e.g. Nemotron on NIM): False turns the thinking phase off
        self._client = OpenAI(base_url=base_url, api_key=api_key, timeout=timeout_s, max_retries=0,
                              http_client=http_client)

    def complete(self, messages: list[Message], *, max_tokens: int, temperature: float) -> LLMResponse:
        t = time.perf_counter()
        extra: dict[str, Any] = {}
        if self.reasoning_effort:
            extra["reasoning_effort"] = self.reasoning_effort
        if self.thinking is not None:
            extra["chat_template_kwargs"] = {"enable_thinking": self.thinking}
        r = self._client.chat.completions.create(model=self.model, messages=messages, max_tokens=max_tokens,
                                                 temperature=temperature, extra_body=extra or None)
        text = (r.choices[0].message.content or "") if r.choices else ""
        if not text.strip():
            finish = r.choices[0].finish_reason if r.choices else "none"
            raise RuntimeError(f"empty completion (finish_reason={finish}); raise LLM_MAX_TOKENS or lower LLM_REASONING_EFFORT")
        usage = r.usage
        return LLMResponse(text=text, provider=self.name, model=self.model,
                           prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                           completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
                           latency_ms=int((time.perf_counter() - t) * 1000))


class ReplayCache:
    def __init__(self, directory: str | Path):
        self.dir = Path(directory)

    @staticmethod
    def key(messages: list[Message], purpose: str) -> str:
        blob = json.dumps({"purpose": purpose, "messages": messages}, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def get(self, key: str) -> LLMResponse | None:
        p = self.dir / f"{key}.json"
        if not p.exists():
            return None
        d = json.loads(p.read_text(encoding="utf-8"))
        return LLMResponse(**{**d["response"], "cached": True})

    def put(self, key: str, messages: list[Message], purpose: str, resp: LLMResponse) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        d = {"purpose": purpose, "messages": messages, "response": {**asdict(resp), "cached": False}}
        (self.dir / f"{key}.json").write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")


@dataclass
class LLM:
    providers: list[Provider]
    cache: ReplayCache | None = None
    mode: Mode = "live"
    max_tokens: int = 4096
    temperature: float = 0.0
    log: list[CallLog] = field(default_factory=list)

    def complete(self, messages: list[Message], purpose: str) -> LLMResponse:
        key = ReplayCache.key(messages, purpose)
        if self.mode == "replay":
            hit = self.cache.get(key) if self.cache else None
            self.log.append(CallLog(purpose, key, "replay", hit.model if hit else "", hit is not None, 0,
                                    error=None if hit else "cache miss"))
            if hit is None:
                raise LLMError(f"replay cache miss for {purpose} ({key[:12]})")
            return hit
        if self.mode == "record" and self.cache is not None:
            # first answer wins: keeps every recorded chain (plan -> narrate -> repair) consistent on replay
            hit = self.cache.get(key)
            if hit is not None:
                self.log.append(CallLog(purpose, key, "replay", hit.model, True, 0))
                return hit
        errors: list[str] = []
        for p in self.providers:
            t = time.perf_counter()
            try:
                resp = p.complete(messages, max_tokens=self.max_tokens, temperature=self.temperature)
            except Exception as e:  # network, 429, timeout, auth: try the next provider
                ms = int((time.perf_counter() - t) * 1000)
                msg = f"{type(e).__name__}: {str(e)[:200]}"
                errors.append(f"{p.name}: {msg}")
                self.log.append(CallLog(purpose, key, p.name, p.model, False, ms, error=msg))
                continue
            self.log.append(CallLog(purpose, key, p.name, p.model, True, resp.latency_ms, resp.prompt_tokens,
                                    resp.completion_tokens))
            if self.mode == "record" and self.cache:
                self.cache.put(key, messages, purpose, resp)
            return resp
        hit = self.cache.get(key) if self.cache else None
        if hit is not None:
            self.log.append(CallLog(purpose, key, "replay", hit.model, True, 0))
            return hit
        raise LLMError("all providers failed: " + "; ".join(errors) if errors else "no providers configured")

    @property
    def provider_label(self) -> str:
        used = [c for c in self.log if c.ok]
        return used[-1].provider if used else "none"

    @property
    def model_label(self) -> str:
        used = [c for c in self.log if c.ok]
        return used[-1].model if used else "none"


def _expand(value: str, env: dict[str, str]) -> str:
    return re.sub(r"\$\{(\w+)\}", lambda m: env.get(m.group(1), ""), value)


def from_env(env: dict[str, str] | None = None) -> LLM:
    """Build the LLM from environment variables (see .env.example). Missing keys skip a provider."""
    if env is None:
        try:
            from dotenv import load_dotenv

            load_dotenv()
        except ImportError:
            pass
        env = dict(os.environ)
    timeout = float(env.get("LLM_TIMEOUT_S", "60"))
    effort = env.get("LLM_REASONING_EFFORT") or None
    nim_thinking = {"on": True, "off": False}.get(env.get("NIM_THINKING", "").strip().lower())
    providers: list[Provider] = []
    for name in [p.strip() for p in env.get("LLM_PROVIDER_ORDER", "nim,cloudflare,replay").split(",") if p.strip()]:
        if name == "nim" and env.get("NIM_API_KEY") and env.get("NIM_MODEL"):
            providers.append(OpenAICompatProvider("nim", env.get("NIM_BASE_URL", "https://integrate.api.nvidia.com/v1"),
                                                  env["NIM_API_KEY"], env["NIM_MODEL"], timeout, reasoning_effort=effort,
                                                  thinking=nim_thinking))
        elif name == "cloudflare" and env.get("CLOUDFLARE_API_TOKEN") and env.get("CLOUDFLARE_MODEL"):
            base = _expand(env.get("CLOUDFLARE_BASE_URL", ""), env) or (
                f"https://api.cloudflare.com/client/v4/accounts/{env.get('CLOUDFLARE_ACCOUNT_ID', '')}/ai/v1")
            providers.append(OpenAICompatProvider("cloudflare", base, env["CLOUDFLARE_API_TOKEN"], env["CLOUDFLARE_MODEL"],
                                                  timeout, reasoning_effort=effort))
    mode = env.get("DEMO_MODE", "live")
    if mode not in ("live", "record", "replay"):
        raise ValueError(f"DEMO_MODE must be live|record|replay, got {mode!r}")
    return LLM(providers=providers, cache=ReplayCache(env.get("REPLAY_CACHE_DIR", "demo/replay_cache")), mode=mode,  # type: ignore[arg-type]
               max_tokens=int(env.get("LLM_MAX_TOKENS", "4096")))
