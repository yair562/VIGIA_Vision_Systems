"""
VIGIA_Core.repository.access_repository
=======================================
Repositorios relacionales para consulta de autorización vehicular (`vehiculo`,
`persona_vehiculo`, `persona`, `alumno`, `carrera`, `administrativo`) y
persistencia transaccional de eventos de acceso (`evento_acceso`) sobre
PostgreSQL 16 (esquema V001–V004 sin modificaciones DDL).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable
from uuid import UUID

from VIGIA_Core.repository.connection_pool import borrow_pooled_connection
from VIGIA_Core.repository.detection_repository import (
    DatabaseConnectionError,
    DatabasePersistenceError,
)

logger = logging.getLogger(__name__)

# Motivos permitidos por ck_evento_acceso_motivo en V001__baseline_schema.sql
_DDL_V1_MOTIVOS_DECISION = frozenset(
    {
        "VEHICULO_AUTORIZADO",
        "VISITA_JUSTIFICADA",
        "PLACA_NO_REGISTRADA",
        "SIN_ASOCIACION_AUTORIZADA",
        "VEHICULO_INACTIVO",
        "PERSONA_INACTIVA",
        "APERTURA_EMERGENCIA",
        "PLACA_ILEGIBLE_MANUAL",
        "TIMEOUT_PASO",
        "OBSTACULO_SENSOR",
    }
)


@dataclass(frozen=True)
class VehicleAuthorizationRecord:
    """
    Proyección inmutable de un vehículo registrado en PostgreSQL junto con
    su propietario/responsable y el estado de su autorización vigente.
    """

    id_vehiculo: UUID
    placa: str
    tipo_vehiculo: str
    vehiculo_activo: bool
    marca: Optional[str] = None
    modelo: Optional[str] = None
    color: Optional[str] = None
    id_persona_vehiculo: Optional[UUID] = None
    tipo_relacion: Optional[str] = None
    autorizado: bool = False
    fecha_alta: Optional[datetime] = None
    fecha_baja: Optional[datetime] = None
    id_persona: Optional[UUID] = None
    nombre: Optional[str] = None
    ap_paterno: Optional[str] = None
    ap_materno: Optional[str] = None
    persona_activa: bool = False
    matricula_escolar: Optional[str] = None
    semestre: Optional[int] = None
    grupo: Optional[str] = None
    carrera_clave: Optional[str] = None
    carrera_nombre: Optional[str] = None
    num_empleado: Optional[str] = None
    departamento: Optional[str] = None

    @property
    def nombre_propietario(self) -> Optional[str]:
        """Nombre completo formateado del propietario o titular asociado."""
        parts = [
            p.strip()
            for p in (self.nombre, self.ap_paterno, self.ap_materno)
            if p and str(p).strip()
        ]
        return " ".join(parts) if parts else None

    @property
    def tipo_persona(self) -> str:
        if self.matricula_escolar:
            return "ALUMNO"
        if self.num_empleado:
            return "ADMINISTRATIVO"
        if self.id_persona is not None:
            return "PERSONA"
        return "SIN_ASOCIAR"

    @property
    def is_authorized(self) -> bool:
        """
        True si y solo si:
        1. El vehículo está activo (`vehiculo.activo = TRUE`).
        2. Existe vínculo vigente en `persona_vehiculo` (`fecha_baja IS NULL` y `autorizado = TRUE`).
        3. La persona asociada existe y está activa (`persona.activo = TRUE`).
        """
        return bool(
            self.vehiculo_activo
            and self.id_persona_vehiculo is not None
            and self.autorizado
            and self.fecha_baja is None
            and self.id_persona is not None
            and self.persona_activa
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id_vehiculo": str(self.id_vehiculo),
            "placa": self.placa,
            "tipo_vehiculo": self.tipo_vehiculo,
            "vehiculo_activo": self.vehiculo_activo,
            "id_persona_vehiculo": str(self.id_persona_vehiculo) if self.id_persona_vehiculo else None,
            "tipo_relacion": self.tipo_relacion,
            "autorizado": self.autorizado,
            "id_persona": str(self.id_persona) if self.id_persona else None,
            "nombre_propietario": self.nombre_propietario,
            "persona_activa": self.persona_activa,
            "tipo_persona": self.tipo_persona,
            "matricula_escolar": self.matricula_escolar,
            "carrera_clave": self.carrera_clave,
            "carrera_nombre": self.carrera_nombre,
            "semestre": self.semestre,
            "grupo": self.grupo,
            "is_authorized": self.is_authorized,
        }


@dataclass(frozen=True)
class AccessEventInsertDTO:
    """
    Datos estructurados para insertar una transacción en la tabla ``evento_acceso``
    de ``V001__baseline_schema.sql``.
    """

    tipo_movimiento: str
    tipo_acceso: str
    resultado_acceso: str
    motivo_decision: str
    id_deteccion: Optional[UUID] = None
    id_vehiculo: Optional[UUID] = None
    id_usuario_operador: Optional[UUID] = None
    placa_efectiva: Optional[str] = None
    observaciones: Optional[str] = None
    fecha_hora: Optional[datetime] = None

    def __post_init__(self) -> None:
        if self.tipo_movimiento not in ("ENTRADA", "SALIDA"):
            raise ValueError(f"tipo_movimiento inválido: {self.tipo_movimiento!r}")
        if self.tipo_acceso not in ("AUTOMATICO", "MANUAL_SUPERVISADO"):
            raise ValueError(f"tipo_acceso inválido: {self.tipo_acceso!r}")
        if self.resultado_acceso not in ("PERMITIDO", "DENEGADO"):
            raise ValueError(f"resultado_acceso inválido: {self.resultado_acceso!r}")
        if self.motivo_decision not in _DDL_V1_MOTIVOS_DECISION:
            raise ValueError(f"motivo_decision inválido para DDL V1: {self.motivo_decision!r}")
        if self.tipo_acceso == "MANUAL_SUPERVISADO" and self.id_usuario_operador is None:
            raise ValueError("MANUAL_SUPERVISADO requiere id_usuario_operador no nulo.")
        if self.placa_efectiva is not None:
            p = self.placa_efectiva
            if not p or p != p.upper().strip() or " " in p or "-" in p:
                raise ValueError(
                    f"placa_efectiva={p!r} debe estar normalizada (mayúsculas, sin espacios ni guiones)."
                )
        if self.observaciones is not None:
            obs = self.observaciones.strip()
            object.__setattr__(self, "observaciones", obs if obs else None)
        if self.fecha_hora is not None and self.fecha_hora.tzinfo is None:
            raise ValueError("fecha_hora debe incluir zona horaria (UTC).")


@runtime_checkable
class IVehicleAuthorizationRepository(Protocol):
    """Contrato para consulta de vehículos y autorizaciones en PostgreSQL."""

    def find_by_plate(self, normalized_plate: str) -> Optional[VehicleAuthorizationRecord]:
        """Busca un vehículo por su matrícula normalizada y retorna su estado de autorización."""
        ...  # pragma: no cover

    def list_all_vehicles(self) -> List[VehicleAuthorizationRecord]:
        """Lista todos los vehículos registrados y sus propietarios asociados."""
        ...  # pragma: no cover


@runtime_checkable
class IAccessEventRepository(Protocol):
    """Contrato para persistencia y consulta de transacciones en `evento_acceso`."""

    def persist_access_event(self, data: AccessEventInsertDTO) -> UUID:
        """Inserta una transacción en `evento_acceso` y retorna `id_evento_acceso`."""
        ...  # pragma: no cover

    def list_recent_events(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Consulta las transacciones de acceso más recientes registradas en PostgreSQL."""
        ...  # pragma: no cover


