"""
VIGIA_Vision.config.camera_profile
==================================
Perfiles de procesamiento validados e inmutables por cámara y perspectiva
para la arquitectura compartida (Alternativa B) de VIGÍA Vision Systems
(VISION-06A — Bloque A3).

Principios de diseño:
- Un único motor YOLO compartido (`YoloVehicleDetector`); cada cámara define
  su perspectiva, carril, umbrales por tipo de vehículo, estrategia OCR y
  banderas de atributos sin duplicar modelos ni pipelines.
- 100% retrocompatible con las cámaras frontales actuales (`CAM-ENTRADA`,
  `CAM-SALIDA`): si no se provee perfil explícito, se deriva un perfil
  `FRONTAL` idéntico al comportamiento validado en `VISION-06`.
- El tipo de vehículo siempre se determina por evidencia visual (`YOLO26x`),
  nunca de forma rígida por la cámara; `expected_vehicle_types` solo acota
  o calibra umbrales por clase cuando corresponde.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Tuple


class CameraPerspective(str, Enum):
    """Perspectiva física de observación vehicular de una cámara."""

    FRONTAL = "FRONTAL"
    TRASERA = "TRASERA"
    LATERAL = "LATERAL"

    @classmethod
    def coerce(cls, raw: Any, default: "CameraPerspective" = None) -> "CameraPerspective":
        if isinstance(raw, cls):
            return raw
        if raw is None or not str(raw).strip():
            return default if default is not None else cls.FRONTAL
        norm = str(raw).strip().upper()
        aliases = {
            "FRONT": cls.FRONTAL,
            "FRONTAL": cls.FRONTAL,
            "REAR": cls.TRASERA,
            "BACK": cls.TRASERA,
            "TRASERA": cls.TRASERA,
            "POSTERIOR": cls.TRASERA,
            "SIDE": cls.LATERAL,
            "LATERAL": cls.LATERAL,
        }
        if norm in aliases:
            return aliases[norm]
        raise ValueError(
            f"Perspectiva de cámara inválida: {raw!r}. "
            "Valores permitidos: 'FRONTAL', 'TRASERA', 'LATERAL'."
        )


DEFAULT_VEHICLE_TYPES: Tuple[str, ...] = (
    "AUTOMOVIL",
    "MOTOCICLETA",
    "CAMIONETA",
    "CAMION",
    "AUTOBUS",
)


def _validate_unit_float(name: str, value: Any, *, min_exclusive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}={value!r} debe ser un número finito en [0.0, 1.0].")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name}={value!r} debe ser finito.")
    if min_exclusive:
        if not (0.0 < num <= 1.0):
            raise ValueError(f"{name}={value!r} debe pertenecer a (0.0, 1.0].")
    else:
        if not (0.0 <= num <= 1.0):
            raise ValueError(f"{name}={value!r} debe pertenecer a [0.0, 1.0].")
    return num


@dataclass(frozen=True)
class CameraProcessingProfile:
    """
    Perfil operativo inmutable de procesamiento visual por cámara.

    Atributos principales
    ---------------------
    camera_code : str
        Código canónico de la cámara (ej. ``'CAM-ENTRADA'``, ``'CAM-ENTRADA-TRASERA'``).
    lane_id : str
        Identificador lógico del carril para correlación y deduplicación multicámara
        (ej. ``'CARRIL-ENTRADA'``, ``'CARRIL-SALIDA'``).
    tipo_movimiento : str
        Dirección de circulación del carril: ``'ENTRADA'`` o ``'SALIDA'``.
    perspective : CameraPerspective
        Perspectiva física de la cámara (``FRONTAL``, ``TRASERA`` o ``LATERAL``).
    expected_vehicle_types : Tuple[str, ...]
        Subconjunto de tipos vehiculares de dominio aceptados en esta cámara.
    default_confidence_threshold : float
        Umbral base de confianza vehicular en ROI (por defecto ``0.70``).
    confidence_by_type : Mapping[str, float]
        Overrides opcionales de umbral por tipo de vehículo (ej. ``{'MOTOCICLETA': 0.55}``
        en perspectiva trasera sin relajar el umbral de automóviles).
    plate_crop_profile : str
        Estrategia de extracción de recortes OCR: ``'FRONTAL_CAR'`` o ``'REAR_AUTO_MOTO'``.
    ocr_enabled : bool
        Habilita reconocimiento OCR de matrículas en esta cámara.
    ocr_min_confidence : float
        Confianza mínima de caja OCR para aceptar un candidato.
    ocr_consensus_frames : int
        Número de lecturas coincidentes requeridas para confirmar matrícula
        (``PLATE_CONFIRMED``). ``1`` mantiene modo inmediato; ``>= 2`` activa
        consenso temporal multi-frame.
    ocr_fast_confirm_confidence : float
        Umbral opcional de confianza muy alta (>=0.96) que puede confirmar en
        1 lectura cuando ``allow_fast_confirm=True``.
    allow_fast_confirm : bool
        Si es ``True``, lecturas con confianza >= ``ocr_fast_confirm_confidence``
        confirman sin esperar segundo frame.
    allow_two_line_plates : bool
        Habilita fusión vertical+horizontal de placas en 2 renglones (motocicletas).
    color_enabled : bool
        Habilita clasificación cromática multi-región de carrocería.
    color_on_stable_only : bool
        Si es ``True``, ejecuta color solo al confirmar presencia estable o
        en refrescos periódicos, reutilizando caché intra-evento.
    frontal_aux_empty_stride : int
        Cadencia de disparo de la sonda auxiliar EXP-10 (384px) en frames vacíos
        (``1`` = cada frame vacío; ``5`` = cada 5 frames vacíos).
    roi_normalized : Optional[Tuple[float, float, float, float]]
        ROI normalizada ``(x_min, y_min, x_max, y_max)`` opcional de referencia.
    """

    camera_code: str
    lane_id: str = "CARRIL-ENTRADA"
    tipo_movimiento: str = "ENTRADA"
    perspective: CameraPerspective = CameraPerspective.FRONTAL
    expected_vehicle_types: Tuple[str, ...] = DEFAULT_VEHICLE_TYPES
    default_confidence_threshold: float = 0.70
    confidence_by_type: Mapping[str, float] = field(default_factory=dict)
    plate_crop_profile: str = "FRONTAL_CAR"
    ocr_enabled: bool = True
    ocr_min_confidence: float = 0.60
    ocr_consensus_frames: int = 2
    ocr_fast_confirm_confidence: float = 0.96
    allow_fast_confirm: bool = True
    allow_two_line_plates: bool = False
    color_enabled: bool = True
    color_on_stable_only: bool = True
    frontal_aux_empty_stride: int = 5
    roi_normalized: Optional[Tuple[float, float, float, float]] = None

    def __post_init__(self) -> None:
        if not isinstance(self.camera_code, str) or not self.camera_code.strip():
            raise ValueError("camera_code no puede estar vacío.")
        if not isinstance(self.lane_id, str) or not self.lane_id.strip():
            raise ValueError("lane_id no puede estar vacío.")

        mov = str(self.tipo_movimiento or "").strip().upper()
        if mov not in ("ENTRADA", "SALIDA"):
            raise ValueError(f"tipo_movimiento={self.tipo_movimiento!r} debe ser 'ENTRADA' o 'SALIDA'.")

        persp = CameraPerspective.coerce(self.perspective)
        def_conf = _validate_unit_float(
            "default_confidence_threshold", self.default_confidence_threshold, min_exclusive=True
        )
        ocr_conf = _validate_unit_float("ocr_min_confidence", self.ocr_min_confidence, min_exclusive=True)
        fast_conf = _validate_unit_float(
            "ocr_fast_confirm_confidence", self.ocr_fast_confirm_confidence, min_exclusive=True
        )

        if isinstance(self.ocr_consensus_frames, bool) or not isinstance(self.ocr_consensus_frames, int) or self.ocr_consensus_frames < 1:
            raise ValueError("ocr_consensus_frames debe ser un entero >= 1.")
        if isinstance(self.frontal_aux_empty_stride, bool) or not isinstance(self.frontal_aux_empty_stride, int) or self.frontal_aux_empty_stride < 1:
            raise ValueError("frontal_aux_empty_stride debe ser un entero >= 1.")

        crop_prof = str(self.plate_crop_profile or "FRONTAL_CAR").strip().upper()
        if crop_prof not in ("FRONTAL_CAR", "REAR_AUTO_MOTO", "AUTO"):
            raise ValueError(f"plate_crop_profile inválido: {self.plate_crop_profile!r}.")

        norm_types = tuple(
            str(t).strip().upper() for t in self.expected_vehicle_types if str(t).strip()
        )
        if not norm_types:
            raise ValueError("expected_vehicle_types debe contener al menos un tipo vehicular.")

        norm_conf_map: Dict[str, float] = {}
        for k, v in dict(self.confidence_by_type or {}).items():
            norm_conf_map[str(k).strip().upper()] = _validate_unit_float(
                f"confidence_by_type[{k!r}]", v, min_exclusive=True
            )

        if self.roi_normalized is not None:
            if len(self.roi_normalized) != 4:
                raise ValueError("roi_normalized debe tener 4 coordenadas (x_min, y_min, x_max, y_max).")
            x1, y1, x2, y2 = (float(c) for c in self.roi_normalized)
            if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
                raise ValueError(f"roi_normalized inválida: {self.roi_normalized!r}.")
            object.__setattr__(self, "roi_normalized", (x1, y1, x2, y2))

        object.__setattr__(self, "camera_code", self.camera_code.strip().upper())
        object.__setattr__(self, "lane_id", self.lane_id.strip().upper())
        object.__setattr__(self, "tipo_movimiento", mov)
        object.__setattr__(self, "perspective", persp)
        object.__setattr__(self, "expected_vehicle_types", norm_types)
        object.__setattr__(self, "default_confidence_threshold", def_conf)
        object.__setattr__(self, "confidence_by_type", norm_conf_map)
        object.__setattr__(self, "plate_crop_profile", crop_prof)
        object.__setattr__(self, "ocr_min_confidence", ocr_conf)
        object.__setattr__(self, "ocr_fast_confirm_confidence", fast_conf)

    def confidence_threshold_for(self, vehicle_type: Optional[str]) -> float:
        """Retorna el umbral mínimo de confianza aplicable a ``vehicle_type``."""
        if vehicle_type:
            key = vehicle_type.strip().upper()
            if key in self.confidence_by_type:
                return float(self.confidence_by_type[key])
        return self.default_confidence_threshold

    def accepts_vehicle_type(self, vehicle_type: Optional[str]) -> bool:
        """Indica si ``vehicle_type`` pertenece a los tipos esperados por el perfil."""
        if not vehicle_type:
            return True
        return vehicle_type.strip().upper() in self.expected_vehicle_types

    def to_dict(self) -> Dict[str, Any]:
        return {
            "camera_code": self.camera_code,
            "lane_id": self.lane_id,
            "tipo_movimiento": self.tipo_movimiento,
            "perspective": self.perspective.value,
            "expected_vehicle_types": list(self.expected_vehicle_types),
            "default_confidence_threshold": self.default_confidence_threshold,
            "confidence_by_type": dict(self.confidence_by_type),
            "plate_crop_profile": self.plate_crop_profile,
            "ocr_enabled": self.ocr_enabled,
            "ocr_min_confidence": self.ocr_min_confidence,
            "ocr_consensus_frames": self.ocr_consensus_frames,
            "ocr_fast_confirm_confidence": self.ocr_fast_confirm_confidence,
            "allow_fast_confirm": self.allow_fast_confirm,
            "allow_two_line_plates": self.allow_two_line_plates,
            "color_enabled": self.color_enabled,
            "color_on_stable_only": self.color_on_stable_only,
            "frontal_aux_empty_stride": self.frontal_aux_empty_stride,
            "roi_normalized": list(self.roi_normalized) if self.roi_normalized else None,
        }

    @classmethod
    def default_frontal(
        cls,
        camera_code: str,
        *,
        tipo_movimiento: str = "ENTRADA",
        lane_id: Optional[str] = None,
        default_confidence_threshold: float = 0.70,
        roi_normalized: Optional[Tuple[float, float, float, float]] = None,
    ) -> "CameraProcessingProfile":
        """Perfil frontal estándar compatible con el comportamiento validado en VISION-06."""
        mov = str(tipo_movimiento or "ENTRADA").strip().upper()
        resolved_lane = lane_id or f"CARRIL-{mov}"
        return cls(
            camera_code=camera_code,
            lane_id=resolved_lane,
            tipo_movimiento=mov,
            perspective=CameraPerspective.FRONTAL,
            expected_vehicle_types=DEFAULT_VEHICLE_TYPES,
            default_confidence_threshold=default_confidence_threshold,
            confidence_by_type={},
            plate_crop_profile="FRONTAL_CAR",
            ocr_enabled=True,
            ocr_min_confidence=0.60,
            ocr_consensus_frames=2,
            ocr_fast_confirm_confidence=0.96,
            allow_fast_confirm=True,
            allow_two_line_plates=False,
            color_enabled=True,
            color_on_stable_only=True,
            frontal_aux_empty_stride=5,
            roi_normalized=roi_normalized,
        )

    @classmethod
    def default_rear(
        cls,
        camera_code: str,
        *,
        tipo_movimiento: str = "ENTRADA",
        lane_id: Optional[str] = None,
        default_confidence_threshold: float = 0.70,
        motorcycle_confidence_threshold: float = 0.55,
        roi_normalized: Optional[Tuple[float, float, float, float]] = None,
    ) -> "CameraProcessingProfile":
        """Perfil trasero optimizado para automóviles y motocicletas (placas de 1 y 2 líneas)."""
        mov = str(tipo_movimiento or "ENTRADA").strip().upper()
        resolved_lane = lane_id or f"CARRIL-{mov}"
        return cls(
            camera_code=camera_code,
            lane_id=resolved_lane,
            tipo_movimiento=mov,
            perspective=CameraPerspective.TRASERA,
            expected_vehicle_types=DEFAULT_VEHICLE_TYPES,
            default_confidence_threshold=default_confidence_threshold,
            confidence_by_type={"MOTOCICLETA": motorcycle_confidence_threshold},
            plate_crop_profile="REAR_AUTO_MOTO",
            ocr_enabled=True,
            ocr_min_confidence=0.58,
            ocr_consensus_frames=2,
            ocr_fast_confirm_confidence=0.96,
            allow_fast_confirm=True,
            allow_two_line_plates=True,
            color_enabled=True,
            color_on_stable_only=True,
            frontal_aux_empty_stride=5,
            roi_normalized=roi_normalized,
        )

    @classmethod
    def from_camera_and_area(
        cls,
        *,
        camera_code: str,
        tipo_movimiento: str,
        perspectiva: Optional[str] = None,
        carril: Optional[str] = None,
        perfil_procesamiento: Optional[Mapping[str, Any]] = None,
        default_confidence_threshold: float = 0.70,
        roi_normalized: Optional[Tuple[float, float, float, float]] = None,
    ) -> "CameraProcessingProfile":
        """
        Construye y valida un `CameraProcessingProfile` a partir de columnas
        PostgreSQL (V004 o V006) y overrides JSONB opcionales.
        """
        persp = CameraPerspective.coerce(perspectiva, default=CameraPerspective.FRONTAL)
        base = (
            cls.default_rear(
                camera_code,
                tipo_movimiento=tipo_movimiento,
                lane_id=carril,
                default_confidence_threshold=default_confidence_threshold,
                roi_normalized=roi_normalized,
            )
            if persp == CameraPerspective.TRASERA
            else cls.default_frontal(
                camera_code,
                tipo_movimiento=tipo_movimiento,
                lane_id=carril,
                default_confidence_threshold=default_confidence_threshold,
                roi_normalized=roi_normalized,
            )
        )
        if persp == CameraPerspective.LATERAL:
            base = cls(
                **{
                    **base.__dict__,
                    "perspective": CameraPerspective.LATERAL,
                }
            )

        if not perfil_procesamiento or not isinstance(perfil_procesamiento, Mapping):
            return base

        merged: Dict[str, Any] = dict(base.__dict__)
        allowed_overrides = {
            "lane_id",
            "perspective",
            "expected_vehicle_types",
            "default_confidence_threshold",
            "confidence_by_type",
            "plate_crop_profile",
            "ocr_enabled",
            "ocr_min_confidence",
            "ocr_consensus_frames",
            "ocr_fast_confirm_confidence",
            "allow_fast_confirm",
            "allow_two_line_plates",
            "color_enabled",
            "color_on_stable_only",
            "frontal_aux_empty_stride",
            "roi_normalized",
        }
        for key, val in perfil_procesamiento.items():
            if key in allowed_overrides and val is not None:
                if key == "expected_vehicle_types":
                    merged[key] = tuple(val)
                elif key == "roi_normalized":
                    merged[key] = tuple(float(x) for x in val)
                else:
                    merged[key] = val
        return cls(**merged)
