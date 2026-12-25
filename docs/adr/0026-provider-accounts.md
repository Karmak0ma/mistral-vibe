# 0026 Accounts of Other Model Providers

Status: accepted (fork). Date: 2026-12-24.

## Context

Vibe could already speak to Anthropic and OpenAI, but a user had to write providers and
models by hand and could not use a subscription.

## Decision

- **Only ways the provider offers to other programs, except for Copilot.** Claude plans go through the
  unmodified Claude Code, as Anthropic asks
  (<https://code.claude.com/docs/en/legal-and-compliance>). ChatGPT plans go through
  "Sign in with ChatGPT". There Vibe names itself. Copying the client ID or the headers
  of a vendor's own program would be simpler and is what several programs do, but it
  can cost the user the account.
- **Copilot is the exception, by the owner's decision** (2026-12-24). It uses the client
  ID and headers of Copilot Chat in VS Code, exactly as pi does. The other ways: the
  Copilot SDK is an agent of its own; OpenCode calls the models under its own name, but
  by an agreement with GitHub; an OAuth app of our own may or may not be let in, and only
  third parties say that it is. The owner preferred what is proven and takes the risk.
  `_copilot.py` keeps to pi's requests. To change to a name of our own later, change the
  client ID, `COPILOT_HEADERS`, and drop the token exchange.
- **Sealed thinking goes back only to the model it came from.** Another model or account
  refuses the whole request, which would end a conversation at a change of model. Each
  reasoning part records its provider and model for this.
- **Thinking is left out once what came before it has changed.** Newer Claude models bind
  each thinking block to the system prompt, the tools and the messages sent before it
  (<https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks>),
  and refuse the request when these are others, as after an edit by an extension. The
  Anthropic API can be asked to drop such blocks. Claude Code, Bedrock and Vertex cannot
  be from here, so each block keeps a digest of what was sent before it (`vibe_prefix`,
  never sent), and is only sent after the same again. Dropping everything after an edit
  would be simpler, but would also lose the thinking made since, which is valid. A block
  from before the digest was kept is sent as it is.
- **Claude Code is a transport, not an agent.** `ClaudeCodeClient` takes the place of the
  HTTP client under the Anthropic adapter. It returns the provider's own stream, so
  parsing, retries, usage and cancelling are the same code as for a key. It is a port of
  [pi-claude-code](https://github.com/earendil-works/pi-claude-code) (MIT). One process
  per request: keeping one only helps after an answer without a tool call, which is once
  a turn, and the start costs less than a second.
- **Vibe's conversation wins.** Claude Code gets the whole conversation, but adds
  reminders to it and drops thinking it cannot place. The relay puts Vibe's messages back
  and refuses a request with another number of user messages, which a new version of
  Claude Code could cause. User messages in a row are one message, as Claude Code itself
  makes them. A text that starts with a slash gets there without it, or Claude Code would
  run it as a command; the model gets the real one.
- **Accounts are a configuration layer** just above the defaults (`AccountsLayer`), read
  from `accounts.json`. Everything that works with models needs no other source, and the
  user's own entries win.
- **Keys stay where Vibe keeps keys**: `setup/store-credential`, the keyring and `.env`.
  `accounts.json` holds secrets only for ChatGPT and Copilot.
- **`/login` and `/logout` are a built-in extension** (ADR 0025) for their dialogs. Only
  the Mistral sign-in and the masked key prompt stay in the terminal client, which the
  command's `then` asks for.

## Consequences

- A change of Claude Code's protocol can break its models until Vibe follows. The error
  names Claude Code. `VIBE_TEST_CLAUDE_CODE=1` runs the tests against the installed one.
- Claude Code tells the model the date before the first reply. At midnight, and after its
  update, the earlier thinking of a conversation is therefore left out once.
- The model facts age. A newer model works with cautious assumptions until
  `models.json` is made again.
- GitHub can end the Copilot sign-in without notice. When it does, look at what pi did.
