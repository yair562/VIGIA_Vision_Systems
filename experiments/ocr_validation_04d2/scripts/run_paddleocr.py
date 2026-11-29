"""
VISION-04D.2 — Controlled Isolated OCR Validation: PaddleOCR 3.x
Executes PaddleOCR on the 4 approved image candidates WITHOUT modifying original files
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

REPO_ROOT = Path(r"c:\GEST.PROY.TI\Software")
CAPTURE_DIR = REPO_ROOT / "VIGIA_Vision_Systems" / "experiments" / "live_plate_capture_04d1"
EXP_DIR = REPO_ROOT / "VIGIA_Vision_Systems" / "experiments" / "ocr_validation_04d2"
MODEL_DIR = EXP_DIR / "models" / "paddleocr"
RESULTS_DIR = EXP_DIR / "results"
MODEL_DIR.mkdir(parents=True, exist_ok=True)
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

# Isolate model caches strictly inside the experiment directory
os.environ["PADDLE_PDX_CACHE_HOME"] = str(MODEL_DIR)
os.environ["PADDLEX_HOME"] = str(MODEL_DIR)
os.environ["HF_HOME"] = str(MODEL_DIR / "hf_cache")
os.environ["MODELSCOPE_CACHE"] = str(MODEL_DIR / "ms_cache")
os.environ["FLAGS_use_mkldnn"] = "0"
if (MODEL_DIR / "official_models" / "PP-OCRv5_mobile_det").exists():
    os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"

import cv2
import paddle
import paddleocr
from paddleocr import PaddleOCR

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from ocr_metrics import (
    GT_PLATE_RAW,
    GT_STATE_THEME,
    GT_VEHICLE_ID,
    evaluate_prediction,
)

APPROVED_CANDIDATES = [
    ("candidate_01.jpg", "Original-looking plate"),
    ("candidate_01_adapt.jpg", "Adaptive black-and-white plate"),
    ("vehicle_crop_00.jpg", "Vehicle crop"),
    ("vehicle_lower_crop.jpg", "Lower vehicle crop"),
]

NUM_TIMED_RUNS = 3


def bbox_area(poly: Any) -> float:
    if poly is None or len(poly) == 0:
        return 0.0
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    return max(0.0, max(xs) - min(xs)) * max(0.0, max(ys) - min(ys))


def extract_detections(predict_output: Any) -> list[dict[str, Any]]:
    """Extract text, confidence, and polygon coordinates from PaddleOCR 3.x result objects."""
    dets: list[dict[str, Any]] = []
    for res in predict_output:
        # PaddleOCR 3.x Result object supports dict-like access or .json attribute
        data = res.json.get("res", res.json) if hasattr(res, "json") else dict(res)
        texts = data.get("rec_texts", []) or []
        scores = data.get("rec_scores", []) or []
        polys = data.get("rec_polys", data.get("dt_polys", [])) or []

        for idx, text in enumerate(texts):
            conf = float(scores[idx]) if idx < len(scores) else 0.0
            poly = polys[idx] if idx < len(polys) else []
            pts = [[round(float(p[0]), 2), round(float(p[1]), 2)] for p in poly] if len(poly) else []
            dets.append(
                {
                    "text": str(text),
                    "confidence": round(conf, 6),
                    "bbox_poly": pts,
                    "bbox_area_px2": round(bbox_area(pts), 2),
                }
            )
    return dets


def run_on_image(ocr: PaddleOCR, img_path: Path, runs: int = NUM_TIMED_RUNS) -> dict[str, Any]:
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
        raw_res = list(ocr.predict(str(img_path)))
        dt_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(round(dt_ms, 2))
        run_outputs.append(extract_detections(raw_res))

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
    print(
        "[PaddleOCR] Initializing PaddleOCR(PP-OCRv5_mobile_det + en_PP-OCRv5_mobile_rec, "
        "device='cpu', enable_mkldnn=False, cpu_threads=4)...",
        flush=True,
    )
    t_init0 = time.perf_counter()
    ocr = PaddleOCR(
        text_detection_model_name="PP-OCRv5_mobile_det",
        text_recognition_model_name="en_PP-OCRv5_mobile_rec",
        device="cpu",
        enable_mkldnn=False,
        cpu_threads=4,
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
    )
    init_ms = round((time.perf_counter() - t_init0) * 1000.0, 2)
    print(f"[PaddleOCR] Initialized in {init_ms} ms", flush=True)

    candidates_results = []
    for fname, role in APPROVED_CANDIDATES:
        p = CAPTURE_DIR / fname
        print(f"[PaddleOCR] Evaluating {fname} ({role})...", flush=True)
        res = run_on_image(ocr, p, runs=NUM_TIMED_RUNS)
        res["role"] = role
        candidates_results.append(res)
        ej = res["eval_joined"]
        ep = res["eval_primary"]
        print(
            f"  -> raw_joined={res['raw_joined_text']!r} (norm={ej['normalized_text']!r}, "
            f"exact={ej['exact_match_normalized']}, CER={ej['cer_normalized']}) | "
            f"primary={res['primary_detection_text']!r} (conf={res['primary_detection_confidence']}, "
            f"exact={ep['exact_match_normalized']}, CER={ep['cer_normalized']}) | "
            f"latency_mean={res['latency_ms']['mean_ms']} ms",
            flush=True,
        )

    # Secondary temporal consistency check across the 10 full original frames
    meta_path = CAPTURE_DIR / "capture_metadata.json"
    capture_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    temporal_results = []
    print("[PaddleOCR] Running secondary consistency check on 10 original full frames...", flush=True)
    for item in capture_meta:
        fp = Path(item["filename"])
        t_res = run_on_image(ocr, fp, runs=1)
        t_res["frame_index"] = item["index"]
        t_res["sequence"] = int(item["sequence"])
        temporal_results.append(t_res)
        print(
            f"  frame_{item['index']:02d} (seq {item['sequence']}): "
            f"raw_joined={t_res['raw_joined_text']!r} | primary={t_res['primary_detection_text']!r} "
            f"(conf={t_res['primary_detection_confidence']}, exact={t_res['eval_primary']['exact_match_normalized']}) | "
            f"{t_res['latency_ms']['first_run_ms']} ms",
            flush=True,
        )

    payload = {
        "engine": "PaddleOCR",
        "engine_version": getattr(paddleocr, "__version__", "unknown"),
        "backend": {
            "python_version": platform.python_version(),
            "paddlepaddle_version": getattr(paddle, "__version__", "unknown"),
            "cv2_version": cv2.__version__,
            "device": "cpu",
            "cpu_threads": 4,
            "enable_mkldnn": False,
            "mkldnn_note": "Disabled due to PaddlePaddle 3.3.1 Windows oneDNN PIR ArrayAttribute<DoubleAttribute> bug",
            "text_detection_model_name": "PP-OCRv5_mobile_det",
            "text_recognition_model_name": "en_PP-OCRv5_mobile_rec",
            "use_doc_orientation_classify": False,
            "use_doc_unwarping": False,
            "use_textline_orientation": False,
            "model_cache_directory": str(MODEL_DIR),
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

    out_path = RESULTS_DIR / "paddleocr_results.json"
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print("[PaddleOCR] Saved results to:", out_path, flush=True)


if __name__ == "__main__":
    main()
