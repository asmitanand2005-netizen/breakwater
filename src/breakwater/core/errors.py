"""Every failure becomes one GatewayError. Upstream failures carry one of four classes."""

import enum


class Kind(enum.Enum):
    RETRYABLE = "retryable"  # 5xx, timeouts, broken connections: another try may work
    RATE_LIMITED = "rate_limited"  # 429: this provider is over quota for a while
    CLIENT_ERROR = "client_error"  # the request itself is wrong: no provider will take it
    FATAL = "fatal"  # our key or model name is wrong there: never retry on that provider


class GatewayError(Exception):
    def __init__(self, status: int, code: str, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.retry_after = status, code, message, retry_after


class UpstreamError(GatewayError):
    """status is what our caller sees; upstream_status is what the provider sent (None: no reply)."""

    def __init__(
        self, kind: Kind, message: str, *, status: int = 502, code: str = "upstream_error",
        retry_after: float | None = None, upstream_status: int | None = None,
        only_this_tenant: bool = False,
    ) -> None:  # fmt: skip
        super().__init__(status, code, message, retry_after)
        self.kind, self.upstream_status = kind, upstream_status
        # Perhaps the request's doing (a very long answer, a flagged prompt), so one tenant's
        # must not count against the provider for everybody. See Permit.suspect.
        self.only_this_tenant = only_this_tenant


def bad_request(message: str, code: str = "invalid_request_error") -> GatewayError:
    return GatewayError(400, code, message)
