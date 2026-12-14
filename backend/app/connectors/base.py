from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class BaseConnector(ABC):
    """Abstract base class for pluggable chat/message ingestion connectors.

    Future community connectors (e.g. NapCatQQ, Telegram Bot, Feishu, Slack)
    can implement this interface and register themselves in connectors/registry.py.
    """

    name: str = "base"

    @abstractmethod
    def is_enabled(self) -> bool:
        """Return True when required configuration credentials are present."""

    async def start(self) -> None:
        """Optional lifecycle hook called on FastAPI startup."""

    async def stop(self) -> None:
        """Optional lifecycle hook called on FastAPI shutdown."""

    def status_info(self) -> dict[str, Any]:
        return {"name": self.name, "enabled": self.is_enabled()}
