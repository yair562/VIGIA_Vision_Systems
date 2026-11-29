#include <Arduino.h>
#include <unity.h>

#include "vigia_config.h"
#include "vigia_protocol.h"

using namespace vigia_iot;

void test_initial_state_is_closed(void) {
    VigiaController ctrl(SERVO_ANGLE_CLOSED, SERVO_ANGLE_OPEN);
    TEST_ASSERT_EQUAL_UINT8(static_cast<uint8_t>(BarrierState::CLOSED), static_cast<uint8_t>(ctrl.state()));
    TEST_ASSERT_TRUE(ctrl.redLedOn());
    TEST_ASSERT_FALSE(ctrl.greenLedOn());
    TEST_ASSERT_EQUAL_UINT8(SERVO_ANGLE_CLOSED, ctrl.targetServoAngle());
}

void test_open_and_close_transitions(void) {
    VigiaController ctrl(SERVO_ANGLE_CLOSED, SERVO_ANGLE_OPEN);

    TEST_ASSERT_EQUAL_UINT8(static_cast<uint8_t>(CommandParseResult::STATE_CHANGED),
                            static_cast<uint8_t>(ctrl.processChar('1')));
    TEST_ASSERT_EQUAL_UINT8(static_cast<uint8_t>(BarrierState::OPEN), static_cast<uint8_t>(ctrl.state()));
    TEST_ASSERT_FALSE(ctrl.redLedOn());
    TEST_ASSERT_TRUE(ctrl.greenLedOn());
    TEST_ASSERT_EQUAL_UINT8(SERVO_ANGLE_OPEN, ctrl.targetServoAngle());

    TEST_ASSERT_EQUAL_UINT8(static_cast<uint8_t>(CommandParseResult::STATE_CHANGED),
                            static_cast<uint8_t>(ctrl.processChar('0')));
    TEST_ASSERT_EQUAL_UINT8(static_cast<uint8_t>(BarrierState::CLOSED), static_cast<uint8_t>(ctrl.state()));
    TEST_ASSERT_TRUE(ctrl.redLedOn());
    TEST_ASSERT_FALSE(ctrl.greenLedOn());
    TEST_ASSERT_EQUAL_UINT8(SERVO_ANGLE_CLOSED, ctrl.targetServoAngle());
}

void test_idempotent_commands_return_no_change(void) {
    VigiaController ctrl(SERVO_ANGLE_CLOSED, SERVO_ANGLE_OPEN);

    TEST_ASSERT_EQUAL_UINT8(static_cast<uint8_t>(CommandParseResult::NO_CHANGE),
                            static_cast<uint8_t>(ctrl.processChar('0')));
    TEST_ASSERT_EQUAL_UINT8(static_cast<uint8_t>(CommandParseResult::STATE_CHANGED),
                            static_cast<uint8_t>(ctrl.processChar('1')));
    TEST_ASSERT_EQUAL_UINT8(static_cast<uint8_t>(CommandParseResult::NO_CHANGE),
                            static_cast<uint8_t>(ctrl.processChar('1')));
}

void test_whitespace_and_invalid_commands_preserve_state(void) {
    VigiaController ctrl(SERVO_ANGLE_CLOSED, SERVO_ANGLE_OPEN);

    TEST_ASSERT_EQUAL_UINT8(static_cast<uint8_t>(CommandParseResult::IGNORED_WHITESPACE),
                            static_cast<uint8_t>(ctrl.processChar('\n')));
    TEST_ASSERT_EQUAL_UINT8(static_cast<uint8_t>(CommandParseResult::IGNORED_WHITESPACE),
                            static_cast<uint8_t>(ctrl.processChar('\r')));
    TEST_ASSERT_EQUAL_UINT8(static_cast<uint8_t>(CommandParseResult::INVALID_COMMAND),
                            static_cast<uint8_t>(ctrl.processChar('x')));
    TEST_ASSERT_EQUAL_UINT8(static_cast<uint8_t>(CommandParseResult::INVALID_COMMAND),
                            static_cast<uint8_t>(ctrl.processChar('2')));
    TEST_ASSERT_EQUAL_UINT8(static_cast<uint8_t>(BarrierState::CLOSED), static_cast<uint8_t>(ctrl.state()));
}

void setup() {
    delay(2000);
    UNITY_BEGIN();
    RUN_TEST(test_initial_state_is_closed);
    RUN_TEST(test_open_and_close_transitions);
    RUN_TEST(test_idempotent_commands_return_no_change);
    RUN_TEST(test_whitespace_and_invalid_commands_preserve_state);
    UNITY_END();
}

void loop() {
}
