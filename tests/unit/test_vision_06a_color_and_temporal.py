"""
Pruebas unitarias VISION-06A — Bloques A5 (Motor Cromático Multi-Región CIELAB /
CIEDE2000 / HEX) y A6 (Integración Real de FSM Temporal, Caché Condicional y
Optimización EXP-10 en Escenas Vacías).
"""

from __future__ import annotations

import re
import unittest
from uuid import uuid4

import numpy as np

from VIGIA_Core.domain.vision_result import VisionStatus
from VIGIA_Vision.capture.sources import IFrameCaptureSource
from VIGIA_Vision.config.engine_settings import VisionEngineSettings
from VIGIA_Vision.config.topology_validator import (
    AreaConfigDTO,
    CameraConfigDTO,
    TopologyValidator,
)
from VIGIA_Vision.detection.color_classifier import (
    ColorClassificationStatus,
    VehicleColor,
    VehicleColorClassifier,
    VehicleColorConfig,
)
from VIGIA_Vision.detection.models import BoundingBox, CaptureReadResult, RawVehicleDetection
from VIGIA_Vision.detection.multipatch_color import (
    compute_delta_e_ciede2000,
    lab_to_rgb_hex,
)
from VIGIA_Vision.detection.yolo_detector import YoloDetectorConfig, YoloVehicleDetector
from VIGIA_Vision.plate_recognition.plate_consensus import (
    PlateConsensusConfig,
    PlateConsensusTracker,
    PlateObservationStage,
)
from VIGIA_Vision.plate_recognition.recognizer import (
    CallablePlateRecognizer,
    PlateRecognitionResult,
)
from VIGIA_Vision.runtime.coordinator import VisionEngineCoordinator
from VIGIA_Vision.runtime.temporal_state import TemporalDetectionStatus

_HEX_RE = re.compile(r"^#[0-9A-F]{6}$")


def _make_vehicle_scene(
    body_bgr: tuple[int, int, int],
    *,
    bg_bgr: tuple[int, int, int] = (128, 128, 128),
    add_windshield: bool = True,
    add_taillights: bool = False,
    add_rider_top_bgr: tuple[int, int, int] | None = None,
    add_plate: bool = True,
) -> tuple[np.ndarray, BoundingBox]:
    frame = np.full((360, 480, 3), bg_bgr, dtype=np.uint8)
    bbox = BoundingBox(100, 60, 380, 300)
    x1, y1, x2, y2 = bbox.x_min, bbox.y_min, bbox.x_max, bbox.y_max
    bh = y2 - y1
    bw = x2 - x1

    # Carrocería base
    frame[y1:y2, x1:x2] = body_bgr

    # Parabrisas oscuro en tercio superior
    if add_windshield:
        frame[y1 + int(bh * 0.12) : y1 + int(bh * 0.34), x1 + int(bw * 0.18) : x1 + int(bw * 0.82)] = (35, 38, 42)

    # Neumáticos inferiores
    frame[y1 + int(bh * 0.84) : y2, x1 + int(bw * 0.08) : x1 + int(bw * 0.28)] = (18, 18, 18)
    frame[y1 + int(bh * 0.84) : y2, x1 + int(bw * 0.72) : x1 + int(bw * 0.92)] = (18, 18, 18)

    # Calaveras traseras rojo intenso en extremos laterales
    if add_taillights:
        frame[y1 + int(bh * 0.42) : y1 + int(bh * 0.58), x1 + int(bw * 0.06) : x1 + int(bw * 0.22)] = (15, 18, 225)
        frame[y1 + int(bh * 0.42) : y1 + int(bh * 0.58), x1 + int(bw * 0.78) : x1 + int(bw * 0.94)] = (15, 18, 225)

    # Chamarra / casco colorido de motociclista en mitad superior (y < 0.46)
    if add_rider_top_bgr is not None:
        frame[y1 : y1 + int(bh * 0.45), x1 + int(bw * 0.15) : x1 + int(bw * 0.85)] = add_rider_top_bgr

    # Placa blanca con texto oscuro en centro inferior
    if add_plate:
        py1, py2 = y1 + int(bh * 0.66), y1 + int(bh * 0.78)
        px1, px2 = x1 + int(bw * 0.38), x1 + int(bw * 0.62)
        frame[py1:py2, px1:px2] = (242, 242, 242)
        for stripe in range(px1 + 4, px2 - 4, 8):
            frame[py1 + 4 : py2 - 4, stripe : stripe + 3] = (20, 20, 20)

    return frame, bbox


