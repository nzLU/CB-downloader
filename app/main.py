from __future__ import annotations

import asyncio
import contextvars
import gc
import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import threading
import zipfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import accounts, history
from .accounts import parse_cookies

DOWNLOAD_ROOT = Path(os.getenv('JM_DOWNLOAD_DIR', '/app/downloads')).resolve()


def _env_dir(name: str, default: Path) -> Path:
    return Path(os.getenv(name, str(default))).expanduser().resolve()


# 三个站点可分别挂载到不同宿主机目录；默认值保持旧部署可用。
OUTPUT_DIRS = {
    'jm': _env_dir('JM_OUTPUT_DIR', DOWNLOAD_ROOT / 'output'),
    'kmoe': _env_dir('KMOE_OUTPUT_DIR', DOWNLOAD_ROOT / 'output'),
    'zlib': _env_dir('ZLIB_OUTPUT_DIR', DOWNLOAD_ROOT / 'output' / 'zlib'),
}
OUTPUT_DIR = OUTPUT_DIRS['jm']  # 兼容旧代码引用
IMAGES_DIR = _env_dir('JM_IMAGES_DIR', DOWNLOAD_ROOT / 'images')
WORK_DIR = _env_dir('JM_WORK_DIR', DOWNLOAD_ROOT / 'work')
STATIC_DIR = Path(__file__).resolve().parent / 'static'
COVER_CACHE_DIR = DOWNLOAD_ROOT / '.cover_cache'
COVER_CACHE_TTL_DAYS = max(1, int(os.getenv('COVER_CACHE_TTL_DAYS', '30')))
COVER_CACHE_GC_INTERVAL = 3600  # 最多每小时扫描一次缓存目录
_cover_gc_lock = threading.Lock()
_cover_gc_last = 0.0
cover_log = logging.getLogger('cb-downloader.cover')
IDLE_GC_SECONDS = max(5, int(os.getenv('IDLE_GC_SECONDS', '30')))

for _dir in (*OUTPUT_DIRS.values(), IMAGES_DIR, WORK_DIR, COVER_CACHE_DIR):
    _dir.mkdir(parents=True, exist_ok=True)

# JM 详情（页数/作者）轻量缓存，避免懒加载封面角标时重复请求
JM_DETAIL_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
JM_DETAIL_CACHE_TTL = 900

app = FastAPI(title='书漫下载器 CB-downloader')
app.mount('/static', StaticFiles(directory=str(STATIC_DIR)), name='static')

# jmcomic / kmoe 都是重依赖，容器待机时不导入，第一次真正使用再加载。
_jm: Any = None


def load_jmcomic() -> Any:
    global _jm
    if _jm is None:
        import jmcomic
        _jm = jmcomic
    return _jm


def output_dir_for(site: str) -> Path:
    return OUTPUT_DIRS.get(site, OUTPUT_DIRS['jm'])


def _under(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def file_key(path: Path) -> str:
    """把任意输出目录下的文件编码成 /api/file 可用的 key。"""
    path = path.resolve()
    bases = (*OUTPUT_DIRS.items(), ('images', IMAGES_DIR))
    for name, base in sorted(bases, key=lambda item: -len(item[1].parts)):
        if _under(path, base):
            return f'{name}:{path.relative_to(base).as_posix()}'
    return f'downloads:{path.relative_to(DOWNLOAD_ROOT).as_posix()}'


def trim_memory() -> None:
    gc.collect()
    try:
        import ctypes
        libc = ctypes.CDLL('libc.so.6')
        if hasattr(libc, 'malloc_trim'):
            libc.malloc_trim(0)
    except Exception:
        pass


# ---- 任务状态 ---------------------------------------------------------------

current_job: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    'current_job', default=None
)
jobs: dict[str, dict[str, Any]] = {}
jobs_lock = threading.Lock()
executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='dljob')


class JobLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        job_id = current_job.get()
        if not job_id:
            return
        with jobs_lock:
            job = jobs.get(job_id)
            if job is None:
                return
            prefix = getattr(record, 'jm_task_context_prefix', '') or ''
            line = f'{prefix}{record.getMessage()}'
            if record.levelno >= logging.ERROR:
                line = f'[ERROR] {line}'
            job['logs'].append(line)
            if len(job['logs']) > 800:
                del job['logs'][:len(job['logs']) - 800]


logger = logging.getLogger('jmcomic')
logger.addHandler(JobLogHandler())
logger.setLevel(logging.INFO)


def job_log(msg: str) -> None:
    logger.info(msg, extra={'topic': 'web'})


def default_progress() -> dict[str, Any]:
    return {
        'kind': 'photo', 'percent': 0, 'label': '',
        'done': 0, 'total': 0, 'chapter': 0, 'chapters': 0,
        'chapter_done': 0, 'chapter_total': 0,
        'volume_index': 0, 'volume_total': 0,
        'bytes_done': 0, 'bytes_total': 0,
    }


def set_progress(job_id: str, mutate) -> None:
    with jobs_lock:
        job = jobs.get(job_id)
        if job is None:
            return
        progress = job.setdefault('progress', default_progress())
        try:
            mutate(progress)
        except Exception:
            pass


def jm_progress(event: str, kwargs: dict[str, Any]) -> None:
    """jmcomic 插件回调：把图片级进度写进当前任务。"""
    job_id = current_job.get()
    if not job_id:
        return

    def mutate(p: dict[str, Any]) -> None:
        if event == 'before_album':
            album = kwargs.get('album')
            p.update(kind='album', chapters=len(album) if album else 0,
                     chapter=0, done=0, chapter_done=0, chapter_total=0)
        elif event == 'before_photo':
            photo = kwargs.get('photo')
            p['kind'] = 'album' if p.get('chapters') else 'photo'
            p['chapter'] = int(p.get('chapter') or 0) + 1
            p['chapter_total'] = len(photo) if photo is not None else 0
            p['chapter_done'] = 0
            p['label'] = getattr(photo, 'name', '') or ''
        elif event == 'after_image':
            p['chapter_done'] = int(p.get('chapter_done') or 0) + 1
            p['done'] = int(p.get('done') or 0) + 1
        elif event == 'after_photo':
            p['chapter_done'] = p.get('chapter_total') or 0

        if p.get('kind') == 'album' and p.get('chapters'):
            chapter = max(1, int(p.get('chapter') or 1))
            total_ch = int(p['chapters'])
            ch_total = int(p.get('chapter_total') or 0)
            ch_done = int(p.get('chapter_done') or 0)
            frac = (ch_done / ch_total) if ch_total else 1
            p['percent'] = min(100.0, round(((chapter - 1) + frac) / total_ch * 100, 1))
            p['total'] = total_ch
        else:
            ch_total = int(p.get('chapter_total') or 0)
            ch_done = int(p.get('chapter_done') or 0)
            p['percent'] = min(100.0, round(ch_done / ch_total * 100, 1)) if ch_total else 0
            p['total'] = ch_total

    set_progress(job_id, mutate)


