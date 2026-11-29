"""
tests.unit.test_vision_iot_05_access_control
============================================
Suite de pruebas unitarias y de validación negativa para la integración
extremo a extremo VISION-IOT-05 (OCR -> Normalización -> PostgreSQL ->
Autorización -> Transacción evento_acceso -> Arduino UNO 20s -> UI).
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import UUID, uuid4

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from VIGIA_Automation.access_service import AccessAuthorizationService
from VIGIA_Core.domain.access_decision import (
    AccessDecision,
    AccessResult,
    AccessState,
    MotivoDecision,
    TipoAcceso,
    TipoMovimiento,
)
from VIGIA_Core.domain.vision_result import VisionResult, VisionStatus
from VIGIA_Core.repository.access_repository import (
    AccessEventInsertDTO,
    VehicleAuthorizationRecord,
)
from VIGIA_Core.repository.detection_repository import (
    DatabaseConnectionError,
    DatabasePersistenceError,
)
from VIGIA_Core.runtime.barrier_controller import (
    AccessControlOrchestrator,
    ArduinoService,
    BarrierHardwareController,
)
from VIGIA_Vision.plate_recognition.recognizer import (
    is_valid_normalized_plate,
    normalize_plate_text,
    select_best_plate_candidate,
)


class FakeSerialPort:
    """Puerto serial simulado en memoria para verificar comandos '0'/'1' y desconexiones."""

    def __init__(self, fail_on_write: bool = False) -> None:
        self.is_open = True
        self.fail_on_write = fail_on_write
        self.written_payloads: List[bytes] = []
        self._rx_queue: List[bytes] = [
            b"[VIGIA-IOT] READY state=CLOSED angle=0 red=1 green=0\r\n"
        ]

    @property
    def in_waiting(self) -> int:
        return sum(len(x) for x in self._rx_queue)

    def reset_input_buffer(self) -> None:
        self._rx_queue.clear()

    def write(self, data: bytes) -> int:
        if self.fail_on_write or not self.is_open:
            raise OSError("Simulated serial disconnect / write error")
        self.written_payloads.append(bytes(data))
        if data == b"1":
            self._rx_queue.append(
                b"[VIGIA-IOT] APPLIED state=OPEN angle=90 red=0 green=1\r\n"
            )
        elif data == b"0":
            self._rx_queue.append(
                b"[VIGIA-IOT] APPLIED state=CLOSED angle=0 red=1 green=0\r\n"
            )
        return len(data)

    def flush(self) -> None:
        pass

    def readline(self) -> bytes:
        if self._rx_queue:
            return self._rx_queue.pop(0)
        return b""

    def close(self) -> None:
        self.is_open = False


class InMemoryVehicleAuthRepo:
    def __init__(
        self,
        records: Optional[Dict[str, VehicleAuthorizationRecord]] = None,
        raise_on_query: bool = False,
    ) -> None:
        self.records = dict(records or {})
        self.raise_on_query = raise_on_query
        self.queries: List[str] = []

    def find_by_plate(self, normalized_plate: str) -> Optional[VehicleAuthorizationRecord]:
        self.queries.append(normalized_plate)
        if self.raise_on_query:
            raise DatabaseConnectionError("Simulated PostgreSQL connection failure")
        return self.records.get(normalized_plate)

    def list_all_vehicles(self) -> List[VehicleAuthorizationRecord]:
        if self.raise_on_query:
            raise DatabaseConnectionError("Simulated PostgreSQL connection failure")
        return list(self.records.values())


class InMemoryAccessEventRepo:
    def __init__(self, raise_on_persist: bool = False) -> None:
        self.raise_on_persist = raise_on_persist
        self.events: List[Dict[str, Any]] = []

    def persist_access_event(self, data: AccessEventInsertDTO) -> UUID:
        if self.raise_on_persist:
            raise DatabasePersistenceError("Simulated failure inserting into evento_acceso")
        ev_id = uuid4()
        self.events.append(
            {
                "id_evento_acceso": str(ev_id),
                "placa_efectiva": data.placa_efectiva,
                "resultado_acceso": data.resultado_acceso,
                "motivo_decision": data.motivo_decision,
                "tipo_movimiento": data.tipo_movimiento,
                "tipo_acceso": data.tipo_acceso,
                "id_deteccion": str(data.id_deteccion) if data.id_deteccion else None,
                "id_vehiculo": str(data.id_vehiculo) if data.id_vehiculo else None,
                "observaciones": data.observaciones,
            }
        )
        return ev_id

    def list_recent_events(self, limit: int = 20) -> List[Dict[str, Any]]:
        return list(reversed(self.events[-limit:]))


def _build_authorized_rkb381b_record() -> VehicleAuthorizationRecord:
    return VehicleAuthorizationRecord(
        id_vehiculo=UUID("00000000-0000-0000-0003-000000000001"),
        placa="RKB381B",
        tipo_vehiculo="AUTOMOVIL",
        vehiculo_activo=True,
        id_persona_vehiculo=UUID("00000000-0000-0000-0004-000000000001"),
        tipo_relacion="PROPIETARIO",
        autorizado=True,
        fecha_baja=None,
        id_persona=UUID("00000000-0000-0000-0001-000000000021"),
        nombre="Perez",
        ap_paterno="Medina",
        ap_materno="Yair",
        persona_activa=True,
        matricula_escolar="22090630",
        semestre=8,
        grupo="A",
        carrera_clave="ISC",
        carrera_nombre="Ingeniería en Sistemas Computacionales",
    )


class TestPlateNormalizationAndCandidateSelection(unittest.TestCase):
    def test_normalization_strips_hyphens_and_spaces_without_silent_substitutions(self) -> None:
        self.assertEqual(normalize_plate_text("RKB-381-B"), "RKB381B")
        self.assertEqual(normalize_plate_text("rkb 381 b"), "RKB381B")
        self.assertEqual(normalize_plate_text("A42–KRM"), "A42KRM")
        # Verifica que O/0 e I/1 NO se sustituyan silenciosamente
        self.assertEqual(normalize_plate_text("B8-0O-5S-1I"), "B80O5S1I")

    def test_valid_normalized_plate_rejects_state_headers_and_noise(self) -> None:
        self.assertTrue(is_valid_normalized_plate("RKB381B"))
        self.assertTrue(is_valid_normalized_plate("A42KRM"))
        self.assertFalse(is_valid_normalized_plate("NUEVOLEON"))
        self.assertFalse(is_valid_normalized_plate("CDMX"))
        self.assertFalse(is_valid_normalized_plate("MUESTRAVIGIA"))
        self.assertFalse(is_valid_normalized_plate("6"))
        self.assertFalse(is_valid_normalized_plate(""))

    def test_select_best_plate_candidate_filters_state_banners(self) -> None:
        dets = [
            {"text": "NUEVO LEÓN", "confidence": 0.96, "bbox_area_px2": 900.0},
            {"text": "RKB-381-B", "confidence": 0.994, "bbox_area_px2": 4200.0},
            {"text": "MUESTRA VIGÍA", "confidence": 0.89, "bbox_area_px2": 750.0},
        ]
        res = select_best_plate_candidate(dets, min_confidence=0.60)
        self.assertTrue(res.is_readable)
        self.assertEqual(res.raw_text, "RKB-381-B")
        self.assertEqual(res.normalized_text, "RKB381B")
        self.assertEqual(res.confidence, 0.994)


class TestNegativeValidationsAndSafetyInvariants(unittest.TestCase):
    """FASE 5 — Validación Negativa y Reglas Fail-Closed."""

    def setUp(self) -> None:
        self.fake_serial = FakeSerialPort()
        self.arduino_svc = ArduinoService(
            port="COM12",
            startup_delay=0.0,
            serial_factory=lambda **kwargs: self.fake_serial,
        )
        self.barrier = BarrierHardwareController(
            arduino_service=self.arduino_svc,
            open_duration_seconds=0.15,
        )
        self.barrier.initialize_closed()
        # Limpiar el comando '0' inicial para auditar exactamente los comandos de cada prueba
        self.fake_serial.written_payloads.clear()

    def tearDown(self) -> None:
        self.barrier.shutdown()

    def test_unregistered_plate_denies_access_and_never_opens_barrier(self) -> None:
        """1. Una matrícula inexistente no abre la barrera y persiste DENEGADO (PLACA_NO_REGISTRADA)."""
        veh_repo = InMemoryVehicleAuthRepo({"RKB381B": _build_authorized_rkb381b_record()})
        ev_repo = InMemoryAccessEventRepo()
        orch = AccessControlOrchestrator(
            authorization_service=AccessAuthorizationService(veh_repo),
            access_event_repository=ev_repo,
            barrier_controller=self.barrier,
        )

        vr = VisionResult(
            status=VisionStatus.VEHICLE_DETECTED_PLATE_READ,
            vehicle_detected=True,
            vehicle_confidence=0.92,
            vehicle_type_pred="AUTOMOVIL",
            plate_located=True,
            plate_text="A42KRM",
            plate_confidence=0.98,
        )
        out = orch.process_vision_observation(
            codigo_camara="CAM-ENTRADA",
            tipo_movimiento="ENTRADA",
            vision_result=vr,
            id_deteccion=uuid4(),
            raw_plate_text="A42-KRM",
        )

        self.assertEqual(out["resultado_acceso"], "DENEGADO")
        self.assertEqual(out["motivo_decision"], "PLACA_NO_REGISTRADA")
        self.assertEqual(out["authorization_status"], "NO_AUTORIZADO")
        self.assertTrue(out["transaction_persisted"])
        self.assertEqual(len(ev_repo.events), 1)
        self.assertNotIn(b"1", self.fake_serial.written_payloads)
        self.assertEqual(self.barrier.state, "CLOSED")

    def test_unauthorized_vehicle_denies_access_and_never_opens_barrier(self) -> None:
        """2. Un vehículo registrado pero sin autorización activa no abre la barrera."""
        unauth_record = VehicleAuthorizationRecord(
            id_vehiculo=UUID("00000000-0000-0000-0003-000000000001"),
            placa="RKB381B",
            tipo_vehiculo="AUTOMOVIL",
            vehiculo_activo=True,
            id_persona_vehiculo=UUID("00000000-0000-0000-0004-000000000001"),
            tipo_relacion="PROPIETARIO",
            autorizado=False,  # No autorizado
            id_persona=UUID("00000000-0000-0000-0001-000000000021"),
            nombre="Perez",
            ap_paterno="Medina",
            ap_materno="Yair",
            persona_activa=True,
        )
        veh_repo = InMemoryVehicleAuthRepo({"RKB381B": unauth_record})
        ev_repo = InMemoryAccessEventRepo()
        orch = AccessControlOrchestrator(
            authorization_service=AccessAuthorizationService(veh_repo),
            access_event_repository=ev_repo,
            barrier_controller=self.barrier,
        )

        vr = VisionResult(
            status=VisionStatus.VEHICLE_DETECTED_PLATE_READ,
            vehicle_detected=True,
            vehicle_confidence=0.91,
            vehicle_type_pred="AUTOMOVIL",
            plate_located=True,
            plate_text="RKB381B",
            plate_confidence=0.99,
        )
        out = orch.process_vision_observation(
            codigo_camara="CAM-ENTRADA",
            tipo_movimiento="ENTRADA",
            vision_result=vr,
            id_deteccion=uuid4(),
            raw_plate_text="RKB-381-B",
        )

        self.assertEqual(out["resultado_acceso"], "DENEGADO")
        self.assertEqual(out["motivo_decision"], "SIN_ASOCIACION_AUTORIZADA")
        self.assertEqual(out["authorization_status"], "NO_AUTORIZADO")
        self.assertTrue(out["transaction_persisted"])
        self.assertNotIn(b"1", self.fake_serial.written_payloads)
        self.assertEqual(self.barrier.state, "CLOSED")

    def test_failed_postgres_query_or_persistence_never_opens_barrier(self) -> None:
        """3. Una consulta fallida a PostgreSQL o fallo al guardar transacción jamás abre la barrera."""
        # Caso A: Fallo al consultar vehículo
        veh_repo_fail = InMemoryVehicleAuthRepo(raise_on_query=True)
        ev_repo = InMemoryAccessEventRepo()
        orch_a = AccessControlOrchestrator(
            authorization_service=AccessAuthorizationService(veh_repo_fail),
            access_event_repository=ev_repo,
            barrier_controller=self.barrier,
        )
        vr = VisionResult(
            status=VisionStatus.VEHICLE_DETECTED_PLATE_READ,
            vehicle_detected=True,
            vehicle_confidence=0.95,
            vehicle_type_pred="AUTOMOVIL",
            plate_located=True,
            plate_text="RKB381B",
            plate_confidence=0.99,
        )
        out_a = orch_a.process_vision_observation(
            codigo_camara="CAM-ENTRADA",
            tipo_movimiento="ENTRADA",
            vision_result=vr,
            id_deteccion=uuid4(),
        )
        self.assertEqual(out_a["ui_state"], AccessState.ERROR_BASE_DATOS.value)
        self.assertFalse(out_a["transaction_persisted"])
        self.assertNotIn(b"1", self.fake_serial.written_payloads)

        # Caso B: Consulta exitosa pero falla el INSERT en evento_acceso
        veh_repo_ok = InMemoryVehicleAuthRepo({"RKB381B": _build_authorized_rkb381b_record()})
        ev_repo_fail = InMemoryAccessEventRepo(raise_on_persist=True)
        orch_b = AccessControlOrchestrator(
            authorization_service=AccessAuthorizationService(veh_repo_ok),
            access_event_repository=ev_repo_fail,
            barrier_controller=self.barrier,
        )
        out_b = orch_b.process_vision_observation(
            codigo_camara="CAM-ENTRADA",
            tipo_movimiento="ENTRADA",
            vision_result=vr,
            id_deteccion=uuid4(),
        )
        self.assertEqual(out_b["ui_state"], AccessState.ERROR_BASE_DATOS.value)
        self.assertFalse(out_b["transaction_persisted"])
        self.assertNotIn(b"1", self.fake_serial.written_payloads)
        self.assertEqual(self.barrier.state, "CLOSED")

    def test_disconnected_arduino_never_reports_false_positive_opening(self) -> None:
        """4. Un Arduino desconectado no genera un falso resultado de apertura."""
        self.fake_serial.fail_on_write = True
        veh_repo = InMemoryVehicleAuthRepo({"RKB381B": _build_authorized_rkb381b_record()})
        ev_repo = InMemoryAccessEventRepo()
        orch = AccessControlOrchestrator(
            authorization_service=AccessAuthorizationService(veh_repo),
            access_event_repository=ev_repo,
            barrier_controller=self.barrier,
        )
        vr = VisionResult(
            status=VisionStatus.VEHICLE_DETECTED_PLATE_READ,
            vehicle_detected=True,
            vehicle_confidence=0.95,
            vehicle_type_pred="AUTOMOVIL",
            plate_located=True,
            plate_text="RKB381B",
            plate_confidence=0.99,
        )
        out = orch.process_vision_observation(
            codigo_camara="CAM-ENTRADA",
            tipo_movimiento="ENTRADA",
            vision_result=vr,
            id_deteccion=uuid4(),
        )
        self.assertEqual(out["ui_state"], AccessState.ERROR_HARDWARE.value)
        self.assertFalse(out["actuation"]["ok"])
        self.assertFalse(out["actuation"]["command_sent"])
        self.assertEqual(out["barrier"]["barrier_state"], "ERROR_HARDWARE")

    def test_repeated_frames_do_not_duplicate_transactions_or_openings_and_auto_close_sends_0(self) -> None:
        """5. Fotogramas repetidos no duplican transacciones ni reinician el temporizador, y al finalizar envía '0'."""
        veh_repo = InMemoryVehicleAuthRepo({"RKB381B": _build_authorized_rkb381b_record()})
        ev_repo = InMemoryAccessEventRepo()
        orch = AccessControlOrchestrator(
            authorization_service=AccessAuthorizationService(veh_repo),
            access_event_repository=ev_repo,
            barrier_controller=self.barrier,
            same_plate_cooldown_seconds=10.0,
        )
        vr = VisionResult(
            status=VisionStatus.VEHICLE_DETECTED_PLATE_READ,
            vehicle_detected=True,
            vehicle_confidence=0.96,
            vehicle_type_pred="AUTOMOVIL",
            plate_located=True,
            plate_text="RKB381B",
            plate_confidence=0.99,
        )

        # Frame 1 -> Autoriza, persiste 1 transacción, envía '1'
        out1 = orch.process_vision_observation(
            codigo_camara="CAM-ENTRADA",
            tipo_movimiento="ENTRADA",
            vision_result=vr,
            id_deteccion=uuid4(),
            raw_plate_text="RKB-381-B",
        )
        self.assertEqual(out1["resultado_acceso"], "PERMITIDO")
        self.assertEqual(out1["owner_name"], "Perez Medina Yair")
        self.assertTrue(out1["transaction_persisted"])
        self.assertFalse(out1["duplicate_suppressed"])
        self.assertEqual(self.fake_serial.written_payloads, [b"1"])
        self.assertEqual(self.barrier.state, "OPEN")

        # Frames 2..6 del mismo vehículo -> Suprimidos por idempotencia, no envían '1' ni insertan en BD
        for _ in range(5):
            out_dup = orch.process_vision_observation(
                codigo_camara="CAM-ENTRADA",
                tipo_movimiento="ENTRADA",
                vision_result=vr,
                id_deteccion=uuid4(),
                raw_plate_text="RKB-381-B",
            )
            self.assertTrue(out_dup["duplicate_suppressed"])
            self.assertEqual(out_dup["id_evento_acceso"], out1["id_evento_acceso"])

        self.assertEqual(len(ev_repo.events), 1)
        self.assertEqual(self.fake_serial.written_payloads, [b"1"])

        # Esperar a que concluya el temporizador (0.15s en test) y verificar envío de '0'
        time.sleep(0.30)
        self.assertEqual(self.barrier.state, "CLOSED")
        self.assertEqual(self.fake_serial.written_payloads, [b"1", b"0"])


if __name__ == "__main__":
    unittest.main()
