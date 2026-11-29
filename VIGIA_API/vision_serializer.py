"""
VIGIA_API.vision_serializer
===========================
Serializador retrocompatible de atributos de visión (color vehicular y
detecciones asociadas) desde ``VisionObservationEnvelope`` / ``VisionResult``
hacia los payloads JSON de ``VIGIA_API`` (VISION-04B).

Reglas de diseño:
- No muta las estructuras inmutables de ``VIGIA_Vision`` ni ``VIGIA_Core``.
- Conserva intactos los nombres de campos existentes; todos los campos nuevos
  son aditivos y opcionales para clientes anteriores.
- Distingue explícitamente ``detection_confidence`` (detector YOLO) de
  ``color_confidence`` (clasificador cromático HSV/CIELAB).
- No inventa ``vehicle_id`` ni ``track_id`` cuando el runtime actual solo emite
  detecciones por cuadro (permite ``None`` explícito).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from VIGIA_Vision.runtime.coordinator import map_raw_label_to_domain_vehicle_type


def _extract_color_fields(color_res: Any) -> Dict[str, Any]:
    """Extrae de forma segura los campos cromáticos de un ``VehicleColorResult``."""
    if color_res is None:
        return {
            "color": "UNKNOWN",
            "color_confidence": None,
            "color_status": "UNKNOWN",
            "color_hex": None,
            "dominant_rgb": None,
            "extraction_method": None,
            "is_reliable": False,
        }

    pred_obj = getattr(color_res, "predominant_color", None)
    if pred_obj is None:
        pred_obj = getattr(color_res, "color", None)
    color_val = pred_obj.value if hasattr(pred_obj, "value") else (str(pred_obj) if pred_obj is not None else "UNKNOWN")

    raw_conf = getattr(color_res, "confidence", None)
    color_conf = round(float(raw_conf), 4) if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool) else None

    status_obj = getattr(color_res, "status", None)
    color_status = status_obj.value if hasattr(status_obj, "value") else (str(status_obj) if status_obj is not None else "UNKNOWN")

    is_reliable = bool(getattr(color_res, "is_reliable", False))
    color_hex = getattr(color_res, "color_hex", None)
    dom_rgb = getattr(color_res, "dominant_rgb", None)
    if dom_rgb is not None and isinstance(dom_rgb, (tuple, list)) and len(dom_rgb) == 3:
        dom_rgb_out: Optional[List[int]] = [int(dom_rgb[0]), int(dom_rgb[1]), int(dom_rgb[2])]
    else:
        dom_rgb_out = None
    extraction_method = getattr(color_res, "extraction_method", None)

    return {
        "color": color_val,
        "color_confidence": color_conf,
        "color_status": color_status,
        "color_hex": color_hex,
        "dominant_rgb": dom_rgb_out,
        "extraction_method": extraction_method,
        "is_reliable": is_reliable,
    }


def serialize_vehicle_color_attributes(
    envelope: Optional[Any],
    vision_result: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Serializa los atributos de color de un ciclo de observación vehicular.

    Semántica de identificadores por detección en ``vehicle_color_results``:
    - ``detection_index``: Índice posicional determinista dentro de ``detections_in_roi`` del cuadro actual.
    - ``detection_id``: Identificador único de observación por cuadro (``None`` si no fue asignado).
    - ``track_id``: Identificador temporal de seguimiento intra-cámara (``None`` mientras no exista tracker).
    - ``vehicle_id``: Identificador lógico persistente multi-cuadro/multi-cámara (``None`` hasta Fase de Identidad/ANPR).
    """
    if envelope is None:
        return {
            "vehicle_color_pred": None,
            "vehicle_color_confidence": None,
            "vehicle_color_results": [],
        }

    vr = vision_result if vision_result is not None else getattr(envelope, "vision_result", None)
    vehicle_detected = bool(getattr(vr, "vehicle_detected", False)) if vr is not None else False

    if not vehicle_detected:
        return {
            "vehicle_color_pred": None,
            "vehicle_color_confidence": None,
            "vehicle_color_results": [],
        }

    color_pred: Optional[str] = getattr(vr, "vehicle_color_pred", None) if vr is not None else None
    color_conf: Optional[float] = getattr(vr, "vehicle_color_confidence", None) if vr is not None else None
    color_hex: Optional[str] = getattr(vr, "vehicle_color_hex", None) if vr is not None else None

    primary_color_res = getattr(envelope, "vehicle_color_result", None)
    if primary_color_res is not None:
        extracted_primary = _extract_color_fields(primary_color_res)
        if color_pred is None:
            color_pred = extracted_primary["color"]
        if color_conf is None:
            color_conf = extracted_primary["color_confidence"]
        if color_hex is None:
            color_hex = extracted_primary.get("color_hex")

    if isinstance(color_conf, (int, float)) and not isinstance(color_conf, bool):
        color_conf = round(float(color_conf), 4)
    else:
        color_conf = None

    detections = getattr(envelope, "detections_in_roi", ()) or ()
    envelope_color_results = getattr(envelope, "vehicle_color_results", ()) or ()

    serialized_list: List[Dict[str, Any]] = []
    if detections:
        for idx, det in enumerate(detections):
            det_color = getattr(det, "color_result", None)
            if det_color is None and idx < len(envelope_color_results):
                det_color = envelope_color_results[idx]

            c_fields = _extract_color_fields(det_color)
            bbox_obj = getattr(det, "bbox", None)
            bbox_dict = bbox_obj.to_xywh_dict() if hasattr(bbox_obj, "to_xywh_dict") else None
            raw_label = getattr(det, "raw_label", None)
            det_conf = getattr(det, "confidence", None)

            serialized_list.append(
                {
                    "detection_index": idx,
                    "detection_id": getattr(det, "detection_id", None),
                    "track_id": getattr(det, "track_id", None),
                    "vehicle_id": getattr(det, "vehicle_id", None),
                    "raw_label": raw_label,
                    "vehicle_type_pred": map_raw_label_to_domain_vehicle_type(raw_label),
                    "detection_confidence": round(float(det_conf), 4) if isinstance(det_conf, (int, float)) else None,
                    "bbox": bbox_dict,
                    **c_fields,
                }
            )
    elif envelope_color_results:
        for idx, color_res in enumerate(envelope_color_results):
            c_fields = _extract_color_fields(color_res)
            raw_cls = getattr(color_res, "vehicle_class", None)
            det_conf = getattr(color_res, "detection_confidence", None)
            serialized_list.append(
                {
                    "detection_index": idx,
                    "detection_id": None,
                    "track_id": None,
                    "vehicle_id": None,
                    "raw_label": raw_cls,
                    "vehicle_type_pred": map_raw_label_to_domain_vehicle_type(raw_cls),
                    "detection_confidence": round(float(det_conf), 4) if isinstance(det_conf, (int, float)) else None,
                    "bbox": None,
                    **c_fields,
                }
            )

    return {
        "vehicle_color_pred": color_pred,
        "vehicle_color_confidence": color_conf,
        "vehicle_color_hex": color_hex,
        "vehicle_color_results": serialized_list,
    }
