// Writes vibe/core/accounts/models.json from the model list of pi (MIT), which is
// kept up to date with the providers. Run with the folder of @earendil-works/pi-ai:
//
//   node scripts/update-account-models.mjs <.../node_modules/@earendil-works/pi-ai>
import { writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

const source = resolve(process.argv[2], "dist/providers/all.js");
const { getBuiltinModels } = await import(pathToFileURL(source));
const LEVELS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"];

function levels(model, provider) {
  if (!model.reasoning) return ["off"];
  const map = model.thinkingLevelMap ?? {};
  return LEVELS.filter((level) => {
    // Anthropic has no such level.
    if (provider === "anthropic" && level === "minimal") return false;
    const offered = map[level];
    return ["xhigh", "max"].includes(level) ? !!offered : offered !== null;
  });
}

const output = {};
for (const provider of ["anthropic", "openai"]) {
  output[provider] = getBuiltinModels(provider).map((model) => ({
    id: model.id,
    name: model.name,
    context: model.contextWindow,
    output: model.maxTokens,
    images: model.input.includes("image"),
    levels: levels(model, provider),
    price: [model.cost.input, model.cost.cacheRead, model.cost.output],
  }));
}
const target = new URL("../vibe/core/accounts/models.json", import.meta.url);
writeFileSync(target, `${JSON.stringify(output, null, 1)}\n`);
