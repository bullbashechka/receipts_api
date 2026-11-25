"""TCP-посредник тестов отказов: по команде «выключает» сервис, который стоит за ним.

Процессы ходят к Postgres, Redis, MinIO и подделкам luna6, OpenAI и Telegram через
посредников, а контейнеры при этом продолжают работать. Выключенный посредник рвёт
соединения и не принимает новые, как остановленный контейнер.
"""

import asyncio
import threading
from collections.abc import Coroutine
from typing import Any

_CHUNK = 65536


class TcpProxy:
    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self.port = 0
        # Запросы доходят до сервиса, а ответ теряется: соединение обрывается.
        self.drop_responses = False
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self.restore()

    def cut(self) -> None:
        """Сервис «упал»."""
        self._run(self._stop())

    def restore(self) -> None:
        """Сервис снова доступен по тому же адресу."""
        self._run(self._start())

    def close(self) -> None:
        self.cut()
        self._run(asyncio.sleep(0.05))
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)

    def _run(self, work: Coroutine[Any, Any, object]) -> None:
        asyncio.run_coroutine_threadsafe(work, self._loop).result(timeout=10)

    async def _start(self) -> None:
        if self._server is None:
            self._server = await asyncio.start_server(
                self._handle, "127.0.0.1", self.port
            )
            self.port = self._server.sockets[0].getsockname()[1]

    async def _stop(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        for writer in list(self._writers):
            writer.transport.abort()
        self._writers.clear()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(
                *self._target
            )
        except OSError:
            writer.transport.abort()
            return

        self._writers.update((writer, upstream_writer))
        try:
            await asyncio.gather(
                self._pipe(reader, upstream_writer, response=False),
                self._pipe(upstream_reader, writer, response=True),
            )
        except OSError:
            pass
        finally:
            for item in (writer, upstream_writer):
                item.close()
                self._writers.discard(item)

    async def _pipe(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        response: bool,
    ) -> None:
        while data := await reader.read(_CHUNK):
            if response and self.drop_responses:
                raise ConnectionError("ответ потерян")
            writer.write(data)
            await writer.drain()
        writer.close()
