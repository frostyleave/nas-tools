import asyncio
import base64
import hashlib
import html
import ipaddress
import os
import re
import shutil
import socket
from pathlib import Path
from typing import Annotated
from urllib.parse import unquote, urljoin, urlparse, urlunparse

import aiohttp
from cachebox import TTLCache
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

import log
from app.helper.db_helper import DbHelper
from app.middleware.security import (
    auth_check,
    get_current_user,
    get_current_user_by_cookie,
)
from app.models.user import LEVEL_OPERATOR, LEVEL_SYSADMIN, LEVEL_USER
from app.modules.system.backup import Backup
from app.utils import PathUtils, SystemUtils
from app.utils.async_request import get_async_session
from app.utils.image_sign import verify_image_signature
from app.utils.types import OsType
from config import Config

# 工具/文件路由
utility_router = APIRouter(
    dependencies=[Depends(get_current_user)]
)

# 图片中转路由：图片由 <img> 标签或外部消息客户端直接加载，无法携带请求头。
# /img 依靠 URL 签名限制目标地址；站点图标只在本站页面加载，使用 Cookie 校验登录态。
image_router = APIRouter()

# ------------------------
# 常量
# ------------------------
# 图片中转响应大小上限（20MB）
MAX_IMAGE_SIZE = 20 * 1024 * 1024
# 图片中转最多跟随的重定向次数
MAX_IMAGE_REDIRECTS = 3
# 上传文件大小上限（2GB）
MAX_UPLOAD_SIZE = 2 * 1024 * 1024 * 1024

# 豆瓣图片域名，前端只会上送这类地址
DOUBAN_IMG_HOST_RE = re.compile(r"^img\d+\.doubanio\.com$")
DOUBAN_REFERER = "https://movie.douban.com/"

# Bangumi 图片域名
BANGUMI_IMG_HOST_RE = re.compile(r"^(?:[a-z0-9-]+\.)?bgm\.tv$")
BANGUMI_REFERER = "https://bgm.tv/"

# 站点图片中转的内存缓存：按总字节数限制，避免大图占满内存
IMAGE_CACHE_MAX_BYTES = 64 * 1024 * 1024
IMAGE_CACHE_TTL = 24 * 3600
_image_cache = TTLCache(
    maxsize=IMAGE_CACHE_MAX_BYTES,
    global_ttl=IMAGE_CACHE_TTL,
    getsizeof=lambda key, value: len(value[0]))


# ------------------------
# 目录浏览
# ------------------------
def _list_root_dirs() -> list[str]:
    """列出根目录：Windows 为盘符，其他系统为 / 下的条目"""
    if SystemUtils.get_system() == OsType.WINDOWS:
        partitions = SystemUtils.get_windows_drives()
        if partitions:
            return partitions
        return [os.path.join("C:/", name) for name in os.listdir("C:/")]
    return [os.path.join("/", name) for name in os.listdir("/")]


def _build_dir_items(dirs: list[str], show_files: bool) -> list[str]:
    """把目录/文件路径转换成 jqueryFileTree 的 li 节点"""
    items = []
    for path in dirs:
        name = os.path.basename(path) or path
        rel_path = path.replace("\\", "/")
        # 文件名可能来自下载内容，拼入 HTML 前必须转义
        rel_name = html.escape(name.replace("\\", "/"))
        if os.path.isdir(path):
            items.append('<li class="directory collapsed"><a rel="{}">{}</a></li>'.format(
                html.escape(f"{rel_path}/", quote=True), rel_name))
        elif show_files:
            ext = html.escape(os.path.splitext(name)[1][1:], quote=True)
            items.append(f'<li class="file ext_{ext}"><a rel="{html.escape(rel_path, quote=True)}">{rel_name}</a></li>')
    return items


def _collect_dir_items(in_dir: str, show_files: bool) -> list[str]:
    """
    遍历目标目录并生成 li 节点

    目录可能位于网络存储上，listdir/isdir 可能较慢，统一放到线程池执行。
    """
    if not in_dir or in_dir == "/":
        dirs = _list_root_dirs()
    else:
        target = os.path.normpath(in_dir)
        if not os.path.isdir(target):
            target = os.path.dirname(target)
        dirs = [os.path.join(target, name) for name in os.listdir(target)]
    return _build_dir_items(dirs, show_files)


