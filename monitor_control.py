#!/usr/bin/env python3
"""
Monitor Tray - control monitors over DDC/CI from the system tray.

Hotkeys (global, work while the window is hidden):
    F7  / F8  / F9            -> toggle power of monitor A / monitor B / both
    Shift+F7 / F8 / F9        -> toggle brightness default <-> low for A / B / both

Install:
    pip install PySide6 monitorcontrol keyboard

Run:
    python monitor_tray.py            (opens settings window)
    python monitor_tray.py --hidden   (starts straight in the tray)

Notes:
  * All DDC/CI calls run on worker threads, so the UI never blocks.
  * Monitors are identified by their Windows hardware ID (e.g. GSM5ABB).
    monitorcontrol only exposes monitors by index, so the index is found by
    matching Windows' display enumeration order (same order monitorcontrol uses).
"""
from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from dataclasses import dataclass

if sys.platform != "win32":
    sys.exit("This app only supports Windows.")

from PySide6.QtCore import QObject, QSettings, Qt, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QSpinBox,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

try:
    import keyboard  # global hotkeys
except ImportError:  # pragma: no cover
    keyboard = None

from monitorcontrol import PowerMode, get_monitors

APP_NAME = "Monitor Tray"

# slot id -> (default hardware ID, power hotkey)
SLOTS = {
    "A": ("GSM5ABB", "F7"),
    "B": ("GSM5AB8", "F8"),
}
# hotkey -> slots it controls
HOTKEYS = {"f7": ["A"], "f8": ["B"], "f9": ["A", "B"]}
# Keys that are swallowed (hidden from the focused app) only when that app's
# executable matches. Keys not listed here are never swallowed.
# Add e.g. "msedge.exe" to the set to cover Edge as well.
BLOCK_RULES = {"f7": {"chrome.exe"}}

OFF_MODES = [
    ("Soft off / standby (0x04)", "off_soft"),
    ("Standby (0x02)", "standby"),
    ("Suspend (0x03)", "suspend"),
    ("Hard off (0x05)", "off_hard"),
]


# --------------------------------------------------------------------------- #
# Windows display enumeration (to map hardware IDs such as GSM5ABB -> index)
# --------------------------------------------------------------------------- #
class DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("DeviceName", wintypes.WCHAR * 32),
        ("DeviceString", wintypes.WCHAR * 128),
        ("StateFlags", wintypes.DWORD),
        ("DeviceID", wintypes.WCHAR * 128),
        ("DeviceKey", wintypes.WCHAR * 128),
    ]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


# IMPORTANT: use a private WinDLL instance. ctypes.windll.user32 is shared with
# monitorcontrol, and setting argtypes on it would break monitorcontrol's own calls.
_user32 = ctypes.WinDLL("user32")
EDD_GET_DEVICE_INTERFACE_NAME = 0x00000001
DISPLAY_DEVICE_ACTIVE = 0x00000001
_MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
)
_user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFOEXW)]
_user32.GetMonitorInfoW.restype = wintypes.BOOL
_user32.EnumDisplayDevicesW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.POINTER(DISPLAY_DEVICEW),
    wintypes.DWORD,
]
_user32.EnumDisplayDevicesW.restype = wintypes.BOOL
_user32.EnumDisplayMonitors.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(wintypes.RECT),
    _MONITORENUMPROC,
    wintypes.LPARAM,
]
_user32.EnumDisplayMonitors.restype = wintypes.BOOL
_user32.ShowWindow.argtypes = [wintypes.HANDLE, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL


_kernel32 = ctypes.WinDLL("kernel32")
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
]
_kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HANDLE
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def foreground_process_name() -> str:
    """Executable name (lower-case, e.g. 'chrome.exe') of the focused window, or ''."""
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return ""
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        _kernel32.CloseHandle(handle)


def _model_from_device_id(device_id: str) -> str:
    """Parse the hardware ID out of a monitor device ID.

    Interface path: \\\\?\\DISPLAY#GSM5ABB#5&26261cb&0&UID24837#{guid}
    Plain form:     MONITOR\\GSM5ABB\\{guid}\\0001
    """
    if "#" in device_id:
        parts = device_id.lstrip("\\?").split("#")
        if len(parts) > 1 and parts[1]:
            return parts[1]
    parts = device_id.split("\\")
    if len(parts) > 1 and parts[1]:
        return parts[1]
    return "UNKNOWN"


