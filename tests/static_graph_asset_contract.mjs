import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  statSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import test from "node:test";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const packagePath = path.join(root, "package.json");
const lockPath = path.join(root, "package-lock.json");
const installedRoot = path.join(root, "node_modules", "cytoscape");
const installedEsmPath = path.join(installedRoot, "dist", "cytoscape.esm.min.mjs");
const installedLicensePath = path.join(installedRoot, "LICENSE");
const vendoredEsmRelative = "src/hk_movie_rag/static/cytoscape-3.34.0.esm.min.mjs";
const vendoredLicenseRelative = "src/hk_movie_rag/static/cytoscape-3.34.0.LICENSE.txt";
const authorityRelative = "src/hk_movie_rag/authorities/graph_atlas_assets_v1.json";
const vendorScriptRelative = "scripts/vendor-cytoscape.mjs";
const expectedIntegrity =
  "sha512-62rNSrioXw93uliKFBwjukeQyeWwH2PqDrTac31r2P6464u3AUvTk0xS4LVvT251g7IgkFunrI48ZEZGjywSOg==";
const expectedShasum = "5fbe2eb1cf76b070a8ecd5647c35f65aa097c9c6";
const expectedVersion = "3.34.0";
const expectedEsmSize = 433927;

function readRequired(relativePath) {
  const absolutePath = path.join(root, relativePath);
  assert.equal(existsSync(absolutePath), true, `${relativePath} must exist`);
  return readFileSync(absolutePath);
}

function parseRequiredJson(relativePath) {
  return JSON.parse(readRequired(relativePath).toString("utf8"));
}

function staticSources(directory) {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const absolutePath = path.join(directory, entry.name);
    if (entry.isDirectory()) {
      return staticSources(absolutePath);
    }
    return /\.(?:html|js|css|mjs)$/.test(entry.name) ? [absolutePath] : [];
  });
}

function runNode(args) {
  return spawnSync(process.execPath, args, { cwd: root, encoding: "utf8" });
}

test("package and lock resolve Cytoscape exactly once at the reviewed npm identity", () => {
  const packageJson = parseRequiredJson("package.json");
  assert.deepEqual(packageJson, {
    name: "hk-movie-rag-graph-atlas",
    private: true,
    type: "module",
    scripts: {
      "test:static":
        "node --test tests/static_app_ui_contract.mjs tests/static_graph_asset_contract.mjs tests/graph_state_contract.mjs tests/graph_atlas_ui_contract.mjs tests/knowledge_gallery_ui_contract.mjs",
      "vendor:check": "node scripts/vendor-cytoscape.mjs --check",
      "vendor:sync": "node scripts/vendor-cytoscape.mjs --write",
    },
    dependencies: { cytoscape: expectedVersion },
  });

  const lock = parseRequiredJson("package-lock.json");
  assert.equal(lock.name, packageJson.name);
  assert.equal(lock.lockfileVersion, 3);
  assert.equal(lock.requires, true);
  assert.equal(lock.packages[""].name, packageJson.name);
  assert.deepEqual(lock.packages[""].dependencies, { cytoscape: expectedVersion });
  const cytoscapeResolutions = Object.entries(lock.packages).filter(
    ([packageLocation]) =>
      packageLocation === "node_modules/cytoscape" ||
      packageLocation.endsWith("/node_modules/cytoscape"),
  );
  assert.equal(cytoscapeResolutions.length, 1);
  const [, resolution] = cytoscapeResolutions[0];
  assert.equal(resolution.version, expectedVersion);
  assert.equal(resolution.integrity, expectedIntegrity);
  assert.equal(
    resolution.resolved,
    "https://registry.npmjs.org/cytoscape/-/cytoscape-3.34.0.tgz",
  );
});

test("vendored Cytoscape source and license are the exact installed package bytes", () => {
  const installedEsm = readRequired(path.relative(root, installedEsmPath));
  const installedLicense = readRequired(path.relative(root, installedLicensePath));
  const vendoredEsm = readRequired(vendoredEsmRelative);
  const vendoredLicense = readRequired(vendoredLicenseRelative);

  assert.equal(installedEsm.length, expectedEsmSize);
  assert.deepEqual(vendoredEsm, installedEsm);
  assert.deepEqual(vendoredLicense, installedLicense);
  assert.match(vendoredLicense.toString("utf8"), /^Copyright \(c\) 2016-2026/);
  assert.match(vendoredLicense.toString("utf8"), /Permission is hereby granted, free of charge/);
});

