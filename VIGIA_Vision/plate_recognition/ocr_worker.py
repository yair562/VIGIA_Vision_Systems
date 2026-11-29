"""
VIGIA_Vision.plate_recognition.ocr_worker
=========================================
Subproceso persistente de inferencia OCR sobre CPU (PaddleOCR 3.x).

Se ejecuta bajo el intérprete aislado `.venv_paddleocr` para mantener
cero contención de VRAM con `YOLO26x` (`cuda:0`) y cero contaminación
de dependencias en `.venv_cuda`.

Protocolo IPC (stdin/stdout JSON Lines):
- Al iniciar carga `PP-OCRv5_mobile_det` + `en_PP-OCRv5_mobile_rec` desde la caché local
  y emite en stdout: `{"status": "READY", "init_ms": ...}`
- Por cada línea JSON en stdin `{"image_path": "..."}` o `{"image_b64": "..."}`:
  responde una línea JSON con `{"ok": true, "detections": [...], "elapsed_ms": ...}`.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List


def _configure_cache_env() -> Path:
    repo_root = Path(__file__).resolve().parents[2]
    model_dir = repo_root / "experiments" / "ocr_validation_04d2" / "models" / "paddleocr"
    os.environ["PADDLE_PDX_CACHE_HOME"] = str(model_dir)
    os.environ["PADDLEX_HOME"] = str(model_dir)
    os.environ["HF_HOME"] = str(model_dir / "hf_cache")
    os.environ["MODELSCOPE_CACHE"] = str(model_dir / "ms_cache")
    os.environ["FLAGS_use_mkldnn"] = "0"
    if (model_dir / "official_models" / "PP-OCRv5_mobile_det").exists():
        os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
    return model_dir


def _bbox_area(poly: Any) -> float:
    if poly is None or len(poly) == 0:
        return 0.0
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    return max(0.0, max(xs) - min(xs)) * max(0.0, max(ys) - min(ys))


def _extract_detections(predict_output: Any) -> List[Dict[str, Any]]:
    dets: List[Dict[str, Any]] = []
    for res in predict_output:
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
                    "bbox_area_px2": round(_bbox_area(pts), 2),
                }
            )
    return dets


def main() -> None:
    _configure_cache_env()
    t0 = time.perf_counter()
    cv2_mod = None
    np_mod = None
    try:
        import cv2 as _cv2
        import numpy as _np

        cv2_mod = _cv2
        np_mod = _np
    except Exception:
        cv2_mod = None
        np_mod = None

    try:
        from paddleocr import PaddleOCR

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
    except Exception as init_exc:
        sys.stdout.write(json.dumps({"status": "INIT_ERROR", "error": str(init_exc)}) + "\n")
        sys.stdout.flush()
        sys.exit(1)

    init_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    sys.stdout.write(
        json.dumps(
            {
                "status": "READY",
                "init_ms": init_ms,
                "in_memory_decode": bool(cv2_mod is not None and np_mod is not None),
            }
        )
        + "\n"
    )
    sys.stdout.flush()

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as parse_exc:
            sys.stdout.write(json.dumps({"ok": False, "error": f"INVALID_JSON: {parse_exc}"}) + "\n")
            sys.stdout.flush()
            continue

        if req.get("cmd") == "quit":
            sys.stdout.write(json.dumps({"ok": True, "status": "BYE"}) + "\n")
            sys.stdout.flush()
            break

        img_path = req.get("image_path")
        img_b64 = req.get("image_b64")
        temp_file: Path | None = None

        try:
            t_req = time.perf_counter()
            target_input: Any
            used_memory = False
            if img_b64:
                raw_bytes = base64.b64decode(img_b64)
                if cv2_mod is not None and np_mod is not None:
                    arr = np_mod.frombuffer(raw_bytes, dtype=np_mod.uint8)
                    decoded = cv2_mod.imdecode(arr, cv2_mod.IMREAD_COLOR)
                    if decoded is None or decoded.size == 0:
                        raise ValueError("No se pudo decodificar image_b64 en memoria.")
                    target_input = decoded
                    used_memory = True
                else:
                    fd, tmp_name = tempfile.mkstemp(suffix=".jpg", prefix="vigia_ocr_")
                    os.close(fd)
                    temp_file = Path(tmp_name)
                    temp_file.write_bytes(raw_bytes)
                    target_input = str(temp_file)
            elif img_path:
                target_input = str(img_path)
            else:
                raise ValueError("Se requiere 'image_path' o 'image_b64'.")

            raw_res = list(ocr.predict(target_input))
            dets = _extract_detections(raw_res)
            elapsed_ms = round((time.perf_counter() - t_req) * 1000.0, 2)
            sys.stdout.write(
                json.dumps(
                    {
                        "ok": True,
                        "detections": dets,
                        "elapsed_ms": elapsed_ms,
                        "in_memory": used_memory,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            sys.stdout.flush()
        except Exception as pred_exc:
            sys.stdout.write(
                json.dumps(
                    {
                        "ok": False,
                        "error": str(pred_exc),
                        "detections": [],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            sys.stdout.flush()
        finally:
            if temp_file is not None:
                try:
                    temp_file.unlink(missing_ok=True)
                except Exception:
                    pass


if __name__ == "__main__":
    main()
