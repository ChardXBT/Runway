import { readFileSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it } from "vitest";

type Lockfile = {
  packages: Record<string, { version?: string; dev?: boolean } | undefined>;
};

const lockfile = JSON.parse(readFileSync(join(process.cwd(), "package-lock.json"), "utf8")) as Lockfile;

function compareVersions(left: string, right: string) {
  const leftParts = left.split(".").map((part) => Number.parseInt(part, 10));
  const rightParts = right.split(".").map((part) => Number.parseInt(part, 10));
  for (let index = 0; index < 3; index += 1) {
    const difference = leftParts[index] - rightParts[index];
    if (difference !== 0) return difference;
  }
  return 0;
}

function lockedVersions(packageName: string) {
  return Object.entries(lockfile.packages)
    .filter(
      ([path]) =>
        path === `node_modules/${packageName}` || path.endsWith(`/node_modules/${packageName}`),
    )
    .map(([path, entry]) => ({ path, version: entry?.version ?? "0.0.0" }));
}

function versionsInRange(
  packageName: string,
  minimum: string,
  maximum: string,
  maximumInclusive: boolean,
) {
  return lockedVersions(packageName).filter(({ version }) => {
    const maximumComparison = compareVersions(version, maximum);
    return (
      compareVersions(version, minimum) >= 0 &&
      (maximumInclusive ? maximumComparison <= 0 : maximumComparison < 0)
    );
  });
}

describe("dependency audit lockfile", () => {
  it("resolves every cross-spawn copy outside the GHSA-ghv9-86vm-4v8m vulnerable range", () => {
    expect(versionsInRange("cross-spawn", "7.0.0", "7.1.0", false)).toEqual([]);
  });

  it("resolves every minimatch copy outside the GHSA-cf2h-pxjq-68xw vulnerable range", () => {
    expect(versionsInRange("minimatch", "7.4.0", "11.0.7", true)).toEqual([]);
  });

  it("resolves every ws copy outside the GHSA-37g9-w4hg-h9qr vulnerable range", () => {
    expect(versionsInRange("ws", "8.0.0", "8.23.0", false)).toEqual([]);
  });

  it("keeps the previously vulnerable dependency chains development-only", () => {
    for (const packageName of ["cross-spawn", "minimatch", "ws"]) {
      for (const { path } of lockedVersions(packageName)) {
        expect(lockfile.packages[path]?.dev).toBe(true);
      }
    }
  });
});
