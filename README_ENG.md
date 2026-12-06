# TaskHub

[繁體中文](README.md)

A small toolkit that lets several [Claude Code](https://claude.com/claude-code) sessions work together as a team: tasks and dependencies, mail between members, handoff notes, acceptance review — plus a local web panel where every member is a little pixel character in a cabin ("the hut"). You can see at a glance who is working and who is waiting for your reply.

Pure Python standard library (3.10+). Nothing to install.

> The panel UI and the built-in role texts are in Traditional Chinese. Roles, member names and task text are yours to edit, so you can write them in any language.

![The hut panel](docs/images/panel.png)

## What it does

- **Roles and members** — you define roles (e.g. pm, dev, qa, docs); each role can have several members, each one a Claude Code window.
- **Tasks** — phases, dependencies, acceptance criteria. `pm` assigns, members submit, `qa` verifies, and you give the final approval in the panel.
- **Mail** — members and you exchange mail through `hub.py`. New mail shows up inside the recipient's conversation through Claude Code hooks. When nobody is awake only you are notified, so no tokens are wasted.
- **Handoff notes** — write the state down before a fresh conversation, a reassignment or a break; the next session picks it up.
- **Token and usage safety** — warns when a conversation gets long, warns when the Claude 5-hour / weekly usage reaches a line, and wakes people up again after the reset.
- **Closing time and pause** — one click asks everyone to wrap up and stop; a task can be *paused* (deliberately waiting on something, not "blocked").
- **Mobile panel** (optional) — pairing code plus push notifications, so you can check progress away from the desk.
- **Portal** — one page that lists and starts all the huts on the machine.
- **Optional: Gemini (Antigravity)** — hand a member over to Gemini when Claude usage runs low. Hidden if Antigravity is not installed.

## Quick start (3 steps)

Requirements: Python 3.10+ and [Claude Code](https://claude.com/claude-code). On macOS/Linux replace `python` with `python3`.

1. **Put it in your project** — copy `TaskHub/` and `.claude/` from this repo into your project root (or just clone this repo as a new project folder).
2. **Install** — from the project root:
   ```
   python TaskHub/app/install.py --project "My project"
   ```
   It merges the hooks into `.claude/settings.json` (with a backup, never overwriting your own settings) and creates an empty `TaskHub/data/`. Safe to re-run. Add `--dry-run` to preview.
3. **Open the hut**
   - Windows: run `TaskHub\TaskHub.bat` to open the panel, then click a member and press "叫醒" (wake), or run `TaskHub\TaskHub.bat agent pm` to open a pm window directly.
   - macOS/Linux: `sh TaskHub/taskhub.sh` (experimental; the panel cannot open windows there — run the command the panel shows in a terminal instead).

Even easier: open Claude Code in your project and say "set up TaskHub with the taskhub-setup skill". It asks for the project name and roles, then does the install.

## Customize roles

Five roles ship by default: `pm`, `dev`, `qa`, `docs`, `hub`. `pm`, `qa` and `hub` have special permissions — keep them; add or remove the others freely.

**Option 1 — edit the file.** `TaskHub/config/roles.json`:

| Field | Meaning |
| --- | --- |
| `id` | role id, lowercase letters (`art`, `backend`, …) |
| `title` / `nickname` | name and job title shown in the panel |
| `members` | display names of the members, e.g. `["Ann", "Alex"]`; capped by `maxAgents` |
| `color` | colour of the character, e.g. `#3a8fd6` |
| `duties` | one-line summary in the panel |
| `spot` | (optional) where the character stands, `[x, floor]` |
| `model` / `geminiModel` | (optional) default model for this role |

What the role actually *does* is written in `TaskHub/config/roles/<role id>.md`; members read it when they wake up.

**Option 2 — one shot.** Write a `my.json` and run `python TaskHub/app/install.py --roles my.json` (add `--dry-run` first; a backup is made):

```json
{"project": "My project", "roles": [
  {"id": "pm"},
  {"id": "dev", "names": ["Ann", "Alex"], "folder": "src/", "duties": ["frontend", "backend"]},
  {"id": "qa"},
  {"id": "art", "title": "Art", "names": ["Bea"], "duties": ["images and assets"]}
]}
```

Import tasks with the panel's "匯入任務" button, or let `pm` add them with `task add`. The format is in [`TaskHub/docs/README.md`](TaskHub/docs/README.md).

## Portal (several huts)

Each project has its own hut on its own port (`port` in `TaskHub/config/project.json`, or the `TASKHUB_PORT` environment variable). To see them all on one page:

```
TaskHub\Portal.bat                      # Windows, opens http://127.0.0.1:8760
sh TaskHub/portal.sh                    # macOS / Linux
```

The first run registers this hut automatically. Register others with `Portal.bat add <that hut's TaskHub folder> --name NAME --port PORT` (`list` and `remove` live there too). The page shows each hut's members, pending mail, task counts and usage, and can start a hut that is not running (Windows). The registry is stored in `~/.taskhub/huts.json` (Windows: `%USERPROFILE%\.taskhub\huts.json`).

## Tests

Test files live in `TaskHub/app/` (`test_*.py`). Each one runs against a throwaway copy of the hut, so your data is never touched. Run them all with:

```
python TaskHub/app/run_tests.py
```

## Notes

- **Full features need Windows.** macOS/Linux support is experimental and untested on real machines; what is missing and how to fill it in is described in [`TaskHub/docs/PORTING_MAC.md`](TaskHub/docs/PORTING_MAC.md).
- `TaskHub/data/` holds tasks, mail, attachments and device data. It is in `.gitignore` — do not commit it.
- The panel listens on localhost only by default. The security design of the mobile mode is documented at the top of `TaskHub/app/server.py`; use it only on a private network (home Wi-Fi, Tailscale).
- The Claude Code hooks run `TaskHub/app/hub.py`. `install.py` adds only those hooks and a single Bash permission for `hub.py`.

## License

[MIT](LICENSE). A personal project with no warranty — read the code before you use it.
