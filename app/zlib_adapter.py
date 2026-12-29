"""Z-Library 适配层：简单搜索、格式限定、原格式下载。

只用站点 /eapi JSON 接口和自己的账号凭证，不内置任何验证绕过。
下载结果保留 epub/pdf/mobi 等原始格式，不转 CBZ。
"""
from __future__ import annotations

import errno
import os
import re
import shutil
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import httpx

# 种子 API 网关：Z-Library 官方 /eapi/info/domains 会返回当前可用域名，
# 运行时会动态合并进来（含官方 Cloudflare Workers 代理），避免域名变动后失效。
def _hosts_env(name: str, default: str) -> list[str]:
    """环境变量为空时回退默认值（compose 默认传空串）。"""
    raw = os.getenv(name, '').strip() or default
    return [part.strip() for part in raw.split(',') if part.strip()]


SEED_API_HOSTS = _hosts_env(
    'ZLIB_API_HOSTS',
    # zlib.bz 实测国内可直连，放首位；其余来自 heartleo/zlib 维护的白名单
    # （2026-10 实测），末位是官方为受限网络提供的 Cloudflare Workers 代理。
    'zlib.bz,z-lib.gd,z-lib.gl,zlib.li,z-library.ec,article.sk,articles.sk,'
    'z-lib.by,z-library.qa,z-library.website,z-library.im,'
    'proxy.zlibraryproxies.workers.dev',
)
# 官方 domains 接口本身所在网关（用来拉取最新域名列表）
DISCOVERY_HOSTS = _hosts_env('ZLIB_DISCOVERY_HOSTS', 'zlib.bz,zlib.li')
CONTENT_DOMAIN = (os.getenv('ZLIB_DOMAIN', '').strip() or 'z-library.sk').lstrip('/')
_domains_cache: dict[str, Any] = {'hosts': [], 'domains': [], 'at': 0.0}
DOMAIN_CACHE_TTL = 3600  # 1 小时
BROWSER_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)
LOGIN_HINTS = ('please login', 'please log in', 'not logged', 'access denied',
               'invalid credentials', 'unauthorized', 'authorization')
_ILLEGAL = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_SPACES = re.compile(r'\s+')
_HASH_RE = re.compile(r'^[0-9a-fA-F]{5,12}$')


class ZlibError(RuntimeError):
    pass


class _Fatal(ZlibError):
    pass


