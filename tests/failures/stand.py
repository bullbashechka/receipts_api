"""Стенд тестов отказов (задача 7.3): настоящие процессы api, worker и bot, а между ними и
сервисами посредники, которые умеют «выключать» сервис. Базы и хранилище те же тестовые."""

import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar
from urllib.parse import parse_qs, urlsplit

import httpx
import make_scans as scans
import psycopg
from fakes import FakeTelegram

import maintenance
from config import DATABASE_URL, REDIS_URL, S3_ENDPOINT_URL
from failures.proxy import TcpProxy
from failures.servers import FakeOpenAI, TelegramServer, llm_answer, luna6_answer

ROOT = Path(__file__).resolve().parents[2]

# Сколько ждать запуска процесса.
START_TIMEOUT = 30.0

T = TypeVar("T")


def receipt_scan(number: int = 0) -> bytes:
    """Снимок чека с настоящим текстом (его читает и Tesseract). Разный номер это разные
    файлы."""
    sheet = scans.page(scans.RECEIPT_LINES, size=(1000, 1500))
    return scans.as_png(scans.rotate(sheet, 0.01 * number))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_until(condition: Callable[[], T], what: str, timeout: float = 30.0) -> T:
    """Ждёт, пока `condition` вернёт истину, и возвращает её. Сбои соединения во время
    ожидания не считаются: сервис мог ещё не подняться."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            value = condition()
        except (httpx.HTTPError, psycopg.OperationalError):
            value = None  # type: ignore[assignment]
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"не дождались: {what}")
        time.sleep(0.1)


def _query(query: str, params: tuple = ()) -> list[tuple]:
    """Запрос в тестовую базу напрямую, мимо посредников."""
    with psycopg.connect(DATABASE_URL) as conn:
        cursor = conn.execute(query, params)
        return cursor.fetchall() if cursor.description else []


def _proxy_for(url: str) -> TcpProxy:
    parts = urlsplit(url)
    assert parts.hostname and parts.port, "в адресе тестового сервиса нужен порт"
    return TcpProxy(parts.hostname, parts.port)


def _through(url: str, port: int) -> str:
    """Тот же адрес, но через посредника на 127.0.0.1."""
    parts = urlsplit(url)
    userinfo, at, _ = parts.netloc.rpartition("@")
    return parts._replace(netloc=f"{userinfo}{at}127.0.0.1:{port}").geturl()


class Process:
    def __init__(self, name: str, argv: list[str], env: dict, log: Path) -> None:
        self.name = name
        self.log = log
        with log.open("wb") as output:
            self._process = subprocess.Popen(
                argv, cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT
            )

    def output(self) -> str:
        return self.log.read_text(errors="replace")

    def ensure_alive(self) -> None:
        if self._process.poll() is not None:
            raise RuntimeError(f"{self.name} завершился:\n{self.output()[-4000:]}")

    def kill(self) -> None:
        """Мгновенная смерть без возможности закончить дела, как `docker kill`."""
        self._process.kill()
        self._process.wait(timeout=10)

    def stop(self) -> None:
        """Обычная остановка (SIGTERM)."""
        self._process.terminate()
        try:
            self._process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.kill()


class Stand:
    def __init__(
        self, folder: Path, telegram: FakeTelegram, headers: dict[str, str]
    ) -> None:
        self._folder = folder
        self.telegram = telegram
        self.luna6 = FakeOpenAI(luna6_answer)
        self.llm = FakeOpenAI(llm_answer)
        self._telegram_server = TelegramServer(telegram)
        self._api_port = free_port()
        self._metrics_port = free_port()

        # Посредники: каждый можно «выключить» (cut) и вернуть (restore).
        self.db = _proxy_for(DATABASE_URL)
        self.redis = _proxy_for(REDIS_URL)
        self.minio = _proxy_for(S3_ENDPOINT_URL)
        self.luna6_net = TcpProxy("127.0.0.1", self.luna6.port)
        self.llm_net = TcpProxy("127.0.0.1", self.llm.port)
        self.telegram_net = TcpProxy("127.0.0.1", self._telegram_server.port)
        # Между тестом и api: так теряется ответ на запрос.
        self.api_net = TcpProxy("127.0.0.1", self._api_port)

        self.api = httpx.Client(
            base_url=f"http://127.0.0.1:{self.api_net.port}",
            headers=headers,
            timeout=30.0,
        )
        self._processes: list[Process] = []

    # --- процессы ---

    def _env(self) -> dict[str, str]:
        return {
            **os.environ,
            "DATABASE_URL": _through(DATABASE_URL, self.db.port),
            "REDIS_URL": _through(REDIS_URL, self.redis.port),
            "S3_ENDPOINT_URL": _through(S3_ENDPOINT_URL, self.minio.port),
            "LUNA6_API_URL": f"http://127.0.0.1:{self.luna6_net.port}/v1",
            "LUNA6_API_KEY": "stand-key",
            "LUNA6_MODEL": "luna6-stand",
            "OPENAI_BASE_URL": f"http://127.0.0.1:{self.llm_net.port}/v1",
            "OPENAI_API_KEY": "stand-key",
            "TELEGRAM_API_URL": f"http://127.0.0.1:{self.telegram_net.port}",
            "METRICS_PORT": str(self._metrics_port),
            "PYTHONUNBUFFERED": "1",
        }

    def _spawn(self, name: str, *argv: str) -> Process:
        number = len(self._processes) + 1
        process = Process(
            f"{name}-{number}",
            [sys.executable, *argv],
            self._env(),
            self._folder / f"{name}-{number}.log",
        )
        self._processes.append(process)
        return process

    def _ready(self, process: Process, condition: Callable[[], object]) -> Process:
        def started() -> object:
            process.ensure_alive()
            return condition()

        wait_until(started, f"запуск {process.name}", timeout=START_TIMEOUT)
        return process

    def start_api(self) -> Process:
        process = self._spawn(
            "api",
            "-m",
            "uvicorn",
            "api:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(self._api_port),
            "--no-access-log",
            "--no-proxy-headers",
        )
        url = f"http://127.0.0.1:{self._api_port}/ping"
        return self._ready(process, lambda: httpx.get(url).status_code == 200)

    def start_worker(self) -> Process:
        process = self._spawn("worker", "worker.py")
        return self._ready(process, lambda: "worker запущен" in process.output())

    def start_bot(self) -> Process:
        """Ждёт первого удачного getUpdates."""
        process = self._spawn("bot", "bot.py")
        url = f"http://127.0.0.1:{self._metrics_port}/health"
        return self._ready(process, lambda: httpx.get(url).status_code == 200)

    def logs(self) -> list[tuple[str, str]]:
        return [(item.name, item.output()[-8000:]) for item in self._processes]

    def close(self) -> None:
        for process in self._processes:
            process.kill()
        self.api.close()
        for proxy in (
            self.db,
            self.redis,
            self.minio,
            self.luna6_net,
            self.llm_net,
            self.telegram_net,
            self.api_net,
        ):
            proxy.close()
        self.luna6.close()
        self.llm.close()
        self._telegram_server.close()

    # --- действия пользователя ---

    def upload(self, content: bytes, name: str = "check.png") -> int:
        response = self.api.post(
            "/documents/upload",
            files=[("files", (name, content, "application/octet-stream"))],
        )
        assert response.status_code == 202, response.text
        (item,) = response.json()
        assert item["result"] == "created", item
        return item["document_id"]

    def document(self, document_id: int) -> dict:
        response = self.api.get(f"/documents/{document_id}")
        assert response.status_code == 200, response.text
        return response.json()

    def wait_status(
        self, document_id: int, status: str = "needs_review", timeout: float = 60.0
    ) -> dict:
        wait_until(
            lambda: (
                _query("SELECT status FROM documents WHERE id = %s", (document_id,))
                == [(status,)]
            ),
            f"статус {status} у документа {document_id}",
            timeout=timeout,
        )
        return self.document(document_id)

    def link_telegram(self, user_id: int = 500) -> None:
        """Подключает Telegram к аккаунту (бот должен работать) и забывает ответ."""
        response = self.api.post("/telegram/link-code")
        assert response.status_code == 200, response.text
        code = parse_qs(urlsplit(response.json()["deep_link"]).query)["start"][0]
        self.telegram.message(f"/start {code}", user_id=user_id)
        wait_until(lambda: self.telegram.sent, "ответ на /start")
        self.telegram.sent.clear()

    # --- вместо ожидания ---

    def requeue_now(self, *, processing: bool = False) -> None:
        """Вместо минутных ожиданий: «загруженные» документы (а с processing и зависшие
        в работе) становятся давно ждущими, и задача возврата ставит их в очередь."""
        _query(
            "UPDATE documents SET queued_at = now() - interval '3 minutes' "
            "WHERE status = 'uploaded'"
        )
        if processing:
            _query(
                "UPDATE documents SET heartbeat_at = now() - interval '11 minutes' "
                "WHERE status = 'processing'"
            )
        maintenance.requeue_stale()
