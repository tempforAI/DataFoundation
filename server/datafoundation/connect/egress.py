"""Resolve once, reject mixed DNS answers, and return only approved pinned IPs."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from datafoundation.config import Settings

from .source import Mode, normalize_host

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
_METADATA = frozenset(
    ipaddress.ip_address(value) for value in ("169.254.169.254", "fd00:ec2::254", "100.100.100.200")
)


class EgressDenied(RuntimeError):
    def __init__(self, category: str, reason: str) -> None:
        super().__init__(f"{category}: {reason}")
        self.category = category
        self.reason = reason


def canonical(ip: IPAddress) -> IPAddress:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in _NAT64:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


@dataclass(frozen=True)
class Rule:
    host: str | None = None
    network: IPNetwork | None = None

    @classmethod
    def parse(cls, value: str) -> Rule:
        try:
            return cls(network=ipaddress.ip_network(value, strict=False))
        except ValueError:
            return cls(host=normalize_host(value))

    def matches(self, host: str, ip: IPAddress) -> bool:
        return self.host == host or (
            self.network is not None and ip.version == self.network.version and ip in self.network
        )


@dataclass(frozen=True)
class EgressPolicy:
    mode: Mode
    allow: tuple[Rule, ...] = ()
    restrict: tuple[Rule, ...] = ()
    protected_endpoints: tuple[tuple[str, int], ...] = ()
    own_ports: frozenset[int] = frozenset({8700})

    def __post_init__(self) -> None:
        if self.mode not in ("single", "saas"):
            raise ValueError("invalid egress deployment mode")

    def validate(
        self,
        host: str,
        port: int,
        addresses: tuple[IPAddress, ...],
        *,
        protected_ips: frozenset[IPAddress] = frozenset(),
    ) -> tuple[IPAddress, ...]:
        name = normalize_host(host)
        if type(port) is not int or not 1 <= port <= 65535:
            raise EgressDenied("egress_blocked", "invalid port")
        if port in self.own_ports or (name, port) in self.protected_endpoints:
            raise EgressDenied("egress_blocked", "own service")
        if not addresses:
            raise EgressDenied("dns_failed", "no addresses")
        result = tuple(dict.fromkeys(canonical(ip) for ip in addresses))
        for ip in result:
            if (
                ip in _METADATA
                or ip in protected_ips
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_unspecified
                or ip.is_multicast
                or (
                    isinstance(ip, ipaddress.IPv6Address)
                    and (
                        ip.scope_id is not None or ip.sixtofour is not None or ip.teredo is not None
                    )
                )
                or (
                    isinstance(ip, ipaddress.IPv4Address)
                    and ip in ipaddress.ip_network("0.0.0.0/8")
                )
            ):
                raise EgressDenied("egress_blocked", "protected address")
            if self.restrict and not any(rule.matches(name, ip) for rule in self.restrict):
                raise EgressDenied("egress_blocked", "tenant restriction")
            approved = any(rule.matches(name, ip) for rule in self.allow)
            # is_global alone is insufficient: multicast may report global.
            if not approved and (not ip.is_global or ip.is_reserved):
                raise EgressDenied("egress_blocked", "restricted address")
        return result


@dataclass(frozen=True)
class PinnedTarget:
    host: str
    ip: IPAddress
    port: int


async def _resolve(host: str, port: int) -> tuple[IPAddress, ...]:
    try:
        return (ipaddress.ip_address(host),)
    except ValueError:
        pass
    try:
        rows = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(
                host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM
            ),
            timeout=3,
        )
        result = tuple(ipaddress.ip_address(str(row[4][0])) for row in rows)
        if not result:
            raise EgressDenied("dns_failed", "no addresses")
        return result
    except (OSError, TimeoutError, ValueError):
        raise EgressDenied("dns_failed", "resolution failed") from None


def policy_from_settings(
    settings: Settings,
    *,
    platform_allow: tuple[Rule, ...] = (),
    platform_restrict: tuple[Rule, ...] = (),
) -> EgressPolicy:
    """Build policy only from deployment settings and active platform rules.

    Protect both metadata DSNs, including aliases resolving to the same IP.
    Refuse address-overriding DSN query options instead of guessing targets.
    """
    try:
        configured_mode = settings.deploy_mode
        if configured_mode not in ("single", "saas"):
            raise ValueError("invalid mode")
        mode: Mode = "single" if configured_mode == "single" else "saas"
        endpoints: list[tuple[str, int]] = []
        for secret in (settings.db_url, settings.db_admin_url):
            url = urlsplit(secret.reveal())
            options = parse_qs(url.query, keep_blank_values=True)
            if not url.hostname or set(options) & {"host", "hostaddr", "port", "service"}:
                raise ValueError("ambiguous metadata endpoint")
            endpoints.append((normalize_host(url.hostname), url.port or 5432))
        deployment_allow = (
            tuple(Rule.parse(value) for value in settings.egress_allow) if mode == "single" else ()
        )
        return EgressPolicy(
            mode,
            deployment_allow + platform_allow,
            platform_restrict,
            tuple(dict.fromkeys(endpoints)),
        )
    except Exception:
        raise EgressDenied("egress_blocked", "protected configuration unavailable") from None


async def pin_target(policy: EgressPolicy, host: str, port: int) -> PinnedTarget:
    name = normalize_host(host)
    if port in policy.own_ports or (name, port) in policy.protected_endpoints:
        raise EgressDenied("egress_blocked", "own service")
    protected: set[IPAddress] = set()
    for protected_host, protected_port in policy.protected_endpoints:
        if port == protected_port:
            protected.update(canonical(ip) for ip in await _resolve(protected_host, protected_port))
    addresses = policy.validate(
        name, port, await _resolve(name, port), protected_ips=frozenset(protected)
    )
    return PinnedTarget(name, addresses[0], port)