test("asset authority is canonical and independently binds the committed ESM", () => {
  const vendoredEsm = readRequired(vendoredEsmRelative);
  const actualSha256 = createHash("sha256").update(vendoredEsm).digest("hex");
  assert.match(actualSha256, /^[0-9a-f]{64}$/);
  const expectedAuthority = {
    license: "MIT",
    npm_integrity: expectedIntegrity,
    npm_package: "cytoscape",
    npm_shasum: expectedShasum,
    path: "/static/cytoscape-3.34.0.esm.min.mjs",
    sha256: actualSha256,
    size: expectedEsmSize,
    source_path: vendoredEsmRelative,
    version: expectedVersion,
  };
  const authorityBytes = readRequired(authorityRelative);

  assert.equal(authorityBytes.toString("utf8"), `${JSON.stringify(expectedAuthority)}\n`);
  assert.deepEqual(JSON.parse(authorityBytes.toString("utf8")), expectedAuthority);
  assert.equal(vendoredEsm.length, expectedAuthority.size);
  assert.equal(actualSha256, expectedAuthority.sha256);
});

test("browser static sources contain no remote runtime dependency", () => {
  const staticRoot = path.join(root, "src", "hk_movie_rag", "static");
  const authorizedVendorEsm = path.join(root, vendoredEsmRelative);
  const forbidden = /https?:\/\/|unpkg|jsdelivr|\bcdn\b/i;
  for (const sourcePath of staticSources(staticRoot)) {
    if (sourcePath === authorizedVendorEsm) {
      continue;
    }
    assert.doesNotMatch(
      readFileSync(sourcePath, "utf8"),
      forbidden,
      `${path.relative(root, sourcePath)} must remain same-origin only`,
    );
  }
});

test("vendor CLI rejects missing unknown duplicate and conflicting modes", () => {
  const script = path.join(root, vendorScriptRelative);
  const invalidInvocations = [
    [],
    ["--unknown"],
    ["--check", "--check"],
    ["--write", "--write"],
    ["--check", "--write"],
  ];
  for (const args of invalidInvocations) {
    const result = runNode([script, ...args]);
    assert.notEqual(result.status, 0, `unexpected success for ${JSON.stringify(args)}`);
    assert.match(result.stderr, /^usage: vendor-cytoscape\.mjs --check\|--write\r?\n$/);
  }
});

test("vendor check proves parity without changing bytes or mtimes", () => {
  const targets = [vendoredEsmRelative, vendoredLicenseRelative, authorityRelative];
  const before = targets.map((relativePath) => {
    const absolutePath = path.join(root, relativePath);
    return { bytes: readRequired(relativePath), mtimeMs: statSync(absolutePath).mtimeMs };
  });

  const result = runNode([path.join(root, vendorScriptRelative), "--check"]);
  assert.equal(result.status, 0, result.stderr || result.stdout);

  targets.forEach((relativePath, index) => {
    const absolutePath = path.join(root, relativePath);
    assert.deepEqual(readFileSync(absolutePath), before[index].bytes);
    assert.equal(statSync(absolutePath).mtimeMs, before[index].mtimeMs);
  });
});

test("Git attributes preserve reviewed vendor bytes across checkout", () => {
  const result = spawnSync(
    "git",
    ["check-attr", "text", "--", vendoredEsmRelative, vendoredLicenseRelative],
    { cwd: root, encoding: "utf8" },
  );
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(
    result.stdout.trim().split(/\r?\n/),
    [
      `${vendoredEsmRelative}: text: unset`,
      `${vendoredLicenseRelative}: text: unset`,
    ],
  );
});

test("vendor write rolls back every output when a later atomic rename fails", () => {
  const vendorModuleUrl = new URL(`../${vendorScriptRelative}`, import.meta.url).href;
  const harness = `
import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readFileSync, readdirSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { writeOutputs } from ${JSON.stringify(vendorModuleUrl)};

const sandbox = mkdtempSync(path.join(tmpdir(), "cytoscape-vendor-rollback-"));
const originals = [
  ["runtime.mjs", Buffer.from("old-runtime")],
  ["license.txt", Buffer.from("old-license")],
  ["authority.json", Buffer.from("old-authority")],
];
try {
  for (const [relativePath, bytes] of originals) {
    writeFileSync(path.join(sandbox, relativePath), bytes);
  }
  const replacements = [
    ["runtime.mjs", Buffer.from("new-runtime")],
    ["license.txt", Buffer.from("new-license")],
    ["authority.json", Buffer.from("new-authority")],
  ];
  let renameCalls = 0;
  const failSecondInstall = (source, destination) => {
    renameCalls += 1;
    for (const [relativePath] of originals) {
      assert.equal(existsSync(path.join(sandbox, relativePath)), true);
    }
    if (renameCalls === 2) {
      throw new Error("injected later rename failure");
    }
    renameSync(source, destination);
  };
  assert.throws(
    () => writeOutputs(replacements, { baseRoot: sandbox, rename: failSecondInstall }),
    /injected later rename failure/,
  );
  for (const [relativePath, bytes] of originals) {
    assert.deepEqual(readFileSync(path.join(sandbox, relativePath)), bytes);
  }
  assert.deepEqual(
    readdirSync(sandbox).sort(),
    originals.map(([relativePath]) => relativePath).sort(),
  );
} finally {
  rmSync(sandbox, { recursive: true, force: true });
}
process.stdout.write("rollback preserved\\n");
`;
  const result = runNode(["--input-type=module", "--eval", harness]);
  assert.equal(result.status, 0, result.stderr || result.stdout);
  assert.equal(result.stdout, "rollback preserved\n");
});

