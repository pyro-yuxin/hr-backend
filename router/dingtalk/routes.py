"""
@Time : 2026/11/03 16:59
@Author : yuxin
@module : 用户绑定的钉钉账号相关接口路由。
@description : 用户绑定的钉钉账号相关接口路由。
@highlights : 将一次性授权状态与发起绑定的浏览器配对，绑定完成后跳转前端设置页。
@problem : 依赖可用的钉钉接口和已配置的回调地址。
"""

import secrets
from urllib.parse import urljoin

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.common.resources import get_cache_instance, get_session_instance
from dependencies.user.auth import get_current_user
from models.user.model import DingdingUserModel, UserModel
from repositories.user.repository import UserRepo
from schemas.user.user_schema import DingDingUserRespSchema
from services.common.cache import HRCache
from services.dingtalk.service import (
    DingTalkAPI,
    DingTalkLoginError,
    InactiveBindingUserError,
    bind_dingtalk_account,
)
from settings import settings

router = APIRouter(prefix="/dingtalk")


@router.get("/authorize", summary="获取登录钉钉的URL", response_model=None)
async def dingtalk_authorize(
    response: Response,
    current_user: UserModel = Depends(get_current_user),
    cache: HRCache = Depends(get_cache_instance),
) -> dict[str, str]:
    """为当前员工签发一次性状态，将其写入浏览器 Cookie 并返回钉钉授权链接。"""
    redirect_uri = urljoin(settings.BACKEND_BASE_URL.rstrip("/") + "/", "user/dingtalk/callback")
    state = await cache.issue_oauth_state(current_user.id)
    # 回调还需匹配发起授权的浏览器，防止把个人授权链接转给另一员工完成绑定。
    response.set_cookie(
        "ding_oauth_state",
        state,
        max_age=600,
        httponly=True,
        secure=redirect_uri.startswith("https://"),
        samesite="lax",
    )
    response.headers["Cache-Control"] = "no-store"
    return {"authorize_url": DingTalkAPI.authorize_url(redirect_uri, state)}


@router.get(
    "/callback",
    summary="完成钉钉绑定并返回前端个人设置",
    response_class=RedirectResponse,
    status_code=status.HTTP_303_SEE_OTHER,
)
async def dingtalk_callback(
    request: Request,
    state: str,
    authorization_code: str = Query(alias="authCode", min_length=1),
    session: AsyncSession = Depends(get_session_instance),
    cache: HRCache = Depends(get_cache_instance),
) -> RedirectResponse:
    """校验授权码和浏览器状态，绑定当前账号并跳转设置页；无效、过期或已使用的状态返回 400。"""
    browser_state = request.cookies.get("ding_oauth_state", "")
    if not secrets.compare_digest(state.encode(), browser_state.encode()):
        raise HTTPException(status_code=400, detail="授权请求与当前浏览器不匹配，请重新绑定")
    user_id = await cache.consume_oauth_state(state)
    if not user_id:
        raise HTTPException(status_code=400, detail="授权请求无效或已过期，请重新绑定")
    try:
        await bind_dingtalk_account(
            user_id, authorization_code, request.app.state.http_client, session, cache
        )
    except InactiveBindingUserError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except (RedisError, TimeoutError) as exc:
        raise HTTPException(503, "暂时无法保存钉钉授权，请重新发起绑定") from exc
    except DingTalkLoginError as exc:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc)) from exc
    # 跳转地址只取部署配置，不把钉钉授权码带到前端。
    response = RedirectResponse(
        settings.FRONTEND_BASE_URL.rstrip("/") + "/settings?section=security",
        status_code=status.HTTP_303_SEE_OTHER,
        headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"},
    )
    response.delete_cookie("ding_oauth_state")
    return response


@router.get("/account", summary="获取当前用户绑定的钉钉账户信息", response_model=DingDingUserRespSchema)
async def dingtalk_account(
    current_user: UserModel = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_instance),
) -> dict[str, DingdingUserModel | None]:
    """查询当前员工已绑定的钉钉账号，尚未绑定时返回空账号。"""
    async with session.begin():
        user_repo = UserRepo(session)
        dingding_user = await user_repo.get_dingding_user(current_user.id)
        return {"dingding_user": dingding_user}
