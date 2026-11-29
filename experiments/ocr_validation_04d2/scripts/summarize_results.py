"""
VISION-04D.2 — Consolidated Multi-Engine OCR Comparison Summary
Reads the raw JSON outputs of EasyOCR, PaddleOCR, Tesseract, and input/temporal audit,
and outputs a single reproducible comparison summary JSON + console tables.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

RES_DIR = Path(
    r"c:\GEST.PROY.TI\Software\VIGIA_Vision_Systems\experiments\ocr_validation_04d2\results"
)


def summarize_neural_engine(data: dict[str, Any]) -> dict[str, Any]:
    candidates = []
    for c in data["approved_candidates_results"]:
        runs = c["latency_ms"]["runs"]
        warm_mean = round(sum(runs[1:]) / len(runs[1:]), 2) if len(runs) > 1 else runs[0]
        candidates.append(
            {
                "filename": c["filename"],
                "role": c["role"],
                "dimensions": f"{c['dimensions']['width_px']}x{c['dimensions']['height_px']}x{c['dimensions']['channels']}",
                "raw_detections_count": len(c["raw_detections"]),
                "raw_joined_text": c["raw_joined_text"],
                "normalized_joined_text": c["eval_joined"]["normalized_text"],
                "exact_match_joined_norm": c["eval_joined"]["exact_match_normalized"],
                "exact_match_joined_raw": c["eval_joined"]["exact_match_raw"],
                "levenshtein_joined_norm": c["eval_joined"]["levenshtein_normalized"],
                "cer_joined_norm": c["eval_joined"]["cer_normalized"],
                "edit_ops_joined_norm": c["eval_joined"]["edit_ops_normalized"],
                "mean_confidence": c["mean_confidence"],
                "primary_detection_text": c["primary_detection_text"],
                "primary_detection_confidence": c["primary_detection_confidence"],
                "exact_match_primary_norm": c["eval_primary"]["exact_match_normalized"],
                "cer_primary_norm": c["eval_primary"]["cer_normalized"],
                "latency_runs_ms": runs,
                "latency_mean_ms": c["latency_ms"]["mean_ms"],
                "latency_warm_mean_ms": warm_mean,
                "deterministic": c["deterministic_across_runs"],
            }
        )

    tf = data["temporal_full_frames_consistency"]
    exact_joined = 0
    exact_max_conf = 0
    plate_confs = []
    spurious_counts = []
    lats = [f["latency_ms"]["first_run_ms"] for f in tf]
    for f in tf:
        if f["eval_joined"]["exact_match_normalized"]:
            exact_joined += 1
        dets = f["raw_detections"]
        if dets:
            best = max(dets, key=lambda x: x["confidence"])
            norm_best = best["text"].upper().replace("-", "").replace(" ", "")
            if norm_best == "A42KRM":
                exact_max_conf += 1
                plate_confs.append(best["confidence"])
            spurious_counts.append(len(dets) - (1 if norm_best == "A42KRM" else 0))
        else:
            spurious_counts.append(0)

    return {
        "engine": data["engine"],
        "version": data["engine_version"],
        "init_latency_ms": data["init_latency_ms"],
        "candidates": candidates,
        "temporal_full_frames": {
            "total_frames": len(tf),
            "exact_match_joined_count": exact_joined,
            "exact_match_highest_conf_detection_count": exact_max_conf,
            "plate_conf_min": round(min(plate_confs), 6) if plate_confs else None,
            "plate_conf_max": round(max(plate_confs), 6) if plate_confs else None,
            "plate_conf_mean": round(sum(plate_confs) / len(plate_confs), 6) if plate_confs else None,
            "spurious_background_detections_per_frame": spurious_counts,
            "latency_mean_ms": round(sum(lats) / len(lats), 2),
            "latency_min_ms": min(lats),
            "latency_max_ms": max(lats),
        },
    }


def main() -> None:
    easy = json.loads((RES_DIR / "easyocr_results.json").read_text(encoding="utf-8"))
    paddle = json.loads((RES_DIR / "paddleocr_results.json").read_text(encoding="utf-8"))
    tess = json.loads((RES_DIR / "tesseract_results.json").read_text(encoding="utf-8"))

    summary = {
        "easyocr": summarize_neural_engine(easy),
        "paddleocr": summarize_neural_engine(paddle),
        "tesseract_by_psm": {},
    }

    for psm_key, entries in tess["results_by_psm"].items():
        summary["tesseract_by_psm"][psm_key] = [
            {
                "filename": e["filename"],
                "raw_joined_text": e["raw_joined_text"],
                "normalized_joined_text": e["eval_joined"]["normalized_text"],
                "exact_match_joined_norm": e["eval_joined"]["exact_match_normalized"],
                "levenshtein_joined_norm": e["eval_joined"]["levenshtein_normalized"],
                "cer_joined_norm": e["eval_joined"]["cer_normalized"],
                "mean_confidence": e["mean_confidence"],
                "latency_mean_ms": e["latency_ms"]["mean_ms"],
            }
            for e in entries
        ]

    out = RES_DIR / "summary_comparison.json"
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    for key in ["easyocr", "paddleocr"]:
        s = summary[key]
        print(f"\n=== {s['engine']} {s['version']} (init={s['init_latency_ms']} ms) ===")
        for c in s["candidates"]:
            print(
                f"  {c['filename']:23s} | {c['dimensions']:10s} | dets={c['raw_detections_count']} | "
                f"raw={c['raw_joined_text']!r:12s} | norm={c['normalized_joined_text']!r:9s} | "
                f"exact_j={str(c['exact_match_joined_norm']):5s} | lev={c['levenshtein_joined_norm']} | "
                f"CER={c['cer_joined_norm']:.4f} | prim={c['primary_detection_text']!r}({c['primary_detection_confidence']}) | "
                f"mean={c['latency_mean_ms']:6.2f}ms warm={c['latency_warm_mean_ms']:6.2f}ms"
            )
        tf = s["temporal_full_frames"]
        print(
            f"  Temporal 10 full frames: joined={tf['exact_match_joined_count']}/10, "
            f"max_conf_det={tf['exact_match_highest_conf_detection_count']}/10, "
            f"conf=[{tf['plate_conf_min']}, {tf['plate_conf_max']}] (mean={tf['plate_conf_mean']}), "
            f"spurious_bg={tf['spurious_background_detections_per_frame']}, "
            f"lat_mean={tf['latency_mean_ms']} ms"
        )

    print(f"\n=== {tess['engine']} ({tess['engine_version']}) ===")
    for psm_key, entries in summary["tesseract_by_psm"].items():
        print(f"  -- {psm_key} --")
        for e in entries:
            print(
                f"    {e['filename']:23s} | raw={e['raw_joined_text']!r:14s} | "
                f"norm={e['normalized_joined_text']!r:8s} | exact={str(e['exact_match_joined_norm']):5s} | "
                f"lev={e['levenshtein_joined_norm']} | CER={e['cer_joined_norm']:.4f} | "
                f"conf={e['mean_confidence']} | mean={e['latency_mean_ms']:6.2f}ms"
            )


if __name__ == "__main__":
    main()