class TestA5MultipatchColorEngine(unittest.TestCase):
    """Valida extracción multi-región CIELAB, CIEDE2000, HEX exacto y exclusiones."""

    def setUp(self) -> None:
        self.clf = VehicleColorClassifier(VehicleColorConfig(engine_mode="multipatch_cielab"))

    def test_ciede2000_identity_symmetry_and_lab_hex_conversion(self) -> None:
        lab_red = (45.0, 60.0, 35.0)
        lab_blue = (35.0, 10.0, -48.0)
        self.assertAlmostEqual(compute_delta_e_ciede2000(lab_red, lab_red), 0.0, places=5)
        self.assertAlmostEqual(
            compute_delta_e_ciede2000(lab_red, lab_blue),
            compute_delta_e_ciede2000(lab_blue, lab_red),
            places=5,
        )
        rgb, hex_str = lab_to_rgb_hex(lab_red)
        self.assertRegex(hex_str, _HEX_RE)
        self.assertGreater(rgb[0], rgb[1] + 80)  # Rojo real, jamás cian!
        self.assertGreater(rgb[0], rgb[2] + 80)

    def test_core_vehicle_colors_and_red_no_hue_circular_bug(self) -> None:
        # (Nombre esperado, BGR de pintura)
        cases = [
            (VehicleColor.BLACK, (28, 28, 30)),
            (VehicleColor.WHITE, (236, 236, 238)),
            (VehicleColor.RED, (30, 32, 196)),
            (VehicleColor.BLUE, (186, 82, 28)),
            (VehicleColor.GRAY, (112, 112, 114)),
            (VehicleColor.SILVER, (182, 184, 186)),
            (VehicleColor.GREEN, (45, 138, 42)),
            (VehicleColor.YELLOW, (30, 210, 228)),
            (VehicleColor.ORANGE, (24, 118, 224)),
        ]
        for expected_color, bgr in cases:
            with self.subTest(expected=expected_color.value):
                frame, bbox = _make_vehicle_scene(bgr)
                res = self.clf.classify(frame, bbox, vehicle_class="AUTOMOVIL", perspective="FRONTAL")
                self.assertEqual(res.predominant_color, expected_color, f"Got {res.predominant_color} ({res.color_hex})")
                self.assertIsNotNone(res.color_hex)
                self.assertRegex(res.color_hex, _HEX_RE)
                self.assertGreaterEqual(res.confidence, 0.45)
                self.assertLessEqual(res.confidence, 0.95)
                self.assertGreaterEqual(res.regions_sampled, 2)
                if expected_color == VehicleColor.RED:
                    rgb = res.dominant_rgb
                    self.assertIsNotNone(rgb)
                    self.assertGreater(rgb[0], 140)
                    self.assertLess(rgb[1], 70)
                    self.assertLess(rgb[2], 70)

    def test_rear_car_with_red_taillights_does_not_corrupt_white_or_blue_body(self) -> None:
        # Auto blanco trasero con calaveras rojas brillantes
        frame_w, bbox_w = _make_vehicle_scene((234, 234, 236), add_taillights=True)
        res_w = self.clf.classify(frame_w, bbox_w, vehicle_class="AUTOMOVIL", perspective="TRASERA")
        self.assertEqual(res_w.predominant_color, VehicleColor.WHITE)

        # Auto azul trasero con calaveras rojas brillantes
        frame_b, bbox_b = _make_vehicle_scene((180, 78, 24), add_taillights=True)
        res_b = self.clf.classify(frame_b, bbox_b, vehicle_class="AUTOMOVIL", perspective="TRASERA")
        self.assertEqual(res_b.predominant_color, VehicleColor.BLUE)

        # Auto ROJO trasero: el filtro de calaveras NO debe borrar la carrocería roja!
        frame_r, bbox_r = _make_vehicle_scene((28, 30, 192), add_taillights=True)
        res_r = self.clf.classify(frame_r, bbox_r, vehicle_class="AUTOMOVIL", perspective="TRASERA")
        self.assertEqual(res_r.predominant_color, VehicleColor.RED)
        self.assertIsNotNone(res_r.color_hex)

    def test_motorcycle_excludes_rider_bright_jacket_and_reads_bike_body(self) -> None:
        # Motocicleta azul con conductor usando chamarra amarillo fluorescente arriba (y < 0.45)
        frame, bbox = _make_vehicle_scene(
            body_bgr=(175, 76, 26),
            add_windshield=False,
            add_rider_top_bgr=(20, 225, 240),
        )
        res = self.clf.classify(frame, bbox, vehicle_class="MOTOCICLETA", perspective="TRASERA")
        self.assertEqual(res.predominant_color, VehicleColor.BLUE)
        self.assertNotEqual(res.predominant_color, VehicleColor.YELLOW)

    def test_critical_low_light_and_severe_glare_return_unknown(self) -> None:
        dark_frame = np.full((360, 480, 3), 6, dtype=np.uint8)
        bbox = BoundingBox(100, 60, 380, 300)
        res_dark = self.clf.classify(dark_frame, bbox, vehicle_class="AUTOMOVIL")
        self.assertEqual(res_dark.predominant_color, VehicleColor.UNKNOWN)
        self.assertEqual(res_dark.status, ColorClassificationStatus.LOW_ILLUMINATION)
        self.assertIsNone(res_dark.color_hex)

        glare_frame = np.full((360, 480, 3), 255, dtype=np.uint8)
        res_glare = self.clf.classify(glare_frame, bbox, vehicle_class="AUTOMOVIL")
        self.assertEqual(res_glare.predominant_color, VehicleColor.UNKNOWN)
        self.assertEqual(res_glare.status, ColorClassificationStatus.OVEREXPOSED_GLARE)
        self.assertIsNone(res_glare.color_hex)

    def test_shadowed_and_moderate_low_light_red_vehicle_remains_classified(self) -> None:
        # Vehículo rojo en iluminación tenue moderada (V ~ 85) con sombra lateral
        frame, bbox = _make_vehicle_scene((16, 18, 92), bg_bgr=(52, 52, 52))
        res = self.clf.classify(frame, bbox, vehicle_class="AUTOMOVIL")
        self.assertEqual(res.predominant_color, VehicleColor.RED)
        self.assertIsNotNone(res.color_hex)


