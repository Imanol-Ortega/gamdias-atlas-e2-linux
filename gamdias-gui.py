#!/usr/bin/env python3
"""Interfaz gráfica PyQt6 con bandeja KDE Plasma para GAMDIAS ATLAS E2."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import signal
import sys

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QRadioButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

PANEL_SCRIPT = Path(__file__).with_name("gamdias-panel.py")
spec = importlib.util.spec_from_file_location("gamdias_panel", PANEL_SCRIPT)
if spec is None or spec.loader is None:
    raise RuntimeError(f"No se pudo cargar {PANEL_SCRIPT}")
gp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gp)

CONFIG_PATH = Path.home() / ".config" / "gamdias-atlas" / "config.json"

MODE_OPTIONS = [
    ("cpu", "TEMP CPU"),
    ("gpu", "TEMP GPU"),
    ("amb", "TEMP AMB (sensor gabinete)"),
    ("off", "Monitor Apagado"),
    ("cycle", "Auto: CPU ↔ GPU"),
    ("cycle-all", "Auto: CPU → GPU → AMB"),
]


def load_config() -> dict:
    defaults = {"mode": "cpu", "interval": 4.0, "decimal": True}
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            defaults.update(data)
    except (OSError, ValueError):
        pass
    if defaults.get("mode") not in dict(MODE_OPTIONS):
        defaults["mode"] = "cpu"
    return defaults


def save_config(mode: str, interval: float, decimal: bool) -> None:
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps(
                {"mode": mode, "interval": interval, "decimal": decimal},
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass


def make_tray_icon() -> QIcon:
    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor("#1b1d22"))
    painter.setPen(QColor("#f5c518"))
    painter.drawRoundedRect(4, 4, 56, 56, 12, 12)
    painter.drawLine(20, 46, 32, 18)
    painter.drawLine(32, 18, 44, 46)
    painter.drawLine(25, 36, 39, 36)
    painter.end()
    return QIcon(pix)


class AtlasWindow(QWidget):
    def __init__(self, start_minimized: bool = False) -> None:
        super().__init__()
        self.cfg = load_config()
        self.current_mode: str = self.cfg["mode"]
        self.applied_hw_mode: int | None = None
        self.cycle_idx = 0
        self.ticks_in_phase = 0
        self.last_temp_str = "000"
        self.quitting = False

        self.panel = gp.AtlasPanel()
        self.gpu = gp.GpuReader()
        self.cpu_path = gp.find_k10temp_input()

        self.icon = make_tray_icon()
        self.setWindowTitle("GAMDIAS ATLAS E2 Control")
        self.setWindowIcon(self.icon)
        self.setFixedWidth(360)

        self._build_ui()
        self._build_tray()
        self._apply_style()

        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

        self._tick(advance_cycle=False)
        if start_minimized and self.tray is not None:
            self.hide()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(12)

        card = QFrame()
        card.setObjectName("displayCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(16, 14, 16, 14)
        card_layout.setSpacing(4)

        self.lbl_big = QLabel("--.- °C")
        self.lbl_big.setObjectName("bigTemp")
        self.lbl_big.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(self.lbl_big)

        self.lbl_active = QLabel("Modo: --")
        self.lbl_active.setObjectName("activeMode")
        self.lbl_active.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(self.lbl_active)

        self.lbl_sensors = QLabel("CPU: -- °C   |   GPU: -- °C")
        self.lbl_sensors.setObjectName("sensors")
        self.lbl_sensors.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(self.lbl_sensors)

        root.addWidget(card)

        lbl_sec = QLabel("Modo de visualización del panel")
        lbl_sec.setObjectName("sectionTitle")
        root.addWidget(lbl_sec)

        self.btn_group = QButtonGroup(self)
        self.radios: dict[str, QRadioButton] = {}
        for key, label in MODE_OPTIONS:
            rb = QRadioButton(label)
            rb.setChecked(key == self.current_mode)
            rb.toggled.connect(lambda checked, k=key: self._on_mode_radio(k, checked))
            self.btn_group.addButton(rb)
            self.radios[key] = rb
            root.addWidget(rb)

        opts_row = QHBoxLayout()
        opts_row.setSpacing(10)

        lbl_int = QLabel("Intervalo (s):")
        self.spin_interval = QDoubleSpinBox()
        self.spin_interval.setRange(1.0, 60.0)
        self.spin_interval.setSingleStep(1.0)
        self.spin_interval.setValue(float(self.cfg["interval"]))
        self.spin_interval.valueChanged.connect(self._on_option_change)

        self.chk_decimal = QCheckBox("Décimas (XX.X)")
        self.chk_decimal.setChecked(bool(self.cfg["decimal"]))
        self.chk_decimal.toggled.connect(self._on_option_change)

        opts_row.addWidget(lbl_int)
        opts_row.addWidget(self.spin_interval)
        opts_row.addStretch()
        opts_row.addWidget(self.chk_decimal)
        root.addLayout(opts_row)

        self.lbl_status = QLabel("Conectando al panel 1b80:b538...")
        self.lbl_status.setObjectName("status")
        root.addWidget(self.lbl_status)

        btn_row = QHBoxLayout()
        btn_tray = QPushButton("Ocultar en bandeja")
        btn_tray.clicked.connect(self.hide)
        btn_quit = QPushButton("Salir")
        btn_quit.setObjectName("quitBtn")
        btn_quit.clicked.connect(self._quit_app)
        btn_row.addWidget(btn_tray)
        btn_row.addWidget(btn_quit)
        root.addLayout(btn_row)

    def _build_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = None
            return
        self.tray = QSystemTrayIcon(self.icon, self)
        self.tray.setToolTip("GAMDIAS ATLAS E2")
        menu = QMenu()

        for key, label in MODE_OPTIONS:
            act = QAction(label, self)
            act.triggered.connect(lambda _checked=False, k=key: self.set_mode(k))
            menu.addAction(act)

        menu.addSeparator()
        act_show = QAction("Mostrar ventana", self)
        act_show.triggered.connect(self._restore_window)
        menu.addAction(act_show)

        act_quit = QAction("Salir", self)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_quit)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _apply_style(self) -> None:
        self.setStyleSheet(
            """
            QWidget {
                background-color: #111214;
                color: #e6e7eb;
                font-size: 13px;
            }
            #displayCard {
                background-color: #090a0c;
                border: 1px solid #2a2d35;
                border-radius: 10px;
            }
            #bigTemp {
                font-size: 40px;
                font-weight: 700;
                color: #ffffff;
            }
            #activeMode {
                font-size: 14px;
                font-weight: 600;
                color: #f5c518;
            }
            #sensors, #status {
                color: #9ba1ad;
                font-size: 12px;
            }
            #sectionTitle {
                color: #f5c518;
                font-weight: 600;
                margin-top: 4px;
            }
            QRadioButton, QCheckBox {
                spacing: 8px;
                padding: 2px 0;
            }
            QPushButton {
                background-color: #1e2128;
                border: 1px solid #30343f;
                border-radius: 6px;
                padding: 6px 12px;
            }
            QPushButton:hover {
                background-color: #272b34;
                border-color: #f5c518;
            }
            #quitBtn:hover {
                border-color: #e05252;
                color: #ffb3b3;
            }
            QDoubleSpinBox {
                background-color: #1b1d22;
                border: 1px solid #30343f;
                border-radius: 5px;
                padding: 3px 6px;
            }
            """
        )

    def _on_mode_radio(self, key: str, checked: bool) -> None:
        if checked and key != self.current_mode:
            self.set_mode(key, sync_radio=False)

    def set_mode(self, key: str, sync_radio: bool = True) -> None:
        self.current_mode = key
        self.cycle_idx = 0
        self.ticks_in_phase = 0
        self.applied_hw_mode = None
        if sync_radio and key in self.radios:
            self.radios[key].blockSignals(True)
            self.radios[key].setChecked(True)
            self.radios[key].blockSignals(False)
        save_config(
            self.current_mode,
            float(self.spin_interval.value()),
            self.chk_decimal.isChecked(),
        )
        self._tick(advance_cycle=False)

    def _on_option_change(self) -> None:
        save_config(
            self.current_mode,
            float(self.spin_interval.value()),
            self.chk_decimal.isChecked(),
        )
        self._tick(advance_cycle=False)

    def _desired_hw_mode(self) -> int:
        if self.current_mode == "cpu":
            return gp.MODE_CPU
        if self.current_mode == "gpu":
            return gp.MODE_GPU
        if self.current_mode == "amb":
            return gp.MODE_AMB
        if self.current_mode == "off":
            return gp.MODE_OFF
        order = (
            [gp.MODE_CPU, gp.MODE_GPU]
            if self.current_mode == "cycle"
            else [gp.MODE_CPU, gp.MODE_GPU, gp.MODE_AMB]
        )
        return order[self.cycle_idx % len(order)]

    def _tick(self, advance_cycle: bool = True) -> None:
        if self.cpu_path is None or not self.cpu_path.exists():
            self.cpu_path = gp.find_k10temp_input()

        cpu_t = gp.read_cpu(self.cpu_path)
        gpu_t = self.gpu.read()
        dec = self.chk_decimal.isChecked()

        cpu_disp = f"{cpu_t:.1f}" if cpu_t is not None else "--"
        gpu_disp = f"{gpu_t:.1f}" if gpu_t is not None else "--"
        self.lbl_sensors.setText(f"CPU: {cpu_disp} °C   |   GPU: {gpu_disp} °C")

        if advance_cycle and self.current_mode in ("cycle", "cycle-all"):
            interval = max(1, int(round(self.spin_interval.value())))
            self.ticks_in_phase += 1
            if self.ticks_in_phase >= interval:
                order_len = 2 if self.current_mode == "cycle" else 3
                self.cycle_idx = (self.cycle_idx + 1) % order_len
                self.ticks_in_phase = 0

        desired = self._desired_hw_mode()

        if desired == gp.MODE_CPU and cpu_t is not None:
            val = gp.format_temp(cpu_t, dec)
            self.last_temp_str = val
            big_txt = f"{val} °C"
            mode_txt = "Modo físico: TEMP CPU"
        elif desired == gp.MODE_GPU and gpu_t is not None:
            val = gp.format_temp(gpu_t, dec)
            self.last_temp_str = val
            big_txt = f"{val} °C"
            mode_txt = "Modo físico: TEMP GPU"
        elif desired == gp.MODE_AMB:
            fb = gpu_t if gpu_t is not None else cpu_t
            if fb is not None:
                self.last_temp_str = gp.format_temp(fb, dec)
            val = self.last_temp_str
            big_txt = "NTC AMB"
            mode_txt = "Modo físico: TEMP AMB (sensor interno)"
        elif desired == gp.MODE_OFF:
            val = self.last_temp_str
            big_txt = "APAGADO"
            mode_txt = "Modo físico: Monitor Apagado"
        else:
            val = self.last_temp_str
            big_txt = f"{val} °C"
            mode_txt = f"Modo físico: {gp.MODE_LABELS.get(desired, '?')}"

        self.lbl_big.setText(big_txt)
        self.lbl_active.setText(mode_txt)

        if self.panel.fd is None:
            try:
                if not self.panel.open():
                    self.lbl_status.setText("Panel 1b80:b538 no encontrado. Reintentando...")
                    return
                self.applied_hw_mode = None
            except PermissionError:
                self.lbl_status.setText("Sin permisos en /dev/hidraw* (revisá regla udev).")
                return
            except (OSError, TimeoutError) as exc:
                self.lbl_status.setText(f"Error abriendo panel: {exc}")
                self.panel.close()
                return

        mode_byte = desired if desired != self.applied_hw_mode else gp.MODE_KEEP
        try:
            reply, _raw = self.panel.send_frame(
                gp.build_frame(val, val, mode=mode_byte),
                timeout=1.0,
            )
            if mode_byte != gp.MODE_KEEP:
                self.applied_hw_mode = mode_byte
            self.lbl_status.setText(f"Conectado ({self.panel.path})  •  reply={reply}")
        except (OSError, TimeoutError) as exc:
            self.lbl_status.setText(f"Reconectando... ({exc})")
            self.panel.close()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            if self.isVisible():
                self.hide()
            else:
                self._restore_window()

    def _restore_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event) -> None:
        if not self.quitting and self.tray is not None:
            self.hide()
            event.ignore()
            return
        self.cleanup()
        event.accept()

    def _quit_app(self) -> None:
        self.quitting = True
        self.cleanup()
        QApplication.quit()

    def cleanup(self) -> None:
        self.timer.stop()
        self.panel.close()
        self.gpu.close()
        if self.tray is not None:
            self.tray.hide()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="Arranca oculto en la bandeja del sistema.",
    )
    args = parser.parse_args()

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    win = AtlasWindow(start_minimized=args.minimized)
    signal.signal(signal.SIGINT, lambda *_: win._quit_app())
    signal.signal(signal.SIGTERM, lambda *_: win._quit_app())
    if not (args.minimized and win.tray is not None):
        win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
