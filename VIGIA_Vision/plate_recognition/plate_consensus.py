"""
VIGIA_Vision.plate_recognition.plate_consensus
==============================================
Motor de consenso temporal de observaciones OCR de matrículas para
VIGÍA Vision Systems (VISION-06A — Bloque A4).

Separa explícitamente los estados del reconocimiento de matrícula:
- ``NO_PLATE``: sin lectura válida en la ventana vigente.
- ``PLATE_CANDIDATE``: lectura válida individual aún pendiente de confirmación.
- ``PLATE_CONFIRMED``: matrícula confirmada por consenso temporal o umbral
  estricto de alta confianza sin contradicción.
- ``PLATE_UNCERTAIN``: lecturas contradictorias o evidencia insuficiente;
  jamás se promueve a ``PLATE_CONFIRMED`` ni autoriza apertura física.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple


class PlateObservationStage(str, Enum):
    """Etapa formal del consenso OCR previo a la decisión de acceso."""

    NO_PLATE = "NO_PLATE"
    PLATE_CANDIDATE = "PLATE_CANDIDATE"
    PLATE_CONFIRMED = "PLATE_CONFIRMED"
    PLATE_UNCERTAIN = "PLATE_UNCERTAIN"


@dataclass(frozen=True)
class PlateConsensusConfig:
    """Parámetros inmutables de consenso temporal OCR."""

    min_confirm_reads: int = 2
    window_seconds: float = 4.0
    fast_confirm_confidence: float = 0.96
    allow_fast_confirm: bool = True
    max_conflict_ratio: float = 0.45
    max_history: int = 12

    def __post_init__(self) -> None:
        if isinstance(self.min_confirm_reads, bool) or self.min_confirm_reads < 1:
            raise ValueError("min_confirm_reads debe ser un entero >= 1.")
        if float(self.window_seconds) <= 0.0:
            raise ValueError("window_seconds debe ser > 0.")
        if not (0.0 < float(self.fast_confirm_confidence) <= 1.0):
            raise ValueError("fast_confirm_confidence debe pertenecer a (0.0, 1.0].")
        if not (0.0 <= float(self.max_conflict_ratio) < 1.0):
            raise ValueError("max_conflict_ratio debe pertenecer a [0.0, 1.0).")
        if self.max_history < self.min_confirm_reads:
            raise ValueError("max_history debe ser >= min_confirm_reads.")


@dataclass(frozen=True)
class PlateObservationRecord:
    """Observación individual de matrícula dentro de una ventana temporal."""

    normalized_text: str
    raw_text: Optional[str]
    confidence: float
    observed_at_mono: float
    camera_code: str
    perspective: str = "FRONTAL"


@dataclass(frozen=True)
class PlateConsensusDecision:
    """Resultado determinista y auditable del consenso temporal OCR."""

    stage: PlateObservationStage
    confirmed_plate: Optional[str] = None
    candidate_plate: Optional[str] = None
    raw_text: Optional[str] = None
    confidence: Optional[float] = None
    supporting_reads: int = 0
    total_reads_in_window: int = 0
    conflicting_plates: Tuple[str, ...] = ()
    reason: str = "NO_OBSERVATIONS"

    @property
    def is_confirmed(self) -> bool:
        return self.stage == PlateObservationStage.PLATE_CONFIRMED and bool(self.confirmed_plate)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stage": self.stage.value,
            "confirmed_plate": self.confirmed_plate,
            "candidate_plate": self.candidate_plate,
            "raw_text": self.raw_text,
            "confidence": self.confidence,
            "supporting_reads": self.supporting_reads,
            "total_reads_in_window": self.total_reads_in_window,
            "conflicting_plates": list(self.conflicting_plates),
            "reason": self.reason,
        }


class PlateConsensusTracker:
    """
    Acumulador thread-safe de lecturas OCR por cámara/sesión.

    Nunca sustituye caracteres silenciosamente ni promueve lecturas
    contradictorias o dudosas a ``PLATE_CONFIRMED``.
    """

    def __init__(
        self,
        config: Optional[PlateConsensusConfig] = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config or PlateConsensusConfig()
        self._clock = clock_fn
        self._lock = threading.RLock()
        self._windows: Dict[str, Deque[PlateObservationRecord]] = {}

    @property
    def config(self) -> PlateConsensusConfig:
        return self._config

    def _prune_locked(self, bucket: Deque[PlateObservationRecord], now_mono: float) -> None:
        cutoff = now_mono - self._config.window_seconds
        while bucket and bucket[0].observed_at_mono < cutoff:
            bucket.popleft()

    def observe(
        self,
        camera_code: str,
        *,
        normalized_text: Optional[str],
        raw_text: Optional[str],
        confidence: Optional[float],
        perspective: str = "FRONTAL",
        min_confirm_reads_override: Optional[int] = None,
        allow_fast_confirm_override: Optional[bool] = None,
        fast_confirm_confidence_override: Optional[float] = None,
        now_monotonic: Optional[float] = None,
    ) -> PlateConsensusDecision:
        """
        Registra una nueva observación OCR y resuelve si permanece como
        ``PLATE_CANDIDATE``, se confirma como ``PLATE_CONFIRMED`` o queda
        como ``PLATE_UNCERTAIN``.
        """
        cam_key = (camera_code or "").strip().upper()
        if not cam_key:
            raise ValueError("camera_code no puede estar vacío.")

        now_mono = self._clock() if now_monotonic is None else float(now_monotonic)
        cfg = self._config
        req_reads = (
            max(1, int(min_confirm_reads_override))
            if min_confirm_reads_override is not None
            else cfg.min_confirm_reads
        )
        allow_fast = (
            bool(allow_fast_confirm_override)
            if allow_fast_confirm_override is not None
            else cfg.allow_fast_confirm
        )
        fast_conf = (
            float(fast_confirm_confidence_override)
            if fast_confirm_confidence_override is not None
            else cfg.fast_confirm_confidence
        )

        with self._lock:
            bucket = self._windows.setdefault(cam_key, deque(maxlen=cfg.max_history))
            self._prune_locked(bucket, now_mono)

            clean_norm = (normalized_text or "").strip().upper()
            if not clean_norm or confidence is None:
                if not bucket:
                    return PlateConsensusDecision(
                        stage=PlateObservationStage.NO_PLATE,
                        reason="NO_VALID_OCR_READ",
                    )
                return self._evaluate_bucket_locked(
                    bucket,
                    req_reads=req_reads,
                    allow_fast=False,
                    fast_conf=fast_conf,
                )

            conf_val = max(0.0, min(1.0, float(confidence)))
            bucket.append(
                PlateObservationRecord(
                    normalized_text=clean_norm,
                    raw_text=raw_text,
                    confidence=conf_val,
                    observed_at_mono=now_mono,
                    camera_code=cam_key,
                    perspective=(perspective or "FRONTAL").strip().upper(),
                )
            )
            return self._evaluate_bucket_locked(
                bucket,
                req_reads=req_reads,
                allow_fast=allow_fast,
                fast_conf=fast_conf,
            )

    def _evaluate_bucket_locked(
        self,
        bucket: Deque[PlateObservationRecord],
        *,
        req_reads: int,
        allow_fast: bool,
        fast_conf: float,
    ) -> PlateConsensusDecision:
        if not bucket:
            return PlateConsensusDecision(
                stage=PlateObservationStage.NO_PLATE,
                reason="EMPTY_WINDOW",
            )

        grouped: Dict[str, List[PlateObservationRecord]] = {}
        for rec in bucket:
            grouped.setdefault(rec.normalized_text, []).append(rec)

        total_reads = len(bucket)
        # Rankear por (número de lecturas, suma de confianzas, máxima confianza)
        ranked = sorted(
            grouped.items(),
            key=lambda kv: (
                len(kv[1]),
                sum(r.confidence for r in kv[1]),
                max(r.confidence for r in kv[1]),
            ),
            reverse=True,
        )

        top_plate, top_records = ranked[0]
        top_count = len(top_records)
        best_rec = max(top_records, key=lambda r: r.confidence)
        other_plates = tuple(p for p, _ in ranked[1:])
        conflict_reads = total_reads - top_count
        conflict_ratio = float(conflict_reads) / float(total_reads)

        # Empate estricto entre candidatos distintos -> PLATE_UNCERTAIN (jamás confirmar)
        if len(ranked) >= 2 and len(ranked[1][1]) == top_count:
            return PlateConsensusDecision(
                stage=PlateObservationStage.PLATE_UNCERTAIN,
                confirmed_plate=None,
                candidate_plate=top_plate,
                raw_text=best_rec.raw_text,
                confidence=round(best_rec.confidence, 4),
                supporting_reads=top_count,
                total_reads_in_window=total_reads,
                conflicting_plates=other_plates,
                reason="TIE_CONFLICTING_CANDIDATES",
            )

        # Confirmación rápida por confianza muy alta únicamente si NO hay lecturas contradictorias
        if (
            allow_fast
            and conflict_reads == 0
            and best_rec.confidence >= fast_conf
        ):
            return PlateConsensusDecision(
                stage=PlateObservationStage.PLATE_CONFIRMED,
                confirmed_plate=top_plate,
                candidate_plate=top_plate,
                raw_text=best_rec.raw_text,
                confidence=round(best_rec.confidence, 4),
                supporting_reads=top_count,
                total_reads_in_window=total_reads,
                conflicting_plates=(),
                reason="FAST_CONFIRMED_HIGH_CONFIDENCE",
            )

        # Confirmación por consenso multi-frame cuando supera lecturas mínimas y domina conflictos
        if top_count >= req_reads:
            if conflict_ratio <= self._config.max_conflict_ratio:
                mean_conf = sum(r.confidence for r in top_records) / float(top_count)
                return PlateConsensusDecision(
                    stage=PlateObservationStage.PLATE_CONFIRMED,
                    confirmed_plate=top_plate,
                    candidate_plate=top_plate,
                    raw_text=best_rec.raw_text,
                    confidence=round(max(mean_conf, best_rec.confidence), 4),
                    supporting_reads=top_count,
                    total_reads_in_window=total_reads,
                    conflicting_plates=other_plates,
                    reason="CONSENSUS_CONFIRMED",
                )
            return PlateConsensusDecision(
                stage=PlateObservationStage.PLATE_UNCERTAIN,
                confirmed_plate=None,
                candidate_plate=top_plate,
                raw_text=best_rec.raw_text,
                confidence=round(best_rec.confidence, 4),
                supporting_reads=top_count,
                total_reads_in_window=total_reads,
                conflicting_plates=other_plates,
                reason="EXCESSIVE_CONFLICT_RATIO",
            )

        # Hay lecturas contradictorias pero aún sin consenso suficiente
        if conflict_reads > 0:
            return PlateConsensusDecision(
                stage=PlateObservationStage.PLATE_UNCERTAIN,
                confirmed_plate=None,
                candidate_plate=top_plate,
                raw_text=best_rec.raw_text,
                confidence=round(best_rec.confidence, 4),
                supporting_reads=top_count,
                total_reads_in_window=total_reads,
                conflicting_plates=other_plates,
                reason="CONFLICTING_CANDIDATES_AWAITING_CONSENSUS",
            )

        return PlateConsensusDecision(
            stage=PlateObservationStage.PLATE_CANDIDATE,
            confirmed_plate=None,
            candidate_plate=top_plate,
            raw_text=best_rec.raw_text,
            confidence=round(best_rec.confidence, 4),
            supporting_reads=top_count,
            total_reads_in_window=total_reads,
            conflicting_plates=(),
            reason="AWAITING_TEMPORAL_CONFIRMATION",
        )

    def reset_camera(self, camera_code: str) -> None:
        """Limpia la ventana OCR de `camera_code` cuando el vehículo sale del ROI."""
        cam_key = (camera_code or "").strip().upper()
        with self._lock:
            self._windows.pop(cam_key, None)

    def clear_all(self) -> None:
        with self._lock:
            self._windows.clear()
