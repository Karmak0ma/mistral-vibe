# Other model providers

Vibe can use models of Anthropic, OpenAI and GitHub Copilot beside those of Mistral:
with a subscription or with an API key. Run `/login`, choose an account, and pick one of its
models in `/model`. The conversation goes on when you change the model.

| `/login ...` | What pays | Models are named |
|---|---|---|
| `mistral` | Your Mistral account | as before |
| `claude` | Your Claude plan, through Claude Code | `claude-code/...` |
| `chatgpt` | Your ChatGPT plan | `chatgpt/...` |
| `copilot` | Your GitHub Copilot plan | `copilot/...` |
| `anthropic` | An Anthropic API key | `anthropic/...` |
| `openai` | An OpenAI API key | `openai/...` |

`/logout ...` removes an account and its models. Only the models of your accounts are in
`/model`.

`/login` works in an open session, so the very first start of Vibe still asks for a
Mistral account.

Each start of Vibe asks your plans in the background which models they have, and adds
new ones to `/model` a few seconds later. It takes none away, so that a session does not
lose its model; `/login ...` again makes the list anew. A ChatGPT plan is only asked while
its token still works, for renewing it is left to the next request to a model.

If `~/.vibe/accounts.json` is damaged, Vibe starts without these accounts and does not
write to the file, so that no account in it is lost. Repair it, or move it away and sign
in again.

## Claude subscription

Anthropic lets a plan be used through its own program, so Vibe asks the models through
the [Claude Code](https://code.claude.com/docs) on your computer. Install it, sign in
once in a terminal, then add it to Vibe:

```sh
npm install -g @anthropic-ai/claude-code
claude auth login
```

and `/login claude` in Vibe. Run that again after your plan changes.

- Claude Code keeps the login. Vibe does not read it.
- Claude Code does not work on your files. It gets the conversation, passes one request
  to the model and ends. Vibe runs the tools and asks for approval as always.
- Vibe names itself to Anthropic. Each request takes up to about a second more than with
  a key, and longer in a conversation with hundreds of tool calls.
- Usage counts against your plan. When Anthropic charges an answer to usage credits
  instead, Vibe stops with an error, so that the agent does not go on spending. Set
  `VIBE_CLAUDE_CODE_ALLOW_USAGE_CREDITS=1` to allow it.
- `ANTHROPIC_API_KEY` is not passed on to Claude Code. Variables that send its requests
  elsewhere, such as `ANTHROPIC_BASE_URL`, are refused.
- Claude Code gets your proxy settings, with this computer added to `NO_PROXY`: it reaches
  Vibe there, and a proxy must not see that.
- `VIBE_CLAUDE_CODE_COMMAND` names another program than `claude`.

Anthropic has announced, and then postponed, that use of this kind will be billed apart
from the plan: see
[its help page](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan).

## ChatGPT subscription

`/login chatgpt` opens OpenAI's page. Sign in there and allow Vibe to use your plan. On
a computer without a browser, open the address elsewhere and paste the one it ends on.
This is OpenAI's
[Sign in with ChatGPT](https://developers.openai.com/siwc/token-sharing-open-source)
for open-source programs. The tokens are in `~/.vibe/accounts.json`, which only you can
read.

## GitHub Copilot subscription

`/login copilot` shows a code and opens GitHub's page, where you type it. For GitHub
Enterprise, add its address: `/login copilot company.ghe.com`. Copilot's Claude, GPT,
Gemini, Grok and MAI models are then in `/model`, as far as your plan has them. The
tokens are in `~/.vibe/accounts.json`.

**Know this before you use it.** GitHub does not let a program like this one ask the
models directly, so Vibe signs in and sends its requests as Copilot Chat in VS Code, as
[pi](https://github.com/earendil-works/pi) does. GitHub's page therefore names that
program and not Vibe. GitHub can stop this at any time, or act against an account that
uses it.

- Some models are off until you accept their terms, which in VS Code is a button. A
  sign-in switches them on, for your GitHub account and not only for Vibe.
- `/login copilot` again also switches on models that came later: the background check
  does not accept terms for you. A model that Copilot offers but Vibe does not know yet
  is left out.
- What you ask counts against your Copilot plan.

## API keys

- `/login anthropic` or `/login openai` asks for the key. It goes to the system keyring,
  or to `~/.vibe/.env` if there is none.
- `/login anthropic !op read 'op://private/anthropic/key'` uses a command that prints
  the key. Vibe keeps the command and not the key, and runs it again when the provider
  refuses the key.
- A key in `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` where you start Vibe is enough. No
  `/login` is needed.

## Your own settings

An account adds `[[providers]]` and `[[models]]` below your own configuration, so an
entry of yours with the same name or alias wins, field by field:

```toml
[[models]]
alias = "claude-code/claude-opus-5-5"
name = "claude-opus-5-5"
provider = "claude-code"
auto_compact_threshold = 400000
```

The facts of the models (window, thinking levels, prices) are in
`vibe/core/accounts/models.json`. `scripts/update-account-models.mjs` makes it from the
list of [pi](https://github.com/earendil-works/pi).
