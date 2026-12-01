"""Errors every integration raises. Messages are safe to store and show to an admin."""
from __future__ import annotations


class IntegrationError(Exception):
    """A call to an external business system failed. The message holds no secret."""


class IntegrationAuthError(IntegrationError):
    """Token exchange, refresh, or credential check failed. The message never includes a secret."""
