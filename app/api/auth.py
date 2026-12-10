from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm

from app.middleware.security import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    COOKIE_MAX_AGE,
    REFRESH_TOKEN_COOKIE_HTTP,
    REFRESH_TOKEN_COOKIE_HTTPS,
    REFRESH_TOKEN_EXPIRE_DAYS,
    STREAM_TICKET_TTL_SECONDS,
    CurrentUser,
    authenticate_user,
    create_access_token,
    create_stream_ticket,
    get_refresh_cookie_name,
    validate_refresh_token,
)

# 鉴权路由
auth_router = APIRouter(prefix="/auth")


@auth_router.post("/token")
def login(request: Request, form_data: Annotated[OAuth2PasswordRequestForm, Depends()]):
    """
    登陆: 验证授权信息, 生成access_token和refresh_token
    """
    user = authenticate_user(form_data.username, form_data.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户名或密码错误",
            headers={"WWW-Authenticate": "Bearer"},
        )

    username = user.username

    access_token = create_access_token(
        data={"sub": username},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    refresh_token = create_access_token(
        data={"sub": username, "type": "refresh"},
        expires_delta=timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
    )

    cookie_name = get_refresh_cookie_name(request)
    secure_flag = cookie_name == REFRESH_TOKEN_COOKIE_HTTPS

    response = JSONResponse(content={
        "msg": "登录成功",
        "token_type": "bearer",
        "access_token": access_token
    })

    response.set_cookie(
        cookie_name,
        refresh_token,
        httponly=True,
        samesite="Strict",
        secure=secure_flag,
        max_age=COOKIE_MAX_AGE,
        path="/",
    )
    return response


@auth_router.post("/refresh")
def refresh_token(request: Request):
    """
    刷新access_token
    """
    cookie_name = get_refresh_cookie_name(request)
    refresh_token = request.cookies.get(cookie_name)
    if not refresh_token:
        # 协议从 http 切到 https 时，旧 Cookie 可能仍在浏览器里
        fallback = REFRESH_TOKEN_COOKIE_HTTP if cookie_name == REFRESH_TOKEN_COOKIE_HTTPS else REFRESH_TOKEN_COOKIE_HTTPS
        refresh_token = request.cookies.get(fallback)

    if not refresh_token:
        raise HTTPException(status_code=401, detail="缺少 refresh_token")

    username = validate_refresh_token(refresh_token)
    if not username:
        raise HTTPException(status_code=401, detail="无效 refresh_token")

    new_access_token = create_access_token(
        data={"sub": username},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    )

    return JSONResponse(content={
        "msg": "刷新成功",
        "token_type": "bearer",
        "access_token": new_access_token
    })


@auth_router.post("/stream-ticket")
def stream_ticket(current_user: CurrentUser):
    """
    签发流式连接（EventSource / WebSocket）使用的一次性短期票据
    """
    return JSONResponse(content={
        "ticket": create_stream_ticket(current_user.username),
        "expires_in": STREAM_TICKET_TTL_SECONDS,
    })


@auth_router.post("/logout")
def logout():
    """
    退出登录
    """
    response = JSONResponse(content={"msg": "退出成功"})
    response.delete_cookie(REFRESH_TOKEN_COOKIE_HTTP, httponly=True, samesite="Strict")
    response.delete_cookie(REFRESH_TOKEN_COOKIE_HTTPS, httponly=True, samesite="Strict", secure=True)
    return response
