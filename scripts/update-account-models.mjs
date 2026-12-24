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
// Vibe's name of a provider, where it is not that of pi.
const NAMES = { "github-copilot": "copilot" };
// Copilot has one address and three APIs; each model answers on one of them.
const COPILOT_APIS = {
  "anthropic-messages": "messages",
  "openai-responses": "responses",
  "openai-completions": "chat",
};

function levels(model) {
  if (!model.reasoning) return ["off"];
  const map = model.thinkingLevelMap ?? {};
  return LEVELS.filter((level) => {
    // Anthropic has no such level.
    if (model.api === "anthropic-messages" && level === "minimal") return false;
    const offered = map[level];
    // pi sends "low" for it on some models of Copilot: the same level twice.
    if (level === "minimal" && offered === "low") return false;
    return ["xhigh", "max"].includes(level) ? !!offered : offered !== null;
  });
}

const output = {};
for (const provider of ["anthropic", "openai", "github-copilot"]) {
  output[NAMES[provider] ?? provider] = getBuiltinModels(provider).map((model) => ({
    id: model.id,
    name: model.name,
    ...(provider === "github-copilot" && { api: COPILOT_APIS[model.api] }),
    context: model.contextWindow,
    output: model.maxTokens,
    images: model.input.includes("image"),
    levels: levels(model),
    price: [model.cost.input, model.cost.cacheRead, model.cost.output],
  }));
}
const target = new URL("../vibe/core/accounts/models.json", import.meta.url);
writeFileSync(target, `${JSON.stringify(output, null, 1)}\n`);
