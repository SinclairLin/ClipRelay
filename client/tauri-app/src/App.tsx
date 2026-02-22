import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { AppConfig, AutostartState, LoadConfigResponse, defaultConfig } from "./types";

type RelayStatus = "idle" | "connecting" | "connected" | "disconnected" | "error" | "stopped";

const MAX_LOGS = 500;

function nowText(): string {
  return new Date().toLocaleTimeString("zh-CN", { hour12: false });
}

function normalizeBase(raw: string): string {
  return raw.trim().replace(/^(https?|wss?):\/\//i, "").replace(/^\/+|\/+$/g, "");
}

function buildWsUrl(config: AppConfig): string {
  const scheme = config.use_tls ? "wss" : "ws";
  const room = encodeURIComponent(config.room.trim());
  const token = encodeURIComponent(config.token.trim());
  return `${scheme}://${normalizeBase(config.base)}/ws?room=${room}&token=${token}`;
}

function maskWsUrl(config: AppConfig): string {
  const scheme = config.use_tls ? "wss" : "ws";
  const room = encodeURIComponent(config.room.trim());
  return `${scheme}://${normalizeBase(config.base)}/ws?room=${room}&token=***`;
}

function extractCode(text: string): string {
  const body = (text || "").trim();
  if (!body) return "";

  const keyword =
    "(?:验证码|校验码|动态码|短信码|登录码|提取码|otp|passcode|verification\\s*code|security\\s*code|one[-\\s]*time\\s*(?:password|passcode)?|code)";

  const rule1 = new RegExp(`${keyword}\\D{0,20}(?<!\\d)(\\d{4,8})(?!\\d)`, "i");
  const rule2 = new RegExp(`(?<!\\d)(\\d{4,8})(?!\\d)\\D{0,20}${keyword}`, "i");
  const rule3 = /(?<!\d)(\d{4,8})(?!\d)/;

  const m1 = body.match(rule1);
  if (m1?.[1]) return m1[1];
  const m2 = body.match(rule2);
  if (m2?.[1]) return m2[1];
  const m3 = body.match(rule3);
  if (m3?.[1]) return m3[1];
  return body;
}

function readMessageText(payload: string): string {
  try {
    const data = JSON.parse(payload) as Record<string, unknown>;
    return String(data.text ?? payload);
  } catch {
    return payload;
  }
}

export default function App() {
  const [config, setConfig] = useState<AppConfig>(defaultConfig);
  const [status, setStatus] = useState<RelayStatus>("idle");
  const [running, setRunning] = useState(false);
  const [logs, setLogs] = useState<string[]>([]);
  const [configPath, setConfigPath] = useState("");
  const [configPathInput, setConfigPathInput] = useState("");
  const [lastClipboard, setLastClipboard] = useState("");
  const [autostartState, setAutostartState] = useState<AutostartState | null>(null);

  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimerRef = useRef<number | null>(null);
  const retryDelayRef = useRef(1000);
  const runningRef = useRef(false);
  const manualStopRef = useRef(false);
  const configRef = useRef(config);

  useEffect(() => {
    configRef.current = config;
  }, [config]);

  const appendLog = useCallback((message: string) => {
    const line = `[${nowText()}] ${message}`;
    setLogs((prev) => {
      const next = [...prev, line];
      return next.length > MAX_LOGS ? next.slice(next.length - MAX_LOGS) : next;
    });
  }, []);

  const stopRelay = useCallback((reason = "连接已停止") => {
    runningRef.current = false;
    manualStopRef.current = true;
    setRunning(false);

    if (reconnectTimerRef.current !== null) {
      window.clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }

    const ws = wsRef.current;
    wsRef.current = null;
    if (ws) {
      ws.onopen = null;
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      ws.close();
    }

    setStatus("stopped");
    appendLog(reason);
  }, [appendLog]);

  const connectRelay = useCallback(() => {
    const cfg = configRef.current;
    if (!cfg.base.trim() || !cfg.room.trim() || !cfg.token.trim()) {
      appendLog("配置不完整，无法连接");
      setStatus("error");
      setRunning(false);
      runningRef.current = false;
      return;
    }

    const wsUrl = buildWsUrl(cfg);
    appendLog(`连接中: ${maskWsUrl(cfg)}`);
    setStatus("connecting");

    try {
      const ws = new WebSocket(wsUrl);
      wsRef.current = ws;

      ws.onopen = () => {
        retryDelayRef.current = 1000;
        setStatus("connected");
        appendLog("连接成功");
      };

      ws.onmessage = async (event) => {
        const raw = readMessageText(String(event.data ?? ""));
        const code = extractCode(raw);
        if (!code) return;

        try {
          await invoke("set_clipboard_text", { text: code });
          setLastClipboard(code);
          appendLog(cfg.verbose ? `剪贴板更新: ${code}` : "剪贴板已更新");
        } catch (error) {
          appendLog(`剪贴板写入失败: ${String(error)}`);
        }
      };

      ws.onclose = () => {
        wsRef.current = null;
        if (!runningRef.current || manualStopRef.current) {
          return;
        }
        setStatus("disconnected");
        const retry = retryDelayRef.current;
        appendLog(`连接断开，${Math.floor(retry / 1000)}s 后重试`);
        reconnectTimerRef.current = window.setTimeout(() => {
          connectRelay();
        }, retry);
        retryDelayRef.current = Math.min(retry * 2, 30000);
      };

      ws.onerror = () => {
        setStatus("error");
      };
    } catch (error) {
      setStatus("error");
      appendLog(`连接失败: ${String(error)}`);
      if (runningRef.current) {
        const retry = retryDelayRef.current;
        reconnectTimerRef.current = window.setTimeout(() => {
          connectRelay();
        }, retry);
        retryDelayRef.current = Math.min(retry * 2, 30000);
      }
    }
  }, [appendLog]);

  const loadConfig = useCallback(async (pathOverride?: string) => {
    const trimmedPath = (pathOverride ?? "").trim();
    const payloadArg =
      trimmedPath.length > 0
        ? { configPath: trimmedPath }
        : {};

    try {
      const payload = await invoke<LoadConfigResponse>("load_config", payloadArg);
      setConfig(payload.config);
      setConfigPath(payload.path);
      setConfigPathInput(payload.path);
      setAutostartState(payload.autostart_state);
      appendLog(`配置已加载: ${payload.path}`);
    } catch (error) {
      appendLog(`加载配置失败: ${String(error)}`);
    }
  }, [appendLog]);

  useEffect(() => {
    void loadConfig();
    return () => {
      stopRelay("应用退出，已停止连接");
    };
  }, [loadConfig, stopRelay]);

  const startRelay = useCallback(() => {
    if (runningRef.current) return;
    manualStopRef.current = false;
    runningRef.current = true;
    setRunning(true);
    setStatus("connecting");
    connectRelay();
  }, [connectRelay]);

  const handleSaveConfig = useCallback(async () => {
    const trimmed = {
      ...config,
      base: normalizeBase(config.base),
      room: config.room.trim(),
      token: config.token.trim(),
    };

    if (!trimmed.base || !trimmed.room || !trimmed.token) {
      appendLog("配置保存失败: base/room/token 不能为空");
      return;
    }

    try {
      const selectedPath = configPathInput.trim();
      const savedPath = await invoke<string>("save_config", {
        config: trimmed,
        configPath: selectedPath.length > 0 ? selectedPath : null,
      });
      setConfig(trimmed);
      setConfigPath(savedPath);
      setConfigPathInput(savedPath);
      const auto = await invoke<AutostartState>("set_autostart", {
        enabled: trimmed.autostart,
        startMinimized: trimmed.autostart_minimized,
      });
      setAutostartState(auto);
      appendLog(`配置已保存: ${savedPath}`);
    } catch (error) {
      appendLog(`保存配置失败: ${String(error)}`);
    }
  }, [appendLog, config, configPathInput]);

  const handleHideToTray = useCallback(async () => {
    try {
      await getCurrentWindow().hide();
      appendLog("窗口已最小化到托盘");
    } catch (error) {
      appendLog(`隐藏窗口失败: ${String(error)}`);
    }
  }, [appendLog]);

  const setField = useCallback(
    <K extends keyof AppConfig>(key: K, value: AppConfig[K]) => {
      setConfig((prev) => ({ ...prev, [key]: value }));
    },
    []
  );

  const statusClass = useMemo(() => `status-pill ${status}`, [status]);

  return (
    <main className="page-shell">
      <div className="glow-layer" />
      <section className="app-card">
        <header className="head-row">
          <div>
            <h1>ClipRelay Desktop</h1>
            <p>Tauri + React 客户端</p>
          </div>
          <div className={statusClass}>{status}</div>
        </header>

        <div className="grid-2">
          <label>
            <span>Server Base</span>
            <input
              value={config.base}
              onChange={(e) => setField("base", e.target.value)}
              placeholder="example.com"
            />
          </label>

          <label>
            <span>Room</span>
            <input value={config.room} onChange={(e) => setField("room", e.target.value)} />
          </label>

          <label className="col-span-2">
            <span>Token</span>
            <input
              value={config.token}
              onChange={(e) => setField("token", e.target.value)}
              type="password"
            />
          </label>

          <label className="col-span-2">
            <span>Config JSON Path</span>
            <div className="path-row">
              <input
                value={configPathInput}
                onChange={(e) => setConfigPathInput(e.target.value)}
                placeholder="例如: C:\\ClipRelay\\config.json"
              />
              <button type="button" onClick={() => void loadConfig(configPathInput)}>
                Load Path
              </button>
            </div>
          </label>
        </div>

        <div className="toggle-row">
          <label><input type="checkbox" checked={config.use_tls} onChange={(e) => setField("use_tls", e.target.checked)} />Use TLS (wss)</label>
          <label><input type="checkbox" checked={config.verbose} onChange={(e) => setField("verbose", e.target.checked)} />Verbose Logs</label>
          <label><input type="checkbox" checked={config.close_to_tray} onChange={(e) => setField("close_to_tray", e.target.checked)} />关闭窗口最小化到托盘</label>
          <label><input type="checkbox" checked={config.autostart} onChange={(e) => setField("autostart", e.target.checked)} />开机自启动</label>
          <label><input type="checkbox" checked={config.autostart_minimized} onChange={(e) => setField("autostart_minimized", e.target.checked)} disabled={!config.autostart} />自启动后最小化到托盘</label>
        </div>

        <div className="action-row">
          <button onClick={startRelay} disabled={running}>Start</button>
          <button onClick={() => stopRelay("手动停止连接")} disabled={!running}>Stop</button>
          <button onClick={handleSaveConfig}>Save Config</button>
          <button onClick={() => void loadConfig(configPathInput)}>Reload Config</button>
          <button onClick={() => void handleHideToTray()}>Hide To Tray</button>
        </div>

        <div className="meta-grid">
          <div>
            <strong>Config Path:</strong>
            <span>{configPath || "(not loaded)"}</span>
          </div>
          <div>
            <strong>Last Clipboard:</strong>
            <span>{lastClipboard || "-"}</span>
          </div>
          <div>
            <strong>Autostart State:</strong>
            <span>
              {autostartState
                ? autostartState.enabled
                  ? autostartState.minimized
                    ? "enabled + minimized"
                    : "enabled"
                  : "disabled"
                : "unknown"}
            </span>
          </div>
        </div>

        <section className="log-box">
          <div className="log-title">Logs</div>
          <pre>
            {logs.length > 0 ? logs.join("\n") : "等待操作..."}
          </pre>
        </section>
      </section>
    </main>
  );
}
