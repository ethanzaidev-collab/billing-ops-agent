"""Settings from the environment, and from .env for what the environment leaves open."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# For "chatgpt", a person's own ChatGPT plan, the model is chosen from what the account lists; see chatgpt_plan.py.
DEFAULT_MODELS = {"anthropic": "claude-haiku-5-5", "openai": "gpt-6-luna", "chatgpt": "", "offline": "offline-rules"}


def read_env_file(path: Path) -> dict[str, str]:
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            name, separator, value = line.strip().partition("=")
            if separator and not name.startswith("#"):
                values[name.strip()] = value.strip().strip("\"'")
    return values


@dataclass(frozen=True)
class Settings:
    database: str = "var/billops.db"
    world_url: str = "http://127.0.0.1:8261"
    provider: str = "offline"
    model: str = "offline-rules"
    api_key: str = field(default="", repr=False)
    factory: str = ""  # "module:function" that returns a chat model of your own; see BILLOPS_MODEL_FACTORY
    lease_seconds: float = 30.0
    demo_clock: bool = False
    stripe_key: str = field(default="", repr=False)  # a test key: billing and payments then come from a Stripe sandbox
    stripe_url: str = "https://api.stripe.com"
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost")  # the names the HTTP interface answers to

    @classmethod
    def load(cls, env_file: Path = ROOT / ".env") -> Settings:
        env = {**read_env_file(env_file), **os.environ}
        keys = {name: env.get(f"{name.upper()}_API_KEY", "") for name in ("anthropic", "openai")}
        provider = env.get("LLM_PROVIDER") or next((name for name, key in keys.items() if key), "offline")
        factory = env.get("BILLOPS_MODEL_FACTORY", "")
        hosts = tuple(name.strip() for name in env.get("BILLOPS_ALLOWED_HOSTS", "").split(",") if name.strip())
        shared = {
            "stripe_key": env.get("STRIPE_TEST_KEY", ""),
            "stripe_url": env.get("STRIPE_URL") or cls.stripe_url,
            "allowed_hosts": hosts or cls.allowed_hosts,
        }
        if factory:
            # A model of the operator's own. Its name is whatever LLM_MODEL says, and its price is not known.
            return cls(
                database=env.get("BILLOPS_DB", cls.database),
                world_url=env.get("WORLD_URL", cls.world_url),
                provider="custom",
                model=env.get("LLM_MODEL") or "custom",
                factory=factory,
                lease_seconds=float(env.get("BILLOPS_LEASE_SECONDS", cls.lease_seconds)),
                demo_clock=env.get("BILLOPS_DEMO_CLOCK") == "1",
                **shared,
            )
        if provider not in DEFAULT_MODELS:
            raise SystemExit(f"LLM_PROVIDER must be one of {', '.join(DEFAULT_MODELS)}, not {provider!r}")
        if provider not in ("offline", "chatgpt") and not keys[provider]:
            raise SystemExit(f"LLM_PROVIDER is {provider}, but {provider.upper()}_API_KEY is not set")
        return cls(
            database=env.get("BILLOPS_DB", cls.database),
            world_url=env.get("WORLD_URL", cls.world_url),
            provider=provider,
            model=(env.get("LLM_MODEL") if provider != "offline" else None) or DEFAULT_MODELS[provider],
            api_key=keys.get(provider, ""),
            lease_seconds=float(env.get("BILLOPS_LEASE_SECONDS", cls.lease_seconds)),
            demo_clock=env.get("BILLOPS_DEMO_CLOCK") == "1",
            **shared,
        )
