"""KMoe（kxx/kzz/koz 等镜像）下载适配层。

用 holdjun/kmoe 作为嵌入库：登录、镜像故障转移、下载 EPUB，
再把 EPUB 按 OPF 阅读顺序解包为图片并打包成标准 CBZ。
"""
from __future__ import annotations

import asyncio
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.svg')


def _kmoe() -> Any:
    """延迟导入，保持容器待机时不加载重依赖。

    kmoe 的 __init__.py 是空的，子模块必须显式导入，否则
    `kmoe.models` / `kmoe.client` 等属性在运行时不存在。
    """
    import kmoe
    import kmoe.auth
    import kmoe.client
    import kmoe.comic
    import kmoe.constants
    import kmoe.download
    import kmoe.models
    import kmoe.parser
    import kmoe.search
    return kmoe


def parse_book_ref(text: str) -> str:
    """从 'https://koz.moe/c/c4b42c.htm' 或 '18488' 中取出详情页 ID。"""
    raw = (text or '').strip()
    match = re.search(r'/c/([^/?#]+?)\.htm', raw)
    if match:
        return match.group(1)
    match = re.search(r'([0-9A-Za-z]+)', raw)
    return match.group(1) if match else raw


def _abs_url(url: str, domain: str) -> str:
    """KMoe 返回的封面可能是相对路径，统一成 https 绝对地址供封面代理使用。"""
    url = (url or '').strip()
    if not url:
        return ''
    if url.startswith('//'):
        return 'https:' + url
    if url.startswith('/'):
        return f'https://{domain}{url}'
    if not re.match(r'^https?://', url, re.IGNORECASE):
        return f'https://{domain}/{url}'
    return url


def make_client(cookies: dict[str, str] | None = None, preferred_mirror: str | None = None) -> Any:
    kmoe = _kmoe()
    from dataclasses import replace

    config = kmoe.models.AppConfig()
    if preferred_mirror:
        config = replace(config, preferred_mirror=preferred_mirror)
    client = kmoe.client.KmoeClient(config)
    if cookies:
        client.set_cookies(cookies)
    return client


async def login(username: str, password: str) -> dict[str, Any]:
    kmoe = _kmoe()
    client = make_client()
    try:
        status = await kmoe.auth.login(client, username, password)
        return {
            'cookies': client.get_cookies(),
            'user': status.model_dump(),
        }
    finally:
        await client.close()


async def check_session(cookies: dict[str, str]) -> dict[str, Any] | None:
    kmoe = _kmoe()
    client = make_client(cookies)
    try:
        home = await client.get(kmoe.constants.URLTemplate.HOME)
        html = home.text
        if 'login.php' in html and 'my.php' not in html:
            return None
        result: dict[str, Any] = {'valid': True}
        try:
            my = await client.get(kmoe.constants.URLTemplate.MY)
            free, remaining, extra = kmoe.parser.parse_my_page_quota(my.text)
            result.update({
                'quota_free_month': free,
                'quota_remaining': remaining,
                'quota_extra': extra,
            })
        except Exception:
            pass
        return result
    finally:
        await client.close()


async def search(cookies: dict[str, str], keyword: str, page: int = 1,
                 language: str = 'all', preferred_mirror: str | None = None) -> dict[str, Any]:
    """搜索漫画。language: all/ch/jp/en/oth；返回统一结果，含语言标签以区分同一作品的多语言版本。"""
    kmoe = _kmoe()
    client = make_client(cookies, preferred_mirror)
    try:
        response = await kmoe.search.search(client, keyword, page=page, language=language)
        domain = getattr(client, 'active_mirror', '') or kmoe.constants.MIRROR_DOMAINS[0]
        results = []
        for item in response.results:
            results.append({
                'comic_id': item.comic_id,
                'title': item.title,
                'authors': list(item.authors or []),
                'cover_url': _abs_url(item.cover_url, domain),
                'language': item.language or '',
                'status': item.status or '',
                'last_update': item.last_update or '',
                'score': item.score,
                'pages': None,
            })
        return {
            'results': results,
            'total_pages': response.total_pages,
            'current_page': response.current_page,
            'active_mirror': domain,
        }
    finally:
        await client.close()


