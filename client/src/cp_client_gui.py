import asyncio
import json
import queue
import re
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText
from urllib.parse import quote

import pyperclip
import websockets

from cp_client import extract_code, load_config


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
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("ClipRelay Windows Client")
        self.root.geometry("860x560")
        self.root.minsize(760, 480)

        self.events: queue.Queue[tuple[str, str]] = queue.Queue()
        self.worker: RelayWorker | None = None
        self.last_code_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(value="idle")

        self.config_path = self._resolve_config_path()
        self.config_path_var = tk.StringVar(value=str(self.config_path))
        initial = self._load_initial_config()

        self.base_var = tk.StringVar(value=initial["base"])
        self.room_var = tk.StringVar(value=initial["room"])
        self.token_var = tk.StringVar(value=initial["token"])
        self.use_tls_var = tk.BooleanVar(value=initial["use_tls"])
        self.verbose_var = tk.BooleanVar(value=initial["verbose"])

        self._build_layout()
        self._append_log(f"Config file: {self.config_path}")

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

        return {
            "base": base,
            "room": room,
            "token": token,
            "use_tls": use_tls,
            "verbose": verbose,
        }

    def _build_layout(self):
        frame = ttk.Frame(self.root, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(9, weight=1)

        ttk.Label(frame, text="Server Base").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=(0, 8))
        ttk.Entry(frame, textvariable=self.base_var).grid(row=0, column=1, sticky="ew", pady=(0, 8))

        ttk.Label(frame, text="Room").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=(0, 8))
        ttk.Entry(frame, textvariable=self.room_var).grid(row=1, column=1, sticky="ew", pady=(0, 8))

        ttk.Label(frame, text="Token").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=(0, 8))
        ttk.Entry(frame, textvariable=self.token_var, show="*").grid(row=2, column=1, sticky="ew", pady=(0, 8))

        option_bar = ttk.Frame(frame)
        option_bar.grid(row=3, column=1, sticky="w", pady=(0, 8))
        ttk.Checkbutton(option_bar, text="Use TLS (wss)", variable=self.use_tls_var).pack(side=tk.LEFT)
        ttk.Checkbutton(option_bar, text="Verbose Logs", variable=self.verbose_var).pack(
            side=tk.LEFT, padx=(12, 0)
        )

        button_bar = ttk.Frame(frame)
        button_bar.grid(row=4, column=1, sticky="w", pady=(0, 8))
        self.start_btn = ttk.Button(button_bar, text="Start", command=self._on_start)
        self.start_btn.pack(side=tk.LEFT)
        self.stop_btn = ttk.Button(button_bar, text="Stop", command=self._on_stop)
        self.stop_btn.pack(side=tk.LEFT, padx=(8, 0))
        self.stop_btn.configure(state=tk.DISABLED)
        ttk.Button(button_bar, text="Save Config", command=self._on_save_config).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(button_bar, text="Reload Config", command=self._on_reload_config).pack(side=tk.LEFT, padx=(8, 0))

        ttk.Label(frame, text="Status").grid(row=5, column=0, sticky="w", padx=(0, 10), pady=(0, 8))
        status_box = ttk.Frame(frame)
        status_box.grid(row=5, column=1, sticky="w", pady=(0, 8))
        ttk.Label(status_box, textvariable=self.status_var).pack(side=tk.LEFT)
        tk.Label(status_box, text="*", fg="#777777").pack(side=tk.LEFT, padx=(8, 0))
        self.status_dot = status_box.winfo_children()[-1]

        ttk.Label(frame, text="Config Path").grid(row=6, column=0, sticky="w", padx=(0, 10), pady=(0, 8))
        ttk.Label(frame, textvariable=self.config_path_var).grid(row=6, column=1, sticky="w", pady=(0, 8))

        ttk.Label(frame, text="Last Clipboard").grid(row=7, column=0, sticky="w", padx=(0, 10), pady=(0, 8))
        ttk.Entry(frame, textvariable=self.last_code_var, state="readonly").grid(
            row=7, column=1, sticky="ew", pady=(0, 8)
        )

        ttk.Label(frame, text="Logs").grid(row=8, column=0, sticky="nw", padx=(0, 10), pady=(0, 8))
        self.log_text = ScrolledText(frame, height=14, wrap=tk.WORD)
        self.log_text.grid(row=9, column=0, columnspan=2, sticky="nsew")
        self.log_text.configure(state=tk.DISABLED)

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
        self.status_dot.configure(fg=color)

        if status in ("stopped", "idle"):
            self.start_btn.configure(state=tk.NORMAL)
            self.stop_btn.configure(state=tk.DISABLED)

    def _append_log(self, line: str):
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, line + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _emit_event(self, kind: str, value):
        self.events.put((kind, str(value)))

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
        }

    def _on_start(self):
        if self.worker is not None:
            return

        cfg = self._collect_config()
        if not cfg["base"] or not cfg["room"] or not cfg["token"]:
            messagebox.showerror("Invalid config", "Base, room, and token are required.")
            return

        self.worker = RelayWorker(cfg, self._emit_event)
        self.worker.start()
        self.start_btn.configure(state=tk.DISABLED)
        self.stop_btn.configure(state=tk.NORMAL)
        self._append_log(f"[{time.strftime('%H:%M:%S')}] Worker started")

    def _stop_worker_in_background(self, worker: RelayWorker):
        worker.stop()
        self.events.put(("status", "stopped"))

    def _on_stop(self):
        if self.worker is None:
            return

        worker = self.worker
        self.worker = None
        self.stop_btn.configure(state=tk.DISABLED)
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
            "tray": False,
        }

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
        self.config_path_var.set(str(self.config_path))
        self._append_log(f"[{time.strftime('%H:%M:%S')}] Config reloaded")

    def _on_close(self):
        worker = self.worker
        self.worker = None
        if worker is not None:
            worker.stop()
        self.root.destroy()


def main():
    root = tk.Tk()
    app = GuiApp(root)
    app._update_status("idle")
    root.mainloop()


if __name__ == "__main__":
    main()
