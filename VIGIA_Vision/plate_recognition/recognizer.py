"""
VIGIA_Vision.plate_recognition.recognizer
=========================================
Reconocimiento OCR y normalización determinista de matrículas vehiculares
para VIGÍA Vision Systems (VISION-IOT-05).

Garantías de diseño:
1. Normalización estricta: mayúsculas y eliminación exclusiva de espacios y
   separadores de puntuación ('-', '–', '—', '_', '.', ':', '/', ' ').
2. Cero sustituciones silenciosas de caracteres ambiguos (O/0, I/1, B/8, S/5, Z/2).
3. Validación sintáctica de matrícula: exige entre 5 y 8 caracteres alfanuméricos
   con al menos 2 letras y 2 dígitos, descartando leyendas estatales ('NUEVO LEON',
   'CDMX', 'MUESTRA VIGIA') o ruido de fondo.
4. Ejecución desacoplada y fail-safe: cualquier error técnico de OCR retorna
   `PlateRecognitionResult(plate_located=False, raw_text=None, normalized_text=None)`
   impidiendo aperturas por lecturas ambiguas o fallidas.
"""

from __future__ import annotations

import base64
import inspect
import json
import logging
import queue
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, Tuple, runtime_checkable

import cv2
import numpy as np

from VIGIA_Vision.detection.models import BoundingBox

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_PADDLE_PYTHON = (
    _REPO_ROOT / "experiments" / "ocr_validation_04d2" / ".venv_paddleocr" / "Scripts" / "python.exe"
)
_WORKER_SCRIPT = Path(__file__).resolve().parent / "ocr_worker.py"

# Expresión regular para separadores permitidos que se eliminan al normalizar
_SEPARATOR_REGEX = re.compile(r"[\s\-–—_.,;:|/\\'`\"~]+")
# Patrón canónico de matrícula normalizada (5 a 8 caracteres A-Z / 0-9)
_VALID_PLATE_REGEX = re.compile(r"^[A-Z0-9]{5,8}$")
# Patrón de motocicleta (5 a 7 caracteres A-Z / 0-9)
_VALID_MOTO_PLATE_REGEX = re.compile(r"^[A-Z0-9]{5,7}$")

# Palabras reservadas de encabezados/leyendas estatales que jamás son matrículas
_IGNORED_BANNER_TOKENS = frozenset(
    {
        "CDMX",
        "EDOMEX",
        "JALISCO",
        "NUEVOLEON",
        "PUEBLA",
        "QUERETARO",
        "GUANAJUATO",
        "VERACRUZ",
        "MUESTRAVIGIA",
        "MUESTRA",
        "VIGIA",
        "MEXICO",
        "TRANSPORTE",
        "PRIVADO",
        "AUTOMOVIL",
        "DELANTERA",
        "TRASERA",
        "MOTOCICLETA",
        "MOTO",
        "MOTORCYCLE",
        "SERVICIO",
        "PUBLICO",
        "ESTADO",
    }
)


def _is_motorcycle_type(vehicle_type: Optional[str]) -> bool:
    if not vehicle_type:
        return False
    norm = str(vehicle_type).strip().upper()
    return norm in ("MOTOCICLETA", "MOTORCYCLE", "MOTO")


def normalize_plate_text(raw_text: Optional[str]) -> str:
    """
    Normaliza el texto crudo de una matrícula convirtiendo a mayúsculas
    y eliminando exclusivamente espacios y guiones/separadores.

    NO realiza sustituciones silenciosas entre caracteres ambiguos (O/0, I/1, B/8, etc.).
    """
    if not raw_text or not isinstance(raw_text, str):
        return ""
    cleaned = _SEPARATOR_REGEX.sub("", raw_text.strip().upper())
    return cleaned


