#ifndef VIGIA_CONFIG_H
#define VIGIA_CONFIG_H

#include <stdint.h>

namespace vigia_iot {

// Asignación oficial de pines (Arduino UNO)
constexpr uint8_t PIN_LED_RED       = 8;   // D8: Semáforo Rojo (Barrera Cerrada)
constexpr uint8_t PIN_LED_GREEN     = 9;   // D9: Semáforo Verde (Barrera Abierta)
constexpr uint8_t PIN_SERVO_BARRIER = 10;  // D10 (~PWM): Señal SG90

// Comunicación Serial USB (compatible con arduino_service.py)
constexpr unsigned long SERIAL_BAUDRATE = 9600UL;

// Posiciones configurables del servomotor SG90 (en grados).
// NOTA: Validar mecánicamente antes de fijar topes definitivos en la maqueta.
constexpr uint8_t SERVO_ANGLE_CLOSED = 0;
constexpr uint8_t SERVO_ANGLE_OPEN   = 90;

// Límites físicos seguros estándar de servo
constexpr uint8_t SERVO_ANGLE_MIN = 0;
constexpr uint8_t SERVO_ANGLE_MAX = 180;

static_assert(SERVO_ANGLE_CLOSED <= SERVO_ANGLE_MAX, "SERVO_ANGLE_CLOSED fuera de rango");
static_assert(SERVO_ANGLE_OPEN <= SERVO_ANGLE_MAX, "SERVO_ANGLE_OPEN fuera de rango");

}  // namespace vigia_iot

#endif  // VIGIA_CONFIG_H
