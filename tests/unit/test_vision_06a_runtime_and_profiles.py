"""
Pruebas unitarias VISION-06A — Bloques A1 (Estabilidad Operativa y Pooling) y
A3 (Perfiles por Cámara y Topología Extensible).
"""

from __future__ import annotations

import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

import numpy as np

from VIGIA_API.runtime_guard import (
    DuplicateInstanceError,
    ExclusiveBindMixin,
    SingleInstanceGuard,
)
from VIGIA_Core.repository.connection_pool import (
    PostgresConnectionPoolManager,
    close_all_pools,
)
from VIGIA_Vision.capture.registry import CameraSourceRegistry
from VIGIA_Vision.capture.sources import IFrameCaptureSource
from VIGIA_Vision.config.camera_profile import (
    CameraPerspective,
    CameraProcessingProfile,
)
from VIGIA_Vision.config.topology_validator import (
    AreaConfigDTO,
    CameraConfigDTO,
    TopologyErrorCode,
    TopologyValidator,
)
from VIGIA_Vision.detection.models import BoundingBox, CaptureReadResult, RawVehicleDetection
from VIGIA_Vision.detection.roi_and_preprocess import (
    PixelROI,
    filter_detections_by_roi,
)
from VIGIA_Vision.runtime.coordinator import map_raw_label_to_domain_vehicle_type


class _StubTopologyRepo:
    def __init__(self, cameras, areas):
        self._cameras = cameras
        self._areas = areas

    def get_cameras(self):
        return list(self._cameras)

    def get_areas(self):
        return list(self._areas)


class _DummySource(IFrameCaptureSource):
    def __init__(self):
        self._opened = False

    def open(self) -> bool:
        self._opened = True
        return True

    def is_opened(self) -> bool:
        return self._opened

    def read_frame(self) -> CaptureReadResult:
        return CaptureReadResult(ok=True, frame=np.zeros((100, 100, 3), dtype=np.uint8), frame_sequence=1)

    def release(self) -> None:
        self._opened = False


