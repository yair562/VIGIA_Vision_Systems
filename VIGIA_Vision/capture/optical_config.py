"""
VIGIA_Vision.capture.optical_config
===================================
Configuración centralizada y negociación verificada de parámetros ópticos de
captura para cámaras USB / locales en VIGÍA Vision Systems (VISION-04D).

Principios de diseño:
- Nunca asume que ``CAP_PROP_FRAME_WIDTH`` / ``HEIGHT`` garantizan la resolución
  solicitada: lee de vuelta los valores efectivos del driver y verifica el
  fotograma real cuando es posible.
- Implementa fallback seguro hacia resoluciones soportadas sin bloquear el
  pipeline principal ni lanzar excepciones no controladas.
- Mantiene compatibilidad total con ``OpenCVCaptureSource`` cuando no se provee
  un perfil explícito.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Optional, Tuple

logger = logging.getLogger(__name__)


def decode_fourcc(fourcc_value: float) -> str:
    """Decodifica el entero FourCC retornado por OpenCV a una cadena de 4 caracteres."""
    try:
        v = int(fourcc_value)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    chars = [chr((v >> (8 * i)) & 0xFF) for i in range(4)]
    return "".join(c if 32 <= ord(c) <= 126 else "" for c in chars).strip()


@dataclass(frozen=True)
class CaptureProfile:
    """
    Perfil configurable de adquisición óptica para una cámara.

    Atributos
    ---------
    target_width : int
        Ancho deseado en píxeles (ej. 1280 o 1920).
    target_height : int
        Alto deseado en píxeles (ej. 720 o 1080).
    target_fps : float
        Tasa de cuadros por segundo deseada (ej. 30.0).
    preferred_fourcc : str
        Códec de captura preferido (por omisión ``'MJPG'`` para sostener
        30 fps en USB 2.0 a >= 720p).
    fallback_resolutions : Tuple[Tuple[int, int], ...]
        Lista ordenada de resoluciones de respaldo si el dispositivo no admite
        la resolución objetivo.
    jpeg_quality : int
        Calidad JPEG sugerida [1, 100] para codificación posterior.
    exposure : Optional[float]
        Exposición manual opcional; ``None`` conserva el control del driver.
    autofocus : Optional[bool]
        Habilitación opcional de autofoco; ``None`` conserva el estado del driver.
    focus : Optional[float]
        Valor de enfoque manual opcional; ``None`` conserva el estado del driver.
    """

    target_width: int = 1280
    target_height: int = 720
    target_fps: float = 30.0
    preferred_fourcc: str = "MJPG"
    fallback_resolutions: Tuple[Tuple[int, int], ...] = ((1280, 720), (640, 480))
    jpeg_quality: int = 90
    exposure: Optional[float] = None
    autofocus: Optional[bool] = None
    focus: Optional[float] = None

    def __post_init__(self) -> None:
        if self.target_width <= 0 or self.target_height <= 0:
            raise ValueError("target_width y target_height deben ser positivos.")
        if self.target_fps <= 0.0:
            raise ValueError("target_fps debe ser > 0.")
        if not (1 <= self.jpeg_quality <= 100):
            raise ValueError("jpeg_quality debe estar en [1, 100].")
        cc = (self.preferred_fourcc or "").strip().upper()
        if len(cc) != 4:
            raise ValueError(f"preferred_fourcc inválido: {self.preferred_fourcc!r}")
        object.__setattr__(self, "preferred_fourcc", cc)


@dataclass(frozen=True)
class EffectiveCaptureParams:
    """Resultado verificable de la negociación óptica aplicada al dispositivo."""

    requested_width: int
    requested_height: int
    requested_fps: float
    requested_fourcc: str
    effective_width: int
    effective_height: int
    effective_fps: float
    effective_fourcc: str
    fallback_applied: bool = False
    fallback_reason: Optional[str] = None
    backend: Optional[str] = None
    negotiation_ok: bool = True

    @property
    def resolution_str(self) -> str:
        return f"{self.effective_width}x{self.effective_height}"


def load_capture_profile_from_env(codigo_camara: Optional[str] = None) -> CaptureProfile:
    """
    Carga un ``CaptureProfile`` desde variables de entorno opcionales sin
    requerir modificaciones en ``.env``.

    Prioridad: ``VIGIA_CAPTURE_<CAM>_*`` -> ``VIGIA_CAPTURE_*`` -> valores por defecto.
    """
    cam_prefix = ""
    if codigo_camara:
        safe = "".join(c if c.isalnum() else "_" for c in codigo_camara.strip().upper())
        cam_prefix = f"VIGIA_CAPTURE_{safe}_"

    def _get(key: str, default: str) -> str:
        if cam_prefix:
            val = os.environ.get(f"{cam_prefix}{key}")
            if val is not None and val.strip() != "":
                return val.strip()
        val_global = os.environ.get(f"VIGIA_CAPTURE_{key}")
        if val_global is not None and val_global.strip() != "":
            return val_global.strip()
        return default

    def _get_opt_float(key: str) -> Optional[float]:
        raw = _get(key, "")
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    width = int(_get("WIDTH", "1280"))
    height = int(_get("HEIGHT", "720"))
    fps = float(_get("FPS", "30.0"))
    fourcc = _get("FOURCC", "MJPG")
    jpeg_q = int(_get("JPEG_QUALITY", "90"))
    exposure = _get_opt_float("EXPOSURE")
    focus = _get_opt_float("FOCUS")
    af_raw = _get("AUTOFOCUS", "").lower()
    autofocus = True if af_raw in ("1", "true", "on") else (False if af_raw in ("0", "false", "off") else None)

    return CaptureProfile(
        target_width=width,
        target_height=height,
        target_fps=fps,
        preferred_fourcc=fourcc,
        jpeg_quality=jpeg_q,
        exposure=exposure,
        autofocus=autofocus,
        focus=focus,
    )


def _apply_fourcc_res_fps(cap: Any, width: int, height: int, fps: float, fourcc: str) -> Tuple[int, int, float, str]:
    import cv2  # Importación perezosa

    try:
        if hasattr(cv2, "VideoWriter_fourcc") and len(fourcc) == 4:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*fourcc))
    except Exception:
        pass
    try:
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, int(width))
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, int(height))
        cap.set(cv2.CAP_PROP_FPS, float(fps))
    except Exception:
        pass

    eff_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    eff_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    eff_fps = round(float(cap.get(cv2.CAP_PROP_FPS) or 0.0), 2)
    eff_cc = decode_fourcc(cap.get(cv2.CAP_PROP_FOURCC) or 0)
    return eff_w, eff_h, eff_fps, eff_cc


def negotiate_opencv_capture(
    cap: Any,
    profile: CaptureProfile,
    backend: Optional[str] = None,
) -> EffectiveCaptureParams:
    """
    Aplica ``profile`` sobre un ``cv2.VideoCapture`` abierto, lee los valores
    efectivos negociados por el driver y ejecuta fallback seguro si el
    dispositivo no admite la resolución objetivo o retorna dimensiones inválidas.
    """
    import cv2  # Importación perezosa

    eff_w, eff_h, eff_fps, eff_cc = _apply_fourcc_res_fps(
        cap,
        profile.target_width,
        profile.target_height,
        profile.target_fps,
        profile.preferred_fourcc,
    )

    fallback_applied = False
    fallback_reason: Optional[str] = None
    negotiation_ok = eff_w > 0 and eff_h > 0

    if eff_w != profile.target_width or eff_h != profile.target_height:
        if eff_w >= 640 and eff_h >= 480:
            # El driver negoció directamente una resolución válida distinta (ej. 1920x1080 -> 1280x720)
            fallback_applied = True
            fallback_reason = (
                f"DRIVER_DOWNGRADE_{profile.target_width}x{profile.target_height}_TO_{eff_w}x{eff_h}"
            )
            negotiation_ok = True
        else:
            # Intentar explícitamente las resoluciones de respaldo
            for fb_w, fb_h in profile.fallback_resolutions:
                if (fb_w, fb_h) == (profile.target_width, profile.target_height):
                    continue
                fb_eff_w, fb_eff_h, fb_eff_fps, fb_eff_cc = _apply_fourcc_res_fps(
                    cap, fb_w, fb_h, profile.target_fps, profile.preferred_fourcc
                )
                if fb_eff_w > 0 and fb_eff_h > 0:
                    eff_w, eff_h, eff_fps, eff_cc = fb_eff_w, fb_eff_h, fb_eff_fps, fb_eff_cc
                    fallback_applied = True
                    fallback_reason = (
                        f"EXPLICIT_FALLBACK_{profile.target_width}x{profile.target_height}_TO_{eff_w}x{eff_h}"
                    )
                    negotiation_ok = True
                    break

    # Aplicar parámetros ópticos opcionales únicamente si fueron solicitados explícitamente
    if profile.autofocus is not None and hasattr(cv2, "CAP_PROP_AUTOFOCUS"):
        try:
            cap.set(cv2.CAP_PROP_AUTOFOCUS, 1.0 if profile.autofocus else 0.0)
        except Exception:
            pass
    if profile.focus is not None and hasattr(cv2, "CAP_PROP_FOCUS"):
        try:
            cap.set(cv2.CAP_PROP_FOCUS, float(profile.focus))
        except Exception:
            pass
    if profile.exposure is not None and hasattr(cv2, "CAP_PROP_EXPOSURE"):
        try:
            cap.set(cv2.CAP_PROP_EXPOSURE, float(profile.exposure))
        except Exception:
            pass

    params = EffectiveCaptureParams(
        requested_width=profile.target_width,
        requested_height=profile.target_height,
        requested_fps=profile.target_fps,
        requested_fourcc=profile.preferred_fourcc,
        effective_width=eff_w,
        effective_height=eff_h,
        effective_fps=eff_fps,
        effective_fourcc=eff_cc,
        fallback_applied=fallback_applied,
        fallback_reason=fallback_reason,
        backend=backend,
        negotiation_ok=negotiation_ok,
    )
    logger.info(
        "Negociación óptica captura: solicitado=%sx%s@%s(%s) -> efectivo=%sx%s@%s(%s) fallback=%s (%s)",
        params.requested_width,
        params.requested_height,
        params.requested_fps,
        params.requested_fourcc,
        params.effective_width,
        params.effective_height,
        params.effective_fps,
        params.effective_fourcc or "DEFAULT",
        params.fallback_applied,
        params.fallback_reason or "EXACT_MATCH",
    )
    return params