def _unwrap(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    response = payload.get('response')
    if isinstance(response, dict):
        result = dict(response)
        result.setdefault('success', payload.get('success', result.get('success')))
        return result
    return payload


def _host_only(value: Any) -> str:
    """从 URL / 域名字符串里提取纯 host。"""
    text = str(value or '').strip()
    text = re.sub(r'^https?://', '', text, flags=re.IGNORECASE)
    return text.split('/')[0].strip().lower()


def refresh_domains(force: bool = False) -> dict[str, Any]:
    """从官方 /eapi/info/domains 拉取当前可用域名，结果缓存 1 小时。

    失败时静默回退到种子列表，不影响主流程。返回的 domains 里包含官方
    Cloudflare Workers 代理，可作为被墙网络下的备用网关。
    """
    now = time.time()
    if not force and _domains_cache['hosts'] and now - _domains_cache['at'] < DOMAIN_CACHE_TTL:
        return _domains_cache
    raw_domains: list[str] = []
    for host in DISCOVERY_HOSTS:
        try:
            with httpx.Client(
                base_url=f'https://{host}', headers=_headers(None),
                follow_redirects=True, timeout=10.0,
            ) as client:
                payload = _unwrap(client.get('/eapi/info/domains').json())
            items = payload.get('domains')
            if isinstance(items, list):
                for item in items:
                    name = _host_only(item if isinstance(item, str) else (
                        item.get('domain') if isinstance(item, dict) else ''
                    ))
                    if name and name not in raw_domains:
                        raw_domains.append(name)
                break
        except (httpx.HTTPError, ValueError):
            continue
    # 所有域名都可作为 API 网关候选；content 域名放后面，种子放最前保持稳定。
    hosts = list(dict.fromkeys([*SEED_API_HOSTS, *raw_domains]))
    _domains_cache.update({'hosts': hosts, 'domains': raw_domains, 'at': now})
    return _domains_cache


def api_hosts() -> list[str]:
    """返回当前可用的 API 网关列表（动态 + 种子合并）。"""
    hosts = refresh_domains().get('hosts') or []
    return list(dict.fromkeys([*SEED_API_HOSTS, *hosts])) or SEED_API_HOSTS


def diagnose() -> dict[str, Any]:
    """逐个探测网关与内容域名，返回每个的可达性，供网页自检使用。"""
    refresh_domains(force=True)
    result: dict[str, Any] = {
        'seed_hosts': list(SEED_API_HOSTS),
        'discovered_domains': list(_domains_cache.get('domains') or []),
        'gateways': [], 'content_domains': [], 'content_domain': CONTENT_DOMAIN,
    }
    path = '/eapi/info/domains'
    for host in api_hosts():
        status, note = 'fail', ''
        try:
            # 不跟随跳转：会跳到别的域名的（如 zh.101z.by → zh.cub101.ru）
            # 是域名池/钓鱼站，登录凭证发过去会泄露，必须判为不可用。
            with httpx.Client(
                base_url=f'https://{host}', headers=_headers(None),
                follow_redirects=False, timeout=6.0,
            ) as client:
                response = client.get(path)
            location = response.headers.get('location', '')
            if response.is_redirect and location:
                target = _host_only(location)
                status, note = 'redirect', f'跳转到 {target}，不可用（可能是钓鱼域名池）'
            elif response.status_code < 400:
                try:
                    payload = _unwrap(response.json())
                    if 'domains' in payload:
                        status, note = 'ok', '官方 EAPI'
                    else:
                        status, note = 'suspicious', '响应不是 Z-Library EAPI'
                except ValueError:
                    status, note = 'suspicious', '响应不是 JSON'
            else:
                status, note = 'http', f'HTTP {response.status_code}'
        except (httpx.HTTPError, ValueError) as exc:
            note = type(exc).__name__
        result['gateways'].append({'host': host, 'status': status, 'note': note})
    for domain in dict.fromkeys([CONTENT_DOMAIN, *(_domains_cache.get('domains') or [])]):
        status, note = 'fail', ''
        try:
            with httpx.Client(follow_redirects=True, timeout=6.0) as client:
                response = client.get(f'https://{domain}/')
            status = 'ok' if response.status_code < 400 else 'http'
            note = f'HTTP {response.status_code}'
        except (httpx.HTTPError, ValueError) as exc:
            note = type(exc).__name__
        result['content_domains'].append({'host': domain, 'status': status, 'note': note})
    return result


def _headers(tokens: dict[str, str] | None) -> dict[str, str]:
    result = {
        'user-agent': BROWSER_UA,
        'accept': 'application/json, text/plain, */*',
        'accept-language': 'en-US,en;q=0.9',
    }
    if tokens:
        uid = tokens.get('remix_userid')
        key = tokens.get('remix_userkey')
        # Z-Library 的 /eapi 只认 Cookie，不认 remix-userid / remix-userkey 请求头。
        # 实测（zlib.bz）用 header 会返回 "Please login"，必须用 Cookie。
        parts = []
        if uid:
            parts.append(f'remix_userid={uid}')
        if key:
            parts.append(f'remix_userkey={key}')
        if parts:
            result['cookie'] = '; '.join(parts)
    return result


def _request(method: str, path: str, *, data: dict[str, Any] | None = None,
             params: dict[str, Any] | None = None,
             tokens: dict[str, str] | None = None,
             timeout: float = 30.0) -> dict[str, Any]:
    """在多个 API 网关间轮换；只使用普通 HTTP，不打开浏览器。"""
    errors: list[str] = []
    for host in api_hosts():
        try:
            with httpx.Client(
                base_url=f'https://{host}',
                headers=_headers(tokens),
                follow_redirects=False,  # 登录凭证绝不跟随跳转到别的域名
                timeout=timeout,
            ) as client:
                response = client.request(method, path, data=data, params=params)
            if response.is_redirect and method == 'POST':
                errors.append(f'{host}: 拒绝跳转到未知域名')
                continue
            payload = _unwrap(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            errors.append(f'{host}: {type(exc).__name__}')
            continue

        error = payload.get('error')
        if error and not payload.get('success'):
            message = str(error)
            lowered = message.lower()
            if any(hint in lowered for hint in LOGIN_HINTS):
                raise _Fatal(f'Z-Library 登录已失效：{message}')
            errors.append(f'{host}: {message}')
            continue
        return payload

    raise ZlibError('无法连接 Z-Library API：' + '; '.join(errors or ['没有可用网关']))


def login(email: str, password: str) -> dict[str, Any]:
    payload = _request('POST', '/eapi/user/login', data={
        'email': email, 'password': password,
    })
    user = payload.get('user') or {}
    tokens = {
        'remix_userid': str(user.get('id') or ''),
        'remix_userkey': str(user.get('remix_userkey') or ''),
    }
    if not tokens['remix_userid'] or not tokens['remix_userkey']:
        raise ZlibError('登录成功但没有返回会话 token，请稍后重试')
    profile_user = (profile(tokens) or {}).get('user') or user
    return {'tokens': tokens, 'user': profile_user}


def test_login(email: str, password: str) -> dict[str, Any]:
    result = login(email, password)
    user = result['user'] or {}
    return {
        'ok': True,
        'message': f'Z-Library 登录成功：{user.get("email") or email}',
        'user': {
            'email': user.get('email') or email,
            'downloads_today': user.get('downloads_today'),
            'downloads_limit': user.get('downloads_limit'),
        },
    }


def profile(tokens: dict[str, str], timeout: float = 30.0) -> dict[str, Any]:
    return _request('GET', '/eapi/user/profile', tokens=tokens, timeout=timeout)


def parse_ref(text: str) -> tuple[str, str | None]:
    raw = (text or '').strip()
    match = re.search(r'/book/([^/?#]+)(?:/([^/?#]+))?', raw)
    if not match:
        match = re.search(r'/dl/(\d+)/([0-9a-zA-Z]+)', raw)
    if match:
        ident = match.group(1)
        second = match.group(2)
        hash_id = second if second and _HASH_RE.match(second) and not second.lower().endswith('.html') else None
        return ident, hash_id
    parts = raw.split('/')
    if len(parts) == 2 and parts[0] and parts[1]:
        second = parts[1].split('.html')[0]
        return parts[0], second if _HASH_RE.match(second) else None
    if not raw:
        raise ZlibError('书籍链接或 ID 为空')
    return raw, None


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _pages(raw: dict[str, Any]) -> int | None:
    """站点返回页数时带出来，没有就留空，前端不显示页数角标。"""
    for key in ('pages', 'page_count', 'pageCount'):
        value = raw.get(key)
        if value is None or value == '':
            continue
        try:
            number = int(value)
            return number if number > 0 else None
        except (TypeError, ValueError):
            continue
    return None


def _book(raw: dict[str, Any]) -> dict[str, Any]:
    authors = raw.get('authors') or raw.get('author') or []
    if isinstance(authors, str):
        authors = [part.strip() for part in re.split(r'\s*[;,]\s*', authors) if part.strip()]
    elif isinstance(authors, list):
        names: list[str] = []
        for item in authors:
            if isinstance(item, dict):
                name = item.get('author') or item.get('name')
            else:
                name = item
            if name:
                names.append(str(name))
        authors = names
    else:
        authors = []
    ident = str(raw.get('id') or raw.get('book_id') or '')
    hash_id = _as_str(raw.get('hash') or raw.get('hash_id'))
    extension = _as_str(raw.get('extension') or raw.get('format'))
    ref = f'{ident}/{hash_id}' if ident and hash_id else (ident or hash_id or '')
    cover = _as_str(raw.get('cover') or raw.get('cover_url') or raw.get('image'))
    if cover and not re.match(r'^https?://', cover, re.IGNORECASE):
        cover = f'https://{CONTENT_DOMAIN}/{cover.lstrip("/")}' if not cover.startswith('//') else 'https:' + cover
    return {
        'id': ident,
        'hash': hash_id,
        'ref': ref,
        'title': str(raw.get('title') or raw.get('name') or '').strip(),
        'authors': authors,
        'author': ', '.join(authors),
        'year': _as_str(raw.get('year')),
        'language': _as_str(raw.get('language') or raw.get('lang')),
        'publisher': _as_str(raw.get('publisher')),
        'isbn': _as_str(raw.get('isbn')),
        'extension': extension.lower().lstrip('.') if extension else None,
        'filesize': _as_str(raw.get('filesizeString') or raw.get('filesize') or raw.get('size')),
        'cover': cover,
        'pages': _pages(raw),
        'url': _as_str(raw.get('url')) or f'https://{CONTENT_DOMAIN}/book/{ref}',
    }


def search(query: str, ext: str = 'epub', limit: int = 20,
           tokens: dict[str, str] | None = None) -> dict[str, Any]:
    query = (query or '').strip()
    if not query:
        raise ZlibError('搜索关键词为空')
    ext = (ext or '').strip().lower().lstrip('.')
    data: dict[str, Any] = {
        'message': query,
        'page': 1,
        'limit': max(1, min(int(limit or 20), 50)),
        'order': 'popular',
    }
    if ext:
        data['extensions[]'] = [ext]
    payload = _request('POST', '/eapi/book/search', data=data, tokens=tokens)
    raw_books = payload.get('books')
    if not isinstance(raw_books, list):
        raw_books = payload.get('results') if isinstance(payload.get('results'), list) else []
    books = [_book(row) for row in raw_books if isinstance(row, dict)]
    if ext:
        books = [book for book in books
                 if not book['extension'] or book['extension'].lower() == ext]
    pagination = payload.get('pagination') if isinstance(payload.get('pagination'), dict) else {}
    total = pagination.get('total_items') or pagination.get('total') or payload.get('total')
    try:
        total = int(total)
    except (TypeError, ValueError):
        total = len(books)
    return {'query': query, 'format': ext, 'total': total, 'books': books[:data['limit']]}


def book_detail(ref: str, tokens: dict[str, str] | None = None) -> dict[str, Any]:
    ident, hash_id = parse_ref(ref)
    path = f'/eapi/book/{quote(ident)}'
    if hash_id:
        path += f'/{quote(hash_id)}'
    payload = _request('GET', path, tokens=tokens)
    raw = payload.get('book') if isinstance(payload.get('book'), dict) else payload
    book = _book(raw)
    book['id'] = book['id'] or ident
    book['hash'] = book['hash'] or hash_id
    if not book['ref']:
        book['ref'] = f"{book['id']}/{book['hash']}" if book['hash'] else book['id']
    if not book['title']:
        raise ZlibError('没有解析到书籍信息')
    return book


def _variants(payload: dict[str, Any]) -> list[dict[str, Any]]:
    candidates: list[Any] = []
    for key in ('books', 'formats', 'files', 'book'):
        value = payload.get(key)
        if isinstance(value, list):
            candidates.extend(value)
        elif isinstance(value, dict):
            for nested in ('books', 'formats', 'files'):
                if isinstance(value.get(nested), list):
                    candidates.extend(value[nested])
            if value.get('extension') or value.get('format'):
                candidates.append(value)
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for row in candidates:
        if not isinstance(row, dict):
            continue
        raw_ext = _as_str(row.get('extension') or row.get('format') or row.get('type'))
        if not raw_ext:
            continue
        ext = raw_ext.lower().lstrip('.')
        variant_id = str(row.get('id') or row.get('book_id') or '')
        key = (ext, variant_id)
        if key in seen:
            continue
        seen.add(key)
        result.append({
            'extension': ext,
            'id': variant_id,
            'hash': _as_str(row.get('hash') or row.get('hash_id')),
            'size': _as_str(row.get('filesizeString') or row.get('filesize') or row.get('size')),
        })
    return result


def formats(book: dict[str, Any], tokens: dict[str, str] | None = None) -> list[dict[str, Any]]:
    ident = book['id']
    hash_id = book.get('hash')
    if not ident or not hash_id:
        raise ZlibError('书籍缺少 id/hash，无法查询格式')
    payload = _request('GET', f'/eapi/book/{quote(ident)}/{quote(hash_id)}/formats',
                       tokens=tokens)
    result = _variants(payload)
    if not result and book.get('extension'):
        result = [{
            'extension': book['extension'], 'id': ident, 'hash': hash_id,
            'size': book.get('filesize'),
        }]
    return result


def _choose_variant(variants: list[dict[str, Any]], wanted: str) -> dict[str, Any]:
    if not variants:
        raise ZlibError('这本书没有可用的下载格式')
    wanted = (wanted or '').strip().lower().lstrip('.')
    if wanted:
        for variant in variants:
            if variant['extension'] == wanted:
                return variant
        available = ', '.join(sorted({v['extension'] for v in variants}))
        raise ZlibError(f'格式 {wanted} 不可用；可用格式：{available}')
    return variants[0]


def file_link(book: dict[str, Any], variant: dict[str, Any],
              tokens: dict[str, str] | None = None) -> dict[str, Any]:
    ident = variant.get('id') or book['id']
    hash_id = variant.get('hash') or book.get('hash')
    if not ident or not hash_id:
        raise ZlibError('下载格式缺少 id/hash')
    payload = _request('GET', f'/eapi/book/{quote(ident)}/{quote(hash_id)}/file',
                       tokens=tokens)
    info = payload.get('file') if isinstance(payload.get('file'), dict) else {}
    if info.get('allowDownload') is False:
        reason = _as_str(info.get('disallowDownloadMessage')) or '下载额度已用完'
        raise ZlibError(reason)
    url = _as_str(info.get('downloadLink') or info.get('download_link'))
    if not url:
        raise ZlibError(_as_str(payload.get('error')) or '站点没有返回下载链接')
    if url.startswith('/'):
        url = f'https://{CONTENT_DOMAIN}{url}'
    filename = _as_str(info.get('description') or info.get('name'))
    ext = _as_str(info.get('extension')) or variant['extension'] or book.get('extension') or 'epub'
    return {'url': url, 'filename': filename, 'extension': ext.lower().lstrip('.')}


def sanitize(name: str) -> str:
    name = unicodedata.normalize('NFC', name or '')
    name = _ILLEGAL.sub(' ', name)
    name = _SPACES.sub(' ', name).strip(' .')
    return name[:150].rstrip(' .') or 'untitled'


def build_stem(book: dict[str, Any]) -> str:
    parts = [book.get('title') or 'untitled']
    if book.get('author'):
        parts.append(f"({book['author']})")
    if book.get('year'):
        parts.append(f"[{book['year']}]")
    return sanitize(' '.join(parts))


def move_file(src: Path, dest: Path) -> None:
    """跨设备安全移动：同文件系统用 rename，跨挂载点回退到复制+删除。

    Docker 里 /app/downloads/work 和 /data/zlib 常是两个独立挂载卷，
    os.rename 会抛 [Errno 18] Invalid cross-device link。
    """
    try:
        src.replace(dest)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        shutil.copyfile(src, dest)
        src.unlink()


def sniff_extension(path: Path) -> str | None:
    try:
        with path.open('rb') as handle:
            head = handle.read(72)
    except OSError:
        return None
    if head.startswith(b'%PDF'):
        return 'pdf'
    if head.startswith(b'PK\x03\x04'):
        return 'epub'
    if head.startswith((b'AT&TFORM', b'FORM')):
        return 'djvu'
    if head[60:68] == b'BOOKMOBI':
        return 'mobi'
    if head.lstrip().startswith((b'<?xml', b'<')) and b'<FictionBook' in head:
        return 'fb2'
    return None


def _download_file(url: str, dest: Path, tokens: dict[str, str] | None,
                   on_progress: Callable[[int, int, str], None], label: str) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + '.part')
    part.unlink(missing_ok=True)
    with httpx.Client(
        headers=_headers(tokens), follow_redirects=True,
        timeout=httpx.Timeout(connect=10, read=120, write=120, pool=10),
    ) as client:
        with client.stream('GET', url) as response:
            if response.status_code >= 400:
                raise ZlibError(f'下载失败：HTTP {response.status_code}')
            content_type = response.headers.get('content-type', '')
            disposition = response.headers.get('content-disposition', '')
            if 'text/html' in content_type and 'attachment' not in disposition:
                raise ZlibError('下载链接被镜像拦截，请稍后重试或更换网络')
            raw_total = response.headers.get('content-length', '')
            total = int(raw_total) if raw_total.isdigit() else 0
            done = 0
            with part.open('wb') as handle:
                for chunk in response.iter_bytes(64 * 1024):
                    handle.write(chunk)
                    done += len(chunk)
                    on_progress(done, total, label)
    if not part.exists() or part.stat().st_size == 0:
        part.unlink(missing_ok=True)
        raise ZlibError('下载结果为空')
    move_file(part, dest)
    return dest.stat().st_size


def run_job_sync(ref: str, fmt: str, out_dir: Path, work_dir: Path, job_id: str,
                 on_progress: Callable[[str, int, int, str], None],
                 tokens: dict[str, str] | None) -> dict[str, Any]:
    """同步下载一本书，保留原格式。"""
    book = book_detail(ref, tokens)
    variant = _choose_variant(formats(book, tokens), fmt)
    link = file_link(book, variant, tokens)
    ext = link['extension'] or variant['extension'] or 'epub'
    label = f"正在下载：{book['title']}"
    on_progress('bytes', 0, 0, label)

    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    # work 临时文件也带书名：书名开头方便在 work 目录直接辨认，job_id 后缀保证并发唯一
    temp_stem = sanitize(book.get('title') or 'untitled')[:60].rstrip(' .') or 'book'
    temp = work_dir / f'{temp_stem}_{job_id}.{ext}'
    temp.unlink(missing_ok=True)

    def bytes_progress(done: int, total: int, text: str) -> None:
        on_progress('bytes', done, total, text)

    size = _download_file(link['url'], temp, tokens, bytes_progress, label)
    real_ext = sniff_extension(temp)
    if real_ext and real_ext != ext:
        renamed = temp.with_suffix(f'.{real_ext}')
        move_file(temp, renamed)
        temp = renamed
        ext = real_ext

    # 最终文件名始终用「书名 (作者) [年份]」；Z-Library 返回的 description/name
    # 经常是纯数字 ID（如 123456789.epub），不适合作为文件名。
    stem = build_stem(book)
    dest = out_dir / f'{stem}.{ext}'
    index = 2
    while dest.exists():
        dest = out_dir / f'{stem} ({index}).{ext}'
        index += 1
    move_file(temp, dest)
    on_progress('done', size, size, f"完成：{book['title']}")
    return {
        'ref': book['ref'], 'title': book['title'], 'format': ext,
        'path': str(dest), 'size': size,
    }
