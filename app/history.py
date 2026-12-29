"""下载历史：按「每次任务」聚合，持久化到 downloads/.history.json。

一次任务下载 20 卷只记一条，里面含这 20 个文件。支持删除单条和清空。
凭证不同，这里只存文件路径/大小/时间，不存任何账号信息。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

DOWNLOAD_ROOT = Path(os.getenv('JM_DOWNLOAD_DIR', '/app/downloads')).resolve()
HISTORY_FILE = DOWNLOAD_ROOT / '.history.json'
MAX_RECORDS = 300

_lock = threading.RLock()


def _empty() -> dict[str, Any]:
    return {'records': []}


def _load() -> dict[str, Any]:
    with _lock:
        if HISTORY_FILE.is_file():
            try:
                data = json.loads(HISTORY_FILE.read_text(encoding='utf-8'))
                data.setdefault('records', [])
                return data
            except Exception:
                pass
        return _empty()


def _save(data: dict[str, Any]) -> None:
    with _lock:
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        HISTORY_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8'
        )
        try:
            HISTORY_FILE.chmod(0o600)
        except Exception:
            pass


def add(record: dict[str, Any]) -> dict[str, Any]:
    """在最前面插入一条任务记录，超出上限自动裁掉最旧的。"""
    with _lock:
        data = _load()
        data['records'].insert(0, record)
        del data['records'][MAX_RECORDS:]
        _save(data)
        return record


def list_records() -> list[dict[str, Any]]:
    with _lock:
        return list(_load()['records'])


def delete(record_id: str) -> bool:
    with _lock:
        data = _load()
        before = len(data['records'])
        data['records'] = [r for r in data['records'] if r.get('id') != record_id]
        if len(data['records']) == before:
            return False
        _save(data)
        return True


def clear(site: str | None = None) -> int:
    """清空记录；传 site 时只清空该站点，返回删除条数。"""
    with _lock:
        data = _load()
        records = data['records']
        if site:
            kept = [r for r in records if r.get('site') != site]
            count = len(records) - len(kept)
            data['records'] = kept
        else:
            count = len(records)
            data['records'] = []
        _save(data)
        return count
