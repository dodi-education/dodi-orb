"""Connection to dodi-hub, the local service that links this bot to a family."""

from .client import HubClient, HubError

__all__ = ["HubClient", "HubError"]
