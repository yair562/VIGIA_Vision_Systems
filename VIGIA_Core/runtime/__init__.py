"""
VIGIA_Core.runtime
==================
Coordinación de hardware de barrera (Arduino UNO) y orquestación extremo a extremo
del ciclo Observar -> Interpretar -> Decidir -> Registrar -> Actuar.
"""

from VIGIA_Core.runtime.barrier_controller import (
    AccessControlOrchestrator,
    ArduinoService,
    BarrierActuationResult,
    BarrierHardwareController,
)

__all__ = [
    "AccessControlOrchestrator",
    "ArduinoService",
    "BarrierActuationResult",
    "BarrierHardwareController",
]
