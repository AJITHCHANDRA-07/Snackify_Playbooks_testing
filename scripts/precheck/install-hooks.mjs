import { execFileSync } from "node:child_process";
import { chmodSync, existsSync } from "node:fs";
import { resolve } from "node:path";

const root = process.cwd();
execFileSync("git", ["config", "core.hooksPath", ".githooks"], {
  cwd: root,
  stdio: "inherit",
});

for (const hook of [".githooks/pre-commit", ".githooks/pre-push"]) {
  const full = resolve(root, hook);
  if (existsSync(full) && process.platform !== "win32") {
    chmodSync(full, 0o755);
  }
}

console.log("Installed Git hooks via core.hooksPath=.githooks");