_FIND_VEHICLE_BY_PLATE_SQL = """
    SELECT
        v.id_vehiculo,
        v.placa,
        v.tipo_vehiculo,
        v.vehiculo_activo,
        v.marca,
        v.modelo,
        v.color,
        pv.id_persona_vehiculo,
        pv.tipo_relacion,
        COALESCE(pv.autorizado, FALSE) AS autorizado,
        pv.fecha_alta,
        pv.fecha_baja,
        p.id_persona,
        p.nombre,
        p.ap_paterno,
        p.ap_materno,
        COALESCE(p.activo, FALSE) AS persona_activa,
        a.matricula AS matricula_escolar,
        a.semestre,
        a.grupo,
        c.clave AS carrera_clave,
        c.nombre AS carrera_nombre,
        adm.num_empleado,
        adm.departamento
    FROM (
        SELECT
            id_vehiculo,
            placa,
            tipo_vehiculo,
            activo AS vehiculo_activo,
            marca,
            modelo,
            color
        FROM vehiculo
        WHERE placa = %(placa)s
    ) v
    LEFT JOIN LATERAL (
        SELECT
            pv_in.id_persona_vehiculo,
            pv_in.id_persona,
            pv_in.id_vehiculo,
            pv_in.tipo_relacion,
            pv_in.autorizado,
            pv_in.fecha_alta,
            pv_in.fecha_baja
        FROM persona_vehiculo pv_in
        LEFT JOIN persona p_in ON p_in.id_persona = pv_in.id_persona
        WHERE pv_in.id_vehiculo = v.id_vehiculo
        ORDER BY
            (pv_in.fecha_baja IS NULL) DESC,
            pv_in.autorizado DESC,
            COALESCE(p_in.activo, FALSE) DESC,
            pv_in.fecha_alta DESC
        LIMIT 1
    ) pv ON TRUE
    LEFT JOIN persona p ON p.id_persona = pv.id_persona
    LEFT JOIN alumno a ON a.id_persona = p.id_persona
    LEFT JOIN carrera c ON c.id_carrera = a.id_carrera
    LEFT JOIN administrativo adm ON adm.id_persona = p.id_persona;
"""

