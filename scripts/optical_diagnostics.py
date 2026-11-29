"""
optical_diagnostics.py
======================
Herramienta de diagnóstico óptico por cámara para VIGÍA Vision Systems (VISION-04D).

Mide por cámara:
- Resolución efectiva (WxH)
- FPS reales a partir de marcas temporales UTC
- Nitidez (varianza del Laplaciano)
- Brillo medio (luminancia gris) y contraste (desviación estándar)
- Porcentaje de imágenes con blur severo (Laplaciana < 50)
- Dimensiones reales de matrículas ÚNICAMENTE cuando existen anotaciones Ground Truth
  (jamás estima dimensiones de placa a partir del bounding box vehicular).
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import cv2
import numpy as np

_TS_RE = re.compile(r"^(\d{8}T\d{6}_\d{6})Z_")


def measure_frame_optical_quality(frame_bgr: np.ndarray, blur_threshold: float = 50.0) -> Dict[str, Any]:
    """Calcula métricas ópticas deterministas sobre un fotograma BGR."""
    if frame_bgr is None or frame_bgr.ndim != 3 or frame_bgr.shape[2] != 3:
        raise ValueError("Se requiere un fotograma BGR válido de 3 canales.")
    h, w = frame_bgr.shape[:2]
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
    sharpness = float(cv2.Laplacian(gray, cv2.CV_32F).var())
    brightness = float(gray.mean())
    contrast = float(gray.std())
    return {
        "width": int(w),
        "height": int(h),
        "sharpness_laplacian": round(sharpness, 2),
        "brightness_mean": round(brightness, 2),
        "contrast_std": round(contrast, 2),
        "is_severe_blur": bool(sharpness < blur_threshold),
    }


def compute_real_plate_metrics(
    annotations: Sequence[Dict[str, Any]],
    image_width: int,
    image_height: int,
) -> List[Dict[str, Any]]:
    """
    Calcula dimensiones reales en píxeles de matrículas anotadas en Ground Truth.
    No realiza estimaciones geométricas desde bounding boxes vehiculares.
    """
    out: List[Dict[str, Any]] = []
    img_area = max(1, int(image_width) * int(image_height))
    for ann in annotations:
        bbox = ann.get("plate_bbox_xyxy")
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            continue
        x1, y1, x2, y2 = [float(v) for v in bbox]
        pw = max(0.0, x2 - x1)
        ph = max(0.0, y2 - y1)
        if pw <= 0.0 or ph <= 0.0:
            continue
        out.append(
            {
                "plate_width_px": round(pw, 2),
                "plate_height_px": round(ph, 2),
                "width_ratio_to_frame": round(pw / max(1, int(image_width)), 4),
                "height_ratio_to_frame": round(ph / max(1, int(image_height)), 4),
                "area_ratio_to_frame": round((pw * ph) / img_area, 6),
                "legibility": ann.get("legibility"),
            }
        )
    return out


def _summary_stats(values: Sequence[float]) -> Dict[str, Any]:
    if not values:
        return {"count": 0}
    s = sorted(float(v) for v in values)
    n = len(s)
    return {
        "count": n,
        "min": round(s[0], 2),
        "median": round(s[n // 2], 2),
        "mean": round(sum(s) / n, 2),
        "p90": round(s[int(0.90 * (n - 1))], 2),
        "max": round(s[-1], 2),
    }


def analyze_evidence_directory(
    evid_dir: Path,
    *,
    max_per_camera: int = 150,
    blur_threshold: float = 50.0,
    gt_manifest_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Ejecuta diagnóstico óptico por cámara sobre ``*_orig.jpg`` sin modificar archivos."""
    gt_by_relpath: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    if gt_manifest_path and gt_manifest_path.is_file():
        gt_data = json.loads(gt_manifest_path.read_text(encoding="utf-8"))
        for sample in gt_data.get("samples", []):
            rel = sample.get("original_image_path")
            if rel and sample.get("plate_bbox_xyxy"):
                gt_by_relpath[rel].append(sample)

    by_cam: Dict[str, List[Path]] = defaultdict(list)
    for p in sorted(evid_dir.rglob("*_orig.jpg")):
        parts = p.relative_to(evid_dir).parts
        if len(parts) >= 3:
            by_cam[parts[1]].append(p)

    results: Dict[str, Any] = {}
    for cam, files in sorted(by_cam.items()):
        timestamps: List[datetime] = []
        for p in files:
            m = _TS_RE.match(p.name)
            if m:
                try:
                    timestamps.append(datetime.strptime(m.group(1), "%Y%m%dT%H%M%S_%f"))
                except ValueError:
                    pass
        timestamps.sort()
        deltas = [
            (timestamps[i] - timestamps[i - 1]).total_seconds()
            for i in range(1, len(timestamps))
            if 0.0 < (timestamps[i] - timestamps[i - 1]).total_seconds() < 60.0
        ]
        real_fps = [1.0 / d for d in deltas if d > 0.0]

        step = max(1, len(files) // max(1, max_per_camera))
        sample_files = files[::step][:max_per_camera]

        resolutions = Counter()
        sharpness_vals: List[float] = []
        brightness_vals: List[float] = []
        contrast_vals: List[float] = []
        severe_blur_count = 0
        gt_plate_widths: List[float] = []
        gt_plate_heights: List[float] = []

        for p in sample_files:
            img = cv2.imread(str(p))
            if img is None:
                continue
            q = measure_frame_optical_quality(img, blur_threshold=blur_threshold)
            resolutions[f"{q['width']}x{q['height']}"] += 1
            sharpness_vals.append(q["sharpness_laplacian"])
            brightness_vals.append(q["brightness_mean"])
            contrast_vals.append(q["contrast_std"])
            if q["is_severe_blur"]:
                severe_blur_count += 1

            rel_posix = p.relative_to(evid_dir).as_posix()
            if rel_posix in gt_by_relpath:
                for pm in compute_real_plate_metrics(gt_by_relpath[rel_posix], q["width"], q["height"]):
                    gt_plate_widths.append(pm["plate_width_px"])
                    gt_plate_heights.append(pm["plate_height_px"])

        n_eval = max(1, len(sharpness_vals))
        results[cam] = {
            "total_orig_files": len(files),
            "sampled_frames": len(sharpness_vals),
            "effective_resolutions": dict(resolutions),
            "real_fps_stats": _summary_stats(real_fps),
            "sharpness_laplacian": _summary_stats(sharpness_vals),
            "brightness_mean": _summary_stats(brightness_vals),
            "contrast_std": _summary_stats(contrast_vals),
            "severe_blur_pct": round(100.0 * severe_blur_count / n_eval, 2),
            "ground_truth_plate_samples": len(gt_plate_widths),
            "real_plate_width_px": _summary_stats(gt_plate_widths),
            "real_plate_height_px": _summary_stats(gt_plate_heights),
        }
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Diagnóstico óptico por cámara VIGÍA (VISION-04D)")
    parser.add_argument("--evidence-dir", type=Path, default=Path("evidencias_vigia"))
    parser.add_argument("--max-per-camera", type=int, default=150)
    parser.add_argument("--gt-manifest", type=Path, default=None)
    args = parser.parse_args()
    report = analyze_evidence_directory(
        args.evidence_dir,
        max_per_camera=args.max_per_camera,
        gt_manifest_path=args.gt_manifest,
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
