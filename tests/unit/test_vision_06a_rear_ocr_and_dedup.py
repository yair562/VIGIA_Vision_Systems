"""
Pruebas unitarias VISION-06A — Bloque A4: Reconocimiento Trasero (Autos y
Motocicletas), Consenso OCR de Matrículas, Timeout IPC y Deduplicación por Carril.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional
from uuid import uuid4

import numpy as np

from VIGIA_Automation.access_service import AccessAuthorizationService
from VIGIA_Core.domain.vision_result import VisionResult, VisionStatus
from VIGIA_Core.repository.access_repository import (
    AccessEventInsertDTO,
    IAccessEventRepository,
    IVehicleAuthorizationRepository,
    VehicleAuthorizationRecord,
)
from VIGIA_Core.runtime.barrier_controller import (
    AccessControlOrchestrator,
    BarrierHardwareController,
)
from VIGIA_Core.runtime.lane_deduplicator import LaneAccessDeduplicator
from VIGIA_Vision.detection.models import BoundingBox
from VIGIA_Vision.plate_recognition.plate_consensus import (
    PlateConsensusConfig,
    PlateConsensusTracker,
    PlateObservationStage,
)
from VIGIA_Vision.plate_recognition.recognizer import (
    PaddleOcrPlateRecognizer,
    is_valid_normalized_plate,
    normalize_plate_text,
    select_best_plate_candidate,
)


class _FakeArduino:
    def __init__(self):
        self.is_connected = True
        self.port = "COM_SIM"
        self.baudrate = 9600
        self.last_command = None
        self.last_response = "OK"
        self.last_error = None
        self.startup_banner = "SIM"
        self.commands = []

    def conectar(self):
        self.is_connected = True
        return True

    def desconectar(self):
        self.is_connected = False

    def enviar(self, cmd: str):
        self.last_command = cmd
        self.commands.append(cmd)
        self.last_response = f"ACK:{cmd}"
        return True


class _CountingAuthRepo(IVehicleAuthorizationRepository):
    def __init__(self, allowed_plates: dict[str, str]):
        self._allowed = allowed_plates
        self.query_count = 0

    def find_by_plate(self, normalized_plate: str) -> Optional[VehicleAuthorizationRecord]:
        self.query_count += 1
        owner = self._allowed.get(normalized_plate)
        if not owner:
            return None
        return VehicleAuthorizationRecord(
            id_vehiculo=uuid4(),
            placa=normalized_plate,
            tipo_vehiculo="MOTOCICLETA",
            vehiculo_activo=True,
            id_persona_vehiculo=uuid4(),
            tipo_relacion="PROPIETARIO",
            autorizado=True,
            fecha_baja=None,
            id_persona=uuid4(),
            nombre=owner,
            ap_paterno="VIGIA",
            ap_materno=None,
            persona_activa=True,
        )

    def list_all_vehicles(self):
        return []


class _CountingEventRepo(IAccessEventRepository):
    def __init__(self):
        self.events: list[AccessEventInsertDTO] = []

    def persist_access_event(self, event: AccessEventInsertDTO):
        self.events.append(event)
        return uuid4()

    def list_recent_events(self, limit: int = 20):
        return []


class TestA4RearOcrAndSyntax(unittest.TestCase):
    """Valida reconocimiento frontal, trasero, motocicletas 1 y 2 líneas, y cero sustituciones."""

    def test_zero_silent_character_substitutions(self) -> None:
        # Jamás debe convertir O->0, I->1, B->8, S->5, Z->2
        self.assertEqual(normalize_plate_text("RKB-O1B-S"), "RKBO1BS")
        self.assertEqual(normalize_plate_text("ABC-123-Z"), "ABC123Z")

    def test_motorcycle_syntax_vs_car_syntax(self) -> None:
        # Motocicleta: permite 1 letra + 4 dígitos o formato corto de 5 caracteres
        self.assertTrue(is_valid_normalized_plate("1A2BC", vehicle_type="MOTOCICLETA"))
        self.assertTrue(is_valid_normalized_plate("K7829", vehicle_type="MOTOCICLETA"))
        self.assertFalse(is_valid_normalized_plate("K7829", vehicle_type="AUTOMOVIL"))
        # Leyendas estatales y banner MOTOCICLETA siempre rechazados
        self.assertFalse(is_valid_normalized_plate("MOTOCICLETA", vehicle_type="MOTOCICLETA"))
        self.assertFalse(is_valid_normalized_plate("CDMX", vehicle_type="MOTOCICLETA"))
        # Parciales / demasiado cortos rechazados
        self.assertFalse(is_valid_normalized_plate("A12", vehicle_type="MOTOCICLETA"))

    def test_two_line_motorcycle_plate_vertical_merge_and_banner_exclusion(self) -> None:
        detections = [
            {
                "text": "MOTOCICLETA",
                "confidence": 0.96,
                "bbox_poly": [[20, 5], [140, 5], [140, 22], [20, 22]],
                "bbox_area_px2": 2040.0,
            },
            {
                "text": "1A2",
                "confidence": 0.91,
                "bbox_poly": [[35, 30], [125, 30], [125, 62], [35, 62]],
                "bbox_area_px2": 2880.0,
            },
            {
                "text": "BC9",
                "confidence": 0.89,
                "bbox_poly": [[38, 68], [122, 68], [122, 100], [38, 100]],
                "bbox_area_px2": 2688.0,
            },
        ]
        res = select_best_plate_candidate(
            detections,
            min_confidence=0.60,
            allow_two_line=True,
            vehicle_type="MOTOCICLETA",
        )
        self.assertTrue(res.is_readable)
        self.assertEqual(res.normalized_text, "1A2BC9")
        self.assertAlmostEqual(res.confidence, 0.90, places=2)

    def test_unreadable_and_low_confidence_candidates_rejected(self) -> None:
        low_conf = [
            {
                "text": "RKB-381-B",
                "confidence": 0.42,
                "bbox_poly": [[10, 10], [120, 10], [120, 40], [10, 40]],
                "bbox_area_px2": 3300.0,
            }
        ]
        res = select_best_plate_candidate(low_conf, min_confidence=0.60)
        self.assertFalse(res.is_readable)
        self.assertTrue(res.plate_located)
        self.assertIsNone(res.normalized_text)

    def test_adaptive_crops_frontal_rear_and_motorcycle_upscaling(self) -> None:
        frame = np.full((480, 640, 3), 120, dtype=np.uint8)
        car_box = BoundingBox(120, 120, 480, 380)
        moto_small_box = BoundingBox(280, 180, 360, 340)

        front_crops = PaddleOcrPlateRecognizer._extract_crops(frame, car_box, perspective="FRONTAL", vehicle_type="AUTOMOVIL")
        self.assertEqual(len(front_crops), 2)
        # Frontal prioriza lower_crop (menor alto que vehicle_crop)
        self.assertLess(front_crops[0].shape[0], front_crops[1].shape[0])

        rear_crops = PaddleOcrPlateRecognizer._extract_crops(frame, car_box, perspective="TRASERA", vehicle_type="AUTOMOVIL")
        self.assertEqual(len(rear_crops), 2)
        self.assertLess(rear_crops[0].shape[0], rear_crops[1].shape[0])

        moto_crops = PaddleOcrPlateRecognizer._extract_crops(frame, moto_small_box, perspective="TRASERA", vehicle_type="MOTOCICLETA")
        self.assertEqual(len(moto_crops), 2)
        # El recorte pequeño de guardafango de moto se escala bicúbicamente para legibilidad OCR
        self.assertGreater(moto_crops[0].shape[1], moto_small_box.width)

    def test_ipc_timeout_enforced_fail_safe_on_hung_worker(self) -> None:
        """Verifica que un worker OCR colgado dispara timeout real y retorna fail-safe."""
        with tempfile.TemporaryDirectory() as tmp:
            hung_worker = Path(tmp) / "hung_worker.py"
            hung_worker.write_text(
                "import json, sys, time\n"
                "sys.stdout.write(json.dumps({'status': 'READY', 'init_ms': 1.0}) + '\\n')\n"
                "sys.stdout.flush()\n"
                "for _ in sys.stdin:\n"
                "    time.sleep(10.0)\n",
                encoding="utf-8",
            )
            rec = PaddleOcrPlateRecognizer(
                python_executable=Path(sys.executable),
                worker_script=hung_worker,
                worker_timeout_seconds=0.6,
            )
            try:
                frame = np.zeros((200, 300, 3), dtype=np.uint8)
                res = rec.recognize(frame, BoundingBox(20, 20, 260, 180))
                self.assertFalse(res.is_readable)
                self.assertIn("OCR_TIMEOUT", res.error_reason or "")
            finally:
                rec.shutdown()


class TestA4PlateConsensusAndLaneDedup(unittest.TestCase):
    """Valida consenso multi-frame OCR y deduplicación multicámara por carril."""

    def test_plate_consensus_candidate_confirmed_and_uncertain_conflict(self) -> None:
        now = [100.0]
        tracker = PlateConsensusTracker(
            config=PlateConsensusConfig(
                min_confirm_reads=2,
                fast_confirm_confidence=0.90,
                allow_fast_confirm=True,
                window_seconds=4.0,
            ),
            clock_fn=lambda: now[0],
        )

        # 1a lectura de confianza media -> CANDIDATE (fail-closed)
        d1 = tracker.observe("CAM-ENTRADA-TRASERA", normalized_text="K782P", raw_text="K78-2P", confidence=0.78)
        self.assertEqual(d1.stage, PlateObservationStage.PLATE_CANDIDATE)
        self.assertIsNone(d1.confirmed_plate)

        # 2a lectura consistente -> CONFIRMED
        now[0] += 0.3
        d2 = tracker.observe("CAM-ENTRADA-TRASERA", normalized_text="K782P", raw_text="K78-2P", confidence=0.81)
        self.assertEqual(d2.stage, PlateObservationStage.PLATE_CONFIRMED)
        self.assertEqual(d2.confirmed_plate, "K782P")

        # Nueva cámara con lecturas contradictorias (empate) -> PLATE_UNCERTAIN (jamás confirma)
        c1 = tracker.observe("CAM-SALIDA-TRASERA", normalized_text="ABC1234", raw_text="ABC-1234", confidence=0.79)
        self.assertEqual(c1.stage, PlateObservationStage.PLATE_CANDIDATE)
        now[0] += 0.2
        c2 = tracker.observe("CAM-SALIDA-TRASERA", normalized_text="ABC1284", raw_text="ABC-1284", confidence=0.80)
        self.assertEqual(c2.stage, PlateObservationStage.PLATE_UNCERTAIN)
        self.assertIsNone(c2.confirmed_plate)

    def test_lane_dedup_correlates_two_cameras_same_lane_without_blocking_opposite_or_other_lane(self) -> None:
        now = [500.0]
        auth_repo = _CountingAuthRepo({"RKB381B": "Propietario Demo"})
        event_repo = _CountingEventRepo()
        arduino = _FakeArduino()
        barrier = BarrierHardwareController(
            arduino_service=arduino,
            open_duration_seconds=5.0,
            clock_fn=lambda: now[0],
        )
        orchestrator = AccessControlOrchestrator(
            authorization_service=AccessAuthorizationService(auth_repo),
            access_event_repository=event_repo,
            barrier_controller=barrier,
            same_plate_cooldown_seconds=20.0,
            lane_deduplicator=LaneAccessDeduplicator(cooldown_seconds=20.0, clock_fn=lambda: now[0]),
            clock_fn=lambda: now[0],
        )
        try:
            vr = VisionResult(
                status=VisionStatus.VEHICLE_DETECTED_PLATE_READ,
                vehicle_detected=True,
                vehicle_confidence=0.92,
                vehicle_type_pred="AUTOMOVIL",
                plate_located=True,
                plate_text="RKB381B",
                plate_confidence=0.94,
            )

            # 1. Cámara FRONTAL en CARRIL-NORTE ENTRADA -> consulta PG, persiste evento y abre barrera
            p1 = orchestrator.process_vision_observation(
                codigo_camara="CAM-ENTRADA",
                tipo_movimiento="ENTRADA",
                vision_result=vr,
                lane_id="CARRIL-NORTE",
            )
            self.assertTrue(p1["transaction_persisted"])
            self.assertFalse(p1["duplicate_suppressed"])
            self.assertEqual(auth_repo.query_count, 1)
            self.assertEqual(len(event_repo.events), 1)
            self.assertEqual(arduino.commands, ["1"])

            # 2. Cámara TRASERA del MISMO carril y dirección 1.5s después -> CORRELACIONADA sin duplicar PG ni barrera
            now[0] += 1.5
            p2 = orchestrator.process_vision_observation(
                codigo_camara="CAM-ENTRADA-TRASERA",
                tipo_movimiento="ENTRADA",
                vision_result=vr,
                lane_id="CARRIL-NORTE",
            )
            self.assertTrue(p2["duplicate_suppressed"])
            self.assertTrue(p2["cross_camera_correlated"])
            self.assertEqual(p2["origin_camera"], "CAM-ENTRADA")
            self.assertEqual(auth_repo.query_count, 1)  # CERO consulta PG redundante
            self.assertEqual(len(event_repo.events), 1)  # CERO evento duplicado
            self.assertEqual(arduino.commands, ["1"])    # CERO doble apertura

            # 3. Mientras barrera de CARRIL-NORTE ENTRADA está abierta, should_skip_ocr omite CARRIL-NORTE
            # pero NO bloquea CARRIL-SALIDA!
            self.assertTrue(
                orchestrator.should_skip_ocr("CAM-ENTRADA", True, lane_id="CARRIL-NORTE", tipo_movimiento="ENTRADA")
            )
            self.assertFalse(
                orchestrator.should_skip_ocr("CAM-SALIDA", True, lane_id="CARRIL-SUR", tipo_movimiento="SALIDA")
            )

            # 4. Misma matrícula en dirección OPUESTA (SALIDA) -> transacción independiente!
            now[0] += 1.0
            p3 = orchestrator.process_vision_observation(
                codigo_camara="CAM-SALIDA",
                tipo_movimiento="SALIDA",
                vision_result=vr,
                lane_id="CARRIL-SUR",
            )
            self.assertFalse(p3["duplicate_suppressed"])
            self.assertEqual(auth_repo.query_count, 2)
            self.assertEqual(len(event_repo.events), 2)

            # 5. Vehículo abandona carril + barrera cierra + expira ventana -> nueva transacción válida
            barrier._state = "CLOSED"
            vr_empty = VisionResult(status=VisionStatus.NO_VEHICLE_DETECTED, vehicle_detected=False)
            for _ in range(30):
                orchestrator.process_vision_observation(
                    codigo_camara="CAM-ENTRADA",
                    tipo_movimiento="ENTRADA",
                    vision_result=vr_empty,
                    lane_id="CARRIL-NORTE",
                )
            now[0] += 25.0
            p4 = orchestrator.process_vision_observation(
                codigo_camara="CAM-ENTRADA",
                tipo_movimiento="ENTRADA",
                vision_result=vr,
                lane_id="CARRIL-NORTE",
            )
            self.assertFalse(p4["duplicate_suppressed"])
            self.assertEqual(auth_repo.query_count, 3)
            self.assertEqual(len(event_repo.events), 3)
        finally:
            barrier.shutdown()


if __name__ == "__main__":
    unittest.main()