class _SequenceSource(IFrameCaptureSource):
    def __init__(self, items):
        self._items = list(items)
        self._idx = 0
        self._opened = False

    def open(self) -> bool:
        self._opened = True
        return True

    def is_opened(self) -> bool:
        return self._opened

    def read_frame(self) -> CaptureReadResult:
        if self._idx < len(self._items):
            item = self._items[self._idx]
            self._idx += 1
            return item
        return CaptureReadResult(ok=False, error_reason="EOF")

    def release(self) -> None:
        self._opened = False


class _StubTopoRepo:
    def __init__(self):
        c1, c2 = uuid4(), uuid4()
        self.cams = [
            CameraConfigDTO(c1, "CAM-ENTRADA", "Entrada", "push://in", True, perspectiva="FRONTAL", carril="CARRIL-1"),
            CameraConfigDTO(c2, "CAM-SALIDA", "Salida", "push://out", True, perspectiva="TRASERA", carril="CARRIL-2"),
        ]
        self.areas = [
            AreaConfigDTO(uuid4(), c1, "AREA-IN", "Area In", "ENTRADA", 0.0, 0.0, 1.0, 1.0, True),
            AreaConfigDTO(uuid4(), c2, "AREA-OUT", "Area Out", "SALIDA", 0.0, 0.0, 1.0, 1.0, True),
        ]

    def get_cameras(self):
        return self.cams

    def get_areas(self):
        return self.areas


class _CountingColorClassifier:
    def __init__(self):
        self.calls = 0
        self._inner = VehicleColorClassifier(VehicleColorConfig(engine_mode="multipatch_cielab"))
        self.config = self._inner.config

    def classify(self, frame, bbox, vehicle_class=None, detection_confidence=None, **kwargs):
        self.calls += 1
        return self._inner.classify(frame, bbox, vehicle_class=vehicle_class, detection_confidence=detection_confidence, **kwargs)


class _SpyDetectionRepo:
    def __init__(self):
        self.dtos = []

    def persist_detection(self, dto):
        self.dtos.append(dto)
        return uuid4()


