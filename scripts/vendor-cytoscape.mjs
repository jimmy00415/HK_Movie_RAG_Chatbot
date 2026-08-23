import { createHash, randomUUID } from "node:crypto";
import {
  closeSync,
  existsSync,
  fsyncSync,
  lstatSync,
  openSync,
  readFileSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { isDeepStrictEqual } from "node:util";

const usage = "usage: vendor-cytoscape.mjs --check|--write\n";
const scriptPath = fileURLToPath(import.meta.url);
const root = path.resolve(path.dirname(scriptPath), "..");
const version = "3.34.0";
const integrity =
  "sha512-62rNSrioXw93uliKFBwjukeQyeWwH2PqDrTac31r2P6464u3AUvTk0xS4LVvT251g7IgkFunrI48ZEZGjywSOg==";
const shasum = "5fbe2eb1cf76b070a8ecd5647c35f65aa097c9c6";
const resolved = "https://registry.npmjs.org/cytoscape/-/cytoscape-3.34.0.tgz";
const esmSize = 433927;
const vendoredEsmRelative = "src/hk_movie_rag/static/cytoscape-3.34.0.esm.min.mjs";
const vendoredLicenseRelative = "src/hk_movie_rag/static/cytoscape-3.34.0.LICENSE.txt";
const authorityRelative = "src/hk_movie_rag/authorities/graph_atlas_assets_v1.json";

const expectedPackage = {
  name: "hk-movie-rag-graph-atlas",
  private: true,
  type: "module",
  scripts: {
    "test:static":
      "node --test tests/static_app_ui_contract.mjs tests/static_graph_asset_contract.mjs tests/graph_state_contract.mjs tests/graph_atlas_ui_contract.mjs tests/knowledge_gallery_ui_contract.mjs",
    "vendor:check": "node scripts/vendor-cytoscape.mjs --check",
    "vendor:sync": "node scripts/vendor-cytoscape.mjs --write",
  },
  dependencies: { cytoscape: version },
};

function fail(message) {
  throw new Error(message);
}

function assertDirectory(absolutePath, label) {
  let metadata;
  try {
    metadata = lstatSync(absolutePath);
  } catch {
    fail(`${label} directory is missing`);
  }
  if (metadata.isSymbolicLink() || !metadata.isDirectory()) {
    fail(`${label} must be a real directory`);
  }
}

export function readRegularFile(absolutePath, label) {
  let metadata;
  try {
    metadata = lstatSync(absolutePath);
  } catch {
    fail(`${label} is missing`);
  }
  if (metadata.isSymbolicLink() || !metadata.isFile()) {
    fail(`${label} must be a regular non-symlink file`);
  }
  return readFileSync(absolutePath);
}

function parseJson(absolutePath, label) {
  const bytes = readRegularFile(absolutePath, label);
  try {
    return JSON.parse(bytes.toString("utf8"));
  } catch {
    fail(`${label} is not valid JSON`);
  }
}

function assertSafeDestination(absolutePath, label) {
  assertDirectory(path.dirname(absolutePath), `${label} parent`);
  if (!existsSync(absolutePath)) {
    return;
  }
  const metadata = lstatSync(absolutePath);
  if (metadata.isSymbolicLink() || !metadata.isFile()) {
    fail(`${label} must be absent or a regular non-symlink file`);
  }
}

function validateInputs() {
  assertDirectory(root, "repository root");
  const packageJson = parseJson(path.join(root, "package.json"), "package.json");
  if (!isDeepStrictEqual(packageJson, expectedPackage)) {
    fail("package.json does not match the reviewed contract");
  }

  const lock = parseJson(path.join(root, "package-lock.json"), "package-lock.json");
  if (
    lock.name !== expectedPackage.name ||
    lock.lockfileVersion !== 3 ||
    lock.requires !== true ||
    lock.packages?.[""]?.name !== expectedPackage.name
  ) {
    fail("package-lock.json root metadata is invalid");
  }
  if (!isDeepStrictEqual(lock.packages?.[""]?.dependencies, { cytoscape: version })) {
    fail("package-lock.json root dependency is invalid");
  }
  const resolutions = Object.entries(lock.packages ?? {}).filter(
    ([packageLocation]) =>
      packageLocation === "node_modules/cytoscape" ||
      packageLocation.endsWith("/node_modules/cytoscape"),
  );
  if (resolutions.length !== 1 || resolutions[0][0] !== "node_modules/cytoscape") {
    fail("package-lock.json must contain exactly one Cytoscape resolution");
  }
  const lockPackage = resolutions[0][1];
  if (
    lockPackage.version !== version ||
    lockPackage.integrity !== integrity ||
    lockPackage.resolved !== resolved ||
    lockPackage.license !== "MIT"
  ) {
    fail("package-lock.json Cytoscape identity is invalid");
  }

  const installedRoot = path.join(root, "node_modules", "cytoscape");
  assertDirectory(path.join(root, "node_modules"), "node_modules");
  assertDirectory(installedRoot, "installed Cytoscape");
  assertDirectory(path.join(installedRoot, "dist"), "installed Cytoscape dist");
  const installedPackage = parseJson(
    path.join(installedRoot, "package.json"),
    "installed Cytoscape package.json",
  );
  if (
    installedPackage.name !== "cytoscape" ||
    installedPackage.version !== version ||
    installedPackage.license !== "MIT"
  ) {
    fail("installed Cytoscape package identity is invalid");
  }

  const esm = readRegularFile(
    path.join(installedRoot, "dist", "cytoscape.esm.min.mjs"),
    "installed Cytoscape ESM",
  );
  if (esm.length !== esmSize) {
    fail(`installed Cytoscape ESM must be exactly ${esmSize} bytes`);
  }
  const license = readRegularFile(
    path.join(installedRoot, "LICENSE"),
    "installed Cytoscape license",
  );
  const licenseText = license.toString("utf8");
  if (
    !licenseText.startsWith("Copyright (c) 2016-2026, The Cytoscape Consortium.\n") ||
    !licenseText.includes("Permission is hereby granted, free of charge") ||
    !licenseText.includes("THE SOFTWARE IS PROVIDED “AS IS”")
  ) {
    fail("installed Cytoscape license is not the reviewed MIT notice");
  }

  const sha256 = createHash("sha256").update(esm).digest("hex");
  const authority = Buffer.from(
    `${JSON.stringify({
      license: "MIT",
      npm_integrity: integrity,
      npm_package: "cytoscape",
      npm_shasum: shasum,
      path: "/static/cytoscape-3.34.0.esm.min.mjs",
      sha256,
      size: esmSize,
      source_path: vendoredEsmRelative,
      version,
    })}\n`,
    "utf8",
  );
  return { esm, license, authority };
}

function outputsFor(bytes) {
  return [
    [vendoredEsmRelative, bytes.esm],
    [vendoredLicenseRelative, bytes.license],
    [authorityRelative, bytes.authority],
  ];
}

function checkOutputs(outputs) {
  for (const [relativePath, expectedBytes] of outputs) {
    const actualBytes = readRegularFile(path.join(root, relativePath), relativePath);
    if (!actualBytes.equals(expectedBytes)) {
      fail(`${relativePath} differs from the reviewed installed package bytes`);
    }
  }
}

export function writeOutputs(
  outputs,
  { baseRoot = root, rename = renameSync, write = writeFileSync } = {},
) {
  const prepared = [];
  try {
    for (const [relativePath, bytes] of outputs) {
      const destination = path.join(baseRoot, relativePath);
      assertSafeDestination(destination, relativePath);
      const originalBytes = existsSync(destination)
        ? readRegularFile(destination, relativePath)
        : null;
      const temporary = path.join(
        path.dirname(destination),
        `.${path.basename(destination)}.${process.pid}.${randomUUID()}.tmp`,
      );
      const descriptor = openSync(temporary, "wx", 0o644);
      prepared.push({
        destination,
        installed: false,
        originalBytes,
        rollbackTemporary: null,
        temporary,
      });
      try {
        write(descriptor, bytes);
        fsyncSync(descriptor);
      } finally {
        closeSync(descriptor);
      }
    }
    for (const item of prepared) {
      rename(item.temporary, item.destination);
      item.installed = true;
    }
  } catch (error) {
    const rollbackErrors = [];
    for (const item of [...prepared].reverse()) {
      try {
        if (!item.installed) {
          continue;
        }
        if (item.originalBytes === null) {
          unlinkSync(item.destination);
          continue;
        }
        item.rollbackTemporary = path.join(
          path.dirname(item.destination),
          `.${path.basename(item.destination)}.${process.pid}.${randomUUID()}.rollback`,
        );
        const descriptor = openSync(item.rollbackTemporary, "wx", 0o644);
        try {
          writeFileSync(descriptor, item.originalBytes);
          fsyncSync(descriptor);
        } finally {
          closeSync(descriptor);
        }
        rename(item.rollbackTemporary, item.destination);
      } catch (rollbackError) {
        rollbackErrors.push(rollbackError.message);
      }
    }
    if (rollbackErrors.length) {
      fail(`${error.message}; rollback failed: ${rollbackErrors.join("; ")}`);
    }
    throw error;
  } finally {
    for (const item of prepared) {
      if (existsSync(item.temporary)) {
        unlinkSync(item.temporary);
      }
      if (item.rollbackTemporary && existsSync(item.rollbackTemporary)) {
        unlinkSync(item.rollbackTemporary);
      }
    }
  }
}

function runCli(args) {
  if (args.length !== 1 || !["--check", "--write"].includes(args[0])) {
    process.stderr.write(usage);
    process.exitCode = 2;
    return;
  }
  try {
    const outputs = outputsFor(validateInputs());
    if (args[0] === "--check") {
      checkOutputs(outputs);
    } else {
      writeOutputs(outputs);
    }
  } catch (error) {
    process.stderr.write(`vendor-cytoscape: ${error.message}\n`);
    process.exitCode = 1;
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === path.resolve(scriptPath)) {
  runCli(process.argv.slice(2));
}