@utility_router.post("/dirlist")
@auth_check(LEVEL_OPERATOR)
async def dirlist(request: Request) -> Response:
    """
    目录事件响应（供前端 jqueryFileTree 使用）
    """
    items: list[str] = []
    error: str | None = None
    try:
        form = await request.form()
        in_dir = unquote(form.get("dir") or "")
        items = await run_in_threadpool(
            _collect_dir_items, in_dir, form.get("filter") != "HIDE_FILES_FILTER")
    except Exception as err:
        log.exception("[App]加载路径失败: ")
        error = str(err)

    content = f'<ul class="jqueryFileTree" style="display: none;">{"".join(items)}</ul>'
    if error:
        content += f"加载路径失败: {html.escape(error)}"
    return Response(content=content, media_type="text/html")


# ------------------------
# 文件上传
# ------------------------
def _copy_to_file(source, file_path: Path):
    """把上传的临时文件分块复制到目标路径"""
    with open(file_path, "wb") as dest:
        shutil.copyfileobj(source, dest, length=1024 * 1024)


async def _save_upload(upload_file: UploadFile, file_path: Path):
    """校验大小后在线程池写盘，避免阻塞事件循环"""
    if upload_file.size is not None and upload_file.size > MAX_UPLOAD_SIZE:
        raise ValueError("文件超过大小限制")
    await run_in_threadpool(_copy_to_file, upload_file.file, file_path)
    if os.path.getsize(file_path) > MAX_UPLOAD_SIZE:
        raise ValueError("文件超过大小限制")


@utility_router.post("/upload")
@auth_check(LEVEL_USER)
async def upload(request: Request):
    """
    上传文件到服务器临时目录
    """
    file_path = None
    try:
        form = await request.form()
        files = form.get("file")
        if not isinstance(files, UploadFile) or not files.filename:
            return {"code": 1, "msg": "未获取到上传文件", "filepath": ""}

        # 只保留文件名，防止 ../、绝对路径、Windows 盘符等路径穿越
        file_name = PathUtils.safe_filename(files.filename)
        if not file_name:
            log.warn(f"【Security】非法的上传文件名: {files.filename}")
            return {"code": 1, "msg": "文件名无效", "filepath": ""}

        temp_path = Path(Config().get_temp_path()).resolve()
        temp_path.mkdir(parents=True, exist_ok=True)
        file_path = (temp_path / file_name).resolve()
        # 二次校验：解析后必须仍位于临时目录内
        if not PathUtils.is_within_dir(file_path, temp_path) or file_path.parent != temp_path:
            log.warn(f"【Security】非法的上传文件名: {files.filename}")
            return {"code": 1, "msg": "文件名无效", "filepath": ""}

        await _save_upload(files, file_path)
        return {"code": 0, "filepath": str(file_path)}
    except Exception as err:
        # 清理写了一半的文件
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError as e:
                print(e)
        log.exception("[App]文件上传失败: ")
        return {"code": 1, "msg": str(err), "filepath": ""}


# ------------------------
# 配置备份
# ------------------------
@utility_router.post("/backup")
@auth_check(LEVEL_SYSADMIN)
def backup() -> Response:
    """
    备份用户设置文件

    同步接口：备份包含拷贝与压缩，交给线程池执行，避免阻塞事件循环。
    """
    zip_file = Backup().backup()
    if not zip_file:
        return Response(content="创建备份失败", status_code=400)
    return FileResponse(zip_file)


# ------------------------
# 通用图片中转 /img
# ------------------------
def _get_mediaserver_hosts() -> set[str]:
    """
    已配置的媒体服务器主机名，/img 只允许中转这些主机的图片
    """
    hosts = set()
    for node in ("emby", "jellyfin", "plex"):
        conf = Config().get_config(node) or {}
        for key in ("host", "play_host"):
            value = str(conf.get(key) or "").strip()
            if not value:
                continue
            if "://" not in value:
                value = "http://" + value
            try:
                host = urlparse(value).hostname
            except ValueError:
                host = None
            if host:
                hosts.add(host.lower())
    return hosts


