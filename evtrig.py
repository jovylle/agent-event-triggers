#!/usr/bin/env python3
"""agent-event-triggers: when an event happens, start an agent harness.

Event sources: replay (JSON file), poll-linear (Linear GraphQL), serve (Linear webhook).
Rules live in a TOML file. Actions are argv lists, never shell strings, so event
text (an issue title, say) cannot inject shell commands.

Safe by default: nothing runs unless you pass --run. Standard library only (Python 3.11+).
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

LINEAR_URL = "https://api.linear.app/graphql"
STATE_DEFAULT = Path.home() / ".agent-event-triggers" / "state.json"

# ---------------------------------------------------------------- events


def issue_from_linear(node: dict) -> dict:
    """Flatten a Linear issue (GraphQL node or webhook data) into the event shape."""
    labels = node.get("labels") or []
    if isinstance(labels, dict):
        labels = labels.get("nodes", [])
    team = node.get("team") or {}
    creator = node.get("creator") or {}
    return {
        "id": node.get("id", ""),
        "identifier": node.get("identifier", ""),
        "title": node.get("title", ""),
        "url": node.get("url", ""),
        "labels": [l["name"] for l in labels if isinstance(l, dict) and "name" in l],
        "team": team.get("key", ""),
        "creator": creator.get("name", ""),
    }


def make_event(etype: str, issue: dict) -> dict:
    return {"type": etype, "issue": issue}


def event_key(ev: dict, extra: str = "") -> str:
    return f'{ev["type"]}:{ev["issue"].get("id") or ev["issue"].get("identifier")}:{extra}'


# ---------------------------------------------------------------- rules


def lookup(obj: dict, path: str):
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def rule_matches(rule: dict, ev: dict) -> bool:
    if rule.get("on") != ev["type"]:
        return False
    for key, want in (rule.get("when") or {}).items():
        have = lookup(ev, key if "." in key else f"issue.{key}")
        if key == "label":  # shorthand: label is one of issue.labels
            have = ev["issue"]["labels"]
        if isinstance(have, list):
            if want not in have:
                return False
        elif have != want:
            return False
    return True


_TEMPLATE = re.compile(r"\{([a-zA-Z0-9_.]+)\}")


def render(arg: str, ev: dict) -> str:
    def sub(m: re.Match) -> str:
        val = lookup(ev, m.group(1))
        return "" if val is None else str(val)

    return _TEMPLATE.sub(sub, arg)


def run_action(rule: dict, ev: dict, do_run: bool) -> int:
    argv = [render(a, ev) for a in rule["run"]]
    cwd = os.path.expanduser(rule.get("cwd", "."))
    timeout = int(rule.get("timeout", 900))
    shown = " ".join(json.dumps(a) for a in argv)
    if not do_run:
        print(f'  [dry-run] rule "{rule["name"]}" would run in {cwd}: {shown}')
        return 0
    print(f'  [run] rule "{rule["name"]}" in {cwd}: {shown}', flush=True)
    try:
        return subprocess.run(argv, cwd=cwd, timeout=timeout, check=False).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"  [error] {exc}", file=sys.stderr)
        return 1


def load_rules(path: Path) -> list[dict]:
    if not path.exists():
        sys.exit(f"{path} not found. Copy rules.example.toml to rules.toml, or pass --rules FILE.")
    data = tomllib.loads(path.read_text())
    rules = data.get("rule", [])
    for i, r in enumerate(rules):
        for field in ("name", "on", "run"):
            if field not in r:
                sys.exit(f"{path}: rule #{i + 1} is missing '{field}'")
        if not isinstance(r["run"], list) or not all(isinstance(a, str) for a in r["run"]):
            sys.exit(f'{path}: rule "{r["name"]}": run must be a list of strings, not a shell string')
    return rules


def handle(ev: dict, rules: list[dict], seen: set[str], do_run: bool, extra: str = "") -> None:
    key = event_key(ev, extra)
    if key in seen:
        return
    seen.add(key)
    hits = [r for r in rules if rule_matches(r, ev)]
    print(f'event {ev["type"]} {ev["issue"].get("identifier") or ev["issue"].get("id")}: {len(hits)} rule(s) matched')
    for r in hits:
        run_action(r, ev, do_run)


# ---------------------------------------------------------------- state


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"seen": [], "labels": {}, "since": None}


def save_state(path: Path, state: dict, seen: set[str]) -> None:
    state["seen"] = sorted(seen)[-5000:]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(path)


# ---------------------------------------------------------------- sources


def cmd_replay(args, rules):
    events = json.loads(Path(args.file).read_text())
    seen: set[str] = set()
    for ev in events:
        handle(ev, rules, seen, args.run)


LINEAR_QUERY = """
query($since: DateTimeOrDuration!) {
  issues(filter: {updatedAt: {gt: $since}}, orderBy: updatedAt, first: 50) {
    nodes { id identifier title url createdAt updatedAt
            labels { nodes { name } } team { key } creator { name } }
  }
}"""


def linear_query(key: str, since: str) -> list[dict]:
    body = json.dumps({"query": LINEAR_QUERY, "variables": {"since": since}}).encode()
    req = urllib.request.Request(
        LINEAR_URL, data=body, headers={"Content-Type": "application/json", "Authorization": key}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.load(resp)
    if "errors" in payload:
        raise RuntimeError(payload["errors"])
    return payload["data"]["issues"]["nodes"]


def cmd_poll_linear(args, rules):
    key = os.environ.get("LINEAR_API_KEY")
    if not key:
        sys.exit("Set LINEAR_API_KEY (a Linear personal API key). It is read from the environment only.")
    state_path = Path(args.state)
    state = load_state(state_path)
    seen = set(state["seen"])
    first_run = state["since"] is None
    since = state["since"] or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"polling Linear every {args.interval}s ({'RUN' if args.run else 'dry-run'})")
    while True:
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            for node in linear_query(key, since):
                issue = issue_from_linear(node)
                old = state["labels"].get(issue["id"])
                state["labels"][issue["id"]] = issue["labels"]
                if first_run:
                    continue  # baseline only: never fire on history
                if old is None:
                    handle(make_event("linear.issue.created", issue), rules, seen, args.run)
                else:
                    for label in sorted(set(issue["labels"]) - set(old)):
                        ev = make_event("linear.issue.labeled", {**issue, "label": label})
                        handle(ev, rules, seen, args.run, extra=label)
            since, first_run = started, False
            state["since"] = since
            if args.run:  # a dry run must not mark events as handled
                save_state(state_path, state, seen)
        except Exception as exc:  # keep polling through network blips
            print(f"poll error: {exc}", file=sys.stderr)
        if args.once:
            return
        time.sleep(args.interval)


def normalize_webhook(payload: dict) -> dict | None:
    if payload.get("type") != "Issue":
        return None
    issue = issue_from_linear(payload.get("data", {}))
    if payload.get("action") == "create":
        return make_event("linear.issue.created", issue)
    if payload.get("action") == "update" and "labelIds" in (payload.get("updatedFrom") or {}):
        return make_event("linear.issue.labeled", issue)
    return None


def cmd_serve(args, rules):
    secret = os.environ.get("LINEAR_WEBHOOK_SECRET", "").encode()
    if not secret:
        sys.exit("Set LINEAR_WEBHOOK_SECRET (the signing secret of the Linear webhook).")
    state_path = Path(args.state)
    state = load_state(state_path)
    seen = set(state["seen"])

    class Hook(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 1_000_000))
            sig = self.headers.get("Linear-Signature", "")
            good = hmac.new(secret, raw, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, good):
                self.send_response(401)
                self.end_headers()
                return
            payload = json.loads(raw or b"{}")
            ts = payload.get("webhookTimestamp")
            if ts and abs(time.time() * 1000 - ts) > 60_000:  # replay window
                self.send_response(401)
                self.end_headers()
                return
            self.send_response(202)  # answer first, agents take minutes
            self.end_headers()
            ev = normalize_webhook(payload)
            if ev:
                handle(ev, rules, seen, args.run, extra=self.headers.get("Linear-Delivery", ""))
                if args.run:
                    save_state(state_path, state, seen)

        def log_message(self, *a):
            pass

    print(f"listening on {args.host}:{args.port} ({'RUN' if args.run else 'dry-run'})")
    HTTPServer((args.host, args.port), Hook).serve_forever()


# ---------------------------------------------------------------- cli


def main() -> None:
    p = argparse.ArgumentParser(prog="evtrig", description=__doc__.splitlines()[0])
    p.add_argument("--rules", default="rules.toml", help="rules file (default: rules.toml)")
    p.add_argument("--state", default=str(STATE_DEFAULT))
    p.add_argument("--run", action="store_true", help="actually run actions (default: dry-run)")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("replay", help="feed events from a JSON file")
    r.add_argument("file")
    pl = sub.add_parser("poll-linear", help="poll Linear for new issues and labels")
    pl.add_argument("--interval", type=int, default=90)
    pl.add_argument("--once", action="store_true")
    s = sub.add_parser("serve", help="receive Linear webhooks")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8787)
    args = p.parse_args()
    rules = load_rules(Path(args.rules))
    {"replay": cmd_replay, "poll-linear": cmd_poll_linear, "serve": cmd_serve}[args.cmd](args, rules)


if __name__ == "__main__":
    main()