def is_valid_normalized_plate(
    normalized_text: Optional[str],
    *,
    min_letters: Optional[int] = None,
    min_digits: Optional[int] = None,
    vehicle_type: Optional[str] = None,
) -> bool:
    """
    Verifica que una cadena ya normalizada cumpla la sintaxis de una matrícula
    vehicular válida:
    - Automóvil/camioneta (por defecto): 5-8 caracteres [A-Z0-9], >=2 letras y >=2 dígitos.
    - Motocicleta (``vehicle_type='MOTOCICLETA'``): 5-7 caracteres [A-Z0-9], >=1 letra y >=2 dígitos.
    - No pertenece a leyendas de estado ('NUEVOLEON', 'CDMX', 'MOTOCICLETA', etc.).
    - Cero sustituciones silenciosas de caracteres ambiguos.
    """
    if not normalized_text or not isinstance(normalized_text, str):
        return False
    if normalized_text in _IGNORED_BANNER_TOKENS:
        return False

    is_moto = _is_motorcycle_type(vehicle_type)
    regex = _VALID_MOTO_PLATE_REGEX if is_moto else _VALID_PLATE_REGEX
    if not regex.fullmatch(normalized_text):
        return False

    req_letters = min_letters if min_letters is not None else (1 if is_moto else 2)
    req_digits = min_digits if min_digits is not None else 2

    letters = sum(1 for c in normalized_text if "A" <= c <= "Z")
    digits = sum(1 for c in normalized_text if "0" <= c <= "9")
    return letters >= req_letters and digits >= req_digits


@dataclass(frozen=True)
class PlateRecognitionResult:
    """
    Resultado inmutable del reconocimiento OCR sobre un vehículo o región de placa.
    """

    plate_located: bool = False
    raw_text: Optional[str] = None
    normalized_text: Optional[str] = None
    confidence: Optional[float] = None
    latency_ms: float = 0.0
    raw_detections: Tuple[Dict[str, Any], ...] = field(default_factory=tuple)
    error_reason: Optional[str] = None
    vehicle_type: Optional[str] = None

    @property
    def is_readable(self) -> bool:
        """True únicamente si la matrícula normalizada es válida y tiene confianza en [0, 1]."""
        return (
            self.plate_located
            and bool(self.normalized_text)
            and self.confidence is not None
            and 0.0 <= float(self.confidence) <= 1.0
            and is_valid_normalized_plate(self.normalized_text, vehicle_type=self.vehicle_type)
        )


def _poly_bounds(det: Dict[str, Any]) -> Tuple[float, float, float, float]:
    """Retorna (x_min, y_min, x_max, y_max) del polígono de una detección OCR."""
    poly = det.get("bbox_poly") or []
    if not poly:
        return (0.0, 0.0, 0.0, 0.0)
    xs = [float(p[0]) for p in poly if len(p) >= 2]
    ys = [float(p[1]) for p in poly if len(p) >= 2]
    if not xs or not ys:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(xs), min(ys), max(xs), max(ys))