class TestA1OperationalStabilityAndPool(unittest.TestCase):
    """Valida A1: guardia de instancia única, bind exclusivo y pooling PG."""

    def test_single_instance_guard_blocks_second_holder_and_releases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            guard1 = SingleInstanceGuard(name="test_svc", port=5001, lock_dir=Path(tmp))
            guard2 = SingleInstanceGuard(name="test_svc", port=5001, lock_dir=Path(tmp))

            guard1.acquire()
            self.assertTrue(guard1.is_acquired)
            with self.assertRaises(DuplicateInstanceError) as ctx:
                guard2.acquire()
            self.assertIn("5001", str(ctx.exception))

            guard1.release()
            self.assertFalse(guard1.is_acquired)

            # Tras liberar guard1, guard2 puede adquirir normalmente
            guard2.acquire()
            self.assertTrue(guard2.is_acquired)
            guard2.release()

    def test_exclusive_bind_mixin_disables_reuse_addr(self) -> None:
        class _DummyBase:
            allow_reuse_address = True

            def server_bind(self):
                self.bound = True

        class _TestServer(ExclusiveBindMixin, _DummyBase):
            def __init__(self):
                self.socket = MagicMock()
                self.bound = False

        srv = _TestServer()
        self.assertFalse(srv.allow_reuse_address)
        srv.server_bind()
        self.assertTrue(srv.bound)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            srv.socket.setsockopt.assert_called_with(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)

    def test_connection_pool_manager_borrows_returns_and_discards_broken(self) -> None:
        close_all_pools()
        fake_conn_ok = MagicMock()
        fake_conn_ok.closed = 0
        fake_conn_bad = MagicMock()
        fake_conn_bad.closed = 0

        fake_pool = MagicMock()
        fake_pool.getconn.side_effect = [fake_conn_ok, fake_conn_bad]

        mgr = PostgresConnectionPoolManager()
        dsn = "host=127.0.0.1 port=5434 dbname=test"
        with patch("psycopg2.pool.ThreadedConnectionPool", return_value=fake_pool):
            with mgr.borrow(dsn) as conn:
                self.assertIs(conn, fake_conn_ok)
            fake_pool.putconn.assert_called_with(fake_conn_ok, close=False)

            with self.assertRaises(RuntimeError):
                with mgr.borrow(dsn) as conn:
                    self.assertIs(conn, fake_conn_bad)
                    raise RuntimeError("SQL_ERROR_SIMULATED")
            fake_conn_bad.rollback.assert_called_once()
            fake_pool.putconn.assert_called_with(fake_conn_bad, close=True)
        mgr.close_all()

    def test_status_endpoint_releases_frame_lock_before_slow_pg_query(self) -> None:
        """
        Verifica que consultar `/api/v1/cameras/<cam>/status` NO mantiene el
        Condition lock del buffer de video durante consultas lentas a PostgreSQL.
        """
        from VIGIA_API.ingest_service import (
            _get_camera_condition,
            _latest_camera_frames,
            create_ingest_app,
        )
        from VIGIA_API.security.auth_service import AuthService
        from VIGIA_API.security.session_manager import SessionManager
        from VIGIA_Core.domain.user import UserDTO
        from VIGIA_Core.repository.user_repository import InMemoryUserRepository
        from VIGIA_Core.security.password_hasher import hash_password

        cam_code = "CAM-ENTRADA"
        _latest_camera_frames[cam_code] = {
            "jpeg": b"\xff\xd8\xff",
            "sequence": 7,
            "timestamp": time.time(),
            "status": "NO_VEHICLE_DETECTED",
            "vehicle_detected": False,
            "tipo_vehiculo": None,
            "confianza": None,
            "vehicle_color_pred": "RED",
            "vehicle_color_hex": "#A81C24",
            "vehicle_color_confidence": 0.85,
            "vehicle_color_results": [],
            "in_roi": 0,
            "latency_ms": 12,
        }

        query_entered = threading.Event()
        allow_query_finish = threading.Event()

        class _SlowAccessRepo:
            def list_recent_events(self, limit=5, codigo_camara=None):
                query_entered.set()
                allow_query_finish.wait(timeout=2.0)
                return []

        admin_user = UserDTO(
            id_usuario=uuid4(),
            username="admin_test",
            contrasena_hash=hash_password("TestPass123!"),
            nombre_completo="Admin Test",
            rol="ADMINISTRADOR",
            activo=True,
        )
        user_repo = InMemoryUserRepository([admin_user])
        session_mgr = SessionManager()
        auth_svc = AuthService(user_repository=user_repo, session_manager=session_mgr)
        c1 = CameraConfigDTO(uuid4(), "CAM-ENTRADA", "Entrada", "usb://0", True)
        a1 = AreaConfigDTO(uuid4(), c1.id_camara, "A-IN", "Area In", "ENTRADA", 0.0, 0.0, 1.0, 1.0, True)
        c2 = CameraConfigDTO(uuid4(), "CAM-SALIDA", "Salida", "push://out", True)
        a2 = AreaConfigDTO(uuid4(), c2.id_camara, "A-OUT", "Area Out", "SALIDA", 0.0, 0.0, 1.0, 1.0, True)

        app = create_ingest_app(
            topology_repository=_StubTopologyRepo([c1, c2], [a1, a2]),
            user_repository=user_repo,
            session_manager=session_mgr,
            auth_service=auth_svc,
            allow_in_memory=True,
            initialize_vision_engine=False,
            start_pull_workers=False,
        )
        app.config["ACCESS_EVENT_REPOSITORY"] = _SlowAccessRepo()
        client = app.test_client()
        # Autenticar como administrador en memoria para consultar /status
        sess = session_mgr.create_session(admin_user)
        client.set_cookie("vigia_session", sess.token)

        resp_holder = {}

        def _req():
            resp_holder["resp"] = client.get(f"/api/v1/cameras/{cam_code}/status")

        t = threading.Thread(target=_req, daemon=True)
        t.start()
        self.assertTrue(query_entered.wait(timeout=2.0), "La consulta PG no se ejecutó.")

        # Mientras PG está bloqueado, el Condition lock de frames DEBE estar libre!
        cond = _get_camera_condition(cam_code)
        acquired_immediately = cond.acquire(blocking=False)
        try:
            self.assertTrue(
                acquired_immediately,
                "El Condition lock de frames permaneció bloqueado durante la consulta a PostgreSQL.",
            )
        finally:
            if acquired_immediately:
                cond.release()
            allow_query_finish.set()
            t.join(timeout=2.0)

        resp = resp_holder["resp"]
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["vehicle_color_hex"], "#A81C24")


