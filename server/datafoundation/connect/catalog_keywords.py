"""Deterministic keyword weights over already-visible catalog metadata only."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from math import fsum, log

_HAN = (
    r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    r"\U00020000-\U0002fa1f\U00030000-\U000323af"
)
_PARTS = re.compile(r"[a-z0-9]+|[" + _HAN + r"]+")
_HAN_SPACE = re.compile(r"(?<=[" + _HAN + r"])\s+(?=[" + _HAN + r"])")


def _tokens(
    values: Sequence[str], *, wanted: frozenset[str] | None = None, han_characters: bool = False
) -> frozenset[str]:
    tokens: set[str] = set()

    def keep(term: str) -> None:
        if wanted is None or term in wanted:
            tokens.add(term)

    for value in values:
        text = _HAN_SPACE.sub("", unicodedata.normalize("NFKC", value).casefold())
        for match in _PARTS.finditer(text):
            part = match.group()
            if part[0].isascii() or len(part) == 1:
                keep(part)
            else:
                for index in range(len(part) - 1):
                    keep(part[index : index + 2])
                if han_characters:
                    for character in part:
                        keep(character)
    return frozenset(tokens)


def keyword_scores(query: str, documents: Sequence[tuple[str, str, str]]) -> list[float]:
    """Score each supplied visible record; never fetch or combine other fields.

    Each record contributes at most once to each document frequency. The
    denominator includes unmatched query terms. Single-Han queries match a
    character anywhere inside a field; longer Han runs use adjacent pairs.
    """
    query_terms = sorted(_tokens((query,)))
    if not query_terms:
        empty = not any(
            character.isalnum() for character in unicodedata.normalize("NFKC", query).casefold()
        )
        return [1.0 if empty else 0.0 for _ in documents]
    wanted = frozenset(query_terms)
    single_han = any(len(term) == 1 and not term.isascii() for term in wanted)
    document_terms = [
        _tokens(fields, wanted=wanted, han_characters=single_han) for fields in documents
    ]
    count = len(document_terms)
    frequencies = {term: sum(term in tokens for tokens in document_terms) for term in query_terms}
    weights = {term: log((count + 1) / (frequencies[term] + 1)) + 1.0 for term in query_terms}
    denominator = fsum(weights[term] for term in query_terms)
    return [
        fsum(weights[term] for term in query_terms if term in tokens) / denominator
        for tokens in document_terms
    ]
