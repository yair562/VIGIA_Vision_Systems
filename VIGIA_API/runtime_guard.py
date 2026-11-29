"""
VIGIA_API.runtime_guard
=======================
Protección de instancia única y enlace exclusivo de sockets TCP para VIGIA_API
(VISION-06A — Bloque A1).

Previene el escenario verificado en Windows donde múltiples procesos de
`VIGIA_API.ingest_service` enlazan simultáneamente el mismo puerto (5001/5080)
por efecto de `SO_REUSEADDR=1`, fragmentando sesiones, buffers MJPEG y
compitiendo por hardware exclusivo (`usb://0` y puerto serial Arduino).
"""

from __future__ import annotations

import json
import logging
import os
import socket
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


class DuplicateInstanceError(RuntimeError):
    """Se intentó iniciar una segunda instancia incompatible de VIGIA_API."""

    def __init__(
        self,
        message: str,
        *,
        existing_pid: Optional[int] = None,
        port: Optional[int] = None,
        lock_path: Optional[Path] = None,
    ) -> None:
        super().__init__(message)
        self.existing_pid = existing_pid
        self.port = port
        self.lock_path = lock_path


class ExclusiveBindMixin:
    """
    Mixin para servidores `socketserver.TCPServer` / `ThreadedWSGIServer` que
    impide múltiples `bind()` simultáneos sobre el mismo puerto en Windows
    utilizando `SO_EXCLUSIVEADDRUSE` en lugar de `SO_REUSEADDR`.
    """

    allow_reuse_address = sys.platform != "win32"

    def server_bind(self) -> None:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
            except OSError:
                pass
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()  # type: ignore[misc]


def _is_pid_running(pid: int) -> bool:
    """Verifica de forma no destructiva si un PID sigue activo en el SO."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        import psutil

        return bool(psutil.pid_exists(pid))
    except Exception:
        pass

    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return False

    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class SingleInstanceGuard:
    """
    Bloqueo cooperativo de instancia única basado en bloqueo exclusivo del SO
    (`msvcrt.locking` en Windows / `fcntl.flock` en POSIX) con metadatos JSON
    de diagnóstico (PID, puerto, inicio UTC).

    Garantías:
    - Si el proceso muere abruptamente, el SO libera el lock del descriptor
      inmediatamente sin dejar bloqueos huérfanos permanentes.
    - No mata ni interrumpe procesos existentes; falla de forma segura y clara
      (`DuplicateInstanceError`).
    """

    def __init__(
        self,
        *,
        name: str = "vigia_ingest_api",
        port: int = 5001,
        lock_dir: Optional[Path] = None,
    ) -> None:
        safe_name = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in name.strip())
        if not safe_name:
            raise ValueError("name no puede estar vacío.")
        self._name = safe_name
        self._port = int(port)
        base_dir = Path(lock_dir) if lock_dir is not None else Path(tempfile.gettempdir()) / "vigia_locks"
        self._lock_path = base_dir.resolve() / f"{safe_name}_{self._port}.lock"
        self._fh: Optional[Any] = None
        self._acquired: bool = False

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def is_acquired(self) -> bool:
        return self._acquired

    def _read_existing_metadata(self) -> Dict[str, Any]:
        try:
            raw = self._lock_path.read_text(encoding="utf-8", errors="ignore").strip()
            if raw:
                return json.loads(raw)
        except Exception:
            pass
        return {}

    def acquire(self) -> bool:
        """Adquiere el lock de instancia única o lanza `DuplicateInstanceError`."""
        if self._acquired:
            return True

        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self._lock_path, "a+", encoding="utf-8")
        try:
            fh.seek(0)
            if sys.platform == "win32":
                import msvcrt

                # Asegurar al menos 1 byte para bloqueo no bloqueante de byte 0
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(" ")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            try:
                fh.close()
            except Exception:
                pass
            meta = self._read_existing_metadata()
            existing_pid = meta.get("pid")
            pid_alive = _is_pid_running(existing_pid) if isinstance(existing_pid, int) else None
            raise DuplicateInstanceError(
                f"Ya existe una instancia activa de '{self._name}' en el puerto {self._port} "
                f"(PID={existing_pid}, activo={pid_alive}, lock='{self._lock_path}'). "
                "Detenga la instancia existente antes de iniciar una nueva.",
                existing_pid=existing_pid if isinstance(existing_pid, int) else None,
                port=self._port,
                lock_path=self._lock_path,
            ) from exc

        payload = {
            "service": self._name,
            "pid": os.getpid(),
            "port": self._port,
            "started_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps(payload))
            fh.flush()
        except Exception:
            pass

        self._fh = fh
        self._acquired = True
        logger.info(
            "SingleInstanceGuard adquirido: service='%s', port=%d, pid=%d, lock='%s'.",
            self._name,
            self._port,
            os.getpid(),
            self._lock_path,
        )
        return True

    def release(self) -> None:
        """Libera de forma idempotente el lock de instancia única."""
        fh = self._fh
        self._fh = None
        was_acquired = self._acquired
        self._acquired = False
        if fh is None:
            return
        try:
            if was_acquired:
                fh.seek(0)
                if sys.platform == "win32":
                    import msvcrt

                    try:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl

                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            try:
                fh.close()
            except Exception:
                pass

    def __enter__(self) -> "SingleInstanceGuard":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.release()
