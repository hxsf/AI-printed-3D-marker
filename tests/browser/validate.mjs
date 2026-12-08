import fs from 'node:fs/promises';
import validator from 'gltf-validator';

const results = [];
for (const path of process.argv.slice(2)) {
  const bytes = await fs.readFile(path);
  const result = await validator.validateBytes(new Uint8Array(bytes), {uri: path});
  results.push({path, issues: result.issues, info: result.info});
}
console.log(JSON.stringify(results));
if (results.some(result => result.issues.numErrors > 0)) process.exitCode = 1;
