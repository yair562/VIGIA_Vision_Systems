"""
VIGIA_Vision.detection.multipatch_color
=======================================
Motor de extracción cromática multi-región sobre carrocería vehicular en
espacio perceptual CIELAB con consistencia inter-región CIEDE2000, clustering
determinista K-Means/mediana y representación HEX exacta (`#RRGGBB`)
(VISION-06A — Bloque A5).

Garantías técnicas:
- Cero dependencias de GPU / VRAM (100% CPU vectorizado con NumPy + OpenCV).
- Cero mutación del fotograma de entrada ni de las cajas de detección.
- Cero bug circular de matiz (Hue) en rojos: el color representativo se calcula
  en espacio perceptual CIELAB (`L*`, `a*`, `b*`) mediante mediana de inliers y
  se convierte una única vez a sRGB (`#RRGGBB`).
- Exclusión explícita de matrícula, cristales, neumáticos, sombras extremas,
  deslumbramiento especular, fondo perimetral, calaveras traseras localizadas
  (sin eliminar pintura roja de carrocería) y zona superior del conductor en
  motocicletas (`y < 0.48`).
- Confianza heurística conservadora acotada en `[0.0, 0.95]`.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from VIGIA_Vision.detection.models import BoundingBox

# Prototipos perceptuales CIELAB (L* in [0,100], a*, b* in [-128,127]) para
# colores cromáticos vehiculares (múltiples anclas para tonos claros/oscuros).
_CHROMATIC_PROTOTYPES: Tuple[Tuple[str, Tuple[float, float, float]], ...] = (
    ("RED", (42.0, 58.0, 32.0)),
    ("RED", (30.0, 44.0, 20.0)),
    ("RED", (52.0, 64.0, 40.0)),
    ("ORANGE", (64.0, 38.0, 66.0)),
    ("ORANGE", (58.0, 42.0, 58.0)),
    ("ORANGE", (52.0, 36.0, 50.0)),
    ("YELLOW", (82.0, 4.0, 74.0)),
    ("YELLOW", (74.0, 8.0, 66.0)),
    ("YELLOW", (66.0, 2.0, 50.0)),
    ("BROWN", (36.0, 16.0, 24.0)),
    ("BROWN", (26.0, 12.0, 16.0)),
    ("BROWN", (46.0, 14.0, 26.0)),
    ("GREEN", (44.0, -36.0, 22.0)),
    ("GREEN", (30.0, -26.0, 14.0)),
    ("GREEN", (56.0, -40.0, 32.0)),
    ("GREEN", (42.0, -28.0, -4.0)),
    ("BLUE", (36.0, 10.0, -48.0)),
    ("BLUE", (32.0, 58.0, -90.0)),
    ("BLUE", (22.0, 12.0, -36.0)),
    ("BLUE", (54.0, -6.0, -38.0)),
    ("BLUE", (44.0, -16.0, -34.0)),
    ("OTHER", (62.0, 50.0, -14.0)),  # Rosa / magenta claro
    ("OTHER", (44.0, 48.0, -24.0)),  # Magenta / púrpura
    ("OTHER", (30.0, 34.0, -30.0)),  # Violeta oscuro
)


def compute_delta_e_ciede2000(
    lab1: Tuple[float, float, float],
    lab2: Tuple[float, float, float],
    *,
    k_l: float = 1.0,
    k_c: float = 1.0,
    k_h: float = 1.0,
) -> float:
    """
    Calcula la distancia perceptual exacta CIEDE2000 (Sharma, Wu & Dalal, 2005)
    entre dos colores en espacio CIE `L*a*b*` (`L* in [0, 100]`).
    """
    l1, a1, b1 = float(lab1[0]), float(lab1[1]), float(lab1[2])
    l2, a2, b2 = float(lab2[0]), float(lab2[1]), float(lab2[2])

    c1 = math.hypot(a1, b1)
    c2 = math.hypot(a2, b2)
    c_bar = 0.5 * (c1 + c2)
    c_bar7 = c_bar ** 7
    g = 0.5 * (1.0 - math.sqrt(c_bar7 / (c_bar7 + 25.0 ** 7)))

    a1_p = (1.0 + g) * a1
    a2_p = (1.0 + g) * a2
    c1_p = math.hypot(a1_p, b1)
    c2_p = math.hypot(a2_p, b2)

    def _hp(b_val: float, a_p: float) -> float:
        if b_val == 0.0 and a_p == 0.0:
            return 0.0
        deg = math.degrees(math.atan2(b_val, a_p))
        return deg + 360.0 if deg < 0.0 else deg

    h1_p = _hp(b1, a1_p)
    h2_p = _hp(b2, a2_p)

    delta_l_p = l2 - l1
    delta_c_p = c2_p - c1_p

    if c1_p * c2_p == 0.0:
        delta_h_p = 0.0
    else:
        diff_h = h2_p - h1_p
        if abs(diff_h) <= 180.0:
            delta_h_p = diff_h
        elif diff_h > 180.0:
            delta_h_p = diff_h - 360.0
        else:
            delta_h_p = diff_h + 360.0

    delta_big_h_p = 2.0 * math.sqrt(c1_p * c2_p) * math.sin(math.radians(delta_h_p * 0.5))

    l_bar_p = 0.5 * (l1 + l2)
    c_bar_p = 0.5 * (c1_p + c2_p)

    if c1_p * c2_p == 0.0:
        h_bar_p = h1_p + h2_p
    else:
        if abs(h1_p - h2_p) <= 180.0:
            h_bar_p = 0.5 * (h1_p + h2_p)
        elif (h1_p + h2_p) < 360.0:
            h_bar_p = 0.5 * (h1_p + h2_p + 360.0)
        else:
            h_bar_p = 0.5 * (h1_p + h2_p - 360.0)

    t = (
        1.0
        - 0.17 * math.cos(math.radians(h_bar_p - 30.0))
        + 0.24 * math.cos(math.radians(2.0 * h_bar_p))
        + 0.32 * math.cos(math.radians(3.0 * h_bar_p + 6.0))
        - 0.20 * math.cos(math.radians(4.0 * h_bar_p - 63.0))
    )

    delta_theta = 30.0 * math.exp(-(((h_bar_p - 275.0) / 25.0) ** 2))
    c_bar_p7 = c_bar_p ** 7
    r_c = 2.0 * math.sqrt(c_bar_p7 / (c_bar_p7 + 25.0 ** 7))
    l_minus_50_sq = (l_bar_p - 50.0) ** 2
    s_l = 1.0 + (0.015 * l_minus_50_sq) / math.sqrt(20.0 + l_minus_50_sq)
    s_c = 1.0 + 0.045 * c_bar_p
    s_h = 1.0 + 0.015 * c_bar_p * t
    r_t = -math.sin(math.radians(2.0 * delta_theta)) * r_c

    term_l = delta_l_p / (k_l * s_l)
    term_c = delta_c_p / (k_c * s_c)
    term_h = delta_big_h_p / (k_h * s_h)
    return math.sqrt(
        max(0.0, term_l * term_l + term_c * term_c + term_h * term_h + r_t * term_c * term_h)
    )


def lab_to_rgb_hex(lab: Tuple[float, float, float]) -> Tuple[Tuple[int, int, int], str]:
    """
    Convierte una única terna perceptual CIE `(L*, a*, b*)` a sRGB `(R, G, B)`
    en `[0, 255]` y su representación hexadecimal canónica `#RRGGBB`.
    """
    l_s = float(np.clip(lab[0], 0.0, 100.0))
    a_s = float(np.clip(lab[1], -127.0, 127.0))
    b_s = float(np.clip(lab[2], -127.0, 127.0))
    lab_px = np.array([[[l_s, a_s, b_s]]], dtype=np.float32)
    rgb_f = cv2.cvtColor(lab_px, cv2.COLOR_LAB2RGB)[0, 0]
    r = int(np.clip(round(float(rgb_f[0]) * 255.0), 0, 255))
    g = int(np.clip(round(float(rgb_f[1]) * 255.0), 0, 255))
    b = int(np.clip(round(float(rgb_f[2]) * 255.0), 0, 255))
    return (r, g, b), f"#{r:02X}{g:02X}{b:02X}"


def rgb_to_hsv_tuple(rgb: Tuple[int, int, int]) -> Tuple[float, float, float]:
    px = np.uint8([[[rgb[0], rgb[1], rgb[2]]]])
    hsv = cv2.cvtColor(px, cv2.COLOR_RGB2HSV)[0, 0]
    return (round(float(hsv[0]), 1), round(float(hsv[1]), 1), round(float(hsv[2]), 1))


@dataclass(frozen=True)
class PatchSpec:
    """Definición normalizada `[y1, y2, x1, x2]` de un parche de carrocería."""

    name: str
    y1: float
    y2: float
    x1: float
    x2: float
    weight: float = 1.0


def _get_body_patches(perspective: str, vehicle_class: Optional[str]) -> Tuple[PatchSpec, ...]:
    persp = (perspective or "FRONTAL").strip().upper()
    cls_norm = (vehicle_class or "").strip().upper()
    is_moto = cls_norm in ("MOTOCICLETA", "MOTORCYCLE", "MOTO")
    is_heavy = cls_norm in ("AUTOBUS", "BUS", "CAMION", "TRUCK")

    if is_moto:
        # Excluye estrictamente la zona superior del conductor/casco (y < 0.48)
        return (
            PatchSpec("tank_fairing_center", 0.48, 0.68, 0.26, 0.74, weight=1.35),
            PatchSpec("left_fairing", 0.54, 0.78, 0.14, 0.44, weight=1.0),
            PatchSpec("right_fairing", 0.54, 0.78, 0.56, 0.86, weight=1.0),
            PatchSpec("rear_fender_body", 0.66, 0.84, 0.26, 0.74, weight=0.9),
        )

    if is_heavy:
        return (
            PatchSpec("upper_panel", 0.20, 0.48, 0.18, 0.82, weight=1.2),
            PatchSpec("mid_panel", 0.46, 0.72, 0.16, 0.84, weight=1.3),
            PatchSpec("left_panel", 0.34, 0.76, 0.10, 0.30, weight=0.95),
            PatchSpec("right_panel", 0.34, 0.76, 0.70, 0.90, weight=0.95),
        )

    if persp == "TRASERA":
        # Prioriza puerta trasera/cajuela central (fuera de calaveras laterales y cristal superior)
        return (
            PatchSpec("trunk_center", 0.38, 0.62, 0.24, 0.76, weight=1.4),
            PatchSpec("lower_left_quarter", 0.56, 0.78, 0.14, 0.34, weight=1.0),
            PatchSpec("lower_right_quarter", 0.56, 0.78, 0.66, 0.86, weight=1.0),
            PatchSpec("rear_bumper_band", 0.64, 0.80, 0.22, 0.78, weight=1.05),
        )

    # FRONTAL (automóvil / camioneta)
    return (
        PatchSpec("hood_center", 0.36, 0.60, 0.22, 0.78, weight=1.4),
        PatchSpec("left_fender", 0.44, 0.74, 0.10, 0.28, weight=1.0),
        PatchSpec("right_fender", 0.44, 0.74, 0.72, 0.90, weight=1.0),
        PatchSpec("upper_bumper_band", 0.58, 0.76, 0.22, 0.78, weight=1.05),
    )


def _deterministic_kmeans_2(samples_lab: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """
    Clustering K-Means determinista (k=2) y thread-safe sobre muestras CIE `L*a*b*`
    sin modificar el estado RNG global de OpenCV.
    """
    n = samples_lab.shape[0]
    if n < 20:
        return np.zeros(n, dtype=np.int32), np.array([np.median(samples_lab, axis=0)], dtype=np.float32)

    # Proyección determinista sobre eje de luminancia + croma para etiquetado inicial
    score = samples_lab[:, 0] + 0.85 * samples_lab[:, 1] + 0.85 * samples_lab[:, 2]
    med = float(np.median(score))
    init_labels = (score >= med).astype(np.int32).reshape(-1, 1)
    # Garantizar ambas clases no vacías antes de cv2.kmeans
    if int(init_labels.sum()) == 0 or int(init_labels.sum()) == n:
        init_labels = np.zeros((n, 1), dtype=np.int32)
        init_labels[n // 2 :, 0] = 1

    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 12, 0.5)
    _compactness, labels, centers = cv2.kmeans(
        samples_lab.astype(np.float32),
        2,
        init_labels,
        criteria,
        1,
        cv2.KMEANS_USE_INITIAL_LABELS,
    )
    return labels.reshape(-1), centers


def _name_color_from_lab(
    rep_lab: Tuple[float, float, float],
    *,
    std_l_star: float,
    mean_v_255: float,
) -> Tuple[str, Optional[str], float, Dict[str, float]]:
    """
    Mapea la terna representativa `(L*, a*, b*)` al nombre aproximado del
    catálogo VIGÍA (`WHITE`, `BLACK`, `GRAY`, `SILVER`, `RED`, `BLUE`, `GREEN`,
    `YELLOW`, `BROWN`, `ORANGE`, `OTHER`) y calcula afinidades y margen.
    """
    l_s, a_s, b_s = rep_lab
    chroma = math.hypot(a_s, b_s)

    # Distancias perceptuales hacia prototipos acromáticos y cromáticos
    category_min_de: Dict[str, float] = {
        "WHITE": 999.0,
        "SILVER": 999.0,
        "GRAY": 999.0,
        "BLACK": 999.0,
        "RED": 999.0,
        "ORANGE": 999.0,
        "YELLOW": 999.0,
        "BROWN": 999.0,
        "GREEN": 999.0,
        "BLUE": 999.0,
        "OTHER": 999.0,
    }

    # Prototipos acromáticos (desambiguación SILVER vs GRAY por luminancia + brillo metálico)
    silver_l_anchor = 72.0 if std_l_star < 4.5 else 67.0
    gray_l_anchor = 46.0 if std_l_star < 4.5 else 42.0
    achrom_anchors = (
        ("WHITE", (92.0, 0.0, 0.0)),
        ("WHITE", (85.0, 0.0, 0.0)),
        ("SILVER", (silver_l_anchor, 0.0, 0.0)),
        ("SILVER", (78.0, 0.0, 0.0)),
        ("GRAY", (gray_l_anchor, 0.0, 0.0)),
        ("GRAY", (34.0, 0.0, 0.0)),
        ("GRAY", (55.0, 0.0, 0.0)),
        ("BLACK", (12.0, 0.0, 0.0)),
        ("BLACK", (20.0, 0.0, 0.0)),
    )
    for cname, proto in achrom_anchors:
        de = compute_delta_e_ciede2000(rep_lab, proto)
        if de < category_min_de[cname]:
            category_min_de[cname] = de

    for cname, proto in _CHROMATIC_PROTOTYPES:
        de = compute_delta_e_ciede2000(rep_lab, proto)
        if de < category_min_de[cname]:
            category_min_de[cname] = de

    # Reglas de frontera perceptual robustas (evitan confundir grises claros con azul/amarillo
    # y separan limpiamente BLACK / GRAY / SILVER / WHITE en condiciones reales)
    is_achromatic = (
        chroma < 10.5
        or (l_s < 20.0 and chroma < 14.0)
        or (l_s > 84.0 and chroma < 13.0)
    )

    if is_achromatic:
        if l_s < 26.5 and mean_v_255 < 68.0:
            primary = "BLACK"
        elif l_s >= 82.5:
            primary = "WHITE"
        elif l_s >= 64.0 or (l_s >= 58.0 and std_l_star >= 5.0):
            primary = "SILVER"
        else:
            primary = "GRAY"
        # Reforzar ligeramente el ganador acromático en el vector de distancias
        category_min_de[primary] = min(category_min_de[primary], 6.5)
    else:
        # Sectorización por ángulo de matiz CIELAB + luminancia para evitar ambigüedad
        # Nota: en CIE L*a*b*, el azul puro saturado (RGB 0,0,255) tiene a*>0, b*<<0 -> hue ~304°
        hue_deg = math.degrees(math.atan2(b_s, a_s)) % 360.0
        if 195.0 <= hue_deg <= 316.0 and b_s < -14.0:
            primary = "BLUE"
        elif (316.0 < hue_deg <= 354.0 and b_s < -5.0) or (l_s >= 64.0 and a_s >= 18.0 and b_s <= 4.0):
            primary = "OTHER"
        elif (hue_deg <= 44.0 or hue_deg > 354.0 or (hue_deg >= 332.0 and b_s >= -5.0)) and a_s >= 14.0:
            if l_s < 32.0 and b_s > 10.0 and a_s < 26.0:
                primary = "BROWN"
            else:
                primary = "RED"
        elif 44.0 < hue_deg <= 68.0:
            if l_s < 48.0 and chroma < 38.0:
                primary = "BROWN"
            elif hue_deg <= 64.0 and a_s >= 20.0:
                primary = "ORANGE"
            elif l_s >= 60.0 and b_s >= 38.0:
                primary = "YELLOW"
            else:
                primary = "BROWN" if l_s < 52.0 else "ORANGE"
        elif 68.0 < hue_deg <= 108.0:
            if l_s < 46.0 and chroma < 34.0:
                primary = "BROWN"
            else:
                primary = "YELLOW"
        elif 108.0 < hue_deg <= 195.0:
            primary = "GREEN"
        elif 195.0 < hue_deg <= 316.0:
            primary = "BLUE"
        else:
            primary = "OTHER"

        category_min_de[primary] = min(category_min_de[primary], 4.0)

    # Convertir distancias CIEDE2000 a afinidades normalizadas (temperatura sigma=7.5)
    sigma = 7.5
    raw_weights = {
        k: math.exp(-min(v, 80.0) / sigma) for k, v in category_min_de.items()
    }
    # Suprimir pesos de clases incompatibles (acromáticas cuando el color es vívidamente cromático)
    if not is_achromatic and chroma >= 22.0:
        for ac in ("WHITE", "SILVER", "GRAY", "BLACK"):
            raw_weights[ac] *= 0.20
    elif is_achromatic:
        for ch in ("RED", "ORANGE", "YELLOW", "BROWN", "GREEN", "BLUE", "OTHER"):
            raw_weights[ch] *= 0.25

    total_w = sum(raw_weights.values()) or 1.0
    norm_scores = {k: round(v / total_w, 4) for k, v in raw_weights.items()}
    ranked = sorted(norm_scores.items(), key=lambda kv: kv[1], reverse=True)
    top1_name, top1_score = ranked[0]
    top2_name, top2_score = ranked[1]
    if top1_name != primary:
        # Garantizar consistencia entre la regla perceptual primaria y el ranking de afinidades
        top1_name = primary
        top1_score = norm_scores[primary]
        others = [kv for kv in ranked if kv[0] != primary]
        top2_name, top2_score = others[0]

    margin = max(0.0, top1_score - top2_score)
    return primary, (top2_name if top2_score > 0.05 else None), margin, norm_scores


def extract_multipatch_vehicle_color(
    frame_bgr: np.ndarray,
    bbox: BoundingBox,
    *,
    config: Any,
    normalizer: Any,
    vehicle_class: Optional[str] = None,
    detection_confidence: Optional[float] = None,
    perspective: str = "FRONTAL",
    plate_bbox: Optional[BoundingBox] = None,
    t0: Optional[float] = None,
) -> Any:
    """
    Ejecuta extracción cromática multi-región sobre carrocería vehicular en
    CIELAB con exclusiones geométricas/fotométricas, consistencia inter-región
    CIEDE2000, K-Means determinista + mediana de inliers y salida HEX exacta.

    Retorna una instancia compatible con ``VehicleColorResult``.
    """
    from VIGIA_Vision.detection.color_classifier import (
        ColorClassificationStatus,
        ColorRegionQuality,
        VehicleColor,
        VehicleColorResult,
    )

    t_start = time.perf_counter() if t0 is None else t0
    fh, fw = frame_bgr.shape[:2]
    x1 = max(0, min(bbox.x_min, fw - 1))
    y1 = max(0, min(bbox.y_min, fh - 1))
    x2 = max(0, min(bbox.x_max, fw))
    y2 = max(0, min(bbox.y_max, fh))
    cw = x2 - x1
    ch = y2 - y1
    bbox_area = max(0, cw * ch)

    crop_view = frame_bgr[y1:y2, x1:x2]
    max_dim = max(cw, ch)
    if max_dim > config.max_working_dim:
        scale = config.max_working_dim / float(max_dim)
        work_w = max(config.min_bbox_width, int(round(cw * scale)))
        work_h = max(config.min_bbox_height, int(round(ch * scale)))
        work_bgr = cv2.resize(crop_view, (work_w, work_h), interpolation=cv2.INTER_AREA)
    else:
        work_bgr = crop_view

    wh, ww = work_bgr.shape[:2]
    gray_work = cv2.cvtColor(work_bgr, cv2.COLOR_BGR2GRAY)
    sharpness = float(cv2.Laplacian(gray_work, cv2.CV_32F).var())

    _norm_bgr, hsv, lab_u8, norm_notes = normalizer.normalize_crop_bgr(
        work_bgr,
        apply_illuminant=config.apply_illuminant_normalization,
    )
    limitations: List[str] = list(norm_notes)
    if max(cw, ch) < 56:
        limitations.append("LOW_RESOLUTION_CROP")
    if sharpness < 35.0:
        limitations.append("MOTION_OR_DEFOCUS_BLUR")

    v_ch = hsv[:, :, 2].astype(np.float32)
    s_ch = hsv[:, :, 1].astype(np.float32)
    l_star = lab_u8[:, :, 0].astype(np.float32) * (100.0 / 255.0)
    a_star = lab_u8[:, :, 1].astype(np.float32) - 128.0
    b_star = lab_u8[:, :, 2].astype(np.float32) - 128.0
    chroma_ab = np.hypot(a_star, b_star)

    yy, xx = np.ogrid[:wh, :ww]
    yn = yy / max(1, wh - 1)
    xn = xx / max(1, ww - 1)

    persp = (perspective or "FRONTAL").strip().upper()
    cls_norm = (vehicle_class or "").strip().upper()
    is_moto = cls_norm in ("MOTOCICLETA", "MOTORCYCLE", "MOTO")

    # 1. Máscara de exclusión de elementos distorsionantes
    exclusion_mask = np.zeros((wh, ww), dtype=bool)

    # 1a. Borde perimetral y neumáticos inferiores
    exclusion_mask |= (xn < 0.06) | (xn > 0.94) | (yn > (0.85 if is_moto else 0.82))

    # 1b. Zona de conductor en motocicleta o parabrisas superior en automóvil
    if is_moto:
        exclusion_mask |= yn < 0.48
    else:
        exclusion_mask |= yn < 0.30
        window_zone = (yn >= 0.30) & (yn <= 0.44) & (xn >= 0.20) & (xn <= 0.80)
        # Excluir cristales oscuros o reflejos azulados de cielo en la franja del parabrisas
        exclusion_mask |= window_zone & (
            ((v_ch < 65.0) & (s_ch < 48.0))
            | ((v_ch >= 228.0) & (s_ch < 18.0))
        )

    # 1c. Exclusión de matrícula (explícita por bbox o heurística en zona baja central)
    if plate_bbox is not None and cw > 0 and ch > 0:
        px1 = int(math.floor(((plate_bbox.x_min - x1) / float(cw)) * ww)) - 2
        py1 = int(math.floor(((plate_bbox.y_min - y1) / float(ch)) * wh)) - 2
        px2 = int(math.ceil(((plate_bbox.x_max - x1) / float(cw)) * ww)) + 2
        py2 = int(math.ceil(((plate_bbox.y_max - y1) / float(ch)) * wh)) + 2
        px1, px2 = max(0, px1), min(ww, px2)
        py1, py2 = max(0, py1), min(wh, py2)
        if px2 > px1 and py2 > py1:
            exclusion_mask[py1:py2, px1:px2] = True
            limitations.append("PLATE_BBOX_EXCLUDED")
    else:
        # Heurística conservadora: solo texto/placa blanca de alto contraste en franja central-baja
        plate_zone = (yn >= 0.60) & (yn <= 0.84) & (xn >= 0.34) & (xn <= 0.66)
        grad_x = np.abs(cv2.Sobel(gray_work, cv2.CV_32F, 1, 0, ksize=3))
        plate_text_like = plate_zone & (l_star > 74.0) & (chroma_ab < 12.0) & (grad_x > 42.0)
        if int(plate_text_like.sum()) >= 12:
            kernel = np.ones((5, 7), np.uint8)
            dilated = cv2.dilate(plate_text_like.astype(np.uint8), kernel, iterations=1) > 0
            exclusion_mask |= (dilated & plate_zone)

    # 1d. Calaveras traseras / faros delanteros localizados únicamente en extremos laterales
    if not is_moto:
        if persp == "TRASERA":
            tail_zone = (yn >= 0.38) & (yn <= 0.66) & ((xn <= 0.24) | (xn >= 0.76))
            # Calaveras rojas o direccionales ámbar en extremos laterales
            taillight_hotspots = tail_zone & (
                ((a_star > 32.0) & (l_star > 24.0))
                | ((b_star > 30.0) & (l_star > 46.0))
            )
            exclusion_mask |= taillight_hotspots
        else:
            head_zone = (yn >= 0.44) & (yn <= 0.68) & ((xn <= 0.22) | (xn >= 0.78))
            headlight_hotspots = head_zone & (v_ch >= 238.0) & (s_ch <= 24.0)
            exclusion_mask |= headlight_hotspots

    # 1e. Exclusión adaptativa de fondo perimetral cuando difiere del núcleo
    bg_excluded_ratio = 0.0
    border_px = max(2, min(4, min(wh, ww) // 16))
    border_mask = np.zeros((wh, ww), dtype=bool)
    border_mask[:border_px, :] = True
    border_mask[:, :border_px] = True
    border_mask[:, -border_px:] = True
    core_mask = (yn >= 0.44) & (yn <= 0.72) & (xn >= 0.28) & (xn <= 0.72)
    if border_mask.any() and core_mask.any():
        bg_lab = (
            float(np.median(l_star[border_mask])),
            float(np.median(a_star[border_mask])),
            float(np.median(b_star[border_mask])),
        )
        core_lab = (
            float(np.median(l_star[core_mask])),
            float(np.median(a_star[core_mask])),
            float(np.median(b_star[core_mask])),
        )
        if compute_delta_e_ciede2000(bg_lab, core_lab) >= 16.0:
            dist_bg = np.sqrt(
                (l_star - bg_lab[0]) ** 2
                + (a_star - bg_lab[1]) ** 2
                + (b_star - bg_lab[2]) ** 2
            )
            outer_ring = ~((yn >= 0.34) & (yn <= 0.74) & (xn >= 0.22) & (xn <= 0.78))
            bg_like = outer_ring & (dist_bg < 10.5)
            bg_excluded_ratio = float(bg_like.mean())
            exclusion_mask |= bg_like

    # 2. Evaluación fotométrica global de sombras extremas y deslumbramiento especular
    patches = _get_body_patches(persp, vehicle_class)
    union_patch_mask = np.zeros((wh, ww), dtype=bool)
    patch_masks: List[Tuple[PatchSpec, np.ndarray]] = []
    for spec in patches:
        pm = (yn >= spec.y1) & (yn <= spec.y2) & (xn >= spec.x1) & (xn <= spec.x2) & (~exclusion_mask)
        patch_masks.append((spec, pm))
        union_patch_mask |= pm

    anat_pixels = int(union_patch_mask.sum())
    if anat_pixels < max(30, config.min_usable_pixels // 2):
        # Respaldo sobre el interior no excluido si el recorte era muy angosto
        union_patch_mask = (~exclusion_mask) & (yn >= 0.32) & (yn <= 0.80) & (xn >= 0.12) & (xn <= 0.88)
        patch_masks = [(PatchSpec("fallback_body", 0.32, 0.80, 0.12, 0.88, 1.0), union_patch_mask)]
        anat_pixels = int(union_patch_mask.sum())

    if anat_pixels < min(40, config.min_usable_pixels):
        q = ColorRegionQuality(
            bbox_area_px=bbox_area,
            usable_body_pixels=0,
            usable_pixel_ratio=0.0,
            mean_luminance_l=0.0,
            std_luminance_l=0.0,
            mean_saturation_s=0.0,
            mean_chroma_ab=0.0,
            shadow_ratio=0.0,
            glare_ratio=0.0,
            background_excluded_ratio=round(bg_excluded_ratio, 4),
            sharpness_laplacian=round(sharpness, 2),
            is_sufficient=False,
            limitations=tuple(dict.fromkeys(limitations + ["INSUFFICIENT_ANATOMICAL_AREA"])),
        )
        return VehicleColorResult(
            predominant_color=VehicleColor.UNKNOWN,
            confidence=0.0,
            status=ColorClassificationStatus.INSUFFICIENT_REGION,
            quality=q,
            category_scores={VehicleColor.UNKNOWN.value: 1.0},
            vehicle_class=vehicle_class,
            detection_confidence=detection_confidence,
            processing_time_ms=(time.perf_counter() - t_start) * 1000.0,
            extraction_method="multipatch_cielab_v1",
            regions_sampled=0,
            regions_consistent=0,
        )

    # Detección de subexposición crítica (escena casi negra sin señal) vs pintura NEGRA real
    body_v_vals = v_ch[union_patch_mask]
    body_v_mean = float(body_v_vals.mean())
    body_v_p90 = float(np.percentile(body_v_vals, 90))
    body_l_mean = float(l_star[union_patch_mask].mean())

    # Sombra severa: solo negros recortados (< 14) para no destruir carrocerías NEGRAS reales (V ~ 20..48)
    severe_shadow_mask = v_ch < 14.0
    # Deslumbramiento especular recortado: V >= 252 y S <= 10 (preserva blanco normal V ~ 225..248)
    clipped_glare_mask = (v_ch >= 252.0) & (s_ch <= 10.0)

    shadow_ratio = float((union_patch_mask & severe_shadow_mask).sum()) / float(anat_pixels)
    glare_ratio = float((union_patch_mask & clipped_glare_mask).sum()) / float(anat_pixels)

    if body_v_mean < min(20.0, config.min_luminance_v * 0.80) and body_v_p90 < config.min_luminance_v:
        limitations.append("LOW_AMBIENT_ILLUMINATION")
        q = ColorRegionQuality(
            bbox_area_px=bbox_area,
            usable_body_pixels=0,
            usable_pixel_ratio=0.0,
            mean_luminance_l=round(body_l_mean * 2.55, 2),
            std_luminance_l=round(float(l_star[union_patch_mask].std()) * 2.55, 2),
            mean_saturation_s=round(float(s_ch[union_patch_mask].mean()), 2),
            mean_chroma_ab=round(float(chroma_ab[union_patch_mask].mean()), 2),
            shadow_ratio=round(shadow_ratio, 4),
            glare_ratio=round(glare_ratio, 4),
            background_excluded_ratio=round(bg_excluded_ratio, 4),
            sharpness_laplacian=round(sharpness, 2),
            is_sufficient=False,
            limitations=tuple(dict.fromkeys(limitations)),
        )
        return VehicleColorResult(
            predominant_color=VehicleColor.UNKNOWN,
            confidence=0.0,
            status=ColorClassificationStatus.LOW_ILLUMINATION,
            quality=q,
            category_scores={VehicleColor.UNKNOWN.value: 1.0},
            vehicle_class=vehicle_class,
            detection_confidence=detection_confidence,
            processing_time_ms=(time.perf_counter() - t_start) * 1000.0,
            extraction_method="multipatch_cielab_v1",
            regions_sampled=0,
            regions_consistent=0,
        )

    if glare_ratio > config.max_glare_ratio:
        limitations.append("EXCESSIVE_SPECULAR_GLARE")
        q = ColorRegionQuality(
            bbox_area_px=bbox_area,
            usable_body_pixels=int((union_patch_mask & (~clipped_glare_mask)).sum()),
            usable_pixel_ratio=round(
                float((union_patch_mask & (~clipped_glare_mask)).sum()) / float(max(1, wh * ww)),
                4,
            ),
            mean_luminance_l=round(body_l_mean * 2.55, 2),
            std_luminance_l=round(float(l_star[union_patch_mask].std()) * 2.55, 2),
            mean_saturation_s=round(float(s_ch[union_patch_mask].mean()), 2),
            mean_chroma_ab=round(float(chroma_ab[union_patch_mask].mean()), 2),
            shadow_ratio=round(shadow_ratio, 4),
            glare_ratio=round(glare_ratio, 4),
            background_excluded_ratio=round(bg_excluded_ratio, 4),
            sharpness_laplacian=round(sharpness, 2),
            is_sufficient=False,
            limitations=tuple(dict.fromkeys(limitations)),
        )
        return VehicleColorResult(
            predominant_color=VehicleColor.UNKNOWN,
            confidence=0.0,
            status=ColorClassificationStatus.OVEREXPOSED_GLARE,
            quality=q,
            category_scores={VehicleColor.UNKNOWN.value: 1.0},
            vehicle_class=vehicle_class,
            detection_confidence=detection_confidence,
            processing_time_ms=(time.perf_counter() - t_start) * 1000.0,
            extraction_method="multipatch_cielab_v1",
            regions_sampled=0,
            regions_consistent=0,
        )

    if glare_ratio > config.glare_penalty_threshold:
        limitations.append("MODERATE_SPECULAR_GLARE")

    # 3. Extracción de muestras válidas por parche y verificación de consistencia CIEDE2000
    valid_photometric = (~severe_shadow_mask) & (~clipped_glare_mask)
    patch_summaries: List[Tuple[PatchSpec, np.ndarray, Tuple[float, float, float], int]] = []

    for spec, pm in patch_masks:
        usable_pm = pm & valid_photometric
        px_count = int(usable_pm.sum())
        if px_count < 14:
            continue
        p_lab = (
            float(np.median(l_star[usable_pm])),
            float(np.median(a_star[usable_pm])),
            float(np.median(b_star[usable_pm])),
        )
        patch_summaries.append((spec, usable_pm, p_lab, px_count))

    regions_sampled = len(patch_summaries)
    if regions_sampled == 0:
        limitations.append("NO_USABLE_BODY_PATCHES")
        q = ColorRegionQuality(
            bbox_area_px=bbox_area,
            usable_body_pixels=0,
            usable_pixel_ratio=0.0,
            mean_luminance_l=round(body_l_mean * 2.55, 2),
            std_luminance_l=0.0,
            mean_saturation_s=round(float(s_ch[union_patch_mask].mean()), 2),
            mean_chroma_ab=round(float(chroma_ab[union_patch_mask].mean()), 2),
            shadow_ratio=round(shadow_ratio, 4),
            glare_ratio=round(glare_ratio, 4),
            background_excluded_ratio=round(bg_excluded_ratio, 4),
            sharpness_laplacian=round(sharpness, 2),
            is_sufficient=False,
            limitations=tuple(dict.fromkeys(limitations)),
        )
        return VehicleColorResult(
            predominant_color=VehicleColor.UNKNOWN,
            confidence=0.0,
            status=ColorClassificationStatus.INSUFFICIENT_REGION,
            quality=q,
            category_scores={VehicleColor.UNKNOWN.value: 1.0},
            vehicle_class=vehicle_class,
            detection_confidence=detection_confidence,
            processing_time_ms=(time.perf_counter() - t_start) * 1000.0,
            extraction_method="multipatch_cielab_v1",
            regions_sampled=0,
            regions_consistent=0,
        )

    # Buscar el subconjunto consistente más fuerte (ΔE2000 <= 18.0 entre parches)
    best_group_indices: List[int] = [0]
    best_group_score = -1.0
    for i in range(regions_sampled):
        lab_i = patch_summaries[i][2]
        group = [i]
        group_score = patch_summaries[i][0].weight * math.sqrt(float(patch_summaries[i][3]))
        for j in range(regions_sampled):
            if i == j:
                continue
            de = compute_delta_e_ciede2000(lab_i, patch_summaries[j][2])
            if de <= 18.0:
                group.append(j)
                group_score += patch_summaries[j][0].weight * math.sqrt(float(patch_summaries[j][3]))
        if group_score > best_group_score:
            best_group_score = group_score
            best_group_indices = group

    regions_consistent = len(best_group_indices)
    consistent_mask = np.zeros((wh, ww), dtype=bool)
    consistent_px_sum = 0
    excluded_conflict_px_sum = 0
    best_idx_set = set(best_group_indices)
    anchor_lab = patch_summaries[best_group_indices[0]][2]
    for idx, (_spec, pm_usable, p_lab, px_c) in enumerate(patch_summaries):
        if idx in best_idx_set:
            consistent_mask |= pm_usable
            consistent_px_sum += px_c
        else:
            if compute_delta_e_ciede2000(anchor_lab, p_lab) >= 24.0:
                excluded_conflict_px_sum += px_c

    total_patch_px = max(1, consistent_px_sum + excluded_conflict_px_sum)
    patch_split_conflict = (
        regions_sampled >= 2
        and (excluded_conflict_px_sum / float(total_patch_px)) >= 0.36
    )

    usable_px = int(consistent_mask.sum())
    usable_ratio_total = usable_px / float(max(1, wh * ww))
    if usable_px < min(config.min_usable_pixels, 50):
        limitations.append("INSUFFICIENT_USABLE_PIXELS")
        q = ColorRegionQuality(
            bbox_area_px=bbox_area,
            usable_body_pixels=usable_px,
            usable_pixel_ratio=round(usable_ratio_total, 4),
            mean_luminance_l=round(body_l_mean * 2.55, 2),
            std_luminance_l=round(float(l_star[union_patch_mask].std()) * 2.55, 2),
            mean_saturation_s=round(float(s_ch[union_patch_mask].mean()), 2),
            mean_chroma_ab=round(float(chroma_ab[union_patch_mask].mean()), 2),
            shadow_ratio=round(shadow_ratio, 4),
            glare_ratio=round(glare_ratio, 4),
            background_excluded_ratio=round(bg_excluded_ratio, 4),
            sharpness_laplacian=round(sharpness, 2),
            is_sufficient=False,
            limitations=tuple(dict.fromkeys(limitations)),
        )
        return VehicleColorResult(
            predominant_color=VehicleColor.UNKNOWN,
            confidence=0.0,
            status=ColorClassificationStatus.INSUFFICIENT_REGION,
            quality=q,
            category_scores={VehicleColor.UNKNOWN.value: 1.0},
            vehicle_class=vehicle_class,
            detection_confidence=detection_confidence,
            processing_time_ms=(time.perf_counter() - t_start) * 1000.0,
            extraction_method="multipatch_cielab_v1",
            regions_sampled=regions_sampled,
            regions_consistent=regions_consistent,
        )

    # 4. Clustering determinista (K=2) + mediana de inliers en CIELAB
    ul_star = l_star[consistent_mask]
    ua_star = a_star[consistent_mask]
    ub_star = b_star[consistent_mask]
    uv = v_ch[consistent_mask]
    us = s_ch[consistent_mask]
    uc = chroma_ab[consistent_mask]

    all_samples = np.stack([ul_star, ua_star, ub_star], axis=1)
    if all_samples.shape[0] > 600:
        step = max(1, all_samples.shape[0] // 600)
        sub_samples = all_samples[::step][:600]
    else:
        sub_samples = all_samples

    labels, centers = _deterministic_kmeans_2(sub_samples)
    if centers.shape[0] == 2:
        c0_mask = labels == 0
        c1_mask = labels == 1
        n0 = int(c0_mask.sum())
        n1 = int(c1_mask.sum())
        total_sub = max(1, n0 + n1)
        share0 = n0 / float(total_sub)
        share1 = n1 / float(total_sub)

        de_clusters = compute_delta_e_ciede2000(
            (float(centers[0, 0]), float(centers[0, 1]), float(centers[0, 2])),
            (float(centers[1, 0]), float(centers[1, 1]), float(centers[1, 2])),
        )
        if de_clusters <= 10.5:
            # Ambos clústeres pertenecen al mismo color de carrocería (ej. sombreado suave)
            inliers = sub_samples
            cluster_dominance = 0.94
            bimodal_conflict = False
        else:
            # Elegir clúster dominante; si existe empate casi 50/50 de dos colores muy distantes -> ambiguo
            if share0 >= share1:
                win_mask = c0_mask
                win_share = share0
            else:
                win_mask = c1_mask
                win_share = share1
            inliers = sub_samples[win_mask]
            cluster_dominance = win_share
            bimodal_conflict = (de_clusters >= 26.0) and (abs(share0 - share1) < 0.14)
    else:
        inliers = sub_samples
        cluster_dominance = 0.92
        bimodal_conflict = False

    # Mediana robusta de inliers en espacio CIELAB
    rep_lab = (
        round(float(np.median(inliers[:, 0])), 2),
        round(float(np.median(inliers[:, 1])), 2),
        round(float(np.median(inliers[:, 2])), 2),
    )

    # Conversión única CIELAB -> sRGB exacto -> #RRGGBB (sin bug circular Hue)
    rep_rgb, color_hex = lab_to_rgb_hex(rep_lab)
    rep_hsv = rgb_to_hsv_tuple(rep_rgb)

    mean_l_star = float(ul_star.mean())
    std_l_star = float(ul_star.std())
    mean_v = float(uv.mean())
    mean_s = float(us.mean())
    mean_c = float(uc.mean())

    primary_name, secondary_name, margin, norm_scores = _name_color_from_lab(
        rep_lab,
        std_l_star=std_l_star,
        mean_v_255=mean_v,
    )

    # 5. Confianza heurística conservadora acotada [0.0, 0.95]
    patch_consistency = float(regions_consistent) / float(max(1, regions_sampled))
    # Si solo se muestreó 1 parche, descontar ligeramente la certeza multi-región
    multi_region_factor = 0.88 if regions_sampled == 1 else (0.65 + 0.35 * patch_consistency)
    margin_factor = float(np.clip(margin / 0.25, 0.35, 1.0))
    dom_factor = float(np.clip(cluster_dominance, 0.40, 1.0))
    glare_penalty = (
        0.0
        if glare_ratio <= config.glare_penalty_threshold
        else 0.42 * ((glare_ratio - config.glare_penalty_threshold) / max(1e-6, 1.0 - config.glare_penalty_threshold))
    )
    low_light_penalty = 0.12 if (body_v_mean < 48.0 and primary_name != "BLACK") else 0.0
    blur_penalty = 0.06 if sharpness < 35.0 else 0.0

    confidence = float(
        np.clip(
            (0.55 * dom_factor + 0.45 * margin_factor)
            * multi_region_factor
            * (1.0 - glare_penalty)
            * (1.0 - low_light_penalty)
            * (1.0 - blur_penalty),
            0.0,
            0.95,
        )
    )

    final_color = VehicleColor(primary_name)
    status = ColorClassificationStatus.CLASSIFIED
    if bimodal_conflict or patch_split_conflict:
        final_color = VehicleColor.UNKNOWN
        status = ColorClassificationStatus.AMBIGUOUS_COLOR
        limitations.append("AMBIGUOUS_TOP2_COLORS")
        confidence = min(confidence, 0.35)
    elif margin < config.min_margin_over_runner_up:
        final_color = VehicleColor.UNKNOWN
        status = ColorClassificationStatus.AMBIGUOUS_COLOR
        limitations.append("AMBIGUOUS_TOP2_COLORS")
    elif confidence < config.min_confidence_threshold:
        final_color = VehicleColor.UNKNOWN
        status = ColorClassificationStatus.LOW_CONFIDENCE_UNKNOWN
        limitations.append("BELOW_MIN_CONFIDENCE_THRESHOLD")

    if body_v_mean < 48.0 and primary_name != "BLACK":
        limitations.append("MODERATE_LOW_LIGHT")

    quality = ColorRegionQuality(
        bbox_area_px=bbox_area,
        usable_body_pixels=usable_px,
        usable_pixel_ratio=round(usable_ratio_total, 4),
        mean_luminance_l=round(mean_l_star * 2.55, 2),
        std_luminance_l=round(std_l_star * 2.55, 2),
        mean_saturation_s=round(mean_s, 2),
        mean_chroma_ab=round(mean_c, 2),
        shadow_ratio=round(shadow_ratio, 4),
        glare_ratio=round(glare_ratio, 4),
        background_excluded_ratio=round(bg_excluded_ratio, 4),
        sharpness_laplacian=round(sharpness, 2),
        is_sufficient=(final_color != VehicleColor.UNKNOWN),
        limitations=tuple(dict.fromkeys(limitations)),
    )

    return VehicleColorResult(
        predominant_color=final_color,
        confidence=confidence,
        status=status,
        quality=quality,
        secondary_color=VehicleColor(secondary_name) if secondary_name else None,
        runner_up_margin=margin,
        category_scores=norm_scores,
        dominant_lab=rep_lab,
        dominant_hsv=rep_hsv,
        vehicle_class=vehicle_class,
        detection_confidence=detection_confidence,
        processing_time_ms=(time.perf_counter() - t_start) * 1000.0,
        color_hex=color_hex if final_color != VehicleColor.UNKNOWN else None,
        dominant_rgb_exact=rep_rgb,
        extraction_method="multipatch_cielab_v1",
        regions_sampled=regions_sampled,
        regions_consistent=regions_consistent,
    )
