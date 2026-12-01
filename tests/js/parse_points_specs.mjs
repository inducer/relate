import { appendFileSync, readFileSync, writeFileSync } from 'node:fs';

import ts from 'typescript';

// Compile the standalone parser in memory so tests also work with Node builds
// that do not include native TypeScript support. No frontend build is needed.
const source = readFileSync(
  new URL('../../frontend/js/pointsSpecs.mts', import.meta.url),
  'utf8',
);
const { outputText } = ts.transpileModule(source, {
  compilerOptions: {
    module: ts.ModuleKind.ESNext,
    target: ts.ScriptTarget.ES2020,
  },
});
const { parsePointsSpecs, sumPointsSpecs } = await import(
  `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
);

const [, , operation, inputPath, progressPath] = process.argv;
writeFileSync(progressPath, 'Entered runner (imports completed).\n');
const text = JSON.parse(readFileSync(inputPath, 'utf8'));
appendFileSync(progressPath, 'Read input.\n');

let response;
try {
  const specs = parsePointsSpecs(text);
  response = {
    result: operation === 'sum' ? sumPointsSpecs(specs) : specs,
  };
} catch (error) {
  response = { error: error.message };
}

appendFileSync(progressPath, 'Completed request (result or parser error).\n');
// Synchronous file output avoids subprocess pipes and asynchronous stream flushing.
writeFileSync(1, JSON.stringify(response));
appendFileSync(progressPath, 'Wrote response.\n');