class TestA6TemporalIntegrationAndExp10Stride(unittest.TestCase):
    """Valida integración de CameraTemporalStateTracker, caché de color, consenso OCR y EXP-10 stride."""

    def test_coordinator_temporal_fsm_color_cache_consensus_and_persist_respect(self) -> None:
        frame_car, bbox = _make_vehicle_scene((28, 30, 196))
        empty_frame = np.full((360, 480, 3), 120, dtype=np.uint8)

        seq_items = [
            CaptureReadResult(ok=True, frame=frame_car, frame_sequence=1),
            CaptureReadResult(ok=True, frame=frame_car, frame_sequence=2),
            CaptureReadResult(ok=True, frame=frame_car, frame_sequence=3),
            CaptureReadResult(ok=False, error_reason="CAMERA_DISCONNECTED", frame_sequence=4),
            CaptureReadResult(ok=True, frame=empty_frame, frame_sequence=5),
        ]
        det_sequence = [
            [RawVehicleDetection(bbox=bbox, confidence=0.92, raw_label="car")],
            [RawVehicleDetection(bbox=bbox, confidence=0.93, raw_label="car")],
            [RawVehicleDetection(bbox=bbox, confidence=0.91, raw_label="car")],
            [],
        ]
        det_idx = [0]

        class _SeqDetector:
            def detect(self, _frame):
                i = det_idx[0]
                det_idx[0] += 1
                return det_sequence[i] if i < len(det_sequence) else []

        ocr_reads = [
            PlateRecognitionResult(True, "RKB-381-B", "RKB381B", 0.78),  # Frame 1 -> CANDIDATE
            PlateRecognitionResult(True, "RKB-381-B", "RKB381B", 0.81),  # Frame 2 -> CONFIRMED
            PlateRecognitionResult(True, "RKB-381-B", "RKB381B", 0.82),  # Frame 3 -> CONFIRMED (cached)
        ]
        ocr_i = [0]

        def _ocr_fn(_frame, _bbox):
            r = ocr_reads[ocr_i[0]]
            ocr_i[0] += 1
            return r

        color_clf = _CountingColorClassifier()
        det_repo = _SpyDetectionRepo()
        coord = VisionEngineCoordinator(
            topology_validator=TopologyValidator(_StubTopoRepo()),
            settings=VisionEngineSettings(save_annotated_evidence=False),
            detector=_SeqDetector(),
            detection_repository=det_repo,
            sources={
                "CAM-ENTRADA": _SequenceSource([]),
                "CAM-SALIDA": _SequenceSource(seq_items),
            },
            color_classifier=color_clf,
            plate_recognizer=CallablePlateRecognizer(_ocr_fn),
            plate_consensus_tracker=PlateConsensusTracker(
                PlateConsensusConfig(min_confirm_reads=2, fast_confirm_confidence=0.92)
            ),
        )
        coord.initialize(open_sources=True)
        try:
            # Frame 1 (cámara TRASERA CAM-SALIDA): CANDIDATE temporal + CANDIDATE OCR (no dispara PLATE_READ ni persiste)
            e1 = coord.process_camera_step("CAM-SALIDA", persist_as_new_event=None)
            self.assertEqual(e1.temporal_snapshot.detection_status, TemporalDetectionStatus.VEHICLE_CANDIDATE)
            self.assertEqual(e1.ocr_stage, PlateObservationStage.PLATE_CANDIDATE.value)
            self.assertEqual(e1.vision_result.status, VisionStatus.VEHICLE_DETECTED_PLATE_UNREADABLE)
            self.assertEqual(color_clf.calls, 1)
            self.assertEqual(len(det_repo.dtos), 0)

            # Frame 2: VEHICLE_PRESENT + PLATE_CONFIRMED -> persiste 1 vez con campos V006 y usa caché de color!
            e2 = coord.process_camera_step("CAM-SALIDA", persist_as_new_event=None)
            self.assertEqual(e2.temporal_snapshot.detection_status, TemporalDetectionStatus.VEHICLE_PRESENT)
            self.assertEqual(e2.ocr_stage, PlateObservationStage.PLATE_CONFIRMED.value)
            self.assertEqual(e2.vision_result.status, VisionStatus.VEHICLE_DETECTED_PLATE_READ)
            self.assertEqual(e2.vision_result.plate_text, "RKB381B")
            self.assertIsNotNone(e2.vision_result.vehicle_color_hex)
            self.assertEqual(color_clf.calls, 1)  # Cache hit!
            self.assertEqual(len(det_repo.dtos), 1)
            self.assertEqual(det_repo.dtos[0].color_hex, e2.vision_result.vehicle_color_hex)
            self.assertEqual(det_repo.dtos[0].ocr_estado, "PLATE_CONFIRMED")
            self.assertEqual(det_repo.dtos[0].perspectiva, "TRASERA")

            # Frame 3: persist_as_new_event=False respetado estrictamente (sin override)
            e3 = coord.process_camera_step("CAM-SALIDA", persist_as_new_event=False)
            self.assertEqual(e3.vision_result.status, VisionStatus.VEHICLE_DETECTED_PLATE_READ)
            self.assertEqual(len(det_repo.dtos), 1)  # Sigue en 1!
            self.assertEqual(color_clf.calls, 1)     # Sigue reutilizando caché!

            # Frame 4: CAMERA_ERROR limpia estado temporal y caché de la cámara
            e4 = coord.process_camera_step("CAM-SALIDA")
            self.assertEqual(e4.vision_result.status, VisionStatus.CAMERA_ERROR)
            snap_after_err = coord.temporal_tracker.get_snapshot("CAM-SALIDA")
            self.assertEqual(snap_after_err.detection_status, TemporalDetectionStatus.NO_VEHICLE_DETECTED)

            metrics = coord.get_operational_metrics()
            self.assertTrue(metrics["temporal_fsm_integrated"])
            self.assertGreaterEqual(metrics["color_classifier"]["cache_hits"], 2)
        finally:
            coord.shutdown()

    def test_exp10_empty_scene_stride_skips_redundant_384_pass_while_keeping_weak_recovery(self) -> None:
        class _FakeBox:
            def __init__(self, xyxy, conf, cls_id):
                self.xyxy = np.array([xyxy], dtype=np.float32)
                self.conf = np.array([conf], dtype=np.float32)
                self.cls = np.array([cls_id], dtype=np.float32)

        class _FakeResult:
            def __init__(self, boxes):
                self.boxes = boxes

        class _MockMultiscaleModel:
            supports_multiscale_aux = True

            def __init__(self):
                self.predict_calls = []
                self.next_primary_boxes = []

            def predict(self, **kwargs):
                imgsz = kwargs.get("imgsz")
                self.predict_calls.append(imgsz)
                if imgsz == 640:
                    return [_FakeResult(self.next_primary_boxes)]
                return [_FakeResult([])]

        mock_model = _MockMultiscaleModel()
        detector = YoloVehicleDetector(
            config=YoloDetectorConfig(
                model_path="yolo26x.pt",
                device="cpu",
                imgsz=640,
                nms=False,
                confidence_threshold=0.25,
                frontal_aux_enabled=True,
                frontal_aux_imgsz=384,
                frontal_aux_trigger_confidence=0.70,
                frontal_aux_empty_stride=5,
            ),
            model_factory=lambda _p: mock_model,
        )
        frame = np.zeros((240, 320, 3), dtype=np.uint8)

        # 6 frames vacíos consecutivos:
        # Frame 1 -> dispara aux (384), Frames 2..5 -> omiten aux, Frame 6 -> sonda periódica (384)
        for _ in range(6):
            detector.detect(frame, camera_code="CAM-ENTRADA")

        status = detector.get_runtime_status()
        self.assertEqual(status["inference_metrics"]["frontal_aux_triggers"], 2)
        self.assertEqual(status["inference_metrics"]["frontal_aux_skipped_empty"], 4)

        # Ante un candidato débil (0.45 < 0.70), la sonda auxiliar se dispara INMEDIATAMENTE sin esperar stride
        mock_model.next_primary_boxes = [_FakeBox([50, 50, 180, 180], 0.45, 2)]
        detector.detect(frame, camera_code="CAM-ENTRADA")
        status2 = detector.get_runtime_status()
        self.assertEqual(status2["inference_metrics"]["frontal_aux_triggers"], 3)


if __name__ == "__main__":
    unittest.main()
