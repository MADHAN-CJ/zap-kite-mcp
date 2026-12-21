import { describe, expect, it } from "vitest";
import { watchSource } from "../lib/watch-source";

describe("watcher data source label", () => {
  it("names the two sources the server runs watchers on", () => {
    expect(watchSource("kite")).toEqual({ name: "Zerodha", timing: "live" });
    expect(watchSource("nse")).toEqual({ name: "NSE data", timing: "15 min delayed" });
  });

  it("falls back to the raw id for a source added later", () => {
    expect(watchSource("dhan")).toEqual({ name: "dhan", timing: "" });
  });
});
