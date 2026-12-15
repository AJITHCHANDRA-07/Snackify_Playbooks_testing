import { execFileSync, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { builtinModules } from "node:module";
import { dirname, extname, join, posix, resolve } from "node:path";

const ROOT = process.cwd();
const CONFIG_PATH = resolve(ROOT, "scripts/precheck/precheck.config.json");
const REPORT_DIR = resolve(ROOT, ".precheck");
const REPORT_PATH = resolve(REPORT_DIR, "report.md");

function parseCliArgs(argv) {
  const opts = {
    mode: "branch",
    only: null,
    skip: new Set(),
    bail: false,
    strict: false,
    base: null,
    allowMain: false,
  };
  for (const arg of argv) {
    if (arg.startsWith("--mode=")) opts.mode = arg.slice(7);
    else if (arg.startsWith("--only=")) opts.only = new Set(arg.slice(7).split(",").filter(Boolean));
    else if (arg.startsWith("--skip=")) opts.skip = new Set(arg.slice(7).split(",").filter(Boolean));
    else if (arg === "--bail") opts.bail = true;
    else if (arg === "--strict") opts.strict = true;
    else if (arg.startsWith("--base=")) opts.base = arg.slice(7);
    else if (arg === "--allow-main") opts.allowMain = true;
  }
  return opts;
}

function git(args, allowFail = false) {
  try {
    return execFileSync("git", args, { cwd: ROOT, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }).trim();
  } catch (err) {
    if (allowFail) return null;
    throw err;
  }
}

function runShell(cmd, extraEnv = {}) {
  return spawnSync(cmd, {
    cwd: ROOT,
    shell: true,
    encoding: "utf8",
    env: { ...process.env, ...extraEnv },
  });
}

function runCommand(bin, args, extraEnv = {}) {
  return spawnSync(bin, args, {
    cwd: ROOT,
    encoding: "utf8",
    env: { ...process.env, ...extraEnv },
  });
}

function getMergeBase(baseRef) {
  const mb = git(["merge-base", "HEAD", baseRef], true);
  if (mb) return mb;
  return git(["rev-parse", "HEAD"], true);
}

function getFilesAndAddedLines(mode, baseRef) {
  let files = [];
  const addedByFile = new Map();

  if (mode === "full") {
    const tracked = git(["ls-files"], true) || "";
    files = tracked.split(/\r?\n/).filter(Boolean);
    for (const f of files) {
      const full = resolve(ROOT, f);
      if (existsSync(full) && statSync(full).isFile()) {
        addedByFile.set(f, readFileSync(full, "utf8").split(/\r?\n/));
      }
    }
    return { files, addedByFile };
  }

  let diffArgs;
  if (mode === "staged") {
    files = (git(["diff", "--cached", "--name-only", "--diff-filter=ACMR"], true) || "").split(/\r?\n/).filter(Boolean);
    diffArgs = ["diff", "--cached", "-U0"];
  } else {
    const base = getMergeBase(baseRef);
    if (!base) {
      files = (git(["ls-files"], true) || "").split(/\r?\n/).filter(Boolean);
      diffArgs = null;
    } else {
      files = (git(["diff", "--name-only", "--diff-filter=ACMR", `${base}...HEAD`], true) || "").split(/\r?\n/).filter(Boolean);
      if (files.length === 0) {
        files = (git(["diff", "--name-only", "--diff-filter=ACMR", base], true) || "").split(/\r?\n/).filter(Boolean);
      }
      diffArgs = ["diff", "-U0", base];
    }
  }

  if (diffArgs) {
    const rawDiff = git(diffArgs, true) || "";
    let currentFile = null;
    for (const line of rawDiff.split(/\r?\n/)) {
      if (line.startsWith("+++ b/")) {
        currentFile = line.slice(6);
        if (!addedByFile.has(currentFile)) addedByFile.set(currentFile, []);
      } else if (currentFile && line.startsWith("+") && !line.startsWith("+++")) {
        addedByFile.get(currentFile).push(line.slice(1));
      }
    }
  }

  return { files, addedByFile };
}

function exactCaseExists(repoRelPath) {
  const parts = repoRelPath.split("/").filter(Boolean);
  let curr = ROOT;
  for (const part of parts) {
    if (!existsSync(curr)) return false;
    const entries = readdirSync(curr);
    if (!entries.includes(part)) return false;
    curr = join(curr, part);
  }
  return true;
}

function checkGitState(ctx) {
  const issues = [];
  if (ctx.opts.mode === "branch" && !ctx.opts.allowMain) {
    const branch = git(["rev-parse", "--abbrev-ref", "HEAD"], true);
    if (branch === "main" || branch === "master") {
      issues.push(`Direct push from '${branch}' is blocked (pass --allow-main to override).`);
    }
  }
  if (ctx.opts.mode !== "staged") {
    const status = (git(["status", "--porcelain"], true) || "")
      .split(/\r?\n/)
      .filter((l) => l.trim() && !l.slice(3).startsWith(".precheck/"));
    if (ctx.opts.mode === "branch" && status.length > 0) {
      issues.push(`Dirty working tree detected (${status.length} uncommitted item(s)).`);
    }
  }
  const subjects = (git(["log", "-n", "10", "--format=%s"], true) || "").split(/\r?\n/).filter(Boolean);
  for (const subj of subjects) {
    if (/^(fixup!|squash!|wip:)/i.test(subj)) {
      issues.push(`Blocked commit subject: "${subj}"`);
    }
  }
  return { status: issues.length ? "fail" : "pass", details: issues };
}

function checkPathsAndSize(ctx) {
  const issues = [];
  const maxBytes = (ctx.config.maxFileSizeMB || 5) * 1024 * 1024;
  for (const file of ctx.files) {
    const base = posix.basename(file);
    if (base.startsWith(".env") && !/\.(example|sample)$/i.test(base)) {
      issues.push(`Forbidden env file: ${file}`);
    }
    if (/\.(pem|key|pfx)$/i.test(base)) {
      issues.push(`Forbidden private key file: ${file}`);
    }
    const full = resolve(ROOT, file);
    if (existsSync(full) && statSync(full).size > maxBytes) {
      issues.push(`File exceeds ${ctx.config.maxFileSizeMB}MB: ${file}`);
    }
  }
  return { status: issues.length ? "fail" : "pass", details: issues };
}

function checkSecrets(ctx) {
  const issues = [];
  const patterns = [
    { name: "AWS Access Key", re: /\bAKIA[0-9A-Z]{16}\b/ },
    { name: "Private Key Header", re: /-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----/ },
    { name: "JWT", re: /\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/ },
    { name: "Twilio Account SID", re: /\bAC[0-9a-f]{32}\b/ }, // precheck:allow
    { name: "GitHub Token", re: /\bgh[pousr]_[A-Za-z0-9]{20,}\b/ },
    { name: "Google/Gemini API Key", re: /\b(?:AQ\.[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{20,})\b/ },
  ];
  for (const [file, lines] of ctx.addedByFile.entries()) {
    if (file === "scripts/precheck/precheck.mjs" || file.startsWith("observations/")) continue;
    for (const line of lines) {
      if (line.includes("precheck:allow")) continue;
      for (const p of patterns) {
        if (p.re.test(line)) issues.push(`${p.name} detected in ${file}`);
      }
    }
  }
  return { status: issues.length ? "fail" : "pass", details: issues };
}

function checkCodePatterns(ctx) {
  const errors = [];
  const warnings = [];
  const errorPatterns = [
    { name: "Merge conflict marker", re: /^(<{7}|={7}|>{7})(\s|$)/ },
    { name: "debugger statement", re: /\bdebugger\s*;?/ },
    { name: "Focused test (.only)", re: /\b(?:it|describe|test)\.only\s*\(/ },
    { name: "Hardcoded local user path", re: /(?:\/Users\/|\/home\/|C:\\Users\\)[A-Za-z0-9_.-]+/ },
    { name: "Frontend backend-secret access", re: /(?:NEXT_PUBLIC_|VITE_).*(?:SECRET|TOKEN|PASSWORD|PRIVATE)/i },
  ];
  const warnPatterns = [
    { name: "Empty catch/except block", re: /catch\s*\([^)]*\)\s*\{\s*\}/ },
    { name: "Unbounded while(true) loop", re: /\bwhile\s*\(\s*true\s*\)|^\s*while\s+True\s*:/ },
  ];
  for (const [file, lines] of ctx.addedByFile.entries()) {
    if (file === "scripts/precheck/precheck.mjs" || file.startsWith(".agents/")) continue;
    for (const line of lines) {
      if (line.includes("precheck:allow")) continue;
      for (const p of errorPatterns) {
        if (p.re.test(line)) errors.push(`${p.name} in ${file}`);
      }
      for (const p of warnPatterns) {
        if (p.re.test(line)) warnings.push(`${p.name} in ${file}`);
      }
    }
  }
  const status = errors.length || (ctx.opts.strict && warnings.length) ? "fail" : warnings.length ? "warn" : "pass";
  return { status, details: [...errors, ...warnings.map((w) => `[WARN] ${w}`)] };
}

function checkSyntax(ctx) {
  const issues = [];
  const pyFiles = ctx.files.filter((f) => f.endsWith(".py") && existsSync(resolve(ROOT, f)));
  if (pyFiles.length) {
    const res = runCommand("python", ["-m", "py_compile", ...pyFiles]);
    if (res.status !== 0) issues.push(`Python syntax error: ${res.stderr || res.stdout}`);
  }
  for (const file of ctx.files) {
    const full = resolve(ROOT, file);
    if (!existsSync(full)) continue;
    const ext = extname(file).toLowerCase();
    if (ext === ".mjs" || ext === ".js") {
      const res = runCommand("node", ["--check", full]);
      if (res.status !== 0) issues.push(`JS syntax error in ${file}: ${res.stderr}`);
    } else if (ext === ".json") {
      try {
        JSON.parse(readFileSync(full, "utf8"));
      } catch (e) {
        issues.push(`Invalid JSON in ${file}: ${e.message}`);
      }
    } else if (ext === ".yml" || ext === ".yaml") {
      const res = runCommand("python", ["-c", "import sys, yaml; yaml.safe_load(open(sys.argv[1], encoding='utf-8'))", full]);
      if (res.status !== 0) issues.push(`Invalid YAML in ${file}: ${res.stderr}`);
    }
  }
  return { status: issues.length ? "fail" : "pass", details: issues };
}

function checkImports(ctx) {
  const issues = [];
  const reqPath = resolve(ROOT, "requirements.txt");
  const declaredPy = new Set();
  if (existsSync(reqPath)) {
    for (const l of readFileSync(reqPath, "utf8").split(/\r?\n/)) {
      const pkg = l.trim().split(/[=<>!~]/)[0].trim().toLowerCase();
      if (pkg && !pkg.startsWith("#")) declaredPy.add(pkg.replace(/-/g, "_"));
    }
  }
  const pyStdlib = new Set([
    "argparse", "ast", "base64", "ctypes", "dataclasses", "datetime", "email", "hashlib",
    "hmac", "json", "os", "pathlib", "re", "sqlite3", "struct", "sys", "threading",
    "time", "typing", "urllib", "uuid", "__future__", "subprocess", "shutil",
  ]);
  const localPyModules = new Set(
    ctx.files.filter((f) => f.endsWith(".py")).map((f) => posix.basename(f, ".py"))
  );
  if (existsSync(resolve(ROOT, "src"))) {
    for (const entry of readdirSync(resolve(ROOT, "src"))) {
      if (entry.endsWith(".py")) localPyModules.add(posix.basename(entry, ".py"));
    }
  }

  for (const file of ctx.files) {
    const full = resolve(ROOT, file);
    if (!existsSync(full)) continue;
    if (file.endsWith(".mjs") || file.endsWith(".js")) {
      const src = readFileSync(full, "utf8");
      const re = /import\s+[^'"]*from\s+['"]([^'"]+)['"]/g;
      let m;
      while ((m = re.exec(src)) !== null) {
        const spec = m[1];
        if (spec.startsWith("node:")) {
          const mod = spec.slice(5);
          if (!builtinModules.includes(mod) && !builtinModules.includes(spec)) {
            issues.push(`Unknown Node builtin '${spec}' in ${file}`);
          }
        } else if (spec.startsWith(".")) {
          const rel = posix.normalize(posix.join(posix.dirname(file), spec));
          if (!exactCaseExists(rel)) {
            issues.push(`Relative import '${spec}' in ${file} missing or case-mismatched on disk.`);
          }
        }
      }
    } else if (file.endsWith(".py")) {
      const res = runCommand("python", [
        "-c",
        "import ast,sys,json; t=ast.parse(open(sys.argv[1],encoding='utf-8').read()); mods=sorted({n.names[0].name.split('.')[0] for n in ast.walk(t) if isinstance(n,ast.Import)}|{n.module.split('.')[0] for n in ast.walk(t) if isinstance(n,ast.ImportFrom) and n.module and n.level==0}); print(json.dumps(mods))",
        full,
      ]);
      if (res.status === 0) {
        for (const mod of JSON.parse(res.stdout.trim())) {
          const norm = mod.toLowerCase().replace(/-/g, "_");
          if (!pyStdlib.has(mod) && !localPyModules.has(mod) && !declaredPy.has(norm)) {
            issues.push(`Undeclared third-party Python import '${mod}' in ${file} (not in requirements.txt).`);
          }
        }
      }
    }
  }
  return { status: issues.length ? "fail" : "pass", details: issues };
}

function checkMigrations(ctx) {
  const issues = [];
  const migFiles = ctx.files.filter((f) => f.endsWith(".sql") || (ctx.config.migrationDirs || []).some((d) => f.startsWith(`${d}/`)));
  const prefixes = new Map();
  for (const f of migFiles) {
    const m = posix.basename(f).match(/^(\d+)[_-]/);
    if (m) {
      if (prefixes.has(m[1])) issues.push(`Duplicate migration prefix '${m[1]}': ${prefixes.get(m[1])} and ${f}`);
      prefixes.set(m[1], f);
    }
    for (const line of ctx.addedByFile.get(f) || []) {
      if (line.includes("precheck:allow-destructive")) continue;
      if (/\b(DROP\s+TABLE|TRUNCATE\s+TABLE|ALTER\s+TABLE\s+\S+\s+RENAME)\b/i.test(line) ||
          (/^\s*DELETE\s+FROM\b/i.test(line) && !/\bWHERE\b/i.test(line))) {
        issues.push(`Destructive SQL detected in ${f}`);
      }
    }
  }
  return { status: issues.length ? "fail" : "pass", details: issues };
}

function checkDependencies(ctx) {
  const issues = [];
  const pairs = [
    ["package.json", ["package-lock.json", "pnpm-lock.yaml", "yarn.lock"]],
    ["pyproject.toml", ["poetry.lock", "uv.lock"]],
  ];
  for (const [manifest, locks] of pairs) {
    if (ctx.files.includes(manifest) && locks.some((l) => existsSync(resolve(ROOT, l)))) {
      if (!locks.some((l) => ctx.files.includes(l))) {
        issues.push(`${manifest} changed without updating lockfile (${locks.join("/")}).`);
      }
    }
  }
  return { status: issues.length ? "fail" : "pass", details: issues };
}

function checkSmokeImport(ctx) {
  const issues = [];
  const prefixes = ctx.config.smokeImportPrefixes || [];
  const exclude = new Set(ctx.config.smokeImportExclude || []);
  const targets = ctx.files.filter(
    (f) => f.endsWith(".py") && prefixes.some((p) => f.startsWith(p)) && !exclude.has(f) && existsSync(resolve(ROOT, f))
  );
  for (const f of targets) {
    const dir = dirname(resolve(ROOT, f));
    const mod = posix.basename(f, ".py");
    const res = runCommand(
      "python",
      ["-c", `import sys; sys.path.insert(0, r'${dir}'); __import__('${mod}')`],
      ctx.config.dummyEnv || {}
    );
    if (res.status !== 0) {
      issues.push(`Smoke import failed for ${f}: ${res.stderr || res.stdout}`);
    }
  }
  return { status: issues.length ? "fail" : "pass", details: issues };
}

function runConfiguredCommands(cmds, extraEnv = {}) {
  const details = [];
  for (const cmd of cmds || []) {
    const res = runShell(cmd, extraEnv);
    if (res.status !== 0) {
      details.push(`Command failed: ${cmd}\n${res.stderr || res.stdout}`);
    }
  }
  return { status: details.length ? "fail" : "pass", details };
}

function main() {
  const opts = parseCliArgs(process.argv.slice(2));
  const config = JSON.parse(readFileSync(CONFIG_PATH, "utf8"));
  const baseRef = opts.base || config.baseRef || "origin/main";
  const { files, addedByFile } = getFilesAndAddedLines(opts.mode, baseRef);
  const ctx = { opts, config, files, addedByFile };

  const checks = [
    ["git-state", () => checkGitState(ctx)],
    ["paths-and-size", () => checkPathsAndSize(ctx)],
    ["secrets", () => checkSecrets(ctx)],
    ["code-patterns", () => checkCodePatterns(ctx)],
    ["syntax", () => checkSyntax(ctx)],
    ["imports", () => checkImports(ctx)],
    ["migrations", () => checkMigrations(ctx)],
    ["dependencies", () => checkDependencies(ctx)],
    ["smoke-import", () => checkSmokeImport(ctx)],
    ["lint", () => runConfiguredCommands(config.commands?.lint, config.dummyEnv)],
    ["tests", () => runConfiguredCommands(config.commands?.tests, config.dummyEnv)],
    ["build", () => runConfiguredCommands(config.commands?.build, config.dummyEnv)],
  ];

  const results = [];
  let failed = false;

  for (const [name, fn] of checks) {
    if (opts.only && !opts.only.has(name)) continue;
    if (opts.skip.has(name)) {
      results.push({ name, status: "skip", details: [] });
      continue;
    }
    const res = fn();
    results.push({ name, ...res });
    console.log(`[${res.status.toUpperCase()}] ${name}`);
    for (const d of res.details) console.log(`  - ${d}`);
    if (res.status === "fail") {
      failed = true;
      if (opts.bail) break;
    }
  }

  mkdirSync(REPORT_DIR, { recursive: true });
  const md = [
    `# Precheck Report (${opts.mode})`,
    "",
    `- **Files inspected:** ${files.length}`,
    "",
    "| Check | Status | Details |",
    "| :--- | :--- | :--- |",
    ...results.map((r) => `| ${r.name} | ${r.status.toUpperCase()} | ${r.details.join("; ").replace(/\|/g, "\\|").replace(/\r?\n/g, " ") || "OK"} |`),
    "",
  ].join("\n");
  writeFileSync(REPORT_PATH, md, "utf8");
  process.exit(failed ? 1 : 0);
}

main();
