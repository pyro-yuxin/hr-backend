"""
@Time : 2026/11/03 17:10
@Author : yuxin
@module : 绑定员工钉钉账户并访问面试官日历。
@description : 绑定员工钉钉账户并访问面试官日历。
@highlights : 借用调用方 HTTP 连接池，先完成绑定事务再缓存钉钉令牌。
@problem : 需要可访问钉钉 API 并配置有效的应用凭据。
"""

from datetime import UTC, datetime, timedelta
from typing import TypedDict
from urllib.parse import quote, urlencode, urljoin

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from repositories.user.repository import UserRepo
from schemas.common.cache_schema import DingTalkTokenInfoSchema
from services.common.cache import HRCache
from settings import settings
from utils.common.dates_util import datetime_to_iso8601_beijing


class DingTalkLoginError(RuntimeError):
    """钉钉拒绝授权码兑换或用户信息请求。"""


class InactiveBindingUserError(ValueError):
    """发起绑定的员工账号已停用或不存在。"""


class CalendarEvent(TypedDict):
    """排期服务从钉钉事件中读取的起止时间字段。"""

    start: dict[str, str]
    end: dict[str, str]


class DingTalkAPI:
    """构造钉钉用户授权、账户和日历接口的地址。"""

    dingtalk_api_base_url: str = "https://api.dingtalk.com"

    @classmethod
    def build_access_token_url(cls) -> str:
        """返回令牌兑换和刷新端点。"""
        return urljoin(cls.dingtalk_api_base_url, "v1.0/oauth2/userAccessToken")

    @classmethod
    def build_get_my_info_url(cls) -> str:
        """返回当前钉钉用户的信息端点。"""
        return urljoin(cls.dingtalk_api_base_url, "/v1.0/contact/users/me")

    @staticmethod
    def authorize_url(redirect_uri: str, state: str) -> str:
        """构建当前账号绑定流程的用户授权链接。"""
        params = {
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "client_id": settings.DINGTALK_CLIENT_ID,
            "scope": "openid",
            "state": state,
            "prompt": "consent",
        }
        return f"https://login.dingtalk.com/oauth2/auth?{urlencode(params)}"

    @classmethod
    def build_create_calendar_url(cls, union_id: str) -> str:
        """返回指定面试官主日历的日程集合地址。"""
        return urljoin(
            cls.dingtalk_api_base_url,
            f"/v1.0/calendar/users/{quote(union_id, safe='')}/calendars/primary/events",
        )

    @classmethod
    def build_get_calendar_list_url(
        cls, union_id: str, time_min: datetime, time_max: datetime
    ) -> str:
        """返回指定面试官在给定时间范围内的日程查询地址。"""
        query = urlencode(
            {
                "timeMin": datetime_to_iso8601_beijing(time_min),
                "timeMax": datetime_to_iso8601_beijing(time_max),
            }
        )
        return f"{cls.build_create_calendar_url(union_id)}?{query}"


def _user_tokens(user_id: str, response: httpx.Response) -> DingTalkTokenInfoSchema:
    """从钉钉响应中取出access_token和refresh_token，转换成pydantic模型"""
    data = response.json()
    return DingTalkTokenInfoSchema(
        user_id=user_id,
        access_token=data["accessToken"],
        refresh_token=data["refreshToken"],
        access_expires_at=datetime.now(UTC) + timedelta(seconds=data.get("expireIn", 0)),
    )


async def bind_dingtalk_account(
    user_id: str,
    authorization_code: str,
    client: httpx.AsyncClient,
    session: AsyncSession,
    cache: HRCache,
) -> None:
    """用一次性授权码绑定员工并缓存令牌，钉钉拒绝或账号停用时抛出对应业务异常。"""
    token_response = await client.post(
        DingTalkAPI.build_access_token_url(),
        timeout=10.0,
        json={
            "clientId": settings.DINGTALK_CLIENT_ID,
            "clientSecret": settings.DINGTALK_CLIENT_SECRET,
            "code": authorization_code,
            "grantType": "authorization_code",
        },
    )
    if token_response.status_code != 200:
        raise DingTalkLoginError("钉钉token获取失败！")
    tokens = _user_tokens(user_id, token_response)
    account_response = await client.get(
        DingTalkAPI.build_get_my_info_url(),
        timeout=10.0,
        headers={"x-acs-dingtalk-access-token": tokens.access_token},
    )
    if account_response.status_code != 200:
        raise DingTalkLoginError("获取用户信息失败！")
    account = account_response.json()

    tokens.union_id = account["unionId"]
    # 重新绑定与旧令牌刷新互斥，先提交账号归属，再发布对应的授权。
    async with cache.dingtalk_token_lock(user_id):
        async with session.begin():
            repo = UserRepo(session)
            user = await repo.get_by_id(user_id)
            if not user or not user.can_access_system:
                raise InactiveBindingUserError("该账号无法绑定钉钉")
            await repo.set_dingding_user(
                user_id=user_id,
                dingding_user_data={
                    "nick": account["nick"],
                    "mobile": account["mobile"],
                    "union_id": tokens.union_id,
                    "open_id": account["openId"],
                },
            )
        await cache.set_dingtalk_info(tokens)


