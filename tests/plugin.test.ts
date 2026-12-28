import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const read = (path: string) => readFileSync(new URL(`../${path}`, import.meta.url), "utf8");

describe("plugin folder", () => {
  it("ships the same skill the MCP server documents", () => {
    expect(read("plugin/skills/slash-markets-kite-data/SKILL.md")).toBe(read("mcp/SKILL.md"));
  });

  it("points the bundled connector at the production MCP host", () => {
    const mcp = JSON.parse(read("plugin/.mcp.json"));
    expect(mcp.mcpServers["slash-markets"]).toEqual({
      type: "http",
      url: "https://mcp.slash.markets/",
    });
  });

  it("has a manifest the directory can list", () => {
    const manifest = JSON.parse(read("plugin/.claude-plugin/plugin.json"));
    expect(manifest.name).toBe("slash-markets");
    for (const key of ["version", "description", "author", "license", "icon", "privacyPolicyUrl"]) {
      expect(manifest[key], key).toBeTruthy();
    }
    expect(manifest.author.name).toBeTruthy();
  });
});

describe("analysis plugin folder", () => {
  const folder = "plugin-analysis";
  const skill = read(`${folder}/skills/indian-market-analysis/SKILL.md`);

  it("points at the Claude address only", () => {
    const { mcpServers } = JSON.parse(read(`${folder}/.mcp.json`));
    expect(mcpServers).toEqual({
      "slash-markets-analysis": { type: "http", url: "https://mcp-claude.slash.markets/" },
    });
  });

  it("names every tool of that address and none of the main one", () => {
    const wording = read("mcp/src/zap_kite_mcp/wording.py");
    expect(wording).toContain('tool="analyze_markets"');
    for (const tool of [
      "list_data_channels",
      "get_data_source_guide",
      "analyze_markets",
      "auth_status",
      "list_watchers",
      "create_watcher",
      "pause_watcher",
      "resume_watcher",
      "cancel_watcher",
    ]) {
      expect(skill, tool).toContain(`\`${tool}\``);
    }
    expect(skill + read(`${folder}/README.md`)).not.toContain("run_python");
  });

  it("has its own name and the listing details", () => {
    const manifest = JSON.parse(read(`${folder}/.claude-plugin/plugin.json`));
    expect(manifest.name).toBe("slash-markets-analysis");
    expect(manifest.author.email).toBe("support@slash.markets");
    for (const key of ["documentationUrl", "supportUrl", "privacyPolicyUrl", "termsOfServiceUrl"]) {
      expect(manifest[key], key).toMatch(/^https:\/\//);
    }
  });
});
