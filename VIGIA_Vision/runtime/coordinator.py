"""
VIGIA_Vision.runtime.coordinator
================================
Coordinador base del motor propio de visión artificial de VIGÍA Vision Systems (Etapa 1).

Integra de manera desacoplada y verificable:
1. Validación fail-fast de topología operativa (``TopologyValidator``, Reglas R1-R8).
2. Registro y lectura de fuentes por cámara identificada (``CameraSourceRegistry``).
3. Validación del fotograma BGR y proyección geométrica del ROI (``roi_and_preprocess``).
4. Detector vehicular inyectable (``IVehicleDetector``). La integración concreta con
   YOLOv11 corresponde a la Etapa 2; este módulo nunca carga modelos al importarse.
5. Construcción de ``VisionResult`` respetando todas las invariantes de ``VIGIA_Core``.
6. Almacenamiento de evidencia original y anotada (``IEvidenceStorageService``).
7. Persistencia relacional mediante ``IDetectionRepository`` (con mapeo de tipos
   ``map_tipo_vehiculo_ddl_v1`` y limpieza compensatoria de archivos huérfanos
   ante fallos SQL).
8. Construcción y entrega del sobre inmutable ``VisionObservationEnvelope`` a
   consumidores registrados (``IObservationConsumer``).

Política de persistencia en la Etapa 1 (Sección 5.8):
- Jamás se persisten los estados ``NO_VEHICLE_DETECTED``, ``CAMERA_ERROR`` ni
  ``VISION_ERROR``.
- Jamás se persiste una fila por fotograma de manera continua e indiscriminada:
  dado que el seguimiento temporal (tracking) y la deduplicación pertenecen a la
  Etapa 3, en la Etapa 1 la persistencia solo se ejecuta cuando el llamador o la
  política de decisión de evento indica explícitamente ``persist_as_new_event=True``
  (o mediante ``new_event_predicate``). Por omisión, ``process_camera_step()``
  tiene ``persist_as_new_event=False`` para impedir inundar PostgreSQL con
  detecciones repetidas del mismo vehículo antes de que exista la Etapa 3.
"""

from __future__ import annotations

import inspect
import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Protocol, Sequence, runtime_checkable
from uuid import UUID

from VIGIA_Core.domain.vision_result import VisionResult, VisionStatus
from VIGIA_Core.repository.detection_repository import (
    DetectionInsertDTO,
    IDetectionRepository,
    map_tipo_vehiculo_ddl_v1,
)
from VIGIA_Vision.capture.registry import BoundCameraSlot, CameraSourceRegistry
from VIGIA_Vision.capture.sources import IFrameCaptureSource
from VIGIA_Vision.config.engine_settings import VisionEngineSettings
from VIGIA_Vision.config.topology_validator import (
    OperationalTopologyDTO,
    TopologyErrorCode,
    TopologyValidationError,
    TopologyValidator,
)
from VIGIA_Vision.detection.color_classifier import (
    ColorClassificationStatus,
    ColorRegionQuality,
    IVehicleColorClassifier,
    VehicleColor,
    VehicleColorClassifier,
    VehicleColorResult,
    load_color_config_from_env,
)
from VIGIA_Vision.detection.models import (
    ObservationMetrics,
    RawVehicleDetection,
    VisionObservationEnvelope,
)
from VIGIA_Vision.detection.roi_and_preprocess import (
    FrameValidationError,
    filter_detections_by_roi,
    project_normalized_roi,
    validate_bgr_frame,
)
from VIGIA_Vision.plate_recognition.plate_consensus import (
    PlateConsensusConfig,
    PlateConsensusTracker,
    PlateObservationStage,
)
from VIGIA_Vision.runtime.evidence_storage import (
    EvidenceSaveResult,
    IEvidenceStorageService,
    LocalDiskEvidenceStorage,
    render_annotated_frame,
)
from VIGIA_Vision.runtime.temporal_state import (
    CameraTemporalStateTracker,
    TemporalDetectionStatus,
    TemporalStateConfig,
)

logger = logging.getLogger(__name__)

# Mapeo oficial de clases vehiculares del detector hacia el dominio VIGÍA (Sección 5.8)
_RAW_LABEL_TO_DOMAIN_VEHICLE_TYPE: Dict[str, str] = {
    "car": "AUTOMOVIL",
    "automovil": "AUTOMOVIL",
    "automobile": "AUTOMOVIL",
    "2": "AUTOMOVIL",
    "motorcycle": "MOTOCICLETA",
    "motorbike": "MOTOCICLETA",
    "motocicleta": "MOTOCICLETA",
    "3": "MOTOCICLETA",
    "bus": "AUTOBUS",
    "autobus": "AUTOBUS",
    "5": "AUTOBUS",
    "truck": "CAMION",
    "camion": "CAMION",
    "7": "CAMION",
    "pickup": "CAMIONETA",
    "suv": "CAMIONETA",
    "van": "CAMIONETA",
    "camioneta": "CAMIONETA",
}


def map_raw_label_to_domain_vehicle_type(raw_label: Optional[str]) -> Optional[str]:
    """
    Traduce la etiqueta de clase emitida por el detector al vocabulario del
    dominio de ``VisionResult``:
      - ``'car'``        -> ``'AUTOMOVIL'``
      - ``'motorcycle'`` -> ``'MOTOCICLETA'``
      - ``'truck'``      -> ``'CAMION'``
      - ``'bus'``        -> ``'AUTOBUS'``
      - ``'camioneta'``  -> ``'CAMIONETA'``

    Retorna ``None`` si la etiqueta es nula o no pertenece al catálogo vehicular.
    """
    if raw_label is None:
        return None
    normalized = raw_label.strip().lower()
    if not normalized:
        return None
    return _RAW_LABEL_TO_DOMAIN_VEHICLE_TYPE.get(normalized)


@runtime_checkable
class IVehicleDetector(Protocol):
    """
    Contrato para el detector de vehículos inyectable en ``VisionEngineCoordinator``.
    La implementación concreta con YOLOv11 se incorpora en la Etapa 2.
    """

    def detect(self, frame: Any) -> Sequence[RawVehicleDetection]:
        """Ejecuta inferencia sobre un fotograma BGR uint8 y retorna candidatos."""
        ...  # pragma: no cover


@runtime_checkable
class IObservationConsumer(Protocol):
    """Contrato explícito para componentes que consumen ``VisionObservationEnvelope``."""

    def on_observation(self, envelope: VisionObservationEnvelope) -> None:
        """Recibe el sobre inmutable de observación producido tras evaluar un cuadro."""
        ...  # pragma: no cover


