"""Configuration: one TOML file, secrets by environment variable name."""

import os
import tomllib
from pathlib import Path

import msgspec

from breakwater.providers.base import HTTPProvider, OpenAICompatible
from breakwater.providers.gemini import Gemini
from breakwater.providers.groq import Groq
from breakwater.providers.openrouter import OpenRouter
from breakwater.routing.health import Health, RequestQuota
from breakwater.routing.scorer import Deployment

KINDS: dict[str, type[HTTPProvider]] = {
    "openai_compatible": OpenAICompatible, "groq": Groq, "openrouter": OpenRouter, "gemini": Gemini,
}  # fmt: skip


class Strict(msgspec.Struct, forbid_unknown_fields=True, kw_only=True):
    pass


class ProviderConfig(Strict):
    kind: str
    base_url: str
    api_key_env: str | None = None
    first_byte_timeout: float = 30  # streams: until the first chunk
    answer_timeout: float = 120  # not streamed: until the whole answer, since nothing arrives earlier
    idle_timeout: float = 30


class DeploymentConfig(Strict):
    provider: str
    model: str
    input_price: float  # list price, dollars per million tokens
    output_price: float
    lacks: list[str] = []  # features this model does not have, though its provider's API does
    rpm: int | None = None  # our own cap, shared out between workers


class TracingConfig(Strict):
    endpoint: str | None = None  # OTLP/HTTP, e.g. http://jaeger:4318
    sample_ratio: float = 1.0


class Config(Strict):
    providers: dict[str, ProviderConfig]
    models: dict[str, list[DeploymentConfig]]
    host: str = "0.0.0.0"
    port: int = 8000
    grpc_port: int | None = 8001
    workers: int = 1
    database_url_env: str | None = "DATABASE_URL"  # empty: no key check, no usage log
    cost_weight: float = 0.5
    tenant_concurrency: int = 500  # open requests per tenant and worker, so one cannot use up the worker
    tracing: TracingConfig = msgspec.field(default_factory=TracingConfig)

    @property
    def database_url(self) -> str | None:
        return os.environ[self.database_url_env] if self.database_url_env else None


def load(path: str | Path) -> Config:
    return msgspec.convert(tomllib.loads(Path(path).read_text()), Config)


def build_models(cfg: Config) -> dict[str, list[Deployment]]:
    """Providers whose key is missing are left out, so one absent key does not stop the gateway."""
    providers: dict[str, HTTPProvider] = {}
    for name, p in cfg.providers.items():
        key = os.environ.get(p.api_key_env, "") if p.api_key_env else "none"
        if key:
            providers[name] = KINDS[p.kind](
                name,
                p.base_url,
                key,
                first_byte_timeout=p.first_byte_timeout,
                answer_timeout=p.answer_timeout,
                idle_timeout=p.idle_timeout,
            )
    models: dict[str, list[Deployment]] = {}
    known: dict[tuple[str, str], tuple[int | None, Health]] = {}  # one health per model at a provider,
    # also when it is offered under several public names
    for public, deployments in cfg.models.items():
        for d in deployments:
            if d.provider not in cfg.providers:
                raise ValueError(f"model {public!r} names unknown provider {d.provider!r}")
            if provider := providers.get(d.provider):
                if d.rpm is not None and d.rpm < cfg.workers:
                    raise ValueError(f"{d.provider}/{d.model}: rpm must be at least the number of workers")
                share = d.rpm // cfg.workers if d.rpm is not None else None
                rpm, health = known.setdefault(
                    (d.provider, d.model), (d.rpm, Health(quota=RequestQuota(share)))
                )
                if rpm != d.rpm:
                    raise ValueError(f"{d.provider}/{d.model} is listed with different rpm values")
                models.setdefault(public, []).append(
                    Deployment(
                        provider, d.model, d.input_price, d.output_price,
                        provider.supports - set(d.lacks), health,
                    )
                )  # fmt: skip
    return models
