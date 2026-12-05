"""Errors for the Python Tool pack SDK port."""

from __future__ import annotations


class ToolPackError(Exception):
    """Base error for Tool pack client calls."""


class ToolPackAuthError(ToolPackError):
    """Authentication / authorization failed (401/403)."""


class ToolPackNotFoundError(ToolPackError):
    """Endpoint, session or location was not found (404)."""


class ToolPackTimeoutError(ToolPackError):
    """A task or request exceeded its deadline."""


__all__ = [
    "ToolPackAuthError",
    "ToolPackError",
    "ToolPackNotFoundError",
    "ToolPackTimeoutError",
]