class NullVehicleDetector:
    """Detector nulo por omisión para inicializaciones sin modelo cargado."""

    def detect(self, frame: Any) -> Sequence[RawVehicleDetection]:
        return ()


class VisionEngineCoordinator:
    """
    Coordinador síncrono del motor de visión artificial de VIGÍA (Etapa 1).

    Garantías de ciclo de vida:
    - Instanciar ``VisionEngineCoordinator`` no abre cámaras, no consulta la base
      de datos ni ejecuta inferencia.
    - ``initialize()`` valida la topología operativa mediante ``TopologyValidator``
      antes de crear ``CameraSourceRegistry`` o abrir cualquier fuente de captura.
    - Si la topología es inválida, lanza ``TopologyValidationError`` y garantiza
      que ninguna fuente sea abierta ni ningún detector invocado.
    """

    def __init__(
        self,
        topology_validator: TopologyValidator,
        settings: Optional[VisionEngineSettings] = None,
        detector: Optional[IVehicleDetector] = None,
        detection_repository: Optional[IDetectionRepository] = None,
        evidence_storage: Optional[IEvidenceStorageService] = None,
        sources: Optional[Mapping[str, IFrameCaptureSource]] = None,
        source_factory: Optional[Callable[[Any], IFrameCaptureSource]] = None,
        consumers: Optional[Sequence[IObservationConsumer]] = None,
        new_event_predicate: Optional[Callable[[str, Sequence[RawVehicleDetection]], bool]] = None,
        max_inference_wait_ms: Optional[float] = None,
        color_classifier: Optional[IVehicleColorClassifier] = None,
        plate_recognizer: Optional[Any] = None,
        ocr_skip_predicate: Optional[Callable[[str, bool], bool]] = None,
        enable_temporal_fsm: bool = True,
        temporal_tracker: Optional[CameraTemporalStateTracker] = None,
        enable_plate_consensus: bool = True,
        plate_consensus_tracker: Optional[PlateConsensusTracker] = None,
    ) -> None:
        if not isinstance(topology_validator, TopologyValidator):
            raise TypeError("topology_validator debe ser una instancia de TopologyValidator.")

        self._validator = topology_validator
        self._settings = settings or VisionEngineSettings()
        self._detector: IVehicleDetector = detector or NullVehicleDetector()
        self._color_classifier: IVehicleColorClassifier = (
            color_classifier
            if color_classifier is not None
            else VehicleColorClassifier(load_color_config_from_env())
        )
        self._plate_recognizer: Optional[Any] = plate_recognizer
        self._ocr_skip_predicate: Optional[Callable[[str, bool], bool]] = ocr_skip_predicate
        self._detection_repository = detection_repository
        self._evidence_storage: IEvidenceStorageService = evidence_storage or LocalDiskEvidenceStorage(
            base_directory=self._settings.evidence_directory,
            jpeg_quality=self._settings.jpeg_quality,
        )
        self._injected_sources = dict(sources) if sources is not None else None
        self._source_factory = source_factory
        self._consumers: List[IObservationConsumer] = list(consumers) if consumers is not None else []
        self._new_event_predicate = new_event_predicate

        self._topology: Optional[OperationalTopologyDTO] = None
        self._registry: Optional[CameraSourceRegistry] = None
        self._initialized: bool = False
        self._max_inference_wait_ms: Optional[float] = max_inference_wait_ms
        self._detector_supports_context: bool = self._check_detector_context_support(self._detector)
        self._detector_supports_empty_stride: bool = self._check_detector_empty_stride_support(self._detector)
        self._temporal_tracker: Optional[CameraTemporalStateTracker] = (
            temporal_tracker
            if temporal_tracker is not None
            else (
                CameraTemporalStateTracker(TemporalStateConfig.from_engine_settings(self._settings))
                if enable_temporal_fsm
                else None
            )
        )
        self._plate_consensus: Optional[PlateConsensusTracker] = (
            plate_consensus_tracker
            if plate_consensus_tracker is not None
            else (PlateConsensusTracker() if enable_plate_consensus else None)
        )
        self._runtime_state_lock = threading.RLock()
        self._camera_track_ids: Dict[str, str] = {}
        self._camera_track_seq: Dict[str, int] = {}
        self._camera_color_cache: Dict[str, Dict[str, Any]] = {}
        self._camera_persisted_plates: Dict[str, set] = {}
        self._cam_metrics_lock = threading.Lock()
        self._camera_metrics: Dict[str, Dict[str, Any]] = {}
        self._color_metrics_lock = threading.Lock()
        self._color_classified_total: int = 0
        self._color_unknown_total: int = 0
        self._color_error_total: int = 0
        self._color_cache_hits: int = 0
        self._color_latency_ms_window: Deque[float] = deque(maxlen=120)

    @staticmethod
    def _check_detector_context_support(detector: IVehicleDetector) -> bool:
        try:
            sig = inspect.signature(detector.detect)
            return "camera_code" in sig.parameters and "max_wait_ms" in sig.parameters
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _check_detector_empty_stride_support(detector: IVehicleDetector) -> bool:
        try:
            sig = inspect.signature(detector.detect)
            return "empty_aux_stride" in sig.parameters
        except (TypeError, ValueError):
            return False

    def reset_camera_state(self, codigo_camara: str, reason: str = "MANUAL_RESET") -> None:
        """Limpia el estado temporal, consenso OCR y caché cromática de una cámara."""
        code = codigo_camara.strip().upper()
        if self._temporal_tracker is not None:
            try:
                self._temporal_tracker.reset_camera(code, reason=reason)
            except Exception:
                pass
        if self._plate_consensus is not None:
            try:
                self._plate_consensus.reset_camera(code)
            except Exception:
                pass
        with self._runtime_state_lock:
            self._camera_track_ids.pop(code, None)
            self._camera_color_cache.pop(code, None)
            self._camera_persisted_plates.pop(code, None)

    @property
    def temporal_tracker(self) -> Optional[CameraTemporalStateTracker]:
        return self._temporal_tracker

    @property
    def plate_consensus(self) -> Optional[PlateConsensusTracker]:
        return self._plate_consensus

    @property
    def settings(self) -> VisionEngineSettings:
        return self._settings

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def active_topology(self) -> Optional[OperationalTopologyDTO]:
        return self._topology

    @property
    def registry(self) -> Optional[CameraSourceRegistry]:
        return self._registry

    def register_consumer(self, consumer: IObservationConsumer) -> None:
        """Registra un consumidor para recibir cada ``VisionObservationEnvelope`` emitido."""
        if not isinstance(consumer, IObservationConsumer):
            raise TypeError("consumer debe implementar IObservationConsumer.")
        self._consumers.append(consumer)

    def set_plate_recognizer(
        self,
        plate_recognizer: Optional[Any],
        ocr_skip_predicate: Optional[Callable[[str, bool], bool]] = None,
    ) -> None:
        """Configura o actualiza el reconocedor de matrículas y predicado de omisión OCR."""
        self._plate_recognizer = plate_recognizer
        if ocr_skip_predicate is not None:
            self._ocr_skip_predicate = ocr_skip_predicate

    def initialize(self, open_sources: bool = True) -> OperationalTopologyDTO:
        """
        Valida la topología operativa (Reglas R1–R8 de DOC-03) y, únicamente si
        es válida, construye el ``CameraSourceRegistry`` y opcionalmente abre las
        fuentes de captura.

        Lanza
        -----
        TopologyValidationError
            Si cualquiera de las 8 reglas de topología falla. Garantiza que no
            se abre ninguna fuente de hardware.
        """
        validation = self._validator.validate()
        if not validation.is_valid or validation.topology is None:
            self._topology = None
            self._registry = None
            self._initialized = False
            raise TopologyValidationError(
                validation.error_code or TopologyErrorCode.ERR_BD_CONEXION,
                validation.error_detail or "Topología operativa inválida.",
            )

        self._topology = validation.topology
        self._registry = CameraSourceRegistry(
            topology=self._topology,
            sources=self._injected_sources,
            default_source_factory=self._source_factory,
            mobile_ttl_seconds=self._settings.mobile_frame_ttl_seconds,
        )
        self._initialized = True

        if open_sources:
            self._registry.open_all()

        return self._topology

    def shutdown(self) -> None:
        """Cierra de manera idempotente todas las fuentes registradas y libera el detector."""
        self._initialized = False
        try:
            if self._registry is not None:
                for code in list(self._registry.registered_camera_codes):
                    self.reset_camera_state(code, reason="COORDINATOR_SHUTDOWN")
                self._registry.release_all()
        except Exception as exc:
            logger.warning("Error al liberar fuentes durante shutdown: %s", exc)
        finally:
            if self._temporal_tracker is not None:
                try:
                    self._temporal_tracker.reset_all(reason="COORDINATOR_SHUTDOWN")
                except Exception:
                    pass
            with self._runtime_state_lock:
                self._camera_track_ids.clear()
                self._camera_color_cache.clear()
                self._camera_persisted_plates.clear()
            unload_fn = getattr(self._detector, "unload", None)
            if callable(unload_fn):
                try:
                    unload_fn()
                except Exception as exc:
                    logger.warning("Error al liberar detector durante shutdown: %s", exc)
            ocr_shutdown_fn = getattr(self._plate_recognizer, "shutdown", None)
            if callable(ocr_shutdown_fn):
                try:
                    ocr_shutdown_fn()
                except Exception as exc:
                    logger.warning("Error al cerrar reconocedor OCR durante shutdown: %s", exc)

    def _get_cam_metric_bucket(self, codigo_camara: str) -> Dict[str, Any]:
        bucket = self._camera_metrics.get(codigo_camara)
        if bucket is None:
            bucket = {
                "ingest_timestamps": deque(maxlen=60),
                "processed_timestamps": deque(maxlen=60),
                "ingest_count": 0,
                "processed_count": 0,
                "dropped_frames": 0,
                "drop_reasons": {},
                "last_drop_policy": None,
                "last_queue_wait_ms": None,
                "last_step_ms": None,
                "last_frame_at": None,
                "last_status": None,
                "last_inference_model": None,
            }
            self._camera_metrics[codigo_camara] = bucket
        return bucket

    @staticmethod
    def _compute_fps(timestamps: Deque[float], window_s: float = 10.0) -> float:
        if len(timestamps) < 2:
            return 0.0
        now = time.monotonic()
        recent = [t for t in timestamps if (now - t) <= window_s]
        if len(recent) < 2:
            return 0.0
        span = recent[-1] - recent[0]
        if span <= 0.0:
            return 0.0
        return round((len(recent) - 1) / span, 2)

    def _record_camera_ingest(self, codigo_camara: str) -> None:
        now = time.monotonic()
        with self._cam_metrics_lock:
            b = self._get_cam_metric_bucket(codigo_camara)
            b["ingest_count"] += 1
            b["ingest_timestamps"].append(now)

    def _record_camera_drop(
        self,
        codigo_camara: str,
        *,
        reason: str,
        policy: str,
        wait_ms: Optional[float] = None,
        status: Optional[str] = None,
    ) -> None:
        with self._cam_metrics_lock:
            b = self._get_cam_metric_bucket(codigo_camara)
            b["dropped_frames"] += 1
            reasons = b["drop_reasons"]
            reasons[reason] = int(reasons.get(reason, 0)) + 1
            b["last_drop_policy"] = policy
            if wait_ms is not None:
                b["last_queue_wait_ms"] = round(wait_ms, 3)
            if status is not None:
                b["last_status"] = status

    def _record_camera_processed(
        self,
        codigo_camara: str,
        *,
        step_ms: float,
        queue_wait_ms: Optional[float],
        status: str,
        inference_model: Optional[str] = None,
    ) -> None:
        now = time.monotonic()
        with self._cam_metrics_lock:
            b = self._get_cam_metric_bucket(codigo_camara)
            b["processed_count"] += 1
            b["processed_timestamps"].append(now)
            b["last_step_ms"] = round(step_ms, 3)
            if queue_wait_ms is not None:
                b["last_queue_wait_ms"] = round(queue_wait_ms, 3)
            b["last_frame_at"] = datetime.now(timezone.utc).isoformat()
            b["last_status"] = status
            if inference_model is not None:
                b["last_inference_model"] = inference_model

    def get_operational_metrics(self) -> Dict[str, Any]:
        """Retorna métricas operativas del motor de inferencia, cámaras, GPU y resiliencia."""
        detector_fn = getattr(self._detector, "get_runtime_status", None)
        detector_status = detector_fn() if callable(detector_fn) else {
            "effective_model": type(self._detector).__name__,
            "is_loaded": True,
        }
        effective_model = detector_status.get("effective_model")

        cameras_snapshot: Dict[str, Dict[str, Any]] = {}
        with self._cam_metrics_lock:
            for code, b in self._camera_metrics.items():
                cameras_snapshot[code] = {
                    "ingest_count": b["ingest_count"],
                    "processed_count": b["processed_count"],
                    "ingest_fps": self._compute_fps(b["ingest_timestamps"]),
                    "processed_fps": self._compute_fps(b["processed_timestamps"]),
                    "dropped_frames": b["dropped_frames"],
                    "drop_reasons": dict(b["drop_reasons"]),
                    "last_drop_policy": b["last_drop_policy"],
                    "last_queue_wait_ms": b["last_queue_wait_ms"],
                    "last_step_ms": b["last_step_ms"],
                    "last_frame_at": b["last_frame_at"],
                    "last_status": b["last_status"],
                    "effective_model": effective_model,
                    "last_inference_model": b.get("last_inference_model") or effective_model,
                }

        with self._color_metrics_lock:
            c_total = self._color_classified_total
            c_unk = self._color_unknown_total
            c_err = self._color_error_total
            c_hits = self._color_cache_hits
            c_lat = list(self._color_latency_ms_window)

        cfg_obj = getattr(self._color_classifier, "config", None)
        color_enabled = bool(getattr(cfg_obj, "enabled", True))
        mean_lat_ms = round(sum(c_lat) / len(c_lat), 3) if c_lat else 0.0

        temporal_states: Dict[str, Any] = {}
        if self._temporal_tracker is not None and self._registry is not None:
            for code in self._registry.registered_camera_codes:
                try:
                    snap = self._temporal_tracker.get_snapshot(code)
                    temporal_states[code] = snap.to_dict()
                except Exception:
                    pass

        return {
            "engine_initialized": self._initialized,
            "temporal_fsm_integrated": self._temporal_tracker is not None,
            "temporal_states": temporal_states,
            "detector": detector_status,
            "color_classifier": {
                "enabled": color_enabled,
                "class_name": type(self._color_classifier).__name__,
                "classified_total": c_total,
                "unknown_total": c_unk,
                "error_total": c_err,
                "cache_hits": c_hits,
                "mean_latency_ms": mean_lat_ms,
            },
            "cameras": cameras_snapshot,
        }

    def __enter__(self) -> "VisionEngineCoordinator":
        if not self._initialized:
            self.initialize(open_sources=True)
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.shutdown()

    def process_camera_step(
        self,
        codigo_camara: str,
        persist_as_new_event: Optional[bool] = None,
    ) -> Optional[VisionObservationEnvelope]:
        """
        Ejecuta un ciclo síncrono de observación para la cámara identificada por
        ``codigo_camara`` (``'CAM-ENTRADA'`` o ``'CAM-SALIDA'``).

        Parámetros
        ----------
        codigo_camara : str
            Código de la cámara dentro de la topología validada.
        persist_as_new_event : Optional[bool]
            Indica explícitamente si, en caso de existir una detección vehicular
            válida dentro del ROI, esta corresponde a un evento nuevo que debe
            almacenar evidencia e insertarse en PostgreSQL.
            - Si es ``None``, se consulta ``new_event_predicate`` si fue inyectado;
              de lo contrario, por seguridad en la Etapa 1 (sin tracking) se
              evalúa como ``False`` para impedir persistir una fila por fotograma.

        Retorna
        -------
        Optional[VisionObservationEnvelope]
            El sobre inmutable con ``VisionResult`` y metadatos, o ``None``
            únicamente cuando un buffer push móvil informa ``is_already_processed=True``
            (no hay una secuencia de fotograma nueva que procesar).
        """
        if not self._initialized or self._registry is None:
            raise TopologyValidationError(
                TopologyErrorCode.ERR_BD_CONEXION,
                "El coordinador de visión no ha sido inicializado con una topología válida.",
            )

        t_step0 = time.perf_counter()
        slot: BoundCameraSlot = self._registry.get_slot(codigo_camara)
        read_res = slot.source.read_frame()

        # 1. Si un buffer push móvil indica que la secuencia vigente ya fue procesada,
        # omitir reprocesamiento sin declarar error técnico.
        if not read_res.ok and read_res.is_already_processed:
            return None

        self._record_camera_ingest(slot.camera.codigo)

        # 2. Fallo de captura o fotograma vencido (TTL) -> CAMERA_ERROR (limpia estado temporal)
        if not read_res.ok or read_res.frame is None:
            err_lower = (read_res.error_reason or "").lower()
            is_stale = bool(
                getattr(read_res, "is_expired", False)
                or "expir" in err_lower
                or "ttl" in err_lower
            )
            drop_reason = "STALE_FRAME_TTL" if is_stale else "CAPTURE_ERROR"
            self.reset_camera_state(slot.camera.codigo, reason=drop_reason)
            self._record_camera_drop(
                slot.camera.codigo,
                reason=drop_reason,
                policy="DROP_ON_READ_ERROR",
                status=VisionStatus.CAMERA_ERROR.value,
            )
            vision_res = VisionResult(
                status=VisionStatus.CAMERA_ERROR,
                timestamp=read_res.captured_at,
                vehicle_detected=False,
                error_message=read_res.error_reason or "Fallo de captura de fotograma.",
            )
            envelope = self._build_envelope(
                slot=slot,
                vision_result=vision_res,
                detections_in_roi=(),
                metrics=ObservationMetrics(
                    in_roi_now=0,
                    total_detected_in_frame=0,
                    excluded_outside_roi=0,
                    unique_vehicles_total=None,
                ),
                frame_sequence=read_res.frame_sequence,
            )
            self._notify_consumers(envelope)
            return envelope

        frame = read_res.frame
        profile = slot.effective_profile
        perspective = profile.perspective.value
        lane_id = profile.lane_id
        cam_code_norm = slot.camera.codigo.strip().upper()

        # 3. Validación de matriz BGR y proyección geométrica del ROI
        try:
            frame_w, frame_h = validate_bgr_frame(frame)
            pixel_roi = project_normalized_roi(slot.area, frame_w, frame_h)
        except (FrameValidationError, ValueError) as exc:
            self.reset_camera_state(slot.camera.codigo, reason="INVALID_FRAME_OR_ROI")
            self._record_camera_drop(
                slot.camera.codigo,
                reason="INVALID_FRAME_OR_ROI",
                policy="DROP_INVALID_FRAME",
                status=VisionStatus.CAMERA_ERROR.value,
            )
            vision_res = VisionResult(
                status=VisionStatus.CAMERA_ERROR,
                timestamp=read_res.captured_at,
                vehicle_detected=False,
                error_message=f"Fotograma o ROI inválido: {exc}",
            )
            envelope = self._build_envelope(
                slot=slot,
                vision_result=vision_res,
                detections_in_roi=(),
                metrics=ObservationMetrics(),
                frame_sequence=read_res.frame_sequence,
            )
            self._notify_consumers(envelope)
            return envelope

        # 4. Ejecución aislada del detector de vehículos
        try:
            if self._detector_supports_context:
                det_kwargs: Dict[str, Any] = {
                    "camera_code": slot.camera.codigo,
                    "max_wait_ms": self._max_inference_wait_ms,
                }
                if self._detector_supports_empty_stride and getattr(profile, "frontal_aux_empty_stride", None):
                    # Solo sobreescribir el stride del detector si fue configurado explícitamente >1 en el perfil
                    # o respetar el valor del detector (que ya carga stride=5 en producción vía env_loader)
                    if profile.frontal_aux_empty_stride != 5:
                        det_kwargs["empty_aux_stride"] = profile.frontal_aux_empty_stride
                raw_candidates = tuple(self._detector.detect(frame, **det_kwargs) or ())
            else:
                raw_candidates = tuple(self._detector.detect(frame) or ())
        except Exception as exc:
            is_bp = exc.__class__.__name__ == "InferenceBackpressureError"
            if is_bp:
                self._record_camera_drop(
                    slot.camera.codigo,
                    reason="GPU_BACKPRESSURE_TIMEOUT",
                    policy="DROP_ON_GPU_BACKPRESSURE",
                    wait_ms=self._max_inference_wait_ms,
                    status=VisionStatus.VISION_ERROR.value,
                )
                logger.warning(
                    "Frame descartado por saturación GPU en cámara '%s' (policy=DROP_ON_GPU_BACKPRESSURE, wait_ms=%s): %s",
                    slot.camera.codigo,
                    self._max_inference_wait_ms,
                    exc,
                )
            else:
                self._record_camera_drop(
                    slot.camera.codigo,
                    reason="INFERENCE_ERROR",
                    policy="FAIL_SAFE_VISION_ERROR",
                    status=VisionStatus.VISION_ERROR.value,
                )
                logger.error(
                    "Error técnico de inferencia en cámara '%s': %s",
                    slot.camera.codigo,
                    exc,
                )
            vision_res = VisionResult(
                status=VisionStatus.VISION_ERROR,
                timestamp=read_res.captured_at,
                vehicle_detected=False,
                error_message=f"Fallo en inferencia vehicular: {exc}",
            )
            envelope = self._build_envelope(
                slot=slot,
                vision_result=vision_res,
                detections_in_roi=(),
                metrics=ObservationMetrics(),
                frame_sequence=read_res.frame_sequence,
            )
            self._notify_consumers(envelope)
            return envelope

        det_qwait = getattr(self._detector, "_last_queue_wait_ms", None)
        det_inf_model = getattr(self._detector, "last_inference_model", None)
        if not det_inf_model:
            eff_path = getattr(self._detector, "effective_model_path", None)
            det_inf_model = str(eff_path).split("\\")[-1].split("/")[-1] if eff_path else type(self._detector).__name__
        self._record_camera_processed(
            slot.camera.codigo,
            step_ms=(time.perf_counter() - t_step0) * 1000.0,
            queue_wait_ms=det_qwait if isinstance(det_qwait, (int, float)) else None,
            status="PROCESSED",
            inference_model=det_inf_model,
        )

        # 5. Filtrado por perfil de cámara, umbral de confianza y centroide en ROI (RF-03 + A3)
        detections_in_roi, excluded_outside_roi = filter_detections_by_roi(
            detections=raw_candidates,
            pixel_roi=pixel_roi,
            min_confidence=self._settings.vehicle_confidence_threshold,
            profile=profile,
            type_mapper=map_raw_label_to_domain_vehicle_type,
        )

        # 5b. Actualización de máquina de estados temporal por cámara (A6)
        temporal_snapshot: Optional[Any] = None
        if self._temporal_tracker is not None:
            first_type = (
                map_raw_label_to_domain_vehicle_type(detections_in_roi[0].raw_label)
                if detections_in_roi
                else None
            )
            first_conf = detections_in_roi[0].confidence if detections_in_roi else None
            try:
                temporal_snapshot = self._temporal_tracker.update(
                    slot.camera.codigo,
                    roi_vehicle_detected=bool(detections_in_roi),
                    raw_vehicle_detected=bool(raw_candidates),
                    frame_sequence=read_res.frame_sequence,
                    vehicle_type=first_type,
                    vehicle_confidence=first_conf,
                    wall_timestamp=read_res.captured_at.timestamp(),
                )
            except Exception as fsm_exc:
                logger.debug("Actualización no fatal de FSM temporal en '%s': %s", slot.camera.codigo, fsm_exc)

        metrics = ObservationMetrics(
            in_roi_now=len(detections_in_roi),
            total_detected_in_frame=len(raw_candidates),
            excluded_outside_roi=excluded_outside_roi,
            unique_vehicles_total=None,
        )

        # 6. Ausencia de vehículos dentro del ROI -> NO_VEHICLE_DETECTED (no se persiste)
        if not detections_in_roi:
            # Limpiar track/consenso/caché cuando la FSM confirma salida o reposo
            if temporal_snapshot is None or temporal_snapshot.detection_status in (
                TemporalDetectionStatus.NO_VEHICLE_DETECTED,
                TemporalDetectionStatus.VEHICLE_LOST,
            ):
                if self._plate_consensus is not None:
                    self._plate_consensus.reset_camera(cam_code_norm)
                with self._runtime_state_lock:
                    self._camera_track_ids.pop(cam_code_norm, None)
                    self._camera_color_cache.pop(cam_code_norm, None)
                    self._camera_persisted_plates.pop(cam_code_norm, None)

            if self._ocr_skip_predicate is not None:
                try:
                    self._ocr_skip_predicate(slot.camera.codigo, False)
                except Exception:
                    pass
            vision_res = VisionResult(
                status=VisionStatus.NO_VEHICLE_DETECTED,
                timestamp=read_res.captured_at,
                vehicle_detected=False,
                vehicle_confidence=None,
                vehicle_type_pred=None,
                plate_located=False,
                plate_text=None,
                plate_confidence=None,
                evidence_path=None,
                error_message=None,
            )
            envelope = self._build_envelope(
                slot=slot,
                vision_result=vision_res,
                detections_in_roi=(),
                metrics=metrics,
                frame_sequence=read_res.frame_sequence,
                temporal_snapshot=temporal_snapshot,
                ocr_stage=PlateObservationStage.NO_PLATE.value,
                track_id=None,
            )
            self._notify_consumers(envelope)
            return envelope

        # Asignar o mantener track_id para la ventana de presencia activa
        with self._runtime_state_lock:
            active_track_id = self._camera_track_ids.get(cam_code_norm)
            if active_track_id is None:
                next_seq = self._camera_track_seq.get(cam_code_norm, 0) + 1
                self._camera_track_seq[cam_code_norm] = next_seq
                active_track_id = f"{cam_code_norm}-T{next_seq:05d}"
                self._camera_track_ids[cam_code_norm] = active_track_id

        # 7. Clasificación modular de color condicional con caché por track (A5 + A6)
        enriched_detections = []
        all_color_results = []
        use_cached_colors = False
        cached_color_list: List[Any] = []

        if profile.color_enabled and profile.color_on_stable_only and persist_as_new_event is not True:
            with self._runtime_state_lock:
                c_entry = self._camera_color_cache.get(cam_code_norm)
                if (
                    c_entry is not None
                    and c_entry.get("track_id") == active_track_id
                    and c_entry.get("det_count") == len(detections_in_roi)
                    and int(c_entry.get("age_frames", 0)) < 10
                    and c_entry.get("all_reliable", False)
                ):
                    c_entry["age_frames"] = int(c_entry.get("age_frames", 0)) + 1
                    cached_color_list = list(c_entry["results"])
                    use_cached_colors = True

        if use_cached_colors and len(cached_color_list) == len(detections_in_roi):
            with self._color_metrics_lock:
                self._color_cache_hits += 1
            all_color_results = cached_color_list
            for det, det_color_res in zip(detections_in_roi, all_color_results):
                enriched_detections.append(
                    RawVehicleDetection(
                        bbox=det.bbox,
                        confidence=det.confidence,
                        raw_label=det.raw_label,
                        detection_id=det.detection_id,
                        track_id=det.track_id or active_track_id,
                        vehicle_id=det.vehicle_id,
                        color_result=det_color_res,
                    )
                )
        else:
            for det in detections_in_roi:
                det_vehicle_type = map_raw_label_to_domain_vehicle_type(det.raw_label)
                det_color_res = self._classify_vehicle_color(
                    frame=frame,
                    detection=det,
                    domain_vehicle_type=det_vehicle_type,
                    codigo_camara=slot.camera.codigo,
                    perspective=perspective,
                )
                all_color_results.append(det_color_res)
                enriched_detections.append(
                    RawVehicleDetection(
                        bbox=det.bbox,
                        confidence=det.confidence,
                        raw_label=det.raw_label,
                        detection_id=det.detection_id,
                        track_id=det.track_id or active_track_id,
                        vehicle_id=det.vehicle_id,
                        color_result=det_color_res,
                    )
                )
            with self._runtime_state_lock:
                self._camera_color_cache[cam_code_norm] = {
                    "track_id": active_track_id,
                    "det_count": len(detections_in_roi),
                    "age_frames": 0,
                    "all_reliable": all(bool(getattr(r, "is_reliable", False)) for r in all_color_results),
                    "results": list(all_color_results),
                }

        detections_in_roi = tuple(enriched_detections)
        primary = detections_in_roi[0]
        domain_vehicle_type = map_raw_label_to_domain_vehicle_type(primary.raw_label)
        color_res = all_color_results[0]

        # 7b. Reconocimiento OCR por perfil/perspectiva + consenso temporal (A4 + A6)
        plate_res: Optional[Any] = None
        plate_status = VisionStatus.VEHICLE_DETECTED_NO_PLATE
        plate_located = False
        plate_text_norm: Optional[str] = None
        plate_conf: Optional[float] = None
        plate_raw_text: Optional[str] = None
        ocr_stage: str = PlateObservationStage.NO_PLATE.value

        if self._plate_recognizer is not None and profile.ocr_enabled:
            skip_ocr = False
            if self._ocr_skip_predicate is not None:
                try:
                    skip_ocr = bool(self._ocr_skip_predicate(slot.camera.codigo, True))
                except Exception:
                    skip_ocr = False

            if not skip_ocr:
                try:
                    plate_res = self._invoke_plate_recognizer(
                        frame=frame,
                        bbox=primary.bbox,
                        perspective=perspective,
                        vehicle_type=domain_vehicle_type,
                        allow_two_line=profile.allow_two_line_plates,
                        min_confidence=profile.ocr_min_confidence,
                    )
                    if plate_res is not None:
                        plate_raw_text = getattr(plate_res, "raw_text", None)
                        raw_is_readable = bool(getattr(plate_res, "is_readable", False))
                        raw_plate_located = bool(getattr(plate_res, "plate_located", False))
                        raw_norm = getattr(plate_res, "normalized_text", None) if raw_is_readable else None
                        raw_conf = getattr(plate_res, "confidence", None) if raw_is_readable else None

                        if self._plate_consensus is not None and raw_norm:
                            cons_dec = self._plate_consensus.observe(
                                cam_code_norm,
                                normalized_text=raw_norm,
                                raw_text=plate_raw_text,
                                confidence=raw_conf,
                                perspective=perspective,
                                min_confirm_reads_override=profile.ocr_consensus_frames,
                                allow_fast_confirm_override=profile.allow_fast_confirm,
                                fast_confirm_confidence_override=profile.ocr_fast_confirm_confidence,
                            )
                            ocr_stage = cons_dec.stage.value
                            if cons_dec.stage == PlateObservationStage.PLATE_CONFIRMED:
                                plate_status = VisionStatus.VEHICLE_DETECTED_PLATE_READ
                                plate_located = True
                                plate_text_norm = cons_dec.confirmed_plate
                                plate_conf = cons_dec.confidence
                            else:
                                # PLATE_CANDIDATE o PLATE_UNCERTAIN: fail-closed, no emitir PLATE_READ
                                plate_status = VisionStatus.VEHICLE_DETECTED_PLATE_UNREADABLE
                                plate_located = True
                                plate_text_norm = None
                                plate_conf = None
                        elif raw_is_readable:
                            ocr_stage = PlateObservationStage.PLATE_CONFIRMED.value
                            plate_status = VisionStatus.VEHICLE_DETECTED_PLATE_READ
                            plate_located = True
                            plate_text_norm = raw_norm
                            plate_conf = raw_conf
                        elif raw_plate_located:
                            ocr_stage = PlateObservationStage.PLATE_UNCERTAIN.value
                            plate_status = VisionStatus.VEHICLE_DETECTED_PLATE_UNREADABLE
                            plate_located = True
                except Exception as ocr_exc:
                    logger.warning(
                        "Fallo no bloqueante en reconocimiento OCR para cámara '%s': %s",
                        slot.camera.codigo,
                        ocr_exc,
                    )
                    ocr_stage = PlateObservationStage.PLATE_UNCERTAIN.value
                    plate_status = VisionStatus.VEHICLE_DETECTED_PLATE_UNREADABLE
                    plate_located = False

        should_persist = (
            persist_as_new_event
            if persist_as_new_event is not None
            else (
                bool(self._new_event_predicate(slot.camera.codigo, detections_in_roi))
                if self._new_event_predicate is not None
                else False
            )
        )
        # Solo promover persistencia automática ante nueva placa CONFIRMADA cuando el llamador
        # no solicitó explícitamente persist_as_new_event=False y no se persistió ya en este track
        if (
            persist_as_new_event is None
            and plate_status == VisionStatus.VEHICLE_DETECTED_PLATE_READ
            and plate_text_norm is not None
            and self._detection_repository is not None
        ):
            with self._runtime_state_lock:
                persisted_set = self._camera_persisted_plates.setdefault(cam_code_norm, set())
                if plate_text_norm not in persisted_set:
                    should_persist = True
                    persisted_set.add(plate_text_norm)

        orig_rel_path: Optional[str] = None
        annot_rel_path: Optional[str] = None
        id_deteccion: Optional[UUID] = None
        evidence_save_res: Optional[EvidenceSaveResult] = None

        if should_persist:
            annotated_img = (
                render_annotated_frame(frame, detections_in_roi, pixel_roi)
                if self._settings.save_annotated_evidence
                else None
            )
            evidence_save_res = self._evidence_storage.save_evidence(
                original_frame=frame,
                codigo_camara=slot.camera.codigo,
                timestamp=read_res.captured_at,
                annotated_frame=annotated_img,
            )
            orig_rel_path = evidence_save_res.primary_db_path
            annot_rel_path = evidence_save_res.annotated_rel_path

        color_hex_val = getattr(color_res, "color_hex", None)
        vision_res = VisionResult(
            status=plate_status,
            timestamp=read_res.captured_at,
            vehicle_detected=True,
            vehicle_confidence=primary.confidence,
            vehicle_type_pred=domain_vehicle_type,
            plate_located=plate_located,
            plate_text=plate_text_norm,
            plate_confidence=plate_conf,
            evidence_path=orig_rel_path,
            error_message=None,
            vehicle_color_pred=color_res.predominant_color.value,
            vehicle_color_confidence=color_res.confidence,
            vehicle_color_hex=color_hex_val,
        )

        # 8. Persistencia relacional con limpieza compensatoria ante fallo SQL (compatible V004 y V006)
        if should_persist and self._detection_repository is not None:
            ddl_safe_type = map_tipo_vehiculo_ddl_v1(domain_vehicle_type)
            color_meta = {
                "extraction_method": getattr(color_res, "extraction_method", None),
                "regions_sampled": getattr(color_res, "regions_sampled", 0),
                "regions_consistent": getattr(color_res, "regions_consistent", 0),
                "dominant_lab": list(color_res.dominant_lab) if getattr(color_res, "dominant_lab", None) else None,
                "dominant_rgb": list(color_res.dominant_rgb) if getattr(color_res, "dominant_rgb", None) else None,
                "status": color_res.status.value if hasattr(color_res, "status") else None,
            }
            dto = DetectionInsertDTO(
                id_area_vision=slot.area.id_area_vision,
                placa_detectada=vision_res.plate_text,
                confianza_placa=vision_res.plate_confidence,
                confianza_vehiculo=vision_res.vehicle_confidence,
                tipo_vehiculo_pred=ddl_safe_type,
                ruta_evidencia_foto=orig_rel_path,
                fecha_hora=vision_res.timestamp,
                color_vehiculo_pred=color_res.predominant_color.value,
                color_hex=color_hex_val,
                confianza_color=color_res.confidence,
                color_metadata=color_meta,
                perspectiva=perspective,
                ocr_estado=ocr_stage,
                track_id=active_track_id,
            )
            try:
                id_deteccion = self._detection_repository.persist_detection(dto)
            except Exception as exc:
                logger.error(
                    "Fallo al persistir detección en PostgreSQL para cámara '%s'; "
                    "ejecutando limpieza compensatoria de evidencia: %s",
                    slot.camera.codigo,
                    exc,
                )
                if evidence_save_res is not None and evidence_save_res.saved:
                    self._evidence_storage.rollback_evidence(evidence_save_res)
                raise

        envelope = self._build_envelope(
            slot=slot,
            vision_result=vision_res,
            detections_in_roi=detections_in_roi,
            metrics=metrics,
            id_deteccion=id_deteccion,
            frame_sequence=read_res.frame_sequence,
            original_evidence_path=orig_rel_path,
            annotated_evidence_path=annot_rel_path,
            vehicle_color_result=color_res,
            vehicle_color_results=tuple(all_color_results),
            plate_raw_text=plate_raw_text,
            plate_recognition_result=plate_res,
            temporal_snapshot=temporal_snapshot,
            ocr_stage=ocr_stage,
            track_id=active_track_id,
        )
        self._notify_consumers(envelope)
        return envelope

    def step_all_cameras(
        self,
        persist_as_new_event: Optional[bool] = None,
    ) -> Dict[str, Optional[VisionObservationEnvelope]]:
        """
        Ejecuta ``process_camera_step`` sobre todas las cámaras registradas en la
        topología validada, aislando los errores para que un fallo en una cámara
        jamás detenga el procesamiento de la otra.
        """
        if not self._initialized or self._registry is None:
            raise TopologyValidationError(
                TopologyErrorCode.ERR_BD_CONEXION,
                "El coordinador de visión no ha sido inicializado con una topología válida.",
            )

        results: Dict[str, Optional[VisionObservationEnvelope]] = {}
        for code in self._registry.registered_camera_codes:
            slot = self._registry.get_slot(code)
            try:
                results[code] = self.process_camera_step(
                    codigo_camara=code,
                    persist_as_new_event=persist_as_new_event,
                )
            except Exception as exc:
                logger.error(
                    "Excepción aislada en ciclo de cámara '%s': %s",
                    code,
                    exc,
                )
                fallback_res = VisionResult(
                    status=VisionStatus.VISION_ERROR,
                    vehicle_detected=False,
                    error_message=f"Fallo aislado en ciclo de coordinación: {exc}",
                )
                env = self._build_envelope(
                    slot=slot,
                    vision_result=fallback_res,
                    detections_in_roi=(),
                    metrics=ObservationMetrics(),
                )
                self._notify_consumers(env)
                results[code] = env

        return results

    def _invoke_plate_recognizer(
        self,
        *,
        frame: Any,
        bbox: Any,
        perspective: str,
        vehicle_type: Optional[str],
        allow_two_line: bool,
        min_confidence: float,
    ) -> Any:
        """Invoca el reconocedor OCR pasando contexto de perspectiva solo si su firma lo soporta."""
        rec_fn = self._plate_recognizer.recognize
        try:
            sig = inspect.signature(rec_fn)
            params = sig.parameters
            accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            extra = {
                "perspective": perspective,
                "vehicle_type": vehicle_type,
                "allow_two_line": allow_two_line,
                "min_confidence": min_confidence,
            }
            if accepts_kw:
                return rec_fn(frame, bbox, **extra)
            filtered = {k: v for k, v in extra.items() if k in params}
            if filtered:
                return rec_fn(frame, bbox, **filtered)
        except (TypeError, ValueError):
            pass
        return rec_fn(frame, bbox)

    def _classify_vehicle_color(
        self,
        *,
        frame: Any,
        detection: RawVehicleDetection,
        domain_vehicle_type: Optional[str],
        codigo_camara: str,
        perspective: str = "FRONTAL",
    ) -> VehicleColorResult:
        """
        Invoca el clasificador modular de color de forma aislada y fail-safe.
        Cualquier excepción inesperada se registra y cae en ``UNKNOWN`` sin
        interrumpir el ciclo de detección vehicular.
        """
        t0 = time.perf_counter()
        try:
            classify_fn = self._color_classifier.classify
            extra_kw: Dict[str, Any] = {}
            try:
                sig = inspect.signature(classify_fn)
                if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()) or "perspective" in sig.parameters:
                    extra_kw["perspective"] = perspective
            except (TypeError, ValueError):
                pass
            res = classify_fn(
                frame,
                detection.bbox,
                vehicle_class=domain_vehicle_type or detection.raw_label,
                detection_confidence=detection.confidence,
                **extra_kw,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            with self._color_metrics_lock:
                self._color_classified_total += 1
                if res.predominant_color == VehicleColor.UNKNOWN:
                    self._color_unknown_total += 1
                self._color_latency_ms_window.append(elapsed_ms)
            return res
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            logger.warning(
                "Fallo no bloqueante en clasificación de color vehicular para cámara '%s': %s",
                codigo_camara,
                exc,
            )
            with self._color_metrics_lock:
                self._color_error_total += 1
                self._color_unknown_total += 1
                self._color_latency_ms_window.append(elapsed_ms)
            return VehicleColorResult(
                predominant_color=VehicleColor.UNKNOWN,
                confidence=0.0,
                status=ColorClassificationStatus.CLASSIFIER_ERROR,
                quality=ColorRegionQuality(
                    bbox_area_px=detection.bbox.area,
                    usable_body_pixels=0,
                    usable_pixel_ratio=0.0,
                    mean_luminance_l=0.0,
                    std_luminance_l=0.0,
                    mean_saturation_s=0.0,
                    mean_chroma_ab=0.0,
                    shadow_ratio=0.0,
                    glare_ratio=0.0,
                    background_excluded_ratio=0.0,
                    sharpness_laplacian=0.0,
                    is_sufficient=False,
                    limitations=("CLASSIFIER_EXCEPTION_FALLBACK",),
                ),
                category_scores={VehicleColor.UNKNOWN.value: 1.0},
                vehicle_class=domain_vehicle_type or detection.raw_label,
                detection_confidence=detection.confidence,
                processing_time_ms=elapsed_ms,
            )

    def _classify_primary_vehicle_color(
        self,
        *,
        frame: Any,
        primary: RawVehicleDetection,
        domain_vehicle_type: Optional[str],
        codigo_camara: str,
    ) -> VehicleColorResult:
        """Alias retrocompatible para clasificación del vehículo primario."""
        return self._classify_vehicle_color(
            frame=frame,
            detection=primary,
            domain_vehicle_type=domain_vehicle_type,
            codigo_camara=codigo_camara,
        )

    @staticmethod
    def _build_envelope(
        slot: BoundCameraSlot,
        vision_result: VisionResult,
        detections_in_roi: Sequence[RawVehicleDetection],
        metrics: ObservationMetrics,
        id_deteccion: Optional[UUID] = None,
        frame_sequence: Optional[int] = None,
        original_evidence_path: Optional[str] = None,
        annotated_evidence_path: Optional[str] = None,
        vehicle_color_result: Optional[Any] = None,
        vehicle_color_results: Optional[Sequence[Any]] = None,
        plate_raw_text: Optional[str] = None,
        plate_recognition_result: Optional[Any] = None,
        temporal_snapshot: Optional[Any] = None,
        ocr_stage: Optional[str] = None,
        track_id: Optional[str] = None,
    ) -> VisionObservationEnvelope:
        profile = slot.effective_profile
        return VisionObservationEnvelope(
            vision_result=vision_result,
            id_camara=slot.camera.id_camara,
            codigo_camara=slot.camera.codigo,
            id_area_vision=slot.area.id_area_vision,
            codigo_area=slot.area.codigo,
            tipo_movimiento=slot.area.tipo_movimiento,
            detections_in_roi=tuple(detections_in_roi),
            metrics=metrics,
            id_deteccion=id_deteccion,
            frame_sequence=frame_sequence,
            original_evidence_path=original_evidence_path,
            annotated_evidence_path=annotated_evidence_path,
            vehicle_color_result=vehicle_color_result,
            vehicle_color_results=tuple(vehicle_color_results or ()),
            plate_raw_text=plate_raw_text,
            plate_recognition_result=plate_recognition_result,
            perspective=profile.perspective.value,
            lane_id=profile.lane_id,
            temporal_snapshot=temporal_snapshot,
            ocr_stage=ocr_stage,
            track_id=track_id,
        )

    def _notify_consumers(self, envelope: VisionObservationEnvelope) -> None:
        for consumer in self._consumers:
            try:
                consumer.on_observation(envelope)
            except Exception as exc:
                logger.warning(
                    "Consumidor de observación lanzó excepción no fatal: %s",
                    exc,
                )
