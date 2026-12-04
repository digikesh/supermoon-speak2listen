// Regenerate cues.json (the page's default cue settings) from the engine inside soundbook.html.
// Usage: node export_cues.js [soundbook.html] [cues.json]
const fs = require('fs');
const path = require('path');
const here = __dirname;
const html = fs.readFileSync(process.argv[2] || path.join(here, 'soundbook.html'), 'utf8');
const m = html.match(/<script id="s2l-engine">([\s\S]*?)<\/script>/);
if (!m) { console.error('engine script not found'); process.exit(1); }
const S2L = new Function(m[1].replace(/if \(typeof module[^\n]*\n?/, '') + '\nreturn S2L;')();
const out = process.argv[3] || path.join(here, 'cues.json');
const data = S2L.exportAll({});
fs.writeFileSync(out, JSON.stringify(data, null, 1));
for (const [id, c] of Object.entries(data.cues)) console.log(id.padEnd(14), String(c.seconds).padStart(8), 's', c.voices.length, 'voices');
console.log('wrote', out);
