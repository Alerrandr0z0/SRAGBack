"""Cálculo da previsão em segundo plano.

Validar vários modelos leva dezenas de segundos. Rodar isso dentro da requisição trava o
painel (cada gráfico espera o seu endpoint), então o cálculo vai para uma fila de uma única
thread: a primeira chamada devolve "calculando" e as seguintes devolvem o resultado pronto.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

_MAX_ENTRIES = 8


class ForecastJobs:
    """Cache com TTL e execução em segundo plano, uma tarefa por vez."""

    def __init__(self, ttl_seconds: float = 1800) -> None:
        """``ttl_seconds``: por quanto tempo um resultado pronto vale."""
        self.ttl_seconds = ttl_seconds
        self.inline = False  # os testes rodam na própria chamada
        self._lock = threading.Lock()
        self._done: dict[tuple[object, ...], tuple[float, dict[str, Any]]] = {}
        self._running: dict[tuple[object, ...], Future[dict[str, Any]]] = {}
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="forecast")

    def clear(self) -> None:
        """Esquece resultados prontos (as tarefas em andamento seguem)."""
        with self._lock:
            self._done.clear()

    def get(
        self, key: tuple[object, ...], compute: Callable[[], dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Resultado pronto de ``key``, ou ``None`` enquanto a tarefa roda (e a dispara)."""
        if self.inline:
            return self._store(key, compute())
        with self._lock:
            hit = self._done.get(key)
            if hit and time.monotonic() - hit[0] < self.ttl_seconds:
                return hit[1]
            future = self._running.get(key)
            if future is None:
                self._running[key] = self._pool.submit(self._run, key, compute)
                return None
            if not future.done():
                return None
            del self._running[key]
        return future.result()  # propaga a falha da tarefa

    def _run(
        self, key: tuple[object, ...], compute: Callable[[], dict[str, Any]]
    ) -> dict[str, Any]:
        try:
            return self._store(key, compute())
        except Exception:
            # A tarefa falhada fica em ``_running``: o próximo ``get`` propaga o erro uma vez
            # e libera a chave, para a chamada seguinte tentar de novo.
            logger.exception("Falha ao calcular a previsão")
            raise

    def _store(self, key: tuple[object, ...], result: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if len(self._done) >= _MAX_ENTRIES:
                oldest = min(self._done, key=lambda k: self._done[k][0])
                del self._done[oldest]
            self._done[key] = (time.monotonic(), result)
            self._running.pop(key, None)
        return result
