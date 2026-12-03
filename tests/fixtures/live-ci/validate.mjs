// Validate queue publication frames with the live-CI receiver's own model (tests/live_ci_contract.py).
// Usage: node validate.mjs MODEL.ts REPOSITORIES_JSON < frames.json
// Prints one JSON array: null for each frame the receiver commits unchanged, else a message: the
// receiver's error for a frame it rejects, or the fields it will drop (never store or publish).
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const [model, repositories] = process.argv.slice(2);
const { dropUnknown, queueFrame } = await import(pathToFileURL(model).href);
const frames = JSON.parse(readFileSync(0, "utf8"));
const verdicts = frames.map((frame) => {
  try {
    const { dropped } = dropUnknown(frame, (value) => queueFrame(value, JSON.parse(repositories)));
    return dropped.length ? "the receiver will drop field " + dropped.join(", ") : null;
  } catch (error) {
    return String(error && error.message ? error.message : error);
  }
});
process.stdout.write(JSON.stringify(verdicts) + "\n");
