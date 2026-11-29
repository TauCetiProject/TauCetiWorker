// Validate queue publication frames with the live-CI receiver's own model (tests/live_ci_contract.py).
// Usage: node validate.mjs MODEL.ts REPOSITORIES_JSON < frames.json
// Prints one JSON array: null for each accepted frame, else the receiver's error message.
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const [model, repositories] = process.argv.slice(2);
const { queueFrame } = await import(pathToFileURL(model).href);
const frames = JSON.parse(readFileSync(0, "utf8"));
const verdicts = frames.map((frame) => {
  try {
    queueFrame(frame, JSON.parse(repositories));
    return null;
  } catch (error) {
    return String(error && error.message ? error.message : error);
  }
});
process.stdout.write(JSON.stringify(verdicts) + "\n");
