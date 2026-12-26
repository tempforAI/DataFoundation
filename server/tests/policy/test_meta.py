from dataclasses import replace

import pytest

from datafoundation.policy.decision import Grant, PolicyError
from datafoundation.policy.meta import (
    MetaDenied,
    authorize_grant_change,
    validate_literal_filter,
    validate_shape,
)
from tests.policy.test_decision import DS, NOW, A, B, D, P, T, U, grant

FEATURE = frozenset({"df.policy.manage"})
OTHER = grant(subject_type="member", subject_ref=str(D), channels=frozenset({"sql"}))


def authorize(own: tuple[Grant, ...], after: Grant | None, before: Grant | None = None) -> None:
    authorize_grant_change(P, FEATURE, own, {D: DS}, NOW, before=before, after=after)


def test_metapolicy_basic() -> None:
    broad = grant(column_default="visible")
    authorize((broad,), OTHER)
    with pytest.raises(MetaDenied, match="self_grant_forbidden"):
        authorize((broad,), replace(OTHER, subject_ref=str(U)))
    with pytest.raises(MetaDenied, match="self_grant_forbidden"):
        authorize((broad,), None, before=replace(OTHER, subject_ref=str(U)))
    with pytest.raises(MetaDenied, match="action"):
        authorize((), OTHER)
    row = grant(row_filter={"col": str(A), "op": "eq", "value": "east"})
    with pytest.raises(MetaDenied, match="rows"):
        authorize((row,), OTHER)
    with pytest.raises(MetaDenied, match="column"):
        authorize((grant(),), replace(OTHER, column_rules={str(B): "visible"}))
    authorize((), None, before=OTHER)
    authorize(
        (), replace(OTHER, row_filter={"col": str(A), "op": "eq", "value": "east"}), before=OTHER
    )
    with pytest.raises(MetaDenied):
        authorize_grant_change(P, frozenset(), (broad,), {D: DS}, NOW, before=None, after=OTHER)
    authorize_grant_change(
        replace(P, account_role="owner"),
        FEATURE,
        (),
        {D: DS},
        NOW,
        before=None,
        after=replace(OTHER, subject_ref=str(U)),
    )


def test_generic_and_source() -> None:
    generic = replace(OTHER, resource_type="space", resource_ref="raw")
    with pytest.raises(MetaDenied, match="resource"):
        authorize((grant(),), generic)
    authorize((grant(resource_type="all", resource_ref=None),), generic)
    source = replace(OTHER, resource_type="source", actions=frozenset({"manage"}))
    with pytest.raises(MetaDenied):
        authorize((grant(resource_type="all", resource_ref=None),), source)
    authorize((grant(resource_type="source", actions=frozenset({"manage"})),), source)
    with pytest.raises(MetaDenied):
        authorize((grant(),), replace(OTHER, subject_type="app", channels=None))


def test_validated_shape() -> None:
    assert validate_shape(OTHER, DS).actions == {"discover", "query"}
    invalid = [
        replace(OTHER, subject_ref=None),
        replace(OTHER, subject_type="role", subject_ref="external"),
        replace(OTHER, resource_type="unknown"),
        replace(OTHER, resource_type="source"),
        replace(OTHER, row_filter={"not": None}, resource_type="space", resource_ref="raw"),
        replace(OTHER, column_rules={str(A): "hidden"}, resource_type="all", resource_ref=None),
        replace(OTHER, column_default="unknown"),
        replace(OTHER, channels=frozenset({"open_api"})),
        replace(OTHER, valid_from=NOW, valid_until=NOW),
        replace(OTHER, resource_ref=str(T)),
        replace(OTHER, column_rules={str(T): "hidden"}),
        replace(OTHER, column_rules={str(A): "unknown"}),
        replace(OTHER, actions=frozenset({"write"})),
    ]
    for item in invalid:
        with pytest.raises(PolicyError):
            validate_shape(item, replace(DS, kind="federated"))
    validate_literal_filter(OTHER, DS, P, NOW)
    validate_literal_filter(
        replace(OTHER, row_filter={"col": str(A), "op": "eq", "value": "east"}), DS, P, NOW
    )
    with pytest.raises(PolicyError):
        validate_literal_filter(
            replace(OTHER, row_filter={"col": str(A), "op": "eq", "value": {"var": "$user.id"}}),
            DS,
            P,
            NOW,
        )
