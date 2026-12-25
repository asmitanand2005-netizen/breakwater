"""Pick a deployment: filter, then lowest of w * cost + (1 - w) * p95 TTFT, both normalised."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from breakwater.providers.base import Provider
from breakwater.routing.health import Health

DEFAULT_OUTPUT_TOKENS = 256


@dataclass
class Deployment:
    provider: Provider
    model: str  # the provider's own name for it
    input_price: float  # list price, dollars per million tokens
    output_price: float
    features: frozenset[str] = frozenset()
    health: Health = field(default_factory=Health)

    @property
    def name(self) -> str:
        return f"{self.provider.name}/{self.model}"

    def cost(self, tokens_in: int, tokens_out: int) -> float:
        return (tokens_in * self.input_price + tokens_out * self.output_price) / 1e6


def scores(candidates: Sequence[Deployment], tokens_in: int, tokens_out: int, weight: float) -> list[float]:
    costs = [d.cost(tokens_in, tokens_out) for d in candidates]
    known = [d.health.ttft.value() for d in candidates]
    # No recent sample: assume it is as fast as the best one, so it gets traffic and a sample.
    best = min((t for t in known if t is not None), default=0.0)
    ttfts = [best if t is None else t for t in known]
    top_cost, top_ttft = max(costs) or 1.0, max(ttfts) or 1.0
    return [weight * c / top_cost + (1 - weight) * t / top_ttft for c, t in zip(costs, ttfts, strict=True)]


def choose(
    deployments: Iterable[Deployment], needs: frozenset[str], tokens_in: int, tokens_out: int | None,
    weight: float, now: float, exclude: set[str], last_resort: bool = False,
) -> Deployment | None:  # fmt: skip
    usable = [
        d
        for d in deployments
        if needs <= d.features and d.name not in exclude and d.health.usable(now, last_resort)
    ]
    if not usable:
        return None
    if len(usable) == 1:
        return usable[0]
    ranked = scores(usable, tokens_in, tokens_out or DEFAULT_OUTPUT_TOKENS, weight)
    # On a tie the unmeasured one goes first, or it would never get its first sample.
    return usable[
        min(range(len(usable)), key=lambda i: (ranked[i], usable[i].health.ttft.value() is not None))
    ]
