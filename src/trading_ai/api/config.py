"""
trading_ai.api.config
=====================
Settings and safety checks for the private API.
"""

from __future__ import annotations

import ipaddress
import os
import secrets
from dataclasses import dataclass, field

# Networks a phone may connect from.
#   loopback       — `tailscale serve` proxies HTTPS to 127.0.0.1, so the
#                    API sees every phone request as coming from loopback
#   100.64.0.0/10  — Tailscale IPv4 range (CGNAT block Tailscale assigns)
#   fd7a:115c:a1e0::/48 — Tailscale IPv6 range
DEFAULT_ALLOWED_NETWORKS: tuple[str, ...] = (
    "127.0.0.0/8",
    "::1/128",
    "100.64.0.0/10",
    "fd7a:115c:a1e0::/48",
)

MIN_TOKEN_LENGTH = 32
TOKEN_ENV_VAR = "TRADING_API_TOKEN"
CONTROL_TOKEN_ENV_VAR = "TRADING_API_CONTROL_TOKEN"
FUNDING_TOKEN_ENV_VAR = "TRADING_API_FUNDING_TOKEN"


class ApiConfigError(ValueError):
    """Raised when the API would start in an unsafe configuration."""


def generate_token() -> str:
    """Return a new random bearer token (43 URL-safe characters)."""
    return secrets.token_urlsafe(32)


@dataclass(frozen=True)
class ApiSettings:
    """
    token          — read-only token the phone app uses for every GET.
    control_token  — separate token for pause/resume. If unset, the control
                     endpoints are switched off, so a leaked read token can
                     never change how the engine behaves.
    funding_token  — separate token for deposit/withdraw requests. If unset,
                     money can't be moved from the phone at all.
    """
    token: str
    control_token: str | None = None
    funding_token: str | None = None
    host: str = "127.0.0.1"
    port: int = 8765
    allowed_networks: tuple[str, ...] = DEFAULT_ALLOWED_NETWORKS
    # Escape hatch for unusual setups (e.g. Docker port mapping). Off by default.
    allow_any_bind_host: bool = False
    _networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = field(
        init=False, repr=False, compare=False, default=()
    )

    def __post_init__(self) -> None:
        if len(self.token) < MIN_TOKEN_LENGTH:
            raise ApiConfigError(
                f"{TOKEN_ENV_VAR} must be at least {MIN_TOKEN_LENGTH} characters. "
                "Generate one with: trading-ai mobile-token"
            )
        if self.control_token is not None:
            if len(self.control_token) < MIN_TOKEN_LENGTH:
                raise ApiConfigError(
                    f"{CONTROL_TOKEN_ENV_VAR} must be at least {MIN_TOKEN_LENGTH} characters."
                )
            if secrets.compare_digest(self.control_token, self.token):
                raise ApiConfigError(
                    f"{CONTROL_TOKEN_ENV_VAR} must be different from {TOKEN_ENV_VAR}."
                )
        if self.funding_token is not None:
            if len(self.funding_token) < MIN_TOKEN_LENGTH:
                raise ApiConfigError(
                    f"{FUNDING_TOKEN_ENV_VAR} must be at least {MIN_TOKEN_LENGTH} characters."
                )
            others = [self.token] + ([self.control_token] if self.control_token else [])
            if any(secrets.compare_digest(self.funding_token, o) for o in others):
                raise ApiConfigError(
                    f"{FUNDING_TOKEN_ENV_VAR} must be different from the read and control tokens."
                )
        nets = tuple(ipaddress.ip_network(n, strict=False) for n in self.allowed_networks)
        object.__setattr__(self, "_networks", nets)
        if not self.allow_any_bind_host and not self._bind_host_is_private():
            raise ApiConfigError(
                f"Refusing to bind the API to {self.host!r}: it is not loopback or a "
                "Tailscale address, so it could be reachable from the internet or your "
                "local Wi-Fi. Use 127.0.0.1 with `tailscale serve`, or your machine's "
                "100.x Tailscale IP."
            )

    # ── helpers ─────────────────────────────────────────────

    def _bind_host_is_private(self) -> bool:
        if self.host == "localhost":
            return True
        try:
            addr = ipaddress.ip_address(self.host)
        except ValueError:
            return False  # hostnames other than localhost can't be checked
        if addr.is_unspecified:  # 0.0.0.0 / :: listen on every interface
            return False
        return self.client_allowed(str(addr))

    def client_allowed(self, client_ip: str | None) -> bool:
        if not client_ip:
            return False
        try:
            addr = ipaddress.ip_address(client_ip)
        except ValueError:
            return False
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        return any(addr in net for net in self._networks)

    @classmethod
    def from_env(cls, host: str | None = None, port: int | None = None,
                 allow_any_bind_host: bool = False) -> ApiSettings:
        token = os.environ.get(TOKEN_ENV_VAR, "")
        if not token:
            raise ApiConfigError(
                f"{TOKEN_ENV_VAR} is not set. Generate one with `trading-ai mobile-token` "
                "and put it in your .env file."
            )
        return cls(
            token=token,
            control_token=os.environ.get(CONTROL_TOKEN_ENV_VAR) or None,
            funding_token=os.environ.get(FUNDING_TOKEN_ENV_VAR) or None,
            host=host or os.environ.get("TRADING_API_HOST", "127.0.0.1"),
            port=port or int(os.environ.get("TRADING_API_PORT", "8765")),
            allow_any_bind_host=allow_any_bind_host,
        )
