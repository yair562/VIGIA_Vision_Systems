"""
VIGIA_Automation.access_service
===============================
Motor determinista de reglas de autorización vehicular para VIGÍA Vision Systems
(VISION-IOT-05).

Reglas obligatorias:
1. PostgreSQL es la única fuente de verdad para la autorización.
2. Si existe error de cámara, error de visión, error de OCR, matrícula vacía
   o sintácticamente inválida, o fallo de PostgreSQL, la evaluación es
   estrictamente FAIL-CLOSED (DENEGADO, sin comando de apertura).
3. Solo emite `AccessResult.PERMITIDO` cuando el vehículo existe en PostgreSQL,
   `vehiculo.activo == True`, posee vínculo vigente en `persona_vehiculo` con
   `autorizado == True` y `fecha_baja is None`, y la persona asociada tiene
   `persona.activo == True`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional
from uuid import UUID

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
    IVehicleAuthorizationRepository,
    VehicleAuthorizationRecord,
)
from VIGIA_Vision.plate_recognition.recognizer import (
    is_valid_normalized_plate,
    normalize_plate_text,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AccessEvaluationResult:
    """
    Resultado enriquecido de la evaluación de reglas de acceso vehicular.
    """

    decision: AccessDecision
    vehicle_record: Optional[VehicleAuthorizationRecord] = None
    raw_plate_text: Optional[str] = None
    normalized_plate: Optional[str] = None
    should_persist_transaction: bool = False
    should_open_barrier: bool = False
    db_error: Optional[str] = None

    @property
    def owner_name(self) -> Optional[str]:
        return self.vehicle_record.nombre_propietario if self.vehicle_record else None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "result": self.decision.result.value,
            "motivo": self.decision.motivo.value,
            "ui_state": self.decision.ui_state.value,
            "ui_message": self.decision.ui_state.mensaje_guardia(),
            "tipo_movimiento": self.decision.tipo_movimiento.value,
            "tipo_acceso": self.decision.tipo_acceso.value,
            "raw_plate_text": self.raw_plate_text,
            "normalized_plate": self.normalized_plate,
            "placa_efectiva": self.decision.placa_efectiva,
            "id_vehiculo": str(self.decision.id_vehiculo) if self.decision.id_vehiculo else None,
            "id_deteccion": str(self.decision.id_deteccion) if self.decision.id_deteccion else None,
            "owner_name": self.owner_name,
            "vehicle_record": self.vehicle_record.to_dict() if self.vehicle_record else None,
            "should_persist_transaction": self.should_persist_transaction,
            "should_open_barrier": self.should_open_barrier,
            "hardware_command": self.decision.hardware_command,
            "observaciones": self.decision.observaciones,
            "db_error": self.db_error,
        }


class AccessAuthorizationService:
    """
    Servicio de evaluación de permisos de acceso vehicular contra PostgreSQL.
    """

    def __init__(self, vehicle_repository: IVehicleAuthorizationRepository) -> None:
        self._vehicle_repo = vehicle_repository

    def evaluate(
        self,
        vision_result: VisionResult,
        *,
        tipo_movimiento: TipoMovimiento = TipoMovimiento.ENTRADA,
        id_deteccion: Optional[UUID] = None,
        raw_plate_text: Optional[str] = None,
    ) -> AccessEvaluationResult:
        """
        Evalúa un ``VisionResult`` contra PostgreSQL y produce un ``AccessEvaluationResult``
        estrictamente fail-closed.
        """
        # 1. Errores técnicos de cámara o motor de visión -> Fail-Closed sin transacción
        if vision_result.status == VisionStatus.CAMERA_ERROR:
            dec = AccessDecision(
                result=AccessResult.DENEGADO,
                motivo=MotivoDecision.PLACA_ILEGIBLE_MANUAL,
                tipo_movimiento=tipo_movimiento,
                tipo_acceso=TipoAcceso.AUTOMATICO,
                ui_state=AccessState.ERROR_CAMARA,
                id_deteccion=id_deteccion,
                observaciones="Fallo técnico de captura de cámara.",
                hardware_command=None,
            )
            return AccessEvaluationResult(
                decision=dec,
                should_persist_transaction=False,
                should_open_barrier=False,
            )

        if vision_result.status == VisionStatus.VISION_ERROR:
            dec = AccessDecision(
                result=AccessResult.DENEGADO,
                motivo=MotivoDecision.PLACA_ILEGIBLE_MANUAL,
                tipo_movimiento=tipo_movimiento,
                tipo_acceso=TipoAcceso.AUTOMATICO,
                ui_state=AccessState.ERROR_VISION,
                id_deteccion=id_deteccion,
                observaciones="Fallo técnico en inferencia de visión.",
                hardware_command=None,
            )
            return AccessEvaluationResult(
                decision=dec,
                should_persist_transaction=False,
                should_open_barrier=False,
            )

        # 2. Sin vehículo en ROI
        if not vision_result.vehicle_detected or vision_result.status == VisionStatus.NO_VEHICLE_DETECTED:
            dec = AccessDecision(
                result=AccessResult.DENEGADO,
                motivo=MotivoDecision.PLACA_ILEGIBLE_MANUAL,
                tipo_movimiento=tipo_movimiento,
                tipo_acceso=TipoAcceso.AUTOMATICO,
                ui_state=AccessState.VEHICULO_NO_DETECTADO,
                id_deteccion=id_deteccion,
                hardware_command=None,
            )
            return AccessEvaluationResult(
                decision=dec,
                should_persist_transaction=False,
                should_open_barrier=False,
            )

        # 3. Vehículo detectado pero sin matrícula legible o válida
        candidate_raw = raw_plate_text if raw_plate_text is not None else vision_result.plate_text
        normalized = normalize_plate_text(vision_result.plate_text or candidate_raw)

        if (
            vision_result.status != VisionStatus.VEHICLE_DETECTED_PLATE_READ
            or not vision_result.has_readable_plate
            or not is_valid_normalized_plate(normalized)
        ):
            dec = AccessDecision(
                result=AccessResult.DENEGADO,
                motivo=MotivoDecision.PLACA_ILEGIBLE_MANUAL,
                tipo_movimiento=tipo_movimiento,
                tipo_acceso=TipoAcceso.AUTOMATICO,
                ui_state=AccessState.PLACA_ILEGIBLE,
                id_deteccion=id_deteccion,
                placa_efectiva=None,
                observaciones="Vehículo detectado con matrícula ilegible o incierta.",
                hardware_command=None,
            )
            return AccessEvaluationResult(
                decision=dec,
                raw_plate_text=candidate_raw,
                normalized_plate=normalized or None,
                should_persist_transaction=False,
                should_open_barrier=False,
            )

        # 4. Consulta de autorización en PostgreSQL (fuente única de verdad)
        try:
            record = self._vehicle_repo.find_by_plate(normalized)
        except Exception as db_exc:
            logger.error(
                "Error de PostgreSQL al consultar autorización para matrícula '%s': %s",
                normalized,
                db_exc,
            )
            dec = AccessDecision(
                result=AccessResult.DENEGADO,
                motivo=MotivoDecision.PLACA_NO_REGISTRADA,
                tipo_movimiento=tipo_movimiento,
                tipo_acceso=TipoAcceso.AUTOMATICO,
                ui_state=AccessState.ERROR_BASE_DATOS,
                id_deteccion=id_deteccion,
                placa_efectiva=normalized,
                observaciones=f"Error al consultar base de datos: {db_exc}",
                hardware_command=None,
            )
            return AccessEvaluationResult(
                decision=dec,
                raw_plate_text=candidate_raw,
                normalized_plate=normalized,
                should_persist_transaction=False,
                should_open_barrier=False,
                db_error=str(db_exc),
            )

        # 5. Matrícula no existe en PostgreSQL -> DENIED (PLACA_NO_REGISTRADA)
        if record is None:
            dec = AccessDecision(
                result=AccessResult.DENEGADO,
                motivo=MotivoDecision.PLACA_NO_REGISTRADA,
                tipo_movimiento=tipo_movimiento,
                tipo_acceso=TipoAcceso.AUTOMATICO,
                ui_state=AccessState.PLACA_NO_REGISTRADA,
                id_vehiculo=None,
                id_deteccion=id_deteccion,
                placa_efectiva=normalized,
                observaciones=f"Matrícula '{normalized}' no registrada en el padrón vehicular.",
                hardware_command=None,
            )
            return AccessEvaluationResult(
                decision=dec,
                vehicle_record=None,
                raw_plate_text=candidate_raw,
                normalized_plate=normalized,
                should_persist_transaction=True,
                should_open_barrier=False,
            )

        # 6. Vehículo registrado pero dado de baja / inactivo -> DENIED (VEHICULO_INACTIVO)
        if not record.vehiculo_activo:
            dec = AccessDecision(
                result=AccessResult.DENEGADO,
                motivo=MotivoDecision.VEHICULO_INACTIVO,
                tipo_movimiento=tipo_movimiento,
                tipo_acceso=TipoAcceso.AUTOMATICO,
                ui_state=AccessState.VEHICULO_INACTIVO,
                id_vehiculo=record.id_vehiculo,
                id_deteccion=id_deteccion,
                placa_efectiva=normalized,
                observaciones=f"Vehículo '{normalized}' marcado como inactivo.",
                hardware_command=None,
            )
            return AccessEvaluationResult(
                decision=dec,
                vehicle_record=record,
                raw_plate_text=candidate_raw,
                normalized_plate=normalized,
                should_persist_transaction=True,
                should_open_barrier=False,
            )

        # 7. Sin vínculo vigente o no autorizado en persona_vehiculo -> DENIED (SIN_ASOCIACION_AUTORIZADA)
        if (
            record.id_persona_vehiculo is None
            or not record.autorizado
            or record.fecha_baja is not None
        ):
            dec = AccessDecision(
                result=AccessResult.DENEGADO,
                motivo=MotivoDecision.SIN_ASOCIACION_AUTORIZADA,
                tipo_movimiento=tipo_movimiento,
                tipo_acceso=TipoAcceso.AUTOMATICO,
                ui_state=AccessState.SIN_AUTORIZACION,
                id_vehiculo=record.id_vehiculo,
                id_deteccion=id_deteccion,
                placa_efectiva=normalized,
                observaciones=f"Vehículo '{normalized}' sin asociación autorizada vigente.",
                hardware_command=None,
            )
            return AccessEvaluationResult(
                decision=dec,
                vehicle_record=record,
                raw_plate_text=candidate_raw,
                normalized_plate=normalized,
                should_persist_transaction=True,
                should_open_barrier=False,
            )

        # 8. Propietario / persona inactiva -> DENIED (PERSONA_INACTIVA)
        if not record.persona_activa:
            dec = AccessDecision(
                result=AccessResult.DENEGADO,
                motivo=MotivoDecision.PERSONA_INACTIVA,
                tipo_movimiento=tipo_movimiento,
                tipo_acceso=TipoAcceso.AUTOMATICO,
                ui_state=AccessState.SIN_AUTORIZACION,
                id_vehiculo=record.id_vehiculo,
                id_deteccion=id_deteccion,
                placa_efectiva=normalized,
                observaciones=f"Propietario '{record.nombre_propietario or 'N/D'}' inactivo.",
                hardware_command=None,
            )
            return AccessEvaluationResult(
                decision=dec,
                vehicle_record=record,
                raw_plate_text=candidate_raw,
                normalized_plate=normalized,
                should_persist_transaction=True,
                should_open_barrier=False,
            )

        # 9. Vehículo y propietario activos con autorización confirmada -> PERMITIDO (OPEN)
        owner_desc = record.nombre_propietario or "Propietario Autorizado"
        if record.matricula_escolar:
            owner_desc = f"{owner_desc} (Matrícula: {record.matricula_escolar})"

        dec = AccessDecision(
            result=AccessResult.PERMITIDO,
            motivo=MotivoDecision.VEHICULO_AUTORIZADO,
            tipo_movimiento=tipo_movimiento,
            tipo_acceso=TipoAcceso.AUTOMATICO,
            ui_state=AccessState.ACCESO_PERMITIDO,
            id_vehiculo=record.id_vehiculo,
            id_deteccion=id_deteccion,
            placa_efectiva=normalized,
            observaciones=f"Acceso autorizado a {owner_desc}.",
            hardware_command="1",
        )
        return AccessEvaluationResult(
            decision=dec,
            vehicle_record=record,
            raw_plate_text=candidate_raw,
            normalized_plate=normalized,
            should_persist_transaction=True,
            should_open_barrier=True,
        )
