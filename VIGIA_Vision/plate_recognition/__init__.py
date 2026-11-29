"""
VIGIA_Vision.plate_recognition
==============================
Módulo de reconocimiento óptico de caracteres (OCR) y normalización estricta
de matrículas vehiculares para VIGÍA Vision Systems (VISION-IOT-05).
"""

from VIGIA_Vision.plate_recognition.recognizer import (
    CallablePlateRecognizer,
    IPlateRecognizer,
    PaddleOcrPlateRecognizer,
    PlateRecognitionResult,
    is_valid_normalized_plate,
    normalize_plate_text,
    select_best_plate_candidate,
)

__all__ = [
    "CallablePlateRecognizer",
    "IPlateRecognizer",
    "PaddleOcrPlateRecognizer",
    "PlateRecognitionResult",
    "is_valid_normalized_plate",
    "normalize_plate_text",
    "select_best_plate_candidate",
]