_LIST_ALL_VEHICLES_SQL = """
    SELECT
        v.id_vehiculo,
        v.placa,
        v.tipo_vehiculo,
        v.activo AS vehiculo_activo,
        v.marca,
        v.modelo,
        v.color,
        pv.id_persona_vehiculo,
        pv.tipo_relacion,
        COALESCE(pv.autorizado, FALSE) AS autorizado,
        pv.fecha_alta,
        pv.fecha_baja,
        p.id_persona,
        p.nombre,
        p.ap_paterno,
        p.ap_materno,
        COALESCE(p.activo, FALSE) AS persona_activa,
        a.matricula AS matricula_escolar,
        a.semestre,
        a.grupo,
        c.clave AS carrera_clave,
        c.nombre AS carrera_nombre,
        adm.num_empleado,
        adm.departamento
    FROM vehiculo v
    LEFT JOIN LATERAL (
        SELECT
            pv_in.id_persona_vehiculo,
            pv_in.id_persona,
            pv_in.id_vehiculo,
            pv_in.tipo_relacion,
            pv_in.autorizado,
            pv_in.fecha_alta,
            pv_in.fecha_baja
        FROM persona_vehiculo pv_in
        LEFT JOIN persona p_in ON p_in.id_persona = pv_in.id_persona
        WHERE pv_in.id_vehiculo = v.id_vehiculo
        ORDER BY
            (pv_in.fecha_baja IS NULL) DESC,
            pv_in.autorizado DESC,
            COALESCE(p_in.activo, FALSE) DESC,
            pv_in.fecha_alta DESC
        LIMIT 1
    ) pv ON TRUE
    LEFT JOIN persona p ON p.id_persona = pv.id_persona
    LEFT JOIN alumno a ON a.id_persona = p.id_persona
    LEFT JOIN carrera c ON c.id_carrera = a.id_carrera
    LEFT JOIN administrativo adm ON adm.id_persona = p.id_persona
    ORDER BY v.placa ASC;
"""

_INSERT_EVENTO_ACCESO_SQL = """
    INSERT INTO evento_acceso (
        id_deteccion,
        id_vehiculo,
        id_usuario_operador,
        fecha_hora,
        placa_efectiva,
        tipo_movimiento,
        tipo_acceso,
        resultado_acceso,
        motivo_decision,
        observaciones
    ) VALUES (
        %(id_deteccion)s,
        %(id_vehiculo)s,
        %(id_usuario_operador)s,
        %(fecha_hora)s,
        %(placa_efectiva)s,
        %(tipo_movimiento)s,
        %(tipo_acceso)s,
        %(resultado_acceso)s,
        %(motivo_decision)s,
        %(observaciones)s
    )
    RETURNING id_evento_acceso;
"""

