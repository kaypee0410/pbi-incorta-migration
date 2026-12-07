// Long-lived DAX -> DuckDB SQL compiler. argv: <dax-sql dir> <model.bim> <parquet dir>
// stdin: one JSON line per query {"dax": "..."}; stdout: one JSON line {"sql", "columns"} or {"error", "code"}.
import { readFileSync } from 'node:fs';
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';
import path from 'node:path';

const [daxSqlDir, bimPath, dataDir] = process.argv.slice(2);
const { createCompiler } = await import(pathToFileURL(path.join(daxSqlDir, 'src/index.js')).href);
const { tmslToModel } = await import(pathToFileURL(path.join(daxSqlDir, 'formats/tmsl.js')).href);
const safe = (s) => s.replace(/[^A-Za-z0-9_]+/g, '_');
let dax, loadError = null;
try {
  const model = tmslToModel(JSON.parse(readFileSync(bimPath, 'utf8')));
  dax = createCompiler(model, {
    tableSource: (t) => `read_parquet('${path.resolve(dataDir, safe(t.name) + '.parquet').replace(/\\/g, '/').replace(/'/g, "''")}')`,
  });
} catch (e) { loadError = String(e.message || e); }

const rl = createInterface({ input: process.stdin });
for await (const line of rl) {
  if (!line.trim()) continue;
  let out;
  if (loadError) out = { error: 'model: ' + loadError, code: 'MODEL' };
  else {
    try { const { sql, columns } = dax.compile(JSON.parse(line).dax); out = { sql, columns }; }
    catch (e) { out = { error: String(e.message || e), code: e.code || 'ERROR' }; }
  }
  process.stdout.write(JSON.stringify(out) + '\n');
}
