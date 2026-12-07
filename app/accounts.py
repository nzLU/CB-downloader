"""多站点账号库：JM、KMoe 与 Z-Library 的凭证统一存储、脱敏展示与切换。"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

DOWNLOAD_ROOT = Path(os.getenv('JM_DOWNLOAD_DIR', '/app/downloads')).resolve()
ACCOUNTS_FILE = DOWNLOAD_ROOT / '.accounts.json'
LEGACY_AUTH_FILE = DOWNLOAD_ROOT / '.auth.json'
SITES = ('jm', 'kmoe', 'zlib')
MODES = ('password', 'cookies')

_lock = threading.RLock()


def parse_cookies(text: str) -> dict[str, str]:
    """把 Cookie 字符串解析为 dict；单独一串 AVS 值也支持。"""
    raw = (text or '').strip()
    if not raw:
        return {}
    if '=' not in raw and ';' not in raw:
        return {'AVS': raw}
    result: dict[str, str] = {}
    for part in re.split(r';\s*', raw):
        if '=' not in part:
            continue
        key, value = part.split('=', 1)
        key = key.strip()
        if key:
            result[key] = value.strip()
    return result


def _empty() -> dict[str, Any]:
    return {'accounts': [], 'active': {'jm': None, 'kmoe': None, 'zlib': None}}


def _migrate_legacy() -> dict[str, Any]:
    data = _empty()
    if not LEGACY_AUTH_FILE.is_file():
        return data
    try:
        old = json.loads(LEGACY_AUTH_FILE.read_text(encoding='utf-8'))
    except Exception:
        return data
    mode = old.get('mode', 'none')
    if mode not in MODES:
        return data
    acc = {
        'id': 'jm-legacy',
        'site': 'jm',
        'mode': mode,
        'label': '旧版凭证',
        'username': str(old.get('username') or ''),
        'password': str(old.get('password') or ''),
        'cookies': str(old.get('cookies') or ''),
        'created': time.time(),
        'last_used': None,
    }
    data['accounts'].append(acc)
    data['active']['jm'] = acc['id']
    return data


def _load() -> dict[str, Any]:
    with _lock:
        if ACCOUNTS_FILE.is_file():
            try:
                data = json.loads(ACCOUNTS_FILE.read_text(encoding='utf-8'))
                data.setdefault('accounts', [])
                data.setdefault('active', {'jm': None, 'kmoe': None})
                for site in SITES:
                    data['active'].setdefault(site, None)
                return data
            except Exception:
                pass
        data = _migrate_legacy()
        _save(data)
        return data


def _save(data: dict[str, Any]) -> None:
    with _lock:
        ACCOUNTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        ACCOUNTS_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8'
        )
        try:
            ACCOUNTS_FILE.chmod(0o600)
        except Exception:
            pass


def public_account(acc: dict[str, Any]) -> dict[str, Any]:
    result = {
        k: acc.get(k)
        for k in ('id', 'site', 'mode', 'label', 'username', 'created', 'last_used')
    }
    result['has_password'] = bool(acc.get('password'))
    result['has_cookies'] = bool(parse_cookies(acc.get('cookies', '')))
    result['cookie_keys'] = sorted(parse_cookies(acc.get('cookies', '')).keys())
    result['masked_password'] = '****' if acc.get('password') else ''
    result['masked_cookies'] = '; '.join(
        f'{k}=****' for k in parse_cookies(acc.get('cookies', ''))
    )
    return result


def list_accounts(site: str | None = None) -> list[dict[str, Any]]:
    data = _load()
    accts = data['accounts']
    if site:
        accts = [a for a in accts if a.get('site') == site]
    active = data['active']
    result = []
    for acc in accts:
        item = public_account(acc)
        item['active'] = active.get(acc.get('site')) == acc.get('id')
        result.append(item)
    result.sort(key=lambda x: (x.get('site') or '', x.get('created') or 0))
    return result


def get_account(account_id: str, secrets: bool = False) -> dict[str, Any] | None:
    for acc in _load()['accounts']:
        if acc.get('id') == account_id:
            return dict(acc) if secrets else public_account(acc)
    return None


def get_active(site: str, secrets: bool = False) -> dict[str, Any] | None:
    data = _load()
    account_id = data['active'].get(site)
    if not account_id:
        return None
    for acc in data['accounts']:
        if acc.get('id') == account_id:
            return dict(acc) if secrets else public_account(acc)
    return None


def save_account(payload: dict[str, Any]) -> dict[str, Any]:
    """新增或更新账号。空密码 / 空 Cookie 表示保留原值。"""
    with _lock:
        data = _load()
        account_id = (payload.get('id') or '').strip()
        site = payload.get('site') if payload.get('site') in SITES else 'jm'
        mode = payload.get('mode') if payload.get('mode') in MODES else 'password'
        label = (payload.get('label') or '').strip()
        username = (payload.get('username') or '').strip()
        password = payload.get('password') or ''
        raw_cookies = payload.get('cookies') or ''
        if isinstance(raw_cookies, dict):
            cookies = '; '.join(f'{k}={v}' for k, v in raw_cookies.items())
        else:
            cookies = str(raw_cookies).strip()

        acc = next((a for a in data['accounts'] if a.get('id') == account_id), None)
        if acc is None:
            account_id = uuid.uuid4().hex[:10]
            acc = {
                'id': account_id, 'site': site, 'mode': mode, 'label': label,
                'username': username, 'password': password, 'cookies': cookies,
                'created': time.time(), 'last_used': None,
            }
            data['accounts'].append(acc)
        else:
            acc['site'] = site
            acc['mode'] = mode
            acc['label'] = label or acc.get('label', '')
            acc['username'] = username or acc.get('username', '')
            if password:
                acc['password'] = password
            if cookies:
                acc['cookies'] = cookies
            # 密码与 Cookie 同时保留：Cookie 过期后还能自动重新登录。

        if not data['active'].get(site):
            data['active'][site] = acc['id']
        _save(data)
        return public_account(acc)


def delete_account(account_id: str) -> bool:
    with _lock:
        data = _load()
        before = len(data['accounts'])
        data['accounts'] = [a for a in data['accounts'] if a.get('id') != account_id]
        for site in SITES:
            if data['active'].get(site) == account_id:
                data['active'][site] = None
        _save(data)
        return len(data['accounts']) != before


def set_active(site: str, account_id: str | None) -> bool:
    if site not in SITES:
        return False
    with _lock:
        data = _load()
        if account_id is not None:
            if not any(a.get('id') == account_id and a.get('site') == site
                       for a in data['accounts']):
                return False
        data['active'][site] = account_id
        _save(data)
        return True


def touch(account_id: str) -> None:
    with _lock:
        data = _load()
        for acc in data['accounts']:
            if acc.get('id') == account_id:
                acc['last_used'] = time.time()
                _save(data)
                return
