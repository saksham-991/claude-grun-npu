# claude-grun-npu

The official Claude Code CLI, running natively on Termux, connected to a local
LLM on the Qualcomm Hexagon NPU.

No root, no proot, no chroot, no sign-in. The native arm64 binary is executed by
[glibc-runner](https://github.com/termux/glibc-packages) (`grun`), so glibc
binaries work on Termux's bionic libc, and a small local shim translates the
Anthropic Messages API to any OpenAI-compatible model server.

## Verified environment

| Item | Value |
| --- | --- |
| Device | Xiaomi Pad 7 (2410CRP4CG, SM7675, Hexagon v73) |
| OS | Android 16, crDroid 12.2 |
| Shell | Termux (F-Droid), unprivileged user, no root |
| Claude Code | 2.1.337, native `linux-arm64` binary via `grun` |
| Model server | llama.cpp b12905, LFM3-1.7B-Frontier Q8_0 on HTP0 |
| Model speed | about 620 t/s prefill, about 26 t/s decode |
| Engine RAM | about 2471 MB at 16K context |
| Tool calling | verified: file written by `Write`, executed by `Bash` |

## How it works

```
Claude Code (native arm64 binary, executed by grun)
      |  Anthropic Messages API
      v
anthropic_shim.py  :8095   (tool protocol, JSON repair, 16K budget, handoff)
      |  OpenAI chat completions
      v
llama-server :8090 on the Hexagon NPU (LFM3-1.7B-Frontier Q8_0)
```

The shim exists because Claude Code speaks the Anthropic API and a local
llama.cpp server speaks the OpenAI API. It also compensates for the limits of a
1.7B model: a compact text tool protocol instead of a large JSON schema,
tolerant parsing with JSON repair, and validation that rejects truncated
arguments before they are executed.

## Requirements

- Termux from F-Droid on an arm64 Android device
- Internet for the one-time download (Claude Code binary, about 393 MB)
- A local OpenAI-compatible LLM server. For the NPU stack:
  https://github.com/saksham-991/hexagon-v73-npu-llm
- `glibc-runner`, `curl`, `python` (the installer adds them)

## Install

```bash
pkg update -y && pkg install -y git curl python
git clone https://github.com/saksham-991/claude-grun-npu "$HOME/claude-grun-npu"
cd "$HOME/claude-grun-npu"
bash scripts/install.sh
```

The installer downloads the official native binary from the npm registry,
extracts it to `~/claude-grun/native`, installs the shim, and puts the
`claude-grun` launcher in `$PREFIX/bin`.

## Start the model server

With the NPU stack (non-root):

```bash
D="$HOME/npu-runtime"
nohup "$D/scripts/start-ui.sh"  >"$D/ui.log"     2>&1 </dev/null &
nohup "$D/scripts/start-npu.sh" >"$D/server.log" 2>&1 </dev/null &
sleep 8
curl http://127.0.0.1:8090/health
```

Any other OpenAI-compatible server works as well:

```bash
SHIM_UPSTREAM=http://127.0.0.1:1234 claude-grun
```

## Usage

Interactive session:

```bash
claude-grun
```

Non-interactive mission:

```bash
mkdir -p ~/mission && cd ~/mission
printf '%s' "Create hello.py containing print('hello from NPU') using Write, then run it with Bash and report the output." \
  | claude-grun -p --dangerously-skip-permissions
```

The gateway advertises `LFM3-1.7B-Frontier-tuned` (default),
`lfm3-1.7b-frontier-q8_0` and `local`; all three select the same local model.
Select one with `/model` or `--model`.

## Configuration

Launcher variables (`bin/claude-grun`):

| Variable | Default | Meaning |
| --- | --- | --- |
| `CLAUDE_GRUN_DIR` | `~/claude-grun` | install and handoff location |
| `SHIM_PORT` | `8095` | shim listen port |
| `ANTHROPIC_BASE_URL` | `http://127.0.0.1:$SHIM_PORT` | API endpoint used by Claude Code |
| `ANTHROPIC_API_KEY` | `dummy` | no sign-in; any value |
| `ANTHROPIC_MODEL` | `LFM3-1.7B-Frontier-tuned` | model ID sent to the gateway |
| `CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT` | `1` | hide the unknown-model warning and disable Claude Code's own compaction; the shim compacts instead |
| `CLAUDE_CODE_MAX_OUTPUT_TOKENS` | `2048` | output cap |
| `SHIM_HANDOFF` | `$CLAUDE_GRUN_DIR/handoff/state-handoff.md` | single handoff file |

Shim variables (`shim/anthropic_shim.py`):

| Variable | Default | Meaning |
| --- | --- | --- |
| `SHIM_UPSTREAM` | `http://127.0.0.1:8090` | OpenAI-compatible model server |
| `SHIM_CTX` | `16384` | context window used for budgeting |
| `SHIM_PROMPT_BUDGET` | `12000` | input token budget before compaction |
| `SHIM_MAX_OUT` | `2048` | max generated tokens per turn |
| `SHIM_TOOLS` | `Bash,Read,Write,Edit,Glob,Grep` | tools forwarded to the model |
| `SHIM_MODEL_NAME` | `LFM3-1.7B-Frontier-tuned` | first ID in the model list |
| `SHIM_RESUME` | `1` | inject the handoff into a fresh session in the same directory |
| `SHIM_MAX_SYSTEM` | `700` | system prompt characters kept |
| `SHIM_DEBUG` | unset | log raw requests and model output to `wire.log` |
| `CLAUDE_VERSION` | `2.1.337` | native binary version to download |

## Context management and handoff

The local window is 16K. Rather than failing at the limit:

- The shim keeps a fixed token reserve and compacts before the wall.
- Old context is summarized by the local model into one file,
  `~/claude-grun/handoff/state-handoff.md`, which is **overwritten** on every
  compaction. There is never a second handoff file.
- The summary keeps every number verbatim, every conclusion with a status, and
  exact paths, commands and errors. A verbatim guard re-appends any number,
  path, URL or hash from the dropped transcript that the summarizer lost.
- If summarization fails, a truncated fallback is written instead of losing
  the session.
- A new session in the same working directory receives the handoff once and
  continues where the previous one stopped.

See [docs/HANDOFF.md](docs/HANDOFF.md) for details.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `grun: command not found` | `pkg install glibc-runner` |
| `claude-grun: Claude Code is not installed at ...` | run `bash scripts/install.sh` |
| Connection refused on `:8095` | the launcher starts the shim; or run `python3 ~/claude-grun/shim/anthropic_shim.py` |
| Connection refused on `:8090` | start the model server first |
| Model "isn't recognized" warning | already hidden by `CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT=1`; update `claude-grun` if it reappears |
| First prompt sends only one word (`are`) | Claude Code's prompt suggestion is submitted by the Enter that confirms the trust dialog; the shim detects the truncated word and asks you to resend instead of acting |
| Model answers with tool-call text instead of acting | the shim retries malformed calls twice; make the prompt explicit |
| Reset resumed state | `rm ~/claude-grun/handoff/state-handoff.md` |

## Limitations

- The local model is 1.7B. It handles single focused steps reliably and
  long multi-step plans only with supervision; complex missions may need
  retries.
- DuckDuckGo and Bing can be blocked from some networks; web search is not
  part of this CLI.
- Diffusion sampling for DiffuCoder is not used; the model runs as a normal
  causal chat model.

## Uninstall

```bash
bash scripts/uninstall.sh
```

## License

MIT.
