from dataclasses import replace
from uuid import uuid4

import pytest

from datafoundation.policy.decision import PolicyError, VisibleSet
from datafoundation.policy.model_guard import (
    authorize_model_inputs,
    authorize_sensitivity_change,
    lineage_sensitivity,
    registration_sensitivity,
)
from tests.policy.test_decision import DS, NOW, A, B, C, D, P, grant

FEATURES = frozenset({"df.dataset.manage", "df.policy.manage"})


def test_registration_and_lineage() -> None:
    assert registration_sensitivity("text", refresh=True).sensitivity == "masked"
    assert registration_sensitivity("text", refresh=True).pending
    assert registration_sensitivity("id_card", refresh=True).sensitivity == "secret"
    assert registration_sensitivity("email", refresh=False).sensitivity == "masked"
    assert registration_sensitivity(None, refresh=False).sensitivity == "internal"
    assert registration_sensitivity("text", refresh=False).sensitivity == "public"
    assert lineage_sensitivity(DS.columns).sensitivity == "secret"
    assert lineage_sensitivity(DS.columns[:2]).sensitivity == "masked"
    assert lineage_sensitivity(()).sensitivity == "internal"
    with pytest.raises(PolicyError):
        lineage_sensitivity((replace(DS.columns[0], removed=True),))


def test_sensitivity_downgrade() -> None:
    broad = grant(column_default="visible")
    authorize_sensitivity_change(P, FEATURES, DS, B, "internal", (broad,), NOW)
    authorize_sensitivity_change(P, FEATURES, DS, A, "secret", (), NOW)
    with pytest.raises(PolicyError, match="grant_exceeds_own"):
        authorize_sensitivity_change(P, FEATURES, DS, B, "internal", (grant(),), NOW)
    with pytest.raises(PolicyError, match="grant_exceeds_own"):
        authorize_sensitivity_change(
            P, frozenset({"df.dataset.manage"}), DS, B, "internal", (broad,), NOW
        )
    with pytest.raises(PolicyError, match="permission_denied"):
        authorize_sensitivity_change(P, frozenset(), DS, B, "secret", (), NOW)
    owner = replace(P, account_role="owner")
    authorize_sensitivity_change(owner, FEATURES, DS, C, "masked", (), NOW)
    secret = replace(DS, columns=(*DS.columns[:2], replace(DS.columns[2], semantic_type="bank")))
    with pytest.raises(PolicyError, match="validation_failed"):
        authorize_sensitivity_change(owner, FEATURES, secret, C, "masked", (), NOW)
    with pytest.raises(PolicyError, match="validation_failed"):
        authorize_sensitivity_change(P, FEATURES, DS, uuid4(), "public", (), NOW)


def test_model_requires_unlimited_current_owner_and_visible_columns() -> None:
    refs = {D: frozenset({A, B})}
    broad = grant(column_default="visible")
    authorize_model_inputs(P, {D: DS}, refs, (broad,), NOW)
    with pytest.raises(PolicyError, match="model_source_forbidden"):
        authorize_model_inputs(P, {D: DS}, refs, (grant(),), NOW)
    row = grant(column_default="visible", row_filter={"col": str(A), "op": "eq", "value": "east"})
    with pytest.raises(PolicyError, match="model_source_forbidden"):
        authorize_model_inputs(P, {D: DS}, refs, (row,), NOW)
    inherit = grant(
        column_default="visible",
        row_filter={"inherit_object": {"object": "item", "match": "identity", "columns": [str(A)]}},
    )
    with pytest.raises(PolicyError, match="model_source_forbidden"):
        authorize_model_inputs(
            P,
            {D: DS},
            refs,
            (inherit,),
            NOW,
            visible={D: {("item", "identity"): VisibleSet(True, ())}},
        )
    with pytest.raises(PolicyError, match="model_source_forbidden"):
        authorize_model_inputs(P, {}, refs, (broad,), NOW)
    with pytest.raises(PolicyError, match="model_source_forbidden"):
        authorize_model_inputs(replace(P, kind="system"), {D: DS}, refs, (broad,), NOW)
    authorize_model_inputs(replace(P, account_role="owner"), {D: DS}, refs, (), NOW)
