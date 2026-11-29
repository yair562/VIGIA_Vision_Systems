"""
VIGIA_Core.runtime.lane_deduplicator
====================================
Deduplicación y correlación multicámara a nivel de carril y dirección de
movimiento para VIGÍA Vision Systems (VISION-06A — Bloque A4).

Separa explícitamente:
1. Identidad vehicular (`normalized_plate`).
2. Observación de cámara (`camera_code`, `perspective`).
3. Transacción de acceso (`lane_id`, `tipo_movimiento`, `id_evento_acceso`).

Reglas operativas:
- Dos cámaras del **mismo carril y misma dirección** (`(lane_id, tipo_movimiento, plate)`)
  observando la misma matrícula dentro de `cooldown_seconds` se correlacionan
  al mismo evento sin duplicar `evento_acceso` ni emitir doble apertura de barrera.
- La misma matrícula observada en **otro carril** o en **dirección opuesta**
  (`ENTRADA` vs `SALIDA`) se evalúa como una transacción independiente.
- Nunca utiliza una clave global de matrícula que suprima movimientos legítimos.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


@dataclass
class LaneTransactionRecord:
    """Registro activo de una transacción de acceso en un carril y dirección."""

    lane_id: str
    tipo_movimiento: str
    normalized_plate: str
    origin_camera: str
    recorded_at_mono: float
    payload: Dict[str, Any]
    correlated_cameras: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class DeduplicationCheckResult:
    """Resultado de consultar si una observación duplica una transacción activa."""

    is_duplicate: bool
    lane_key: Tuple[str, str, str]
    existing_payload: Optional[Dict[str, Any]] = None
    origin_camera: Optional[str] = None
    cross_camera_correlated: bool = False
    elapsed_seconds: Optional[float] = None


class LaneAccessDeduplicator:
    """
    Gestor thread-safe de ventanas de deduplicación por `(lane_id, tipo_movimiento, plate)`.
    """

    def __init__(
        self,
        *,
        cooldown_seconds: float = 25.0,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if float(cooldown_seconds) <= 0.0:
            raise ValueError("cooldown_seconds debe ser > 0.")
        self._cooldown_seconds = float(cooldown_seconds)
        self._clock = clock_fn
        self._lock = threading.RLock()
        self._active_by_key: Dict[Tuple[str, str, str], LaneTransactionRecord] = {}

    @property
    def cooldown_seconds(self) -> float:
        return self._cooldown_seconds

    @staticmethod
    def resolve_lane_id(
        *,
        lane_id: Optional[str],
        tipo_movimiento: str,
    ) -> str:
        if lane_id and str(lane_id).strip():
            return str(lane_id).strip().upper()
        mov = str(tipo_movimiento or "ENTRADA").strip().upper()
        return f"CARRIL-{mov}"

    def _make_key(
        self,
        *,
        lane_id: Optional[str],
        tipo_movimiento: str,
        normalized_plate: str,
    ) -> Tuple[str, str, str]:
        mov = str(tipo_movimiento or "ENTRADA").strip().upper()
        lane = self.resolve_lane_id(lane_id=lane_id, tipo_movimiento=mov)
        plate = str(normalized_plate or "").strip().upper()
        return (lane, mov, plate)

    def _prune_expired_locked(self, now_mono: float) -> None:
        expired = [
            k
            for k, rec in self._active_by_key.items()
            if (now_mono - rec.recorded_at_mono) >= self._cooldown_seconds
        ]
        for k in expired:
            self._active_by_key.pop(k, None)

    def check(
        self,
        *,
        normalized_plate: str,
        tipo_movimiento: str,
        camera_code: str,
        lane_id: Optional[str] = None,
        now_monotonic: Optional[float] = None,
    ) -> DeduplicationCheckResult:
        """
        Verifica si `(lane_id, tipo_movimiento, normalized_plate)` ya cuenta con
        una transacción vigente dentro de la ventana temporal.
        """
        clean_plate = (normalized_plate or "").strip().upper()
        clean_cam = (camera_code or "").strip().upper()
        key = self._make_key(
            lane_id=lane_id,
            tipo_movimiento=tipo_movimiento,
            normalized_plate=clean_plate,
        )
        if not clean_plate:
            return DeduplicationCheckResult(is_duplicate=False, lane_key=key)

        now_mono = self._clock() if now_monotonic is None else float(now_monotonic)
        with self._lock:
            self._prune_expired_locked(now_mono)
            rec = self._active_by_key.get(key)
            if rec is None:
                return DeduplicationCheckResult(is_duplicate=False, lane_key=key)

            elapsed = max(0.0, now_mono - rec.recorded_at_mono)
            if elapsed >= self._cooldown_seconds:
                self._active_by_key.pop(key, None)
                return DeduplicationCheckResult(is_duplicate=False, lane_key=key)

            if clean_cam and clean_cam not in rec.correlated_cameras:
                rec.correlated_cameras.append(clean_cam)

            cross_cam = bool(clean_cam and clean_cam != rec.origin_camera)
            return DeduplicationCheckResult(
                is_duplicate=True,
                lane_key=key,
                existing_payload=dict(rec.payload),
                origin_camera=rec.origin_camera,
                cross_camera_correlated=cross_cam,
                elapsed_seconds=round(elapsed, 3),
            )

    def record(
        self,
        *,
        normalized_plate: str,
        tipo_movimiento: str,
        camera_code: str,
        payload: Dict[str, Any],
        lane_id: Optional[str] = None,
        now_monotonic: Optional[float] = None,
    ) -> LaneTransactionRecord:
        """Registra una transacción confirmada en `(lane_id, tipo_movimiento, plate)`."""
        clean_plate = (normalized_plate or "").strip().upper()
        clean_cam = (camera_code or "").strip().upper()
        key = self._make_key(
            lane_id=lane_id,
            tipo_movimiento=tipo_movimiento,
            normalized_plate=clean_plate,
        )
        now_mono = self._clock() if now_monotonic is None else float(now_monotonic)
        with self._lock:
            self._prune_expired_locked(now_mono)
            rec = LaneTransactionRecord(
                lane_id=key[0],
                tipo_movimiento=key[1],
                normalized_plate=key[2],
                origin_camera=clean_cam,
                recorded_at_mono=now_mono,
                payload=dict(payload),
                correlated_cameras=[clean_cam] if clean_cam else [],
            )
            self._active_by_key[key] = rec
            return rec

    def clear_all(self) -> None:
        with self._lock:
            self._active_by_key.clear()
