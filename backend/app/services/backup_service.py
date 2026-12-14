from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.config import Settings
from app.core.tz import get_local_tz as _get_local_tz

logger = logging.getLogger(__name__)


class BackupService:
    """Online WAL-safe SQLite database backup manager with atomic snapshot & retention pruning."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = asyncio.Lock()

    @property
    def backup_dir(self) -> Path:
        d = self.settings.data_path / "backups"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _run_sqlite_backup_sync(self, dest_path: Path) -> None:
        tmp_path = dest_path.with_suffix(".db.tmp")
        src: sqlite3.Connection | None = None
        dst: sqlite3.Connection | None = None
        try:
            src = sqlite3.connect(str(self.settings.db_path), timeout=15.0)
            src.execute("PRAGMA busy_timeout = 15000;")
            dst = sqlite3.connect(str(tmp_path), timeout=15.0)
            src.backup(dst)
        except Exception:
            try:
                if dst is not None:
                    dst.close()
                    dst = None
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
            raise
        finally:
            if dst is not None:
                dst.close()
            if src is not None:
                src.close()
        os.replace(tmp_path, dest_path)

    async def create_backup(self, keep_last: int = 7) -> dict[str, Any]:
        async with self._lock:
            tz = _get_local_tz(self.settings.tz)
            ts = datetime.now(tz).strftime("%Y%m%d_%H%M%S")
            filename = f"echobox_{ts}.db"
            dest = self.backup_dir / filename
            suffix = 1
            while dest.exists():
                filename = f"echobox_{ts}_{suffix}.db"
                dest = self.backup_dir / filename
                suffix += 1

            await asyncio.to_thread(self._run_sqlite_backup_sync, dest)

            # Prune older snapshots beyond retention window
            backups = sorted(
                self.backup_dir.glob("echobox_*.db"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in backups[max(1, keep_last) :]:
                try:
                    old.unlink()
                except Exception as exc:
                    logger.debug("Failed to prune old backup %s: %s", old.name, exc)

            stat = dest.stat()
            return {
                "filename": filename,
                "size_bytes": stat.st_size,
                "created_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }

    def list_backups(self) -> list[dict[str, Any]]:
        entries: list[tuple[float, str, int]] = []
        for p in self.backup_dir.glob("echobox_*.db"):
            try:
                st = p.stat()
            except OSError:
                continue
            entries.append((st.st_mtime, p.name, st.st_size))
        entries.sort(key=lambda x: x[0], reverse=True)
        return [
            {
                "filename": name,
                "size_bytes": size,
                "created_at": datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            for mtime, name, size in entries
        ]

    def resolve_backup_path(self, filename: str) -> Path | None:
        if not filename or "\x00" in filename or "/" in filename or "\\" in filename or not filename.endswith(".db"):
            return None
        try:
            root = self.backup_dir.resolve()
            target = (root / filename).resolve()
            if not target.is_relative_to(root) or not target.is_file():
                return None
            return target
        except (ValueError, OSError):
            return None