def detect_displays() -> list[tuple[str, str]]:
    """Return [(device_name, hardware_id)] in EnumDisplayMonitors order."""
    found: list[tuple[str, str]] = []

    def callback(hmon, hdc, rect, lparam):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(info)
        if not _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return True
        device = info.szDevice
        model = "UNKNOWN"
        n = 0
        while True:
            dd = DISPLAY_DEVICEW()
            dd.cb = ctypes.sizeof(dd)
            if not _user32.EnumDisplayDevicesW(
                device, n, ctypes.byref(dd), EDD_GET_DEVICE_INTERFACE_NAME
            ):
                break
            if dd.StateFlags & DISPLAY_DEVICE_ACTIVE:
                model = _model_from_device_id(dd.DeviceID)
                break
            n += 1
        found.append((device, model))
        return True

    _user32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(callback), 0)
    return found


class MonitorError(RuntimeError):
    pass


def resolve_monitor(model: str):
    """Find the monitorcontrol Monitor object for a hardware ID."""
    displays = detect_displays()
    idx = next((i for i, (_, m) in enumerate(displays) if m.upper() == model.upper()), None)
    if idx is None:
        seen = ", ".join(m for _, m in displays) or "none"
        raise MonitorError(f"{model} not found among displays ({seen})")
    monitors = get_monitors()
    if idx >= len(monitors):
        raise MonitorError(
            f"{model} is display #{idx} but monitorcontrol only sees {len(monitors)} monitor(s)"
        )
    return monitors[idx]


# --------------------------------------------------------------------------- #
# Controller: runs DDC/CI operations on worker threads
# --------------------------------------------------------------------------- #
@dataclass
class SlotState:
    model: str
    power_on: bool = True
    is_low: bool = False
    busy: bool = False


