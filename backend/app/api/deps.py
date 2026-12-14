from __future__ import annotations

from dataclasses import dataclass

from fastapi import Request

from app.connectors.registry import ConnectorRegistry
from app.core.config import Settings
from app.core.crypto import CryptoManager
from app.core.db import Database
from app.core.events import EventBus
from app.parsers.registry import ParserRegistry
from app.services.backup_service import BackupService
from app.services.collection_service import CollectionService
from app.services.digest_service import DigestService
from app.services.inquiry_service import InquiryService
from app.services.intelligence_service import IntelligenceService
from app.services.item_service import ItemService
from app.services.llm_service import LLMService
from app.services.queue_worker import QueueWorker
from app.services.radar_service import RadarService
from app.services.settings_service import SettingsService
from app.services.study_service import StudyService
from app.services.todo_service import TodoService
from app.services.token_usage_service import TokenUsageService


@dataclass
class AppContainer:
    settings: Settings
    db: Database
    crypto: CryptoManager
    event_bus: EventBus
    connectors: ConnectorRegistry
    parser_registry: ParserRegistry
    settings_service: SettingsService
    usage_service: TokenUsageService
    backup_service: BackupService
    llm_service: LLMService
    queue_worker: QueueWorker
    item_service: ItemService
    collection_service: CollectionService
    todo_service: TodoService
    study_service: StudyService
    inquiries: InquiryService
    digest_service: DigestService
    intelligence_service: IntelligenceService
    radar_service: RadarService


def get_container(request: Request) -> AppContainer:
    return request.app.state.container
