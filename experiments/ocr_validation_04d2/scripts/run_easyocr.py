"""
VISION-04D.2 — Controlled Isolated OCR Validation: EasyOCR
Executes EasyOCR on the 4 approved image candidates WITHOUT modifying original files
and WITHOUT introducing extra image preprocessing transformations.
"""

from __future__ import annotations

import json
import os
import platform
import sys
import time
from pathlib import Path
from typing import Any

import cv2
import easyocr
import torch

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from ocr_metrics import (
    GT_PLATE_RAW,
    GT_STATE_THEME,
    GT_VEHICLE_ID,
    evaluate_prediction,
)

REPO_ROOT = Path(r"c:\GEST.PROY.TI\Software")
CAPTURE_DIR = REPO_ROOT / "VIGIA_Vision_Systems" / "experiments" / "live_plate_capture_04d1"
EXP_DIR = REPO_ROOT / "VIGIA_Vision_Systems" / "experiments" / "ocr_validation_04d2"
MODEL_DIR = EXP_DIR / "models" / "easyocr"
RESULTS_DIR = EXP_DIR / "results"
MODEL_DIR.mkdir(parents=True, exist_ok=True)
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

APPROVED_CANDIDATES = [
    ("candidate_01.jpg", "Original-looking plate"),
    ("candidate_01_adapt.jpg", "Adaptive black-and-white plate"),
    ("vehicle_crop_00.jpg", "Vehicle crop"),
    ("vehicle_lower_crop.jpg", "Lower vehicle crop"),
]

NUM_TIMED_RUNS = 3


def bbox_area(poly: Any) -> float:
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    return max(0.0, max(xs) - min(xs)) * max(0.0, max(ys) - min(ys))


def serialize_detections(raw_res: list[Any]) -> list[dict[str, Any]]:
    out = []
    for poly, text, conf in raw_res:
        pts = [[round(float(p[0]), 2), round(float(p[1]), 2)] for p in poly]
        out.append(
            {
                "text": str(text),
                "confidence": round(float(conf), 6),
                "bbox_poly": pts,
                "bbox_area_px2": round(bbox_area(poly), 2),
            }
        )
    return out


def run_on_image(reader: easyocr.Reader, img_path: Path, runs: int = NUM_TIMED_RUNS) -> dict[str, Any]:
    img = cv2.imread(str(img_path), cv2.IMREAD_UNCHANGED)
    if img is None:
        raise RuntimeError(f"Failed to read {img_path}")
    if img.ndim == 2:
        h, w = img.shape
        channels = 1
    else:
        h, w, channels = img.shape

    latencies_ms: list[float] = []
    run_outputs: list[list[dict[str, Any]]] = []

    for _ in range(runs):
        t0 = time.perf_counter()
        raw_res = reader.readtext(str(img_path), detail=1)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(round(dt_ms, 2))
        run_outputs.append(serialize_detections(raw_res))

    dets = run_outputs[0]
    deterministic = all(
        [(d["text"], round(d["confidence"], 4)) for d in r]
        == [(d["text"], round(d["confidence"], 4)) for d in dets]
        for r in run_outputs[1:]
    )

    raw_joined = " ".join(d["text"] for d in dets)
    mean_conf = round(sum(d["confidence"] for d in dets) / len(dets), 6) if dets else None

    if dets:
        primary = max(dets, key=lambda d: d["bbox_area_px2"])
        primary_text = primary["text"]
        primary_conf = primary["confidence"]
    else:
        primary_text = ""
        primary_conf = None

    return {
        "filename": img_path.name,
        "path": str(img_path),
        "dimensions": {"width_px": int(w), "height_px": int(h), "channels": int(channels)},
        "runs": runs,
        "deterministic_across_runs": deterministic,
        "latency_ms": {
            "runs": latencies_ms,
            "first_run_ms": latencies_ms[0],
            "mean_ms": round(sum(latencies_ms) / len(latencies_ms), 2),
            "min_ms": min(latencies_ms),
            "max_ms": max(latencies_ms),
        },
        "raw_detections": dets,
        "raw_joined_text": raw_joined,
        "mean_confidence": mean_conf,
        "eval_joined": evaluate_prediction(raw_joined, GT_PLATE_RAW),
        "primary_detection_text": primary_text,
        "primary_detection_confidence": primary_conf,
        "eval_primary": evaluate_prediction(primary_text, GT_PLATE_RAW),
    }


def main() -> None:
    print("[EasyOCR] Initializing Reader(['en'], gpu=False)...")
    t_init0 = time.perf_counter()
    reader = easyocr.Reader(
        ["en"],
        gpu=False,
        model_storage_directory=str(MODEL_DIR),
        download_enabled=True,
        verbose=False,
    )
    init_ms = round((time.perf_counter() - t_init0) * 1000.0, 2)
    print(f"[EasyOCR] Initialized in {init_ms} ms")

    candidates_results = []
    for fname, role in APPROVED_CANDIDATES:
        p = CAPTURE_DIR / fname
        print(f"[EasyOCR] Evaluating {fname} ({role})...")
        res = run_on_image(reader, p, runs=NUM_TIMED_RUNS)
        res["role"] = role
        candidates_results.append(res)
        ej = res["eval_joined"]
        ep = res["eval_primary"]
        print(
            f"  -> raw_joined={res['raw_joined_text']!r} (norm={ej['normalized_text']!r}, "
            f"exact={ej['exact_match_normalized']}, CER={ej['cer_normalized']}) | "
            f"primary={res['primary_detection_text']!r} (conf={res['primary_detection_confidence']}, "
            f"exact={ep['exact_match_normalized']}, CER={ep['cer_normalized']}) | "
            f"latency_mean={res['latency_ms']['mean_ms']} ms"
        )

    # Secondary temporal consistency check across the 10 full original frames
    meta_path = CAPTURE_DIR / "capture_metadata.json"
    capture_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    temporal_results = []
    print("[EasyOCR] Running secondary consistency check on 10 original full frames...")
    for item in capture_meta:
        fp = Path(item["filename"])
        t_res = run_on_image(reader, fp, runs=1)
        t_res["frame_index"] = item["index"]
        t_res["sequence"] = int(item["sequence"])
        temporal_results.append(t_res)
        print(
            f"  frame_{item['index']:02d} (seq {item['sequence']}): "
            f"raw_joined={t_res['raw_joined_text']!r} | primary={t_res['primary_detection_text']!r} "
            f"(conf={t_res['primary_detection_confidence']}, exact={t_res['eval_primary']['exact_match_normalized']}) | "
            f"{t_res['latency_ms']['first_run_ms']} ms"
        )

    payload = {
        "engine": "EasyOCR",
        "engine_version": getattr(easyocr, "__version__", "unknown"),
        "backend": {
            "python_version": platform.python_version(),
            "torch_version": torch.__version__,
            "cv2_version": cv2.__version__,
            "device": "cpu",
            "languages": ["en"],
            "model_storage_directory": str(MODEL_DIR),
        },
        "ground_truth": {
            "vehicle_id": GT_VEHICLE_ID,
            "state_theme": GT_STATE_THEME,
            "plate_raw": GT_PLATE_RAW,
        },
        "init_latency_ms": init_ms,
        "approved_candidates_results": candidates_results,
        "temporal_full_frames_consistency": temporal_results,
    }

    out_path = RESULTS_DIR / "easyocr_results.json"
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print("[EasyOCR] Saved results to:", out_path)


if __name__ == "__main__":
    main()
