#include <Arduino.h>
#include <Servo.h>

#include "vigia_config.h"
#include "vigia_protocol.h"

using namespace vigia_iot;

namespace {

Servo barrierServo;
VigiaController controller(SERVO_ANGLE_CLOSED, SERVO_ANGLE_OPEN);

void applyOutputs() {
    digitalWrite(PIN_LED_RED, controller.redLedOn() ? HIGH : LOW);
    digitalWrite(PIN_LED_GREEN, controller.greenLedOn() ? HIGH : LOW);
    barrierServo.write(controller.targetServoAngle());
}

void logDiagnosticState(const char* prefix) {
#if VIGIA_SERIAL_DIAGNOSTICS
    Serial.print(F("[VIGIA-IOT] "));
    Serial.print(prefix);
    Serial.print(F(" state="));
    Serial.print(controller.state() == BarrierState::OPEN ? F("OPEN") : F("CLOSED"));
    Serial.print(F(" angle="));
    Serial.print(controller.targetServoAngle());
    Serial.print(F(" red="));
    Serial.print(controller.redLedOn() ? 1 : 0);
    Serial.print(F(" green="));
    Serial.println(controller.greenLedOn() ? 1 : 0);
#else
    (void)prefix;
#endif
}

}  // namespace

void setup() {
    pinMode(PIN_LED_RED, OUTPUT);
    pinMode(PIN_LED_GREEN, OUTPUT);

    barrierServo.attach(PIN_SERVO_BARRIER);
    applyOutputs();

    Serial.begin(SERIAL_BAUDRATE);
    logDiagnosticState("READY");
}

void loop() {
    while (Serial.available() > 0) {
        const int raw = Serial.read();
        if (raw < 0) {
            continue;
        }
        const char cmd = static_cast<char>(raw);
        const CommandParseResult result = controller.processChar(cmd);

        switch (result) {
            case CommandParseResult::STATE_CHANGED:
                applyOutputs();
                logDiagnosticState("APPLIED");
                break;

            case CommandParseResult::NO_CHANGE:
                logDiagnosticState("NOOP");
                break;

            case CommandParseResult::INVALID_COMMAND:
#if VIGIA_SERIAL_DIAGNOSTICS
                Serial.print(F("[VIGIA-IOT] WARN invalid_cmd=0x"));
                Serial.println(static_cast<uint8_t>(cmd), HEX);
#endif
                break;

            case CommandParseResult::IGNORED_WHITESPACE:
            default:
                break;
        }
    }
}