def install_progress_plugin(option: Any) -> None:
    jm = load_jmcomic()
    registry = jm.JmModuleConfig.REGISTRY_PLUGIN
    if 'web_progress' not in registry:
        class WebProgressPlugin(jm.JmOptionPlugin):
            plugin_key = 'web_progress'

            def invoke(self, event: str = '', **kwargs) -> None:
                jm_progress(event, kwargs)

        registry['web_progress'] = WebProgressPlugin
    for hook in ('before_album', 'before_photo', 'after_photo', 'after_image'):
        plugins = option.plugins.setdefault(hook, [])
        if not any(p.get('plugin') == 'web_progress' for p in plugins):
            plugins.append({
                'plugin': 'web_progress',
                'kwargs': {'event': hook},
                'log': False,
            })


def kmoe_progress(phase: str, done: int, total: int, label: str) -> None:
    job_id = current_job.get()
    if not job_id:
        return

    def mutate(p: dict[str, Any]) -> None:
        p['label'] = label
        p['kind'] = 'kmoe'
        if phase == 'volume':
            p['volume_index'] = done
            p['volume_total'] = total
            p['done'] = done
            p['total'] = total
            p['percent'] = round(done / total * 100, 1) if total else 0
        elif phase == 'bytes':
            p['bytes_done'] = done
            p['bytes_total'] = total
            index = int(p.get('volume_index') or 0)
            count = int(p.get('volume_total') or 1)
            frac = (done / total) if total else 0
            p['percent'] = min(100.0, round(((index - 1) + frac) / count * 100, 1))
        elif phase == 'convert':
            index = int(p.get('volume_index') or 0)
            count = int(p.get('volume_total') or 1)
            p['percent'] = min(100.0, round(index / count * 100, 1))

    set_progress(job_id, mutate)


def zlib_progress(phase: str, done: int, total: int, label: str) -> None:
    job_id = current_job.get()
    if not job_id:
        return

    def mutate(p: dict[str, Any]) -> None:
        p['kind'] = 'zlib'
        p['label'] = label
        p['bytes_done'] = done
        p['bytes_total'] = total
        if phase == 'bytes':
            p['percent'] = min(100.0, round(done / total * 100, 1)) if total else 0
        elif phase == 'done':
            p['percent'] = 100

    set_progress(job_id, mutate)


# ---- 登录凭证 ---------------------------------------------------------------

class AuthConfig(BaseModel):
    """兼容旧接口的单组 JM 凭证。"""
    mode: str = 'none'
    username: str = ''
    password: str = ''
    cookies: str = ''


class AccountPayload(BaseModel):
    id: str = ''
    site: str = 'jm'
    mode: str = 'password'
    label: str = ''
    username: str = ''
    password: str = ''
    cookies: str = ''


def active_jm() -> dict[str, Any] | None:
    return accounts.get_active('jm', secrets=True)


def apply_auth(option: Any) -> None:
    """jmcomic 只认顶层 option.auth；Cookie 必须配 html 客户端。"""
    acc = active_jm()
    if not acc:
        return
    mode = acc.get('mode')
    if mode == 'password':
        if acc.get('username') and acc.get('password'):
            option.auth.username = acc['username']
            option.auth.password = acc['password']
    elif mode == 'cookies':
        cookies = parse_cookies(acc.get('cookies', ''))
        if cookies:
            option.client.impl = 'html'
            option.auth.cookies = cookies
            option.auth.username = acc.get('username') or 'web_cookies'


def zlib_tokens(acc: dict[str, Any]) -> dict[str, str]:
    """返回 Z-Library 会话 token；有密码时优先登录并回写会话。"""
    from . import zlib_adapter as za

    if acc.get('username') and acc.get('password'):
        result = za.login(acc['username'], acc['password'])
        tokens = result['tokens']
        accounts.save_account({
            'id': acc['id'], 'site': 'zlib', 'mode': 'cookies',
            'label': acc.get('label') or acc['username'],
            'username': acc['username'], 'password': acc['password'],
            'cookies': '; '.join(f'{k}={v}' for k, v in tokens.items()),
        })
        return tokens
    cookies = parse_cookies(acc.get('cookies', ''))
    tokens = {
        key: cookies[key]
        for key in ('remix_userid', 'remix_userkey')
        if cookies.get(key)
    }
    if len(tokens) != 2:
        raise ValueError('Z-Library 账号缺少密码，或 Cookie 里没有 remix_userid / remix_userkey')
    return tokens


# ---- 请求模型 ---------------------------------------------------------------

class DownloadRequest(BaseModel):
    site: str = 'jm'
    ids: str = ''
    id_type: str = 'album'
    format: str = 'cbz'
    image_format: str = 'jpg'
    granularity: str = 'album'
    kmoe_ref: str = ''
    zlib_ref: str = ''
    vol_ids: list[str] = []
    mirror: str = ''


class KmoeDetailRequest(BaseModel):
    ref: str
    mirror: str = ''


class KmoeSearchRequest(BaseModel):
    keyword: str
    page: int = 1
    language: str = 'all'
    mirror: str = ''


class ZlibSearchRequest(BaseModel):
    query: str
    format: str = 'epub'
    limit: int = 20


class JmSearchRequest(BaseModel):
    keyword: str
    page: int = 1


# ---- 工具函数 ---------------------------------------------------------------

def parse_ids(text: str, id_type: str) -> tuple[list[str], list[str]]:
    albums: list[str] = []
    photos: list[str] = []
    for token in re.split(r'[\s,，;；]+', (text or '').strip()):
        token = token.strip()
        if not token:
            continue
        head = token[0].lower()
        digits = re.sub(r'\D', '', token[1:] if head in ('p', 'a') else token)
        if not digits:
            continue
        if head == 'p':
            photos.append(digits)
        elif head == 'a':
            albums.append(digits)
        elif id_type == 'photo':
            photos.append(digits)
        else:
            albums.append(digits)
    return albums, photos


def build_option(fmt: str, image_format: str, job_id: str) -> Any:
    """复用同一个 option 实例，登录态可以跨任务保留。"""
    global _shared_option
    jm = load_jmcomic()
    option = _shared_option
    if option is None:
        option = jm.JmOption.default()
        _shared_option = option
    apply_auth(option)
    install_progress_plugin(option)

    if fmt == 'jpg':
        option.download.image.suffix = '.jpg'
        option.dir_rule.base_dir = str(IMAGES_DIR / job_id)
    elif fmt == 'webp':
        option.download.image.suffix = None
        option.dir_rule.base_dir = str(IMAGES_DIR / job_id)
    else:
        option.download.image.suffix = '.jpg' if image_format == 'jpg' else None
        option.dir_rule.base_dir = str(WORK_DIR / job_id)
    return option


_shared_option: Any = None


def expand_album_to_photos(option: Any, album_ids: list[str]) -> list[str]:
    client = option.new_jm_client()
    result: list[str] = []
    for aid in album_ids:
        album = client.get_album_detail(aid)
        for photo_id, _index, _title in (album.episode_list or []):
            result.append(str(photo_id))
    return result


