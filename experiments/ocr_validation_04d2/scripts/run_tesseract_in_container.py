"""
VISION-04D.2 — Controlled Isolated OCR Validation: Tesseract (inside read-only container)
Runs Tesseract CLI directly on the 4 approved image candidates mounted read-only at /data.
No image transformations are applied. Preserves exact raw CLI stdout and TSV confidences.
Evaluates default PSM 3 as primary mode, plus PSM 6 (uniform text block) and PSM 7 (single text line)
for cropped plate diagnostics.
"""

from __future__ import annotations

import csv
import io
import json
import platform
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from ocr_metrics import (
    GT_PLATE_RAW,
    GT_STATE_THEME,
    GT_VEHICLE_ID,
    evaluate_prediction,
)

DATA_DIR = Path("/data")
OUT_PATH = Path("/results/tesseract_results.json")

APPROVED_CANDIDATES = [
    ("candidate_01.jpg", "Original-looking plate", (134, 93, 3)),
    ("candidate_01_adapt.jpg", "Adaptive black-and-white plate", (134, 93, 1)),
    ("vehicle_crop_00.jpg", "Vehicle crop", (495, 374, 3)),
    ("vehicle_lower_crop.jpg", "Lower vehicle crop", (495, 187, 3)),
]

PSM_MODES = [
    (3, "Default fully automatic page segmentation (PSM 3)"),
    (6, "Single uniform block of text (PSM 6)"),
    (7, "Single text line (PSM 7)"),
    (8, "Single word (PSM 8)"),
    (11, "Sparse text without OSD (PSM 11)"),
]

NUM_TIMED_RUNS = 3


def run_tesseract_once(img_path: Path, psm: int) -> tuple[str, list[dict[str, Any]], float]:
    t0 = time.perf_counter()
    # Run TSV output to get both exact recognized words and per-word confidences in one pass
    proc = subprocess.run(
        ["tesseract", str(img_path), "stdout", "-l", "eng", "--psm", str(psm), "tsv"],
        capture_output=True,
        text=True,
        check=False,
    )
    dt_ms = (time.perf_counter() - t0) * 1000.0

    # Also capture exact plain stdout (untimed or separately verified)
    proc_txt = subprocess.run(
        ["tesseract", str(img_path), "stdout", "-l", "eng", "--psm", str(psm)],
        capture_output=True,
        text=True,
        check=False,
    )
    raw_stdout = proc_txt.stdout.strip()

    tokens: list[dict[str, Any]] = []
    if proc.returncode == 0 and proc.stdout:
        reader = csv.DictReader(io.StringIO(proc.stdout), delimiter="\t")
        for row in reader:
            txt = (row.get("text") or "").strip()
            conf_str = row.get("conf", "-1")
            try:
                conf = float(conf_str)
            except ValueError:
                conf = -1.0
            if txt and conf >= 0.0:
                tokens.append(
                    {
                        "text": txt,
                        "confidence": round(conf / 100.0, 6),  # normalize 0-100 to 0.0-1.0 for cross-engine comparison
                        "confidence_raw_pct": round(conf, 2),
                        "bbox": {
                            "left": int(row.get("left", 0)),
                            "top": int(row.get("top", 0)),
                            "width": int(row.get("width", 0)),
                            "height": int(row.get("height", 0)),
                        },
                    }
                )
    return raw_stdout, tokens, round(dt_ms, 2)


