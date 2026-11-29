from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, List, Optional

import serial
import serial.tools.list_ports

logger = logging.getLogger(__name__)

# Identificadores USB típicos de Arduino UNO original y clones CH340/FTDI/CP210x
_ARDUINO_USB_VIDS = {0x1A86, 0x2341, 0x2A03, 0x0403, 0x10C4}
_ARDUINO_KEYWORDS = ("ch340", "arduino", "usb-serial", "usb serial", "atmega")


def detect_arduino_port(default_port: str = "COM3") -> str:
    """
    Resuelve el puerto serial del Arduino UNO con la siguiente prioridad:
    1. Variable de entorno ``VIGIA_ARDUINO_PORT`` (si está definida).
    2. Detección automática de adaptador USB-Serial Arduino / CH340 conectado.
    3. Puerto por defecto ``default_port`` ('COM3').
    """
    env_port = os.environ.get("VIGIA_ARDUINO_PORT", "").strip()
    if env_port:
        return env_port

    try:
        for port_info in serial.tools.list_ports.comports():
            vid = getattr(port_info, "vid", None)
            desc = (getattr(port_info, "description", "") or "").lower()
            hwid = (getattr(port_info, "hwid", "") or "").lower()
            device = getattr(port_info, "device", "") or ""
            if not device:
                continue
            if vid in _ARDUINO_USB_VIDS:
                return device
            if any(k in desc or k in hwid for k in _ARDUINO_KEYWORDS):
                return device
    except Exception as exc:
        logger.debug("No se pudo enumerar puertos COM automáticamente: %s", exc)

    return default_port


class ArduinoService:
    """
    Servicio de comunicación serial con el controlador físico Arduino UNO (VIGIA_IoT).

    Protocolo:
    - 9600 baudios, 8N1.
    - Comando ``'0'``: CLOSED (LED rojo ENCENDIDO, LED verde APAGADO, servo SG90 0°).
    - Comando ``'1'``: OPEN (LED rojo APAGADO, LED verde ENCENDIDO, servo SG90 90°).
    """

    def __init__(
        self,
        port: Optional[str] = None,
        baudrate: int = 9600,
        timeout: float = 1.0,
        startup_delay: float = 2.0,
        serial_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.arduino: Optional[Any] = None
        self._explicit_port: Optional[str] = port.strip() if (port and port.strip()) else None
        self.port: str = self._explicit_port or detect_arduino_port("COM3")
        self.baudrate: int = int(baudrate)
        self.timeout: float = float(timeout)
        self.startup_delay: float = float(startup_delay)
        self._serial_factory: Callable[..., Any] = serial_factory or serial.Serial
        self._lock = threading.RLock()

        self.last_command: Optional[str] = None
        self.last_response: Optional[str] = None
        self.last_error: Optional[str] = None
        self.startup_banner: Optional[str] = None

    @property
    def is_connected(self) -> bool:
        """Retorna True únicamente si existe una instancia serial activa y abierta."""
        with self._lock:
            if self.arduino is None:
                return False
            return bool(getattr(self.arduino, "is_open", True))

    def _resolve_port(self) -> str:
        if self._explicit_port:
            return self._explicit_port
        return detect_arduino_port("COM3")

    def _read_available_lines_locked(self, wait_seconds: float = 0.25) -> List[str]:
        """Lee líneas de diagnóstico disponibles desde el buffer RX del Arduino."""
        if self.arduino is None:
            return []
        lines: List[str] = []
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        try:
            while True:
                waiting = getattr(self.arduino, "in_waiting", 0)
                if waiting and waiting > 0:
                    raw = self.arduino.readline()
                    if raw:
                        decoded = (
                            raw.decode("utf-8", errors="replace").strip()
                            if isinstance(raw, (bytes, bytearray))
                            else str(raw).strip()
                        )
                        if decoded:
                            lines.append(decoded)
                            if "[VIGIA-IOT]" in decoded:
                                break
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
        except Exception as exc:
            logger.debug("Lectura opcional de diagnóstico serial interrumpida: %s", exc)
        return lines

    def conectar(self) -> bool:
        """
        Establece conexión serial con el Arduino UNO y espera su reinicio por DTR.
        Retorna True si la conexión está abierta y operativa; False ante cualquier fallo.
        """
        with self._lock:
            if self.is_connected:
                return True

            self.port = self._resolve_port()
            try:
                self.arduino = self._serial_factory(
                    port=self.port,
                    baudrate=self.baudrate,
                    timeout=self.timeout,
                )

                if self.startup_delay > 0:
                    time.sleep(self.startup_delay)

                boot_lines = self._read_available_lines_locked(wait_seconds=0.35)
                if boot_lines:
                    self.startup_banner = boot_lines[-1]
                    self.last_response = boot_lines[-1]

                self.last_error = None
                logger.info(
                    "ArduinoService conectado en puerto '%s' (%d bps). Banner: %s",
                    self.port,
                    self.baudrate,
                    self.startup_banner,
                )
                return True

            except Exception as e:
                self.arduino = None
                self.last_error = str(e)
                print(f"Error Arduino: {e}")
                logger.warning("Fallo al conectar ArduinoService en '%s': %s", self.port, e)
                return False

    def desconectar(self) -> None:
        """Cierra de manera segura e idempotente el puerto serial."""
        with self._lock:
            conn = self.arduino
            self.arduino = None
            if conn is not None:
                try:
                    if getattr(conn, "is_open", True) and hasattr(conn, "close"):
                        conn.close()
                except Exception as exc:
                    logger.debug("Error cerrando descriptor serial: %s", exc)

    def enviar(self, comando: str) -> bool:
        """
        Envía un comando serial ('0' o '1') al Arduino UNO de forma thread-safe.

        Si el Arduino está desconectado o ocurre un error de escritura serial,
        invalida la conexión y retorna False (fail-closed).
        """
        with self._lock:
            if not self.is_connected or self.arduino is None:
                self.last_error = "Arduino no conectado."
                return False

            if not isinstance(comando, str) or not comando:
                self.last_error = f"Comando inválido: {comando!r}"
                return False

            try:
                if hasattr(self.arduino, "reset_input_buffer"):
                    try:
                        self.arduino.reset_input_buffer()
                    except Exception:
                        pass

                payload = comando.encode("ascii", errors="ignore")
                if not payload:
                    self.last_error = "Payload serial vacío."
                    return False

                written = self.arduino.write(payload)
                if hasattr(self.arduino, "flush"):
                    self.arduino.flush()

                if written is not None and int(written) <= 0:
                    raise serial.SerialException("Se escribieron 0 bytes en el puerto serial.")

                resp_lines = self._read_available_lines_locked(wait_seconds=0.25)
                if resp_lines:
                    self.last_response = resp_lines[-1]

                self.last_command = comando
                self.last_error = None
                return True

            except Exception as e:
                self.last_error = str(e)
                logger.error("Error serial al enviar comando %r a '%s': %s", comando, self.port, e)
                self.desconectar()
                return False
