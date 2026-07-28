"""Резервное копирование sertos.db. Бэкапы лежат рядом с рабочей БД, в
data/backups/, чтобы жить на том же docker-volume и не потеряться при
пересоздании контейнера."""
import os
import sqlite3
from datetime import datetime

from .database import DB_PATH

BACKUP_DIR = os.path.join(os.path.dirname(DB_PATH) or ".", "backups")
KEEP_LAST = 14


def backup_now(log=print) -> str | None:
    """Снимает консистентный снимок БД через sqlite3 backup API (в отличие
    от простого copy файла — безопасно, даже если в это время идёт запись)
    и удаляет бэкапы старше KEEP_LAST штук. Возвращает имя файла или None
    при ошибке."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    filename = f"sertos_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.db"
    dest_path = os.path.join(BACKUP_DIR, filename)

    try:
        src = sqlite3.connect(DB_PATH)
        dst = sqlite3.connect(dest_path)
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
    except Exception as e:
        log(f"[BACKUP] Ошибка создания бэкапа: {e}")
        return None

    _cleanup_old_backups()
    return filename


def _cleanup_old_backups():
    files = sorted(list_backups(), key=lambda f: f["name"], reverse=True)
    for f in files[KEEP_LAST:]:
        try:
            os.remove(os.path.join(BACKUP_DIR, f["name"]))
        except OSError:
            pass


def list_backups() -> list[dict]:
    if not os.path.isdir(BACKUP_DIR):
        return []
    result = []
    for name in os.listdir(BACKUP_DIR):
        if not name.startswith("sertos_") or not name.endswith(".db"):
            continue
        full = os.path.join(BACKUP_DIR, name)
        stat = os.stat(full)
        result.append({
            "name": name,
            "size_mb": round(stat.st_size / (1024 * 1024), 2),
            "created_at": datetime.fromtimestamp(stat.st_mtime),
        })
    return sorted(result, key=lambda f: f["name"], reverse=True)
