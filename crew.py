#!/usr/bin/env python3
"""
crew: a few AI agents with different personalities work on one goal, taking
turns in the same folder, building on and challenging each other's work.

Each agent's context (its personality, private notes and the shared team
board) lives in plain files, not in an AI session. So an agent can move to
another account or another AI at any moment, automatically when one runs out
or whenever you edit its "uses:" line, and carry on exactly where it was.

  python3 crew.py init              create team.md here (edit it: goal + personalities)
  python3 crew.py run               start, or continue where it stopped
  python3 crew.py say "message"     tell the team something while it runs
  python3 crew.py status            what's happening
  python3 crew.py login claude NAME     add another agent account
  python3 crew.py login codex NAME      add another ChatGPT/Codex account
  python3 crew.py local NAME URL MODEL  add a local model (vLLM/Ollama, via Codex)
  python3 crew.py localclaude NAME URL MODEL [--token-env VAR]  add a model via the agent CLI
                                        (the token is read from $VAR, never stored)
  python3 crew.py model NAME MODEL  change the model of an account
  python3 crew.py clean             delete full call transcripts (.crew/calls)
  python3 crew.py check             test every account

Plain Python 3.9+, no installs. Needs the official `claude` and/or `codex` CLIs.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

HOME = Path(os.path.expanduser("~/.crew"))
ACCOUNTS_FILE = HOME / "accounts.json"
W = Path.cwd()
DOT = W / ".crew"
TEAM = W / "team.md"

TEMPLATE = """\
# Goal
Describe what you want, in plain words. Say what "done" looks like.

# Agents
Each agent is a personality. "uses:" lists the AIs/accounts it may run on, in order
of preference. When one runs out, it moves to the next and keeps all its context.
Edit this file at any time: changes apply from the next turn.
Each agent keeps its own AI session (its full context) while it stays on the same
account. Optional: a line "session: fresh" makes that agent start clean every turn.

## Builder
uses: claude, codex
You build things. Get a simple working version fast, then improve it step by step.
Run what you build to prove it works.

## Skeptic
uses: codex, claude
You try to break things. Look for bugs, wrong assumptions, edge cases and claims
nobody has verified. Run things yourself and trust nothing you have not checked.
Say clearly what is wrong and how to fix it.

## Explorer
uses: claude, codex
You look for different, unconventional approaches the others have not tried, test
them, and compare them honestly against the current approach.

# Settings
rounds: 10
parallel: no
turn_minutes: 20
effort: default
codex_sandbox: normal

