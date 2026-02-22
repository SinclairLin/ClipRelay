import asyncio
import argparse
import json
import queue
import re
import sys
import threading
import time
from pathlib import Path
from tkinter import messagebox
from urllib.parse import quote

import pyperclip
import websockets

from cp_client import extract_code, load_config

try:
    import customtkinter as ctk
except Exception:
    ctk = None

try:
    import winreg
except Exception:
    winreg = None


APP_AUTOSTART_NAME = "ClipRelayGUI"
WINDOWS_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def normalize_base(raw: str) -> str:
    text = (raw or "").strip()
    text = re.sub(r"^(?:https?|wss?)://", "", text, flags=re.IGNORECASE)
    return text.strip().strip("/")


def as_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return default


def build_ws_url(base: str, room: str, token: str, use_tls: bool) -> str:
    scheme = "wss" if use_tls else "ws"
    room_q = quote(room, safe="")
    token_q = quote(token, safe="")
    return f"{scheme}://{base}/ws?room={room_q}&token={token_q}"


def is_windows() -> bool:
    return sys.platform.startswith("win")


def quote_arg(raw: str) -> str:
    return '"' + raw.replace('"', '\\"') + '"'


def build_autostart_command(start_minimized: bool) -> str:
    args = []
    if getattr(sys, "frozen", False):
        args.append(str(Path(sys.executable).resolve()))
    else:
        args.append(str(Path(sys.executable).resolve()))
        args.append(str(Path(__file__).resolve()))
    if start_minimized:
        args.append("--start-minimized")
    return " ".join(quote_arg(x) for x in args)


def get_windows_autostart_state() -> tuple[bool, bool]:
    if not is_windows() or winreg is None:
        return False, False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_RUN_KEY, 0, winreg.KEY_READ) as key:
            command, _ = winreg.QueryValueEx(key, APP_AUTOSTART_NAME)
            minimized = "--start-minimized" in str(command)
            return True, minimized
    except FileNotFoundError:
        return False, False
    except OSError:
        return False, False


def set_windows_autostart(enabled: bool, start_minimized: bool) -> tuple[bool, str]:
    if not is_windows():
        return False, "Autostart is only supported on Windows."
    if winreg is None:
        return False, "Windows registry module is unavailable."

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                command = build_autostart_command(start_minimized=start_minimized)
                winreg.SetValueEx(key, APP_AUTOSTART_NAME, 0, winreg.REG_SZ, command)
                return True, "Windows startup enabled."
            try:
                winreg.DeleteValue(key, APP_AUTOSTART_NAME)
            except FileNotFoundError:
                pass
            return True, "Windows startup disabled."
    except OSError as exc:
        return False, f"Failed to update startup registry: {exc}"


class TrayManager:
    def __init__(self, on_show, on_hide, on_exit):
        self.on_show = on_show
        self.on_hide = on_hide
        self.on_exit = on_exit
        self.icon = None
        self.thread: threading.Thread | None = None
        self.ready = False
        self.available = False
        self.pystray = None
        self.Image = None
        self.ImageDraw = None
        self._load_deps()

    def _load_deps(self):
        try:
            import pystray
            from PIL import Image, ImageDraw

            self.pystray = pystray
            self.Image = Image
            self.ImageDraw = ImageDraw
            self.available = True
        except Exception:
            self.available = False

    def _build_image(self):
        image = self.Image.new("RGB", (64, 64), color=(25, 118, 210))
        draw = self.ImageDraw.Draw(image)
        draw.rectangle((18, 14, 46, 50), outline=(255, 255, 255), width=4)
        draw.rectangle((24, 8, 40, 16), outline=(255, 255, 255), width=4)
        return image

    def _run(self):
        menu = self.pystray.Menu(
            self.pystray.MenuItem("Show Window", lambda _icon, _item: self.on_show()),
            self.pystray.MenuItem("Hide To Tray", lambda _icon, _item: self.on_hide()),
            self.pystray.MenuItem("Exit", lambda _icon, _item: self.on_exit()),
        )
        self.icon = self.pystray.Icon("ClipRelayGUI", self._build_image(), "ClipRelay GUI", menu=menu)
        self.ready = True
        self.icon.run()

    def start(self) -> bool:
        if not self.available:
            return False
        if self.thread and self.thread.is_alive():
            return True

        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

        deadline = time.time() + 2.0
        while time.time() < deadline:
            if self.ready:
                return True
            time.sleep(0.05)
        return self.ready

    def stop(self):
        icon = self.icon
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=2.0)
        self.thread = None
        self.icon = None
        self.ready = False


