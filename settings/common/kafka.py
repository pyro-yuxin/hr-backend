"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : Kafka 消息队列配置。
@description : 配置简历解析和候选人评分 Worker 使用的 Kafka 连接、认证和主题。
@highlights : 使用 SASL/SCRAM-SHA-256 认证，业务 Topic、消费者组和死信 Topic 集中管理。
@problem : Kafka 不可用时，任务依赖 Outbox 重试发布。
"""

from pydantic import BaseModel, Field, SecretStr


class KafkaSettings(BaseModel):
    """配置 Kafka Broker 连接和简历解析消息主题。"""

    KAFKA_BOOTSTRAP_SERVERS: str = Field("127.0.0.1:9092", description="Kafka Broker 地址列表")
    KAFKA_SECURITY_PROTOCOL: str = Field("SASL_PLAINTEXT", description="Kafka 安全协议")
    KAFKA_SASL_MECHANISM: str = Field("SCRAM-SHA-256", description="Kafka SASL 认证机制")
    KAFKA_USERNAME: str = Field("", description="Kafka SASL 用户名")
    KAFKA_PASSWORD: SecretStr = Field(SecretStr(""), description="Kafka SASL 密码")
    KAFKA_RESUME_PARSE_TOPIC: str = Field(
        "resume.parse.requested.v1", description="简历解析任务主题"
    )
    KAFKA_RESUME_PARSE_DLQ_TOPIC: str = Field(
        "resume.parse.dlq.v1", description="简历解析死信主题"
    )
    KAFKA_RESUME_PARSE_GROUP: str = Field(
        "resume-parser", description="简历解析 Worker 消费者组"
    )
    KAFKA_RESUME_PARSE_MAX_RETRIES: int = Field(
        3, ge=0, le=10, description="简历解析失败后的最大重试次数"
    )
    KAFKA_CANDIDATE_SCORE_TOPIC: str = Field(
        "candidate.score.requested.v1", description="候选人评分任务主题"
    )
    KAFKA_CANDIDATE_SCORE_DLQ_TOPIC: str = Field(
        "candidate.score.dlq.v1", description="候选人评分死信主题"
    )
    KAFKA_CANDIDATE_SCORE_GROUP: str = Field(
        "candidate-scorer", description="候选人评分 Worker 消费者组"
    )
    KAFKA_CANDIDATE_SCORE_MAX_RETRIES: int = Field(
        3, ge=0, le=10, description="候选人评分失败后的最大重试次数"
    )
