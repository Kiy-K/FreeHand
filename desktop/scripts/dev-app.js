// Local builds have no Developer ID team to match Electron's frameworks. Release builds stay hardened/notarized.
const { spawnSync } = require("node:child_process");
const args = ["--dir", "--config.extraMetadata.freehandDevelopment=true"];
if (process.platform === "darwin") args.push("--config.mac.sign.identity=-", "--config.mac.notarize=false",
  "--config.mac.sign.hardenedRuntime=false");
// npm run adds the locally installed CLI to PATH. Its implementation path is not a public export.
const result = spawnSync("electron-builder", [...args, ...process.argv.slice(2)], { stdio: "inherit" });
if (result.error) console.error(result.error.message);
process.exit(result.status ?? 1);