class RelayWorker:
    def __init__(self, config: dict, event_cb):
        self.config = config
        self.event_cb = event_cb
        self.stop_event = threading.Event()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread: threading.Thread | None = None
        self.ws = None

    def _emit(self, kind: str, value):
        try:
            self.event_cb(kind, value)
        except Exception:
            pass

    def _set_status(self, status: str):
        self._emit("status", status)

    def _timestamp(self) -> str:
        return time.strftime("%H:%M:%S")

    def _log(self, message: str):
        self._emit("log", f"[{self._timestamp()}] {message}")

    def _parse_payload(self, msg: str) -> str:
        try:
            data = json.loads(msg)
            raw = str(data.get("text", ""))
        except Exception:
            raw = str(msg)
        return extract_code(raw)

    async def _run(self):
        retry = 1
        base = normalize_base(str(self.config.get("base", "")))
        room = str(self.config.get("room", ""))
        token = str(self.config.get("token", ""))
        use_tls = bool(self.config.get("use_tls", True))
        verbose = bool(self.config.get("verbose", False))

        ws_url = build_ws_url(base, room, token, use_tls)
        safe_url = build_ws_url(base, room, "***", use_tls)

        while not self.stop_event.is_set():
            try:
                self._set_status("connecting")
                self._log(f"Connecting: {safe_url}")
                async with websockets.connect(
                    ws_url,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                    max_size=64 * 1024,
                ) as ws:
                    self.ws = ws
                    retry = 1
                    self._set_status("connected")
                    self._log("Connected")

                    async for msg in ws:
                        if self.stop_event.is_set():
                            break
                        code = self._parse_payload(msg)
                        if code:
                            pyperclip.copy(code)
                            self._emit("code", code)
                            if verbose:
                                self._log(f"Clipboard updated: {code!r}")
                            else:
                                self._log("Clipboard updated")

                self.ws = None
                if self.stop_event.is_set():
                    break

                self._set_status("disconnected")
                self._log(f"Connection closed, retry in {retry}s")
                await asyncio.to_thread(self.stop_event.wait, retry)
                retry = min(retry * 2, 30)
            except Exception as exc:
                self.ws = None
                if self.stop_event.is_set():
                    break
                self._set_status("error")
                self._log(f"Disconnected, retry in {retry}s ({type(exc).__name__})")
                await asyncio.to_thread(self.stop_event.wait, retry)
                retry = min(retry * 2, 30)

        self._set_status("stopped")
        self._log("Stopped")

    async def _close_ws(self):
        ws = self.ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    def _thread_main(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._run())
        finally:
            self.loop.close()

    def start(self):
        self.thread = threading.Thread(target=self._thread_main, daemon=True)
        self.thread.start()

    def stop(self, timeout: float = 5.0):
        self.stop_event.set()
        if self.loop and self.loop.is_running():
            future = asyncio.run_coroutine_threadsafe(self._close_ws(), self.loop)
            try:
                future.result(timeout=timeout)
            except Exception:
                pass
        if self.thread:
            self.thread.join(timeout=timeout)


