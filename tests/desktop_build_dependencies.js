// Exercise the builder's actual glob consumers: a security override must not silently change packaged files.
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const { createRequire } = require("node:module");
const root = path.resolve(__dirname, "..", "desktop");
const desktopRequire = createRequire(path.join(root, "package.json"));
const builderRequire = createRequire(desktopRequire.resolve("app-builder-lib"));
const universalRequire = createRequire(builderRequire.resolve("@electron/universal"));
const { FileMatcher } = builderRequire("./fileMatcher");
const config = desktopRequire("./package.json");
const { files: packagedFiles, extraResources } = config.build.fileOptions;

const files = new FileMatcher(root, "/unused-output", (value) => value, packagedFiles).createFilter();
const stat = { isDirectory: () => false };
for (const name of packagedFiles) {
  assert.equal(files(path.join(root, name), stat), true, `Missing packaged file: ${name}`);
}
for (const name of [".env", "README.md", "package-lock.json", "node_modules/electron/index.js"]) {
  assert.equal(files(path.join(root, name), stat), false, `Unexpected packaged file: ${name}`);
}
const resources = new FileMatcher(root, "/unused-output", (value) => value,
  ["**/*", "!**/*.tmp"]).createFilter();
assert.equal(resources(path.join(root, "runtime/.hidden/data.json"), stat), true);
assert.equal(resources(path.join(root, "runtime/with spaces/freehand"), stat), true);
assert.equal(resources(path.join(root, "runtime/ignored.tmp"), stat), false);
for (const load of [builderRequire, universalRequire]) {
  const { minimatch, Minimatch } = load("minimatch");
  assert.equal(minimatch("Frameworks/example.node", "*.node", { matchBase: true }), true);
  assert.equal(minimatch("Frameworks/example.dylib", "*.node", { matchBase: true }), false);
  assert.equal(new Minimatch("**/*", { dot: true }).match("nested/.hidden"), true);
}
const spawn = desktopRequire("cross-spawn");
const child = spawn.sync(process.execPath, ["-e", "process.stdout.write(process.argv[1])", "literal a & b"],
  { encoding: "utf8" });
assert.equal(child.status, 0, child.stderr);
assert.equal(child.stdout, "literal a & b");
async function validateLinuxPackageMetadata() {
  const { AppInfo } = builderRequire("./appInfo");
  const FpmTarget = builderRequire("./targets/linux/FpmTarget").default;
  const { validateConfiguration } = builderRequire("./util/config/config");
  await validateConfiguration(config.build);
  const info = { metadata: config, config: config.build };
  for (const name of ["deb", "rpm"]) {
    assert.ok(config.build.linux.target.includes(name));
    const target = Object.create(FpmTarget.prototype);
    target.packager = { info, appInfo: new AppInfo(info) };
    target.options = { ...config.build.linux, ...config.build[name] };
    // Exercise the FPM metadata gate before downloading or building either installer format.
    assert.deepEqual(await target.checkOptions(), {
      name: config.name,
      maintainer: config.author,
      vendor: config.author,
      url: "https://github.com/microsoft/FreeHand",
    });
  }
}

function validateUpdaterCompatibility() {
  const { checkMetadata } = builderRequire("./util/packageMetadata");
  const { electronUpdaterRequirements } = builderRequire("./util/electronUpdaterCompatibility");
  const targets = new Map([
    [{ name: "macOS", buildConfigurationKey: "mac" }, config.build.mac.target],
    [{ name: "Linux", buildConfigurationKey: "linux" }, config.build.linux.target],
  ]);
  const requirements = electronUpdaterRequirements(config.build, targets);
  assert.ok(requirements.every(target => !target.binaryBlockMap), "Installed v6 clients need JSON block maps");
  const packagePath = path.join(root, "package.json");
  checkMetadata(config, config, packagePath, packagePath, root, requirements);
}

async function validateAsar() {
  const { createPackage, extractFile, listPackage } = builderRequire("@electron/asar");
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "freehand-asar-"));
  try {
    const input = path.join(dir, "input");
    const archive = path.join(dir, "app.asar");
    await fs.mkdir(input);
    await fs.writeFile(path.join(input, "main.js"), "fixture\n");
    await createPackage(input, archive);
    assert.deepEqual(listPackage(archive), ["/main.js"]);
    assert.equal(extractFile(archive, "main.js").toString(), "fixture\n");
  } finally {
    await fs.rm(dir, { recursive: true, force: true });
  }
}

assert.deepEqual(extraResources, [{ from: "runtime/freehand", to: "freehand", filter: ["**/*"] }]);
assert.equal(config.build.mac.sign.hardenedRuntime, true);
assert.equal(config.build.mac.notarize, true);
validateUpdaterCompatibility();
Promise.all([validateLinuxPackageMetadata(), validateAsar()]).then(() => {
  console.log("Desktop build dependency contracts passed.");
}).catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