class TestA3CameraProfilesAndExtensibleTopology(unittest.TestCase):
    """Valida A3: perfiles frontal/trasero, topología extensible a 3-4 cámaras y ROI por tipo."""

    def _make_cam_area(self, code: str, mov: str, persp: str = "FRONTAL", carril: str = None):
        cid = uuid4()
        aid = uuid4()
        cam = CameraConfigDTO(
            id_camara=cid,
            codigo=code,
            nombre=f"Cámara {code}",
            uri_stream=f"push://{code.lower()}",
            activa=True,
            perspectiva=persp,
            carril=carril,
        )
        area = AreaConfigDTO(
            id_area_vision=aid,
            id_camara=cid,
            codigo=f"AREA-{code}",
            nombre=f"Área {code}",
            tipo_movimiento=mov,
            x_min=0.1,
            y_min=0.1,
            x_max=0.9,
            y_max=0.9,
            activa=True,
        )
        return cam, area

    def test_topology_supports_four_active_cameras_front_and_rear_per_lane(self) -> None:
        c1, a1 = self._make_cam_area("CAM-ENTRADA", "ENTRADA", "FRONTAL", "CARRIL-ENTRADA")
        c2, a2 = self._make_cam_area("CAM-ENTRADA-TRASERA", "ENTRADA", "TRASERA", "CARRIL-ENTRADA")
        c3, a3 = self._make_cam_area("CAM-SALIDA", "SALIDA", "FRONTAL", "CARRIL-SALIDA")
        c4, a4 = self._make_cam_area("CAM-SALIDA-TRASERA", "SALIDA", "TRASERA", "CARRIL-SALIDA")

        repo = _StubTopologyRepo([c1, c2, c3, c4], [a1, a2, a3, a4])
        res = TopologyValidator(repo).validate()
        self.assertTrue(res.is_valid, f"Topología de 4 cámaras rechazada: {res.error_code} {res.error_detail}")
        topo = res.topology
        self.assertIsNotNone(topo)
        self.assertEqual(len(topo.all_bindings), 4)
        self.assertEqual(len(topo.extra_bindings), 2)

        # Registro automático con perfiles derivados frontal/trasero
        registry = CameraSourceRegistry(
            topology=topo,
            default_source_factory=lambda _cam: _DummySource(),
        )
        self.assertEqual(len(registry.registered_camera_codes), 4)
        rear_slot = registry.get_slot("CAM-ENTRADA-TRASERA")
        self.assertEqual(rear_slot.effective_profile.perspective, CameraPerspective.TRASERA)
        self.assertEqual(rear_slot.effective_profile.lane_id, "CARRIL-ENTRADA")
        self.assertTrue(rear_slot.effective_profile.allow_two_line_plates)
        self.assertLess(
            rear_slot.effective_profile.confidence_threshold_for("MOTOCICLETA"),
            0.70,
        )

    def test_topology_still_rejects_mismatched_area_count(self) -> None:
        c1, a1 = self._make_cam_area("CAM-ENTRADA", "ENTRADA", "FRONTAL")
        c2, a2 = self._make_cam_area("CAM-SALIDA", "SALIDA", "FRONTAL")
        extra_area = AreaConfigDTO(
            id_area_vision=uuid4(),
            id_camara=c1.id_camara,
            codigo="AREA-DUP",
            nombre="Duplicada",
            tipo_movimiento="ENTRADA",
            x_min=0.1,
            y_min=0.1,
            x_max=0.9,
            y_max=0.9,
            activa=True,
        )
        repo = _StubTopologyRepo([c1, c2], [a1, a2, extra_area])
        res = TopologyValidator(repo).validate()
        self.assertFalse(res.is_valid)
        self.assertEqual(res.error_code, TopologyErrorCode.ERR_AREAS_TOTAL_INVALIDO)

    def test_profile_per_type_threshold_accepts_rear_motorcycle_without_weakening_frontal_car(self) -> None:
        roi = PixelROI(x_min=0.0, y_min=0.0, x_max=640.0, y_max=480.0, frame_width=640, frame_height=480)
        moto_det = RawVehicleDetection(
            bbox=BoundingBox(200, 150, 320, 340),
            confidence=0.60,
            raw_label="motorcycle",
        )
        car_weak_det = RawVehicleDetection(
            bbox=BoundingBox(100, 100, 400, 350),
            confidence=0.60,
            raw_label="car",
        )

        rear_profile = CameraProcessingProfile.default_rear("CAM-ENTRADA-TRASERA", tipo_movimiento="ENTRADA")
        front_profile = CameraProcessingProfile.default_frontal("CAM-ENTRADA", tipo_movimiento="ENTRADA")

        rear_kept, _ = filter_detections_by_roi(
            [moto_det, car_weak_det],
            roi,
            min_confidence=0.70,
            profile=rear_profile,
            type_mapper=map_raw_label_to_domain_vehicle_type,
        )
        # Moto (0.60 >= 0.55) pasa en cámara trasera; auto débil (0.60 < 0.70) no pasa
        self.assertEqual(len(rear_kept), 1)
        self.assertEqual(rear_kept[0].raw_label, "motorcycle")

        front_kept, _ = filter_detections_by_roi(
            [moto_det, car_weak_det],
            roi,
            min_confidence=0.70,
            profile=front_profile,
            type_mapper=map_raw_label_to_domain_vehicle_type,
        )
        # En cámara frontal por defecto, umbral 0.70 preserva comportamiento original
        self.assertEqual(len(front_kept), 0)


if __name__ == "__main__":
    unittest.main()