class GuiApp:
    def __init__(self, root, start_minimized: bool):
        self.root = root
        self.root.title("ClipRelay Windows Client")
        self.root.geometry("860x560")
        self.root.minsize(760, 480)

        self.events: queue.Queue[tuple[str, str]] = queue.Queue()
        self.worker: RelayWorker | None = None
        self.last_code_var = ctk.StringVar(value="")
        self.status_var = ctk.StringVar(value="idle")
        self.is_hidden_to_tray = False
        self.is_exiting = False
        self._start_minimized = start_minimized
        self._autostart_toggle_busy = False

        self.config_path = self._resolve_config_path()
        self.config_path_var = ctk.StringVar(value=str(self.config_path))
        initial = self._load_initial_config()

        self.base_var = ctk.StringVar(value=initial["base"])
        self.room_var = ctk.StringVar(value=initial["room"])
        self.token_var = ctk.StringVar(value=initial["token"])
        self.use_tls_var = ctk.BooleanVar(value=initial["use_tls"])
        self.verbose_var = ctk.BooleanVar(value=initial["verbose"])
        self.close_to_tray_var = ctk.BooleanVar(value=initial["close_to_tray"])
        self.autostart_var = ctk.BooleanVar(value=initial["autostart"])
        self.autostart_minimized_var = ctk.BooleanVar(value=initial["autostart_minimized"])
        self.autostart_var.trace_add("write", self._on_autostart_toggle)

        self.tray = TrayManager(
            on_show=self._tray_request_show,
            on_hide=self._tray_request_hide,
            on_exit=self._tray_request_exit,
        )

        self._build_layout()
        self._append_log(f"Config file: {self.config_path}")
        self._append_log("Tip: Save Config to apply startup settings.")
        self._on_autostart_toggle()

        if self._start_minimized:
            self._append_log("Launch mode: start minimized to tray")
            self.root.after(250, self._hide_to_tray)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._drain_events)

    def _resolve_config_path(self) -> Path:
        _, loaded_path = load_config()
        if loaded_path:
            return Path(loaded_path)
        return Path(__file__).resolve().parent.parent / "config" / "config.json"

    def _load_initial_config(self) -> dict:
        cfg, loaded_path = load_config()
        if loaded_path:
            self.config_path = Path(loaded_path)
            self.config_path_var.set(str(self.config_path))

        base = str(cfg.get("base", "example.com"))
        room = str(cfg.get("room", "YOUR_ROOM_KEY"))
        token = str(cfg.get("token", room))

        if isinstance(cfg.get("scheme"), str):
            use_tls = str(cfg.get("scheme", "")).lower() == "wss"
        else:
            use_tls = as_bool(cfg.get("use_tls"), True)
        verbose = as_bool(cfg.get("verbose"), False)
        close_to_tray = as_bool(cfg.get("close_to_tray"), True)
        cfg_autostart = as_bool(cfg.get("autostart"), False)
        cfg_autostart_minimized = as_bool(cfg.get("autostart_minimized"), True)

        if is_windows():
            os_autostart, os_autostart_minimized = get_windows_autostart_state()
            autostart = os_autostart
            autostart_minimized = os_autostart_minimized if os_autostart else cfg_autostart_minimized
        else:
            autostart = cfg_autostart
            autostart_minimized = cfg_autostart_minimized

        return {
            "base": base,
            "room": room,
            "token": token,
            "use_tls": use_tls,
            "verbose": verbose,
            "close_to_tray": close_to_tray,
            "autostart": autostart,
            "autostart_minimized": autostart_minimized,
        }

    def _build_layout(self):
        container = ctk.CTkFrame(self.root, corner_radius=12)
        container.grid(row=0, column=0, sticky="nsew", padx=14, pady=14)
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(0, weight=1)
        container.grid_columnconfigure(1, weight=1)
        container.grid_rowconfigure(10, weight=1)

        label_font = ctk.CTkFont(size=13, weight="bold")

        ctk.CTkLabel(container, text="Server Base", font=label_font).grid(
            row=0, column=0, sticky="w", padx=(0, 10), pady=(0, 8)
        )
        ctk.CTkEntry(container, textvariable=self.base_var, height=34).grid(row=0, column=1, sticky="ew", pady=(0, 8))

        ctk.CTkLabel(container, text="Room", font=label_font).grid(row=1, column=0, sticky="w", padx=(0, 10), pady=(0, 8))
        ctk.CTkEntry(container, textvariable=self.room_var, height=34).grid(row=1, column=1, sticky="ew", pady=(0, 8))

        ctk.CTkLabel(container, text="Token", font=label_font).grid(
            row=2, column=0, sticky="w", padx=(0, 10), pady=(0, 8)
        )
        ctk.CTkEntry(container, textvariable=self.token_var, show="*", height=34).grid(
            row=2, column=1, sticky="ew", pady=(0, 8)
        )

        option_bar = ctk.CTkFrame(container, fg_color="transparent")
        option_bar.grid(row=3, column=1, sticky="w", pady=(0, 8))
        ctk.CTkCheckBox(option_bar, text="Use TLS (wss)", variable=self.use_tls_var, onvalue=True, offvalue=False).pack(
            side="left"
        )
        ctk.CTkCheckBox(option_bar, text="Verbose Logs", variable=self.verbose_var, onvalue=True, offvalue=False).pack(
            side="left", padx=(12, 0)
        )

        behavior_bar = ctk.CTkFrame(container, fg_color="transparent")
        behavior_bar.grid(row=4, column=1, sticky="w", pady=(0, 8))
        ctk.CTkCheckBox(
            behavior_bar,
            text="Close button minimizes to tray",
            variable=self.close_to_tray_var,
            onvalue=True,
            offvalue=False,
        ).pack(side="left")

        startup_bar = ctk.CTkFrame(container, fg_color="transparent")
        startup_bar.grid(row=5, column=1, sticky="w", pady=(0, 8))
        self.autostart_check = ctk.CTkCheckBox(
            startup_bar,
            text="Run at Windows startup",
            variable=self.autostart_var,
            onvalue=True,
            offvalue=False,
        )
        self.autostart_check.pack(side="left")
        self.autostart_minimized_check = ctk.CTkCheckBox(
            startup_bar,
            text="Startup launch minimized to tray",
            variable=self.autostart_minimized_var,
            onvalue=True,
            offvalue=False,
        )
        self.autostart_minimized_check.pack(side="left", padx=(12, 0))

        button_bar = ctk.CTkFrame(container, fg_color="transparent")
        button_bar.grid(row=6, column=1, sticky="w", pady=(0, 8))
        self.start_btn = ctk.CTkButton(button_bar, text="Start", command=self._on_start, width=110)
        self.start_btn.pack(side="left")
        self.stop_btn = ctk.CTkButton(button_bar, text="Stop", command=self._on_stop, width=110)
        self.stop_btn.pack(side="left", padx=(8, 0))
        self.stop_btn.configure(state="disabled")
        ctk.CTkButton(button_bar, text="Save Config", command=self._on_save_config, width=130).pack(
            side="left", padx=(8, 0)
        )
        ctk.CTkButton(button_bar, text="Reload Config", command=self._on_reload_config, width=130).pack(
            side="left", padx=(8, 0)
        )

        ctk.CTkLabel(container, text="Status", font=label_font).grid(row=7, column=0, sticky="w", padx=(0, 10), pady=(0, 8))
        status_box = ctk.CTkFrame(container, fg_color="transparent")
        status_box.grid(row=7, column=1, sticky="w", pady=(0, 8))
        ctk.CTkLabel(status_box, textvariable=self.status_var).pack(side="left")
        self.status_dot = ctk.CTkLabel(
            status_box, text="*", text_color="#777777", font=ctk.CTkFont(size=18, weight="bold")
        )
        self.status_dot.pack(side="left", padx=(8, 0))

        ctk.CTkLabel(container, text="Config Path", font=label_font).grid(
            row=8, column=0, sticky="w", padx=(0, 10), pady=(0, 8)
        )
        ctk.CTkLabel(container, textvariable=self.config_path_var, anchor="w").grid(row=8, column=1, sticky="w", pady=(0, 8))

        ctk.CTkLabel(container, text="Last Clipboard", font=label_font).grid(
            row=9, column=0, sticky="w", padx=(0, 10), pady=(0, 8)
        )
        self.last_code_entry = ctk.CTkEntry(container, textvariable=self.last_code_var, height=34, state="disabled")
        self.last_code_entry.grid(row=9, column=1, sticky="ew", pady=(0, 8))

        ctk.CTkLabel(container, text="Logs", font=label_font).grid(row=10, column=0, sticky="nw", padx=(0, 10), pady=(0, 8))
        self.log_text = ctk.CTkTextbox(container, corner_radius=8)
        self.log_text.grid(row=10, column=1, sticky="nsew")
        self.log_text.configure(state="disabled")

        if not is_windows():
            self.autostart_check.configure(state="disabled")
            self.autostart_minimized_check.configure(state="disabled")

    def _update_status(self, status: str):
        self.status_var.set(status)
        color_map = {
            "idle": "#777777",
            "connecting": "#d97706",
            "connected": "#16a34a",
            "disconnected": "#b45309",
            "error": "#dc2626",
            "stopped": "#777777",
        }
        color = color_map.get(status, "#777777")
        self.status_dot.configure(text_color=color)

        if status in ("stopped", "idle"):
            self.start_btn.configure(state="normal")
            self.stop_btn.configure(state="disabled")

    def _append_log(self, line: str):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _emit_event(self, kind: str, value):
        self.events.put((kind, str(value)))

    def _on_autostart_toggle(self, *_args):
        if self._autostart_toggle_busy:
            return
        enabled = bool(self.autostart_var.get())
        state = "normal" if enabled else "disabled"
        if hasattr(self, "autostart_minimized_check"):
            self.autostart_minimized_check.configure(state=state)

    def _drain_events(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "status":
                    self._update_status(value)
                elif kind == "log":
                    self._append_log(value)
                elif kind == "code":
                    self.last_code_var.set(value)
        except queue.Empty:
            pass
        self.root.after(100, self._drain_events)

    def _collect_config(self) -> dict:
        return {
            "base": normalize_base(self.base_var.get()),
            "room": self.room_var.get().strip(),
            "token": self.token_var.get().strip(),
            "use_tls": bool(self.use_tls_var.get()),
            "verbose": bool(self.verbose_var.get()),
            "close_to_tray": bool(self.close_to_tray_var.get()),
            "autostart": bool(self.autostart_var.get()),
            "autostart_minimized": bool(self.autostart_minimized_var.get()),
        }

    def _ensure_tray(self) -> bool:
        if self.tray.start():
            return True
        messagebox.showerror("Tray unavailable", "System tray is unavailable on this system.")
        return False

    def _hide_to_tray(self):
        if self.is_hidden_to_tray:
            return
        if not self._ensure_tray():
            return
        self.root.withdraw()
        self.is_hidden_to_tray = True
        self._append_log(f"[{time.strftime('%H:%M:%S')}] Window hidden to tray")

    def _show_from_tray(self):
        if not self.is_hidden_to_tray:
            return
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        self.is_hidden_to_tray = False
        self._append_log(f"[{time.strftime('%H:%M:%S')}] Window restored from tray")

    def _tray_request_show(self):
        self.root.after(0, self._show_from_tray)

    def _tray_request_hide(self):
        self.root.after(0, self._hide_to_tray)

    def _tray_request_exit(self):
        self.root.after(0, self._shutdown_and_exit)

    def _shutdown_and_exit(self):
        if self.is_exiting:
            return
        self.is_exiting = True
        worker = self.worker
        self.worker = None
        if worker is not None:
            worker.stop()
        self.tray.stop()
        self.root.destroy()

    def _apply_autostart(self, enabled: bool, start_minimized: bool):
        if not is_windows():
            return
        ok, msg = set_windows_autostart(enabled=enabled, start_minimized=start_minimized)
        if ok:
            self._append_log(f"[{time.strftime('%H:%M:%S')}] {msg}")
        else:
            self._append_log(f"[{time.strftime('%H:%M:%S')}] {msg}")
            messagebox.showerror("Startup setting failed", msg)

    def _on_start(self):
        if self.worker is not None:
            return

        cfg = self._collect_config()
        if not cfg["base"] or not cfg["room"] or not cfg["token"]:
            messagebox.showerror("Invalid config", "Base, room, and token are required.")
            return

        self.worker = RelayWorker(cfg, self._emit_event)
        self.worker.start()
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self._append_log(f"[{time.strftime('%H:%M:%S')}] Worker started")

    def _stop_worker_in_background(self, worker: RelayWorker):
        worker.stop()
        self.events.put(("status", "stopped"))

    def _on_stop(self):
        if self.worker is None:
            return

        worker = self.worker
        self.worker = None
        self.stop_btn.configure(state="disabled")
        self._append_log(f"[{time.strftime('%H:%M:%S')}] Stopping worker...")
        threading.Thread(target=self._stop_worker_in_background, args=(worker,), daemon=True).start()

    def _on_save_config(self):
        cfg = self._collect_config()
        if not cfg["base"] or not cfg["room"] or not cfg["token"]:
            messagebox.showerror("Invalid config", "Base, room, and token are required.")
            return

        data = {
            "base": cfg["base"],
            "room": cfg["room"],
            "token": cfg["token"],
            "use_tls": cfg["use_tls"],
            "scheme": "wss" if cfg["use_tls"] else "ws",
            "verbose": cfg["verbose"],
            "close_to_tray": cfg["close_to_tray"],
            "autostart": cfg["autostart"],
            "autostart_minimized": cfg["autostart_minimized"],
            "tray": False,
        }

        self._apply_autostart(enabled=cfg["autostart"], start_minimized=cfg["autostart_minimized"])

        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.config_path_var.set(str(self.config_path))
        self._append_log(f"[{time.strftime('%H:%M:%S')}] Config saved: {self.config_path}")

    def _on_reload_config(self):
        cfg = self._load_initial_config()
        self.base_var.set(cfg["base"])
        self.room_var.set(cfg["room"])
        self.token_var.set(cfg["token"])
        self.use_tls_var.set(cfg["use_tls"])
        self.verbose_var.set(cfg["verbose"])
        self.close_to_tray_var.set(cfg["close_to_tray"])
        self._autostart_toggle_busy = True
        self.autostart_var.set(cfg["autostart"])
        self.autostart_minimized_var.set(cfg["autostart_minimized"])
        self._autostart_toggle_busy = False
        self._on_autostart_toggle()
        self.config_path_var.set(str(self.config_path))
        self._append_log(f"[{time.strftime('%H:%M:%S')}] Config reloaded")

    def _on_close(self):
        if self.is_exiting:
            return
        if self.close_to_tray_var.get():
            self._hide_to_tray()
            return
        self._shutdown_and_exit()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ClipRelay GUI client")
    parser.add_argument(
        "--start-minimized",
        action="store_true",
        help="Start the app minimized to system tray",
    )
    return parser.parse_args()


def main():
    if ctk is None:
        print("customtkinter is required. Please install dependencies from client/requirements.txt")
        raise SystemExit(1)

    args = parse_args()
    ctk.set_appearance_mode("System")
    ctk.set_default_color_theme("blue")
    root = ctk.CTk()
    app = GuiApp(root, start_minimized=bool(args.start_minimized))
    app._update_status("idle")
    root.mainloop()


if __name__ == "__main__":
    main()
