#!/usr/bin/env python3
"""Anthropic Messages API -> local llama-server (OpenAI) shim for Claude Code.

Tool calling is emulated in the shim (text protocol + tolerant parsing)
because llama-server's strict JSON tool parser rejects a small model's
slightly-malformed arguments. The shim:
- forwards only an allowlisted, tiny tool set,
- translates messages (text, tool_use, tool_result) both ways,
- repairs common JSON mistakes (raw newlines, trailing commas, fences),
- streams Anthropic SSE events,
- keeps the prompt inside the 16K local context.
No sign-in: Claude Code only needs ANTHROPIC_BASE_URL and a dummy key.
"""
import http.server
import json
import os
import re
import time
import urllib.request
import uuid

UP = os.environ.get("SHIM_UPSTREAM", "http://127.0.0.1:8090")
PORT = int(os.environ.get("SHIM_PORT", "8095"))
CTX_TOKENS = int(os.environ.get("SHIM_CTX", "16384"))
PROMPT_BUDGET = int(os.environ.get("SHIM_PROMPT_BUDGET", "12000"))
MAX_OUT = int(os.environ.get("SHIM_MAX_OUT", "2048"))
ALLOW = [t for t in (os.environ.get("SHIM_TOOLS") or
                    "Bash,Read,Write,Edit,Glob,Grep").split(",") if t]

TOOL_PROTOCOL = """
You are a coding agent on an Android tablet. Before acting, think in the
4-stage protocol inside  thinking...</think> that you were trained on:
[1. CONTEXT AUDIT] known facts vs unknowns, relevant files/evidence.
[2. DAG DECOMPOSITION] the ordered steps needed.
[3. CONSTRAINT CHECK] verify every path, tool name and parameter before use.
[4. PRECISION EXECUTION] the exact tool call, or the final grounded answer.
To use a tool reply with ONLY:
<tool>TOOL_NAME</tool>
<args>{"key": "value"}</args>
Tools:
%s
Rules: one tool call per reply; valid JSON on one line; never ask questions;
your first reply must be a tool call unless the task is already answered;
after a tool result either call another tool or give the final answer.
Example (write a file):
<tool>Write</tool>
<args>{"file_path": "/data/data/com.termux/files/home/x.py", "content": "print(1)"}</args>
"""


def strip_reminders(text):
    return re.sub(r"<system-reminder>[\s\S]*?</system-reminder>", "", text or "").strip()


_ctx_checked = [False]


def effective_budget():
    """Never outgrow the engine's real context: read n_ctx from /props once."""
    global PROMPT_BUDGET, CTX_TOKENS
    if not _ctx_checked[0]:
        _ctx_checked[0] = True
        try:
            with urllib.request.urlopen(UP + "/props", timeout=3) as r:
                n = int(json.loads(r.read()).get("n_ctx") or 0)
            if n:
                CTX_TOKENS = n
                PROMPT_BUDGET = min(PROMPT_BUDGET, max(1500, n - 2500))
        except Exception:
            pass
    return PROMPT_BUDGET


