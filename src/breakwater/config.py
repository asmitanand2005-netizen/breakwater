"""Configuration: one TOML file, secrets by environment variable name."""

import os
import re
import tomllib
from pathlib import Path
from typing import Literal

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


class McpServerConfig(Strict):
    """Either a command to run (stdio) or a url (Streamable HTTP)."""

    command: list[str] = []
    env: list[str] = []  # names of environment variables to pass on; no others are
    cwd: str | None = None
    memory_mb: int = 512
    max_restarts: int = 5  # within restart_window seconds, then the server is given up
    restart_window: float = 600
    url: str | None = None
    credential_env: str | None = None  # sent as a bearer token to this server only
    timeout: float = 30
    connect_wait: float = 5

    def __post_init__(self) -> None:
        if bool(self.command) == bool(self.url):
            raise ValueError("an mcp server needs either command or url")


class GuardConfig(Strict):
    """The injection defence. Left out: off, and tools approved with rules are refused."""

    detector_dir: str = ".tools/detector"  # filled by scripts/detector_model.sh
    detector_threshold: float = 0.7  # 1 of 198 short harmless texts is above it, see DECISIONS.md D15
    layers: tuple[Literal["detector", "taint", "arguments"], ...] = ("detector", "taint", "arguments")
    redact_results: tuple[str, ...] = ("SECRET", "CARD", "AADHAAR", "PAN")  # kinds, see guard/pii.py


class McpConfig(Strict):
    resource: str  # this gateway's public MCP address; tokens must be issued for exactly this
    issuer: str
    servers: dict[str, McpServerConfig]
    jwks_url: str  # where to fetch the issuer's keys
    tenant_claim: str = "tenant"
    redis_url_env: str = "REDIS_URL"
    rate: float = 50  # requests per second and tenant, over all replicas
    burst: int = 100
    batch: int = 10
    guard: GuardConfig | None = None
    allowed_origins: list[str] = []  # browser pages that may call the endpoint

    def __post_init__(self) -> None:
        for name in self.servers:
            if not re.fullmatch(r"[a-z0-9_-]+", name):
                raise ValueError(f"mcp server name {name!r}: use a-z, 0-9, _ and - only")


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
    mcp: McpConfig | None = None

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
