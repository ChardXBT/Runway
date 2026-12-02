import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

type Lockfile = {
  packages: Record<string, { version?: string; dev?: boolean } | undefined>;
};

const lockfile = JSON.parse(readFileSync(join(process.cwd(), "package-lock.json"), "utf8")) as Lockfile;

function versionAtLeast(version: string | undefined, floor: string) {
  if (!version) return false;
  const actual = version.split(".").map((part) => Number.parseInt(part, 10));
  const required = floor.split(".").map((part) => Number.parseInt(part, 10));
  if (actual.length !== required.length || actual.some(Number.isNaN)) return false;
  for (let index = 0; index < actual.length; index += 1) {
    if (actual[index] !== required[index]) return actual[index] > required[index];
  }
  return true;
}

function expectLockedVersionAtLeast(path: string, floor: string) {
  expect(versionAtLeast(lockfile.packages[path]?.version, floor)).toBe(true);
}

describe("dependency audit lockfile", () => {
  it("resolves cross-spawn outside the GHSA-ghv9-86vm-4v8m vulnerable range", () => {
    expectLockedVersionAtLeast("node_modules/cross-spawn", "7.1.0");
  });

  it("resolves typescript-estree minimatch outside the GHSA-cf2h-pxjq-68xw vulnerable range", () => {
    expectLockedVersionAtLeast(
      "node_modules/@typescript-eslint/typescript-estree/node_modules/minimatch",
      "11.0.8",
    );
  });

  it("resolves jsdom ws outside the GHSA-37g9-w4hg-h9qr vulnerable range", () => {
    expectLockedVersionAtLeast("node_modules/ws", "8.23.0");
  });

  it("keeps the previously vulnerable dependency chains development-only", () => {
    for (const path of [
      "node_modules/cross-spawn",
      "node_modules/@typescript-eslint/typescript-estree/node_modules/minimatch",
      "node_modules/ws",
    ]) {
      expect(lockfile.packages[path]?.dev).toBe(true);
    }
  });
});
