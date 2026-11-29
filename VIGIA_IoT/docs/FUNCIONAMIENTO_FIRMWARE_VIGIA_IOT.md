# Funcionamiento del Firmware — `VIGIA_IoT` (Arduino UNO)

Esta guía explica cómo está organizado el firmware de `VIGIA_IoT`, qué hace internamente el Arduino UNO al encender y al recibir comandos, y cómo compilarlo, probarlo o ajustarlo.

---

## 1. Estructura del Proyecto

```text
VIGIA_IoT/
├── platformio.ini                       # Configuración PlatformIO (Arduino UNO, 9600 bps, Servo)
├── include/
│   └── vigia_config.h                   # Pines (D8, D9, D10), baudrate y ángulos del servo
├── lib/
│   └── vigia_protocol/
│       ├── vigia_protocol.h             # Definición de estados y clase VigiaController
│       └── vigia_protocol.cpp           # Parser de comandos '0' / '1' y lógica de transiciones
├── src/
│   └── main.cpp                         # setup() y loop() en Arduino UNO
├── test/
│   └── test_protocol/
│       └── test_main.cpp                # Pruebas unitarias C++ (Unity) ejecutables en placa
├── tests/
│   └── test_vigia_iot_contract.py       # Pruebas de contrato en Python (pines, archivos, .hex)
└── docs/
    ├── CONEXION_FISICA_VIGIA_IOT_01.md  # Guía de cableado, riesgos eléctricos y checklist físico
    └── FUNCIONAMIENTO_FIRMWARE_VIGIA_IOT.md
```

---

## 2. Qué Hace el Arduino al Encender (`setup`)

1. Configura los pines `D8` (LED rojo) y `D9` (LED verde) como salidas digitales (`OUTPUT`).
2. Conecta el servomotor SG90 en el pin PWM `D10` (`barrierServo.attach(10)`).
3. Aplica inmediatamente el estado inicial seguro **`CLOSED`**:
   - **LED Rojo (`D8`):** encendido (`HIGH`).
   - **LED Verde (`D9`):** apagado (`LOW`).
   - **Servomotor (`D10`):** posicionado en `SERVO_ANGLE_CLOSED` (`0°`).
4. Abre el puerto serial USB a **`9600 bps`** e imprime:
   ```text
   [VIGIA-IOT] READY state=CLOSED angle=0 red=1 green=0
   ```

---

## 3. Cómo Procesa los Comandos (`loop` + `VigiaController`)

Cada vez que llega un byte por USB (`Serial.read()`), `main.cpp` se lo entrega a `VigiaController::processChar(cmd)`:

```text
  Byte recibido ('0', '1', espacio, u otro)
         │
         ├── '\r', '\n', ' ', '\t' ──► IGNORED_WHITESPACE (no hace nada)
         │
         ├── '0' ──► ¿Ya estaba CLOSED? ── Sí ──► NO_CHANGE (imprime NOOP, no mueve servo)
         │                 │
         │                 No ──► STATE_CHANGED → D8=HIGH, D9=LOW, Servo=0°
         │
         ├── '1' ──► ¿Ya estaba OPEN?   ── Sí ──► NO_CHANGE (imprime NOOP, no mueve servo)
         │                 │
         │                 No ──► STATE_CHANGED → D8=LOW, D9=HIGH, Servo=90°
         │
         └── Cualquier otro carácter ──► INVALID_COMMAND (imprime WARN, no cambia nada)
```

### Puntos clave de diseño
- **Idempotencia (`NOOP`):** Si la barrera ya está abierta (`OPEN`) y vuelve a llegar `'1'`, el firmware **no** llama a `barrierServo.write(...)`, evitando vibraciones y desgaste innecesario en el SG90.
- **Tolerancia a saltos de línea:** Los caracteres `\r`, `\n`, espacio y tabulador se ignoran silenciosamente para que funcione igual tanto desde Python (`serial.write(b"1")`) como desde el Monitor Serial con Enter (`1\r\n`).
- **Seguridad ante basura serial:** Cualquier carácter distinto de `'0'` o `'1'` genera un aviso `[VIGIA-IOT] WARN invalid_cmd=0x...` sin alterar el estado de los LEDs ni del servomotor.
- **Compatibilidad con `arduino_service.py`:** Usa `9600 bps` y comandos de 1 carácter (`'0'` / `'1'`), por lo que funciona directo con el servicio serial existente sin modificar Python.

---

## 4. Cómo Ajustar Ángulos, Pines o Diagnósticos

- **Ángulos del servomotor:** Edita `SERVO_ANGLE_CLOSED` y `SERVO_ANGLE_OPEN` en [include/vigia_config.h](file:///c:/GEST.PROY.TI/Software/VIGIA_Vision_Systems/VIGIA_IoT/include/vigia_config.h) (valores entre `0` y `180`).
- **Pines de hardware:** Edita `PIN_LED_RED`, `PIN_LED_GREEN` y `PIN_SERVO_BARRIER` en [include/vigia_config.h](file:///c:/GEST.PROY.TI/Software/VIGIA_Vision_Systems/VIGIA_IoT/include/vigia_config.h).
- **Mensajes de diagnóstico:** Se activan o desactivan en [platformio.ini](file:///c:/GEST.PROY.TI/Software/VIGIA_Vision_Systems/VIGIA_IoT/platformio.ini) con `-DVIGIA_SERIAL_DIAGNOSTICS=1` (activo) o `0` (silencioso).

---

## 5. Comandos Rápidos (PlatformIO y Pruebas)

Ejecutar desde `C:\GEST.PROY.TI\Software` (reemplazando `COM12` si cambia el puerto):

- **Compilar firmware:**
  ```powershell
  & "$env:USERPROFILE\.platformio\penv\Scripts\pio.exe" run -d VIGIA_Vision_Systems\VIGIA_IoT
  ```
- **Subir firmware al Arduino UNO:**
  ```powershell
  & "$env:USERPROFILE\.platformio\penv\Scripts\pio.exe" run -d VIGIA_Vision_Systems\VIGIA_IoT -t upload --upload-port COM12
  ```
- **Abrir monitor serial (`9600 bps`):**
  ```powershell
  & "$env:USERPROFILE\.platformio\penv\Scripts\pio.exe" device monitor -d VIGIA_Vision_Systems\VIGIA_IoT -p COM12 -b 9600
  ```
- **Ejecutar pruebas unitarias C++ en el Arduino UNO:**
  *(Nota: `pio test` carga el firmware de pruebas en la placa; al terminar, vuelve a ejecutar `-t upload` para dejar cargado el firmware principal).*
  ```powershell
  & "$env:USERPROFILE\.platformio\penv\Scripts\pio.exe" test -d VIGIA_Vision_Systems\VIGIA_IoT --upload-port COM12 --test-port COM12
  ```
- **Ejecutar pruebas de contrato Python:**
  ```powershell
  python -m unittest discover -s VIGIA_Vision_Systems\VIGIA_IoT\tests -v
  ```
