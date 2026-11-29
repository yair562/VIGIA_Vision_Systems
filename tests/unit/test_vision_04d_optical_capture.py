"""
Pruebas unitarias para VISION-04D:
- ``CaptureProfile`` y ``load_capture_profile_from_env``.
- ``negotiate_opencv_capture`` (match exacto, downgrade de driver, fallback explícito).
- ``OpenCVCaptureSource`` con ``capture_profile``.
- ``scripts.optical_diagnostics`` (calidad óptica y dimensiones reales de placa GT).
- Integridad del esquema ``benchmarks/anpr_gt_v1``.
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from scripts.optical_diagnostics import compute_real_plate_metrics, measure_frame_optical_quality
from VIGIA_Vision.capture.optical_config import (
    CaptureProfile,
    load_capture_profile_from_env,
    negotiate_opencv_capture,
)
from VIGIA_Vision.capture.sources import OpenCVCaptureSource


class _FakeVideoCapture:
    def __init__(self, max_w: int = 1280, max_h: int = 720, fail_initial_zero: bool = False) -> None:
        self._max_w = max_w
        self._max_h = max_h
        self._fail_initial_zero = fail_initial_zero
        self._props = {
            cv2.CAP_PROP_FRAME_WIDTH: 640,
            cv2.CAP_PROP_FRAME_HEIGHT: 480,
            cv2.CAP_PROP_FPS: 30.0,
            cv2.CAP_PROP_FOURCC: float(cv2.VideoWriter_fourcc(*"MJPG")),
        }

    def isOpened(self) -> bool:
        return True

    def set(self, prop_id: int, value: float) -> bool:
        if prop_id == cv2.CAP_PROP_FRAME_WIDTH:
            if self._fail_initial_zero and int(value) > self._max_w:
                self._props[prop_id] = 0
            else:
                self._props[prop_id] = min(int(value), self._max_w)
        elif prop_id == cv2.CAP_PROP_FRAME_HEIGHT:
            if self._fail_initial_zero and int(value) > self._max_h:
                self._props[prop_id] = 0
            else:
                self._props[prop_id] = min(int(value), self._max_h)
        else:
            self._props[prop_id] = value
        return True

    def get(self, prop_id: int) -> float:
        return float(self._props.get(prop_id, 0.0))

    def read(self):
        w = int(self._props[cv2.CAP_PROP_FRAME_WIDTH])
        h = int(self._props[cv2.CAP_PROP_FRAME_HEIGHT])
        return True, np.zeros((h, w, 3), dtype=np.uint8)

    def release(self) -> None:
        pass


class TestOpticalCaptureConfig(unittest.TestCase):
    def test_profile_validation_and_env_override(self) -> None:
        with self.assertRaises(ValueError):
            CaptureProfile(target_width=0, target_height=720)
        with self.assertRaises(ValueError):
            CaptureProfile(preferred_fourcc="INVALID")

        with patch.dict(
            os.environ,
            {
                "VIGIA_CAPTURE_WIDTH": "1920",
                "VIGIA_CAPTURE_HEIGHT": "1080",
                "VIGIA_CAPTURE_CAM_ENTRADA_WIDTH": "1280",
                "VIGIA_CAPTURE_CAM_ENTRADA_HEIGHT": "720",
                "VIGIA_CAPTURE_CAM_ENTRADA_FPS": "30",
            },
            clear=False,
        ):
            p_cam = load_capture_profile_from_env("CAM-ENTRADA")
            self.assertEqual((p_cam.target_width, p_cam.target_height, p_cam.target_fps), (1280, 720, 30.0))
            p_other = load_capture_profile_from_env("CAM-SALIDA")
            self.assertEqual((p_other.target_width, p_other.target_height), (1920, 1080))

    def test_negotiate_exact_match_and_driver_downgrade_and_explicit_fallback(self) -> None:
        cap_720 = _FakeVideoCapture(max_w=1280, max_h=720)
        res_exact = negotiate_opencv_capture(cap_720, CaptureProfile(target_width=1280, target_height=720))
        self.assertTrue(res_exact.negotiation_ok)
        self.assertFalse(res_exact.fallback_applied)
        self.assertEqual((res_exact.effective_width, res_exact.effective_height), (1280, 720))

        res_down = negotiate_opencv_capture(cap_720, CaptureProfile(target_width=1920, target_height=1080))
        self.assertTrue(res_down.negotiation_ok)
        self.assertTrue(res_down.fallback_applied)
        self.assertIn("DRIVER_DOWNGRADE", res_down.fallback_reason or "")
        self.assertEqual((res_down.effective_width, res_down.effective_height), (1280, 720))

        cap_zero = _FakeVideoCapture(max_w=1280, max_h=720, fail_initial_zero=True)
        res_fb = negotiate_opencv_capture(cap_zero, CaptureProfile(target_width=1920, target_height=1080))
        self.assertTrue(res_fb.negotiation_ok)
        self.assertTrue(res_fb.fallback_applied)
        self.assertIn("EXPLICIT_FALLBACK", res_fb.fallback_reason or "")
        self.assertEqual((res_fb.effective_width, res_fb.effective_height), (1280, 720))

    def test_opencv_capture_source_records_effective_params(self) -> None:
        cap = _FakeVideoCapture(max_w=1280, max_h=720)
        src = OpenCVCaptureSource(
            "usb://0",
            capture_factory=lambda _uri: cap,
            capture_profile=CaptureProfile(target_width=1280, target_height=720),
            codigo_camara="CAM-ENTRADA",
        )
        self.assertTrue(src.open())
        self.assertIsNotNone(src.effective_capture_params)
        self.assertEqual(src.effective_capture_params.resolution_str, "1280x720")
        src.release()


class TestOpticalDiagnosticsAndGT(unittest.TestCase):
    def test_measure_frame_optical_quality_and_real_plate_metrics(self) -> None:
        blur_img = np.full((720, 1280, 3), 120, dtype=np.uint8)
        q_blur = measure_frame_optical_quality(blur_img)
        self.assertEqual((q_blur["width"], q_blur["height"]), (1280, 720))
        self.assertTrue(q_blur["is_severe_blur"])

        sharp_img = np.zeros((720, 1280, 3), dtype=np.uint8)
        cv2.putText(sharp_img, "VIGIA-123", (200, 360), cv2.FONT_HERSHEY_SIMPLEX, 2.5, (255, 255, 255), 4)
        q_sharp = measure_frame_optical_quality(sharp_img)
        self.assertFalse(q_sharp["is_severe_blur"])
        self.assertGreater(q_sharp["contrast_std"], 10.0)

        plate_metrics = compute_real_plate_metrics(
            [{"plate_bbox_xyxy": [100, 200, 240, 270], "legibility": "READABLE"}],
            image_width=1280,
            image_height=720,
        )
        self.assertEqual(len(plate_metrics), 1)
        self.assertEqual(plate_metrics[0]["plate_width_px"], 140.0)
        self.assertEqual(plate_metrics[0]["plate_height_px"], 70.0)
        self.assertEqual(plate_metrics[0]["legibility"], "READABLE")

    def test_anpr_gt_v1_schema_and_manifest_exist(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        schema_path = repo_root / "benchmarks" / "anpr_gt_v1" / "schema_anpr_gt_v1.json"
        manifest_path = repo_root / "benchmarks" / "anpr_gt_v1" / "anpr_gt_manifest_v1.json"
        self.assertTrue(schema_path.is_file())
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema_version"], "anpr_gt_v1")
        self.assertEqual(
            manifest["legibility_categories"],
            ["READABLE", "PARTIALLY_READABLE", "UNREADABLE", "NOT_VISIBLE"],
        )


if __name__ == "__main__":
    unittest.main()