def _jm_comicinfo(series: str, title: str, writer: str, number: int) -> bytes:
    """生成 JM 的 ComicInfo.xml（Series/Title/Writer/Number 四字段）。"""
    def esc(value: str) -> str:
        return (str(value).replace('&', '&amp;').replace('<', '&lt;')
                .replace('>', '&gt;').replace('"', '&quot;'))
    xml = ('<?xml version="1.0" encoding="utf-8"?>\n<ComicInfo>\n'
           f'  <Series>{esc(series)}</Series>\n'
           f'  <Title>{esc(title)}</Title>\n'
           f'  <Writer>{esc(writer)}</Writer>\n'
           f'  <Number>{int(number)}</Number>\n'
           '</ComicInfo>\n')
    return xml.encode('utf-8')


def _safe_name(value: str) -> str:
    """清洗文件名/目录名中的路径非法字符。"""
    return re.sub(r'[\\/:*?"<>|]+', '_', str(value)).strip() or 'unnamed'


JM_IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.gif')


def _collect_images(root: Path) -> list[Path]:
    """按自然序收集一个下载目录里的图片（忽略元数据文件）。"""
    files = [p for p in root.rglob('*')
             if p.is_file() and p.suffix.lower() in JM_IMAGE_EXTS]
    def sort_key(p: Path):
        rel = p.relative_to(root)
        parts = []
        for seg in (*rel.parts[:-1], p.stem):
            nums = re.findall(r'\d+', seg)
            parts.append((int(nums[0]) if nums else 0, seg.lower()))
        return parts
    return sorted(files, key=sort_key)


def _jm_chapter_dir(title: str, idx: int) -> str:
    """CBZ 内部话目录名：简短、有序、无长标题。"""
    clean = re.sub(r'[\\/:*?"<>|\r\n\t]+', ' ', str(title or '')).strip()
    clean = re.sub(r'\[[^\]]{0,40}\]', ' ', clean)  # 去掉汉化组等方括号标注
    clean = re.sub(r'\s+', ' ', clean).strip()
    if len(clean) > 16:
        clean = clean[:16].rstrip()
    return f'{idx:03d}' + (f'_{clean}' if clean else '')


def _common_prefix(values: list[str]) -> str:
    if not values:
        return ''
    prefix = values[0]
    for text in values[1:]:
        i = 0
        while i < min(len(prefix), len(text)) and prefix[i] == text[i]:
            i += 1
        prefix = prefix[:i]
        if not prefix:
            break
    return re.sub(r'[\s\[\]（）()·\-_—,，、]+$', '', prefix).strip()[:40]


