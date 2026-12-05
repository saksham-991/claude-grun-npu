# claude-grun-npu

Official Claude Code CLI running natively on Termux (Android) via
glibc-runner, connected to a local LLM on the Qualcomm Hexagon NPU through a
small Anthropic-to-OpenAI shim. No root, no proot, no chroot, no sign-in.

Tested on a Xiaomi Pad 7 (Snapdragon 7+ Gen 3, Hexagon v73, Android 16,
Termux as an unprivileged user) with Claude Code 2.1.337 and
LFM3-1.7B-Frontier Q8_0 on HTP0.

## What it does

- Runs the official Claude Code arm64 binary with `grun` (glibc-runner), so
  glibc binaries work on Termux's bionic libc without a container.
- Speaks the Anthropic Messages API locally through `shim/anthropic_shim.py`,
  which translates to any OpenAI-compatible server (default
  `http://127.0.0.1:8090`).
- Emulates tool calling in the shim with a compact text protocol and tolerant
  parsing, because a 1.7B model emits slightly malformed JSON.
- Keeps a 16K context usable: it trims history, keeps every number and
  conclusion in a lossless summary, and overwrites a single handoff file
  (`~/claude-grun/handoff/state-handoff.md`) so a new session resumes where
  the last one stopped.
- Forwards only the essential tools (Bash, Read, Write, Edit, Glob, Grep) to
  keep the schema small.

## Requirements

- Termux (F-Droid build), arm64 Android device
- Internet for the one-time download
- A local OpenAI-compatible LLM server. For the NPU stack:
  https://github.com/saksham-991/hexagon-v73-npu-llm

## Install

```bash
pkg update -y && pkg install -y git curl python
git clone https://github.com/saksham-991/claude-grun-npu "$HOME/claude-grun-npu"
cd "$HOME/claude-grun-npu"
bash scripts/install.sh
```

## Start the local model

Using the NPU stack (non-root):

```bash
D="$HOME/npu-runtime"
nohup "$D/scripts/start-ui.sh"  >"$D/ui.log"     2>&1 </dev/null &
nohup "$D/scripts/start-npu.sh" >"$D/server.log" 2>&1 </dev/null &
sleep 8
curl http://127.0.0.1:8090/health
```

Any other OpenAI-compatible server works too:

```bash
SHIM_UPSTREAM=http://127.0.0.1:1234 claude-grun
```

## Use

Interactive:

```bash
claude-grun
```

Non-interactive mission (the model really runs tools):

```bash
mkdir -p ~/mission && cd ~/mission
printf '%s' "Create hello.py containing print('hello from NPU') using Write, then run it with Bash and report the output." \
  | claude-grun -p --dangerously-skip-permissions
```

Pass `--model local` if the CLI asks for a model name.

## How it fits together

```
Claude Code (native arm64 binary, run by grun)
      |  Anthropic Messages API
      v
anthropic_shim.py  :8095   (tool protocol, JSON repair, 16K budget, handoff)
      |  OpenAI chat completions
      v
llama-server :8090 on Hexagon NPU (LFM3-1.7B-Frontier Q8_0)
```

Measured on the tablet: prefill about 620 t/s, decode about 26 t/s on the
NPU; the CLI and shim add only CPU-side overhead.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `SHIM_UPSTREAM` | `http://127.0.0.1:8090` | OpenAI-compatible model server |
| `SHIM_PORT` | `8095` | shim listen port |
| `SHIM_PROMPT_BUDGET` | `12000` | input token budget inside the 16K window |
| `SHIM_MAX_OUT` | `1024` | max generated tokens per turn |
| `SHIM_TOOLS` | `Bash,Read,Write,Edit,Glob,Grep` | tools exposed to the model |
| `SHIM_HANDOFF` | `~/claude-grun/handoff/state-handoff.md` | single handoff file |
| `SHIM_RESUME` | `1` | inject the handoff into a fresh session in the same directory |
| `CLAUDE_VERSION` | `2.1.337` | native binary version to download |

## Troubleshooting

- `claude-grun: grun: command not found`: `pkg install glibc-runner`.
- `Connection refused` on :8095: the shim is not running; the launcher starts
  it, or run `python3 ~/claude-grun/shim/anthropic_shim.py`.
- `Connection refused` on :8090: start the model server first.
- Model answers with tool-call text instead of acting: retry with a more
  explicit prompt; the shim already retries malformed calls twice.
- Reset the resumed state: `rm ~/claude-grun/handoff/state-handoff.md`.

## Uninstall

```bash
bash scripts/uninstall.sh
```

MIT licensed.