class DingTalkHttp:
    """调用钉钉接口读取日历并刷新员工的授权令牌。"""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def refresh_access_token(
        self, tokens: DingTalkTokenInfoSchema
    ) -> DingTalkTokenInfoSchema:
        """刷新员工授权并返回新凭据和访问令牌到期时间，钉钉拒绝时抛出 HTTP 状态异常。"""
        token_resp = await self.client.post(
            DingTalkAPI.build_access_token_url(),
            json={
                "clientId": settings.DINGTALK_CLIENT_ID,
                "clientSecret": settings.DINGTALK_CLIENT_SECRET,
                "refreshToken": tokens.refresh_token,
                "grantType": "refresh_token",
            },
        )
        token_resp.raise_for_status()
        return _user_tokens(tokens.user_id, token_resp)

    async def get_calendar_list(
        self,
        union_id: str,
        access_token: str,
        time_min: datetime,
        time_max: datetime,
    ) -> list[CalendarEvent]:
        """返回时间范围内的所有日程；超出页数限制抛出 ValueError。"""
        url = DingTalkAPI.build_get_calendar_list_url(union_id, time_min, time_max)
        headers = {"x-acs-dingtalk-access-token": access_token}
        events = []
        # 若不能完整读取忙碌日程，就不能把未检查的时段提供给候选人。
        page_url = httpx.URL(url)
        for _ in range(50):
            calendar_resp = await self.client.get(page_url, headers=headers)
            calendar_resp.raise_for_status()
            page = calendar_resp.json()
            events.extend(page["events"])
            if not page.get("nextToken"):
                return events
            page_url = page_url.copy_set_param("nextToken", page["nextToken"])
        raise ValueError("日程分页超出查询上限")

    async def create_calendar(
        self,
        union_id: str,
        access_token: str,
        summary: str,
        start_datetime: datetime,
        end_datetime: datetime,
    ) -> dict[str, object]:
        """向指定面试官日历写入日程并返回钉钉响应；拒绝写入时抛出 HTTP 状态异常。"""
        url = DingTalkAPI.build_create_calendar_url(union_id)
        headers = {"x-acs-dingtalk-access-token": access_token}
        data = {
            "summary": summary,
            "start": {
                "dateTime": datetime_to_iso8601_beijing(start_datetime),
                "timeZone": "Asia/Shanghai",
            },
            "end": {
                "dateTime": datetime_to_iso8601_beijing(end_datetime),
                "timeZone": "Asia/Shanghai",
            },
        }
        calendar_response = await self.client.post(url, json=data, headers=headers)
        calendar_response.raise_for_status()
        return calendar_response.json()

    async def cancel_calendar(self, owner_id: str, access_token: str, event_id: str) -> None:
        """删除原面试官主日历中的指定事件。事件已不存在时成功，其余钉钉错误交给调用方。"""
        url = f"{DingTalkAPI.build_create_calendar_url(owner_id)}/{quote(event_id, safe='')}"
        response = await self.client.delete(
            url, headers={"x-acs-dingtalk-access-token": access_token}
        )
        if response.is_error:
            # 仅将供应商明确的“事件不存在”视为完成；账号、日历及授权错误需保留待处理。
            try:
                detail = response.json()
            except ValueError:
                detail = None
            if (
                response.status_code == 404
                and isinstance(detail, dict)
                and detail.get("code") == "itemNotFound"
            ):
                return
        response.raise_for_status()