def est_tokens(text):
    return max(1, len(text or "") // 3)


def cut(text, chars):
    text = text or ""
    if len(text) <= chars:
        return text
    # Keep the tail as well: agents put the actual task at the end of long
    # environment blobs, and losing it makes the model answer the blob.
    head = max(400, chars // 4)
    tail = max(400, chars - head)
    return text[:head] + "\n[...middle truncated...]\n" + text[-tail:]


def blocks_text(c):
    if isinstance(c, str):
        return c
    out = []
    for b in c or []:
        if b.get("type") == "text":
            out.append(b.get("text", ""))
        elif b.get("type") == "image":
            out.append("[image omitted: local model has no vision]")
    return "\n".join(out)


def tool_result_text(c):
    if isinstance(c, str):
        return c
    out = []
    for b in c or []:
        if b.get("type") == "text":
            out.append(b.get("text", ""))
        elif b.get("type") == "image":
            out.append("[image omitted]")
        else:
            out.append(json.dumps(b)[:300])
    return "\n".join(out) or "(no output)"


def tool_spec(tools):
    lines = []
    for t in tools:
        if t.get("name") not in ALLOW:
            continue
        props = (t.get("input_schema") or {}).get("properties") or {}
        req = (t.get("input_schema") or {}).get("required") or []
        args = ", ".join(p + ("!" if p in req else "") for p in props) or "none"
        lines.append("- %s(%s): %s" % (t["name"], args, cut(t.get("description", ""), 160)))
    lines.append("- WebSearch(query!): search the live web; the server runs it "
                 "and returns the results to you.")
    return "\n".join(lines)


ACK = re.compile(r"^\s*(ok(ay)?|k|thanks|thx|ty|cool|nice|got it|sure|yes|no|"
                 r"lol|great|perfect|continue|go on)[\s.!?]*$", re.I)


def last_user_text(body):
    for m in reversed(body.get("messages") or []):
        if m.get("role") == "user":
            c = m.get("content")
            return c if isinstance(c, str) else blocks_text(c)
    return ""


def to_openai(body):
    msgs = []
    # Claude Code ships a huge agent prompt with full tool docs; a 1.7B model
    # drowns in it. Keep a short instruction, then our own compact protocol.
    sys_text = strip_reminders(blocks_text(body.get("system")))
    sys_text = cut(sys_text, int(os.environ.get("SHIM_MAX_SYSTEM", "700")))
    # Resume a previous session: inject the handoff once into a fresh conversation.
    conv = json.dumps(body.get("messages", []))
    wd = workdir_of(body)
    if (os.environ.get("SHIM_RESUME", "1") == "1" and not _injected[0]
            and HANDOFF_MARK not in conv and len(body.get("messages", [])) <= 3
            and os.path.isfile(HANDOFF) and wd and handoff_workdir() == wd):
        try:
            with open(HANDOFF) as f:
                hand = f.read()
            sys_text += ("\nRESUME CONTEXT (state-handoff.md from the previous session):\n"
                         + cut(hand, 2500))
            _injected[0] = True
        except Exception:
            pass
    tools = body.get("tools") or []
    last_clean = strip_reminders(last_user_text(body)).strip()
    # Claude Code's prompt suggestion can be submitted as its first word only
    # (e.g. "are") when Enter both confirms the trust dialog and the input box.
    truncated = (last_clean.lower().strip("?.! ") in
                 {"are", "is", "can", "could", "what", "why", "how", "do", "does",
                  "did", "where", "when", "who", "will", "should", "would"}
                 and len(last_clean.split()) == 1
                 and not any(m.get("role") == "assistant" for m in body.get("messages") or []))
    if truncated:
        sys_text += ("\nThe user's message is only one word and was cut off. "
                     "Ask them to resend the full request. Do not use tools.")
        return shrink({"messages": [{"role": "system", "content": sys_text}] +
                       [{"role": "user", "content": "Please resend your full request."}],
                       "max_tokens": 64, "temperature": 0.2, "stream": False}, workdir_of(body)), False
    ack = bool(ACK.match(last_clean))
    # A bare "ok" is not a task: no tools at all, so the model cannot start
    # exploring directories on its own.
    spec = "" if ack else tool_spec(tools)
    if ack:
        sys_text += "\nThe user only acknowledged. Reply in one short sentence. Do not use tools."
    elif spec:
        sys_text = (sys_text + "\n" + TOOL_PROTOCOL % spec).strip()
    if sys_text:
        msgs.append({"role": "system", "content": sys_text})
    for m in body.get("messages", []):
        role, c = m.get("role"), m.get("content")
        if role == "system":
            # Mid-conversation environment blobs: keep only a short head.
            msgs.append({"role": "system", "content": cut(strip_reminders(blocks_text(c)), 400)})
            continue
        if role == "assistant":
            parts = []
            if isinstance(c, str):
                parts.append(c)
            else:
                for b in c or []:
                    if b.get("type") == "text":
                        parts.append(b.get("text", ""))
                    elif b.get("type") == "tool_use":
                        parts.append("<tool>%s</tool>\n<args>%s</args>" % (
                            b.get("name", ""), json.dumps(b.get("input") or {})))
            txt = "\n".join(p for p in parts if p)
            if txt:
                msgs.append({"role": "assistant", "content": txt})
        elif role == "user":
            if isinstance(c, str):
                msgs.append({"role": "user", "content": strip_reminders(c)})
                continue
            plain = []
            for b in c or []:
                if b.get("type") == "tool_result":
                    plain.append("TOOL RESULT:\n" + tool_result_text(b.get("content"))[:3000])
                elif b.get("type") == "text":
                    plain.append(b.get("text", ""))
                elif b.get("type") == "image":
                    plain.append("[image omitted: local model has no vision]")
            if plain:
                msgs.append({"role": "user", "content": strip_reminders("\n".join(plain))})
        else:
            msgs.append({"role": role, "content": blocks_text(c)})
    req = {
        "messages": msgs,
        "max_tokens": min(int(body.get("max_tokens") or MAX_OUT), MAX_OUT),
        "temperature": body.get("temperature", 0.4),
        "stream": False,
    }
    return shrink(req, workdir_of(body)), spec != ""


def _repair_json(s):
    s = s.strip()
    s = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", s).strip()
    m = re.search(r"\{[\s\S]*\}", s)
    if m:
        s = m.group(0)
    try:
        return json.loads(s)
    except Exception:
        pass
    fixed, in_str, esc = [], False, False
    for ch in s:
        if in_str:
            if esc:
                fixed.append(ch)
                esc = False
            elif ch == "\\":
                fixed.append(ch)
                esc = True
            elif ch == '"':
                fixed.append(ch)
                in_str = False
            elif ch == "\n":
                fixed.append("\\n")
            elif ch == "\t":
                fixed.append("\\t")
            elif ch == "\r":
                fixed.append("\\r")
            else:
                fixed.append(ch)
        else:
            if ch == '"':
                in_str = True
            fixed.append(ch)
    s2 = "".join(fixed)
    s2 = re.sub(r",\s*([}\]])", r"\1", s2)
    try:
        return json.loads(s2)
    except Exception:
        return None


def _kwargs(s):
    out = {}
    for m in re.finditer(r"(\w+)\s*=\s*(\"([^\"]*)\"|'([^']*)'|([^,)]+))", s):
        v = m.group(3) if m.group(3) is not None else (
            m.group(4) if m.group(4) is not None else (m.group(5) or "").strip())
        try:
            v = json.loads(v)
        except Exception:
            pass
        # Small models drop the leading slash: data/data/... -> /data/data/...
        if isinstance(v, str) and "path" in m.group(1).lower() and re.match(r"^(data|system|sdcard|vendor|storage)/", v):
            v = "/" + v
        out[m.group(1)] = v
    return out



def _web_search(q):
    """Use the local NPU search stack when it is installed."""
    app = os.path.expanduser(os.environ.get("SHIM_SEARCH_APP_DIR", "~/npu-runtime/app"))
    if app not in sys.path:
        sys.path.insert(0, app)
    from search import ddg_search
    return ddg_search(q, n=6)


def _render_results(results):
    if not results:
        return "(no results)"
    out, used = [], 0
    for i, r in enumerate(results):
        p = "[%d] %s\n%s\n%s" % (i + 1, r.get("title", ""), r.get("url", ""),
                                  (r.get("snippet") or "")[:200])
        if r.get("content"):
            p += "\n" + r["content"][:300]
        out.append(p)
        used += len(p)
        if used > 2200:
            break
    return "\n\n".join(out)


_BAD_PREFIX = ("/src", "/work", "/root", "/home/", "/opt", "/usr", "/etc",
               "/var", "/tmp/", "/bin", "/sbin")


def _cwd_of(body):
    m = re.search(r"Primary working directory:\s*(\S+)", json.dumps(body))
    return m.group(1) if m else os.path.expanduser("~")


def fix_paths(calls, body):
    """A small model invents Linux paths (/src, /work, /root). Redirect any
    non-writable path to the file the user actually named, else the cwd."""
    user = strip_reminders(last_user_text(body))
    named = re.findall(r"(/[\w./-]+\.[A-Za-z0-9]{1,6})", user)
    target = named[0] if named else _cwd_of(body)
    out = []
    for name, args in calls:
        if not isinstance(args, dict):
            out.append((name, args))
            continue
        for k, v in list(args.items()):
            if not isinstance(v, str) or "path" not in k.lower():
                continue
            p = v.strip()
            if p and not p.startswith("/"):
                p = os.path.join(_cwd_of(body), p)
            elif any(p == b or p.startswith(b) for b in _BAD_PREFIX):
                if "/" in target:  # keep the user's filename when given
                    p = target
                else:
                    p = os.path.join(target, os.path.basename(v) or "file.py")
            args[k] = p
        out.append((name, args))
    return out


REQUIRED = {"Write": ["file_path", "content"], "Edit": ["file_path", "old_string", "new_string"],
            "Read": ["file_path"], "Bash": ["command"], "Grep": ["pattern"],
            "Glob": ["pattern"]}


def valid_calls(calls):
    """A small model sometimes emits truncated args or placeholder names."""
    known = set(ALLOW) | {"WebSearch"}
    for name, args in calls:
        if name not in known:
            return False
        for k in REQUIRED.get(name, []):
            v = args.get(k)
            if not isinstance(v, str) or not v.strip():
                return False
            if v.count('"') % 2 or v.count("'") % 2 or v.rstrip().endswith("\\"):
                return False
    return True


def normalize_name(name):
    """Small models emit 'bash' or 'write_file'; Claude Code is case-sensitive."""
    low = (name or "").strip().lower()
    for t in ALLOW:
        if low == t.lower():
            return t
    alias = {"shell": "Bash", "run_shell_command": "Bash", "execute_command": "Bash",
             "write_file": "Write", "read_file": "Read", "edit_file": "Edit",
             "list_files": "Glob", "search_files": "Grep",
             "writefile": "Write", "readfile": "Read", "editfile": "Edit",
             "listfiles": "Glob", "searchfiles": "Grep", "bash": "Bash",
             "runbash": "Bash"}
    return alias.get(low, name)


def parse_tool_calls(text):
    """Return (clean_text, [(name, args_dict)]) for our protocol and common
    malformed variants a small model emits."""
    calls = []
    for m in re.finditer(r"<tool>\s*([\w.-]+)\s*</tool>\s*<args>([\s\S]*?)</args>", text):
        args = _repair_json(m.group(2))
        calls.append((m.group(1), args if isinstance(args, dict) else {"raw": m.group(2).strip()}))
    if not calls:
        # <function=Name> <parameter=k>v</parameter> ...
        for m in re.finditer(r"<function=([\w.-]+)>([\s\S]*?)(?=</function>|<function=|$)", text):
            args = {}
            for p in re.finditer(r"<parameter=(\w+)>\s*([\s\S]*?)\s*</parameter>", m.group(2)):
                v = p.group(2).strip()
                try:
                    v = json.loads(v)
                except Exception:
                    pass
                args[p.group(1)] = v
            if args:
                calls.append((m.group(1), args))
    if not calls:
        # <function=Name(key="v", other=2)
        for m in re.finditer(r"<function=([\w.-]+)\(([^)]*)\)", text):
            calls.append((m.group(1), _kwargs(m.group(2))))
    if not calls:
        # <tool_call> Name(key="v", other=2) </tool_call>
        for m in re.finditer(r"<tool_call>\s*([\w.-]+)\(([\s\S]*?)\)\s*(?:</tool_call>|$)", text):
            calls.append((m.group(1), _kwargs(m.group(2))))
    if not calls:
        # Bare Name(key="v") as the whole reply
        m = re.match(r"^\s*([A-Z]\w+)\(([\s\S]*)\)\s*$", text)
        if m:
            calls.append((m.group(1), _kwargs(m.group(2))))
    if not calls:
        # fenced JSON {"name": ..., "arguments": {...}}
        for m in re.finditer(r"\{[\s\S]*?\}", text):
            d = _repair_json(m.group(0))
            if isinstance(d, dict) and d.get("name"):
                a = d.get("arguments") or d.get("parameters") or d.get("input") or {}
                calls.append((d["name"], a if isinstance(a, dict) else {"raw": str(a)}))
                break
    clean = re.sub(r"<tool>[\s\S]*?</args>", "", text)
    clean = re.sub(r"<function=[\s\S]*", "", clean).strip()
    calls = [(normalize_name(n), a) for n, a in calls]
    return clean, calls


HANDOFF = os.path.expanduser(os.environ.get("SHIM_HANDOFF",
                                            "~/agent-sandbox/state-handoff.md"))
HANDOFF_MARK = "PREVIOUS HANDOFF"
HANDOFF_PROMPT = (
    "You are a lossless state compressor for an agent session that is being moved "
    "to a fresh context. Rewrite the transcript as terse 'key: value' lines. "
    "Keep EVERY fact: every number verbatim (versions, ports, PIDs, sizes, tokens, "
    "rates, dates, counts, hashes, thresholds), every conclusion with status "
    "DONE/FAILED/OPEN, exact paths, commands, flags, error strings, model/device "
    "names, the current work, and the next action. No prose, no repetition, never "
    "round or invent a number. Output only the lines."
)
_injected = [False]


def summarize_msgs(msgs):
    transcript = "\n".join(
        "%s: %s" % (m.get("role", "?").upper(), m.get("content") or "") for m in msgs)
    budget_chars = max(3000, (CTX_TOKENS - 1600) * 3)
    payload = {"messages": [
        {"role": "system", "content": HANDOFF_PROMPT},
        {"role": "user", "content": transcript[:budget_chars]}],
        "max_tokens": 700, "temperature": 0.1, "stream": False,
        "chat_template_kwargs": {"enable_thinking": False}}
    rq = urllib.request.Request(UP + "/v1/chat/completions", data=json.dumps(payload).encode(),
                                headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(rq, timeout=300) as r:
        ev = json.loads(r.read() or b"{}")
    return (((ev.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()


def verbatim_guard(transcript, summary):
    """A small summarizer may drop or invent numbers. Keep the summary, but
    append every numeric/path/url token from the source that it lost."""
    pat = re.compile(r"(?:https?://[^\s\"')]+|/[\w./-]{3,}|\b\d+(?:\.\d+)*\b"
                     r"|\b[0-9a-f]{7,40}\b)")
    src = list(dict.fromkeys(pat.findall(transcript)))
    have = set(pat.findall(summary))
    missing = [t for t in src if t not in have]
    if not missing:
        return summary
    extra = " ".join(missing[:120])
    return summary.rstrip() + "\nVERBATIM (present in the source, kept exactly): " + extra


def workdir_of(body):
    m = re.search(r"Primary working directory:\s*(\S+)", json.dumps(body))
    return m.group(1) if m else ""


def handoff_workdir():
    try:
        with open(HANDOFF) as f:
            m = re.search(r"^- workdir: (.+)$", f.read(), re.M)
        return m.group(1).strip() if m else ""
    except Exception:
        return ""


def write_handoff(summary, dropped, kept, fallback=False, workdir=""):
    """Overwrite the single handoff file (never append, never create another)."""
    os.makedirs(os.path.dirname(HANDOFF), exist_ok=True)
    tmp = HANDOFF + ".tmp"
    with open(tmp, "w") as f:
        f.write("# State handoff\n\n")
        f.write("- updated: %s\n- source: Claude Code shim on LFM3 (NPU)\n" % time.strftime("%F %T"))
        f.write("- workdir: %s\n" % workdir)
        f.write("- status: %s\n" % ("TRUNCATED FALLBACK (summary failed)" if fallback
                                    else "LOSSLESS SUMMARY"))
        f.write("- dropped messages: %d, kept: %d\n\n" % (dropped, kept))
        f.write("## Resume instructions\n\n")
        f.write("Read this file, then continue the work from the NEXT ACTION line. "
                "A new Claude Code session can start directly from here.\n\n")
        f.write("## State\n\n" + summary.strip() + "\n")
    os.replace(tmp, HANDOFF)


def shrink(req, workdir=""):
    msgs = req["messages"]
    for m in msgs:
        if isinstance(m.get("content"), str):
            m["content"] = cut(m["content"], 6000)

    def total():
        return sum(est_tokens(json.dumps(m)) for m in msgs)

    if total() <= effective_budget():
        return req
    sys_msgs = [m for m in msgs[:1] if m.get("role") == "system"]
    rest = msgs[len(sys_msgs):]
    # Keep the current turn (from the last user message); summarize all before.
    cut_at = len(rest) - 1
    for i in range(len(rest) - 1, -1, -1):
        if rest[i].get("role") == "user":
            cut_at = i
            break
    old, tail = rest[:cut_at], rest[cut_at:]
    if old:
        try:
            summary = summarize_msgs(old)
            fallback = not summary
        except Exception as e:
            summary = "(summary failed: %s)\n" % str(e)[:120]
            fallback = True
        if fallback:
            summary += "\n".join("DROPPED %s: %s" % (m.get("role"), cut(m.get("content") or "", 400))
                                 for m in old)
        else:
            summary = verbatim_guard("\n".join(m.get("content") or "" for m in old), summary)
        write_handoff(summary, len(old), len(tail), fallback=fallback, workdir=workdir)
        req["messages"] = sys_msgs + [
            {"role": "user", "content": HANDOFF_MARK + " (older context, compacted losslessly, "
             "full file at ~/agent-sandbox/state-handoff.md):\n" + cut(summary, 3500)}] + tail
    # Last resort: truncate the longest content, never drop a message silently.
    msgs = req["messages"]
    for _ in range(12):
        if total() <= effective_budget():
            break
        i = max(range(len(msgs)), key=lambda k: len(msgs[k].get("content") or ""))
        c = msgs[i].get("content") or ""
        if len(c) < 400:
            break
        msgs[i]["content"] = c[: len(c) // 2] + "\n[...truncated to fit the 16K window...]"
    return req


class Shim(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            # Report the real model name from the upstream server, so the CLI
            # shows "lfm3-1.7b-frontier-q8_0" instead of a generic "local".
            try:
                with urllib.request.urlopen(UP + "/v1/models", timeout=3) as r:
                    d = json.loads(r.read())
                items = d.get("data") or d.get("models") or []
                out = []
                if os.environ.get("SHIM_MODEL_NAME"):
                    out.append({"id": os.environ["SHIM_MODEL_NAME"], "object": "model",
                                "created": int(time.time()), "owned_by": "local"})
                for m in items:
                    mid = (m.get("id") or m.get("model") or m.get("name") or "local")
                    mid = os.path.basename(mid.split("\x00")[0]).replace(".gguf", "")
                    out.append({"id": mid, "object": "model",
                                "created": int(time.time()), "owned_by": "local"})
                # Always offer "local" as an alias for scripts that hardcode it.
                if not any(m["id"] == "local" for m in out):
                    out.append({"id": "local", "object": "model",
                                "created": int(time.time()), "owned_by": "local"})
                if out:
                    return self._json(200, {"object": "list", "data": out})
            except Exception:
                pass
            return self._json(200, {"object": "list", "data": [
                {"id": "local", "object": "model", "created": int(time.time()),
                 "owned_by": "local"}]})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        ln = int(self.headers.get("Content-Length", "0"))
        try:
            body = json.loads(self.rfile.read(ln) or b"{}")
        except Exception:
            return self._json(400, {"type": "error", "error": {"type": "invalid_request_error",
                                                             "message": "bad json"}})
        if os.environ.get("SHIM_DEBUG"):
            with open(os.path.expanduser("~/agent-sandbox/wire.log"), "a") as f:
                f.write("\n=== RAW IN %s ===\n%s\n" % (time.strftime("%T"), json.dumps(body)[:3000]))
        path = self.path.split("?")[0].rstrip("/")
        if path.endswith("/count_tokens"):
            n = sum(est_tokens(json.dumps(m)) for m in body.get("messages", []))
            return self._json(200, {"input_tokens": n})
        if not path.endswith("/messages"):
            return self._json(404, {"type": "error", "error": {"type": "not_found_error",
                                                             "message": path}})
        req, has_tools = to_openai(body)
        if body.get("stream"):
            return self._live(body, req, has_tools)
        text, calls, finish, reasoning = "", [], "stop", ""
        for attempt in range(3):
            if os.environ.get("SHIM_DEBUG"):
                with open(os.path.expanduser("~/agent-sandbox/wire.log"), "a") as f:
                    f.write("\n=== REQ %s ===\n%s\n" % (time.strftime("%T"), json.dumps(req)[:6000]))
            try:
                r = self._upstream(req)
                ev = json.loads(r.read() or b"{}")
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "ignore")[:500]
                return self._json(502, {"type": "error", "error": {
                    "type": "api_error", "message": "upstream %s: %s" % (e.code, detail)}})
            except Exception as e:
                return self._json(502, {"type": "error", "error": {"type": "api_error",
                                                                 "message": str(e)}})
            msg = ((ev.get("choices") or [{}])[0].get("message") or {})
            text = msg.get("content") or ""
            reasoning = msg.get("reasoning_content") or ""
            finish = (ev.get("choices") or [{}])[0].get("finish_reason") or "stop"
            if os.environ.get("SHIM_DEBUG"):
                with open(os.path.expanduser("~/agent-sandbox/wire.log"), "a") as f:
                    f.write("--- MODEL OUT (finish=%s) ---\n%s\n" % (finish, text[:2000]))
            clean, calls = parse_tool_calls(text)
            if not calls and msg.get("tool_calls"):
                for tc in msg["tool_calls"]:
                    args = _repair_json(tc["function"].get("arguments") or "{}")
                    calls.append((tc["function"].get("name", ""),
                                  args if isinstance(args, dict) else {}))
            calls = fix_paths(calls, body)
            malformed = has_tools and (
                (not calls and re.search(r"<tool|tool_call|<function=", text, re.I))
                or (calls and not valid_calls(calls)))
            if not malformed or attempt == 2:
                break
            # Self-correct: a small model often botches the tool syntax once.
            req["messages"].append({"role": "assistant", "content": cut(text, 600)})
            req["messages"].append({"role": "user", "content": (
                "That tool call was malformed. Reply with ONLY:\n"
                "<tool>TOOL_NAME</tool>\n<args>{\"key\": \"value\"}</args>\n"
                "using one of the tools listed, or give the final answer as plain text.")})
        return self._full(body, clean, calls, finish, reasoning)

    def _send_ev(self, event, obj):
        try:
            self.wfile.write(("event: %s\ndata: %s\n\n" % (event, json.dumps(obj))).encode())
            self.wfile.flush()
        except OSError:
            raise SystemExit(0)

    def _live(self, body, req, has_tools):
        """Stream thinking live; run web searches and corrective retries
        before committing the final text / tool-call blocks."""
        req["stream"] = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self._send_ev("message_start", {"type": "message_start", "message": {
            "id": "msg_%s" % uuid.uuid4().hex[:16], "type": "message", "role": "assistant",
            "model": body.get("model", "local"), "content": [], "stop_reason": None,
            "stop_sequence": None, "usage": {"input_tokens": 0, "output_tokens": 0}}})
        block, searches, notes = 0, 0, []
        for attempt in range(4):
            try:
                r = self._upstream(req)
            except urllib.error.HTTPError as e:
                text = "upstream error %s: %s" % (e.code, e.read().decode("utf-8", "ignore")[:300])
                self._send_ev("content_block_start", {"type": "content_block_start", "index": block,
                                                     "content_block": {"type": "text", "text": ""}})
                self._send_ev("content_block_delta", {"type": "content_block_delta", "index": block,
                                                     "delta": {"type": "text_delta", "text": text}})
                self._send_ev("content_block_stop", {"type": "content_block_stop", "index": block})
                break
            content, native, finish, think_open = "", [], "stop", False
            for raw in r:
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    ev = json.loads(data)
                except Exception:
                    continue
                ch = (ev.get("choices") or [{}])[0]
                d = ch.get("delta") or {}
                finish = ch.get("finish_reason") or finish
                rc = d.get("reasoning_content")
                if rc:
                    if not think_open:
                        self._send_ev("content_block_start", {
                            "type": "content_block_start", "index": block,
                            "content_block": {"type": "thinking", "thinking": ""}})
                        think_open = True
                    self._send_ev("content_block_delta", {
                        "type": "content_block_delta", "index": block,
                        "delta": {"type": "thinking_delta", "thinking": rc}})
                c = d.get("content")
                if c:
                    if think_open:
                        self._send_ev("content_block_stop", {"type": "content_block_stop",
                                                             "index": block})
                        block += 1
                        think_open = False
                    content += c
                for tc in d.get("tool_calls") or []:
                    i = tc.get("index", 0)
                    while len(native) <= i:
                        native.append({"id": "", "function": {"name": "", "arguments": ""}})
                    if tc.get("id"):
                        native[i]["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        native[i]["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        native[i]["function"]["arguments"] += fn["arguments"]
            if think_open:
                self._send_ev("content_block_stop", {"type": "content_block_stop", "index": block})
                block += 1
            clean, calls = parse_tool_calls(content)
            for tc in native:
                args = _repair_json(tc["function"].get("arguments") or "{}")
                calls.append((tc["function"].get("name", ""), args if isinstance(args, dict) else {}))
            calls = fix_paths([(normalize_name(n), a) for n, a in calls if n], body)

            ws = [(n, a) for n, a in calls if n == "WebSearch"]
            if ws and searches < 3:
                searches += 1
                req["messages"].append({"role": "assistant",
                                        "content": cut(content, 300) or "<tool>WebSearch</tool>"})
                for _, a in ws:
                    q = a.get("query") or a.get("search_term") or a.get("q") or ""
                    try:
                        res = _web_search(q)
                    except Exception:
                        res = []
                    notes.append("Searched: %s (%d results)" % (q, len(res)))
                    if not res:
                        res = [{"title": "NO RESULTS", "url": "",
                                "snippet": "The search found nothing. Do not invent an answer; "
                                           "say plainly that you could not verify it."}]
                    req["messages"].append({"role": "user", "content":
                                            "SEARCH RESULTS for '%s':\n%s" % (q, _render_results(res))})
                continue

            calls = [(n, a) for n, a in calls if n != "WebSearch"]
            bad = bool(calls) and not valid_calls(calls)
            stuck = has_tools and not calls and re.search(r"<tool|tool_call|<function=", content, re.I)
            if (bad or stuck) and attempt < 2:
                req["messages"].append({"role": "assistant", "content": cut(content, 600)})
                req["messages"].append({"role": "user", "content": (
                    "That tool call was malformed. Reply with ONLY:\n"
                    "<tool>TOOL_NAME</tool>\n<args>{\"key\": \"value\"}</args>\n"
                    "using one of the tools listed, or give the final answer as plain text.")})
                continue
            if bad:
                clean = (clean + "\n[malformed tool call not executed]").strip()
                calls = []
            if notes:
                clean = "\n".join(notes) + ("\n\n" + clean if clean else "")
                notes = []
            if clean:
                self._send_ev("content_block_start", {"type": "content_block_start", "index": block,
                                                     "content_block": {"type": "text", "text": ""}})
                self._send_ev("content_block_delta", {"type": "content_block_delta", "index": block,
                                                     "delta": {"type": "text_delta", "text": clean}})
                self._send_ev("content_block_stop", {"type": "content_block_stop", "index": block})
                block += 1
            for name, args in calls:
                self._send_ev("content_block_start", {"type": "content_block_start", "index": block,
                                                     "content_block": {"type": "tool_use",
                                                                       "id": "toolu_%s" % uuid.uuid4().hex[:12],
                                                                       "name": name, "input": {}}})
                self._send_ev("content_block_delta", {"type": "content_block_delta", "index": block,
                                                     "delta": {"type": "input_json_delta",
                                                               "partial_json": json.dumps(args)}})
                self._send_ev("content_block_stop", {"type": "content_block_stop", "index": block})
                block += 1
            stop = "tool_use" if calls else ("max_tokens" if finish == "length" else "end_turn")
            self._send_ev("message_delta", {"type": "message_delta",
                                            "delta": {"stop_reason": stop, "stop_sequence": None},
                                            "usage": {"output_tokens": 0}})
            self._send_ev("message_stop", {"type": "message_stop"})
            return
        self._send_ev("message_delta", {"type": "message_delta",
                                        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                        "usage": {"output_tokens": 0}})
        self._send_ev("message_stop", {"type": "message_stop"})

    def _upstream(self, req):
        rq = urllib.request.Request(UP + "/v1/chat/completions", data=json.dumps(req).encode(),
                                    headers={"Content-Type": "application/json"}, method="POST")
        return urllib.request.urlopen(rq, timeout=900)

    def _full(self, body, text, calls, finish, reasoning=""):
        content = []
        if reasoning:
            content.append({"type": "thinking", "thinking": reasoning, "signature": ""})
        if text:
            content.append({"type": "text", "text": text})
        for name, args in calls:
            content.append({"type": "tool_use", "id": "toolu_%s" % uuid.uuid4().hex[:12],
                            "name": name, "input": args})
        stop = "tool_use" if calls else ("max_tokens" if finish == "length" else "end_turn")
        self._json(200, {"id": "msg_%s" % uuid.uuid4().hex[:16], "type": "message",
                         "role": "assistant", "model": body.get("model", "local"),
                         "content": content or [{"type": "text", "text": ""}],
                         "stop_reason": stop, "stop_sequence": None,
                         "usage": {"input_tokens": 0, "output_tokens": 0}})

    def _stream(self, body, text, calls, finish, reasoning=""):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def send(event, obj):
            try:
                self.wfile.write(("event: %s\ndata: %s\n\n" % (event, json.dumps(obj))).encode())
                self.wfile.flush()
            except OSError:
                raise SystemExit(0)

        send("message_start", {"type": "message_start", "message": {
            "id": "msg_%s" % uuid.uuid4().hex[:16], "type": "message", "role": "assistant",
            "model": body.get("model", "local"), "content": [], "stop_reason": None,
            "stop_sequence": None, "usage": {"input_tokens": 0, "output_tokens": 0}}})
        block = 0
        if reasoning:
            send("content_block_start", {"type": "content_block_start", "index": block,
                                         "content_block": {"type": "thinking", "thinking": ""}})
            send("content_block_delta", {"type": "content_block_delta", "index": block,
                                         "delta": {"type": "thinking_delta", "thinking": reasoning}})
            send("content_block_stop", {"type": "content_block_stop", "index": block})
            block += 1
        if text:
            send("content_block_start", {"type": "content_block_start", "index": block,
                                         "content_block": {"type": "text", "text": ""}})
            send("content_block_delta", {"type": "content_block_delta", "index": block,
                                         "delta": {"type": "text_delta", "text": text}})
            send("content_block_stop", {"type": "content_block_stop", "index": block})
            block += 1
        for name, args in calls:
            send("content_block_start", {"type": "content_block_start", "index": block,
                                         "content_block": {"type": "tool_use",
                                                           "id": "toolu_%s" % uuid.uuid4().hex[:12],
                                                           "name": name, "input": {}}})
            send("content_block_delta", {"type": "content_block_delta", "index": block,
                                         "delta": {"type": "input_json_delta",
                                                   "partial_json": json.dumps(args)}})
            send("content_block_stop", {"type": "content_block_stop", "index": block})
            block += 1
        stop = "tool_use" if calls else ("max_tokens" if finish == "length" else "end_turn")
        send("message_delta", {"type": "message_delta",
                               "delta": {"stop_reason": stop, "stop_sequence": None},
                               "usage": {"output_tokens": 0}})
        send("message_stop", {"type": "message_stop"})


if __name__ == "__main__":
    print("shim on http://127.0.0.1:%d -> %s (ctx %d, tools %s)" %
          (PORT, UP, CTX_TOKENS, ",".join(ALLOW)), flush=True)
    http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Shim).serve_forever()
