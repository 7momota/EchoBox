from __future__ import annotations

from app.connectors.base import BaseConnector
from app.connectors.wecom import WeComConnector
from app.connectors.wecom_kf import WeComKfConnector
from app.core.config import Settings


class ConnectorRegistry:
    """Manages pluggable ingestion connectors."""

    def __init__(self, settings: Settings) -> None:
        self.wecom = WeComConnector(settings)
        self.wecom_kf = WeComKfConnector(settings)
        self._connectors: dict[str, BaseConnector] = {
            self.wecom.name: self.wecom,
            self.wecom_kf.name: self.wecom_kf,
        }

    def register(self, connector: BaseConnector) -> None:
        self._connectors[connector.name] = connector

    def all_status(self) -> list[dict]:
        return [c.status_info() for c in self._connectors.values()]
