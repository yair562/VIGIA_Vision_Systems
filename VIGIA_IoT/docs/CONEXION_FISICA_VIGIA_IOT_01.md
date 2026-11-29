# VIGIA-IOT-01 — Guía de Conexión Física, Protocolo y Pruebas

## 1. Alcance y Restricciones
- **Controlador:** Arduino UNO (ATmega328P) como controlador físico simple.
- **Actuadores:** Servomotor SG90, LED rojo y LED verde con resistencias de 330 Ω.
- **Sensor IR:** **No utilizado** en esta fase (`D2` permanece libre).
- **Sin capacitores de filtrado:** No se incluyen `C1`/`C2` en el montaje actual; el firmware no depende de ellos.
- **Compatibilidad:** Opera a `9600 bps` (`8N1`), compatible con `VR_Semaforo/arduino/arduino_service.py` sin modificar código Python.

---

## 2. Asignación de Pines

| Componente | Pin Arduino UNO | Función |
| :--- | :--- | :--- |
| **LED Rojo** | `D8` | Indicador de barrera cerrada (`HIGH` en estado `0`) |
| **LED Verde** | `D9` | Indicador de barrera abierta (`HIGH` en estado `1`) |
| **Señal SG90** | `D10` (`~PWM`) | Pulso PWM de posición (`SERVO_ANGLE_CLOSED` / `SERVO_ANGLE_OPEN`) |
| **Sensor IR** | `N/C` (`D2` libre) | No conectado en esta etapa |

---

## 3. Instrucciones de Conexión Física (Protoboard)

> **IMPORTANTE:** No energizar el circuito (no conectar el USB ni fuente) hasta revisar todas las conexiones.

1. **Bus de Tierra Común (`GND`):**
   - Conectar un pin **`GND`** del Arduino UNO al riel negativo (`-` / azul) de la protoboard.
2. **Semáforo LED:**
   - **LED Rojo:** Pin **`D8`** → resistencia **`330 Ω`** → pata larga (**ánodo `+`**) del LED rojo → pata corta (**cátodo `-`**) al riel **`GND`**.
   - **LED Verde:** Pin **`D9`** → resistencia **`330 Ω`** → pata larga (**ánodo `+`**) del LED verde → pata corta (**cátodo `-`**) al riel **`GND`**.
3. **Servomotor SG90:**
   - **Cable Naranja/Amarillo (Señal):** Directo al pin **`D10`** del Arduino UNO.
   - **Cable Café/Negro (`GND`):** Al riel **`GND`** de la protoboard.
   - **Cable Rojo (`VCC`):**
     - *Opción recomendada (con fuente externa 5 V dedicada al servo):* conectar al `+5 V` de la fuente externa y unir el `-` de la fuente externa al riel **`GND` común** de la protoboard. **Nunca** conectar el `+5 V` externo al pin `5V` del Arduino mientras esté conectado por USB.
     - *Opción de prueba inicial sin fuente externa (solo SG90 sin carga mecánica):* conectar temporalmente al pin `5V` del Arduino únicamente para validar movimiento en vacío, vigilando que el Arduino no se reinicie.
4. **Enlace Serial:**
   - Conectar el Arduino UNO a la PC mediante cable **USB Tipo-B**.

---

## 4. Protocolo Serial (`9600 bps`, `8N1`)

| Comando recibido | Acción física | LED Rojo (`D8`) | LED Verde (`D9`) | Servomotor (`D10`) |
| :---: | :--- | :---: | :---: | :--- |
| `'0'` | Barrera cerrada | Encendido (`HIGH`) | Apagado (`LOW`) | `SERVO_ANGLE_CLOSED` (`0°` inicial) |
| `'1'` | Barrera abierta | Apagado (`LOW`) | Encendido (`HIGH`) | `SERVO_ANGLE_OPEN` (`90°` inicial) |
| `\r`, `\n`, `' '`, `\t` | Ignorado | Sin cambio | Sin cambio | Sin cambio |
| Cualquier otro byte | Comando inválido | Sin cambio | Sin cambio | Sin cambio |

- Si se recibe el mismo estado consecutivo (ej. `'0'` estando cerrado), el firmware **no** vuelve a escribir al servo para evitar vibraciones o movimientos repetitivos.
- Los mensajes de diagnóstico salen prefijados con `[VIGIA-IOT] ...` (controlados por `VIGIA_SERIAL_DIAGNOSTICS=1` en `platformio.ini`).

---

## 5. Riesgos Eléctricos Identificados

1. **Corriente de pico del SG90 en USB:** Un SG90 bajo carga o bloqueo mecánico puede demandar picos de ~400–700 mA, cercanos o superiores al límite de un puerto USB 2.0 (500 mA) o al fusible polimérico del Arduino UNO, provocando caídas de tensión o reinicios.
2. **Ausencia de capacitores de desacoplo:** Sin capacitor electrolítico en el riel del servo, los transitorios de arranque pueden generar ruido en la alimentación lógica.
3. **Conflicto de fuentes de 5 V:** Conectar `+5 V` externo al pin `5V` del Arduino simultáneamente con el USB conectado puede generar retorno de corriente hacia el puerto USB del host.
4. **Tope mecánico del servo:** Si la pluma física choca antes de `0°` o `90°`, el servo quedará en condición de rotor bloqueado (*stall*), elevando corriente y temperatura. Ajustar `SERVO_ANGLE_CLOSED` y `SERVO_ANGLE_OPEN` en `include/vigia_config.h` antes del montaje definitivo de la pluma.

---

## 6. Procedimiento de Pruebas Físicas (Checklist)

1. **Inspección previa:** Verificar polaridad de LEDs, resistencias de `330 Ω` en serie, continuidad de `GND` común y ausencia de cortos entre `5V` y `GND`.
2. **Prueba sin carga mecánica:** Desacoplar la pluma física del eje del SG90 antes del primer encendido.
3. **Carga de firmware:** Ejecutar `pio run -t upload` desde `VIGIA_IoT/`.
4. **Verificación de arranque:** Abrir monitor serial a `9600 bps`. Confirmar mensaje `[VIGIA-IOT] READY state=CLOSED angle=0 red=1 green=0` y verificar LED rojo encendido, LED verde apagado.
5. **Prueba de apertura (`1`):** Enviar `1`. Confirmar LED verde encendido, LED rojo apagado y giro suave del SG90 a `90°`.
6. **Prueba de idempotencia:** Enviar `1` nuevamente. Confirmar `[VIGIA-IOT] NOOP` sin movimiento ni vibración del servo.
7. **Prueba de comando inválido:** Enviar `x` o `9`. Confirmar `[VIGIA-IOT] WARN invalid_cmd=...` sin cambios en LEDs ni servo.
8. **Prueba de cierre (`0`):** Enviar `0`. Confirmar LED rojo encendido, LED verde apagado y retorno del SG90 a `0°`.
9. **Calibración mecánica:** Ajustar `SERVO_ANGLE_CLOSED` y `SERVO_ANGLE_OPEN` en `include/vigia_config.h` según los topes reales de la barrera antes de fijar la pluma.
