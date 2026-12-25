"""Pure candidate comparison for a future independently issued mirror proof.

The current MirrorRead carries an observed digest, not the full document and
not an authorization proof. An ordinary open ontology response can be trimmed
to the caller; an ontology.manage response can be untrimmed while record
fields remain restricted. The existing public visible endpoint describes a
member, not a service account. Thus metadata equality and complete returned
rows are necessary observations, never sufficient authority.

This module has no issuer of ApprovedProjection, no authenticated owner
fetcher and no route, token, persistence, cursor advancement or mirror
publication. Its input from a supposed authority is deliberately UNVERIFIED.
A future legitimate owner/ontology.manage authenticated observation, current
SA field/scope evidence, pair/org/lease rechecks and same-document handoff are
required before an actual proof issuer can exist.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from datafoundation.bridge.client import BridgeError
from datafoundation.bridge.mirror_source import MirrorRead, _ontology


class ProjectionReviewUnavailable(ValueError):
    def __init__(self) -> None:
        super().__init__("mirror_projection_review_unavailable")


@dataclass(frozen=True)
class AuthorityCandidate:
    """Independent candidate metadata; its actor and scope are NOT verified here.

    A future trusted bridge must observe the source through an already granted
    authenticated ontology.manage path, not through a user-supplied role flag
    or a copy of the service account's trimmed response. No such current path
    or authority issuer is implemented by this class.
    """

    tenant: UUID
    actor: UUID
    org_authz_version: int
    response: dict[str, object] = field(repr=False)


@dataclass(frozen=True)
class ProjectionComparison:
    """Only equality of candidate metadata plus returned page row shape.

    The type has no conversion to ApprovedProjection. The approval remains
    false even on exact matching documents and full returned-row shapes.
    """

    tenant: UUID
    mirror: UUID
    object_key: str
    ontology_seq: int
    org_authz_version: int
    observed_doc_digest: bytes = field(repr=False)
    candidate_doc_digest: bytes = field(repr=False)
    selected_object_digest: bytes = field(repr=False)
    properties: frozenset[str] = field(repr=False)
    returned_upserts: int
    returned_row_shape_complete: bool
    approval_issued: Literal[False] = field(default=False, init=False)
    blocker: Literal["authority_and_service_projection_not_verified"] = field(
        default="authority_and_service_projection_not_verified", init=False
    )


def _document(response: dict[str, object], object_key: str) -> tuple[dict[str, object], bytes]:
    doc = response.get("doc")
    if type(doc) is not dict or type(doc.get("object_types")) is not list:
        raise ProjectionReviewUnavailable()
    selected = [
        item for item in doc["object_types"] if type(item) is dict and item.get("key") == object_key
    ]
    if len(selected) != 1:
        raise ProjectionReviewUnavailable()
    try:
        canonical = json.dumps(
            selected[0],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise ProjectionReviewUnavailable() from None
    if len(canonical) > 1024 * 1024:
        raise ProjectionReviewUnavailable()
    return selected[0], hashlib.sha256(canonical).digest()


def compare_projection_candidate(
    read: MirrorRead,
    *,
    observed_ontology: dict[str, object],
    independent_candidate: AuthorityCandidate,
) -> ProjectionComparison:
    """Check published-seq candidate consistency without minting authority.

    The observed raw doc would have to be captured during the actual
    reader's before/after check, or independently obtained through a
    legitimately authorized read and matched to its digest. Current MirrorRead
    does not expose it, so this helper has no production caller. The separate
    candidate can carry an untrimmed doc with other objects removed from the
    SA projection: only the exact selected object definition is compared,
    but both full document digests are retained. No scope/credential is
    requested or inferred by this function.
    """
    if (
        type(read) is not MirrorRead
        or type(independent_candidate) is not AuthorityCandidate
        or type(observed_ontology) is not dict
        or type(independent_candidate.response) is not dict
        or not isinstance(independent_candidate.tenant, UUID)
        or independent_candidate.tenant != read.tenant
        or not isinstance(independent_candidate.actor, UUID)
        or independent_candidate.actor.int == 0
        or type(independent_candidate.org_authz_version) is not int
        or not 0 <= independent_candidate.org_authz_version < 2**63
        or independent_candidate.org_authz_version != read.org_authz_version
        or type(read.ontology_seq) is not int
        or read.ontology_seq < 1
        or type(read.projection_digest) is not bytes
        or len(read.projection_digest) != 32
    ):
        raise ProjectionReviewUnavailable()
    try:
        observed = _ontology(observed_ontology, read.object_key)
        candidate = _ontology(independent_candidate.response, read.object_key)
    except BridgeError:
        raise ProjectionReviewUnavailable() from None
    if (
        observed.seq != read.ontology_seq
        or candidate.seq != read.ontology_seq
        or observed.digest != read.projection_digest
        or not observed.properties
        or observed.properties != candidate.properties
    ):
        raise ProjectionReviewUnavailable()
    obj, obj_digest = _document(observed_ontology, read.object_key)
    candidate_obj, candidate_obj_digest = _document(independent_candidate.response, read.object_key)
    if obj_digest != candidate_obj_digest or obj != candidate_obj:
        raise ProjectionReviewUnavailable()
    # Completeness of the actual returned upserts is a read observation, not
    # proof of the SA's effective field/row permission or unobserved records.
    # Delete-only / empty pages prove no row shape at all.
    upserts = tuple(change for change in read.page.items if change.op == "upsert")
    complete = bool(upserts)
    for change in upserts:
        data = change.record.get("data") if change.record is not None else None
        if (
            type(data) is not dict
            or change.missing_properties
            or frozenset(data) != observed.properties
        ):
            complete = False
            break
    return ProjectionComparison(
        read.tenant,
        read.mirror,
        read.object_key,
        read.ontology_seq,
        read.org_authz_version,
        observed.digest,
        candidate.digest,
        obj_digest,
        observed.properties,
        len(upserts),
        complete,
    )
