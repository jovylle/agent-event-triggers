# agent-event-triggers

When something happens, start your agent. A Linear issue is created or labeled, a rule matches, and your harness (Claude Code, Kiro CLI, OpenCode, anything) starts with the issue in its prompt.

Landing page and demo video: https://jovylle.github.io/agent-event-triggers/

- One Python file, standard library only (Python 3.11+).
- Rules in one TOML file.
- Dry-run by default. Nothing runs until you pass `--run`.

## Quickstart

```sh
cp rules.example.toml rules.toml
python3 evtrig.py replay events/sample.json          # offline, shows what would run
export LINEAR_API_KEY=...                            # Linear personal API key
python3 evtrig.py poll-linear                        # dry-run polling every 90 s
python3 evtrig.py --run poll-linear                  # go live
```

Global flags (`--rules`, `--state`, `--run`) go before the command.

## Rules

```toml
[[rule]]
name = "triage-new-bugs"
on   = "linear.issue.created"          # or linear.issue.labeled
when = { team = "ENG", label = "bug" } # every key must match; label means "is one of the issue's labels"
run  = ["claude", "-p", "Triage {issue.identifier}: {issue.title}"]
cwd  = "~/repos/app"
timeout = 600                          # seconds, default 900
```

Placeholders: `{issue.identifier}`, `{issue.title}`, `{issue.url}`, `{issue.team}`, `{issue.creator}`, `{issue.label}` (the label just added, on `labeled` events).

`run` is an argument list, never a shell string, so text from an issue cannot inject commands.

## Event sources

| Command | Needs | Notes |
|---|---|---|
| `replay FILE` | nothing | JSON list of events. Good for testing rules. |
| `poll-linear` | `LINEAR_API_KEY` | No public URL needed. The first poll only records a baseline, so old issues never fire. Emits `created` and `labeled`. |
| `serve` | `LINEAR_WEBHOOK_SECRET`, a public URL | Verifies `Linear-Signature` (HMAC-SHA256) and a 60 s replay window, answers 202 first. Listens on `127.0.0.1:8787`; put a tunnel or proxy in front. |

State (seen events) is kept in `~/.agent-event-triggers/state.json`. A dry run saves no state, so it never marks events as handled.

## Status

v0.1. Tested locally: replay, rule matching, shell-injection safety, webhook signature accept and reject. Not yet run against a live Linear workspace: polling and webhook payload handling follow Linear's documented shapes. Run in dry-run first.

## Safety notes

- Gate Linear webhooks to trusted workspaces: anyone who can create or label an issue can start an agent. Prefer a dedicated label such as `agent` over "every new issue".
- Run agents with the least access they need.

## Alternatives

Activepieces (MIT), Windmill (AGPLv3), Kestra, Trigger.dev, Huginn, and Cyrus (Claude Code as a Linear agent) cover similar ground with more features. This project is the small version.

## License

MIT
