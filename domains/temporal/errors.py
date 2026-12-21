"""Temporal domain rule errors."""

from ...core.errors import ContextStateError


class TemporalRuleError(ContextStateError, ValueError):
    """Raised when a Temporal rule cannot be evaluated safely."""