def main() -> None:
    ver_out = subprocess.check_output(["tesseract", "--version"], text=True, stderr=subprocess.STDOUT)
    version_line = ver_out.splitlines()[0].strip() if ver_out else "unknown"
    print(f"[Tesseract] Version: {version_line}")

    results_by_psm: dict[str, list[dict[str, Any]]] = {}

    for psm, psm_desc in PSM_MODES:
        print(f"\n[Tesseract] === {psm_desc} ===")
        psm_entries = []
        for fname, role, (w, h, c) in APPROVED_CANDIDATES:
            img_path = DATA_DIR / fname
            latencies_ms: list[float] = []
            raw_runs: list[str] = []
            tokens_first: list[dict[str, Any]] = []
            for r_idx in range(NUM_TIMED_RUNS):
                raw_out, tokens, dt_ms = run_tesseract_once(img_path, psm)
                latencies_ms.append(dt_ms)
                raw_runs.append(raw_out)
                if r_idx == 0:
                    tokens_first = tokens

            raw_text = raw_runs[0]
            deterministic = all(r == raw_text for r in raw_runs[1:])
            mean_conf = (
                round(sum(t["confidence"] for t in tokens_first) / len(tokens_first), 6)
                if tokens_first
                else None
            )
            ev = evaluate_prediction(raw_text, GT_PLATE_RAW)
            entry = {
                "filename": fname,
                "role": role,
                "psm": psm,
                "psm_description": psm_desc,
                "dimensions": {"width_px": w, "height_px": h, "channels": c},
                "runs": NUM_TIMED_RUNS,
                "deterministic_across_runs": deterministic,
                "latency_ms": {
                    "runs": latencies_ms,
                    "first_run_ms": latencies_ms[0],
                    "mean_ms": round(sum(latencies_ms) / len(latencies_ms), 2),
                    "min_ms": min(latencies_ms),
                    "max_ms": max(latencies_ms),
                },
                "raw_tokens": tokens_first,
                "raw_joined_text": raw_text,
                "mean_confidence": mean_conf,
                "eval_joined": ev,
            }
            psm_entries.append(entry)
            print(
                f"  {fname:24s} -> raw={raw_text!r} (norm={ev['normalized_text']!r}, "
                f"exact={ev['exact_match_normalized']}, CER={ev['cer_normalized']}, "
                f"conf={mean_conf}, mean_lat={entry['latency_ms']['mean_ms']} ms)"
            )
        results_by_psm[f"psm_{psm}"] = psm_entries

    # Secondary temporal consistency check with best PSM (PSM 3 on full 1280x720 frames)
    meta = json.loads((DATA_DIR / "capture_metadata.json").read_text(encoding="utf-8"))
    temporal_results = []
    print("\n[Tesseract] Secondary consistency check on 10 full frames (PSM 3)...")
    for item in meta:
        fname = Path(item["filename"]).name
        raw_out, tokens, dt_ms = run_tesseract_once(DATA_DIR / fname, 3)
        ev = evaluate_prediction(raw_out, GT_PLATE_RAW)
        mean_conf = (
            round(sum(t["confidence"] for t in tokens) / len(tokens), 6) if tokens else None
        )
        temporal_results.append(
            {
                "frame_index": item["index"],
                "sequence": int(item["sequence"]),
                "filename": fname,
                "latency_ms": dt_ms,
                "raw_joined_text": raw_out,
                "mean_confidence": mean_conf,
                "eval_joined": ev,
            }
        )
        print(
            f"  frame_{item['index']:02d} (seq {item['sequence']}): raw={raw_out!r} "
            f"(exact={ev['exact_match_normalized']}, CER={ev['cer_normalized']}, {dt_ms} ms)"
        )

    payload = {
        "engine": "Tesseract OCR",
        "engine_version": version_line,
        "engine_version_full": ver_out.strip(),
        "backend": {
            "isolation": "ephemeral Alpine 3.21 Docker container (read-only /data mount)",
            "python_version": platform.python_version(),
            "language": "eng",
            "device": "cpu",
        },
        "ground_truth": {
            "vehicle_id": GT_VEHICLE_ID,
            "state_theme": GT_STATE_THEME,
            "plate_raw": GT_PLATE_RAW,
        },
        "results_by_psm": results_by_psm,
        "temporal_full_frames_consistency_psm3": temporal_results,
    }

    OUT_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print("\n[Tesseract] Saved results to:", OUT_PATH)


if __name__ == "__main__":
    main()
