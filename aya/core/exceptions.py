"""Shared Aya exceptions."""

from __future__ import annotations


class AyaError(Exception):
    """Base class for Aya-specific errors."""


class ConfigurationError(AyaError):
    """Raised when configuration is missing or invalid."""


__all__ = ["AyaError", "ConfigurationError"]