class Controller(QObject):
    log = Signal(str)
    state_changed = Signal(str, bool, bool)  # slot, power_on, is_low
    failed = Signal(str, str)  # slot, message

    def __init__(self, settings_getter):
        super().__init__()
        self._settings = settings_getter  # callable -> dict(default, low, off_mode)
        self._lock = threading.Lock()
        self.slots = {k: SlotState(model=v[0]) for k, v in SLOTS.items()}
        # One single-thread executor per monitor: ops on the same monitor are
        # serialised, different monitors run in parallel.
        self._executors = {k: ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"ddc-{k}") for k in SLOTS}

    def set_model(self, slot: str, model: str):
        self.slots[slot].model = model

    def request(self, slot: str, op: str):
        """op is 'power' or 'brightness'. Returns immediately."""
        st = self.slots[slot]
        with self._lock:
            if st.busy:
                self.log.emit(f"[{slot}] busy, ignoring {op} request")
                return
            st.busy = True
        cfg = self._settings()
        self._executors[slot].submit(self._run, slot, op, st.model, cfg)

    def _run(self, slot: str, op: str, model: str, cfg: dict):
        st = self.slots[slot]
        try:
            monitor = resolve_monitor(model)
            with monitor:
                if op == "power":
                    self._toggle_power(slot, st, monitor, cfg)
                else:
                    self._toggle_brightness(slot, st, monitor, cfg)
            self.state_changed.emit(slot, st.power_on, st.is_low)
        except Exception as exc:  # noqa: BLE001 - report everything to the UI
            self.failed.emit(slot, f"{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                st.busy = False

    def _toggle_power(self, slot, st: SlotState, monitor, cfg):
        is_on = st.power_on
        try:  # newer monitorcontrol versions can read the real state
            is_on = monitor.get_power_mode() == PowerMode.on
        except Exception:  # noqa: BLE001 - fall back to remembered state
            pass
        if is_on:
            monitor.set_power_mode(getattr(PowerMode, cfg["off_mode"]))
            st.power_on = False
            self.log.emit(f"[{slot}] {st.model}: power OFF ({cfg['off_mode']})")
        else:
            monitor.set_power_mode(PowerMode.on)
            st.power_on = True
            self.log.emit(f"[{slot}] {st.model}: power ON")

    def _toggle_brightness(self, slot, st: SlotState, monitor, cfg):
        default, low = cfg["default"], cfg["low"]
        is_low = st.is_low
        if default != low:
            try:  # decide from the real current brightness when readable
                current = monitor.get_luminance()
                is_low = abs(current - low) <= abs(current - default)
            except Exception:  # noqa: BLE001
                pass
        target = default if is_low else low
        monitor.set_luminance(target)
        st.is_low = not is_low
        st.power_on = True  # we just talked to it, so it is awake
        self.log.emit(f"[{slot}] {st.model}: brightness -> {target} ({'LOW' if st.is_low else 'DEFAULT'})")

    def shutdown(self):
        for ex in self._executors.values():
            ex.shutdown(wait=False, cancel_futures=True)


# --------------------------------------------------------------------------- #
# Global hotkeys (the `keyboard` library runs its own listener thread)
# --------------------------------------------------------------------------- #
class HotkeyListener(QObject):
    """Global F7/F8/F9 (+Shift) listener.

    Registered as a *blocking* hook, so the callback decides whether each key
    event reaches other applications: returning True lets it through, returning
    False swallows it. (It must return an explicit bool - None would swallow
    every key on the keyboard.)

    Which keys get swallowed, and in which apps, is controlled by BLOCK_RULES.
    """

    pressed = Signal(str, bool)  # key name, shift held

    def __init__(self):
        super().__init__()
        self._down: set[str] = set()
        self._swallowed: set[str] = set()  # keys whose current press we are hiding
        self._shift = False
        self.block_keys = True  # master switch for BLOCK_RULES
        self._hook = None

    def start(self):
        self._hook = keyboard.hook(self._on_event, suppress=True)

    def stop(self):
        if self._hook is not None:
            keyboard.unhook(self._hook)
            self._hook = None

    def _should_block(self, name: str) -> bool:
        apps = BLOCK_RULES.get(name)
        return bool(apps) and foreground_process_name() in apps

    def _on_event(self, event) -> bool:
        # Runs inside the OS keyboard hook for EVERY key: keep it tiny and never raise.
        try:
            name = (event.name or "").lower()
            is_down = event.event_type == keyboard.KEY_DOWN
            if "shift" in name:
                self._shift = is_down
                return True
            if name not in HOTKEYS:
                return True
            if is_down:
                if name not in self._down:  # first press (not auto-repeat)
                    self._down.add(name)
                    # decide once per press, so down/repeat/up are treated consistently
                    if self.block_keys and not self._shift and self._should_block(name):
                        self._swallowed.add(name)
                    self.pressed.emit(name, self._shift)
                return name not in self._swallowed
            self._down.discard(name)
            blocked = name in self._swallowed
            self._swallowed.discard(name)
            return not blocked
        except Exception:  # noqa: BLE001
            logging.exception("Hotkey callback failed")
            return True


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
def make_icon() -> QIcon:
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(QColor("#1f2937"), 3))
    p.setBrush(QBrush(QColor("#3b82f6")))
    p.drawRoundedRect(6, 10, 52, 34, 4, 4)
    p.setBrush(QBrush(QColor("#1f2937")))
    p.drawRect(28, 44, 8, 8)
    p.drawRoundedRect(18, 52, 28, 5, 2, 2)
    p.end()
    return QIcon(pix)


def level_row(initial: int):
    """Slider + spinbox pair kept in sync. Returns (widget, spinbox)."""
    slider = QSlider(Qt.Horizontal)
    slider.setRange(0, 100)
    spin = QSpinBox()
    spin.setRange(0, 100)
    spin.setSuffix(" %")
    slider.valueChanged.connect(spin.setValue)
    spin.valueChanged.connect(slider.setValue)
    spin.setValue(initial)
    box = QWidget()
    lay = QHBoxLayout(box)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.addWidget(slider, 1)
    lay.addWidget(spin)
    return box, spin


