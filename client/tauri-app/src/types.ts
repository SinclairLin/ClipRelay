export interface AppConfig {
  base: string;
  room: string;
  token: string;
  use_tls: boolean;
  verbose: boolean;
  close_to_tray: boolean;
  autostart: boolean;
  autostart_minimized: boolean;
}

export interface AutostartState {
  enabled: boolean;
  minimized: boolean;
}

export interface LoadConfigResponse {
  config: AppConfig;
  path: string;
  autostart_state: AutostartState | null;
}

export const defaultConfig: AppConfig = {
  base: "example.com",
  room: "YOUR_ROOM_KEY",
  token: "YOUR_ROOM_KEY",
  use_tls: true,
  verbose: false,
  close_to_tray: true,
  autostart: false,
  autostart_minimized: true,
};
