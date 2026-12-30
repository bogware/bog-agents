# Local models: LM Studio, llama.cpp, vLLM and Ollama

Two providers run models on your own hardware:

| Provider | Use it for | Model spec |
|---|---|---|
| `ollama` | An Ollama daemon. Bundled, nothing to configure. | `ollama:qwen3-coder:30b` |
| `local` | Any server that speaks the OpenAI chat API: LM Studio, the llama.cpp server, vLLM, and others. | `local:<model-id>` or `local:auto` |

## The `local` provider

```bash
# LM Studio, llama.cpp and vLLM on their default ports are found on their own
bog-agents -M local:auto

# or say where the server is
export BOG_AGENTS_LOCAL_BASE_URL=http://127.0.0.1:1234/v1
bog-agents -M local:qwen2.5-coder-14b
```

`local:auto` uses the first model the server lists. Name the model when the
server offers more than one.

With no base URL configured, `local` tries these addresses in order and uses
the first that lists a model:

| Runtime | Default address |
|---|---|
| LM Studio | `http://127.0.0.1:1234/v1` |
| llama.cpp server | `http://127.0.0.1:8080/v1` |
| vLLM | `http://127.0.0.1:8000/v1` |

To make it permanent, put the address in `~/.bog-agents/config.toml`:

```toml
[models]
default = "local:auto"

[models.providers.local]
base_url = "http://127.0.0.1:1234/v1"
```

No API key is needed. If your server was started with one, name the
environment variable that holds it:

```toml
[models.providers.local]
base_url = "http://10.0.0.7:8000/v1"
api_key_env = "MY_SERVER_KEY"
```

### More than one server

Any provider block marked `openai_compatible` gets the same treatment, under
its own name:

```toml
[models.providers.lmstudio]
openai_compatible = true
base_url = "http://127.0.0.1:1234/v1"

[models.providers.rig]
openai_compatible = true
base_url = "http://10.0.0.7:8000/v1"
api_key_env = "RIG_API_KEY"
```

```bash
bog-agents -M lmstudio:qwen2.5-coder-14b
bog-agents -M rig:Qwen/Qwen2.5-Coder-32B-Instruct
```

Models from every configured server appear in the `/model` picker.

## Context windows

A local runtime serves the context it was told to allocate, which is usually
far less than the model supports, and it silently drops the start of a prompt
that does not fit. That start is the system prompt and the tool instructions,
so the model misbehaves with no error anywhere.

bog-agents asks the server what it is serving and fits itself to that:

| Runtime | Where the served window is read from |
|---|---|
| Ollama | `/api/show`: the request's `num_ctx`, then the Modelfile's, then the server default |
| vLLM | `max_model_len` on `/v1/models` |
| LM Studio | `loaded_context_length` on `/api/v0/models` (only once the model is loaded) |
| llama.cpp | `default_generation_settings.n_ctx` on `/props` |

At 32K tokens or less it switches to the lean harness profile (fewer tools, a
shorter prompt) and caps injected instruction files at a quarter of the
window. A non-quiet headless run prints what it did:

```text
Context window is 16,384 tokens: using the lean harness profile (fewer tools, shorter prompt).
Project instruction files are capped at 4,096 tokens (25% of the window).
```

If the server does not report a window, nothing is adjusted. Set it yourself:

```toml
[models.providers.local.profile]
max_input_tokens = 32768
```

A configured value smaller than what the server serves is kept. A larger one
cannot be honoured and is lowered to the served window with a warning.

Give the model more room on the runtime side: `num_ctx` for Ollama, the
context length in LM Studio's load settings, `-c` / `--ctx-size` for the
llama.cpp server, `--max-model-len` for vLLM. For agent work, 32K is a
comfortable minimum and 16K is workable with the lean profile.

## Tool calling

The agent only works with models and servers that return tool calls.

- **Ollama**: the model's template must support tools. The Ollama library
  page for a model lists `tools` when it does.
- **llama.cpp server**: start it with `--jinja` so the model's chat template,
  tool calls included, is applied.
- **vLLM**: start it with `--enable-auto-tool-choice` and the
  `--tool-call-parser` that matches the model family.
- **LM Studio**: use a model marked as supporting tool use.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `No local model server found` | Nothing answered on the default ports and no base URL is configured. Start the server or set `BOG_AGENTS_LOCAL_BASE_URL`. |
| `The server at ... did not answer` | The configured address is wrong or the server is down. |
| `The server at ... lists no model` | The server is up with nothing loaded. Load a model, or name one. |
| The model ignores instructions or emits tool calls as text | The prompt was truncated, or the server is not applying the tool template. Check the context window and the tool-calling flags above. |
