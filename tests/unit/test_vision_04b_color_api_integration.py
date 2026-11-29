"""
Pruebas unitarias y de integración de contratos VISION-04B:
- Serialización de atributos cromáticos (``vision_serializer``).
- Asociación por detección (sin inventar ``vehicle_id`` / ``track_id``).
- Manejo seguro de ``UNKNOWN`` y compatibilidad con consumidores antiguos.
- Exposición end-to-end en ``POST /api/v1/mobile/frame`` y
  ``GET /api/v1/cameras/<codigo>/status`` usando ``allow_in_memory=True``.
"""

from __future__ import annotations

import io
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Sequence
from uuid import uuid4

import cv2
import numpy as np

from VIGIA_API.ingest_service import create_ingest_app
from VIGIA_API.vision_serializer import serialize_vehicle_color_attributes
from VIGIA_Core.domain.user import UserDTO
from VIGIA_Core.domain.vision_result import VisionResult, VisionStatus
from VIGIA_Core.repository.user_repository import InMemoryUserRepository
from VIGIA_Core.security.password_hasher import hash_password
from VIGIA_Vision.capture.sources import MobilePushFrameBuffer
from VIGIA_Vision.config.engine_settings import VisionEngineSettings
from VIGIA_Vision.config.topology_validator import (
    AreaConfigDTO,
    CameraConfigDTO,
    OperationalTopologyDTO,
    TopologyValidator,
)
from VIGIA_Vision.detection.color_classifier import (
    ColorClassificationStatus,
    ColorRegionQuality,
    VehicleColor,
    VehicleColorResult,
)
from VIGIA_Vision.detection.models import (
    BoundingBox,
    ObservationMetrics,
    RawVehicleDetection,
    VisionObservationEnvelope,
)
from VIGIA_Vision.runtime.coordinator import VisionEngineCoordinator
from VIGIA_Vision.runtime.evidence_storage import LocalDiskEvidenceStorage


def _make_quality(sufficient: bool = True) -> ColorRegionQuality:
    return ColorRegionQuality(
        bbox_area_px=4000,
        usable_body_pixels=2000 if sufficient else 0,
        usable_pixel_ratio=0.5 if sufficient else 0.0,
        mean_luminance_l=140.0,
        std_luminance_l=12.0,
        mean_saturation_s=150.0,
        mean_chroma_ab=35.0,
        shadow_ratio=0.05,
        glare_ratio=0.02,
        background_excluded_ratio=0.10,
        sharpness_laplacian=120.0,
        is_sufficient=sufficient,
        limitations=() if sufficient else ("INSUFFICIENT_USABLE_BODY_REGION",),
    )


def _make_color_result(
    color: VehicleColor,
    conf: float,
    status: ColorClassificationStatus = ColorClassificationStatus.CLASSIFIED,
    vehicle_class: str = "AUTOMOVIL",
    det_conf: float = 0.91,
) -> VehicleColorResult:
    return VehicleColorResult(
        predominant_color=color,
        confidence=conf,
        status=status,
        quality=_make_quality(color != VehicleColor.UNKNOWN),
        vehicle_class=vehicle_class,
        detection_confidence=det_conf,
        processing_time_ms=1.25,
    )


class _StubMultiVehicleDetector:
    """Detector determinista que retorna dos vehículos (rojo y muy oscuro/pequeño)."""

    def detect(self, frame: np.ndarray) -> Sequence[RawVehicleDetection]:
        return (
            RawVehicleDetection(
                bbox=BoundingBox(x_min=60, y_min=80, x_max=260, y_max=240),
                confidence=0.93,
                raw_label="car",
                detection_id="det-frame-1",
            ),
            RawVehicleDetection(
                bbox=BoundingBox(x_min=300, y_min=90, x_max=480, y_max=230),
                confidence=0.84,
                raw_label="truck",
                detection_id="det-frame-2",
            ),
        )