test("vendor write removes every temporary file when preparation fails", () => {
  const vendorModuleUrl = new URL(`../${vendorScriptRelative}`, import.meta.url).href;
  const harness = `
import assert from "node:assert/strict";
import { mkdtempSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { writeOutputs } from ${JSON.stringify(vendorModuleUrl)};

const sandbox = mkdtempSync(path.join(tmpdir(), "cytoscape-vendor-prepare-"));
try {
  let writes = 0;
  const failSecondWrite = (descriptor, bytes) => {
    writes += 1;
    if (writes === 2) {
      throw new Error("injected preparation failure");
    }
    writeFileSync(descriptor, bytes);
  };
  assert.throws(
    () => writeOutputs(
      [
        ["runtime.mjs", Buffer.from("new-runtime")],
        ["license.txt", Buffer.from("new-license")],
        ["authority.json", Buffer.from("new-authority")],
      ],
      { baseRoot: sandbox, write: failSecondWrite },
    ),
    /injected preparation failure/,
  );
  assert.deepEqual(readdirSync(sandbox), []);
} finally {
  rmSync(sandbox, { recursive: true, force: true });
}
process.stdout.write("preparation cleanup preserved\\n");
`;
  const result = runNode(["--input-type=module", "--eval", harness]);
  assert.equal(result.status, 0, result.stderr || result.stdout);
  assert.equal(result.stdout, "preparation cleanup preserved\n");
});

test("vendor rejects non-regular source and destination files", async () => {
  const vendor = await import(new URL(`../${vendorScriptRelative}`, import.meta.url));
  assert.equal(typeof vendor.readRegularFile, "function");
  const sandbox = mkdtempSync(path.join(tmpdir(), "cytoscape-vendor-nonregular-"));
  try {
    const directory = path.join(sandbox, "directory");
    mkdirSync(directory);
    assert.throws(
      () => vendor.readRegularFile(directory, "source fixture"),
      /must be a regular non-symlink file/,
    );
    assert.throws(
      () => vendor.writeOutputs([["directory", Buffer.from("replacement")]], { baseRoot: sandbox }),
      /must be absent or a regular non-symlink file/,
    );
  } finally {
    rmSync(sandbox, { recursive: true, force: true });
  }
});

test("vendor rejects symlink source and destination files", async (context) => {
  const vendor = await import(new URL(`../${vendorScriptRelative}`, import.meta.url));
  assert.equal(typeof vendor.readRegularFile, "function");
  const sandbox = mkdtempSync(path.join(tmpdir(), "cytoscape-vendor-symlink-"));
  try {
    const target = path.join(sandbox, "target.txt");
    const sourceLink = path.join(sandbox, "source-link.txt");
    const destinationLink = path.join(sandbox, "destination-link.txt");
    writeFileSync(target, "target");
    try {
      symlinkSync(target, sourceLink, "file");
      symlinkSync(target, destinationLink, "file");
    } catch (error) {
      if (["EACCES", "ENOSYS", "EPERM"].includes(error.code)) {
        context.skip(`symlinks unavailable: ${error.code}`);
        return;
      }
      throw error;
    }
    assert.throws(
      () => vendor.readRegularFile(sourceLink, "source fixture"),
      /must be a regular non-symlink file/,
    );
    assert.throws(
      () =>
        vendor.writeOutputs([["destination-link.txt", Buffer.from("replacement")]], {
          baseRoot: sandbox,
        }),
      /must be absent or a regular non-symlink file/,
    );
  } finally {
    rmSync(sandbox, { recursive: true, force: true });
  }
});
