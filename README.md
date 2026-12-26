# GAMDIAS ATLAS E2 Control (Linux)

Daemon liviano e interfaz gráfica en **Python 3 / PyQt6** para controlar el panel LED digital de los gabinetes **GAMDIAS ATLAS E2** (y modelos compatibles como **ATLAS M1**, `VID:PID 1b80:b538`) en Linux de forma nativa mediante `hidraw`, sin depender de ZEUS CAST ni Windows.

Además de enviar las temperaturas reales de **CPU** y **GPU**, este proyecto implementa el **cambio de modo físico por software** (`TEMP CPU`, `TEMP GPU`, `TEMP AMB` y `Monitor Apagado`), reflejándose directamente en los LEDs del gabinete.

---

## Características

- **Control de modo físico real por USB:** conmuta los LEDs del panel entre `CPU`, `GPU`, `AMB` (termistor NTC interno) y `Apagado`.
- **Interfaz gráfica (PyQt6):** ventana oscura con vista previa, selector de modo, intervalo de rotación, soporte de decimales (`XX.X`) e ícono en la bandeja del sistema (KDE Plasma / Wayland).
- **Modos de rotación automática:** alterna automáticamente los modos físicos (`CPU ↔ GPU` o `CPU → GPU → AMB`).
- **Cero dependencias externas para el daemon:** `gamdias-panel.py` usa únicamente la librería estándar de Python 3.
- **Detección dinámica de hardware:**
  - Localiza automáticamente `/dev/hidraw*` buscando `HID_ID=0003:00001B80:0000B538` (no depende de un número fijo como `hidraw3`).
  - **CPU:** lee **AMD** (`k10temp` / `zenpower*`, priorizando `Tctl` / `Tdie`) e **Intel** (`coretemp`, priorizando `Package id 0` y luego `Core 0`) desde `/sys/class/hwmon/`.
  - **GPU:**
    - **NVIDIA:** `libnvidia-ml.so.1` (`ctypes`) —priorizada en equipos con gráfica híbrida— y fallback automático a `nvidia-smi` solo si está instalado.
    - **AMD:** driver `amdgpu` vía `/sys/class/hwmon/` (priorizando `edge` sobre `junction`/`mem`, y seleccionando la Radeon dedicada si convive con una APU y expone `junction`/`mem`).
    - **Intel:** drivers `xe` / `i915` vía `/sys/class/hwmon/` (priorizando `pkg`, `gpu`, `edge`, `vram` e ignorando dispositivos sin `temp*_input`).
- **Persistencia y autostart:** guarda la última configuración en `~/.config/gamdias-atlas/config.json` y se integra con el inicio de sesión.

---

## Protocolo USB HID (`1b80:b538`)

El dispositivo expone reportes HID `Input` y `Output` de **64 bytes sin Report ID numerado**. En Linux `hidraw` se debe anteponer `0x00` al escribir (65 bytes totales).

### Estructura de la trama (65 bytes)

| Byte(s) | Valor / Descripción |
| :--- | :--- |
| `b[0]` | `0x00` (Report ID requerido por Linux `hidraw`) |
| `b[1]` | `0x38` (56) — Cabecera (PID en little-endian) |
| `b[2]` | `0xB5` (181) — Cabecera (PID en little-endian) |
| `b[3]` | `0xFF` en trama de inicialización, `0x01` en datos |
| `b[4]` | `0x01` — Identificador Slot 1 (CPU) |
| `b[5:8]` | 3 dígitos ASCII menos `48` para Slot 1 |
| `b[8]` | Flag decimal Slot 1 (`0` entero, `1` con décima) |
| `b[9]` | `0x02` — Identificador Slot 2 (GPU) |
| `b[10:13]` | 3 dígitos ASCII menos `48` para Slot 2 |
| `b[13]` | Flag decimal Slot 2 (`0` entero, `1` con décima) |
| `b[14]` | `0x00` |
| `b[15]` | `0x00` en trama de inicialización, `0x01` en datos |
| **`b[16]`** | **Comando de modo físico del panel** (ver tabla abajo) |
| `b[17]` | Checksum: `sum(b[:17]) & 0xFF` |

### Valores del byte `b[16]` (Modo físico)

Capturado analizando el tráfico USB de **ZEUS CAST** en Windows:

| Valor | Modo en el panel físico |
| :---: | :--- |
| `0x00` | **Monitor Apagado** |
| `0x01` | **TEMP CPU** |
| `0x02` | **TEMP GPU** |
| `0x03` | **TEMP AMB** (sensor NTC interno del gabinete) |
| `0xFF` | **Mantener modo actual** (solo actualizar dígitos) |

> **Nota:** El byte de modo (`0x00`–`0x03`) se envía una sola vez al conmutar. En las actualizaciones periódicas siguientes se vuelve a enviar `0xFF`.

---

## Requisitos

- Linux con soporte `hidraw` (probado en **CachyOS / Arch Linux** con KDE Plasma).
- Python **3.10+**.
- **PyQt6** (solo para la interfaz gráfica `gamdias-gui.py`):
  ```bash
  # Arch / CachyOS
  sudo pacman -S --needed python-pyqt6

  # Debian / Ubuntu
  sudo apt install python3-pyqt6
  ```
