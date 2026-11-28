"""
@Time : 2026/11/10 14:45
@Author : yuxin
@description : 定义员工注册邀请邮件和面试收发邮箱的配置。
@highlights : 两类邮箱独立声明账号与密码，保留 SMTP、IMAP 及邀请码有效期设置。
@problem : 邮件客户端由业务服务管理，本模块不建立连接或发送邮件。
"""

from typing import Self

from pydantic import BaseModel, Field, model_validator


class EmailSettings(BaseModel):
    """配置员工邀请和面试邮件的发送参数。"""

    INVITE_CODE_EXPIRE: int = Field(
        60 * 60 * 24 * 2, description="员工注册邀请码在 Redis 中的有效期，单位：秒"
    )

    # 员工注册邀请邮箱。
    MAIL_TIMEOUT: float = Field(
        30, gt=0, le=120, description="员工邀请连接、认证与发送的总时限，单位：秒；不自动重试"
    )
    MAIL_USERNAME: str = Field(description="发送员工注册邀请邮件的 SMTP 登录账号")
    MAIL_PASSWORD: str = Field(description="员工邀请邮箱的 SMTP 密码或授权码")
    MAIL_FROM: str = Field(description="员工邀请邮件的发件地址，必须显式填写并与邮箱服务授权匹配")
    MAIL_PORT: int = Field(
        587, description="员工邀请邮箱的 SMTP 端口，需与 STARTTLS 或直接 TLS 配置匹配"
    )
    MAIL_SERVER: str = Field("smtp.qq.com", description="员工邀请邮箱的 SMTP 服务器主机名")
    MAIL_FROM_NAME: str = Field("知序平台招聘系统", description="员工邀请邮件展示的发件人名称")
    MAIL_STARTTLS: bool = Field(
        True, description="员工邀请邮箱是否使用 STARTTLS 将 SMTP 连接升级为加密连接"
    )
    MAIL_SSL_TLS: bool = Field(False, description="员工邀请邮箱是否在建立 SMTP 连接时直接启用 TLS")

    # 面试邀请、通知及回信使用的邮箱。
    EMAIL_REPLY_MAX_BODY_CHARS: int = Field(
        32000, ge=1, le=200000, description="单封候选人回信的正文字符数上限，超限不进入处理队列"
    )
    EMAIL_REPLY_BATCH_SIZE: int = Field(
        20, ge=1, le=200, description="每次轮询最多读取并登记的回信数量，批次提交后再推进收件游标"
    )
    EMAIL_REPLY_UID_WINDOW: int = Field(
        1000, ge=1, le=100000, description="每次轮询扫描的 IMAP UID 编号区间大小，不等于实际邮件数"
    )
    EMAIL_REPLY_CONCURRENCY: int = Field(
        4, ge=1, le=32, description="单邮箱并行处理的投递数，同一投递始终串行"
    )
    EMAIL_REPLY_HTTP_CONNECTIONS: int = Field(
        8, ge=1, le=64, description="每个邮件 Worker 的 HTTP 连接上限，由该进程统一关闭"
    )
    EMAIL_REPLY_CHECKPOINT_CONNECTIONS: int = Field(
        4, ge=1, le=32, description="每个邮件 Worker 的检查点数据库连接上限"
    )
    EMAIL_REPLY_TASK_TIMEOUT: float = Field(
        180, gt=0, le=900, description="单封已验证回信的整体处理时限，单位秒"
    )
    EMAIL_REPLY_RECURSION_LIMIT: int = Field(
        16, ge=4, le=64, description="邮件协商图的最大执行步数"
    )
    EMAIL_REPLY_SUMMARY_TRIGGER_TOKENS: int = Field(
        50000, ge=2000, le=200000, description="邮件会话触发摘要的 token 数"
    )
    EMAIL_REPLY_SUMMARY_KEEP_TOKENS: int = Field(
        10000, ge=1000, le=100000, description="摘要后保留的近期消息 token 数，必须低于触发阈值"
    )
    EMAIL_BOT_IMAP_HOST: str = Field(
        "imap.qq.com", description="面试邮件机器人读取候选人回信的 IMAP 服务器主机名"
    )
    EMAIL_BOT_SMTP_HOST: str = Field(
        "smtp.qq.com", description="面试邮件机器人发送邀请与通知的 SMTP 服务器主机名"
    )
    EMAIL_BOT_EMAIL: str = Field(description="面试邀请、通知及回信共用的邮箱账号，必须显式填写")
    INTERVIEW_NOTIFICATION_TIMEOUT: int = Field(
        120, ge=1, description="确认通知单次发送的总时限，单位秒"
    )
    EMAIL_BOT_PASSWORD: str = Field(
        description="面试邮箱的 SMTP 与 IMAP 密码或授权码，必须显式填写"
    )

    @model_validator(mode="after")
    def validate_reply_summary(self) -> Self:
        """确保摘要可以缩减上下文；保留预算不低于触发阈值时抛出校验错误。"""
        if self.EMAIL_REPLY_SUMMARY_KEEP_TOKENS >= self.EMAIL_REPLY_SUMMARY_TRIGGER_TOKENS:
            raise ValueError("邮件摘要保留预算必须小于触发阈值")
        return self
