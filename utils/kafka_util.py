"""
@Time : 2026/11/06 12:00
@Author : yuxin
@module : 单节点 Kafka 客户端工具。
@description : 统一管理简历解析使用的 Kafka Producer 和 Consumer 创建参数。
@highlights : 集中封装 SASL_PLAINTEXT、SCRAM-SHA-256、JSON 序列化和消费者组配置。
@problem : 客户端连接的启动、关闭和异常重试由调用方负责。
"""

import json
from collections.abc import Callable

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

from settings import settings
from settings.common.kafka import KafkaSettings


class KafkaUtil:
    """创建统一配置的 Kafka Producer 和 Consumer。"""

    def __init__(
        self,
        config: KafkaSettings | None = None,
        *,
        poll_timeout_seconds: float | None = None,
    ) -> None:
        """使用指定 Kafka 配置；未传入时使用应用全局配置。"""
        self._config = config if config is not None else settings
        timeout = (
            poll_timeout_seconds
            if poll_timeout_seconds is not None
            else settings.RESUME_PARSE_TIMEOUT
        )
        self._max_poll_interval_ms = int(timeout * 1000) + 60_000

    def create_producer(self) -> AIOKafkaProducer:
        """创建 JSON Producer；调用方负责启动和关闭。"""
        config = self._config
        return AIOKafkaProducer(
            bootstrap_servers=config.KAFKA_BOOTSTRAP_SERVERS,
            security_protocol=config.KAFKA_SECURITY_PROTOCOL,
            sasl_mechanism=config.KAFKA_SASL_MECHANISM,
            sasl_plain_username=config.KAFKA_USERNAME,
            sasl_plain_password=config.KAFKA_PASSWORD.get_secret_value(),
            key_serializer=lambda value: value.encode("utf-8"),
            value_serializer=lambda value: json.dumps(value, ensure_ascii=False).encode("utf-8"),
        )

    def create_consumer(
        self,
        topic: str,
        *,
        group_id: str,
        value_deserializer: Callable[[bytes], object],
    ) -> AIOKafkaConsumer:
        """创建手动提交偏移量的 Consumer；调用方负责启动和关闭。"""
        config = self._config
        return AIOKafkaConsumer(
            topic,
            bootstrap_servers=config.KAFKA_BOOTSTRAP_SERVERS,
            group_id=group_id,
            auto_offset_reset="earliest",
            max_poll_interval_ms=self._max_poll_interval_ms,
            security_protocol=config.KAFKA_SECURITY_PROTOCOL,
            sasl_mechanism=config.KAFKA_SASL_MECHANISM,
            sasl_plain_username=config.KAFKA_USERNAME,
            sasl_plain_password=config.KAFKA_PASSWORD.get_secret_value(),
            enable_auto_commit=False,
            value_deserializer=value_deserializer,
        )