def _write_jm_cbz(dest: Path, entries: list[dict[str, Any]], series: str,
                  title: str, writer: str, number: int, subfolders: bool) -> None:
    """把已下载的图片按短名写入 CBZ，并附一份 ComicInfo.xml。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix('.cbz.tmp')
    try:
        with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as out:
            for idx, item in enumerate(entries, 1):
                folder = (_jm_chapter_dir(item['title'], idx) + '/') if subfolders else ''
                for page_no, img in enumerate(item['images'], 1):
                    arcname = f'{folder}{page_no:05d}{img.suffix.lower()}'
                    out.write(img, arcname)
            out.writestr('ComicInfo.xml', _jm_comicinfo(series, title, writer, number))
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


def _pack_jm_downloads(root: Path, details: dict[str, dict[str, Any]],
                       order: list[str], out_root: Path, granular: str) -> None:
    """把本次 JM 任务下载的图片打包成 CBZ。

    granular == 'album': 所有话合并为一个 CBZ，内部按话建简短名子目录；
    granular == 'chapter': 每话单独一个 CBZ，内部扁平短名。
    """
    from collections import Counter
    entries = []
    for key in order:
        info = details.get(key) or {}
        images = _collect_images(root / key)
        if images:
            entries.append({'key': key, 'title': info.get('title') or key,
                            'images': images, 'index': info.get('index') or 0})
    if not entries:
        raise ValueError('没有下载到可打包的图片')

    works = Counter()
    writers = Counter()
    for e in entries:
        info = details.get(e['key']) or {}
        for w in (info.get('works') or []):
            if w:
                works[str(w).strip()] += 1
        author = str(info.get('writer') or '').strip()
        if author:
            writers[author] += 1
    titles = [e['title'] for e in entries]
    series = (works.most_common(1)[0][0] if works else '') or _common_prefix(titles) or titles[0][:40]
    writer = writers.most_common(1)[0][0] if writers else ''
    first_id = order[0].split('_', 1)[-1]
    folder = f'[JM{first_id}] {series}-{writer}' if writer else f'[JM{first_id}] {series}'
    dest_dir = out_root / _safe_name(folder)

    if granular == 'chapter':
        for idx, e in enumerate(entries, 1):
            info = details.get(e['key']) or {}
            number = int(info.get('index') or idx)
            dest = dest_dir / f'{_safe_name(series)}-{number}.cbz'
            _write_jm_cbz(dest, [e], series, e['title'], writer, number, False)
            job_log(f'打包完成：{dest.relative_to(out_root)}（{len(e["images"])} 页）')
    else:
        # 按作品标签分组，避免一次选中不同作品时被混进同一个 CBZ
        groups: dict[str, list[dict[str, Any]]] = {}
        for e in entries:
            info = details.get(e['key']) or {}
            ws = [str(w).strip() for w in (info.get('works') or []) if str(w).strip()]
            groups.setdefault(ws[0] if ws else series, []).append(e)
        for group_series, items in groups.items():
            first_id = items[0]['key'].split('_', 1)[-1]
            g_folder = (f'[JM{first_id}] {group_series}-{writer}' if writer
                        else f'[JM{first_id}] {group_series}')
            g_dir = out_root / _safe_name(g_folder)
            dest = g_dir / f'{_safe_name(group_series)}.cbz'
            _write_jm_cbz(dest, items, group_series, items[0]['title'], writer, 1, True)
            total = sum(len(x['images']) for x in items)
            job_log(f'打包完成：{dest.relative_to(out_root)}（{len(items)} 话 / 共 {total} 页）')


def run_jm_job(job_id: str, req: dict[str, Any]) -> None:
    jm = load_jmcomic()
    albums, photos = parse_ids(req['ids'], req['id_type'])
    if not albums and not photos:
        raise ValueError('没有解析到有效的 JM ID')

    fmt = req['format']
    granular = req.get('granularity') or 'album'
    job_log(f'任务开始：{req["ids"]} | 格式 {fmt} | 本子 {len(albums)} 个 / 章节 {len(photos)} 个')
    acc = active_jm()
    if acc:
        job_log(f'登录账号：{acc.get("label") or acc.get("username") or acc.get("mode")}')
        accounts.touch(acc['id'])

    option = build_option(fmt, req.get('image_format', 'jpg'), job_id)
    if fmt == 'cbz' and granular == 'chapter' and albums:
        job_log('按章打包：正在展开本子的章节列表...')
        photos = expand_album_to_photos(option, albums) + photos
        albums = []

    jm_out = output_dir_for('jm')
    work_root = WORK_DIR / job_id / 'jm'
    details: dict[str, dict[str, Any]] = {}
    if fmt == 'cbz':
        try:
            client = option.new_jm_client()
            for aid in albums:
                detail = client.get_album_detail(aid)
                details[f'album_{aid}'] = {
                    'title': detail.title, 'writer': ', '.join(detail.authors or []),
                    'works': list(detail.works or []), 'album_id': aid, 'index': 1,
                }
            for pid in photos:
                detail = client.get_photo_detail(pid)
                album = getattr(detail, 'from_album', None)
                details[f'photo_{pid}'] = {
                    'title': detail.title, 'writer': detail.author or '',
                    'works': list(getattr(album, 'works', None) or []) if album else [],
                    'album_id': str(getattr(album, 'id', None) or pid),
                    'index': int(getattr(detail, 'index', 0) or 0),
                }
        except Exception as exc:
            job_log(f'获取 JM 元数据失败（不影响下载）：{exc}')

    order: list[str] = []
    for kind, ids in (('album', albums), ('photo', photos)):
        for item_id in ids:
            key = f'{kind}_{item_id}'
            order.append(key)
            if fmt == 'cbz':
                option.dir_rule.base_dir = str(work_root / key)
            job_log(f'下载{"本子" if kind == "album" else "章节"} JM{item_id}')
            if kind == 'album':
                jm.download_album(item_id, option)
            else:
                jm.download_photo(item_id, option)

    if fmt == 'cbz':
        try:
            _pack_jm_downloads(work_root, details, order, jm_out, granular)
        finally:
            shutil.rmtree(WORK_DIR / job_id, ignore_errors=True)


def run_kmoe_job(job_id: str, req: dict[str, Any]) -> None:
    from . import kmoe_adapter as ka

    acc = accounts.get_active('kmoe', secrets=True)
    if not acc:
        raise ValueError('请先在「账号管理」里添加并启用 KMoe 账号（邮箱密码或 Cookie）')
    cookies = parse_cookies(acc.get('cookies', ''))
    if acc.get('mode') == 'password':
        if not (acc.get('username') and acc.get('password')):
            raise ValueError('KMoe 账号缺少邮箱或密码，请重新保存')
        job_log(f'KMoe 登录：{acc.get("label") or acc["username"]}')
        result = asyncio.run(ka.login(acc['username'], acc['password']))
        cookies = result['cookies']
        # 把登录得到的 Cookie 回写，避免每个任务重复登录
        accounts.save_account({
            'id': acc['id'], 'site': 'kmoe', 'mode': 'cookies',
            'label': acc.get('label') or acc['username'],
            'username': acc['username'], 'cookies': cookies,
        })
    else:
        if not cookies:
            raise ValueError('KMoe Cookie 为空，请重新粘贴')
        job_log(f'KMoe 使用已保存的 Cookie：{acc.get("label") or acc.get("username") or "默认"}')
    accounts.touch(acc['id'])

    ref = (req.get('kmoe_ref') or req.get('ids') or '').strip()
    if not ref:
        raise ValueError('请输入 KMoe 书号或链接')

    detail = asyncio.run(ka.get_detail(cookies, ref, req.get('mirror') or None))
    # Cookie 过期时站点仍返回详情，但卷列表为空；此时用保存的密码重新登录。
    if not detail['volumes'] and acc.get('username') and acc.get('password'):
        job_log('Cookie 可能已失效，尝试用保存的密码重新登录')
        result = asyncio.run(ka.login(acc['username'], acc['password']))
        cookies = result['cookies']
        accounts.save_account({
            'id': acc['id'], 'site': 'kmoe', 'mode': 'cookies',
            'label': acc.get('label') or acc['username'],
            'username': acc['username'], 'password': acc['password'],
            'cookies': cookies,
        })
        detail = asyncio.run(ka.get_detail(cookies, ref, req.get('mirror') or None))
    job_log(f'KMoe 漫画：{detail["title"]}（{detail["active_mirror"]}），共 {len(detail["volumes"])} 卷')
    if not detail['volumes']:
        raise ValueError('没有解析到卷列表')

    requested = [str(v) for v in (req.get('vol_ids') or [])]
    if requested:
        valid = {v['vol_id'] for v in detail['volumes']}
        vol_ids = [v for v in requested if v in valid]
        if not vol_ids:
            raise ValueError('选中的卷不在卷列表中')
    else:
        vol_ids = [v['vol_id'] for v in detail['volumes']]
    job_log(f'本次下载 {len(vol_ids)} 卷')

    # 每部作品单独一个目录：作品名-作者（作者取自作品详情）
    safe_series = re.sub(r'[\\/:*?"<>|]+', '_', detail['title']).strip() or 'KMoe'
    safe_writer = re.sub(r'[\\/:*?"<>|]+', '_', ', '.join(detail.get('authors') or [])).strip()
    folder_name = f'{safe_series}-{safe_writer}' if safe_writer else safe_series
    comic_dir = output_dir_for('kmoe') / folder_name
    comic_dir.mkdir(parents=True, exist_ok=True)
    job_log(f'输出目录：{comic_dir}')

    results = ka.run_job_sync(
        cookies, detail, vol_ids, comic_dir, WORK_DIR, job_id, kmoe_progress
    )
    for item in results:
        job_log(f'完成：{item["title"]} → {Path(item["path"]).name}（{item["pages"]} 页）')


def run_zlib_job(job_id: str, req: dict[str, Any]) -> None:
    from . import zlib_adapter as za

    acc = accounts.get_active('zlib', secrets=True)
    if not acc:
        raise ValueError('请先在「账号管理」里添加并启用 Z-Library 账号')
    tokens = zlib_tokens(acc)
    accounts.touch(acc['id'])

    ref = (req.get('zlib_ref') or req.get('ids') or '').strip()
    if not ref:
        raise ValueError('请输入 Z-Library 书籍链接、ID 或搜索结果')
    fmt = (req.get('format') or 'epub').strip().lower().lstrip('.')

    out_dir = output_dir_for('zlib')
    job_log(f'Z-Library 下载：{ref} | 格式 {fmt}')
    result = za.run_job_sync(ref, fmt, out_dir, WORK_DIR, job_id, zlib_progress, tokens)
    job_log(f'完成：{result["title"]} → {Path(result["path"]).name}（{result["size"]} 字节）')
    job_log(f'输出目录：{out_dir}')


def _snapshot_files() -> dict[str, float]:
    """输出目录里所有成品文件的 mtime 快照，用于任务结束后算出本次新增。"""
    snapshot: dict[str, float] = {}
    for base in (*OUTPUT_DIRS.values(), IMAGES_DIR):
        if not base.exists():
            continue
        for path in base.rglob('*'):
            if not path.is_file() or is_protected_path(path, base):
                continue
            try:
                snapshot[str(path.resolve())] = path.stat().st_mtime
            except OSError:
                continue
    return snapshot


def _record_job(job: dict[str, Any], req: dict[str, Any],
                before: dict[str, float]) -> None:
    """把一次任务新增的文件聚合成一条历史记录（20 卷也只记一条）。"""
    after = _snapshot_files()
    try:
        site = req.get('site', 'jm')
        new_paths = [
            path for path, mtime in after.items()
            if path not in before or before[path] != mtime
        ]
        files: list[dict[str, Any]] = []
        for path in new_paths:
            file_path = Path(path)
            try:
                stat = file_path.stat()
            except OSError:
                continue
            files.append({
                'key': file_key(file_path),
                'path': file_path.as_posix(),
                'name': file_path.name,
                'size': stat.st_size,
                'mtime': stat.st_mtime,
            })
        files.sort(key=lambda item: item['path'])
        if site == 'jm':
            title = req.get('ids', '') or 'JM 任务'
        elif site == 'kmoe':
            title = req.get('kmoe_ref', '') or 'KMoe 任务'
        else:
            title = req.get('zlib_ref', '') or 'Z-Library 任务'
        record = {
            'id': job['id'],
            'site': site,
            'title': title,
            'status': job['status'],
            'error': job.get('error'),
            'created': job.get('created'),
            'started': job.get('started'),
            'finished': job.get('finished'),
            'file_count': len(files),
            'total_size': sum(item['size'] for item in files),
            'files': files,
        }
        history.add(record)
    except Exception as exc:
        job_log(f'记录下载历史失败（不影响下载）：{exc}')


def run_job(job_id: str, req: dict[str, Any]) -> None:
    with jobs_lock:
        job = jobs.get(job_id)
    if job is None:
        return  # 已在队列中被取消
    token = current_job.set(job_id)
    before = _snapshot_files()
    try:
        job['status'] = 'running'
        job['started'] = time.time()
        job['progress'] = default_progress()
        site = req.get('site', 'jm')
        if site == 'kmoe':
            run_kmoe_job(job_id, req)
        elif site == 'zlib':
            run_zlib_job(job_id, req)
        else:
            run_jm_job(job_id, req)
        job['status'] = 'success'
        job_log('任务完成')
    except Exception as exc:
        job['status'] = 'failed'
        job['error'] = str(exc)
        job_log(f'任务失败：{exc}')
    finally:
        job['finished'] = time.time()
        with jobs_lock:
            job['progress'] = dict(job.get('progress') or {})
            job['progress']['percent'] = 100 if job['status'] == 'success' else job['progress'].get('percent', 0)
        _record_job(job, req, before)
        current_job.reset(token)
        trim_memory()


def submit_job(req: DownloadRequest) -> str:
    with jobs_lock:
        # 只保留最近的历史任务，避免长时间运行时 jobs 无限增长
        if len(jobs) > 200:
            for old_id, old in sorted(jobs.items(), key=lambda kv: kv[1]['created']):
                if old['status'] in ('queued', 'running'):
                    continue
                jobs.pop(old_id, None)
                if len(jobs) <= 150:
                    break
        job_id = uuid.uuid4().hex[:12]
        jobs[job_id] = {
            'id': job_id,
            'status': 'queued',
            'created': time.time(),
            'request': req.model_dump(),
            'logs': [],
            'error': None,
            'progress': default_progress(),
        }
    # 单线程池天然按顺序执行：可以连续提交，先来的先下
    executor.submit(run_job, job_id, req.model_dump())
    return job_id


def is_protected_path(path: Path, base: Path | None = None) -> bool:
    base = base or DOWNLOAD_ROOT
    try:
        rel = path.relative_to(base)
    except ValueError:
        return True
    return any(part.startswith('.') for part in rel.parts)


def resolve_download_path(key: str) -> Path:
    bases = dict(OUTPUT_DIRS)
    bases.update({'images': IMAGES_DIR, 'work': WORK_DIR, 'downloads': DOWNLOAD_ROOT})
    if ':' in key:
        prefix, rel = key.split(':', 1)
        base = bases.get(prefix)
        if base is None:
            raise HTTPException(status_code=400, detail='非法路径')
    else:
        # 兼容旧版 /api/file?path=output/xxx.cbz
        base, rel = DOWNLOAD_ROOT, key
    target = (base / rel).resolve()
    if target != base and base not in target.parents:
        raise HTTPException(status_code=400, detail='非法路径')
    if is_protected_path(target, base):
        raise HTTPException(status_code=400, detail='非法路径')
    if not target.is_file():
        raise HTTPException(status_code=404, detail='文件不存在')
    return target


def rss_mb() -> float:
    try:
        with open('/proc/self/statm') as f:
            pages = int(f.read().split()[1])
        return round(pages * os.sysconf('SC_PAGE_SIZE') / 1048576, 1)
    except Exception:
        return -1.0


def idle_gc_loop() -> None:
    while True:
        time.sleep(IDLE_GC_SECONDS)
        busy = any(j['status'] in ('queued', 'running') for j in jobs.values())
        if not busy:
            trim_memory()


threading.Thread(target=idle_gc_loop, name='idle-gc', daemon=True).start()


# ---- 搜索与封面代理 ---------------------------------------------------------

# JM 搜索/详情/封面属于轻量查询：用独立线程池 + 异步信号量隔离，
# 绝不与额度查询等接口共用 asyncio 默认线程池，避免 JM 站点慢时拖垮整个服务。
JM_QUERY_EXECUTOR = ThreadPoolExecutor(max_workers=3, thread_name_prefix='jmquery')
JM_QUERY_ASYNC_SEM = asyncio.Semaphore(3)
# JM 服务端一次可返回最多 80 条，本地按 16 条分页，避免前端一次渲染过多卡片发请求风暴
JM_SEARCH_PAGE_SIZE = 16
JM_SEARCH_SERVER_SIZE = 80
JM_SEARCH_CACHE: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
JM_SEARCH_CACHE_TTL = 300
QUOTA_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
QUOTA_CACHE_TTL = 120  # 秒；切换标签先给缓存值，点「刷新额度」强制回源
QUOTA_TIMEOUT = 15     # 秒；单次额度查询总超时


async def _run_jm_query(fn, *args):
    """在独立线程池里执行轻量 JM 查询，异步等待名额，不占用默认线程池。"""
    async with JM_QUERY_ASYNC_SEM:
        return await asyncio.wrap_future(JM_QUERY_EXECUTOR.submit(fn, *args))


def _jm_query_option() -> Any:
    """搜索/封面/详情用的轻量 option，不改动下载任务的共享登录态。"""
    option = load_jmcomic().JmOption.default()
    option.client.retry_times = 1
    meta = option.client.postman.src_dict.setdefault('meta_data', {})
    meta['timeout'] = 8  # 单次请求超时，避免站点慢时长期占住线程
    apply_auth(option)
    return option


def _jm_detail_info(aid: str) -> dict[str, Any]:
    """取 JM 本子详情；search 接口不带页数，详情页才返回 page_count。"""
    now = time.time()
    cached = JM_DETAIL_CACHE.get(aid)
    if cached and now - cached[0] < JM_DETAIL_CACHE_TTL:
        return cached[1]
    client = _jm_query_option().new_jm_client()
    detail = client.get_album_detail(aid)
    info = {
        'id': str(aid),
        'title': detail.name,
        'authors': list(detail.authors or []),
        'pages': int(detail.page_count or 0) or None,
        'tags': list(detail.tags or []),
    }
    if len(JM_DETAIL_CACHE) > 500:
        JM_DETAIL_CACHE.clear()
    JM_DETAIL_CACHE[aid] = (now, info)
    return info


def _gc_cover_cache(force: bool = False) -> int:
    """清理超过 COVER_CACHE_TTL_DAYS 天未访问的封面缓存，返回删除文件数。"""
    global _cover_gc_last
    now = time.time()
    if not force and now - _cover_gc_last < COVER_CACHE_GC_INTERVAL:
        return 0
    with _cover_gc_lock:
        if not force and now - _cover_gc_last < COVER_CACHE_GC_INTERVAL:
            return 0
        _cover_gc_last = now
        cutoff = now - COVER_CACHE_TTL_DAYS * 86400
        removed = 0
        try:
            for entry in COVER_CACHE_DIR.iterdir():
                if not entry.is_file():
                    continue
                try:
                    if entry.stat().st_mtime < cutoff:
                        entry.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    continue
        except OSError as exc:
            cover_log.warning('封面缓存清理失败：%s', exc)
            return 0
        if removed:
            cover_log.info('封面缓存清理：删除 %d 个超过 %d 天未访问的文件',
                           removed, COVER_CACHE_TTL_DAYS)
        return removed


def _jm_cover_bytes(aid: str) -> bytes | None:
    """下载 JM 缩略封面（_3x4）并缓存到隐藏目录，不进入成品/历史扫描。"""
    tmp = COVER_CACHE_DIR / f'jm_{aid}.jpg'
    if tmp.exists() and tmp.stat().st_size > 100:
        tmp.touch()
        return tmp.read_bytes()
    client = _jm_query_option().new_jm_client()
    try:
        client.download_album_cover(aid, str(tmp), size='_3x4')
        return tmp.read_bytes() if tmp.exists() and tmp.stat().st_size > 100 else None
    except Exception:
        tmp.unlink(missing_ok=True)
        return None


def _allowed_cover_host(site: str, host: str) -> bool:
    host = host.lower().rstrip('.')
    if site == 'kmoe':
        try:
            import kmoe.constants as kc
            domains = set(kc.MIRROR_DOMAINS)
        except Exception:
            domains = {'kxx.moe', 'kzz.moe', 'koz.moe'}
        return any(host == d or host.endswith('.' + d) for d in domains)

    from . import zlib_adapter as za
    domains = set(za.SEED_API_HOSTS) | set(za.DISCOVERY_HOSTS) | {za.CONTENT_DOMAIN}
    domains |= set(za._domains_cache.get('hosts') or [])
    domains |= set(za._domains_cache.get('domains') or [])
    if any(host == d or host.endswith('.' + d) for d in domains if d):
        return True
    # Z-Library 封面常挂在内容域或 CDN 上，域名会不定期更换
    return bool(re.search(r'(^|\.)(z-?library|zlib|z-lib)', host))


def _validate_cover_url(site: str, url: str) -> str:
    parsed = urlparse((url or '').strip())
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail='非法封面地址')
    host = parsed.hostname
    if not _allowed_cover_host(site, host):
        raise HTTPException(status_code=400, detail='封面域名不在允许列表')
    try:
        infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise HTTPException(status_code=400, detail='封面域名解析失败') from exc
    for family, _type, _proto, _canon, sockaddr in infos:
        try:
            if not ipaddress.ip_address(sockaddr[0]).is_global:
                raise HTTPException(status_code=400, detail='禁止访问内网地址')
        except ValueError:
            raise HTTPException(status_code=400, detail='非法封面地址') from None
    return parsed.geturl()


def _remote_cover_bytes(site: str, url: str) -> tuple[bytes, str]:
    safe_url = _validate_cover_url(site, url)
    key = hashlib.sha256(safe_url.encode('utf-8')).hexdigest()[:24]
    cache = COVER_CACHE_DIR / f'{site}_{key}.img'
    if cache.exists() and cache.stat().st_size > 100:
        cache.touch()
        return cache.read_bytes(), 'image/jpeg'
    import httpx
    with httpx.Client(
        headers={'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                              'AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36'},
        follow_redirects=False, timeout=8.0,
    ) as client:
        response = client.get(safe_url)
    if response.status_code >= 400 or response.is_redirect:
        raise HTTPException(status_code=404, detail='封面不可用')
    media = (response.headers.get('content-type') or '').split(';', 1)[0].strip().lower()
    if not media.startswith('image/') or len(response.content) > 4 * 1024 * 1024:
        raise HTTPException(status_code=404, detail='封面不可用')
    cache.write_bytes(response.content)
    return response.content, media


# ---- 路由 -------------------------------------------------------------------

@app.get('/', response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / 'index.html').read_text(encoding='utf-8'))


@app.post('/api/download')
def download(req: DownloadRequest) -> dict[str, str]:
    return {'job_id': submit_job(req)}


# 多站点账号库
@app.get('/api/accounts')
def list_accounts(site: str | None = None) -> list[dict[str, Any]]:
    return accounts.list_accounts(site)


@app.post('/api/accounts')
def save_account(payload: AccountPayload) -> dict[str, Any]:
    return accounts.save_account(payload.model_dump())


@app.delete('/api/accounts/{account_id}')
def remove_account(account_id: str) -> dict[str, Any]:
    return {'ok': accounts.delete_account(account_id)}


@app.post('/api/accounts/{account_id}/activate')
def activate_account(account_id: str) -> dict[str, Any]:
    acc = accounts.get_account(account_id)
    if acc is None:
        raise HTTPException(status_code=404, detail='账号不存在')
    accounts.set_active(acc['site'], account_id)
    if acc['site'] == 'jm':
        global _shared_option
        _shared_option = None
    return {'ok': True, 'account': accounts.get_account(account_id)}


@app.post('/api/accounts/{account_id}/test')
async def test_account(account_id: str) -> dict[str, Any]:
    acc = accounts.get_account(account_id, secrets=True)
    if acc is None:
        raise HTTPException(status_code=404, detail='账号不存在')
    if acc['site'] == 'jm':
        try:
            option = load_jmcomic().JmOption.default()
            if acc.get('mode') == 'password':
                option.auth.username = acc.get('username', '')
                option.auth.password = acc.get('password', '')
                option.login_with_option_auth(force=True)
                return {'ok': True, 'message': 'JM 登录成功，Cookie 已保存在运行内存中'}
            cookies = parse_cookies(acc.get('cookies', ''))
            if not cookies:
                return {'ok': False, 'message': 'Cookie 为空或格式不正确'}
            option.client.impl = 'html'
            option.auth.cookies = cookies
            option.auth.username = acc.get('username') or 'web_cookies'
            return {'ok': True, 'message': 'Cookie 已加载（网页端），过期需重新粘贴'}
        except Exception as exc:
            return {'ok': False, 'message': f'验证失败：{exc}'}

    if acc['site'] == 'zlib':
        from . import zlib_adapter as za
        try:
            if not (acc.get('username') and acc.get('password')):
                return {'ok': False, 'message': 'Z-Library 验证需要邮箱和密码'}
            return await asyncio.to_thread(za.test_login, acc['username'], acc['password'])
        except Exception as exc:
            return {'ok': False, 'message': f'验证失败：{exc}'}

    from . import kmoe_adapter as ka
    try:
        if acc.get('mode') == 'password':
            result = await ka.login(acc['username'], acc['password'])
            user = result.get('user') or {}
            return {'ok': True, 'message': f'KMoe 登录成功：{user.get("uin") or acc["username"]}',
                    'user': user}
        cookies = await kmoe_valid_cookies(acc)
        status = await ka.check_session(cookies)
        if status is None:
            return {'ok': False, 'message': '无法验证 KMoe 账号，请稍后重试'}
        return {'ok': True, 'message': '账号有效（Cookie 或密码登录均可用）', 'user': status}
    except Exception as exc:
        return {'ok': False, 'message': f'验证失败：{exc}'}


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


async def kmoe_valid_cookies(acc: dict[str, Any]) -> dict[str, str]:
    """返回可用的 KMoe Cookie：已存的先验证，失效则用保存的密码自动重登并回写。"""
    from . import kmoe_adapter as ka

    cookies = parse_cookies(acc.get('cookies', ''))
    if cookies and await ka.check_session(cookies) is not None:
        return cookies
    # Cookie 失效（或为空），有密码就重新登录
    if acc.get('username') and acc.get('password'):
        result = await ka.login(acc['username'], acc['password'])
        cookies = result['cookies']
        accounts.save_account({
            'id': acc['id'], 'site': 'kmoe', 'mode': 'cookies',
            'label': acc.get('label') or acc['username'],
            'username': acc['username'], 'password': acc['password'],
            'cookies': cookies,
        })
        accounts.touch(acc['id'])
        return cookies
    raise ValueError('KMoe Cookie 已失效且未保存密码，请在账号管理里重新添加账号（邮箱+密码）')


async def _query_quota(site: str) -> dict[str, Any]:
    """实际向站点查询额度（只读 profile / my 页面，不消耗额度）。"""
    acc = accounts.get_active(site, secrets=True)
    if not acc:
        return {'ok': False, 'site': site, 'message': f'尚未启用 {site} 账号，请先在账号管理里添加并启用'}
    if site == 'zlib':
        from . import zlib_adapter as za
        tokens = zlib_tokens(acc)
        payload = await asyncio.to_thread(za.profile, tokens, 8.0)
        user = payload.get('user') or {}
        today = _to_int(user.get('downloads_today'))
        limit = _to_int(user.get('downloads_limit'))
        remaining = max(0, limit - today) if limit else None
        text = (f'今日已下载 {today}/{limit} 本，剩余 {remaining} 本'
                if limit else '已登录，但站点未返回额度信息')
        return {
            'ok': True, 'site': site, 'text': text,
            'used': today, 'limit': limit, 'remaining': remaining,
            'unit': '本',
        }

    from . import kmoe_adapter as ka
    cookies = await kmoe_valid_cookies(acc)
    status = await ka.check_session(cookies)
    if status is None:
        return {'ok': False, 'site': site, 'message': '无法获取 KMoe 额度，请稍后重试'}
    free = float(status.get('quota_free_month') or 0)
    remaining = float(status.get('quota_remaining') or 0)
    extra = float(status.get('quota_extra') or 0)
    text = f'本月额度 {free:g} MB，剩余 {remaining:g} MB'
    if extra:
        text += f'（额外额度 {extra:g} MB）'
    return {
        'ok': True, 'site': site, 'text': text,
        'free_month': free, 'remaining': remaining, 'extra': extra,
        'unit': 'MB',
    }


@app.get('/api/quota/{site}')
async def get_quota(site: str, refresh: bool = Query(False)) -> dict[str, Any]:
    """额度查询：内存缓存 + 总超时 + 失败回退旧值，确保任何时候都能快速显示。"""
    if site not in ('zlib', 'kmoe'):
        raise HTTPException(status_code=400, detail='该站点不支持额度查询')
    cached = QUOTA_CACHE.get(site)
    if not refresh and cached and time.time() - cached[0] < QUOTA_CACHE_TTL:
        return dict(cached[1], cached=True)
    try:
        result = await asyncio.wait_for(_query_quota(site), timeout=QUOTA_TIMEOUT)
        QUOTA_CACHE[site] = (time.time(), result)
        return result
    except Exception as exc:
        if cached:
            stale = dict(cached[1], cached=True, stale=True)
            if stale.get('ok'):
                stale['text'] = str(stale.get('text') or '') + '（刷新失败，暂显示上次额度）'
            return stale
        reason = '查询超时' if isinstance(exc, asyncio.TimeoutError) else str(exc)
        return {'ok': False, 'site': site, 'message': f'额度查询失败：{reason}'}


# 旧接口兼容：映射到当前启用的 JM 账号
@app.get('/api/auth')
def get_auth() -> dict[str, Any]:
    acc = active_jm()
    result = accounts.public_account(acc) if acc else {
        'id': '', 'site': 'jm', 'mode': 'none', 'username': '',
        'has_password': False, 'has_cookies': False,
    }
    result['source'] = 'file' if acc else 'none'
    result['logged_in'] = False
    return result


@app.post('/api/auth')
def set_auth(cfg: AuthConfig) -> dict[str, Any]:
    global _shared_option
    existing = active_jm() or {}
    acc = accounts.save_account({
        'id': existing.get('id', ''), 'site': 'jm', 'mode': cfg.mode,
        'label': existing.get('label', '') or 'JM 默认账号',
        'username': cfg.username, 'password': cfg.password, 'cookies': cfg.cookies,
    })
    _shared_option = None
    return get_auth()


@app.delete('/api/auth')
def delete_auth() -> dict[str, Any]:
    global _shared_option
    acc = active_jm()
    if acc:
        accounts.delete_account(acc['id'])
    _shared_option = None
    return get_auth()


@app.post('/api/auth/test')
async def test_auth() -> dict[str, Any]:
    acc = active_jm()
    if not acc:
        return {'ok': False, 'message': '当前未配置 JM 登录凭证'}
    return await test_account(acc['id'])


# JM 简单搜索（关键词 / 车号，混搜标题、作者、标签）
@app.post('/api/jm/search')
async def jm_search(req: JmSearchRequest) -> dict[str, Any]:
    keyword = (req.keyword or '').strip()
    if not keyword:
        raise HTTPException(status_code=400, detail='请输入搜索关键词或车号')
    page = max(1, int(req.page or 1))

    def run() -> dict[str, Any]:
        # JM 服务端每页最多 80 条，本地按 16 条切片分页，控制前端卡片与请求数量
        server_page = ((page - 1) * JM_SEARCH_PAGE_SIZE) // JM_SEARCH_SERVER_SIZE + 1
        cache_key = (keyword, server_page)
        cached = JM_SEARCH_CACHE.get(cache_key)
        if cached and time.time() - cached[0] < JM_SEARCH_CACHE_TTL:
            sp_total, all_items = cached[1]
        else:
            client = _jm_query_option().new_jm_client()
            sp = client.search(keyword, page=server_page, main_tag=0, order_by='mr',
                               time='', category='', sub_category=None)
            sp_total = int(sp.total or 0)
            all_items = []
            for aid, info in sp.content:
                category = info.get('category')
                all_items.append({
                    'id': str(aid),
                    'title': str(info.get('name') or ''),
                    'author': str(info.get('author') or ''),
                    'category': (category.get('title') or '') if isinstance(category, dict) else '',
                    'tags': list(info.get('tags') or []),
                    'pages': None,  # 搜索列表不返回页数，前端按卡片懒加载 /api/jm/detail
                    'cover': f'/api/cover?site=jm&id={aid}',
                })
            if len(JM_SEARCH_CACHE) > 60:
                JM_SEARCH_CACHE.clear()
            JM_SEARCH_CACHE[cache_key] = (time.time(), (sp_total, all_items))

        offset = ((page - 1) * JM_SEARCH_PAGE_SIZE) % JM_SEARCH_SERVER_SIZE
        items = all_items[offset:offset + JM_SEARCH_PAGE_SIZE]
        return {
            'results': items,
            'total': sp_total,
            'total_pages': max(1, (sp_total + JM_SEARCH_PAGE_SIZE - 1) // JM_SEARCH_PAGE_SIZE),
            'current_page': page,
            'page_size': JM_SEARCH_PAGE_SIZE,
        }

    return await _run_jm_query(run)


@app.get('/api/jm/detail/{album_id}')
async def jm_detail(album_id: str) -> dict[str, Any]:
    """供搜索结果卡片懒加载总页数等详情。"""
    if not re.fullmatch(r'\d+', album_id or ''):
        raise HTTPException(status_code=400, detail='非法 JM 车号')
    try:
        return await _run_jm_query(_jm_detail_info, album_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# 统一封面代理：JM 由车号生成，KMoe / Z-Library 走白名单代理并缓存
@app.get('/api/cover')
async def get_cover(site: str, id: str = '', url: str = '') -> Response:
    site = (site or '').lower()
    await asyncio.to_thread(_gc_cover_cache)
    if site == 'jm':
        if not re.fullmatch(r'\d+', id or ''):
            raise HTTPException(status_code=400, detail='非法 JM 车号')
        data = await _run_jm_query(_jm_cover_bytes, id)
        if not data:
            raise HTTPException(status_code=404, detail='封面获取失败')
        return Response(data, media_type='image/jpeg',
                        headers={'Cache-Control': 'public, max-age=86400'})
    if site not in ('kmoe', 'zlib'):
        raise HTTPException(status_code=400, detail='未知站点')
    if not url:
        raise HTTPException(status_code=404, detail='缺少封面地址')
    try:
        data, media = await asyncio.to_thread(_remote_cover_bytes, site, url)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f'封面获取失败：{exc}') from exc
    return Response(data, media_type=media,
                    headers={'Cache-Control': 'public, max-age=86400'})


# KMoe 搜索
@app.post('/api/kmoe/search')
async def kmoe_search(req: KmoeSearchRequest) -> dict[str, Any]:
    acc = accounts.get_active('kmoe', secrets=True)
    if not acc:
        raise HTTPException(status_code=400, detail='请先添加并启用 KMoe 账号')
    from . import kmoe_adapter as ka
    try:
        cookies = await kmoe_valid_cookies(acc)
        return await ka.search(cookies, req.keyword, page=req.page,
                               language=req.language, preferred_mirror=req.mirror or None)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# KMoe 卷列表
@app.post('/api/kmoe/detail')
async def kmoe_detail(req: KmoeDetailRequest) -> dict[str, Any]:
    acc = accounts.get_active('kmoe', secrets=True)
    if not acc:
        raise HTTPException(status_code=400, detail='请先添加并启用 KMoe 账号')
    from . import kmoe_adapter as ka
    try:
        if acc.get('mode') == 'password':
            login_result = await ka.login(acc['username'], acc['password'])
            cookies = login_result['cookies']
            accounts.save_account({
                'id': acc['id'], 'site': 'kmoe', 'mode': 'cookies',
                'label': acc.get('label') or acc['username'],
                'username': acc['username'], 'cookies': cookies,
            })
        else:
            cookies = parse_cookies(acc.get('cookies', ''))
        return await ka.get_detail(cookies, req.ref, req.mirror or None)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# Z-Library 网关自检：探测当前哪些 API 网关 / 内容域名可达
@app.get('/api/zlib/diagnose')
def zlib_diagnose() -> dict[str, Any]:
    from . import zlib_adapter as za
    try:
        return za.diagnose()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# Z-Library 简单搜索（按格式过滤，默认 EPUB）
@app.post('/api/zlib/search')
async def zlib_search(req: ZlibSearchRequest) -> dict[str, Any]:
    from . import zlib_adapter as za
    acc = accounts.get_active('zlib', secrets=True)
    tokens = None
    if acc:
        try:
            tokens = zlib_tokens(acc)
            accounts.touch(acc['id'])
        except Exception:
            tokens = None  # 搜索本身不需要登录
    try:
        return za.search(req.query, req.format or 'epub', req.limit, tokens)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get('/api/jobs')
def list_jobs() -> list[dict[str, Any]]:
    with jobs_lock:
        queued = sorted(
            (j for j in jobs.values() if j['status'] == 'queued'),
            key=lambda x: x['created'],
        )
        positions = {j['id']: i + 1 for i, j in enumerate(queued)}
        return [
            {
                'id': j['id'], 'status': j['status'], 'created': j['created'],
                'finished': j.get('finished'), 'ids': j['request'].get('ids'),
                'ref': (j['request'].get('kmoe_ref') or j['request'].get('zlib_ref') or ''),
                'site': j['request'].get('site', 'jm'),
                'format': j['request'].get('format'),
                'progress': j.get('progress', {}),
                'error': j.get('error'),
                'queue_position': positions.get(j['id']),
            }
            for j in sorted(jobs.values(), key=lambda x: -x['created'])[:30]
        ]


@app.delete('/api/jobs/{job_id}')
def cancel_job(job_id: str) -> dict[str, Any]:
    """只能取消尚未开始的排队任务；正在下载的任务不可中断。"""
    with jobs_lock:
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail='任务不存在')
        if job['status'] != 'queued':
            raise HTTPException(status_code=400, detail='只能取消排队中的任务')
        jobs.pop(job_id, None)
    return {'ok': True}


@app.get('/api/jobs/{job_id}')
def get_job(job_id: str) -> dict[str, Any]:
    with jobs_lock:
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail='任务不存在')
        return dict(job)


# 下载历史：按任务聚合，持久化在 downloads/.history.json
@app.get('/api/history')
def list_history() -> list[dict[str, Any]]:
    return history.list_records()


@app.delete('/api/history')
def clear_history(site: str | None = None) -> dict[str, Any]:
    return {'ok': True, 'deleted': history.clear(site)}


@app.delete('/api/history/{record_id}')
def delete_history(record_id: str) -> dict[str, Any]:
    if not history.delete(record_id):
        raise HTTPException(status_code=404, detail='记录不存在')
    return {'ok': True}


@app.get('/api/files')
def list_files() -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for base in (*OUTPUT_DIRS.values(), IMAGES_DIR):
        for path in base.rglob('*'):
            if not path.is_file() or is_protected_path(path, base):
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            stat = path.stat()
            result.append({
                'path': file_key(path),
                'name': path.name, 'size': stat.st_size, 'mtime': stat.st_mtime,
            })
    result.sort(key=lambda x: -x['mtime'])
    return result[:300]


@app.get('/api/file')
def get_file(path: str) -> FileResponse:
    return FileResponse(resolve_download_path(path), filename=Path(path).name)


@app.get('/api/health')
def health() -> dict[str, Any]:
    return {
        'status': 'ok', 'rss_mb': rss_mb(),
        'idle_timeout_minutes': float(os.getenv('IDLE_TIMEOUT_MINUTES', '5')),
        'output_dirs': {site: str(path) for site, path in OUTPUT_DIRS.items()},
    }