effort can be default, low, medium or high (high thinks more, uses more of your limits).
Set codex_sandbox to full if GPU/CUDA or system tools fail inside Codex.
"""

LIMIT_RE = re.compile(r"(usage limit|rate.?limit|limit reached|hit your limit|quota|too many requests|\b429\b|"
                      r"resets? (at|in)|try again (later|at|in)|out of (credits|messages)|overloaded)", re.I)
AUTH_RE = re.compile(r"(please run /login|not logged in|invalid api key|token (has )?expired|authentication|"
                     r"unauthorized|\b401\b|sign in again)", re.I)
CONN_RE = re.compile(r"(connection refused|failed to connect|could not connect|connection reset|"
                     r"error sending request|stream disconnected|no route to host)", re.I)
FLAG_RE = re.compile(r"(unknown option|unexpected argument|unrecognized (option|argument)|invalid value for|"
                     r"unknown (feature|config|field))", re.I)
PRINT_LOCK = threading.Lock()
PROCS = set()


def say(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    with PRINT_LOCK:
        print(line, flush=True)
        if DOT.exists():
            with open(str(DOT / "log.txt"), "a") as f:
                f.write(line + "\n")


# ----------------------------------------------------------------------------
# Files: team.md, accounts, state
# ----------------------------------------------------------------------------

def read_team():
    if not TEAM.exists():
        sys.exit("No team.md here. Run:  python3 crew.py init")
    goal, agents, settings, section, cur = [], [], {}, None, None
    for line in TEAM.read_text().splitlines():
        if line.startswith("# "):
            section, cur = line[2:].strip().lower(), None
            continue
        if section == "goal":
            goal.append(line)
        elif section == "agents":
            if line.startswith("## "):
                cur = {"name": line[3:].strip(), "uses": [], "personality": []}
                agents.append(cur)
            elif cur is not None and re.match(r"\s*uses\s*:", line, re.I):
                cur["uses"] = [u.strip() for u in line.split(":", 1)[1].split(",") if u.strip()]
            elif cur is not None and re.match(r"\s*decides\s*:", line, re.I):
                cur["decides"] = line.split(":", 1)[1].strip().lower() in ("yes", "true", "on")
            elif cur is not None and re.match(r"\s*tools\s*:", line, re.I):
                cur["tools"] = [t.strip() for t in line.split(":", 1)[1].split(",") if t.strip()]
            elif cur is not None and re.match(r"\s*session\s*:", line, re.I):
                cur["fresh"] = "fresh" in line.split(":", 1)[1].lower()
            elif cur is not None:
                cur["personality"].append(line)
        elif section == "settings" and ":" in line:
            k, v = line.split(":", 1)
            settings[k.strip().lower()] = v.strip()
    for a in agents:
        a["personality"] = "\n".join(a["personality"]).strip()
        a["uses"] = a["uses"] or ["claude", "codex"]
        a["key"] = re.sub(r"[^A-Za-z0-9_-]+", "-", a["name"]) or "agent"
    goal = "\n".join(goal).strip()
    if not goal or goal.startswith("Describe what you want"):
        sys.exit("Write your goal under '# Goal' in team.md first.")
    if not agents:
        sys.exit("Add at least one agent ('## Name' + personality) under '# Agents' in team.md.")
    return goal, agents, settings


def load_accounts():
    acc = {"claude": {"cli": "claude"}, "codex": {"cli": "codex"}}   # your normal logins
    if ACCOUNTS_FILE.exists():
        acc.update(json.loads(ACCOUNTS_FILE.read_text()))
    return acc


def save_accounts(extra):
    HOME.mkdir(parents=True, exist_ok=True)
    cur = json.loads(ACCOUNTS_FILE.read_text()) if ACCOUNTS_FILE.exists() else {}
    cur.update(extra)
    ACCOUNTS_FILE.write_text(json.dumps(cur, indent=2))


def load_state():
    p = DOT / "state.json"
    return json.loads(p.read_text()) if p.exists() else {"round": 0, "agents": {}, "cooldown": {}, "inbox_seen": 0}


def chat_add(who, where, text):
    """Append one message to .crew/chat.md: time, who, where (account and model), and what was said."""
    if not DOT.exists():
        return
    with open(str(DOT / "chat.md"), "a") as f:
        f.write("**%s** · %s · %s\n\n%s\n\n---\n\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), who, where, text.strip()))


def save_state(st):
    tmp = DOT / "state.json.tmp"
    tmp.write_text(json.dumps(st, indent=2))
    tmp.replace(DOT / "state.json")


# ----------------------------------------------------------------------------
# Secret guard: the agents read and send the project folder to AI services,
# so credentials in it must be removed before a round starts.
# ----------------------------------------------------------------------------

SECRET_PATTERNS = [
    ("private key", re.compile(r"-----BEGIN (RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----")),
    ("AWS access key", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{60,}\b")),
    ("Anthropic/OpenAI key", re.compile(r"\bsk-(ant-|proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Tailscale key", re.compile(r"\btskey-[A-Za-z0-9-]{10,}\b")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("credential assignment", re.compile(
        r"(?i)\b(api[_-]?key|secret|token|passwd|password|auth[_-]?token)\b\s*[:=]\s*[\"']?[A-Za-z0-9/+_=.-]{16,}")),
]
SCAN_SKIP_DIRS = {".git", ".crew", "node_modules", "__pycache__", ".venv", "venv"}
SCAN_MAX_BYTES = 2_000_000


def scan_workspace():
    """Return (path, line_no, label) for every credential-looking string in the project folder.
    The matched text itself is never printed."""
    found = []
    for root, dirs, files in os.walk(str(W)):
        dirs[:] = [d for d in dirs if d not in SCAN_SKIP_DIRS]
        for name in files:
            p = Path(root) / name
            try:
                if p.is_symlink() or p.stat().st_size > SCAN_MAX_BYTES:
                    continue
                data = p.read_bytes()
            except OSError:
                continue
            if b"\0" in data[:4096]:          # binary file
                continue
            for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
                for label, rx in SECRET_PATTERNS:
                    if rx.search(line):
                        found.append((str(p.relative_to(W)), n, label))
                        break
    return found


def guard_secrets():
    found = scan_workspace()
    if found:
        for path, n, label in found[:20]:
            say("!! possible %s in %s line %d" % (label, path, n))
        sys.exit("Refusing to run: remove the credentials above from the project folder "
                 "(or move them out), then run again. Nothing was sent to any AI.")

# ----------------------------------------------------------------------------
# Running one AI call
# ----------------------------------------------------------------------------

def run_proc(cmd, text_in, env, timeout, on_line=None):
    """Run one command. stdout is read line by line; on_line(line) is called for each line as it arrives."""
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, cwd=str(W), env=env, start_new_session=True)
    PROCS.add(p.pid)
    out_lines, err_lines = [], []

    def read_out():
        for line in p.stdout:
            out_lines.append(line)
            if on_line:
                on_line(line)

    def read_err():
        err_lines.extend(p.stderr)

    readers = [threading.Thread(target=read_out, daemon=True), threading.Thread(target=read_err, daemon=True)]
    for r in readers:
        r.start()
    try:
        p.stdin.write(text_in)
        p.stdin.close()
        p.wait(timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        kill_group(p.pid)
        p.wait()
        timed_out = True
    except BrokenPipeError:            # the command exited before reading its input
        p.wait()
        timed_out = False
    finally:
        PROCS.discard(p.pid)
    for r in readers:
        r.join(timeout=30)
    for stream in (p.stdin, p.stdout, p.stderr):
        try:
            stream.close()
        except (OSError, ValueError):
            pass
    return (-9 if timed_out else p.returncode), "".join(out_lines), "".join(err_lines), timed_out


def kill_group(pid):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except OSError:
            pass
        time.sleep(0.3)


def reset_seconds(msg):
    m = re.search(r"\|(\d{10})\b", msg)
    if m and 0 < int(m.group(1)) - time.time() < 8 * 86400:
        return int(m.group(1)) - time.time() + 60
    m = re.search(r"in\s+((?:\d+\s*(?:h|hours?|m|min|minutes?)\s*(?:and\s*)?)+)", msg, re.I)
    if m:
        secs = sum(int(n) * (3600 if u.lower().startswith("h") else 60)
                   for n, u in re.findall(r"(\d+)\s*(h|hours?|m|min|minutes?)", m.group(1), re.I))
        if secs:
            return secs + 60
    m = re.search(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", msg, re.I)
    if m:
        h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
        h += 12 if ap == "pm" and h < 12 else 0
        h = 0 if ap == "am" and h == 12 else h
        if h < 24 and mi < 60:
            t = time.localtime()
            target = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, h, mi, 0, 0, 0, -1))
            if target <= time.time():
                target += 86400
            return target - time.time() + 120
    return None


class Unavailable(Exception):
    def __init__(self, why, seconds):
        Exception.__init__(self, why)
        self.seconds = seconds


COMPAT = {}   # cli -> True after it rejected an optional flag


def live_entries(line, cli):
    """Yield (kind, text) for one line of a agent or Codex JSON stream. Other lines give nothing."""
    try:
        o = json.loads(line)
    except ValueError:
        return
    if not isinstance(o, dict):
        return
    if cli == "claude":
        if o.get("type") != "assistant":
            return
        for block in (o.get("message") or {}).get("content") or []:
            if block.get("type") == "text" and block.get("text", "").strip():
                yield "says", block["text"].strip()
            elif block.get("type") == "tool_use":
                inp = json.dumps(block.get("input", {}), ensure_ascii=False)
                yield "tool", "%s %s" % (block.get("name", "?"), inp)
        return
    # Codex: item.started / item.completed events
    item = o.get("item") or {}
    if o.get("type") == "item.started" and item.get("type") == "command_execution":
        yield "tool", "shell %s" % item.get("command", "")
    elif o.get("type") == "item.completed" and item.get("type") == "agent_message" and item.get("text", "").strip():
        yield "says", item["text"].strip()
    elif o.get("type") == "item.completed" and item.get("type") == "error":
        yield "error", item.get("message", "")


def live_writer(label, acct_name, cli="claude"):
    """Return a callback that appends each message and tool call of a turn to .crew/live.txt."""
    def write(line):
        for kind, text in live_entries(line, cli):
            if DOT.exists():
                with open(str(DOT / "live.txt"), "a") as f:
                    f.write("%s %s (%s) [%s]: %s\n" % (time.strftime("%H:%M:%S"), label, acct_name, kind,
                                                      text[:400]))
    return write


def call_ai(acct_name, acct, prompt, timeout, settings=None, resume_id=None, tools=None, label=None):
    """Run one turn. Returns (answer, session_id). Raises Unavailable if this
    account can't be used right now, RuntimeError on other failures."""
    settings = settings or {}
    # Web access (search, fetch, network from commands) is off unless the team enables it: a prompt
    # injected through any file could otherwise make an agent send folder contents to a third party.
    web_on = settings.get("web", "no").strip().lower() in ("yes", "true", "on")
    cli = acct.get("cli", "claude")
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)   # never silently bill an API key instead of the subscription
    env.pop("OPENAI_API_KEY", None)
    last = DOT / ("last-%s.txt" % acct_name)
    effort = settings.get("effort", "").strip().lower()
    effort = "" if effort in ("", "default", "none") else effort

    def build(full):
        if cli == "claude":
            if acct.get("dir"):
                env["CLAUDE_CONFIG_DIR"] = acct["dir"]
            # A subscription account must never inherit a proxy/local endpoint from the shell.
            env.pop("ANTHROPIC_BASE_URL", None)
            env.pop("ANTHROPIC_AUTH_TOKEN", None)
            env.update(acct.get("env", {}))            # per-account settings, e.g. a local model endpoint
            if acct.get("token_env"):
                token = os.environ.get(acct["token_env"], "")
                if not token:
                    raise RuntimeError("account needs $%s to be set in the environment" % acct["token_env"])
                env["ANTHROPIC_AUTH_TOKEN"] = token
            # Fewer tools = fewer tool definitions sent on every request. Web tools need web: yes.
            allowed = tools or ["Bash", "Read", "Edit", "Write", "Glob", "Grep", "Agent", "Task"]
            allowed = [t for t in allowed if web_on or t not in ("WebSearch", "WebFetch")]
            cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
                   "--allowedTools", ",".join(allowed),
                   "--disallowedTools", "Bash(git push *),Bash(sudo *)"]
            if full and effort:
                cmd += ["--effort", effort]
            if resume_id:
                cmd += ["--resume", resume_id]
            return cmd + (["--model", acct["model"]] if acct.get("model") else [])
        if acct.get("dir"):
            env["CODEX_HOME"] = acct["dir"]
        if last.exists():
            last.unlink()
        cmd = ["codex", "exec", "--json", "--skip-git-repo-check", "-o", str(last)]
        if settings.get("codex_sandbox", "").lower() == "full":
            cmd += ["--sandbox", "danger-full-access"]     # e.g. CUDA needs /dev/nvidia*
        else:
            cmd += ["--sandbox", "workspace-write", "-c",
                    "sandbox_workspace_write.network_access=%s" % ("true" if web_on else "false")]
        if full:
            cmd += ["-c", "features.multi_agent=true"]
            if effort:
                cmd += ["-c", "model_reasoning_effort=%s" % effort]
        cmd += ["-m", acct["model"]] if acct.get("model") else []
        return cmd + (["resume", resume_id, "-"] if resume_id else ["-"])

    full = not COMPAT.get(cli)
    on_line = live_writer(label or acct_name, acct_name, cli)
    rc, out, err, timed_out = run_proc(build(full), prompt, env, timeout, on_line)
    if full and rc != 0 and FLAG_RE.search(err + out[-2000:]):
        COMPAT[cli] = True
        rc, out, err, timed_out = run_proc(build(False), prompt, env, timeout, on_line)
    (DOT / "calls").mkdir(exist_ok=True)
    with open(str(DOT / "calls" / ("%s-%s.txt" % (time.strftime("%m%d-%H%M%S"), acct_name))), "w") as f:
        f.write("PROMPT:\n%s\n\nOUTPUT:\n%s\n\nSTDERR:\n%s\n" % (prompt, out, err))
    sid = None
    if cli == "claude":
        # stream-json: one JSON object per line; the final line has type "result".
        final = None
        for line in out.splitlines():
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if isinstance(o, dict) and o.get("type") == "result":
                final = o
        if final is None:
            text, failed = "", True
        else:
            text, failed = final.get("result") or "", bool(final.get("is_error")) or rc != 0
            sid = final.get("session_id")
    else:
        text = last.read_text() if last.exists() else ""
        failed = rc != 0 or '"turn.failed"' in out or not text.strip()
        for line in out.splitlines():
            if '"thread.started"' in line:
                try:
                    sid = json.loads(line).get("thread_id") or sid
                except ValueError:
                    pass
        sid = sid or resume_id
    if timed_out:
        if text.strip():
            return text, sid
        raise RuntimeError("timed out after %d min" % (timeout // 60))
    if not failed:
        return text, sid
    errtext = (text if len(text) < 800 else "") + "\n" + err[-3000:] + "\n" + \
        "\n".join(l for l in out.splitlines()[-100:] if '"error"' in l or "turn.failed" in l)
    if LIMIT_RE.search(errtext):
        raise Unavailable("out of usage", reset_seconds(errtext) or 1800)
    if AUTH_RE.search(errtext):
        raise Unavailable("not logged in (fix: python3 crew.py login %s %s)" % (cli, acct_name), 12 * 3600)
    if CONN_RE.search(errtext):
        raise Unavailable("server unreachable", 180)
    raise RuntimeError("%s failed: %s" % (acct_name, errtext.strip()[-600:] or "exit %s" % rc))


# ----------------------------------------------------------------------------
# One agent turn
# ----------------------------------------------------------------------------

TURN = """\
You are "{name}", one member of a small team of AI agents working toward the
user's goal. Teammates have different personalities and may run on different AI
models. You may have been running on a different AI model in earlier turns:
your notes below are your memory, so continue from them.

YOUR PERSONALITY:
{personality}

THE USER'S GOAL:
{goal}

WHERE THE PROJECT STANDS (shared progress summary, kept across runs):
{progress}

TEAM BOARD (what teammates reported, latest last):
{board}

YOUR PRIVATE NOTES FROM YOUR EARLIER TURNS:
{memory}
{user_msgs}
Now do your part, in your own style, working in the current folder (read, run and
change files as needed). Build on and challenge your teammates' work instead of
repeating it. Never push to git remotes or touch anything outside this folder.

End your reply with exactly these four sections. Keep each one short: BOARD under 150
words, NOTES under 300 words, PROGRESS under 400 words.
=== BOARD ===
What the team should know from this turn: what you did, found, or disagree with.
=== NOTES ===
Your complete updated private notes for your next turn: current approach, key
facts, open questions, next steps. (This replaces your previous notes.)
=== PROGRESS ===
The complete updated project summary for the whole team and the user, starting
from the current one above: Done / In progress / Open problems / Decisions (with
why) / Next steps. Keep teammates' items unless they are resolved; be concise.
=== STATUS ===
done (if you believe the goal is fully achieved) or continue
"""


RESUME_TURN = """\
Your turn again, "{name}". Stay in your personality:
{personality}

WHERE THE PROJECT STANDS NOW:
{progress}

NEW ON THE TEAM BOARD SINCE YOUR LAST TURN:
{new_board}
{user_msgs}
If nothing new needs your work (nothing changed that concerns you, and you have no new
finding), do not re-check everything. Answer at once: BOARD with one line saying so, and
STATUS done. You may leave out NOTES and PROGRESS in that case.

Otherwise continue your work in the current folder from where you left off, reacting to
what changed. Same rules as before, and the same length limits: BOARD under 150 words,
NOTES under 300 words, PROGRESS under 400 words. End with the same four sections:
=== BOARD ===
=== NOTES ===
(complete updated notes: they are your memory if you are moved to another AI)
=== PROGRESS ===
(complete updated project summary: Done / In progress / Open problems / Decisions / Next steps)
=== STATUS ===
done or continue
"""


def parse_reply(text):
    def section(name):
        m = re.search(r"===\s*%s\s*===\s*(.*?)(?=\n===\s*[A-Z]+\s*===|\Z)" % name, text, re.S | re.I)
        return m.group(1).strip() if m else None
    board, notes, progress, status = section("BOARD"), section("NOTES"), section("PROGRESS"), section("STATUS")
    if board is None:
        board = text.strip()[-4000:]
    done = bool(status) and status.strip().lower().startswith("done")
    return board, notes, progress, done


def turn(agent, goal, st, settings, accounts, user_msgs, lock):
    key = agent["key"]
    mem_file = DOT / "notes" / ("%s.md" % key)
    memory = mem_file.read_text() if mem_file.exists() else "(none yet: this is your first turn)"
    with lock:
        board_text = (DOT / "board.md").read_text() if (DOT / "board.md").exists() else "(empty)"
    msgs = ("\nMESSAGES FROM THE USER (these take priority):\n%s\n" % user_msgs) if user_msgs else ""
    prog_file = DOT / "progress.md"
    with lock:
        progress = prog_file.read_text() if prog_file.exists() else "(nothing yet: this is the start)"
    cap = int(float(settings.get("context_chars", 12000)))   # size of each shared block per turn (tokens ~ chars / 4)
    fresh_prompt = TURN.format(name=agent["name"], personality=agent["personality"], goal=goal, user_msgs=msgs,
                               progress=progress[-cap:], board=board_text[-cap:], memory=memory[-cap:])
    sess = st["agents"].get(key, {}).get("session") or {}
    timeout = int(float(settings.get("turn_minutes", 20)) * 60)
    broken = set()   # accounts that errored (not just ran out) during this turn
    while True:
        now = time.time()
        options = [u for u in agent["uses"] if u in accounts and st["cooldown"].get(u, 0) <= now and u not in broken]
        unknown = [u for u in agent["uses"] if u not in accounts]
        if unknown:
            say("!! %s: unknown account(s) %s in team.md (add with login/local)" % (agent["name"], unknown))
        if not options:
            known = [u for u in agent["uses"] if u in accounts and u not in broken]
            if not known:
                raise RuntimeError("%s has no working account left in its 'uses:' line (see .crew/calls/)" % agent["name"])
            wait = max(60, min(st["cooldown"].get(u, 0) for u in known) - now)
            say("   %s: every account it may use is out right now; waiting %d min (edit its 'uses:' line "
                "in team.md to switch now)" % (agent["name"], wait // 60 + 1))
            time.sleep(min(wait, 300))
            _, agents_now, _ = read_team()   # pick up edits to team.md while waiting
            agent["uses"] = next((a["uses"] for a in agents_now if a["key"] == key), agent["uses"])
            continue
        acct = options[0]
        prev = st["agents"].get(key, {}).get("account")
        if prev and prev != acct:
            say("   %s switches %s -> %s (keeps its notes and the board)" % (agent["name"], prev, acct))
        # Same account as last time -> continue that AI session (full context, cheaper).
        # Different account/AI -> fresh session that starts from the notes + board.
        resume = None
        if not agent.get("fresh") and sess.get("account") == acct and sess.get("id"):
            resume = sess["id"]
            prompt = RESUME_TURN.format(name=agent["name"], personality=agent["personality"], user_msgs=msgs,
                                        progress=progress[-cap:],
                                        new_board=board_text[sess.get("board_len", 0):][-cap:] or "(nothing new)")
        else:
            prompt = fresh_prompt
        found = scan_workspace()                    # nothing is sent to an AI while a credential is in the folder
        if found:
            raise RuntimeError("possible %s in %s (line %d); turn not sent" % (found[0][2], found[0][0], found[0][1]))
        say("-> %s on %s%s" % (agent["name"], acct, " (continuing its session)" if resume else ""))
        t0 = time.time()
        try:
            text, sid = call_ai(acct, accounts[acct], prompt, timeout, settings, resume,
                                tools=agent.get("tools"), label=agent["name"])
        except Unavailable as e:
            with lock:
                st["cooldown"][acct] = time.time() + e.seconds
                save_state(st)
            say("!! %s: %s; back in ~%d min" % (acct, e, e.seconds // 60 + 1))
            continue
        except RuntimeError as e:
            if resume:
                say("   %s: could not continue its session (%s); starting fresh from its notes"
                    % (agent["name"], str(e)[:120]))
                sess = {}
                continue
            broken.add(acct)
            say("!! %s on %s failed (%s); trying its next account" % (agent["name"], acct, str(e)[:200]))
            continue
        board, notes, prog, done = parse_reply(text)
        with lock:
            if notes:
                mem_file.parent.mkdir(exist_ok=True)
                mem_file.write_text(notes)
            if prog:
                # drop "Updated ..." header lines the agent copied from the previous version
                prog = re.sub(r"^(\s*_?\s*Updated [^\n]*\n)+", "", prog.strip() + "\n", flags=re.I).strip()
            if prog:
                prog_file.write_text("_Updated %s, round %d, by %s (on %s)_\n\n%s\n"
                                     % (time.strftime("%Y-%m-%d %H:%M"), st["round"], agent["name"], acct, prog))
                hist = DOT / "progress-history"
                hist.mkdir(exist_ok=True)
                shutil.copy2(str(prog_file), str(hist / ("%s-r%03d-%s.md" % (time.strftime("%Y%m%d-%H%M%S"), st["round"], key))))
            with open(str(DOT / "board.md"), "a") as f:
                f.write("\n## Round %d - %s (on %s)\n%s\n" % (st["round"], agent["name"], acct, board))
            model = accounts[acct].get("model") or "default model"
            chat_add("%s · round %d" % (agent["name"], st["round"]),
                     "%s, %s" % (acct, model), board)
            blen = len((DOT / "board.md").read_text())   # characters: board_len slices a str, not bytes
            st["agents"][key] = {"account": acct, "done": done, "last": board[:300], "at": time.strftime("%H:%M"),
                                 "session": {"account": acct, "id": sid, "board_len": blen} if sid else {}}
            save_state(st)
            snapshot("round %d: %s (%s)" % (st["round"], agent["name"], acct))
        say("<- %s on %s, %ds%s" % (agent["name"], acct, time.time() - t0, " (says DONE)" if done else ""))
        return done


def snapshot(msg):
    """If the folder is a git repo, commit after each turn so you can see or undo any step."""
    if not (W / ".git").exists():
        return
    found = scan_workspace()
    if found:
        # Never commit a credential the agent just wrote; the folder keeps the file for you to remove.
        say("!! not committed: possible %s in %s line %d" % (found[0][2], found[0][0], found[0][1]))
        return
    git = ["git", "-c", "user.name=crew", "-c", "user.email=crew@localhost", "-c", "commit.gpgsign=false"]
    subprocess.run(git + ["add", "-A"], cwd=str(W), capture_output=True)
    subprocess.run(git + ["commit", "-q", "--no-verify", "-m", "crew " + msg], cwd=str(W), capture_output=True)


# ----------------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------------

def cmd_init():
    if TEAM.exists():
        sys.exit("team.md already exists here.")
    TEAM.write_text(TEMPLATE)
    print("Created team.md. Write your goal and adjust the personalities, then: python3 crew.py run")


def cmd_run():
    goal, agents, settings = read_team()
    guard_secrets()
    DOT.mkdir(exist_ok=True)
    (DOT / "notes").mkdir(exist_ok=True)
    ex = W / ".git" / "info" / "exclude"
    if ex.parent.exists() and ".crew/" not in (ex.read_text() if ex.exists() else ""):
        with open(str(ex), "a") as f:
            f.write("\n.crew/\n")
    lockf = DOT / "running.pid"
    if lockf.exists():
        try:
            pid = int(lockf.read_text())
            os.kill(pid, 0)
            sys.exit("Already running (pid %d). Use `python3 crew.py status`, or stop it with Ctrl-C there." % pid)
        except (ValueError, OSError):
            pass
    lockf.write_text(str(os.getpid()))

    def stop(*_):
        say("stopping all agents... (run `python3 crew.py run` again to continue)")
        for pid in list(PROCS):
            kill_group(pid)
        try:
            lockf.unlink()
        except OSError:
            pass
        os._exit(130)
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, stop)
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])

    st = load_state()
    accounts = load_accounts()
    lock = threading.Lock()
    rounds = int(settings.get("rounds", 10))
    if (DOT / "progress.md").exists():
        print("\nWHERE WE ARE (from previous runs, .crew/progress.md):\n" + (DOT / "progress.md").read_text()[-3000:] + "\n")
    say("== crew: %d agents, up to %d more rounds. Progress: .crew/progress.md  Board: .crew/board.md"
        % (len(agents), rounds))
    failed_rounds = 0
    try:
        for _ in range(rounds):
            goal, agents, settings = read_team()            # edits to team.md apply every round
            guard_secrets()                                  # re-checked every round: agents may write files
            accounts = load_accounts()
            st["round"] += 1
            inbox = (DOT / "inbox.txt").read_text().splitlines() if (DOT / "inbox.txt").exists() else []
            new_msgs = inbox[st.get("inbox_seen", 0):]
            st["inbox_seen"] = len(inbox)
            if new_msgs:
                with open(str(DOT / "board.md"), "a") as f:
                    f.write("\n## Round %d - message from the user\n%s\n" % (st["round"], "\n".join(new_msgs)))
                chat_add("You · round %d" % st["round"], "message", "\n".join(new_msgs))
            user_msgs = "\n".join("- " + m for m in new_msgs)
            save_state(st)
            say("== round %d" % st["round"])
            results = {}
            if settings.get("parallel", "no").lower().startswith("y"):
                threads = []
                for a in agents:
                    th = threading.Thread(target=lambda a=a: results.__setitem__(
                        a["key"], safe_turn(a, goal, st, settings, accounts, user_msgs, lock)))
                    th.start()
                    threads.append(th)
                for th in threads:
                    th.join()
            else:
                for a in agents:
                    results[a["key"]] = safe_turn(a, goal, st, settings, accounts, user_msgs, lock)
            if results and all(v is None for v in results.values()):
                failed_rounds += 1
                if failed_rounds >= 2:
                    say("== every agent failed two rounds in a row; stopping. Run `python3 crew.py check`, "
                        "and see .crew/calls/ for the exact errors.")
                    break
            else:
                failed_rounds = 0
            # Stop when the deciding agents (decides: yes) say done; with no decides line, when all agents do.
            deciders = [a["key"] for a in agents if a.get("decides")] or [a["key"] for a in agents]
            if results and all(results.get(k) is True for k in deciders):
                say("== the goal is done (signed off by %s). Results: the folder; story: .crew/board.md"
                    % ", ".join(a["name"] for a in agents if a["key"] in deciders))
                break
        else:
            say("== %d rounds finished. Run again to continue (or raise 'rounds' in team.md)." % rounds)
    finally:
        try:
            lockf.unlink()
        except OSError:
            pass


def safe_turn(*args):
    try:
        return turn(*args)
    except Exception as e:
        say("!! %s: turn failed: %s" % (args[0]["name"], str(e)[:400]))
        return None   # None = failed (False = worked, not done yet)


def cmd_say(msg):
    DOT.mkdir(exist_ok=True)
    with open(str(DOT / "inbox.txt"), "a") as f:
        f.write(msg.replace("\n", " ") + "\n")
    print("Sent. The team sees it from the next round.")


def cmd_status():
    if not (DOT / "state.json").exists():
        sys.exit("Nothing has run here yet.")
    st = load_state()
    running = False
    try:
        os.kill(int((DOT / "running.pid").read_text()), 0)
        running = True
    except (OSError, ValueError):
        pass
    print("%s, round %d" % ("RUNNING" if running else "stopped", st["round"]))
    if (DOT / "progress.md").exists():
        print("\nWHERE WE ARE:\n" + (DOT / "progress.md").read_text()[-2500:] + "\n")
    for k, a in st["agents"].items():
        print("  %-12s on %-10s %s %s" % (k, a.get("account"), "DONE " if a.get("done") else "     ", a.get("last", "")[:90].replace("\n", " ")))
    cool = {k: int((v - time.time()) // 60) + 1 for k, v in st.get("cooldown", {}).items() if v > time.time()}
    if cool:
        print("  out of usage for now: " + ", ".join("%s (~%d min)" % kv for kv in cool.items()))
    if (DOT / "log.txt").exists():
        print("latest:\n  " + "\n  ".join((DOT / "log.txt").read_text().splitlines()[-6:]))


def cmd_login(cli, name):
    if cli not in ("claude", "codex"):
        sys.exit("usage: python3 crew.py login claude|codex NAME")
    d = HOME / "accounts" / name
    d.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    if cli == "claude":
        env["CLAUDE_CONFIG_DIR"] = str(d)
        cmd = ["claude", "auth", "login", "--claudeai"]
    else:
        toml = d / "config.toml"
        if "cli_auth_credentials_store" not in (toml.read_text() if toml.exists() else ""):
            with open(str(toml), "a") as f:
                f.write('cli_auth_credentials_store = "file"\n')
        env["CODEX_HOME"] = str(d)
        cmd = ["codex", "login"] + (["--device-auth"] if not os.environ.get("DISPLAY") and sys.platform != "darwin" else [])
    print("Sign in with the account you want as '%s' (tip: use a private browser window)." % name)
    if subprocess.call(cmd, env=env) != 0:
        sys.exit("login did not finish; nothing saved")
    save_accounts({name: {"cli": cli, "dir": str(d)}})
    print("Saved '%s'. Use it by adding it to an agent's 'uses:' line in team.md." % name)


def cmd_local(name, url, model):
    d = HOME / "accounts" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.toml").write_text('model = "%s"\nmodel_provider = "crew_local"\n\n[model_providers.crew_local]\n'
                                   'name = "Local"\nbase_url = "%s"\nwire_api = "responses"\n' % (model, url.rstrip("/")))
    save_accounts({name: {"cli": "codex", "dir": str(d), "model": model}})
    print("Saved local model '%s'. Add it to an agent's 'uses:' line in team.md." % name)


def cmd_localclaude(name, url, model, token_env=None):
    """Add a local model that the agent CLI talks to (Anthropic-compatible endpoint, e.g. a shared relay).
    The token is never stored: it is read from the environment variable named by token_env at run time."""
    d = HOME / "accounts" / name
    d.mkdir(parents=True, exist_ok=True)
    acct = {"cli": "claude", "dir": str(d), "model": model,
            "env": {"ANTHROPIC_BASE_URL": url.rstrip("/"), "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}}
    if token_env:
        acct["token_env"] = token_env
    save_accounts({name: acct})
    msg = "Saved agent-local model '%s'." % name
    if token_env:
        msg += " Export %s in your shell before running crew." % token_env
    print(msg + " Add it to an agent's 'uses:' line in team.md.")


def cmd_model(name, model):
    """Change the model of an existing account (for example when a model runs out of quota)."""
    acc = load_accounts()
    if name not in acc:
        sys.exit("No account named '%s'. See accounts with: python3 crew.py check" % name)
    save_accounts({name: dict(acc[name], model=model)})
    print("Account '%s' now uses model %s. Takes effect from the next turn." % (name, model))


def cmd_clean():
    """Delete the full call transcripts (they contain prompts and file contents). Board and notes stay."""
    if not DOT.exists():
        sys.exit("Nothing to clean here.")
    removed = 0
    for p in list((DOT / "calls").glob("*")) if (DOT / "calls").exists() else []:
        p.unlink()
        removed += 1
    for p in DOT.glob("last-*.txt"):
        p.unlink()
        removed += 1
    print("Removed %d transcript file(s) from .crew/calls and .crew/last-*.txt." % removed)


def cmd_check():
    global W, DOT
    W = HOME / "check"
    DOT = W / ".crew"
    DOT.mkdir(parents=True, exist_ok=True)
    ok = True
    for name, acct in load_accounts().items():
        if not shutil.which(acct.get("cli", "claude")):
            print("  --   %-12s (%s CLI not installed)" % (name, acct.get("cli")))
            continue
        try:
            text, _ = call_ai(name, acct, "Reply with exactly: PONG", 300)
            good = "PONG" in text.upper()
            print("  %s %-12s" % ("OK  " if good else "??  ", name))
            ok = ok and good
        except Unavailable as e:
            print("  OUT  %-12s %s" % (name, e))
        except Exception as e:
            ok = False
            print("  FAIL %-12s %s" % (name, str(e)[:200]))
    sys.exit(0 if ok else 1)


def main():
    a = sys.argv[1:]
    if not a or a[0] in ("-h", "--help", "help"):
        print(__doc__)
    elif a[0] == "init":
        cmd_init()
    elif a[0] == "run":
        cmd_run()
    elif a[0] == "say" and len(a) > 1:
        cmd_say(" ".join(a[1:]))
    elif a[0] == "status":
        cmd_status()
    elif a[0] == "login" and len(a) == 3:
        cmd_login(a[1], a[2])
    elif a[0] == "local" and len(a) == 4:
        cmd_local(a[1], a[2], a[3])
    elif a[0] == "localclaude" and len(a) in (4, 6) and (len(a) == 4 or a[4] == "--token-env"):
        cmd_localclaude(a[1], a[2], a[3], a[5] if len(a) == 6 else None)
    elif a[0] == "model" and len(a) == 3:
        cmd_model(a[1], a[2])
    elif a[0] == "clean" and len(a) == 1:
        cmd_clean()
    elif a[0] == "check":
        cmd_check()
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
