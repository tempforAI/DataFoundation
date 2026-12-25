"""Compose a provider only from explicit deployment configuration.

Construction performs no DNS, HTTP call, model probe or paid request. The
authenticated gateway remains the only path to call a real configured provider.
"""

from __future__ import annotations

from dataclasses import replace

from datafoundation.ai.errors import AiError
from datafoundation.ai.fake.provider import FakeProvider
from datafoundation.ai.gateway import Gateway, Provider
from datafoundation.ai.provider_http import HttpProvider
from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.config import Secret, Settings
from datafoundation.connect.egress import EgressDenied, Rule, policy_from_settings
from datafoundation.connect.http.transport import HttpFailure, checked_url
from datafoundation.connect.source import normalize_host
from datafoundation.store import Database


def deployment_provider(settings: Settings) -> Provider:
    name = settings.llm_provider
    if name == "fake":
        return FakeProvider()
    if name not in {"openai_compatible", "anthropic"} or not settings.ai_enabled:
        raise AiError("ai_disabled")
    base = settings.llm_base_url
    if not base and name == "anthropic":
        base = "https://api.anthropic.com"
    key = settings.llm_api_key
    model = settings.llm_model
    if not isinstance(base, str) or not isinstance(key, Secret) or not isinstance(model, str):
        raise AiError("ai_unavailable")
    try:
        url = checked_url(base)
        if url.scheme != "https" or url.query:
            # Do not transmit a model API key over an unverified cleartext
            # connection. The on-prem HTTP option remains unapproved.
            raise ValueError
        host = normalize_host(url.host)
        policy = policy_from_settings(settings, platform_restrict=(Rule(host=host),))
        # The main program and the application's own endpoint are not model
        # providers even if a deployment mistakenly configures their host.
        protected = [(normalize_host(h), port) for h, port in settings.service_egress_denials()]
        if any(host == h for h, _ in protected):
            raise ValueError
        policy = replace(
            policy,
            protected_endpoints=tuple(dict.fromkeys((*policy.protected_endpoints, *protected))),
        )
        # Exclude every meta DB alias immediately; pin_target also protects
        # their resolved addresses and rechecks DNS on every actual request.
        if any(host == h for h, _ in policy.protected_endpoints):
            raise ValueError
    except (HttpFailure, EgressDenied, TypeError, ValueError):
        raise AiError("ai_unavailable") from None
    return HttpProvider(
        name,
        model,
        base,
        key,
        policy,
        timeout=min(120, float(settings.llm_timeout_seconds)),
    )


def configured_gateway(db: Database, settings: Settings, clock: Clock = SYSTEM_CLOCK) -> Gateway:
    """Select the configured provider without calling it or silently replacing it."""

    return Gateway(
        db,
        deployment_provider(settings),
        clock=clock,
        enabled=bool(settings.ai_enabled),
        concurrency=int(settings.llm_concurrency),
        timeout=min(120, float(settings.llm_timeout_seconds)),
        retries=int(settings.llm_max_retries),
        max_output_tokens=int(settings.llm_max_output_tokens),
    )
