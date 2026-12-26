#!/usr/bin/env python3
"""Daemon liviano en Python 3 para el display GAMDIAS ATLAS E2 (1b80:b538).

Soporta CPU AMD (k10temp / zenpower) e Intel (coretemp), y GPU NVIDIA
(NVML / nvidia-smi), AMD (amdgpu) e Intel (xe / i915).
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import math
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import time

VID = 0x1B80
PID = 0xB538
TARGET_HID_ID = f"0003:{VID:08X}:{PID:08X}"
SLOT_RE = re.compile(r"^(?:[0-9]{1,3}|[0-9]{1,2}\.[0-9])$")

# Byte b[16] extraído de zeusgamdias.pcap (ZEUS CAST):
MODE_OFF = 0x00
MODE_CPU = 0x01
MODE_GPU = 0x02
MODE_AMB = 0x03
MODE_KEEP = 0xFF

MODE_LABELS = {
    MODE_OFF: "OFF",
    MODE_CPU: "CPU",
    MODE_GPU: "GPU",
    MODE_AMB: "AMB",
    MODE_KEEP: "KEEP",
}

_running = True


def _handle_signal(_signum: int, _frame) -> None:
    global _running
    _running = False


def encode_slot(text: str | None) -> tuple[list[int], int]:
    """Convierte un valor de hasta 3 dígitos (o XX.X) en (dígitos, flag_decimal)."""
    if text is None:
        return [0, 0, 0], 0
    if not SLOT_RE.fullmatch(text):
        raise ValueError(f"Formato inválido para display de 3 dígitos: {text!r}")
    dot = 1 if "." in text else 0
    digits = text.replace(".", "").rjust(3, "0")
    return [ord(ch) - 48 for ch in digits], dot


def build_frame(
    slot1: str | None = None,
    slot2: str | None = None,
    mode: int = MODE_KEEP,
) -> bytes:
    """Construye trama HID de 65 bytes (0x00 + 64 bytes) compatible con ZEUS CAST."""
    is_init = slot1 is None and slot2 is None
    if not is_init:
        if slot1 is None:
            slot1 = slot2
        if slot2 is None:
            slot2 = slot1

    d1, dot1 = encode_slot(slot1)
    d2, dot2 = encode_slot(slot2)

    b = bytearray(65)
    b[0] = 0x00  # Report ID dummy requerido por hidraw para reportes sin numerar
    b[1] = 56    # 0x38
    b[2] = 181   # 0xB5
    b[3] = 255 if is_init else 1
    b[4] = 1     # Slot 1 (CPU)
    b[5:8] = d1
    b[8] = dot1
    b[9] = 2     # Slot 2 (GPU)
    b[10:13] = d2
    b[13] = dot2
    b[14] = 0
    b[15] = 0 if is_init else 1
    b[16] = MODE_KEEP if is_init else (mode & 0xFF)
    b[17] = sum(b[:17]) & 0xFF
    return bytes(b)


def parse_reply(data: bytes) -> int | None:
    """Extrae payload[5] (r[6] en Windows) de respuestas de 64 o 65 bytes."""
    if len(data) == 65 and data[0] == 0:
        payload = data[1:]
    elif len(data) == 64:
        payload = data
    else:
        return None
    if payload[0] != 56 or payload[1] != 181:
        return None
    return payload[5]


def format_temp(value: float, decimal: bool = False) -> str:
    """Formatea temperatura al rango del display (000..999 o XX.X si decimal=True)."""
    if not math.isfinite(value):
        return "000"
    clamped = max(0.0, min(999.49, value))
    if decimal and clamped < 99.95:
        rounded_tenths = math.floor(clamped * 10.0 + 0.5) / 10.0
        if rounded_tenths < 99.95:
            return f"{rounded_tenths:04.1f}"
    rounded_int = math.floor(clamped + 0.5)
    return f"{rounded_int:03d}"


def find_hidraw(sys_hidraw: Path = Path("/sys/class/hidraw")) -> str | None:
    """Busca dinámicamente /dev/hidraw* cuyo HID_ID coincida con 1b80:b538."""
    expected = f"HID_ID={TARGET_HID_ID}"
    for uevent in sorted(sys_hidraw.glob("hidraw*/device/uevent")):
        try:
            text = uevent.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line in text.splitlines():
            if line.strip().upper() == expected:
                return f"/dev/{uevent.parent.parent.name}"
    return None


def _collect_hwmon_temps(hwmon: Path) -> tuple[dict[str, Path], Path | None]:
    """Devuelve ({etiqueta_en_minusculas: ruta_input}, primer_input) de un hwmon."""
    candidates: dict[str, Path] = {}
    fallback: Path | None = None
    for inp in sorted(hwmon.glob("temp*_input")):
        if fallback is None:
            fallback = inp
        label_file = hwmon / inp.name.replace("_input", "_label")
        try:
            label = label_file.read_text(encoding="utf-8").strip().lower()
        except OSError:
            continue
        if label and label not in candidates:
            candidates[label] = inp
    return candidates, fallback


def _pick_temp_file(
    candidates: dict[str, Path],
    fallback: Path | None,
    preferred_labels: tuple[str, ...],
) -> Path | None:
    """Elige el temp*_input preferido según prioridad de etiquetas."""
    for label in preferred_labels:
        if label in candidates:
            return candidates[label]
    return fallback


def find_cpu_temp_input(sys_hwmon: Path = Path("/sys/class/hwmon")) -> Path | None:
    """Busca temp*_input de CPU: AMD (k10temp / zenpower) o Intel (coretemp)."""
    entries: list[tuple[str, dict[str, Path], Path | None]] = []
    for hwmon in sorted(sys_hwmon.glob("hwmon*")):
        try:
            name = (hwmon / "name").read_text(encoding="utf-8").strip().lower()
        except OSError:
            continue
        if name == "k10temp" or name.startswith("zenpower") or name == "coretemp":
            candidates, fallback = _collect_hwmon_temps(hwmon)
            if fallback is not None:
                entries.append((name, candidates, fallback))

    # Priorizar AMD k10temp / zenpower
    for name, candidates, fallback in entries:
        if name == "k10temp" or name.startswith("zenpower"):
            return _pick_temp_file(candidates, fallback, ("tctl", "tdie"))

    # Intel coretemp
    for name, candidates, fallback in entries:
        if name == "coretemp":
            if "package id 0" in candidates:
                return candidates["package id 0"]
            for label in sorted(candidates):
                if label.startswith("package id"):
                    return candidates[label]
            return _pick_temp_file(candidates, fallback, ("core 0",))

    return None


# Alias de compatibilidad para gamdias-gui.py
find_k10temp_input = find_cpu_temp_input


def find_gpu_hwmon_input(
    sys_hwmon: Path = Path("/sys/class/hwmon"),
) -> tuple[Path | None, str | None]:
    """Busca temp*_input de GPU en sysfs: AMD (amdgpu) o Intel (xe / i915)."""
    amd_entries: list[tuple[dict[str, Path], Path]] = []
    xe_entries: list[tuple[dict[str, Path], Path]] = []
    i915_entries: list[tuple[dict[str, Path], Path]] = []

    for hwmon in sorted(sys_hwmon.glob("hwmon*")):
        try:
            name = (hwmon / "name").read_text(encoding="utf-8").strip().lower()
        except OSError:
            continue
        if name not in ("amdgpu", "xe", "i915"):
            continue

        candidates, fallback = _collect_hwmon_temps(hwmon)
        if fallback is None:
            # Ignorar dispositivos sin sensor térmico (común en algunas iGPU i915)
            continue

        if name == "amdgpu":
            amd_entries.append((candidates, fallback))
        elif name == "xe":
            xe_entries.append((candidates, fallback))
        else:
            i915_entries.append((candidates, fallback))

    if amd_entries:
        # Si conviven APU + Radeon dedicada, priorizar la que expone junction/mem
        chosen_candidates, chosen_fallback = amd_entries[0]
        for candidates, fallback in amd_entries:
            if "junction" in candidates or "mem" in candidates:
                chosen_candidates, chosen_fallback = candidates, fallback
                break
        path = _pick_temp_file(
            chosen_candidates, chosen_fallback, ("edge", "junction", "mem")
        )
        return path, "amdgpu"

    for driver_name, group in (("xe", xe_entries), ("i915", i915_entries)):
        if group:
            candidates, fallback = group[0]
            path = _pick_temp_file(
                candidates, fallback, ("pkg", "gpu", "edge", "vram")
            )
            return path, driver_name

    return None, None


def read_sysfs_temp(path: Path | None) -> float | None:
    """Lee una temperatura en °C desde sysfs (miligrados / 1000.0)."""
    if path is None:
        return None
    try:
        raw = path.read_text(encoding="utf-8").strip()
        return int(raw) / 1000.0
    except (OSError, ValueError):
        return None


# Alias de compatibilidad para gamdias-gui.py
read_cpu = read_sysfs_temp


class GpuReader:
    """Lee temperatura de GPU: NVIDIA (NVML/nvidia-smi), AMD (amdgpu) o Intel (xe/i915)."""

    def __init__(self) -> None:
        self._lib = None
        self._handle = ctypes.c_void_p()
        self._sysfs_path: Path | None = None
        self._has_nvidia_smi = shutil.which("nvidia-smi") is not None
        self.backend: str = "ninguno"

        # 1) Probar NVML primero (prioriza GPU dedicada NVIDIA en equipos híbridos)
        self._init_nvml()
        if self._lib is not None:
            self.backend = "nvml"
            return

        # 2) Probar sensores del kernel: amdgpu (AMD), xe / i915 (Intel)
        self._sysfs_path, driver = find_gpu_hwmon_input()
        if self._sysfs_path is not None and driver is not None:
            self.backend = driver
            return

        # 3) Último recurso: CLI nvidia-smi si está instalado
        if self._has_nvidia_smi:
            self.backend = "nvidia-smi"

    def _init_nvml(self) -> None:
        try:
            lib = ctypes.CDLL("libnvidia-ml.so.1")
            lib.nvmlInit_v2.restype = ctypes.c_int
            lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [
                ctypes.c_uint,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            lib.nvmlDeviceGetHandleByIndex_v2.restype = ctypes.c_int
            lib.nvmlDeviceGetTemperature.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.POINTER(ctypes.c_uint),
            ]
            lib.nvmlDeviceGetTemperature.restype = ctypes.c_int
            lib.nvmlShutdown.restype = ctypes.c_int

            if lib.nvmlInit_v2() != 0:
                return
            if lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(self._handle)) != 0:
                lib.nvmlShutdown()
                return
            self._lib = lib
        except OSError:
            self._lib = None

    def read(self) -> float | None:
        if self._lib is not None:
            temp = ctypes.c_uint(0)
            res = self._lib.nvmlDeviceGetTemperature(
                self._handle, 0, ctypes.byref(temp)
            )
            if res == 0:
                return float(temp.value)
            if self._has_nvidia_smi:
                return self._read_smi()

        if self._sysfs_path is not None and not self._sysfs_path.exists():
            self._sysfs_path, driver = find_gpu_hwmon_input()
            if driver is not None:
                self.backend = driver

        if self._sysfs_path is not None:
            return read_sysfs_temp(self._sysfs_path)

        if self._has_nvidia_smi:
            return self._read_smi()

        return None

    @staticmethod
    def _read_smi() -> float | None:
        try:
            out = subprocess.check_output(
                [
                    "nvidia-smi",
                    "--query-gpu=temperature.gpu",
                    "--format=csv,noheader",
                ],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            ).strip()
            if not out:
                return None
            return float(out.splitlines()[0].strip())
        except (OSError, subprocess.SubprocessError, ValueError):
            return None

    def close(self) -> None:
        if self._lib is not None:
            try:
                self._lib.nvmlShutdown()
            except Exception:
                pass
            self._lib = None


class AtlasPanel:
    """Manejo de E/S no bloqueante sobre /dev/hidraw* para 1b80:b538."""

    def __init__(self) -> None:
        self.fd: int | None = None
        self.path: str | None = None

    def open(self) -> bool:
        self.close()
        path = find_hidraw()
        if path is None:
            return False
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.fd = fd
        self.path = path
        self.send_frame(build_frame(None, None), timeout=2.2)
        time.sleep(0.4)
        return True

    def _drain_input(self) -> None:
        if self.fd is None:
            return
        while True:
            try:
                chunk = os.read(self.fd, 65)
                if not chunk:
                    break
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                raise

    def send_frame(self, frame: bytes, timeout: float = 1.0) -> tuple[int | None, bytes]:
        if self.fd is None:
            raise OSError(errno.ENODEV, "Panel cerrado")
        self._drain_input()

        _, wlist, _ = select.select([], [self.fd], [], timeout)
        if not wlist:
            raise TimeoutError("Timeout escribiendo en hidraw")
        written = os.write(self.fd, frame)
        if written != len(frame):
            raise OSError(errno.EIO, f"Escritura incompleta: {written}/{len(frame)} bytes")

        rlist, _, _ = select.select([self.fd], [], [], timeout)
        if not rlist:
            return None, b""
        try:
            reply = os.read(self.fd, 65)
        except BlockingIOError:
            return None, b""
        return parse_reply(reply), reply

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
            self.path = None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Control del display GAMDIAS ATLAS E2 (1b80:b538) en Linux."
    )
    parser.add_argument(
        "--mode",
        choices=["cpu", "gpu", "amb", "off", "cycle", "cycle-all", "button"],
        default="cycle",
        help=(
            "cpu/gpu/amb/off: fija el modo físico en el panel; "
            "cycle: rota LEDs CPU <-> GPU; "
            "cycle-all: rota LEDs CPU -> GPU -> AMB; "
            "button: mantiene b[16]=0xFF para usar el botón físico."
        ),
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=4.0,
        help="Segundos por sensor en cycle / cycle-all (por defecto: 4.0).",
    )
    parser.add_argument(
        "--poll",
        type=float,
        default=1.0,
        help="Segundos entre envíos USB (por defecto: 1.0).",
    )
    parser.add_argument(
        "--decimal",
        action="store_true",
        help="Muestra un decimal cuando la temperatura es menor a 99.95 °C (ej. 52.1).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Aplica el modo físico una vez y sale (útil para probar cpu/gpu/amb/off).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Imprime cada lectura enviada, el byte de modo y la respuesta del panel.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.poll <= 0 or args.interval <= 0:
        print("[error] --poll e --interval deben ser mayores a 0.", file=sys.stderr)
        return 2

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    panel = AtlasPanel()
    gpu = GpuReader()
    cpu_path = find_cpu_temp_input()

    if cpu_path is None:
        print(
            "[aviso] No se encontró sensor CPU (k10temp/zenpower/coretemp); se reintentará.",
            file=sys.stderr,
        )
    else:
        print(f"[sensor] CPU: {cpu_path}")
    print(f"[sensor] GPU: {gpu.backend}")

    cycle_order = [MODE_CPU, MODE_GPU]
    if args.mode == "cycle-all":
        cycle_order = [MODE_CPU, MODE_GPU, MODE_AMB]

    fixed_mode_map = {
        "cpu": MODE_CPU,
        "gpu": MODE_GPU,
        "amb": MODE_AMB,
        "off": MODE_OFF,
    }

    cycle_idx = 0
    last_switch = time.monotonic()
    applied_mode: int | None = None
    last_reply: int | None | str = "init"
    last_temp_str = "000"

    try:
        while _running:
            if panel.fd is None:
                try:
                    if not panel.open():
                        if last_reply != "disconnected":
                            print("[estado] Panel 1b80:b538 no encontrado. Reintentando...")
                            last_reply = "disconnected"
                        time.sleep(2.0)
                        continue
                    print(f"[estado] Conectado a {panel.path}")
                    applied_mode = None
                    last_reply = "init"
                except PermissionError:
                    print(
                        "[error] Sin permisos en /dev/hidraw*. Verificá la regla udev 70-gamdias-atlas.rules.",
                        file=sys.stderr,
                    )
                    return 1
                except (OSError, TimeoutError) as exc:
                    print(f"[aviso] Error abriendo panel: {exc}", file=sys.stderr)
                    panel.close()
                    time.sleep(2.0)
                    continue

            if cpu_path is None or not cpu_path.exists():
                cpu_path = find_cpu_temp_input()

            cpu_t = read_cpu(cpu_path)
            gpu_t = gpu.read()

            if args.mode == "button":
                s1 = format_temp(cpu_t, args.decimal) if cpu_t is not None else "000"
                s2 = format_temp(gpu_t, args.decimal) if gpu_t is not None else "000"
                mode_byte = MODE_KEEP
                label = f"BTN s1={s1} s2={s2}"
            else:
                if args.mode in fixed_mode_map:
                    desired_mode = fixed_mode_map[args.mode]
                else:
                    now = time.monotonic()
                    if now - last_switch >= args.interval:
                        cycle_idx = (cycle_idx + 1) % len(cycle_order)
                        last_switch = now
                    desired_mode = cycle_order[cycle_idx]

                if desired_mode == MODE_CPU and cpu_t is not None:
                    val = format_temp(cpu_t, args.decimal)
                    last_temp_str = val
                elif desired_mode == MODE_GPU and gpu_t is not None:
                    val = format_temp(gpu_t, args.decimal)
                    last_temp_str = val
                else:
                    fallback_t = gpu_t if gpu_t is not None else cpu_t
                    if fallback_t is not None:
                        last_temp_str = format_temp(fallback_t, args.decimal)
                    val = last_temp_str

                s1 = s2 = val
                mode_byte = desired_mode if desired_mode != applied_mode else MODE_KEEP
                label = f"[{MODE_LABELS[desired_mode]}] {val} (b16=0x{mode_byte:02x})"

            try:
                sensor, raw_reply = panel.send_frame(
                    build_frame(s1, s2, mode=mode_byte),
                    timeout=1.0,
                )
            except (OSError, TimeoutError) as exc:
                print(
                    f"[aviso] Comunicación interrumpida ({exc}). Reconectando...",
                    file=sys.stderr,
                )
                panel.close()
                time.sleep(2.0)
                continue

            if args.mode != "button" and mode_byte != MODE_KEEP:
                applied_mode = mode_byte

            if sensor != last_reply:
                print(f"[modo] Panel reply_sensor={sensor} | len={len(raw_reply)}")
                last_reply = sensor

            if args.verbose or args.once:
                print(f"-> {label} | reply_sensor={sensor}")

            if args.once:
                break

            time.sleep(args.poll)
    finally:
        panel.close()
        gpu.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