- **Sensores de temperatura:**
  - **CPU:** módulo del kernel `k10temp` / `zenpower` (AMD) o `coretemp` (Intel).
  - **GPU:** drivers propietarios de NVIDIA (para NVML / `nvidia-smi`), o los drivers incluidos en el kernel `amdgpu` (AMD Radeon) y `xe` / `i915` (Intel) sin paquetes adicionales.

---

## Instalación

### 1. Clonar el repositorio

```bash
git clone [https://github.com/TU_USUARIO/gamdias-atlas-e2-linux.git](https://github.com/TU_USUARIO/gamdias-atlas-e2-linux.git)
cd gamdias-atlas-e2-linux
chmod +x gamdias-panel.py gamdias-gui.py
```

### 2. Configurar permisos `udev` (sin necesidad de `sudo`)

Crear `/etc/udev/rules.d/70-gamdias-atlas.rules`:

```bash
printf '%s\n' 'SUBSYSTEM=="hidraw", ATTRS{idVendor}=="1b80", ATTRS{idProduct}=="b538", MODE="0660", TAG+="uaccess"' | sudo tee /etc/udev/rules.d/70-gamdias-atlas.rules
sudo udevadm control --reload-rules
sudo udevadm trigger --action=change --subsystem-match=hidraw
```

---

## Uso

### Interfaz gráfica (GUI)

```bash
python3 gamdias-gui.py
```

Para iniciarla oculta en la bandeja del sistema:

```bash
python3 gamdias-gui.py --minimized
```

### Línea de comandos (CLI / Daemon)

Al arrancar, `gamdias-panel.py` imprime los sensores elegidos (`[sensor] CPU: ...` y `[sensor] GPU: ...`) para confirmar la detección automática.

```bash
# Fijar un modo físico y salir
python3 gamdias-panel.py --mode cpu --decimal --once
python3 gamdias-panel.py --mode gpu --decimal --once
python3 gamdias-panel.py --mode amb --decimal --once
python3 gamdias-panel.py --mode off --once

# Alternar LEDs automáticamente entre CPU y GPU cada 4 segundos
python3 gamdias-panel.py --mode cycle --interval 4 --decimal --verbose

# Alternar LEDs entre CPU, GPU y AMB cada 5 segundos
python3 gamdias-panel.py --mode cycle-all --interval 5 --decimal --verbose

# Mantener b[16]=0xFF para controlar el modo solo con el botón físico
python3 gamdias-panel.py --mode button --verbose
```

### Diagnóstico de sensores (`hwmon`)

Si en equipos Intel, AMD Radeon o con doble GPU no detecta la temperatura esperada, podés listar los sensores que expone el kernel:

```bash
grep -H "" /sys/class/hwmon/hwmon*/name
grep -H "" /sys/class/hwmon/hwmonX/temp*_label /sys/class/hwmon/hwmonX/temp*_input
```

*(Reemplazá `hwmonX` por el índice correspondiente.)*

---

## Inicio automático en KDE Plasma (Autostart)

Para que la GUI arranque minimizada al iniciar sesión:

```bash
mkdir -p ~/.config/autostart
printf '%s\n' \
  '[Desktop Entry]' \
  'Type=Application' \
  'Name=GAMDIAS ATLAS E2 Control' \
  "Exec=/usr/bin/python3 $HOME/Documentos/Proyectos/gamdias-atlas-e2-linux/gamdias-gui.py --minimized" \
  'X-GNOME-Autostart-enabled=true' \
  > ~/.config/autostart/gamdias-atlas.desktop
```

*(Ajustá la ruta si clonaste el proyecto en otra carpeta.)*

---

## Hardware probado y estado de compatibilidad

### Probado en hardware físico

- **Gabinete:** GAMDIAS ATLAS E2 CG (placa controladora `GYPCB-24079A-3`, `1b80:b538`)
- **CPU:** AMD Ryzen 5 5500 (`k10temp`)
- **GPU:** NVIDIA GeForce RTX 3060 Ti (`libnvidia-ml.so.1`)
- **OS:** CachyOS Linux (KDE Plasma, Wayland)

### Aviso: soporte aún no probado en hardware físico

> **Aviso:** El soporte para **CPU Intel (`coretemp`)**, **AMD con `zenpower`** y **GPU AMD (`amdgpu`) / Intel (`xe`, `i915`)** está implementado y verificado únicamente mediante pruebas simuladas de `/sys/class/hwmon/` — **todavía no ha sido probado en hardware real**.
>
> En equipos con doble gráfica (por ejemplo, APU AMD + Radeon dedicada) o con etiquetas `temp*_label` distintas según la generación del driver, puede requerir ajustes. Si lo probás en alguno de estos equipos y detectás un problema o confirmás que funciona, ¡abrí un *issue* o *pull request* con la salida de `grep -H "" /sys/class/hwmon/hwmon*/name` y `gamdias-panel.py --mode cpu --once`!

---

## Créditos y referencias

- Basado inicialmente en la documentación de protocolo de [atlas-deck](https://github.com/zman54zb/atlas-deck).
- Comando de cambio de modo físico (`b[16]`) descubierto mediante captura de tráfico USB HID con `USBPcapCMD` sobre **ZEUS CAST**.