def comicinfo_xml(series: str, title: str, writer: str, number: int) -> bytes:
    """生成只含四个字段的 ComicInfo.xml：Series / Title / Writer / Number。"""
    def esc(value: str) -> str:
        return (value.replace('&', '&amp;').replace('<', '&lt;')
                .replace('>', '&gt;').replace('"', '&quot;'))

    xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ComicInfo>\n'
        f'  <Series>{esc(series)}</Series>\n'
        f'  <Title>{esc(title)}</Title>\n'
        f'  <Writer>{esc(writer)}</Writer>\n'
        f'  <Number>{int(number)}</Number>\n'
        '</ComicInfo>\n'
    )
    return xml.encode('utf-8')


def _volume_dict(v: Any) -> dict[str, Any]:
    return {
        'vol_id': str(v.vol_id),
        'title': v.title,
        'pages': int(v.file_count or 0),
        'size_epub_mb': float(v.size_epub_mb or 0),
        'size_mobi_mb': float(v.size_mobi_mb or 0),
    }


def _voldata_to_dicts(voldata: list[Any]) -> list[dict[str, Any]]:
    """把新版 /data_book.php 返回的 voldata 数组转成统一卷结构。

    字段位置沿用站点约定：[0]=卷ID [5]=标题 [7]=页数
    [9]=MOBI 大小(MB) [11]=EPUB 大小(MB)。
    """
    result: list[dict[str, Any]] = []
    for row in voldata:
        if not isinstance(row, (list, tuple)) or len(row) < 8:
            continue

        def integer(index: int) -> int:
            try:
                return int(float(row[index]))
            except (ValueError, TypeError, IndexError):
                return 0

        def decimal(index: int) -> float:
            try:
                return float(row[index])
            except (ValueError, TypeError, IndexError):
                return 0.0

        result.append({
            'vol_id': str(row[0]),
            'title': str(row[5]),
            'pages': integer(7) or integer(6),
            'size_epub_mb': decimal(11),
            'size_mobi_mb': decimal(9),
        })
    return result


async def get_detail(cookies: dict[str, str], book_ref: str,
                     preferred_mirror: str | None = None) -> dict[str, Any]:
    kmoe = _kmoe()
    comic_id = parse_book_ref(book_ref)
    client = make_client(cookies, preferred_mirror)
    try:
        response = await client.get(kmoe.constants.URLTemplate.COMIC_DETAIL,
                                    comic_id=comic_id)
        html = response.text
        meta = kmoe.parser.parse_comic_detail(html).meta

        # 新站点：卷数据在页面 JS 的 Kmoe.book(dispBook, "<token>") 里，
        # 通过 /data_book.php?h=<token> 获取 JSON。旧站点则走 book_data.php。
        volumes: list[dict[str, Any]] = []
        token_match = re.search(
            r'Kmoe\.book\s*\(\s*dispBook\s*,\s*"([^"]+)"', html
        )
        if token_match:
            data_response = await client.get(
                'https://{domain}/data_book.php?h=' + token_match.group(1)
            )
            data = data_response.json()
            volumes = _voldata_to_dicts(data.get('voldata') or [])
        else:
            book_data_path = kmoe.parser.extract_book_data_url(html)
            if book_data_path:
                vol_response = await client.get('https://{domain}' + book_data_path)
                volumes = [
                    _volume_dict(v)
                    for v in kmoe.parser.parse_volume_data(vol_response.text)
                ]

        domain = getattr(client, 'active_mirror', '') or kmoe.constants.MIRROR_DOMAINS[0]
        return {
            'comic_id': comic_id,
            'book_id': str(meta.book_id),
            'title': meta.title,
            'authors': list(meta.authors or []),
            'cover_url': _abs_url(meta.cover_url, domain),
            'active_mirror': domain,
            'volumes': volumes,
        }
    finally:
        await client.close()


def _detail_from_dict(detail: dict[str, Any]) -> Any:
    kmoe = _kmoe()
    vols = [
        kmoe.models.Volume(
            vol_id=v['vol_id'], title=v['title'],
            file_count=int(v.get('pages') or 0),
            size_epub_mb=float(v.get('size_epub_mb') or 0),
            size_mobi_mb=float(v.get('size_mobi_mb') or 0),
        )
        for v in detail['volumes']
    ]
    meta = kmoe.models.ComicMeta(
        book_id=detail['book_id'], comic_id=detail['comic_id'],
        title=detail['title'], authors=list(detail.get('authors') or []),
        status='', region='', language='', categories=[], score=None,
        cover_url=detail.get('cover_url', ''), description='',
    )
    return kmoe.models.ComicDetail(meta=meta, volumes=vols)


