"""
@Time        : 2026/11/23 21:28
@Author      : yuxin
@description : 导入应用生命周期内的服务。
@highlights  : 服务实例复用，依赖注入路由函数。
@problem     : 无
"""

from fastapi.requests import Request

from services.assistant.service import AssistantService


def get_assistant_service(request: Request) -> AssistantService:
    """借用应用生命周期持有的助手服务。"""
    return request.app.state.assistant
