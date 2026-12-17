"""The connection to the dodi platform: links this bot to a family in the dodi app."""

from .client import Conversation, PlatformClient, PlatformError, State, Voice
from .family import Kid

__all__ = ["Conversation", "Kid", "PlatformClient", "PlatformError", "State", "Voice"]
