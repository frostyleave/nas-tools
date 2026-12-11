import ipaddress
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from functools import partial, wraps
from inspect import Parameter, isawaitable, iscoroutinefunction, signature
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.requests import HTTPConnection
from jwt.exceptions import InvalidTokenError

import log
from app.core.security_center import SecurityCenter
from app.models.user import LEVEL_USER, User, UserManager
from config import Config


def get_secret() -> str:
    """
    从 Config 单例获取 JWT Secret
    """
    return Config().get_config("security").get("jwt_secret")

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 10      # 访问 token 过期时间
REFRESH_TOKEN_EXPIRE_DAYS = 7         # 刷新 token 过期时间
COOKIE_MAX_AGE = REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60  # cookie最大生存时间
# refresh_token Cookie 名称：https 下使用 __Host- 前缀（强制 Secure + Path=/ + 无 Domain）
REFRESH_TOKEN_COOKIE_HTTP = "_lan-nastool_refresh_token"
REFRESH_TOKEN_COOKIE_HTTPS = "__Host-nastool_refresh_token"


def is_https_request(request: Request) -> bool:
    """
    判断请求是否经由 https 访问（反代通过 X-Forwarded-Proto 告知）
    """
    proto = request.headers.get("x-forwarded-proto", "")
    if proto:
        return proto.split(",")[0].strip().lower() == "https"
    return request.url.scheme == "https"


def get_refresh_cookie_name(request: Request) -> str:
    """
    按访问协议返回 refresh_token 的 Cookie 名称
    """
    return REFRESH_TOKEN_COOKIE_HTTPS if is_https_request(request) else REFRESH_TOKEN_COOKIE_HTTP


# 流式连接（EventSource / WebSocket）无法设置请求头，连接前先换取一次性短期票据
STREAM_TICKET_QUERY = "ticket"
STREAM_TICKET_TTL_SECONDS = 60
_stream_tickets: dict[str, tuple[str, float]] = {}
_stream_tickets_lock = threading.Lock()


def create_stream_ticket(username: str) -> str:
    """
    签发流式连接使用的一次性票据
    """
    ticket = secrets.token_urlsafe(32)
    expire_at = time.monotonic() + STREAM_TICKET_TTL_SECONDS
    with _stream_tickets_lock:
        now = time.monotonic()
        for key in [key for key, (_, exp) in _stream_tickets.items() if exp <= now]:
            _stream_tickets.pop(key, None)
        _stream_tickets[ticket] = (username, expire_at)
    return ticket


def consume_stream_ticket(ticket: str | None) -> str | None:
    """
    核销一次性票据并返回用户名；无效或已过期时返回 None
    """
    if not ticket:
        return None
    with _stream_tickets_lock:
        item = _stream_tickets.pop(ticket, None)
    if not item:
        return None
    username, expire_at = item
    if expire_at <= time.monotonic():
        return None
    return username

# ------------------------
# 密码与用户工具函数
# ------------------------

def authenticate_user(username: str, password: str) -> User:
    user = UserManager().get_user_by_name(username)
    if not user or not user.verify_password(password):
        return None
    return user

# ------------------------
# JWT 工具函数
# ------------------------
def create_access_token(data: dict, expires_delta: timedelta | None = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(UTC) + (expires_delta or timedelta(minutes=15))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, get_secret(), algorithm=ALGORITHM)

def decode_access_token(token: str) -> str | None:
    try:
        payload = jwt.decode(token, get_secret(), algorithms=[ALGORITHM])
        # refresh token 不能当作访问令牌使用
        token_type = payload.get("type")
        if token_type and token_type != "access":
            return None
        username: str = payload.get("sub")
        if username is None:
            return None
        return username
    except InvalidTokenError:
        return None
    
def validate_refresh_token(token: str) -> str | None:
    try:
        payload = jwt.decode(token, get_secret(), algorithms=[ALGORITHM])
        if not payload or payload.get("type") != "refresh":
            return None
        username: str = payload.get("sub")
        if username is None:
            return None
        user = UserManager().get_user_by_name(username)
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid Token.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return username
    except InvalidTokenError:
        return None
    

def _get_access_token(conn: HTTPConnection) -> str | None:
    """
    从 Authorization 请求头读取访问令牌
    """
    auth = conn.headers.get("Authorization")
    if auth:
        scheme, _, token = auth.partition(" ")
        if scheme.lower() == "bearer" and token:
            return token
    return None


# 解析http请求中的用户
# 同步依赖：FastAPI 会将其放到线程池执行，避免每次鉴权都在事件循环上同步查库
def get_current_user(request: HTTPConnection) -> User | None:
    # WebSocket 等连接可能重复解析当前用户，复用本次连接已校验的结果
    current = getattr(request.state, "current_user", None)
    if current is not None:
        return current

    token = _get_access_token(request)
    if token:
        username = decode_access_token(token)
        if username is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid Token",
                headers={"WWW-Authenticate": "Bearer"},
            )
    else:
        # EventSource / WebSocket 无法设置请求头，使用一次性票据
        username = consume_stream_ticket(request.query_params.get(STREAM_TICKET_QUERY))
        if username is None:
            raise HTTPException(status_code=401, detail="no access token")

    user = UserManager().get_user_by_name(username)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    request.state.current_user = user
    return user