async def download_epub(client: Any, detail: dict[str, Any], vol_id: str,
                        dest: Path, on_progress: Callable[[int, int], None]) -> Path:
    kmoe = _kmoe()
    detail_obj = _detail_from_dict(detail)
    urls = await kmoe.download.get_download_urls(
        client, detail['book_id'], vol_id, kmoe.constants.DownloadFormat.EPUB
    )
    last_error: Exception | None = None
    for url in urls:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            received = 0
            total = 0

            def chunk(n: int) -> None:
                nonlocal received
                received += n
                on_progress(received, total)

            def size(n: int) -> None:
                nonlocal total
                total = n
                on_progress(received, total)

            await client.download_file(url, dest, progress_callback=chunk, total_callback=size)
            return dest
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f'EPUB 下载失败：{last_error}')


def _local_tag(tag: str) -> str:
    return tag.rsplit('}', 1)[-1]


def _normalize_zip_path(base: str, href: str) -> str:
    """把 OPF/XHTML 里的相对路径解析成压缩包内的路径。"""
    href = unquote((href or '').split('#', 1)[0].split('?', 1)[0])
    if not href:
        return ''
    if href.startswith('/'):
        parts = href.split('/')
    else:
        parts = (base.split('/') if base else []) + href.split('/')
    result: list[str] = []
    for part in parts:
        if not part or part == '.':
            continue
        if part == '..':
            if result:
                result.pop()
            continue
        result.append(part)
    return '/'.join(result)


def _images_in_xhtml(zf: zipfile.ZipFile, name: str) -> list[str]:
    """按文档顺序取 XHTML 页面里的 img src 与 SVG image href。"""
    try:
        root = ET.fromstring(zf.read(name))
    except Exception:
        return []
    found: list[str] = []
    for el in root.iter():
        tag = _local_tag(el.tag)
        if tag not in ('img', 'image'):
            continue
        for attr in ('src', 'href', '{http://www.w3.org/1999/xlink}href'):
            value = el.get(attr)
            if value and value.lower().endswith(IMAGE_EXTS):
                found.append(value)
                break
    return found


def epub_images_in_order(zf: zipfile.ZipFile) -> list[str]:
    """返回 EPUB 内图片的压缩包路径，按 OPF spine 阅读顺序排列。

    兼容两种结构：
    1. spine 直接指向图片（老式扫描版）
    2. spine 指向 XHTML 页面，图片在页面里按 <img> / SVG <image> 出现
    """
    names = set(zf.namelist())
    container_name = next((n for n in names if n.lower().endswith('container.xml')), None)
    opf_path = ''
    if container_name:
        try:
            root = ET.fromstring(zf.read(container_name))
            for el in root.iter():
                if _local_tag(el.tag) == 'rootfile' and el.get('full-path'):
                    opf_path = el.get('full-path')
                    break
        except Exception:
            pass
    if not opf_path or opf_path not in names:
        opf_path = next((n for n in names if n.lower().endswith('.opf')), '')

    base = Path(opf_path).parent.as_posix() if opf_path else ''
    if base == '.':
        base = ''

    manifest: dict[str, tuple[str, str]] = {}
    spine: list[str] = []
    cover_href = ''
    if opf_path and opf_path in names:
        try:
            opf = ET.fromstring(zf.read(opf_path))
            for el in opf.iter():
                tag = _local_tag(el.tag)
                if tag == 'item' and el.get('id') and el.get('href'):
                    manifest[el.get('id')] = (
                        unquote(el.get('href')),
                        (el.get('media-type') or '').lower(),
                    )
                elif tag == 'meta' and el.get('name') == 'cover' and el.get('content'):
                    cover_href = el.get('content')  # 先记 id，manifest 解析完再取 href
            for el in opf.iter():
                if _local_tag(el.tag) == 'itemref' and el.get('idref'):
                    spine.append(el.get('idref'))
            # cover meta 的 content 是 manifest id，此时才能解析成 href
            if cover_href and cover_href in manifest:
                cover_href = manifest[cover_href][0]
            else:
                cover_href = ''
        except Exception:
            pass

    resolved: list[str] = []
    seen: set[str] = set()

    def add(candidate: str) -> None:
        if candidate in names and candidate not in seen:
            resolved.append(candidate)
            seen.add(candidate)

    # 封面优先，即便 OPF 里没有写进 spine
    add(_normalize_zip_path(base, cover_href))

    for item_id in spine:
        href, media_type = manifest.get(item_id, ('', ''))
        if not href:
            continue
        path = _normalize_zip_path(base, href)
        if path.lower().endswith(IMAGE_EXTS):
            add(path)
        elif 'html' in media_type or path.lower().endswith(('.html', '.xhtml', '.htm')):
            for img in _images_in_xhtml(zf, path):
                add(_normalize_zip_path(Path(path).parent.as_posix(), img))

    if not resolved:
        for name in sorted(names):
            if name.lower().endswith(IMAGE_EXTS):
                add(name)
    return resolved