_LIST_RECENT_ACCESS_EVENTS_BY_CAMERA_SQL = """
    SELECT
        ea.id_evento_acceso,
        ea.id_deteccion,
        ea.id_vehiculo,
        ea.fecha_hora,
        ea.placa_efectiva,
        ea.tipo_movimiento,
        ea.tipo_acceso,
        ea.resultado_acceso,
        ea.motivo_decision,
        ea.observaciones,
        v.tipo_vehiculo,
        p.nombre,
        p.ap_paterno,
        p.ap_materno,
        a.matricula AS matricula_escolar,
        c.clave AS carrera_clave,
        c.nombre AS carrera_nombre,
        d.confianza_placa,
        d.confianza_vehiculo,
        d.ruta_evidencia_foto
    FROM evento_acceso ea
    JOIN deteccion d ON d.id_deteccion = ea.id_deteccion
    JOIN area_vision av ON av.id_area_vision = d.id_area_vision
    JOIN camara cam ON cam.id_camara = av.id_camara
    LEFT JOIN vehiculo v ON v.id_vehiculo = ea.id_vehiculo
    LEFT JOIN LATERAL (
        SELECT id_persona
        FROM persona_vehiculo
        WHERE id_vehiculo = ea.id_vehiculo
        ORDER BY (fecha_baja IS NULL) DESC, autorizado DESC, fecha_alta DESC
        LIMIT 1
    ) pv ON TRUE
    LEFT JOIN persona p ON p.id_persona = pv.id_persona
    LEFT JOIN alumno a ON a.id_persona = p.id_persona
    LEFT JOIN carrera c ON c.id_carrera = a.id_carrera
    WHERE UPPER(cam.codigo) = UPPER(%(codigo_camara)s)
    ORDER BY ea.fecha_hora DESC
    LIMIT %(limit)s;
"""

_LIST_RECENT_ACCESS_EVENTS_SQL = """
    SELECT
        ea.id_evento_acceso,
        ea.id_deteccion,
        ea.id_vehiculo,
        ea.fecha_hora,
        ea.placa_efectiva,
        ea.tipo_movimiento,
        ea.tipo_acceso,
        ea.resultado_acceso,
        ea.motivo_decision,
        ea.observaciones,
        v.tipo_vehiculo,
        p.nombre,
        p.ap_paterno,
        p.ap_materno,
        a.matricula AS matricula_escolar,
        c.clave AS carrera_clave,
        c.nombre AS carrera_nombre,
        d.confianza_placa,
        d.confianza_vehiculo,
        d.ruta_evidencia_foto
    FROM evento_acceso ea
    LEFT JOIN vehiculo v ON v.id_vehiculo = ea.id_vehiculo
    LEFT JOIN LATERAL (
        SELECT id_persona
        FROM persona_vehiculo
        WHERE id_vehiculo = ea.id_vehiculo
        ORDER BY (fecha_baja IS NULL) DESC, autorizado DESC, fecha_alta DESC
        LIMIT 1
    ) pv ON TRUE
    LEFT JOIN persona p ON p.id_persona = pv.id_persona
    LEFT JOIN alumno a ON a.id_persona = p.id_persona
    LEFT JOIN carrera c ON c.id_carrera = a.id_carrera
    LEFT JOIN deteccion d ON d.id_deteccion = ea.id_deteccion
    ORDER BY ea.fecha_hora DESC
    LIMIT %(limit)s;
"""


