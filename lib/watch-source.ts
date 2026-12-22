export interface WatchSource {
  name: string;
  timing: string;
}

const SOURCES: Record<string, WatchSource> = {
  kite: { name: "Zerodha", timing: "live" },
  nse: { name: "NSE data", timing: "15 min delayed" },
};

/** The data source a watcher's checks run against, as shown on its card. */
export function watchSource(channel: string): WatchSource {
  return SOURCES[channel] ?? { name: channel, timing: "" };
}
