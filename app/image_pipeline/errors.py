"""Errors that belong to one photograph, not the whole batch."""
from __future__ import annotations


class PipelineError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