def _row_to_vehicle_record(row: Any) -> VehicleAuthorizationRecord:
    return VehicleAuthorizationRecord(
        id_vehiculo=UUID(str(row[0])),
        placa=str(row[1]),
        tipo_vehiculo=str(row[2]),
        vehiculo_activo=bool(row[3]),
        marca=row[4],
        modelo=row[5],
        color=row[6],
        id_persona_vehiculo=UUID(str(row[7])) if row[7] is not None else None,
        tipo_relacion=str(row[8]) if row[8] is not None else None,
        autorizado=bool(row[9]),
        fecha_alta=row[10],
        fecha_baja=row[11],
        id_persona=UUID(str(row[12])) if row[12] is not None else None,
        nombre=row[13],
        ap_paterno=row[14],
        ap_materno=row[15],
        persona_activa=bool(row[16]),
        matricula_escolar=str(row[17]) if row[17] is not None else None,
        semestre=int(row[18]) if row[18] is not None else None,
        grupo=str(row[19]) if row[19] is not None else None,
        carrera_clave=str(row[20]) if row[20] is not None else None,
        carrera_nombre=str(row[21]) if row[21] is not None else None,
        num_empleado=str(row[22]) if row[22] is not None else None,
        departamento=str(row[23]) if row[23] is not None else None,
    )


class PsycopgVehicleAuthorizationRepository:
    """Repositorio PostgreSQL de solo lectura para consultar vehículos y autorizaciones."""

    def __init__(self, dsn: str, connect_timeout: int = 5) -> None:
        self._dsn = dsn
        self._connect_timeout = connect_timeout
        try:
            import psycopg2

            self._psycopg2 = psycopg2
        except ImportError as exc:
            raise DatabaseConnectionError(f"psycopg2 no está instalado: {exc}") from exc

    def _get_connection(self) -> Any:
        try:
            return self._psycopg2.connect(self._dsn, connect_timeout=self._connect_timeout)
        except self._psycopg2.OperationalError as exc:
            raise DatabaseConnectionError(f"No se pudo conectar a PostgreSQL: {exc}") from exc

    def find_by_plate(self, normalized_plate: str) -> Optional[VehicleAuthorizationRecord]:
        if not normalized_plate or not isinstance(normalized_plate, str):
            return None
        clean_plate = normalized_plate.strip().upper()
        if not clean_plate:
            return None

        try:
            with borrow_pooled_connection(self._dsn, connect_timeout=self._connect_timeout) as conn:
                with conn:
                    with conn.cursor() as cur:
                        cur.execute(_FIND_VEHICLE_BY_PLATE_SQL, {"placa": clean_plate})
                        row = cur.fetchone()
                        if row is None:
                            return None
                        return _row_to_vehicle_record(row)
        except self._psycopg2.OperationalError as exc:
            raise DatabaseConnectionError(f"No se pudo conectar a PostgreSQL: {exc}") from exc
        except DatabaseConnectionError:
            raise
        except Exception as exc:
            raise DatabasePersistenceError(
                f"Error al consultar autorización vehicular para placa '{clean_plate}': {exc}"
            ) from exc

    def list_all_vehicles(self) -> List[VehicleAuthorizationRecord]:
        try:
            with borrow_pooled_connection(self._dsn, connect_timeout=self._connect_timeout) as conn:
                with conn:
                    with conn.cursor() as cur:
                        cur.execute(_LIST_ALL_VEHICLES_SQL)
                        rows = cur.fetchall()
                        return [_row_to_vehicle_record(r) for r in rows]
        except self._psycopg2.OperationalError as exc:
            raise DatabaseConnectionError(f"No se pudo conectar a PostgreSQL: {exc}") from exc
        except DatabaseConnectionError:
            raise
        except Exception as exc:
            raise DatabasePersistenceError(f"Error al listar vehículos registrados: {exc}") from exc


