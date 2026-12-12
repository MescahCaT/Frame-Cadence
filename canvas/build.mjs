import {readdir, readFile, writeFile} from "node:fs/promises";
import {build} from "esbuild";

const output = "../frame_cadence/web/canvas-assets";
await build({
  entryPoints: ["editor.jsx"], outfile: output + "/canvas.js",
  bundle: true, minify: true, legalComments: "eof",
});

const lock = JSON.parse(await readFile("package-lock.json", "utf8"));
const notices = [];
for (const [directory, info] of Object.entries(lock.packages)) {
  if (!directory || info.dev) continue;
  const files = (await readdir(directory)).filter(file => /^(license|copying)(\.|$)/i.test(file));
  const licenses = await Promise.all(files.map(file => readFile(directory + "/" + file, "utf8")));
  notices.push(directory.slice("node_modules/".length) + " " + info.version + "\n" + licenses.join("\n"));
}
await writeFile(output + "/LICENSES.txt", notices.join("\n\n"));