def _is_allowed_image_url(url: str) -> bool:
    """
    校验 /img 的中转目标

    /img 只用于中转媒体服务器的内网海报，目标主机必须是已配置的 Emby/Jellyfin/Plex。
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    return parsed.hostname.lower() in _get_mediaserver_hosts()


async def _fetch_image(url: str) -> tuple[bytes | None, int]:
    """
    异步抓取图片，手动跟随重定向并限制跳转次数、协议与响应大小

    :return: (图片内容, 建议返回的状态码)；内容为 None 时按状态码返回错误
    """
    session = get_async_session()
    current_url = url
    for _ in range(MAX_IMAGE_REDIRECTS + 1):
        if not _is_allowed_image_url(current_url):
            log.warn(f"【Security】图片代理拒绝了不支持的地址: {current_url}")
            raise HTTPException(status_code=400, detail="非法的图片地址")
        try:
            async with session.get(current_url, allow_redirects=False) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location")
                    if not location:
                        return None, 502
                    current_url = urljoin(current_url, location)
                    continue
                if resp.status != 200:
                    return None, 502
                content = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    content.extend(chunk)
                    if len(content) > MAX_IMAGE_SIZE:
                        log.warn(f"【Security】图片代理响应超过大小上限，已终止: {current_url}")
                        return None, 413
                return bytes(content), 200
        except (aiohttp.ClientError, TimeoutError) as err:
            log.warn(f"【Http】图片代理请求失败 {current_url}: {err!s}")
            return None, 502
    return None, 502


@image_router.get("/img")
async def img(request: Request, url: str, sig: str = ""):
    """
    图片中转服务
    """
    if not url:
        return Response(content="参数错误", status_code=400)

    # 地址必须由后端签名，防止未登录客户端构造任意内网地址
    if not verify_image_signature(url, sig):
        raise HTTPException(status_code=403, detail="图片地址校验失败")

    # 计算 Etag
    etag = hashlib.sha256(url.encode("utf-8")).hexdigest()

    # 检查协商缓存
    if_none_match = request.headers.get("If-None-Match")
    if if_none_match and if_none_match == etag:
        return Response(content="", status_code=304)

    content, status_code = await _fetch_image(url)
    if content is None:
        detail = "图片过大" if status_code == 413 else "获取图片失败"
        return Response(content=detail, status_code=status_code)

    response = Response(content=content, media_type="image/jpeg")
    response.headers["Cache-Control"] = "max-age=604800"
    response.headers["Etag"] = etag
    return response


# ------------------------
# 站点图标 /sitefavicon
# ------------------------
@image_router.get("/sitefavicon", dependencies=[Depends(get_current_user_by_cookie)])
def site_favicon(url: str = ""):
    """
    按站点地址返回图标图片，供站点列表按需加载
    """
    favicon = DbHelper().get_site_favicon(url)
    if not favicon:
        raise HTTPException(status_code=404, detail="favicon not found")
    _, _, payload = favicon.partition(",")
    try:
        content = base64.b64decode(payload)
    except Exception:
        raise HTTPException(status_code=404, detail="favicon not found") from None
    media_type = DbHelper.favicon_media_type(content)
    if not media_type:
        raise HTTPException(status_code=404, detail="favicon not found")
    headers = {
        "Cache-Control": "private, max-age=86400",
        "X-Content-Type-Options": "nosniff",
    }
    if media_type == "image/svg+xml":
        # SVG 可携带脚本，直接打开时用 CSP 沙箱禁止执行和外部加载
        headers["Content-Security-Policy"] = (
            "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"
        )
    return Response(content=content, media_type=media_type, headers=headers)


# ------------------------
# 站点图片中转 /doubanimg、/bangumiimg
# ------------------------
def _parse_host_port(url: str) -> tuple[str, int] | None:
    """解析 http(s) 地址，返回 (host, port) 或 None"""
    try:
        parsed = urlparse(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return parsed.hostname, port


def _addresses_are_public(infos) -> bool:
    """解析结果中的所有 IP 都必须是公网地址"""
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError:
            return False
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return False
    return True


async def _is_public_remote_url(url: str) -> bool:
    """
    校验图片代理目标地址，防止 SSRF（异步解析，不阻塞事件循环）
    """
    target = _parse_host_port(url)
    if not target:
        return False
    host, port = target
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError, ValueError):
        return False
    return _addresses_are_public(infos)


def _force_webp(url: str) -> str:
    """把豆瓣图片地址的后缀替换为 .webp"""
    parsed = urlparse(url)
    root, ext = os.path.splitext(parsed.path)
    # 已经是 webp 或没有后缀，直接返回
    if ext.lower() == ".webp" or not ext:
        return url
    return urlunparse(parsed._replace(path=root + ".webp"))


async def _read_limited_image(resp) -> bytes | None:
    """
    读取完整图片并限制响应大小，超限返回 None

    读完及时释放连接，便于把内容放入内存缓存。
    """
    content = bytearray()
    try:
        async for chunk in resp.content.iter_chunked(64 * 1024):
            content.extend(chunk)
            if len(content) > MAX_IMAGE_SIZE:
                log.warn(f"【Security】图片代理响应超过大小上限: {resp.url}")
                return None
        return bytes(content)
    finally:
        resp.release()


def _image_response(content: bytes, media_type: str) -> Response:
    """构造带浏览器缓存头的图片响应"""
    return Response(
        content=content,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def _proxy_site_image(
    url: str,
    host_re: re.Pattern,
    referer: str,
    force_webp: bool = False,
    default_media_type: str = "image/jpeg",
    use_proxy: bool = False
) -> Response:
    """
    校验来源域名后转发图片

    只允许配置过的图片域名，未走代理时在转发前做 DNS 解析防止 SSRF。
    """
    parsed = urlparse(url)
    if parsed.scheme != "https" \
            or not parsed.hostname \
            or not host_re.match(parsed.hostname):
        log.warn(f"【Security】图片中转拒绝了非白名单地址: {url}")
        raise HTTPException(status_code=400, detail="Invalid url")

    proxy = None
    if use_proxy:
        proxies = Config().get_proxies() or {}
        proxy = proxies.get("https") or proxies.get("http")
        # aiohttp 只支持 http(s) 代理
        if proxy and not proxy.startswith(("http://", "https://")):
            proxy = None

    target_url = _force_webp(url) if force_webp else url
    # 走代理时域名由代理解析，本地 DNS 可能被污染或拦截，不能据此拒绝请求
    if not proxy and not await _is_public_remote_url(target_url):
        log.warn(f"【Security】图片中转拒绝了非公网地址: {target_url}")
        raise HTTPException(status_code=400, detail="Invalid url")

    # 命中缓存时直接返回，避免重复回源
    cached = _image_cache.get(target_url)
    if cached:
        return _image_response(*cached)

    session = get_async_session()
    headers = {
        "Referer": referer,
        "User-Agent": Config().get_ua(),
    }

    try:
        # 不自动跟随重定向，避免被跳转到内网地址
        resp = await session.get(
            target_url, headers=headers, proxy=proxy, allow_redirects=False)
    except (aiohttp.ClientError, TimeoutError) as err:
        raise HTTPException(status_code=502, detail="Upstream connection error") from err

    if resp.status != 200:
        resp.release()
        raise HTTPException(status_code=502, detail="Upstream request failed")

    try:
        content_length = int(resp.headers.get("content-length") or 0)
    except ValueError:
        content_length = 0
    if content_length > MAX_IMAGE_SIZE:
        resp.release()
        raise HTTPException(status_code=413, detail="Upstream image too large")

    content_type = resp.headers.get("content-type", default_media_type)
    content = await _read_limited_image(resp)
    if content is None:
        raise HTTPException(status_code=413, detail="Upstream image too large")

    _image_cache[target_url] = (content, content_type)
    return _image_response(content, content_type)


@image_router.get("/doubanimg")
async def proxy_douban_image(
    url: Annotated[str, Query(..., description="Douban image url")]
):
    """
    豆瓣图片中转服务

    豆瓣图片统一转为 webp 以减小体积。
    """
    return await _proxy_site_image(
        url, DOUBAN_IMG_HOST_RE, DOUBAN_REFERER,
        force_webp=True, default_media_type="image/webp")


# ------------------------
# Bangumi 图片中转 /bangumiimg
# ------------------------
@image_router.get("/bangumiimg")
async def proxy_bangumi_image(
    url: Annotated[str, Query(..., description="Bangumi image url")]
):
    """
    Bangumi 图片中转服务

    Bangumi 图片服务器在部分网络下无法直连，走配置的代理。
    """
    return await _proxy_site_image(
        url, BANGUMI_IMG_HOST_RE, BANGUMI_REFERER, use_proxy=True)