class PsycopgAccessEventRepository:
    """Repositorio PostgreSQL para persistir y consultar transacciones en `evento_acceso`."""

    def __init__(self, dsn: str, connect_timeout: int = 5) -> None:
        self._dsn = dsn
        self._connect_timeout = connect_timeout
        try:
            import psycopg2

            self._psycopg2 = psycopg2
        except ImportError as exc:
            raise DatabaseConnectionError(f"psycopg2 no está instalado: {exc}") from exc

    def _get_connection(self) -> Any:
        try:
            return self._psycopg2.connect(self._dsn, connect_timeout=self._connect_timeout)
        except self._psycopg2.OperationalError as exc:
            raise DatabaseConnectionError(f"No se pudo conectar a PostgreSQL: {exc}") from exc

    def persist_access_event(self, data: AccessEventInsertDTO) -> UUID:
        fecha_hora = data.fecha_hora or datetime.now(timezone.utc)
        params = {
            "id_deteccion": str(data.id_deteccion) if data.id_deteccion is not None else None,
            "id_vehiculo": str(data.id_vehiculo) if data.id_vehiculo is not None else None,
            "id_usuario_operador": str(data.id_usuario_operador) if data.id_usuario_operador is not None else None,
            "fecha_hora": fecha_hora,
            "placa_efectiva": data.placa_efectiva,
            "tipo_movimiento": data.tipo_movimiento,
            "tipo_acceso": data.tipo_acceso,
            "resultado_acceso": data.resultado_acceso,
            "motivo_decision": data.motivo_decision,
            "observaciones": data.observaciones,
        }

        try:
            with borrow_pooled_connection(self._dsn, connect_timeout=self._connect_timeout) as conn:
                with conn:
                    with conn.cursor() as cur:
                        cur.execute(_INSERT_EVENTO_ACCESO_SQL, params)
                        row = cur.fetchone()
                        if row is None:
                            raise DatabasePersistenceError(
                                "La inserción en 'evento_acceso' no retornó id_evento_acceso."
                            )
                        id_evento = UUID(str(row[0]))

            logger.info(
                "Transacción persistida en evento_acceso: id_evento_acceso=%s, placa=%s, resultado=%s, motivo=%s",
                id_evento,
                data.placa_efectiva,
                data.resultado_acceso,
                data.motivo_decision,
            )
            return id_evento
        except self._psycopg2.OperationalError as exc:
            raise DatabaseConnectionError(f"No se pudo conectar a PostgreSQL: {exc}") from exc
        except DatabaseConnectionError:
            raise
        except Exception as exc:
            raise DatabasePersistenceError(f"Error al insertar en 'evento_acceso': {exc}") from exc

    def list_recent_events(
        self,
        limit: int = 20,
        *,
        codigo_camara: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(100, int(limit)))
        clean_cam = codigo_camara.strip().upper() if isinstance(codigo_camara, str) and codigo_camara.strip() else None
        try:
            with borrow_pooled_connection(self._dsn, connect_timeout=self._connect_timeout) as conn:
                with conn:
                    with conn.cursor() as cur:
                        if clean_cam:
                            cur.execute(
                                _LIST_RECENT_ACCESS_EVENTS_BY_CAMERA_SQL,
                                {"limit": safe_limit, "codigo_camara": clean_cam},
                            )
                        else:
                            cur.execute(_LIST_RECENT_ACCESS_EVENTS_SQL, {"limit": safe_limit})
                        rows = cur.fetchall()
                        events: List[Dict[str, Any]] = []
                        for r in rows:
                            name_parts = [p.strip() for p in (r[11], r[12], r[13]) if p and str(p).strip()]
                            owner_name = " ".join(name_parts) if name_parts else None
                            events.append(
                                {
                                    "id_evento_acceso": str(r[0]),
                                    "id_deteccion": str(r[1]) if r[1] is not None else None,
                                    "id_vehiculo": str(r[2]) if r[2] is not None else None,
                                    "fecha_hora": r[3].isoformat() if hasattr(r[3], "isoformat") else str(r[3]),
                                    "placa_efectiva": r[4],
                                    "tipo_movimiento": r[5],
                                    "tipo_acceso": r[6],
                                    "resultado_acceso": r[7],
                                    "motivo_decision": r[8],
                                    "observaciones": r[9],
                                    "tipo_vehiculo": r[10],
                                    "nombre_propietario": owner_name,
                                    "matricula_escolar": r[14],
                                    "carrera_clave": r[15],
                                    "carrera_nombre": r[16],
                                    "confianza_placa": float(r[17]) if r[17] is not None else None,
                                    "confianza_vehiculo": float(r[18]) if r[18] is not None else None,
                                    "ruta_evidencia_foto": r[19],
                                }
                            )
                        return events
        except self._psycopg2.OperationalError as exc:
            raise DatabaseConnectionError(f"No se pudo conectar a PostgreSQL: {exc}") from exc
        except DatabaseConnectionError:
            raise
        except Exception as exc:
            raise DatabasePersistenceError(f"Error al consultar eventos de acceso recientes: {exc}") from exc
