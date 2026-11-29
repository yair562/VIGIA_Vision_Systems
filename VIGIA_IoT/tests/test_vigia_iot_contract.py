import re
import unittest
from pathlib import Path

IOT_DIR = Path(__file__).resolve().parent.parent


class TestVigiaIotContract(unittest.TestCase):
    def test_required_files_exist(self):
        expected = [
            "README.md",
            "platformio.ini",
            "include/vigia_config.h",
            "lib/vigia_protocol/vigia_protocol.h",
            "lib/vigia_protocol/vigia_protocol.cpp",
            "src/main.cpp",
            "docs/CONEXION_FISICA_VIGIA_IOT_01.md",
        ]
        for rel in expected:
            self.assertTrue((IOT_DIR / rel).is_file(), f"Falta archivo: {rel}")

    def test_pin_assignments_and_baudrate(self):
        cfg = (IOT_DIR / "include/vigia_config.h").read_text(encoding="utf-8")
        self.assertRegex(cfg, r"PIN_LED_RED\s*=\s*8\b")
        self.assertRegex(cfg, r"PIN_LED_GREEN\s*=\s*9\b")
        self.assertRegex(cfg, r"PIN_SERVO_BARRIER\s*=\s*10\b")
        self.assertRegex(cfg, r"SERIAL_BAUDRATE\s*=\s*9600UL\b")

    def test_protocol_handles_0_1_whitespace_and_invalid(self):
        proto = (IOT_DIR / "lib/vigia_protocol/vigia_protocol.cpp").read_text(encoding="utf-8")
        self.assertIn("cmd == '0'", proto)
        self.assertIn("cmd == '1'", proto)
        self.assertIn("CommandParseResult::NO_CHANGE", proto)
        self.assertIn("CommandParseResult::IGNORED_WHITESPACE", proto)
        self.assertIn("CommandParseResult::INVALID_COMMAND", proto)

    def test_firmware_hex_built(self):
        hex_file = IOT_DIR / ".pio/build/uno/firmware.hex"
        self.assertTrue(hex_file.is_file(), "El binario firmware.hex no fue generado")
        self.assertGreater(hex_file.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
