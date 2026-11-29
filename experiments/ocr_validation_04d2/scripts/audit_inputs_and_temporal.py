"""
VISION-04D.2 — Phase 1 (Input Integrity) & Phase 5 (Temporal Stability) Audit
Read-only inspection of approved candidates and temporal frame sequence.
Does NOT modify any original evidence files or production components.
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
from typing import Any

import cv2
import numpy as np

REPO_ROOT = Path(r"c:\GEST.PROY.TI\Software")
CAPTURE_DIR = REPO_ROOT / "VIGIA_Vision_Systems" / "experiments" / "live_plate_capture_04d1"
GT_CSV_PATH = REPO_ROOT / "Docs" / "vigia_mini_fleet" / "vigia_mini_fleet_ground_truth.csv"
RESULTS_DIR = REPO_ROOT / "VIGIA_Vision_Systems" / "experiments" / "ocr_validation_04d2" / "results"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

APPROVED_CANDIDATES = [
    ("candidate_01.jpg", "Original-looking plate"),
    ("candidate_01_adapt.jpg", "Adaptive black-and-white plate"),
    ("vehicle_crop_00.jpg", "Vehicle crop"),
    ("vehicle_lower_crop.jpg", "Lower vehicle crop"),
]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def image_stats(path: Path) -> dict[str, Any]:
    img = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
    if img is None:
        raise RuntimeError(f"Could not decode image: {path}")
    if img.ndim == 2:
        h, w = img.shape
        channels = 1
        gray = img
    else:
        h, w, channels = img.shape
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

    lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    return {
        "filename": path.name,
        "path": str(path),
        "file_size_bytes": path.stat().st_size,
        "sha256": sha256_file(path),
        "width_px": int(w),
        "height_px": int(h),
        "channels": int(channels),
        "mean_intensity": round(float(np.mean(gray)), 2),
        "std_intensity": round(float(np.std(gray)), 2),
        "laplacian_var": round(lap_var, 2),
    }


def bbox_iou(b1: dict[str, int], b2: dict[str, int]) -> float:
    x1 = max(b1["x"], b2["x"])
    y1 = max(b1["y"], b2["y"])
    x2 = min(b1["x"] + b1["w"], b2["x"] + b2["w"])
    y2 = min(b1["y"] + b1["h"], b2["y"] + b2["h"])
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    a1 = b1["w"] * b1["h"]
    a2 = b2["w"] * b2["h"]
    union = a1 + a2 - inter
    return round(inter / union, 6) if union > 0 else 0.0


def main() -> None:
    # 1. Ground Truth CSV inspection
    gt_rows = []
    with GT_CSV_PATH.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            gt_rows.append(row)

    matched_gt = [r for r in gt_rows if r.get("Plate Ground Truth") == "A42-KRM"]

    # 2. Approved candidates audit
    candidates_audit = []
    for fname, role in APPROVED_CANDIDATES:
        p = CAPTURE_DIR / fname
        st = image_stats(p)
        st["role"] = role
        candidates_audit.append(st)

    # 3. Temporal frames audit
    meta_path = CAPTURE_DIR / "capture_metadata.json"
    capture_meta = json.loads(meta_path.read_text(encoding="utf-8"))

    frame_paths = [Path(item["filename"]) for item in capture_meta]
    frames_info = []
    loaded_grays = []
    loaded_plate_grays = []

    # Plate ROI used in 04D.1 optical evaluation: x=535, y=425, w=130, h=70
    # Tight plate crop corresponding to candidate_01 relative to frame_00:
    # bbox=(387,208), cand_01 rel=(145,209,134,93) -> frame (532, 417, 134, 93)
    px, py, pw, ph = 532, 417, 134, 93

    for item, fp in zip(capture_meta, frame_paths):
        st = image_stats(fp)
        img = cv2.imread(str(fp), cv2.IMREAD_COLOR)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        plate_gray = gray[py : py + ph, px : px + pw]
        loaded_grays.append(gray)
        loaded_plate_grays.append(plate_gray)

        det = item["detections"][0] if item.get("detections") else None
        frames_info.append(
            {
                "index": item["index"],
                "filename": fp.name,
                "sequence": int(item["sequence"]),
                "timestamp": item["timestamp"],
                "sha256": st["sha256"],
                "file_size_bytes": st["file_size_bytes"],
                "resolution": f"{st['width_px']}x{st['height_px']}",
                "vehicle_detected": item["vehicle_detected"],
                "detection_confidence": det["detection_confidence"] if det else None,
                "bbox": det["bbox"] if det else None,
                "color_pred": item["color_pred"],
                "color_conf": item["color_conf"],
                "full_frame_laplacian_var": st["laplacian_var"],
                "plate_roi_laplacian_var": round(float(cv2.Laplacian(plate_gray, cv2.CV_64F).var()), 2),
                "plate_roi_mean": round(float(np.mean(plate_gray)), 2),
                "plate_roi_std": round(float(np.std(plate_gray)), 2),
            }
        )

    # Consecutive pairwise comparison
    pairwise = []
    for i in range(1, len(frames_info)):
        g_prev, g_curr = loaded_grays[i - 1], loaded_grays[i]
        p_prev, p_curr = loaded_plate_grays[i - 1], loaded_plate_grays[i]

        full_diff = np.abs(g_curr.astype(np.float32) - g_prev.astype(np.float32))
        plate_diff = np.abs(p_curr.astype(np.float32) - p_prev.astype(np.float32))

        dt = frames_info[i]["timestamp"] - frames_info[i - 1]["timestamp"]
        dseq = frames_info[i]["sequence"] - frames_info[i - 1]["sequence"]

        # Pearson correlation on plate ROI
        p_corr = float(np.corrcoef(p_prev.flatten(), p_curr.flatten())[0, 1])
        f_corr = float(np.corrcoef(g_prev.flatten(), g_curr.flatten())[0, 1])

        pairwise.append(
            {
                "pair": f"{frames_info[i-1]['index']}->{frames_info[i]['index']}",
                "seq_delta": dseq,
                "time_delta_sec": round(dt, 4),
                "bbox_iou": bbox_iou(frames_info[i - 1]["bbox"], frames_info[i]["bbox"]),
                "full_frame_mae": round(float(np.mean(full_diff)), 4),
                "full_frame_pct_changed_gt5": round(float(np.mean(full_diff > 5.0) * 100.0), 4),
                "full_frame_corr": round(f_corr, 6),
                "plate_roi_mae": round(float(np.mean(plate_diff)), 4),
                "plate_roi_max_diff": int(np.max(plate_diff)),
                "plate_roi_pct_changed_gt5": round(float(np.mean(plate_diff > 5.0) * 100.0), 4),
                "plate_roi_corr": round(p_corr, 6),
            }
        )

    # Compare frame 0 vs frame 9 (total span)
    f0_9_diff = np.abs(loaded_grays[-1].astype(np.float32) - loaded_grays[0].astype(np.float32))
    p0_9_diff = np.abs(loaded_plate_grays[-1].astype(np.float32) - loaded_plate_grays[0].astype(np.float32))

    total_span_sec = frames_info[-1]["timestamp"] - frames_info[0]["timestamp"]
    total_seq_span = frames_info[-1]["sequence"] - frames_info[0]["sequence"]
    unique_hashes = len({f["sha256"] for f in frames_info})
    confs = [f["detection_confidence"] for f in frames_info if f["detection_confidence"] is not None]
    plate_laps = [f["plate_roi_laplacian_var"] for f in frames_info]

    temporal_summary = {
        "frame_count": len(frames_info),
        "unique_sha256_count": unique_hashes,
        "sequence_start": frames_info[0]["sequence"],
        "sequence_end": frames_info[-1]["sequence"],
        "total_sequence_span": total_seq_span,
        "total_elapsed_sec": round(total_span_sec, 4),
        "mean_capture_interval_sec": round(total_span_sec / max(len(frames_info) - 1, 1), 4),
        "implied_camera_pipeline_fps": round(total_seq_span / total_span_sec, 2) if total_span_sec > 0 else 0.0,
        "vehicle_detected_rate": f"{sum(1 for f in frames_info if f['vehicle_detected'])}/{len(frames_info)}",
        "detection_conf_min": round(min(confs), 4),
        "detection_conf_max": round(max(confs), 4),
        "detection_conf_mean": round(float(np.mean(confs)), 4),
        "plate_roi_laplacian_min": round(min(plate_laps), 2),
        "plate_roi_laplacian_max": round(max(plate_laps), 2),
        "plate_roi_laplacian_mean": round(float(np.mean(plate_laps)), 2),
        "mean_consecutive_bbox_iou": round(float(np.mean([p["bbox_iou"] for p in pairwise])), 6),
        "mean_consecutive_full_frame_mae": round(float(np.mean([p["full_frame_mae"] for p in pairwise])), 4),
        "mean_consecutive_plate_roi_mae": round(float(np.mean([p["plate_roi_mae"] for p in pairwise])), 4),
        "mean_consecutive_plate_roi_corr": round(float(np.mean([p["plate_roi_corr"] for p in pairwise])), 6),
        "frame0_vs_frame9_full_mae": round(float(np.mean(f0_9_diff)), 4),
        "frame0_vs_frame9_plate_mae": round(float(np.mean(p0_9_diff)), 4),
        "frame0_vs_frame9_plate_corr": round(
            float(np.corrcoef(loaded_plate_grays[0].flatten(), loaded_plate_grays[-1].flatten())[0, 1]), 6
        ),
    }

    report = {
        "ground_truth_csv_total_rows": len(gt_rows),
        "ground_truth_matched_row": matched_gt[0] if matched_gt else None,
        "approved_candidates": candidates_audit,
        "temporal_summary": temporal_summary,
        "temporal_frames": frames_info,
        "temporal_pairwise": pairwise,
    }

    out_path = RESULTS_DIR / "input_and_temporal_audit.json"
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print("Saved:", out_path)
    print("\n=== APPROVED CANDIDATES ===")
    for c in candidates_audit:
        print(
            f"  {c['filename']:25s} | {c['width_px']}x{c['height_px']}x{c['channels']} | "
            f"{c['file_size_bytes']:6d} B | lap={c['laplacian_var']:7.2f} | mean={c['mean_intensity']:5.1f} | std={c['std_intensity']:5.1f}"
        )
    print("\n=== TEMPORAL SUMMARY ===")
    for k, v in temporal_summary.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
