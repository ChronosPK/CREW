# crew

crew runs a small team of AI agents on one goal in one folder. Each agent has its own
personality and takes a turn in order. Agents read and build on each other's work, on the
shared board in `.crew/board.md`.

Agents keep their memory in files, not in one AI session. So when an account runs out of
usage, the agent continues on the next account in its `uses:` line, with its notes and the
board.

crew is a single Python file. It needs Python 3.9 or newer and no packages. It uses the
official `claude` and `codex` command-line tools, or a model server you run yourself.

## Quick start

```bash
cd ~/my-project
python3 /path/to/crew.py init     # creates team.md
# edit team.md: goal, agents, settings
python3 /path/to/crew.py run      # starts, or continues where it stopped
```

Ctrl-C stops the run. `run` again continues.

While it runs:

```bash
python3 crew.py status            # who is working, what they last did, accounts out of usage
python3 crew.py say "use the GPU"  # a message the team sees from the next round
```

## team.md

```markdown
# Goal
What you want, and what "done" looks like.

# Agents
## Thinker
uses: claude
You plan the work, review what the workers produce, and decide the next step.

## Worker
uses: qwen
You do the file reading and the bulk changes. Keep your reports short.

# Settings
rounds: 10
effort: low
context_chars: 12000
```

- Each `## Name` is one agent. Add, remove or rewrite agents freely.
- `uses:` lists the accounts the agent may use, in order of preference.
- `tools:` (optional, agent accounts) limits the tools the agent gets. Default: Bash, Read, Edit, Write, Glob, Grep, Agent, Task.
- `decides:` (optional, `yes`) marks an agent whose sign-off can stop the run. If any agent has
  `decides: yes`, the run stops only when all of those agents say done; otherwise when every agent does.
- `session: fresh` (optional) starts the agent clean on every turn.
- Edits to `team.md` apply from the agent's next turn.
- The run stops when the deciding agents say the goal is done, or after `rounds` rounds.

### Settings

| Setting | Default | Meaning |
|---|---|---|
| `rounds` | 10 | Rounds before the run stops. |
| `parallel` | no | `yes` runs agents at the same time. They share the folder, so keep it `no` unless the work is separate. |
| `turn_minutes` | 20 | Time limit per turn. Raise it for long jobs such as training. |
| `effort` | default | `low`, `medium` or `high`. Lower uses fewer tokens. |
| `context_chars` | 12000 | Size of the progress, board and notes sent each turn. Lower it to save tokens. |
| `web` | no | `yes` allows network access from Codex commands, and lets agent accounts use web search and web fetch, but only if the agent's `tools:` line lists `WebSearch` or `WebFetch`. |
| `codex_sandbox` | normal | `full` for CUDA or system tools that the Codex sandbox blocks. |

## Accounts and models

`claude` and `codex` are your normal logins. Add more with:

```bash
python3 crew.py login claude NAME     # another agent account
python3 crew.py login codex NAME      # another ChatGPT/Codex account
```

Local models:

```bash
# Model served on this machine (Ollama, vLLM). Runs through Codex.
python3 crew.py local NAME http://localhost:11434/v1 MODEL

# Model behind a server that needs a token. Runs through the agent CLI.
export CREW_TOKEN=...                 # set in your shell, never in a file
python3 crew.py localclaude NAME http://server:11434 MODEL --token-env CREW_TOKEN
```

Then check every account and change models when needed:

```bash
python3 crew.py check                 # tests all accounts
python3 crew.py model NAME NEWMODEL   # switch the model of an account
```

If an account runs out of usage, its agents move to the next account in their `uses:` line.
`status` shows which accounts are out, and until when.

## Using a strong model and a cheap one

Put the expensive reasoning on one agent and the bulk work on another:

- The **thinker** runs on a strong account. It plans, checks and decides.
- The **workers** run on cheaper or local models. They read files, make changes and report
  briefly.

## Keeping token use low

- **Route by task.** Planning and review on the strong account. File reading and bulk edits on a
  cheaper or local model.
- **Limit tools per agent.** `tools: Read, Grep, Glob` in an agent's block means only those tools
  are offered to it. Every tool definition is sent on every request, so fewer is cheaper.
- **Keep sessions short.** `session: fresh` makes an agent start clean every turn, which suits
  routine worker tasks. Agents that keep a session carry its history on each turn.
- **Keep outputs short.** The agents are asked for a board under 150 words, notes under 300 and
  progress under 400.
- **Keep the prompt prefix stable.** Goal and personality come first; user messages come last.
  Providers can reuse the stable prefix from cache.
- **Lower effort on routine work.** `effort: low` in Settings for workers.
- **Small context.** `context_chars` sets how much progress, board and notes each turn carries.
- **Stop early.** `rounds` caps the run. Lower it for a first trial.
- **Switch the model, not the session.** Changing a model mid-session re-sends the whole context.
  Use `model` between runs.

## What is stored

Everything is in the project folder, under `.crew/`:

| File | Contents |
|---|---|
| `live.txt` | What the agents are doing right now, for agent and Codex accounts: each message and command, as it happens. Watch it with `tail -f .crew/live.txt`. |
| `chat.md` | The conversation as a chat log: time, agent, account and model, and what was said. Includes your `say` messages. |
| `board.md` | The same summaries as `chat.md`, grouped by round. Used by the agents. |
| `progress.md` | The current project summary: done, in progress, open problems, decisions. |
| `notes/` | Each agent's private notes. |
| `log.txt` | Short status lines. |
| `calls/` | Full prompts and replies, including file contents. Sensitive. |

`python3 crew.py clean` deletes `calls/` and the `last-*.txt` files. The board, progress and notes stay.

## Security

- **Credentials are refused.** Before every turn, crew scans the project folder for private keys,
  cloud and API keys, tokens and similar. If it finds one, it stops before sending anything.
  It prints the file and line, never the value. The scan matches common formats only.
- **Web access is off by default.** Set `web: yes` only when a task needs it.
- **Git:** crew commits to a project's git repository after each turn, unless a credential was
  found. It doesn't push.
- **Agents run commands as your user.** The team is told to stay in the project folder, but
  that is an instruction, not a limit. An agent can read any file your user can read. For
  anything sensitive, run crew under a separate user account or in a sandbox.
- **What leaves your machine:** agents send file contents to the AI account they run on.
  A local model stays on the machine or server you point it to.

Keep `.crew/` and `team.md` out of git. The included `.gitignore` already does this.

## Commands

| Command | Does |
|---|---|
| `init` | Create `team.md`. |
| `run` | Start, or continue. |
| `say "message"` | Send a message to the team. |
| `status` | Show progress and accounts. |
| `login claude\|codex NAME` | Add a login. |
| `local NAME URL MODEL` | Add a model served on this machine. |
| `localclaude NAME URL MODEL [--token-env VAR]` | Add a model through the agent CLI. |
| `model NAME MODEL` | Change an account's model. |
| `check` | Test every account. |
| `clean` | Delete full call transcripts. |

## Tests

```bash
python3 -m unittest discover -s tests
```

The tests use the standard library only and never call an AI.

## License

Apache License 2.0. See `LICENSE`.