def get_current_user_by_cookie(request: HTTPConnection) -> User:
    """
    浏览器直接加载的资源（如 <img>）无法携带 Authorization 请求头，
    改用 HttpOnly 的 refresh_token Cookie 校验登录态。
    """
    current = getattr(request.state, "current_user", None)
    if current is not None:
        return current

    token = _get_access_token(request)
    username = decode_access_token(token) if token else None
    if username is None:
        cookie_name = get_refresh_cookie_name(request)
        fallback = REFRESH_TOKEN_COOKIE_HTTP if cookie_name == REFRESH_TOKEN_COOKIE_HTTPS \
            else REFRESH_TOKEN_COOKIE_HTTPS
        for name in (cookie_name, fallback):
            cookie_token = request.cookies.get(name)
            if cookie_token:
                username = validate_refresh_token(cookie_token)
                if username:
                    break

    if username is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="no access token")

    user = UserManager().get_user_by_name(username)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    request.state.current_user = user
    return user


# FastAPI 依赖注入类型别名
CurrentUser = Annotated[User, Depends(get_current_user)]


async def _call_endpoint(func, *args, **kwargs):
    """
    调用被装饰的接口：同时兼容同步函数与异步函数
    """
    result = func(*args, **kwargs)
    if isawaitable(result):
        return await result
    return result


def auth_required(func=None):
    """
    API安全认证
    """
    if func is None:
        return partial(auth_required)

    @wraps(func)
    async def wrapper(*args, **kwargs):

        check_apikey = Config().get_config("security").get("check_apikey")
        if not check_apikey:
            return await _call_endpoint(func, *args, **kwargs)

        log.debug(f"【Security】{func.__name__} 认证检查")

        request: Request = kwargs.get("request") or args[0]

        # 允许在请求头Authorization中添加apikey
        auth = request.headers.get("Authorization")
        if auth:
            auth = str(auth).split()[-1]
            if SecurityCenter().verify_api_key(auth):
                return await _call_endpoint(func, *args, **kwargs)

        # 允许使用在api后面拼接 ?apikey=xxx 的方式进行验证
        auth = request.query_params.get("apikey")
        if auth and SecurityCenter().verify_api_key(auth):
            return await _call_endpoint(func, *args, **kwargs)

        log.warn(f"【Security】{func.__name__} 认证未通过, 请检查API Key")
        raise HTTPException(status_code=401, detail="安全认证未通过, 请检查ApiKey")

    return wrapper


def auth_check(min_level: int = LEVEL_USER):
    """
    接口权限校验装饰器：仅允许 level >= min_level 的用户访问

    用法：
        @data_router.post("/users")
        @auth_check(LEVEL_SYSADMIN)
        async def users():
            ...

    """
    def decorator(func):
        async def checker(current_user: CurrentUser) -> User:
            if current_user.level < min_level:
                log.warn(
                    f"【Security】{func.__name__} 权限不足: "
                    f"user={current_user.username}, level={current_user.level}, required={min_level}"
                )
                raise HTTPException(status_code=403, detail="权限不足")
            return current_user

        # 向 FastAPI 解析的签名中追加依赖，接口无需显式声明 current_user
        sig = signature(func)
        params = list(sig.parameters.values())
        params.append(Parameter("_auth_user", Parameter.KEYWORD_ONLY,
                                annotation=Annotated[User, Depends(checker)]))

        if iscoroutinefunction(func):
            @wraps(func)
            async def wrapper(*args, **kwargs):
                # 依赖已在 FastAPI 解析阶段执行并校验，这里只需丢弃注入参数
                kwargs.pop("_auth_user", None)
                return await func(*args, **kwargs)
        else:
            @wraps(func)
            def wrapper(*args, **kwargs):
                kwargs.pop("_auth_user", None)
                return func(*args, **kwargs)

        wrapper.__signature__ = sig.replace(parameters=params)
        return wrapper

    return decorator


def _is_local_address(ip: str) -> bool:
    """
    判断地址是否为本机或内网地址（Docker 反向代理、内网服务的直连对端）
    """
    try:
        ipaddr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(ipaddr, ipaddress.IPv6Address) and ipaddr.ipv4_mapped:
        ipaddr = ipaddr.ipv4_mapped
    return ipaddr.is_loopback or ipaddr.is_private or ipaddr.is_link_local


def get_real_ip(request: Request) -> str:
    """
    获取请求的真实ip：直连对端是本机或内网反向代理时才采信转发头
    """
    if not request.client:
        return "unknown"
    peer = request.client.host
    if not _is_local_address(peer):
        return peer
    # 从右往左跳过本机/内网代理，取第一个外部地址
    x_forwarded_for = request.headers.get("x-forwarded-for") or ""
    chain = [item.strip() for item in x_forwarded_for.split(",") if item.strip()]
    for ip in reversed(chain):
        if not _is_local_address(ip):
            return ip
    if chain:
        # 整条链路都是内网地址时无法区分代理与直连客户端，以直连对端为准
        return peer
    x_real_ip = (request.headers.get("x-real-ip") or "").strip()
    if x_real_ip:
        return x_real_ip
    return peer


def ip_whitelist_check(request: Request, allow_ips, use_peer: bool = False) -> Response | None:
    """
    校验请求来源 IP 是否在白名单内，未通过时返回 403 响应
    :param request: 当前请求
    :param allow_ips: 允许的IP范围 {"ipv4":, "ipv6":}
    :param use_peer: 使用不可伪造的直连对端地址
    """
    if use_peer:
        real_ip = request.client.host if request.client else "unknown"
    else:
        real_ip = get_real_ip(request)

    if SecurityCenter().allow_access(allow_ips, real_ip):
        return None
    
    log.warn(f"【Security】{request.url.path} 非法IP地址访问: {real_ip}")
    return Response(content="403 Forbidden", status_code=status.HTTP_403_FORBIDDEN)