def epub_to_cbz(epub: Path, cbz: Path, comic_info: bytes | None = None) -> int:
    """把 EPUB 中的图片按阅读顺序打包成标准 CBZ，返回图片数。

    comic_info 非空时写入 ComicInfo.xml（Series/Title/Writer/Number）。
    """
    if not zipfile.is_zipfile(epub):
        raise RuntimeError('下载文件不是有效的 EPUB（ZIP）')
    cbz.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(epub) as src:
        ordered = epub_images_in_order(src)
        if not ordered:
            raise RuntimeError('EPUB 中没有找到图片')
        with zipfile.ZipFile(cbz, 'w', zipfile.ZIP_DEFLATED) as out:
            for name in ordered:
                ext = Path(name).suffix.lower()
                if ext == '.jpeg':
                    ext = '.jpg'
                out.writestr(f'{count + 1:05d}{ext}', src.read(name))
                count += 1
            if comic_info:
                out.writestr('ComicInfo.xml', comic_info)
    return count


def run_job_sync(cookies: dict[str, str], detail: dict[str, Any], vol_ids: list[str],
                 out_dir: Path, work_dir: Path, job_id: str,
                 on_progress: Callable[[str, int, int, str], None]) -> list[dict[str, Any]]:
    """同步入口：在线程池里跑异步下载，逐卷下载 EPUB 并转 CBZ。"""
    kmoe = _kmoe()

    async def runner() -> list[dict[str, Any]]:
        client = make_client(cookies, detail.get('active_mirror'))
        results: list[dict[str, Any]] = []
        series = detail.get('title') or 'KMoe'
        writer = ', '.join(detail.get('authors') or [])
        # 卷序号取该卷在整部作品卷列表中的位置（1 起），而非本次勾选的顺序
        vol_number = {v['vol_id']: i for i, v in enumerate(detail['volumes'], 1)}
        try:
            for index, vol_id in enumerate(vol_ids, 1):
                vol = next((v for v in detail['volumes'] if v['vol_id'] == vol_id), None)
                title = vol['title'] if vol else vol_id
                on_progress('volume', index, len(vol_ids), f'正在下载：{title}')

                epub = work_dir / f'{job_id}_{vol_id}.epub'
                epub.unlink(missing_ok=True)

                def progress(done: int, total: int, _v=vol_id, _t=title) -> None:
                    on_progress('bytes', done, total, _t)

                await download_epub(client, detail, vol_id, epub, progress)
                on_progress('convert', index, len(vol_ids), f'正在转换为 CBZ：{title}')

                # 文件名规则：作品名-Number.cbz（Number 为真实卷序号）
                safe_series = re.sub(r'[\\/:*?"<>|]+', '_', series).strip() or 'KMoe'
                number = vol_number.get(vol_id, index)
                cbz = out_dir / f'{safe_series}-{number}.cbz'
                info = comicinfo_xml(series, title, writer, number)
                pages = epub_to_cbz(epub, cbz, info)
                epub.unlink(missing_ok=True)
                results.append({
                    'vol_id': vol_id, 'title': title, 'path': str(cbz),
                    'pages': pages, 'size': cbz.stat().st_size,
                })
                on_progress('volume', index, len(vol_ids), f'已完成：{title}')
        finally:
            await client.close()
        return results

    return asyncio.run(runner())
