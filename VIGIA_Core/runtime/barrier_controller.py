"""
VIGIA_Core.runtime.barrier_controller
=====================================
Controlador seguro de barrera física (Arduino UNO — `VIGIA_IoT`) y orquestador
extremo a extremo de acceso vehicular con temporizador no bloqueante de 10 segundos
(VISION-IOT-06).

Garantías obligatorias de seguridad e idempotencia (FASE 2 y FASE 3):
1. Estado inicial `CLOSED` (comando `'0'`): LED rojo ENCENDIDO, LED verde APAGADO,
   servomotor SG90 en `0°`.
2. Invariante Fail-Closed: jamás envía `'1'` si `decision.result != PERMITIDO`,
   si `id_evento_acceso is None` (transacción no persistida) o si ocurre un error
   de OCR o de PostgreSQL.
3. Temporizador no bloqueante de 10.0 segundos: al abrir con `'1'`, inicia un hilo
   demonio independiente que mantiene la barrera abierta exactamente `open_duration_seconds`
   (por defecto `10.0 s`) sin bloquear el hilo de cámara ni el pipeline YOLO.
4. Inmutabilidad de apertura activa: mientras una apertura de 10 segundos está en
   curso (`state == 'OPEN'`), ninguna detección nueva reinicia ni extiende los 10 segundos.
5. Cierre automático garantizado: al cumplirse los 10 segundos, envía `'0'` al
   Arduino UNO y retorna al estado `CLOSED`.
6. Recuperación ante fallo en apertura: si ocurre un error durante la secuencia de
   apertura, intenta enviar `'0'` para forzar cierre seguro y reporta el fallo.
7. Deduplicación de fotogramas repetidos: un mismo vehículo frente a la cámara
   no genera transacciones duplicadas en `evento_acceso` ni aperturas repetidas.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional
from uuid import UUID

from VIGIA_Automation.access_service import (
    AccessAuthorizationService,
    AccessEvaluationResult,
)
from VIGIA_Core.domain.access_decision import (
    AccessDecision,
    AccessResult,
    AccessState,
    TipoMovimiento,
)
from VIGIA_Core.domain.vision_result import VisionResult, VisionStatus
from VIGIA_Core.repository.access_repository import (
    AccessEventInsertDTO,
    IAccessEventRepository,
    IVehicleAuthorizationRepository,
)
from VIGIA_Core.runtime.lane_deduplicator import LaneAccessDeduplicator
from VIGIA_Vision.plate_recognition.recognizer import normalize_plate_text
from VR_Semaforo.arduino.arduino_service import ArduinoService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BarrierActuationResult:
    """Resultado auditado de una orden de actuación hacia el Arduino UNO."""

    ok: bool
    command_sent: bool
    command: Optional[str]
    barrier_state: str
    already_open: bool = False
    arduino_response: Optional[str] = None
    id_evento_acceso: Optional[UUID] = None
    placa_efectiva: Optional[str] = None
    owner_name: Optional[str] = None
    open_duration_seconds: float = 10.0
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "command_sent": self.command_sent,
            "command": self.command,
            "barrier_state": self.barrier_state,
            "already_open": self.already_open,
            "arduino_response": self.arduino_response,
            "id_evento_acceso": str(self.id_evento_acceso) if self.id_evento_acceso else None,
            "placa_efectiva": self.placa_efectiva,
            "owner_name": self.owner_name,
            "open_duration_seconds": self.open_duration_seconds,
            "error": self.error,
        }


class BarrierHardwareController:
    """
    Controlador thread-safe del ciclo físico de la barrera sobre `ArduinoService`.
    """

    def __init__(
        self,
        arduino_service: Optional[ArduinoService] = None,
        *,
        open_duration_seconds: float = 10.0,
        reconnect_cooldown_seconds: float = 5.0,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if float(open_duration_seconds) <= 0.0:
            raise ValueError("open_duration_seconds debe ser > 0.")

        self._arduino = arduino_service or ArduinoService()
        self._open_duration_seconds = float(open_duration_seconds)
        self._reconnect_cooldown_seconds = float(reconnect_cooldown_seconds)
        self._clock = clock_fn
        self._lock = threading.RLock()
        self._stop_event = threading.Event()

        self._state: str = "CLOSED"  # 'CLOSED' | 'OPEN' | 'ERROR_HARDWARE'
        self._active_generation: int = 0
        self._opened_at_monotonic: Optional[float] = None
        self._opened_at_utc: Optional[str] = None
        self._closed_at_utc: Optional[str] = None
        self._close_deadline_monotonic: Optional[float] = None
        self._last_open_duration_seconds: Optional[float] = None
        self._active_event_id: Optional[UUID] = None
        self._active_plate: Optional[str] = None
        self._active_owner: Optional[str] = None

        self._last_open_response: Optional[str] = None
        self._last_close_response: Optional[str] = None
        self._last_error: Optional[str] = None
        self._last_connect_attempt_mono: float = -9999.0
        self._cycle_history: List[Dict[str, Any]] = []

    @property
    def arduino_service(self) -> ArduinoService:
        return self._arduino

    @property
    def open_duration_seconds(self) -> float:
        return self._open_duration_seconds

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._state == "OPEN"

    def _ensure_connected_locked(self, force: bool = False) -> bool:
        if self._arduino.is_connected:
            return True
        now_mono = self._clock()
        if not force and (now_mono - self._last_connect_attempt_mono) < self._reconnect_cooldown_seconds:
            return False
        self._last_connect_attempt_mono = now_mono
        ok = self._arduino.conectar()
        if not ok:
            self._last_error = self._arduino.last_error or "No se pudo conectar con Arduino UNO."
        return ok

    def initialize_closed(self) -> bool:
        """
        Conecta con el Arduino UNO y envía explícitamente el comando `'0'`
        para garantizar el estado inicial `CLOSED` (LED rojo ON, LED verde OFF, servo 0°).
        """
        with self._lock:
            if not self._ensure_connected_locked(force=True):
                self._state = "ERROR_HARDWARE"
                return False

            ok = self._arduino.enviar("0")
            if ok:
                self._state = "CLOSED"
                self._last_close_response = self._arduino.last_response
                self._last_error = None
                self._closed_at_utc = datetime.now(timezone.utc).isoformat()
                logger.info(
                    "Barrera inicializada en estado CLOSED ('0') en '%s'. Respuesta: %s",
                    self._arduino.port,
                    self._last_close_response,
                )
                return True

            self._state = "ERROR_HARDWARE"
            self._last_error = self._arduino.last_error or "Fallo al enviar comando inicial '0'."
            return False

    def enforce_closed_on_denial(self) -> BarrierActuationResult:
        """
        Garantiza que ante un vehículo no autorizado (DENIED) jamás se envíe `'1'`.
        Si la barrera no tiene una apertura autorizada activa, mantiene el estado lógico `'0'`.
        """
        with self._lock:
            if self._state == "OPEN":
                # Si una apertura autorizada previa sigue en sus 10s, no se altera su ciclo
                return BarrierActuationResult(
                    ok=True,
                    command_sent=False,
                    command=None,
                    barrier_state="OPEN",
                    already_open=True,
                    arduino_response=self._last_open_response,
                    id_evento_acceso=self._active_event_id,
                    placa_efectiva=self._active_plate,
                    owner_name=self._active_owner,
                    open_duration_seconds=self._open_duration_seconds,
                )

            return BarrierActuationResult(
                ok=True,
                command_sent=False,
                command="0",
                barrier_state="CLOSED" if self._arduino.is_connected else self._state,
                already_open=False,
                arduino_response=self._last_close_response,
                open_duration_seconds=self._open_duration_seconds,
            )

    def open_for_authorized_event(
        self,
        *,
        decision: AccessDecision,
        id_evento_acceso: Optional[UUID],
        owner_name: Optional[str] = None,
    ) -> BarrierActuationResult:
        """
        Envía el comando `'1'` al Arduino UNO únicamente si:
        - `decision.result == AccessResult.PERMITIDO`
        - `id_evento_acceso` no es nulo (transacción ya persistida en PostgreSQL)
        - `decision.placa_efectiva` está presente

        Inicia el temporizador no bloqueante de 10 segundos para enviar `'0'` al finalizar.
        Si la barrera ya está en estado `OPEN`, NO reinicia ni extiende los 10 segundos.
        """
        if decision.result != AccessResult.PERMITIDO:
            return BarrierActuationResult(
                ok=False,
                command_sent=False,
                command=None,
                barrier_state=self.state,
                error="HARD_GATE_BLOCKED: La decisión no es PERMITIDO.",
            )

        if id_evento_acceso is None:
            return BarrierActuationResult(
                ok=False,
                command_sent=False,
                command=None,
                barrier_state=self.state,
                error="HARD_GATE_BLOCKED: La transacción no fue persistida antes de abrir.",
            )

        if not decision.placa_efectiva:
            return BarrierActuationResult(
                ok=False,
                command_sent=False,
                command=None,
                barrier_state=self.state,
                error="HARD_GATE_BLOCKED: placa_efectiva ausente.",
            )

        with self._lock:
            # Regla 8: Impedir que una nueva detección reinicie o extienda los 10s
            if self._state == "OPEN":
                logger.info(
                    "Apertura de 10s ya en curso (evento=%s, placa=%s). No se reinicia ni extiende el temporizador.",
                    self._active_event_id,
                    self._active_plate,
                )
                return BarrierActuationResult(
                    ok=True,
                    command_sent=False,
                    command=None,
                    barrier_state="OPEN",
                    already_open=True,
                    arduino_response=self._last_open_response,
                    id_evento_acceso=self._active_event_id,
                    placa_efectiva=self._active_plate,
                    owner_name=self._active_owner,
                    open_duration_seconds=self._open_duration_seconds,
                )

            if not self._ensure_connected_locked(force=False):
                self._state = "ERROR_HARDWARE"
                err_msg = self._last_error or "Arduino UNO desconectado."
                return BarrierActuationResult(
                    ok=False,
                    command_sent=False,
                    command="1",
                    barrier_state="ERROR_HARDWARE",
                    id_evento_acceso=id_evento_acceso,
                    placa_efectiva=decision.placa_efectiva,
                    owner_name=owner_name,
                    open_duration_seconds=self._open_duration_seconds,
                    error=err_msg,
                )

            try:
                sent_ok = self._arduino.enviar("1")
                if not sent_ok:
                    raise RuntimeError(self._arduino.last_error or "ArduinoService.enviar('1') retornó False.")

                now_mono = self._clock()
                now_utc = datetime.now(timezone.utc).isoformat()
                self._state = "OPEN"
                self._active_generation += 1
                gen = self._active_generation
                self._opened_at_monotonic = now_mono
                self._opened_at_utc = now_utc
                self._close_deadline_monotonic = now_mono + self._open_duration_seconds
                self._active_event_id = id_evento_acceso
                self._active_plate = decision.placa_efectiva
                self._active_owner = owner_name
                self._last_open_response = self._arduino.last_response
                self._last_error = None

                timer_thread = threading.Thread(
                    target=self._run_auto_close_timer,
                    args=(gen, self._open_duration_seconds),
                    name=f"VigiaBarrierTimer-{gen}",
                    daemon=True,
                )
                timer_thread.start()

                logger.info(
                    "Barrera ABIERTA ('1') por %.1fs para placa='%s', propietario='%s', id_evento_acceso=%s. Respuesta Arduino: %s",
                    self._open_duration_seconds,
                    decision.placa_efectiva,
                    owner_name,
                    id_evento_acceso,
                    self._last_open_response,
                )
                return BarrierActuationResult(
                    ok=True,
                    command_sent=True,
                    command="1",
                    barrier_state="OPEN",
                    already_open=False,
                    arduino_response=self._last_open_response,
                    id_evento_acceso=id_evento_acceso,
                    placa_efectiva=decision.placa_efectiva,
                    owner_name=owner_name,
                    open_duration_seconds=self._open_duration_seconds,
                )

            except Exception as open_exc:
                # Regla 10: Si ocurre un error durante la apertura, intentar cerrar la barrera y reportar el fallo
                logger.error("Fallo durante apertura de barrera: %s. Intentando cierre seguro ('0').", open_exc)
                self._safe_force_close_locked()
                self._state = "ERROR_HARDWARE"
                self._last_error = str(open_exc)
                return BarrierActuationResult(
                    ok=False,
                    command_sent=False,
                    command="1",
                    barrier_state="ERROR_HARDWARE",
                    id_evento_acceso=id_evento_acceso,
                    placa_efectiva=decision.placa_efectiva,
                    owner_name=owner_name,
                    open_duration_seconds=self._open_duration_seconds,
                    error=str(open_exc),
                )

    def _safe_force_close_locked(self) -> bool:
        try:
            if self._arduino.is_connected:
                if self._arduino.enviar("0"):
                    self._last_close_response = self._arduino.last_response
                    self._closed_at_utc = datetime.now(timezone.utc).isoformat()
                    return True
        except Exception as exc:
            logger.debug("Error en _safe_force_close_locked: %s", exc)
        return False

    def _run_auto_close_timer(self, generation: int, duration_seconds: float) -> None:
        """
        Espera exactamente `duration_seconds` sin bloquear el motor de visión y
        al finalizar envía el comando `'0'` para cerrar la barrera.
        """
        self._stop_event.wait(timeout=max(0.01, float(duration_seconds)))

        with self._lock:
            if self._active_generation != generation or self._state != "OPEN":
                return

            opened_mono = self._opened_at_monotonic
            opened_utc = self._opened_at_utc
            ev_id = self._active_event_id
            plate = self._active_plate
            owner = self._active_owner
            open_resp = self._last_open_response

            closed_ok = False
            for _attempt in range(3):
                if not self._arduino.is_connected:
                    self._ensure_connected_locked(force=True)
                if self._arduino.enviar("0"):
                    closed_ok = True
                    break
                time.sleep(0.1)

            now_mono = self._clock()
            now_utc = datetime.now(timezone.utc).isoformat()
            actual_duration = (
                round(now_mono - opened_mono, 3)
                if opened_mono is not None
                else round(duration_seconds, 3)
            )
            self._last_open_duration_seconds = actual_duration
            self._closed_at_utc = now_utc

            if closed_ok:
                self._state = "CLOSED"
                self._last_close_response = self._arduino.last_response
                self._last_error = None
                logger.info(
                    "Barrera CERRADA automáticamente ('0') tras %.3fs (evento=%s, placa=%s). Respuesta Arduino: %s",
                    actual_duration,
                    ev_id,
                    plate,
                    self._last_close_response,
                )
            else:
                self._state = "ERROR_HARDWARE"
                self._last_error = self._arduino.last_error or "Fallo al enviar comando de cierre '0'."
                logger.error(
                    "Fallo crítico al enviar comando de cierre '0' tras %.3fs (evento=%s, placa=%s): %s",
                    actual_duration,
                    ev_id,
                    plate,
                    self._last_error,
                )

            self._cycle_history.append(
                {
                    "generation": generation,
                    "id_evento_acceso": str(ev_id) if ev_id else None,
                    "placa_efectiva": plate,
                    "owner_name": owner,
                    "opened_at_utc": opened_utc,
                    "closed_at_utc": now_utc,
                    "open_duration_seconds": actual_duration,
                    "open_command": "1",
                    "open_arduino_response": open_resp,
                    "close_command": "0",
                    "close_command_sent": closed_ok,
                    "close_arduino_response": self._last_close_response,
                    "final_state": self._state,
                }
            )
            if len(self._cycle_history) > 50:
                self._cycle_history = self._cycle_history[-50:]

    def get_status_snapshot(self) -> Dict[str, Any]:
        """Retorna el estado físico y lógico actual de la barrera y el temporizador."""
        with self._lock:
            now_mono = self._clock()
            remaining_s = 0.0
            elapsed_s = None
            if self._state == "OPEN" and self._close_deadline_monotonic is not None:
                remaining_s = round(max(0.0, self._close_deadline_monotonic - now_mono), 2)
            if self._state == "OPEN" and self._opened_at_monotonic is not None:
                elapsed_s = round(max(0.0, now_mono - self._opened_at_monotonic), 2)

            is_open = self._state == "OPEN"
            return {
                "barrier_state": self._state,
                "arduino_connected": self._arduino.is_connected,
                "arduino_port": self._arduino.port,
                "baudrate": self._arduino.baudrate,
                "red_led": "OFF" if is_open else "ON",
                "green_led": "ON" if is_open else "OFF",
                "servo_position_deg": 90 if is_open else 0,
                "open_duration_target_seconds": self._open_duration_seconds,
                "remaining_open_seconds": remaining_s,
                "current_open_elapsed_seconds": elapsed_s,
                "last_open_duration_seconds": self._last_open_duration_seconds,
                "opened_at_utc": self._opened_at_utc,
                "closed_at_utc": self._closed_at_utc,
                "active_event_id": str(self._active_event_id) if self._active_event_id else None,
                "active_plate": self._active_plate,
                "active_owner": self._active_owner,
                "last_command": self._arduino.last_command,
                "last_arduino_response": self._arduino.last_response,
                "last_open_response": self._last_open_response,
                "last_close_response": self._last_close_response,
                "startup_banner": self._arduino.startup_banner,
                "last_error": self._last_error,
                "completed_cycles": list(self._cycle_history),
            }

    def shutdown(self) -> None:
        """Cierra la barrera ('0') y libera el puerto serial al apagar el servicio."""
        self._stop_event.set()
        with self._lock:
            self._active_generation += 1
            if self._arduino.is_connected:
                self._safe_force_close_locked()
            self._state = "CLOSED"
            self._arduino.desconectar()


class AccessControlOrchestrator:
    """
    Orquestador E2E del flujo:
    VisionResult (con OCR normalizado) -> Consulta PostgreSQL -> Persistencia `evento_acceso`
    -> Actuación en Arduino UNO (20s) -> Estado en vivo para la Interfaz Web.

    Previene transacciones y aperturas repetidas ante múltiples fotogramas
    consecutivos del mismo vehículo.
    """

    def __init__(
        self,
        *,
        authorization_service: AccessAuthorizationService,
        access_event_repository: IAccessEventRepository,
        barrier_controller: BarrierHardwareController,
        same_plate_cooldown_seconds: float = 25.0,
        lane_deduplicator: Optional[LaneAccessDeduplicator] = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._auth_service = authorization_service
        self._event_repo = access_event_repository
        self._barrier = barrier_controller
        self._cooldown_seconds = max(1.0, float(same_plate_cooldown_seconds))
        self._lane_dedup = lane_deduplicator or LaneAccessDeduplicator(
            cooldown_seconds=self._cooldown_seconds,
            clock_fn=clock_fn,
        )
        self._clock = clock_fn
        self._lock = threading.RLock()

        # Estado de deduplicación por cámara: {codigo_camara: {...}}
        self._camera_sessions: Dict[str, Dict[str, Any]] = {}
        self._latest_decision_by_camera: Dict[str, Dict[str, Any]] = {}
        self._last_processed_event: Optional[Dict[str, Any]] = None
        self._active_barrier_lane_key: Optional[tuple] = None

    @property
    def barrier_controller(self) -> BarrierHardwareController:
        return self._barrier

    @property
    def lane_deduplicator(self) -> LaneAccessDeduplicator:
        return self._lane_dedup

    def on_observation(self, envelope: Any) -> Dict[str, Any]:
        """
        Implementa `IObservationConsumer` para integrarse directamente con
        `VisionEngineCoordinator._notify_consumers(envelope)`.
        """
        vr = getattr(envelope, "vision_result", None)
        if vr is None:
            return {}
        return self.process_vision_observation(
            codigo_camara=getattr(envelope, "codigo_camara", "CAM-ENTRADA"),
            tipo_movimiento=getattr(envelope, "tipo_movimiento", "ENTRADA"),
            vision_result=vr,
            id_deteccion=getattr(envelope, "id_deteccion", None),
            raw_plate_text=getattr(envelope, "plate_raw_text", None),
            lane_id=getattr(envelope, "lane_id", None),
        )

    def _is_barrier_open_for_lane_locked(
        self,
        *,
        lane_id: Optional[str],
        tipo_movimiento: Optional[str],
    ) -> bool:
        if not self._barrier.is_open:
            self._active_barrier_lane_key = None
            return False
        if self._active_barrier_lane_key is None:
            return True
        if lane_id is None and tipo_movimiento is None:
            return True
        mov = str(tipo_movimiento or "ENTRADA").strip().upper()
        resolved_lane = LaneAccessDeduplicator.resolve_lane_id(
            lane_id=lane_id,
            tipo_movimiento=mov,
        )
        return self._active_barrier_lane_key == (resolved_lane, mov)

    def should_skip_ocr(
        self,
        codigo_camara: str,
        vehicle_detected: bool,
        *,
        lane_id: Optional[str] = None,
        tipo_movimiento: Optional[str] = None,
    ) -> bool:
        """
        Determina si se debe omitir la ejecución de OCR en el fotograma actual:
        - Si no hay vehículo en ROI -> True (no ejecutar OCR).
        - Si la barrera de ESE carril/movimiento está en su apertura activa -> True.
          (Las cámaras de otro carril/dirección siguen ejecutando OCR normalmente.)
        - Si el mismo vehículo sigue presente en el ROI y ya se procesó una
          matrícula válida recientemente -> limita la frecuencia de muestreo.
        """
        code = codigo_camara.strip().upper()
        if not vehicle_detected:
            with self._lock:
                sess = self._camera_sessions.get(code)
                if sess is not None:
                    sess["empty_frames"] = int(sess.get("empty_frames", 0)) + 1
                    if sess["empty_frames"] >= 30 and not self._is_barrier_open_for_lane_locked(
                        lane_id=lane_id or sess.get("lane_id"),
                        tipo_movimiento=tipo_movimiento or sess.get("tipo_movimiento"),
                    ):
                        sess["active_plate"] = None
                return True

        now_mono = self._clock()
        with self._lock:
            sess = self._camera_sessions.get(code)
            eff_lane = lane_id or (sess.get("lane_id") if sess else None)
            eff_mov = tipo_movimiento or (sess.get("tipo_movimiento") if sess else None)
            if self._is_barrier_open_for_lane_locked(lane_id=eff_lane, tipo_movimiento=eff_mov):
                return True
            if sess is None:
                return False
            sess["empty_frames"] = 0
            last_plate = sess.get("active_plate")
            last_ocr_mono = float(sess.get("last_ocr_mono", -9999.0))
            min_interval = 1.2 if last_plate else 0.6
            if (now_mono - last_ocr_mono) < min_interval:
                return True
            sess["last_ocr_mono"] = now_mono
            return False

    def process_vision_observation(
        self,
        *,
        codigo_camara: str,
        tipo_movimiento: str,
        vision_result: VisionResult,
        id_deteccion: Optional[UUID] = None,
        raw_plate_text: Optional[str] = None,
        lane_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Procesa el resultado de visión de un cuadro, aplicando deduplicación
        multicámara por `(lane_id, tipo_movimiento, plate)` ANTES de consultar
        PostgreSQL, persistiendo en `evento_acceso` antes de abrir, y comandando
        el Arduino UNO bajo invariante fail-closed.
        """
        code = codigo_camara.strip().upper()
        mov = TipoMovimiento.SALIDA if tipo_movimiento.strip().upper() == "SALIDA" else TipoMovimiento.ENTRADA
        resolved_lane = LaneAccessDeduplicator.resolve_lane_id(
            lane_id=lane_id,
            tipo_movimiento=mov.value,
        )
        now_mono = self._clock()

        with self._lock:
            sess = self._camera_sessions.setdefault(
                code,
                {
                    "active_plate": None,
                    "last_plate": None,
                    "last_decision_mono": -9999.0,
                    "last_ocr_mono": -9999.0,
                    "empty_frames": 0,
                    "last_event_payload": None,
                    "lane_id": resolved_lane,
                    "tipo_movimiento": mov.value,
                },
            )
            sess["lane_id"] = resolved_lane
            sess["tipo_movimiento"] = mov.value

            barrier_open_this_lane = self._is_barrier_open_for_lane_locked(
                lane_id=resolved_lane,
                tipo_movimiento=mov.value,
            )

            if not vision_result.vehicle_detected:
                sess["empty_frames"] = int(sess.get("empty_frames", 0)) + 1
                if sess["empty_frames"] >= 30 and not barrier_open_this_lane:
                    sess["active_plate"] = None

                existing = self._latest_decision_by_camera.get(code)
                if existing and (
                    barrier_open_this_lane
                    or (now_mono - float(sess.get("last_decision_mono", -9999.0))) < self._cooldown_seconds
                ):
                    existing["barrier"] = self._barrier.get_status_snapshot()
                    return existing

                idle_payload = {
                    "codigo_camara": code,
                    "lane_id": resolved_lane,
                    "has_active_decision": False,
                    "ui_state": AccessState.VEHICULO_NO_DETECTADO.value,
                    "ui_message": AccessState.VEHICULO_NO_DETECTADO.mensaje_guardia(),
                    "plate_raw": None,
                    "plate_normalized": None,
                    "owner_name": None,
                    "authorization_status": None,
                    "motivo_decision": None,
                    "id_evento_acceso": None,
                    "id_deteccion": None,
                    "id_vehiculo": None,
                    "transaction_persisted": False,
                    "duplicate_suppressed": False,
                    "cross_camera_correlated": False,
                    "origin_camera": None,
                    "barrier": self._barrier.get_status_snapshot(),
                }
                self._latest_decision_by_camera[code] = idle_payload
                return idle_payload

            sess["empty_frames"] = 0

            # Si no se leyó placa en este frame pero el vehículo estacionario ya tiene
            # una decisión activa, devolver la decisión activa sin sobrescribirla
            if not vision_result.has_readable_plate:
                last_ev = sess.get("last_event_payload")
                if last_ev and (
                    barrier_open_this_lane
                    or sess.get("active_plate") is not None
                    or (now_mono - float(sess.get("last_decision_mono", -9999.0))) < self._cooldown_seconds
                ):
                    cached = dict(last_ev)
                    cached["duplicate_suppressed"] = True
                    cached["barrier"] = self._barrier.get_status_snapshot()
                    self._latest_decision_by_camera[code] = cached
                    return cached

            # Pre-chequeo de deduplicación por (carril, movimiento, matrícula) ANTES de consultar PostgreSQL
            candidate_norm_plate = (
                normalize_plate_text(vision_result.plate_text)
                if vision_result.has_readable_plate
                else ""
            )
            if candidate_norm_plate:
                lane_check = self._lane_dedup.check(
                    normalized_plate=candidate_norm_plate,
                    tipo_movimiento=mov.value,
                    camera_code=code,
                    lane_id=resolved_lane,
                    now_monotonic=now_mono,
                )
                if lane_check.is_duplicate and lane_check.existing_payload is not None:
                    dup_payload = dict(lane_check.existing_payload)
                    dup_payload["codigo_camara"] = code
                    dup_payload["lane_id"] = resolved_lane
                    dup_payload["duplicate_suppressed"] = True
                    dup_payload["cross_camera_correlated"] = lane_check.cross_camera_correlated
                    dup_payload["origin_camera"] = lane_check.origin_camera
                    dup_payload["barrier"] = self._barrier.get_status_snapshot()
                    sess["active_plate"] = candidate_norm_plate
                    sess["last_plate"] = candidate_norm_plate
                    sess["last_decision_mono"] = now_mono
                    sess["last_event_payload"] = dup_payload
                    self._latest_decision_by_camera[code] = dup_payload
                    return dup_payload

                is_same_stationary_plate = bool(sess.get("active_plate") == candidate_norm_plate)
                if (barrier_open_this_lane or is_same_stationary_plate) and sess.get("last_event_payload") is not None:
                    dup_payload = dict(sess["last_event_payload"])
                    dup_payload["duplicate_suppressed"] = True
                    dup_payload["barrier"] = self._barrier.get_status_snapshot()
                    self._latest_decision_by_camera[code] = dup_payload
                    return dup_payload

            # Evaluar autorización contra PostgreSQL (solo si no fue deduplicado)
            eval_res: AccessEvaluationResult = self._auth_service.evaluate(
                vision_result,
                tipo_movimiento=mov,
                id_deteccion=id_deteccion,
                raw_plate_text=raw_plate_text,
            )

            norm_plate = eval_res.normalized_plate
            # Segundo resguardo tras normalización final del servicio de autorización
            if norm_plate and norm_plate != candidate_norm_plate:
                lane_check2 = self._lane_dedup.check(
                    normalized_plate=norm_plate,
                    tipo_movimiento=mov.value,
                    camera_code=code,
                    lane_id=resolved_lane,
                    now_monotonic=now_mono,
                )
                if lane_check2.is_duplicate and lane_check2.existing_payload is not None:
                    dup_payload = dict(lane_check2.existing_payload)
                    dup_payload["codigo_camara"] = code
                    dup_payload["lane_id"] = resolved_lane
                    dup_payload["duplicate_suppressed"] = True
                    dup_payload["cross_camera_correlated"] = lane_check2.cross_camera_correlated
                    dup_payload["origin_camera"] = lane_check2.origin_camera
                    dup_payload["barrier"] = self._barrier.get_status_snapshot()
                    self._latest_decision_by_camera[code] = dup_payload
                    return dup_payload

            # Si la evaluación requiere persistir transacción en `evento_acceso` (PERMITIDO o DENEGADO)
            id_evento_acceso: Optional[UUID] = None
            persistence_error: Optional[str] = None

            if eval_res.should_persist_transaction:
                dto = AccessEventInsertDTO(
                    id_deteccion=id_deteccion,
                    id_vehiculo=eval_res.decision.id_vehiculo,
                    id_usuario_operador=eval_res.decision.id_usuario_operador,
                    fecha_hora=eval_res.decision.timestamp,
                    placa_efectiva=eval_res.decision.placa_efectiva,
                    tipo_movimiento=eval_res.decision.tipo_movimiento.value,
                    tipo_acceso=eval_res.decision.tipo_acceso.value,
                    resultado_acceso=eval_res.decision.result.value,
                    motivo_decision=eval_res.decision.motivo.value,
                    observaciones=eval_res.decision.observaciones,
                )
                try:
                    id_evento_acceso = self._event_repo.persist_access_event(dto)
                except Exception as persist_exc:
                    persistence_error = str(persist_exc)
                    logger.error(
                        "Fallo al persistir transacción en evento_acceso para placa '%s': %s. "
                        "ABORTANDO apertura automática (Fail-Closed).",
                        norm_plate,
                        persist_exc,
                    )

            # Regla 3 y 4: Solo abrir si debería abrir, no hubo error de BD y id_evento_acceso fue confirmado
            actuation: Optional[BarrierActuationResult] = None
            ui_state = eval_res.decision.ui_state
            ui_msg = eval_res.decision.ui_state.mensaje_guardia()
            auth_status_label: Optional[str] = None

            if eval_res.db_error or persistence_error:
                ui_state = AccessState.ERROR_BASE_DATOS
                ui_msg = AccessState.ERROR_BASE_DATOS.mensaje_guardia()
                auth_status_label = "ERROR_BASE_DATOS"
                actuation = self._barrier.enforce_closed_on_denial()
            elif eval_res.should_open_barrier and id_evento_acceso is not None:
                auth_status_label = "AUTORIZADO"
                actuation = self._barrier.open_for_authorized_event(
                    decision=eval_res.decision,
                    id_evento_acceso=id_evento_acceso,
                    owner_name=eval_res.owner_name,
                )
                if actuation.ok and actuation.command_sent:
                    self._active_barrier_lane_key = (resolved_lane, mov.value)
                elif not actuation.ok:
                    ui_state = AccessState.ERROR_HARDWARE
                    ui_msg = AccessState.ERROR_HARDWARE.mensaje_guardia()
            else:
                if eval_res.decision.result == AccessResult.DENEGADO and norm_plate:
                    auth_status_label = "NO_AUTORIZADO"
                actuation = self._barrier.enforce_closed_on_denial()

            payload: Dict[str, Any] = {
                "codigo_camara": code,
                "lane_id": resolved_lane,
                "has_active_decision": bool(norm_plate is not None),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "ui_state": ui_state.value,
                "ui_message": ui_msg,
                "plate_raw": eval_res.raw_plate_text,
                "plate_normalized": norm_plate,
                "owner_name": eval_res.owner_name,
                "vehicle_record": eval_res.vehicle_record.to_dict() if eval_res.vehicle_record else None,
                "authorization_status": auth_status_label,
                "resultado_acceso": (
                    eval_res.decision.result.value
                    if (norm_plate and not eval_res.db_error and not persistence_error)
                    else "DENEGADO"
                ),
                "motivo_decision": eval_res.decision.motivo.value if norm_plate else None,
                "id_evento_acceso": str(id_evento_acceso) if id_evento_acceso else None,
                "id_deteccion": str(id_deteccion) if id_deteccion else None,
                "id_vehiculo": str(eval_res.decision.id_vehiculo) if eval_res.decision.id_vehiculo else None,
                "transaction_persisted": bool(id_evento_acceso is not None),
                "duplicate_suppressed": False,
                "cross_camera_correlated": False,
                "origin_camera": code,
                "db_error": eval_res.db_error or persistence_error,
                "actuation": actuation.to_dict() if actuation else None,
                "barrier": self._barrier.get_status_snapshot(),
            }

            if norm_plate and id_evento_acceso is not None:
                sess["active_plate"] = norm_plate
                sess["last_plate"] = norm_plate
                sess["last_decision_mono"] = now_mono
                sess["last_event_payload"] = payload
                self._last_processed_event = payload
                self._lane_dedup.record(
                    normalized_plate=norm_plate,
                    tipo_movimiento=mov.value,
                    camera_code=code,
                    payload=payload,
                    lane_id=resolved_lane,
                    now_monotonic=now_mono,
                )

            self._latest_decision_by_camera[code] = payload
            return payload

    def get_camera_access_status(self, codigo_camara: str) -> Dict[str, Any]:
        code = codigo_camara.strip().upper()
        with self._lock:
            existing = self._latest_decision_by_camera.get(code)
            if existing is not None:
                snap = dict(existing)
                snap["barrier"] = self._barrier.get_status_snapshot()
                return snap
            return {
                "codigo_camara": code,
                "has_active_decision": False,
                "ui_state": AccessState.VEHICULO_NO_DETECTADO.value,
                "ui_message": AccessState.VEHICULO_NO_DETECTADO.mensaje_guardia(),
                "plate_raw": None,
                "plate_normalized": None,
                "owner_name": None,
                "authorization_status": None,
                "resultado_acceso": None,
                "motivo_decision": None,
                "id_evento_acceso": None,
                "id_deteccion": None,
                "id_vehiculo": None,
                "transaction_persisted": False,
                "duplicate_suppressed": False,
                "barrier": self._barrier.get_status_snapshot(),
            }

    def get_global_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "barrier": self._barrier.get_status_snapshot(),
                "last_processed_event": self._last_processed_event,
                "cameras": {
                    code: self.get_camera_access_status(code)
                    for code in self._latest_decision_by_camera
                },
            }
