import { appendFileSync, readFileSync, writeFileSync } from 'node:fs';

import {
  parsePointsSpecs,
  sumPointsSpecs,
} from '../../frontend/js/pointsSpecs.mjs';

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
