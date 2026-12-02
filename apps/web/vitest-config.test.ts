import { spawnSync } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const appRoot = dirname(fileURLToPath(import.meta.url));

describe("Vitest native config loading", () => {
  it("loads the Vitest config without native-loader compatibility warnings", () => {
    const env = { ...process.env };
    delete env.VITE_CONFIG_NATIVE_IGNORE_WARNING;

    const result = spawnSync(
      process.execPath,
      [
        join(appRoot, "node_modules", "vitest", "vitest.mjs"),
        "run",
        "--passWithNoTests",
        "config-loader-probe-no-match",
      ],
      {
        cwd: appRoot,
        encoding: "utf8",
        env,
        timeout: 30_000,
      },
    );

    const output = `${result.stdout}\n${result.stderr}`;
    expect(result.status).toBe(0);
    expect(output).not.toContain("configLoader: 'native'");
    expect(output).not.toContain("VITE_CONFIG_NATIVE_IGNORE_WARNING");
  }, 35_000);
});
