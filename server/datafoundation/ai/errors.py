"""Sanitized AI failure codes; never include prompts, provider responses or keys."""

from __future__ import annotations


class AiError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)