def _merge_two_line_boxes(
    boxes: Sequence[Dict[str, Any]],
    *,
    vehicle_type: Optional[str] = None,
) -> Optional[Tuple[float, float, str, str]]:
    """
    Agrupa cajas OCR dispuestas en 2 renglones verticales (típico en placas
    traseras de motocicleta) ordenando top-to-bottom y luego left-to-right.
    """
    if len(boxes) < 2 or len(boxes) > 4:
        return None

    enriched: List[Tuple[float, float, float, float, float, Dict[str, Any]]] = []
    for d in boxes:
        x1, y1, x2, y2 = _poly_bounds(d)
        cx = 0.5 * (x1 + x2)
        cy = 0.5 * (y1 + y2)
        h = max(1.0, y2 - y1)
        enriched.append((cy, cx, x1, x2, h, d))

    # Ordenar por centro vertical para detectar separación en 2 filas
    enriched.sort(key=lambda item: (item[0], item[1]))
    median_h = sorted(item[4] for item in enriched)[len(enriched) // 2]

    rows: List[List[Tuple[float, float, float, float, float, Dict[str, Any]]]] = [[enriched[0]]]
    for item in enriched[1:]:
        prev_row_y = sum(r[0] for r in rows[-1]) / len(rows[-1])
        if abs(item[0] - prev_row_y) <= max(10.0, 0.65 * median_h):
            rows[-1].append(item)
        else:
            rows.append([item])

    if len(rows) != 2:
        return None

    # Verificar coherencia horizontal aproximada entre fila superior e inferior
    row0_x1 = min(r[2] for r in rows[0])
    row0_x2 = max(r[3] for r in rows[0])
    row1_x1 = min(r[2] for r in rows[1])
    row1_x2 = max(r[3] for r in rows[1])
    max_w = max(row0_x2 - row0_x1, row1_x2 - row1_x1, 1.0)
    has_polys = (row0_x2 > row0_x1) and (row1_x2 > row1_x1)
    if has_polys:
        center_gap = abs(0.5 * (row0_x1 + row0_x2) - 0.5 * (row1_x1 + row1_x2))
        if center_gap > max(80.0, 1.5 * max_w):
            return None

    ordered_dets: List[Dict[str, Any]] = []
    for row in rows:
        row.sort(key=lambda item: item[1])
        ordered_dets.extend(item[5] for item in row)

    tokens = [str(d["text"]).strip().strip("-") for d in ordered_dets]
    joined_raw = "-".join(t for t in tokens if t)
    joined_norm = normalize_plate_text(joined_raw)
    if is_valid_normalized_plate(joined_norm, vehicle_type=vehicle_type):
        mean_conf = sum(float(d.get("confidence", 0.0) or 0.0) for d in ordered_dets) / len(ordered_dets)
        total_area = sum(float(d.get("bbox_area_px2", 0.0) or 0.0) for d in ordered_dets)
        return (round(mean_conf, 4), total_area, joined_raw, joined_norm)
    return None


def select_best_plate_candidate(
    detections: Sequence[Dict[str, Any]],
    *,
    min_confidence: float = 0.60,
    allow_two_line: bool = False,
    vehicle_type: Optional[str] = None,
) -> PlateRecognitionResult:
    """
    Selecciona de forma determinista el candidato de matrícula válido a partir
    de las cajas de texto detectadas por el motor OCR.

    Soporta:
    - Cajas de 1 línea (automóviles frontales/traseros).
    - Cajas divididas horizontalmente (ej. ``'RKB-'`` + ``'381-B'``).
    - Cajas de 2 renglones verticales cuando ``allow_two_line=True`` o
      ``vehicle_type='MOTOCICLETA'``.
    - Descarta leyendas estatales y rechaza lecturas por debajo de ``min_confidence``.
    """
    if not detections:
        return PlateRecognitionResult(
            plate_located=False,
            raw_text=None,
            normalized_text=None,
            confidence=None,
            raw_detections=(),
            error_reason="NO_OCR_TEXT_DETECTED",
            vehicle_type=vehicle_type,
        )

    valid_candidates: List[Tuple[float, float, str, str]] = []
    any_box_seen = False

    for det in detections:
        raw_txt = str(det.get("text", "") or "").strip()
        if not raw_txt:
            continue
        any_box_seen = True
        conf = float(det.get("confidence", 0.0) or 0.0)
        area = float(det.get("bbox_area_px2", 0.0) or 0.0)

        # 1. Evaluar caja completa
        norm_full = normalize_plate_text(raw_txt)
        if is_valid_normalized_plate(norm_full, vehicle_type=vehicle_type) and conf >= min_confidence:
            valid_candidates.append((conf, area, raw_txt, norm_full))
            continue

        # 2. Evaluar tokens individuales separados por espacio (ej. '6 RKB-381-B')
        parts = raw_txt.split()
        if len(parts) > 1:
            for part in parts:
                norm_part = normalize_plate_text(part)
                if is_valid_normalized_plate(norm_part, vehicle_type=vehicle_type) and conf >= min_confidence:
                    valid_candidates.append((conf, area, part, norm_part))

    # 3. Combinar cajas divididas horizontalmente o en 2 renglones (motocicletas/trasera)
    if not valid_candidates and len(detections) >= 2:
        high_conf_boxes = [
            d
            for d in detections
            if float(d.get("confidence", 0.0) or 0.0) >= min_confidence
            and str(d.get("text", "") or "").strip()
            and normalize_plate_text(str(d.get("text", ""))) not in _IGNORED_BANNER_TOKENS
        ]
        # 3a. Combinación en 2 líneas verticales si está habilitada o es motocicleta
        if (allow_two_line or _is_motorcycle_type(vehicle_type)) and 2 <= len(high_conf_boxes) <= 4:
            two_line_match = _merge_two_line_boxes(high_conf_boxes, vehicle_type=vehicle_type)
            if two_line_match is not None:
                valid_candidates.append(two_line_match)

        # 3b. Combinación horizontal izquierda-a-derecha
        if not valid_candidates and 2 <= len(high_conf_boxes) <= 3:
            def _box_x(d: Dict[str, Any]) -> float:
                poly = d.get("bbox_poly") or []
                return float(poly[0][0]) if poly and len(poly[0]) >= 2 else 0.0

            ordered = sorted(high_conf_boxes, key=_box_x)
            joined_raw = "-".join(str(d["text"]).strip().strip("-") for d in ordered)
            joined_norm = normalize_plate_text(joined_raw)
            if is_valid_normalized_plate(joined_norm, vehicle_type=vehicle_type):
                mean_conf = sum(float(d.get("confidence", 0.0)) for d in ordered) / len(ordered)
                total_area = sum(float(d.get("bbox_area_px2", 0.0) or 0.0) for d in ordered)
                valid_candidates.append((round(mean_conf, 4), total_area, joined_raw, joined_norm))

    if not valid_candidates:
        return PlateRecognitionResult(
            plate_located=any_box_seen,
            raw_text=None,
            normalized_text=None,
            confidence=None,
            raw_detections=tuple(detections),
            error_reason="NO_VALID_PLATE_CANDIDATE_ABOVE_THRESHOLD",
            vehicle_type=vehicle_type,
        )

    # Ordenar por mayor área y confianza para elegir la serie central de la placa
    valid_candidates.sort(key=lambda item: (item[0] * max(1.0, item[1]), item[0]), reverse=True)
    best_conf, _best_area, best_raw, best_norm = valid_candidates[0]
    clamped_conf = round(max(0.0, min(1.0, float(best_conf))), 4)

    return PlateRecognitionResult(
        plate_located=True,
        raw_text=best_raw,
        normalized_text=best_norm,
        confidence=clamped_conf,
        raw_detections=tuple(detections),
        error_reason=None,
        vehicle_type=vehicle_type,
    )


@runtime_checkable
class IPlateRecognizer(Protocol):
    """Contrato para el reconocedor de matrículas inyectable en el coordinador de visión."""

    def recognize(
        self,
        frame_bgr: np.ndarray,
        vehicle_bbox: Optional[BoundingBox] = None,
        *,
        perspective: str = "FRONTAL",
        vehicle_type: Optional[str] = None,
        allow_two_line: Optional[bool] = None,
        min_confidence: Optional[float] = None,
    ) -> PlateRecognitionResult:
        """Extrae, reconoce y normaliza la matrícula del vehículo en el fotograma BGR."""
        ...  # pragma: no cover


class CallablePlateRecognizer:
    """Adaptador ligero de `IPlateRecognizer` para pruebas unitarias y dobles de prueba."""

    def __init__(
        self,
        fn: Callable[..., PlateRecognitionResult],
    ) -> None:
        self._fn = fn
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            self._accepts_kwargs = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            self._accepted_kw = set(params.keys())
        except (TypeError, ValueError):
            self._accepts_kwargs = False
            self._accepted_kw = set()

    def recognize(
        self,
        frame_bgr: np.ndarray,
        vehicle_bbox: Optional[BoundingBox] = None,
        *,
        perspective: str = "FRONTAL",
        vehicle_type: Optional[str] = None,
        allow_two_line: Optional[bool] = None,
        min_confidence: Optional[float] = None,
    ) -> PlateRecognitionResult:
        extra = {
            "perspective": perspective,
            "vehicle_type": vehicle_type,
            "allow_two_line": allow_two_line,
            "min_confidence": min_confidence,
        }
        if self._accepts_kwargs:
            return self._fn(frame_bgr, vehicle_bbox, **extra)
        filtered = {k: v for k, v in extra.items() if k in self._accepted_kw}
        if filtered:
            return self._fn(frame_bgr, vehicle_bbox, **filtered)
        return self._fn(frame_bgr, vehicle_bbox)


class PaddleOcrPlateRecognizer:
    """
    Implementación productiva de ``IPlateRecognizer`` respaldada por un subproceso
    persistente de PaddleOCR (`PP-OCRv5_mobile_det` + `en_PP-OCRv5_mobile_rec`) en CPU.

    Mejoras VISION-06A:
    - Recortes adaptativos por perspectiva (`FRONTAL` / `TRASERA`) y tipo (`MOTOCICLETA`).
    - Priorización de `lower_crop` para evitar llamadas redundantes al worker.
    - Timeout IPC real mediante hilo lector + `queue.Queue` (fail-safe ante cuelgues).
    """

    def __init__(
        self,
        *,
        python_executable: Optional[Path] = None,
        worker_script: Optional[Path] = None,
        min_confidence: float = 0.60,
        worker_timeout_seconds: float = 15.0,
        jpeg_quality: int = 95,
    ) -> None:
        self._python_exe = Path(python_executable) if python_executable else _DEFAULT_PADDLE_PYTHON
        self._worker_script = Path(worker_script) if worker_script else _WORKER_SCRIPT
        self._min_confidence = float(min_confidence)
        self._timeout = max(0.5, float(worker_timeout_seconds))
        self._jpeg_quality = int(jpeg_quality)
        self._proc: Optional[subprocess.Popen[str]] = None
        self._stdout_queue: Optional[queue.Queue[Optional[str]]] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()

    @property
    def min_confidence(self) -> float:
        return self._min_confidence

    def _start_reader_thread_locked(self, proc: subprocess.Popen[str]) -> queue.Queue[Optional[str]]:
        q: queue.Queue[Optional[str]] = queue.Queue()

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    q.put(line)
            except Exception:
                pass
            finally:
                q.put(None)

        t = threading.Thread(target=_reader, name="VigiaOcrStdoutReader", daemon=True)
        t.start()
        self._stdout_queue = q
        self._reader_thread = t
        return q

    def _readline_with_timeout_locked(self, timeout_seconds: float) -> str:
        if self._stdout_queue is None:
            raise RuntimeError("Cola de salida del worker OCR no inicializada.")
        try:
            line = self._stdout_queue.get(timeout=max(0.1, float(timeout_seconds)))
        except queue.Empty as exc:
            self._stop_worker_locked()
            raise TimeoutError(
                f"Timeout ({timeout_seconds:.1f}s) esperando respuesta del worker OCR."
            ) from exc
        if line is None:
            self._stop_worker_locked()
            raise RuntimeError("El worker OCR cerró stdout inesperadamente.")
        return line.strip()

    def _ensure_worker_locked(self) -> bool:
        if self._proc is not None and self._proc.poll() is None and self._stdout_queue is not None:
            return True

        self._stop_worker_locked()
        if not self._python_exe.is_file():
            logger.error("No se encontró el ejecutable de PaddleOCR en '%s'.", self._python_exe)
            return False
        if not self._worker_script.is_file():
            logger.error("No se encontró el script ocr_worker.py en '%s'.", self._worker_script)
            return False

        try:
            self._proc = subprocess.Popen(
                [str(self._python_exe), "-u", str(self._worker_script)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                bufsize=1,
            )
            self._start_reader_thread_locked(self._proc)
            # La inicialización en frío de PaddleOCR puede tardar hasta 30s
            ready_line = self._readline_with_timeout_locked(max(30.0, self._timeout))
            if not ready_line:
                raise RuntimeError("El subproceso PaddleOCR terminó sin emitir estado READY.")
            ready_data = json.loads(ready_line)
            if ready_data.get("status") != "READY":
                raise RuntimeError(f"Error al inicializar worker OCR: {ready_data}")
            logger.info(
                "PaddleOcrPlateRecognizer worker listo (init_ms=%s, in_memory=%s).",
                ready_data.get("init_ms"),
                ready_data.get("in_memory_decode"),
            )
            return True
        except Exception as exc:
            logger.error("Fallo al iniciar subproceso PaddleOcrPlateRecognizer: %s", exc)
            self._stop_worker_locked()
            return False

    def _stop_worker_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._stdout_queue = None
        self._reader_thread = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            except Exception:
                pass

    def shutdown(self) -> None:
        """Termina de forma limpia el subproceso persistente de OCR."""
        with self._lock:
            self._stop_worker_locked()

    @staticmethod
    def _upscale_small_crop(crop_bgr: np.ndarray, *, target_min_width: int = 260, max_scale: float = 2.2) -> np.ndarray:
        """Aplica escalado bicúbico suave solo a recortes pequeños de motocicleta/trasera (sin binarizar)."""
        ch, cw = crop_bgr.shape[:2]
        if cw <= 0 or ch <= 0 or cw >= target_min_width:
            return crop_bgr
        scale = min(max_scale, float(target_min_width) / float(cw))
        if scale <= 1.05:
            return crop_bgr
        new_w = max(cw + 1, int(round(cw * scale)))
        new_h = max(ch + 1, int(round(ch * scale)))
        return cv2.resize(crop_bgr, (new_w, new_h), interpolation=cv2.INTER_CUBIC)

    @staticmethod
    def _extract_crops(
        frame_bgr: np.ndarray,
        vehicle_bbox: Optional[BoundingBox],
        *,
        perspective: str = "FRONTAL",
        vehicle_type: Optional[str] = None,
    ) -> List[np.ndarray]:
        """
        Genera recortes candidatos en BGR natural (sin binarización adaptativa,
        conforme a VISION-04D.2) adaptados a la perspectiva y tipo vehicular:
        - ``FRONTAL`` (automóvil/default): prioriza ``lower_crop`` (zona de placa
          delantera) y conserva el recorte expandido completo como respaldo.
        - ``TRASERA`` (automóvil/camioneta): prioriza la zona media-inferior de
          cajuela/defensa trasera y conserva el recorte expandido como respaldo.
        - ``MOTOCICLETA``: prioriza el guardafango trasero (42%-100% vertical,
          12%-88% horizontal) con escalado bicúbico suave si es pequeño (<260px),
          seguido del recorte completo como respaldo.
        """
        h, w = frame_bgr.shape[:2]
        if vehicle_bbox is None:
            return [frame_bgr]

        bw = vehicle_bbox.width
        bh = vehicle_bbox.height
        is_moto = _is_motorcycle_type(vehicle_type)
        persp = (perspective or "FRONTAL").strip().upper()

        pad_x = int(round(bw * (0.18 if is_moto else 0.15)))
        pad_top = int(round(bh * 0.05))
        pad_bot = int(round(bh * (0.20 if is_moto else 0.25)))

        x1 = max(0, vehicle_bbox.x_min - pad_x)
        y1 = max(0, vehicle_bbox.y_min - pad_top)
        x2 = min(w, vehicle_bbox.x_max + pad_x)
        y2 = min(h, vehicle_bbox.y_max + pad_bot)

        if (x2 - x1) < 20 or (y2 - y1) < 20:
            return [frame_bgr]

        vehicle_crop = frame_bgr[y1:y2, x1:x2]
        ch, cw = vehicle_crop.shape[:2]
        crops: List[np.ndarray] = []

        if is_moto:
            fy1 = int(ch * 0.42)
            fx1 = int(cw * 0.10)
            fx2 = max(fx1 + 1, int(cw * 0.90))
            fender_crop = vehicle_crop[fy1:ch, fx1:fx2]
            if fender_crop.shape[0] >= 24 and fender_crop.shape[1] >= 32:
                crops.append(PaddleOcrPlateRecognizer._upscale_small_crop(fender_crop))
            crops.append(PaddleOcrPlateRecognizer._upscale_small_crop(vehicle_crop))
            return crops

        if persp == "TRASERA":
            ry1 = int(ch * 0.30)
            rx1 = int(cw * 0.08)
            rx2 = max(rx1 + 1, int(cw * 0.92))
            rear_plate_crop = vehicle_crop[ry1:ch, rx1:rx2]
            if rear_plate_crop.shape[0] >= 24 and rear_plate_crop.shape[1] >= 40:
                crops.append(rear_plate_crop)
            crops.append(vehicle_crop)
            return crops

        # FRONTAL (default): priorizar zona inferior donde reside la placa delantera
        lower_y1 = int(ch * 0.35)
        lower_crop = vehicle_crop[lower_y1:ch, 0:cw]
        if lower_crop.shape[0] >= 24 and lower_crop.shape[1] >= 40:
            crops.append(lower_crop)
        crops.append(vehicle_crop)
        return crops

    def _query_worker_locked(self, crop_bgr: np.ndarray) -> List[Dict[str, Any]]:
        ok_enc, enc_buf = cv2.imencode(
            ".jpg",
            crop_bgr,
            [cv2.IMWRITE_JPEG_QUALITY, self._jpeg_quality],
        )
        if not ok_enc:
            raise RuntimeError("No se pudo codificar el recorte BGR a JPEG para OCR.")

        b64_str = base64.b64encode(enc_buf.tobytes()).decode("ascii")
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write(json.dumps({"image_b64": b64_str}) + "\n")
        self._proc.stdin.flush()

        resp_line = self._readline_with_timeout_locked(self._timeout)
        if not resp_line:
            self._stop_worker_locked()
            raise RuntimeError("El worker OCR cerró stdout inesperadamente.")

        resp = json.loads(resp_line)
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error") or "Error desconocido en worker OCR.")
        return list(resp.get("detections") or [])

    def recognize(
        self,
        frame_bgr: np.ndarray,
        vehicle_bbox: Optional[BoundingBox] = None,
        *,
        perspective: str = "FRONTAL",
        vehicle_type: Optional[str] = None,
        allow_two_line: Optional[bool] = None,
        min_confidence: Optional[float] = None,
    ) -> PlateRecognitionResult:
        """
        Ejecuta reconocimiento OCR sobre los recortes adaptativos del vehículo y
        retorna un ``PlateRecognitionResult`` validado y normalizado.
        """
        t0 = time.perf_counter()
        if frame_bgr is None or not isinstance(frame_bgr, np.ndarray) or frame_bgr.ndim != 3:
            return PlateRecognitionResult(
                plate_located=False,
                error_reason="INVALID_FRAME_BGR",
                vehicle_type=vehicle_type,
            )

        eff_min_conf = self._min_confidence if min_confidence is None else float(min_confidence)
        eff_two_line = (
            bool(allow_two_line)
            if allow_two_line is not None
            else (_is_motorcycle_type(vehicle_type) or (perspective or "").strip().upper() == "TRASERA")
        )

        with self._lock:
            if not self._ensure_worker_locked():
                return PlateRecognitionResult(
                    plate_located=False,
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                    error_reason="OCR_WORKER_UNAVAILABLE",
                    vehicle_type=vehicle_type,
                )

            crops = self._extract_crops(
                frame_bgr,
                vehicle_bbox,
                perspective=perspective,
                vehicle_type=vehicle_type,
            )
            all_detections: List[Dict[str, Any]] = []

            for crop in crops:
                try:
                    dets = self._query_worker_locked(crop)
                except TimeoutError as timeout_exc:
                    logger.warning("Timeout consultando worker OCR: %s", timeout_exc)
                    return PlateRecognitionResult(
                        plate_located=False,
                        latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                        error_reason=f"OCR_TIMEOUT: {timeout_exc}",
                        vehicle_type=vehicle_type,
                    )
                except Exception as exc:
                    logger.warning("Error consultando worker OCR: %s", exc)
                    return PlateRecognitionResult(
                        plate_located=False,
                        latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                        error_reason=f"OCR_EXECUTION_ERROR: {exc}",
                        vehicle_type=vehicle_type,
                    )

                all_detections.extend(dets)
                candidate = select_best_plate_candidate(
                    dets,
                    min_confidence=eff_min_conf,
                    allow_two_line=eff_two_line,
                    vehicle_type=vehicle_type,
                )
                if candidate.is_readable:
                    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    return PlateRecognitionResult(
                        plate_located=True,
                        raw_text=candidate.raw_text,
                        normalized_text=candidate.normalized_text,
                        confidence=candidate.confidence,
                        latency_ms=elapsed_ms,
                        raw_detections=candidate.raw_detections,
                        error_reason=None,
                        vehicle_type=vehicle_type,
                    )

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            fallback_cand = select_best_plate_candidate(
                all_detections,
                min_confidence=eff_min_conf,
                allow_two_line=eff_two_line,
                vehicle_type=vehicle_type,
            )
            return PlateRecognitionResult(
                plate_located=fallback_cand.plate_located,
                raw_text=fallback_cand.raw_text,
                normalized_text=fallback_cand.normalized_text,
                confidence=fallback_cand.confidence,
                latency_ms=elapsed_ms,
                raw_detections=tuple(all_detections),
                error_reason=fallback_cand.error_reason,
                vehicle_type=vehicle_type,
            )
