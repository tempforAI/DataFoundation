"""Explicit safe phase-one application composition (no external provider)."""

from datafoundation.ai.errors import AiError
from datafoundation.ai.fake.provider import FakeProvider
from datafoundation.ai.gateway import Gateway
from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.config import Settings
from datafoundation.store import Database


def configured_gateway(db: Database, settings: Settings, clock: Clock = SYSTEM_CLOCK) -> Gateway:
    """A non-fake deployment is not silently substituted or contacted.

    The actual external adapters are available for explicitly authorized
    integration; this phase-one assembly only enables the deterministic fake.
    """
    if settings.llm_provider != "fake":
        raise AiError("ai_disabled")
    return Gateway(
        db,
        FakeProvider(),
        clock=clock,
        enabled=bool(settings.ai_enabled),
        concurrency=int(settings.llm_concurrency),
        timeout=min(120, float(settings.llm_timeout_seconds)),
        retries=int(settings.llm_max_retries),
        max_output_tokens=int(settings.llm_max_output_tokens),
    )
