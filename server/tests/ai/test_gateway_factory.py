"""Explicit provider composition: no real provider is contacted in these tests."""

from __future__ import annotations

import ipaddress
from typing import Any, cast

import pytest

from datafoundation.ai.context import assemble
from datafoundation.ai.errors import AiError
from datafoundation.ai.fake.provider import FakeProvider
from datafoundation.ai.gateway_factory import configured_gateway, deployment_provider
from datafoundation.ai.provider_http import HttpProvider
from datafoundation.config import Role, Settings, load_settings
from datafoundation.connect.egress import EgressDenied, EgressPolicy
from datafoundation.connect.http.transport import JsonResponse
from datafoundation.store import Database
from tests.support.env import base_env

KEY = "synthetic-fixture-secret-only"


def settings(**values: str) -> Settings:
    return load_settings(base_env(**values), Role.SERVER)


@pytest.mark.security
def test_factory_explicit_nonnetwork_selection_and_protected_hosts() -> None:
    default = configured_gateway(cast(Database, object()), settings())
    assert isinstance(default.provider, FakeProvider)
    disabled = settings(
        DF_LLM_PROVIDER="anthropic",
        DF_LLM_API_KEY=KEY,
        DF_LLM_MODEL="synthetic-model",
        DF_AI_ENABLED="false",
    )
    with pytest.raises(AiError, match="ai_disabled"):
        deployment_provider(disabled)
    configured = settings(
        DF_LLM_PROVIDER="openai_compatible",
        DF_LLM_API_KEY=KEY,
        DF_LLM_MODEL="synthetic-model",
        DF_LLM_BASE_URL="https://model.example.invalid/v1",
    )
    actual = configured_gateway(cast(Database, object()), configured).provider
    assert isinstance(actual, HttpProvider)
    assert actual._endpoint == "https://model.example.invalid/v1/chat/completions"
    assert KEY not in repr(actual)
    public = (ipaddress.ip_address("8.8.8.8"),)
    assert actual._policy.validate("model.example.invalid", 443, public) == public
    for host, port, addresses in (
        ("not-model.example.invalid", 443, public),
        ("zens.example.test", 443, public),
        ("db.invalid", 5432, public),
        ("model.example.invalid", 443, (ipaddress.ip_address("127.0.0.1"),)),
        ("model.example.invalid", 443, (ipaddress.ip_address("169.254.169.254"),)),
        ("model.example.invalid", 443, (ipaddress.ip_address("10.5.2.3"),)),
    ):
        with pytest.raises(EgressDenied):
            actual._policy.validate(host, port, addresses)
    for refused in (
        "http://model.example.invalid/v1",
        "https://zens.example.test",
        "https://df.example.test",
        "https://db.invalid",
    ):
        with pytest.raises(AiError, match="ai_unavailable"):
            deployment_provider(
                settings(
                    DF_LLM_PROVIDER="openai_compatible",
                    DF_LLM_API_KEY=KEY,
                    DF_LLM_MODEL="synthetic-model",
                    DF_LLM_BASE_URL=refused,
                )
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_name", "base", "expected"),
    [
        ("openai_compatible", "https://model.example.invalid/v1", "/v1/chat/completions"),
        ("anthropic", "https://model.example.invalid", "/v1/messages"),
    ],
)
async def test_factory_real_adapters_use_correct_wire_through_synthetic_observer(
    provider_name: str, base: str, expected: str
) -> None:
    opts = dict(DF_LLM_API_KEY=KEY, DF_LLM_MODEL="synthetic-model")
    provider = deployment_provider(
        settings(DF_LLM_PROVIDER=provider_name, DF_LLM_BASE_URL=base, **opts)
    )
    assert isinstance(provider, HttpProvider)
    called = 0

    async def wire(policy: EgressPolicy, method: str, url: str, **kwargs: Any) -> JsonResponse:
        nonlocal called
        called += 1
        assert method == "POST" and url.endswith(expected)
        assert kwargs["limits"].redirects == 0 and policy is provider._policy
        body = kwargs["body"]
        assert body["model"] == "synthetic-model"
        if provider_name == "openai_compatible":
            assert kwargs["headers"]["Authorization"] == "Bearer " + KEY
            assert "max_tokens" not in body
            return JsonResponse(
                200,
                {
                    "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
                (),
                None,
            )
        assert kwargs["headers"]["x-api-key"] == KEY and body["max_tokens"] > 0
        return JsonResponse(
            200,
            {
                "content": [{"type": "text", "text": "{}"}],
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "stop_reason": "end_turn",
            },
            (),
            None,
        )

    provider._wire = wire
    assert called == 0
    result = await provider.complete(assemble("connect.api_spec", ()), {"type": "object"})
    assert called == 1 and result.outcome == "ok" and result.usage_known


def test_anthropic_default_endpoint_without_network() -> None:
    opts = dict(DF_LLM_API_KEY=KEY, DF_LLM_MODEL="synthetic-model")
    default = deployment_provider(settings(DF_LLM_PROVIDER="anthropic", **opts))
    assert isinstance(default, HttpProvider)
    assert default._endpoint == "https://api.anthropic.com/v1/messages"
