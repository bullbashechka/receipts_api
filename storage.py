"""Хранилище исходных файлов и страниц в S3-совместимом сервисе (MinIO), PRD §6.3, §7.7.

Модуль общий для api, bot и worker и не знает о базе данных. Запросы синхронные: роуты
и обработчик работают в потоках. Временные сбои повторяются 3 раза с паузами 0,5 и 1 секунда,
после этого поднимается StorageUnavailableError, и вызывающий код решает, что делать
(веб-загрузка отвечает 503, worker откладывает задание).
"""

import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypeVar

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, ConnectionError

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Паузы между попытками: всего 3 попытки (PRD §7.7).
RETRY_DELAYS = (0.5, 1.0)

# Ключи, которые S3 принимает в одном запросе на удаление.
DELETE_BATCH = 1000

# Коды ClientError, после которых запрос имеет смысл повторить, помимо любых ответов 5xx.
_TRANSIENT_CODES = {
    "RequestTimeout",
    "RequestTimeTooSkewed",
    "SlowDown",
    "Throttling",
    "ThrottlingException",
    "ServiceUnavailable",
    "InternalError",
}


class StorageUnavailableError(Exception):
    """Хранилище не отвечает или отвечает сбоем после всех повторов."""


class ObjectNotFoundError(LookupError):
    """Объекта с таким ключом в хранилище нет."""


@dataclass(frozen=True)
class StoredObject:
    key: str
    last_modified: datetime


def document_prefix(user_id: int, document_id: int) -> str:
    """Префикс всех объектов документа. Слэш в конце не даёт префиксу документа 1
    захватить документ 12."""
    return f"{user_id}/{document_id}/"


def original_key(user_id: int, document_id: int, extension: str) -> str:
    return f"{document_prefix(user_id, document_id)}original.{extension}"


def sheet_key(
    user_id: int, document_id: int, from_document_id: int, extension: str
) -> str:
    """Файл присоединённого листа (sheets/<номер присоединённого документа>.<расширение>):
    под префиксом документа, как и все его объекты."""
    return (
        f"{document_prefix(user_id, document_id)}sheets/{from_document_id}.{extension}"
    )


def page_key(
    user_id: int, document_id: int, number: int, original: bool = False
) -> str:
    """Страница документа: обработанная (pages/<n>.png) или без обработки
    (pages/<n>-original.png, её сохраняет worker до предобработки)."""
    suffix = "-original" if original else ""
    return f"{document_prefix(user_id, document_id)}pages/{number}{suffix}.png"


def _is_transient(error: Exception) -> bool:
    if isinstance(error, ConnectionError):
        return True
    if isinstance(error, ClientError):
        status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        code = error.response.get("Error", {}).get("Code", "")
        return status >= 500 or code in _TRANSIENT_CODES
    return isinstance(error, BotoCoreError)


class Storage:
    def __init__(
        self,
        endpoint_url: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        client: Any = None,
    ) -> None:
        self.endpoint_url = endpoint_url
        self.bucket = bucket
        # Повторы botocore выключены: свои по таблице PRD §7.3, и они видны в тестах.
        self.client = client or boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name="us-east-1",
            config=Config(
                retries={"max_attempts": 1},
                connect_timeout=2,
                read_timeout=10,
                signature_version="s3v4",
                s3={"addressing_style": "path"},
            ),
        )

    def _call(self, operation: Callable[[], T]) -> T:
        """Выполняет запрос с повторами временных ошибок."""
        attempts = len(RETRY_DELAYS) + 1

        for attempt in range(1, attempts + 1):
            try:
                return operation()
            except (ClientError, BotoCoreError) as error:
                if not _is_transient(error):
                    raise
                if attempt == attempts:
                    logger.warning(
                        "хранилище недоступно",
                        extra={
                            "external_service": "minio",
                            "error": type(error).__name__,
                        },
                    )
                    raise StorageUnavailableError(type(error).__name__) from None
                time.sleep(RETRY_DELAYS[attempt - 1])

        raise AssertionError("недостижимо")  # pragma: no cover

    def ensure_bucket(self) -> None:
        """Создаёт бакет, если его ещё нет."""

        def operation() -> None:
            try:
                self.client.head_bucket(Bucket=self.bucket)
            except ClientError as error:
                if error.response.get("Error", {}).get("Code") not in {
                    "404",
                    "NoSuchBucket",
                    "NotFound",
                }:
                    raise
                self.client.create_bucket(Bucket=self.bucket)

        self._call(operation)

    def put(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None:
        def operation() -> None:
            self.client.put_object(
                Bucket=self.bucket, Key=key, Body=data, ContentType=content_type
            )

        try:
            self._call(operation)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "NoSuchBucket":
                raise
            # Бакета нет, например хранилище подняли с пустым томом: создаём и пишем снова.
            self.ensure_bucket()
            self._call(operation)

    def get(self, key: str) -> bytes:
        def operation() -> bytes:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
            body: bytes = response["Body"].read()
            return body

        try:
            return self._call(operation)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
                raise ObjectNotFoundError(key) from None
            raise

    def copy(self, source: str, target: str) -> None:
        """Копия объекта внутри бакета, без передачи данных через приложение."""

        def operation() -> None:
            self.client.copy_object(
                Bucket=self.bucket,
                Key=target,
                CopySource={"Bucket": self.bucket, "Key": source},
            )

        try:
            self._call(operation)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
                raise ObjectNotFoundError(source) from None
            raise

    def iter_objects(self, prefix: str = "") -> Iterator[StoredObject]:
        """Все объекты бакета (или с префиксом) постранично."""
        token: str | None = None

        while True:
            params: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix}
            if token is not None:
                params["ContinuationToken"] = token

            def list_page(params: dict[str, Any] = params) -> dict[str, Any]:
                page: dict[str, Any] = self.client.list_objects_v2(**params)
                return page

            response = self._call(list_page)

            for item in response.get("Contents", []):
                yield StoredObject(key=item["Key"], last_modified=item["LastModified"])

            if not response.get("IsTruncated"):
                return

            token = response["NextContinuationToken"]

    def delete_keys(self, keys: list[str]) -> None:
        for start in range(0, len(keys), DELETE_BATCH):
            batch = keys[start : start + DELETE_BATCH]

            def delete_batch(batch: list[str] = batch) -> None:
                self.client.delete_objects(
                    Bucket=self.bucket,
                    Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True},
                )

            self._call(delete_batch)

    def delete_prefix(self, prefix: str) -> None:
        self.delete_keys([item.key for item in self.iter_objects(prefix)])