class TestVisionSerializer(unittest.TestCase):
    def test_none_and_no_vehicle_return_empty_attributes(self) -> None:
        self.assertEqual(
            serialize_vehicle_color_attributes(None),
            {
                "vehicle_color_pred": None,
                "vehicle_color_confidence": None,
                "vehicle_color_results": [],
            },
        )
        vr_none = VisionResult(status=VisionStatus.NO_VEHICLE_DETECTED, vehicle_detected=False)
        env_none = VisionObservationEnvelope(
            vision_result=vr_none,
            id_camara=uuid4(),
            codigo_camara="CAM-ENTRADA",
            id_area_vision=uuid4(),
            codigo_area="AREA-1",
            tipo_movimiento="ENTRADA",
        )
        self.assertEqual(
            serialize_vehicle_color_attributes(env_none, vr_none),
            {
                "vehicle_color_pred": None,
                "vehicle_color_confidence": None,
                "vehicle_color_results": [],
            },
        )

    def test_multi_vehicle_preserves_detection_association_and_unknown(self) -> None:
        c1 = _make_color_result(VehicleColor.RED, 0.8812, ColorClassificationStatus.CLASSIFIED, "AUTOMOVIL", 0.94)
        c2 = _make_color_result(VehicleColor.UNKNOWN, 0.0, ColorClassificationStatus.LOW_ILLUMINATION, "CAMION", 0.82)

        d1 = RawVehicleDetection(
            bbox=BoundingBox(10, 20, 110, 120),
            confidence=0.94,
            raw_label="car",
            detection_id="det-1",
            color_result=c1,
        )
        d2 = RawVehicleDetection(
            bbox=BoundingBox(150, 30, 250, 140),
            confidence=0.82,
            raw_label="truck",
            detection_id="det-2",
            color_result=c2,
        )
        vr = VisionResult(
            status=VisionStatus.VEHICLE_DETECTED_NO_PLATE,
            vehicle_detected=True,
            vehicle_confidence=0.94,
            vehicle_type_pred="AUTOMOVIL",
            vehicle_color_pred="RED",
            vehicle_color_confidence=0.8812,
        )
        env = VisionObservationEnvelope(
            vision_result=vr,
            id_camara=uuid4(),
            codigo_camara="CAM-ENTRADA",
            id_area_vision=uuid4(),
            codigo_area="AREA-1",
            tipo_movimiento="ENTRADA",
            detections_in_roi=(d1, d2),
            metrics=ObservationMetrics(in_roi_now=2, total_detected_in_frame=2, excluded_outside_roi=0),
            vehicle_color_result=c1,
            vehicle_color_results=(c1, c2),
        )

        out = serialize_vehicle_color_attributes(env, vr)
        self.assertEqual(out["vehicle_color_pred"], "RED")
        self.assertEqual(out["vehicle_color_confidence"], 0.8812)
        self.assertEqual(len(out["vehicle_color_results"]), 2)

        r0, r1 = out["vehicle_color_results"]
        self.assertEqual(r0["detection_index"], 0)
        self.assertEqual(r0["detection_id"], "det-1")
        self.assertIsNone(r0["track_id"])
        self.assertIsNone(r0["vehicle_id"])
        self.assertEqual(r0["vehicle_type_pred"], "AUTOMOVIL")
        self.assertEqual(r0["detection_confidence"], 0.94)
        self.assertEqual(r0["color"], "RED")
        self.assertEqual(r0["color_confidence"], 0.8812)
        self.assertEqual(r0["color_status"], "CLASSIFIED")
        self.assertTrue(r0["is_reliable"])

        self.assertEqual(r1["detection_index"], 1)
        self.assertEqual(r1["detection_id"], "det-2")
        self.assertEqual(r1["vehicle_type_pred"], "CAMION")
        self.assertEqual(r1["detection_confidence"], 0.82)
        self.assertEqual(r1["color"], "UNKNOWN")
        self.assertEqual(r1["color_confidence"], 0.0)
        self.assertEqual(r1["color_status"], "LOW_ILLUMINATION")
        self.assertFalse(r1["is_reliable"])

    def test_serialization_overhead_is_negligible(self) -> None:
        c1 = _make_color_result(VehicleColor.BLUE, 0.85)
        d1 = RawVehicleDetection(
            bbox=BoundingBox(10, 20, 110, 120),
            confidence=0.91,
            raw_label="car",
            color_result=c1,
        )
        vr = VisionResult(
            status=VisionStatus.VEHICLE_DETECTED_NO_PLATE,
            vehicle_detected=True,
            vehicle_confidence=0.91,
            vehicle_type_pred="AUTOMOVIL",
            vehicle_color_pred="BLUE",
            vehicle_color_confidence=0.85,
        )
        env = VisionObservationEnvelope(
            vision_result=vr,
            id_camara=uuid4(),
            codigo_camara="CAM-ENTRADA",
            id_area_vision=uuid4(),
            codigo_area="AREA-1",
            tipo_movimiento="ENTRADA",
            detections_in_roi=(d1,),
            vehicle_color_result=c1,
            vehicle_color_results=(c1,),
        )
        t0 = time.perf_counter()
        for _ in range(500):
            serialize_vehicle_color_attributes(env, vr)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0 / 500.0
        self.assertLess(elapsed_ms, 0.5)


class TestAPIColorIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self._tmp_path = Path(self._tmp.name)
        id_cam_in = uuid4()
        id_area_in = uuid4()
        cam_in = CameraConfigDTO(
            id_camara=id_cam_in,
            codigo="CAM-ENTRADA",
            nombre="Cámara Entrada",
            uri_stream="mobile://CAM-ENTRADA",
            activa=True,
        )
        area_in = AreaConfigDTO(
            id_area_vision=id_area_in,
            id_camara=id_cam_in,
            codigo="AREA-ENTRADA",
            nombre="Carril Entrada",
            tipo_movimiento="ENTRADA",
            x_min=0.05,
            y_min=0.05,
            x_max=0.95,
            y_max=0.95,
            activa=True,
        )
        id_cam_out = uuid4()
        id_area_out = uuid4()
        cam_out = CameraConfigDTO(
            id_camara=id_cam_out,
            codigo="CAM-SALIDA",
            nombre="Cámara Salida",
            uri_stream="mobile://CAM-SALIDA",
            activa=True,
        )
        area_out = AreaConfigDTO(
            id_area_vision=id_area_out,
            id_camara=id_cam_out,
            codigo="AREA-SALIDA",
            nombre="Carril Salida",
            tipo_movimiento="SALIDA",
            x_min=0.05,
            y_min=0.05,
            x_max=0.95,
            y_max=0.95,
            activa=True,
        )
        class _StubTopoRepo:
            def get_cameras(self_repo):
                return (cam_in, cam_out)

            def get_areas(self_repo):
                return (area_in, area_out)

        self.push_buffer = MobilePushFrameBuffer(codigo_camara="CAM-ENTRADA", ttl_seconds=5.0)
        self.push_buffer_out = MobilePushFrameBuffer(codigo_camara="CAM-SALIDA", ttl_seconds=5.0)
        settings = VisionEngineSettings(
            vehicle_confidence_threshold=0.70,
            evidence_directory=self._tmp_path / "evidencias",
            save_annotated_evidence=False,
        )
        self.coordinator = VisionEngineCoordinator(
            topology_validator=TopologyValidator(_StubTopoRepo()),
            sources={"CAM-ENTRADA": self.push_buffer, "CAM-SALIDA": self.push_buffer_out},
            detector=_StubMultiVehicleDetector(),
            evidence_storage=LocalDiskEvidenceStorage(self._tmp_path / "evidencias"),
            settings=settings,
        )
        self.coordinator.initialize(open_sources=True)

        user_repo = InMemoryUserRepository()
        user_repo.create_user(
            UserDTO(
                id_usuario=uuid4(),
                username="guardia_test",
                contrasena_hash=hash_password("Pass123!"),
                nombre_completo="Guardia de Prueba",
                rol="OPERADOR",
                activo=True,
            )
        )

        self.app = create_ingest_app(
            coordinator=self.coordinator,
            auth_token="test-camera-key",
            allow_in_memory=True,
            user_repository=user_repo,
            enable_tls=False,
        )
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        self.coordinator.shutdown()
        self._tmp.cleanup()

    def test_mobile_frame_and_camera_status_expose_color_attributes(self) -> None:
        # Crear imagen sintética 640x480: vehículo 1 rojo vivo, vehículo 2 negro casi sin luz (UNKNOWN)
        frame = np.full((480, 640, 3), 180, dtype=np.uint8)
        frame[80:240, 60:260] = (20, 20, 220)   # BGR rojo puro
        frame[90:230, 300:480] = (5, 5, 5)     # BGR subexpuesto -> UNKNOWN
        ok, enc = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 95])
        self.assertTrue(ok)

        resp = self.client.post(
            "/api/v1/cameras/CAM-ENTRADA/push",
            headers={"X-Camera-Key": "test-camera-key"},
            data={
                "frame_sequence": "1",
                "persist": "false",
                "frame": (io.BytesIO(enc.tobytes()), "frame.jpg"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["vehicle_detected"])
        self.assertEqual(payload["tipo_vehiculo"], "AUTOMOVIL")
        self.assertEqual(payload["vehicle_color_pred"], "RED")
        self.assertIsInstance(payload["vehicle_color_confidence"], float)
        self.assertEqual(len(payload["vehicle_color_results"]), 2)
        self.assertEqual(payload["vehicle_color_results"][0]["color"], "RED")
        self.assertEqual(payload["vehicle_color_results"][1]["color"], "UNKNOWN")

        # Autenticar como GUARDIA para consultar GET /api/v1/cameras/CAM-ENTRADA/status
        login_resp = self.client.post(
            "/api/v1/auth/login",
            json={"username": "guardia_test", "password": "Pass123!"},
        )
        self.assertEqual(login_resp.status_code, 200)

        status_resp = self.client.get("/api/v1/cameras/CAM-ENTRADA/status")
        self.assertEqual(status_resp.status_code, 200)
        st = status_resp.get_json()
        self.assertTrue(st["ok"])
        self.assertTrue(st["is_transmitting"])
        self.assertTrue(st["vehicle_detected"])
        self.assertEqual(st["tipo_vehiculo"], "AUTOMOVIL")
        self.assertEqual(st["vehicle_color_pred"], "RED")
        self.assertIsInstance(st["vehicle_color_confidence"], float)
        self.assertEqual(len(st["vehicle_color_results"]), 2)
        self.assertEqual(st["vehicle_color_results"][0]["color"], "RED")
        self.assertEqual(st["vehicle_color_results"][1]["color"], "UNKNOWN")


if __name__ == "__main__":
    unittest.main()
