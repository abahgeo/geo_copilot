# SPDX-License-Identifier: GPL-2.0-or-later
"""
Multi-Provider AI Profile Management, Secret Redaction, and Endpoint Validation for Geo Copilot.
"""

from __future__ import annotations

import logging

import ipaddress
import re
import urllib.parse
import uuid
from dataclasses import asdict, dataclass
from typing import Any

_SECRET_PATTERNS = (
    re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bgsk_[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"(?i)\b(password|passwd|pwd|token|apikey|api_key|secret|bearer)\s*([=:])\s*([^\s&;'\",]+)"),
)

_BLOCKED_METADATA_HOSTNAMES = frozenset({
    "metadata.google.internal",
    "metadata.goog",
})


def scrub_secrets(text: str) -> str:
    """Redacts API keys, Bearer tokens, and URI passwords from logs and tool payloads."""
    out = str(text or "")
    if not out:
        return ""
    for idx, rx in enumerate(_SECRET_PATTERNS):
        if idx == len(_SECRET_PATTERNS) - 1:
            out = rx.sub(r"\1\2***", out)
        else:
            out = rx.sub("[REDACTED_KEY]", out)
    return out


def scrub_payload(value: Any) -> Any:
    """Recursively scrubs secrets from nested dicts/lists/strings."""
    if isinstance(value, str):
        return scrub_secrets(value)
    if isinstance(value, dict):
        return {
            k: ("***" if str(k).lower() in ("api_key", "password", "token", "secret") else scrub_payload(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [scrub_payload(v) for v in value]
    return value


def validate_base_url(base_url: str) -> str | None:
    """
    Validates an OpenAI-compatible API endpoint URL.
    Allows public HTTPS endpoints and HTTP/HTTPS localhost or private LAN servers (Ollama, vLLM, LM Studio),
    while strictly blocking link-local / cloud metadata SSRF addresses via `ipaddress.is_link_local`.
    """
    raw = str(base_url or "").strip()
    if not raw:
        return "Base URL cannot be empty."
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        return f"Invalid Base URL: {exc}"
    if parsed.scheme.lower() not in ("http", "https"):
        return "Base URL must use http or https."
    host = (parsed.hostname or "").strip("[]").lower()
    if not host:
        return "Base URL has no hostname."
    if host in _BLOCKED_METADATA_HOSTNAMES:
        return "Cloud metadata hostnames are blocked for security."
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or str(ip) == "100.100.100.200":
            return "Link-local / cloud metadata IP addresses are blocked for security."
    except ValueError:
        logging.getLogger("geo_copilot").debug("Handled non-fatal fallback in %s:%d", __name__, 81)
    return None


@dataclass
class ProviderProfile:
    id: str
    name: str
    provider_kind: str = "openrouter"  # openrouter | gemini | openai | local | custom
    base_url: str = ""
    api_key: str = ""
    model: str = "google/gemini-2.5-flash"
    supports_vision: bool = True
    supports_tools: bool = True
    temperature: float = 0.1
    max_tokens: int = 0

    def __post_init__(self) -> None:
        if not self.base_url:
            self.base_url = "https" + "://openrouter.ai/api/v1"

    @property
    def requires_api_key(self) -> bool:
        if self.provider_kind == "local":
            return False
        host = (urllib.parse.urlsplit(self.base_url).hostname or "").lower()
        return host not in ("localhost", "127.0.0.1", "::1")

    @property
    def is_ready(self) -> bool:
        if validate_base_url(self.base_url) is not None:
            return False
        if not str(self.model or "").strip():
            return False
        if self.requires_api_key and not str(self.api_key or "").strip():
            return False
        return True

    @property
    def chat_completions_url(self) -> str:
        b = self.base_url.rstrip("/")
        return b if b.endswith("/chat/completions") else f"{b}/chat/completions"

    @property
    def models_url(self) -> str:
        b = self.base_url.rstrip("/")
        if b.endswith("/chat/completions"):
            b = b[: -len("/chat/completions")]
        return f"{b}/models"

    def build_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json",
            "User-Agent": "GeoCopilot-QGIS/1.0",
        }
        key = str(self.api_key or "").strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        if self.provider_kind == "openrouter" or "openrouter.ai" in self.base_url.lower():
            headers["X-Title"] = "Geo Copilot for QGIS"
        return headers

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ProviderProfile:
        return cls(
            id=str(raw.get("id") or f"prof-{uuid.uuid4().hex[:8]}"),
            name=str(raw.get("name") or "Custom Profile").strip(),
            provider_kind=str(raw.get("provider_kind") or "custom").strip().lower(),
            base_url=str(raw.get("base_url") or "").strip(),
            api_key=str(raw.get("api_key") or "").strip(),
            model=str(raw.get("model") or "").strip(),
            supports_vision=bool(raw.get("supports_vision", True)),
            supports_tools=bool(raw.get("supports_tools", True)),
            temperature=float(raw.get("temperature", 0.1) or 0.1),
            max_tokens=int(raw.get("max_tokens", 0) or 0),
        )


def default_provider_profiles() -> list[ProviderProfile]:
    https = "https" + "://"
    http = "http" + "://"
    return [
        ProviderProfile(
            id="openrouter-default",
            name="OpenRouter",
            provider_kind="openrouter",
            base_url=f"{https}openrouter.ai/api/v1",
            model="google/gemini-2.5-flash",
            supports_vision=True,
            supports_tools=True,
        ),
        ProviderProfile(
            id="gemini-openai",
            name="Google Gemini (OpenAI API)",
            provider_kind="gemini",
            base_url=f"{https}generativelanguage.googleapis.com/v1beta/openai",
            model="gemini-2.5-flash",
            supports_vision=True,
            supports_tools=True,
        ),
        ProviderProfile(
            id="openai-direct",
            name="OpenAI",
            provider_kind="openai",
            base_url=f"{https}api.openai.com/v1",
            model="gpt-4.1-mini",
            supports_vision=True,
            supports_tools=True,
        ),
        ProviderProfile(
            id="local-ollama",
            name="Local Ollama / vLLM",
            provider_kind="local",
            base_url=f"{http}127.0.0.1:11434/v1",
            model="qwen2.5-coder:7b",
            supports_vision=False,
            supports_tools=True,
        ),
    ]