class MainWindow(QWidget):
    def __init__(self, tray: QSystemTrayIcon):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(make_icon())
        self.resize(520, 620)
        self.tray = tray
        self.qs = QSettings("MonitorTray", "MonitorTray")
        self._told_about_tray = False

        self.controller = Controller(self.current_config)
        self.controller.log.connect(self.append_log)
        self.controller.state_changed.connect(self.on_state_changed)
        self.controller.failed.connect(self.on_failed)

        root = QVBoxLayout(self)

        # --- brightness settings
        box = QGroupBox("Brightness levels (Shift + F7/F8/F9 toggles between them)")
        form = QFormLayout(box)
        row, self.default_spin = level_row(int(self.qs.value("default", 70)))
        form.addRow("Default brightness", row)
        row, self.low_spin = level_row(int(self.qs.value("low", 20)))
        form.addRow("Low-mode brightness", row)
        self.off_combo = QComboBox()
        for label, name in OFF_MODES:
            self.off_combo.addItem(label, name)
        idx = self.off_combo.findData(self.qs.value("off_mode", "off_soft"))
        self.off_combo.setCurrentIndex(max(idx, 0))
        form.addRow("Power-off mode", self.off_combo)
        root.addWidget(box)
        self.block_check = QCheckBox("Hide F7 from Chrome (stops its caret-browsing popup)")
        self.block_check.setChecked(str(self.qs.value("block_keys", "true")).lower() == "true")
        self.block_check.toggled.connect(self.save_settings)
        root.addWidget(self.block_check)
        for w in (self.default_spin, self.low_spin):
            w.valueChanged.connect(self.save_settings)
        self.off_combo.currentIndexChanged.connect(self.save_settings)

        # --- per-monitor panels
        self.model_combos: dict[str, QComboBox] = {}
        self.status_labels: dict[str, QLabel] = {}
        for slot, (default_model, key) in SLOTS.items():
            saved = str(self.qs.value(f"model_{slot}", default_model))
            self.controller.set_model(slot, saved)
            g = QGroupBox(f"Monitor {slot}  -  {key} power, Shift+{key} brightness")
            gl = QVBoxLayout(g)
            combo = QComboBox()
            combo.currentIndexChanged.connect(lambda _=0, s=slot: self.on_model_changed(s))
            self.model_combos[slot] = combo
            gl.addWidget(combo)
            status = QLabel()
            self.status_labels[slot] = status
            gl.addWidget(status)
            btns = QHBoxLayout()
            b1 = QPushButton("Toggle power")
            b2 = QPushButton("Toggle brightness")
            b1.clicked.connect(lambda _=False, s=slot: self.controller.request(s, "power"))
            b2.clicked.connect(lambda _=False, s=slot: self.controller.request(s, "brightness"))
            btns.addWidget(b1)
            btns.addWidget(b2)
            gl.addLayout(btns)
            root.addWidget(g)
            self.update_status(slot)

        refresh = QPushButton("Re-detect monitors")
        refresh.clicked.connect(self.populate_monitors)
        root.addWidget(refresh)
        root.addWidget(QLabel("F9 / Shift+F9 act on both monitors at the same time."))

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(300)
        root.addWidget(self.log_view, 1)

        self.populate_monitors()

    # ---- settings
    def current_config(self) -> dict:
        return {
            "default": self.default_spin.value(),
            "low": self.low_spin.value(),
            "off_mode": self.off_combo.currentData(),
        }

    def save_settings(self, *_):
        self.qs.setValue("default", self.default_spin.value())
        self.qs.setValue("low", self.low_spin.value())
        self.qs.setValue("off_mode", self.off_combo.currentData())
        self.qs.setValue("block_keys", self.block_check.isChecked())

    # ---- monitors
    def populate_monitors(self):
        displays = detect_displays()
        self.append_log("Detected displays: " + (", ".join(f"{m} ({d})" for d, m in displays) or "none"))
        for slot, combo in self.model_combos.items():
            wanted = self.controller.slots[slot].model
            combo.blockSignals(True)
            combo.clear()
            for device, model in displays:
                combo.addItem(f"{model}   {device}", model)
            if combo.findData(wanted) < 0:
                combo.addItem(f"{wanted}   (not detected)", wanted)
            combo.setCurrentIndex(combo.findData(wanted))
            combo.blockSignals(False)

    def on_model_changed(self, slot: str):
        model = self.model_combos[slot].currentData()
        if model:
            self.controller.set_model(slot, model)
            self.qs.setValue(f"model_{slot}", model)

    # ---- hotkeys / controller callbacks
    def on_hotkey(self, key: str, shift: bool):
        op = "brightness" if shift else "power"
        for slot in HOTKEYS[key]:
            self.controller.request(slot, op)  # returns immediately

    def update_status(self, slot: str):
        st = self.controller.slots[slot]
        self.status_labels[slot].setText(
            f"Power: {'ON' if st.power_on else 'OFF'}    |    "
            f"Brightness mode: {'LOW' if st.is_low else 'DEFAULT'}"
        )

    def on_state_changed(self, slot, power_on, is_low):
        self.update_status(slot)

    def on_failed(self, slot, message):
        self.append_log(f"[{slot}] ERROR: {message}")
        self.tray.showMessage(APP_NAME, f"Monitor {slot}: {message}", QSystemTrayIcon.Warning, 4000)

    def append_log(self, text: str):
        logging.info(text)
        self.log_view.appendPlainText(text)

    # ---- window behaviour: closing hides to tray
    def closeEvent(self, event):
        event.ignore()
        self.hide()
        if not self._told_about_tray:
            self._told_about_tray = True
            self.tray.showMessage(APP_NAME, "Still running in the tray. Hotkeys F7/F8/F9 are active.",
                                  QSystemTrayIcon.Information, 3000)


LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "monitor_tray.log")
INSTANCE_KEY = "MonitorTray-single-instance"


def setup_logging():
    """Log to a file so errors are visible even under pythonw.exe (no console)."""
    logging.basicConfig(
        filename=LOG_PATH,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    # pythonw.exe has no stdout/stderr; make writes to them harmless
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    sys.excepthook = lambda t, v, tb: logging.critical("Uncaught exception", exc_info=(t, v, tb))
    threading.excepthook = lambda a: logging.error(
        "Thread exception", exc_info=(a.exc_type, a.exc_value, a.exc_traceback)
    )


def notify_running_instance() -> bool:
    """If another instance is running, ask it to show its window. True if found."""
    sock = QLocalSocket()
    sock.connectToServer(INSTANCE_KEY)
    if sock.waitForConnected(300):
        sock.write(b"show")
        sock.flush()
        sock.waitForBytesWritten(300)
        sock.disconnectFromServer()
        return True
    return False


def main() -> int:
    setup_logging()
    logging.info("Starting %s", APP_NAME)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    if notify_running_instance():
        logging.info("Already running; asked the existing instance to show its window")
        return 0

    if keyboard is None:
        QMessageBox.critical(None, APP_NAME, "The 'keyboard' package is missing.\n\npip install keyboard")
        return 1
    if not QSystemTrayIcon.isSystemTrayAvailable():
        QMessageBox.critical(None, APP_NAME, "No system tray available.")
        return 1

    tray = QSystemTrayIcon(make_icon())
    tray.setToolTip(f"{APP_NAME}  (F7 / F8 / F9)")
    window = MainWindow(tray)

    # Windows applies the launcher's STARTUPINFO show-flag (e.g. SW_HIDE from
    # WScript.Shell.Run(..., 0)) to the FIRST ShowWindow call of the process and
    # ignores its argument. Burn that first call on a harmless SW_HIDE so that
    # the real window.show() calls afterwards behave normally.
    try:
        _user32.ShowWindow(int(window.winId()), 0)
    except Exception:  # noqa: BLE001
        logging.exception("Could not prime ShowWindow")

    def show_window():
        window.show()
        window.setWindowState(window.windowState() & ~Qt.WindowMinimized)
        window.raise_()
        window.activateWindow()

    # single-instance server: a second launch just opens this window
    server = QLocalServer()
    QLocalServer.removeServer(INSTANCE_KEY)
    server.listen(INSTANCE_KEY)

    def on_new_connection():
        conn = server.nextPendingConnection()
        if conn is not None:
            conn.close()
        show_window()

    server.newConnection.connect(on_new_connection)

    listener = HotkeyListener()
    listener.block_keys = window.block_check.isChecked()
    window.block_check.toggled.connect(lambda v: setattr(listener, 'block_keys', v))
    listener.pressed.connect(window.on_hotkey)  # queued: emitted from the keyboard thread
    listener.start()

    menu = QMenu()
    for label, slots in (("Toggle monitor A power (F7)", ["A"]),
                         ("Toggle monitor B power (F8)", ["B"]),
                         ("Toggle both power (F9)", ["A", "B"])):
        act = QAction(label, menu)
        act.triggered.connect(lambda _=False, s=slots: [window.controller.request(x, "power") for x in s])
        menu.addAction(act)
    menu.addSeparator()
    act_show = QAction("Settings...", menu)
    act_show.triggered.connect(show_window)
    menu.addAction(act_show)

    def quit_app():
        listener.stop()
        window.controller.shutdown()
        server.close()
        tray.hide()
        app.quit()

    act_quit = QAction("Quit", menu)
    act_quit.triggered.connect(quit_app)
    menu.addAction(act_quit)
    tray.setContextMenu(menu)
    tray.activated.connect(
        lambda reason: show_window()
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick) else None
    )
    tray.show()

    if "--hidden" not in sys.argv:
        show_window()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
