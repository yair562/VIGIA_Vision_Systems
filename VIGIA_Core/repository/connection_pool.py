"""
VIGIA_Core.repository.connection_pool
=====================================
Gestor centralizado y thread-safe de pools de conexiones PostgreSQL para
los repositorios de VIGÍA Vision Systems (VISION-06A — Bloque A1).

Elimina la sobrecarga de abrir y cerrar conexiones TCP/TLS completas en cada
consulta o inserción SQL, manteniendo compatibilidad total con inyección de
dependencias y pruebas unitarias sin base de datos real.
"""

from __future__ import annotations

import atexit
import logging
import os
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional, Tuple

logger = logging.getLogger(__name__)

_DEFAULT_MIN_CONN = 1
_DEFAULT_MAX_CONN = 12


class PostgresConnectionPoolManager:
    """
    Mantiene instancias `psycopg2.pool.ThreadedConnectionPool` indexadas por
    `(dsn, connect_timeout)` con descarte automático de conexiones rotas.
    """

    def __init__(
        self,
        *,
        minconn: int = _DEFAULT_MIN_CONN,
        maxconn: int = _DEFAULT_MAX_CONN,
    ) -> None:
        self._minconn = max(1, int(minconn))
        self._maxconn = max(self._minconn, int(maxconn))
        self._pools: Dict[Tuple[str, int], Any] = {}
        self._lock = threading.RLock()

    def _get_or_create_pool(self, dsn: str, connect_timeout: int) -> Any:
        key = (dsn, int(connect_timeout))
        with self._lock:
            existing = self._pools.get(key)
            if existing is not None and not getattr(existing, "closed", False):
                return existing

            from psycopg2 import pool as pg_pool

            created = pg_pool.ThreadedConnectionPool(
                minconn=self._minconn,
                maxconn=self._maxconn,
                dsn=dsn,
                connect_timeout=int(connect_timeout),
            )
            self._pools[key] = created
            logger.info(
                "Pool PostgreSQL inicializado (min=%d, max=%d, timeout=%ds).",
                self._minconn,
                self._maxconn,
                int(connect_timeout),
            )
            return created

    @contextmanager
    def borrow(self, dsn: str, connect_timeout: int = 5) -> Iterator[Any]:
        """
        Obtiene una conexión del pool y garantiza su devolución limpia
        (o descarte si se cerró/corrompió durante una excepción).
        """
        pool_obj = self._get_or_create_pool(dsn, connect_timeout)
        conn = pool_obj.getconn()
        broken = False
        try:
            yield conn
        except Exception:
            broken = True
            try:
                if conn is not None and not getattr(conn, "closed", 0):
                    conn.rollback()
            except Exception:
                pass
            raise
        finally:
            if conn is not None:
                is_closed = bool(getattr(conn, "closed", 0))
                try:
                    pool_obj.putconn(conn, close=(broken or is_closed))
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass

    def close_all(self) -> None:
        """Cierra de forma idempotente todos los pools activos."""
        with self._lock:
            pools = list(self._pools.values())
            self._pools.clear()
        for p in pools:
            try:
                p.closeall()
            except Exception:
                pass

    def active_pool_count(self) -> int:
        with self._lock:
            return len(self._pools)


def _read_pool_int(var_name: str, default: int) -> int:
    raw = os.environ.get(var_name, "").strip()
    if not raw:
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


_GLOBAL_POOL_MANAGER = PostgresConnectionPoolManager(
    minconn=_read_pool_int("VIGIA_DB_POOL_MIN", _DEFAULT_MIN_CONN),
    maxconn=_read_pool_int("VIGIA_DB_POOL_MAX", _DEFAULT_MAX_CONN),
)
atexit.register(_GLOBAL_POOL_MANAGER.close_all)


def get_pool_manager() -> PostgresConnectionPoolManager:
    """Retorna el gestor global de pools PostgreSQL."""
    return _GLOBAL_POOL_MANAGER


def borrow_pooled_connection(dsn: str, connect_timeout: int = 5) -> Any:
    """Atajo de context manager para tomar una conexión del pool global."""
    return _GLOBAL_POOL_MANAGER.borrow(dsn=dsn, connect_timeout=connect_timeout)


def close_all_pools() -> None:
    """Cierra todos los pools del gestor global."""
    _GLOBAL_POOL_MANAGER.close_all()
