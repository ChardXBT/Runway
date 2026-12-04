import { spawnSync, type SpawnSyncReturns } from "node:child_process";
import { randomUUID } from "node:crypto";
import { rmSync, writeFileSync } from "node:fs";
import { basename, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const appRoot = dirname(fileURLToPath(import.meta.url));

describe("Vitest native config loading", () => {
  it("loads the Vitest config without native-loader compatibility warnings", () => {
    const env = { ...process.env };
    delete env.VITE_CONFIG_NATIVE_IGNORE_WARNING;

    const probePath = join(appRoot, `vitest-config-${randomUUID()}.probe.test.ts`);
    writeFileSync(
      probePath,
      `import { expect, it } from "vitest";
import { formatCompactNumber } from "@/lib/format";

it("loads the repository Vitest config", () => {
  expect(formatCompactNumber(1500)).toBe("1.5K");
  expect(document.createElement("div").tagName).toBe("DIV");
});
`,
    );

    let result: SpawnSyncReturns<string>;
    try {
      result = spawnSync(
        process.execPath,
        [
          join(appRoot, "node_modules", "vitest", "vitest.mjs"),
          "run",
          basename(probePath),
        ],
        {
          cwd: appRoot,
          encoding: "utf8",
          env,
          timeout: 30_000,
        },
      );
    } finally {
      rmSync(probePath, { force: true });
    }

    const output = `${result.stdout}\n${result.stderr}`;
    expect(result.status).toBe(0);
    expect(output).not.toContain("configLoader: 'native'");
    expect(output).not.toContain("VITE_CONFIG_NATIVE_IGNORE_WARNING");
  }, 35_000);
});
