// Copies the self-hosted IBM Plex font files into portal/static/portal/fonts/.
import { copyFileSync, mkdirSync } from "node:fs";

const out = new URL("../portal/static/portal/fonts/", import.meta.url);
mkdirSync(out, { recursive: true });

const files = [];
for (const w of [400, 500, 600, 700])
  for (const s of ["normal", "italic"])
    for (const sub of ["latin", "latin-ext"]) files.push(["ibm-plex-sans", `ibm-plex-sans-${sub}-${w}-${s}.woff2`]);
for (const w of [400, 500, 600]) files.push(["ibm-plex-mono", `ibm-plex-mono-latin-${w}-normal.woff2`]);

for (const [pkg, f] of files) copyFileSync(new URL(`node_modules/@fontsource/${pkg}/files/${f}`, import.meta.url), new URL(f, out));
copyFileSync(new URL("node_modules/@fontsource/ibm-plex-sans/LICENSE", import.meta.url), new URL("OFL-IBM-Plex.txt", out));
console.log(`copied ${files.length} font files`);
