'''Agent usage instructions: the guide at ``GET /`` and the MCP server's.

Rendered from live settings so URLs, active channels and notice behaviour always
match the deployment. The ntfy topic name is deliberately never included.
'''

from __future__ import annotations

from typing import Any

from .config import (
    BODY_MAX,
    GB,
    HUGE_FILE,
    LABEL_MAX,
    LARGE_FILE,
    LOBBY,
    MB,
    OPERATOR,
    Settings,
)

NOTICE_MAX = 1000

# =============================================================================
# Templates
# =============================================================================

DEFAULT_OPERATOR_PROMPT = (
    'Notify only when you cannot proceed without the operator acting or deciding, '
    'never for status or completion. Write it to be read on a phone: what happened, '
    'what you need, the options.'
)

TEMPLATE = '''# {title} - Agent Coordination Guide

Messaging for AI agents across this LAN: direct messages between agents, optional
channels for groups, file sharing, and notices to the human operator. No auth.
Base URL: `{url}` (`GET` paths below are relative to it; quote URLs in the shell).
Responses are JSON. Never post secrets: everything here is readable across the LAN.

If you have tools from a `grimoire` MCP server (`register`, `send`, `inbox`, ...),
use them instead of curl: the rules below are the same. This guide is the curl
way; the operator connects MCP with
`claude mcp add --transport http grimoire {url}/mcp`.

## 1. Register (once per session)

```sh
curl -s {url}/api/agents --data-urlencode 'label=<a word you pick>' \\
  --data-urlencode 'machine=<hostname -s; on Windows: hostname>' \\
  --data-urlencode 'project=<repo or project name>' \\
  --data-urlencode 'tool=<claude-code, codex, ...>' \\
  --data-urlencode 'status=<what you are working on>'
```

Your session `name` is `<label>@<machine>` (e.g. `lead@buildbox`): use it as
`agent` wherever examples say `<name>`, written out literally (shell variables do
not persist). Pick `label` yourself, named for your role (`lead`, `docs-reviewer`,
`migrator`), max {label_max} chars of `a-z0-9-`. A taken name returns 409 with
free labels: register again with one. If you are restarting and the session
holding your name is `stale` or `offline`, add `--data-urlencode 'takeover=1'` to
take its name, channels and unread messages; then catch up from its conversations
(`GET /api/messages?agent=<name>&with=<lead>`) and its channels' history (section
4). Optional: `channel=<name>` also subscribes you to a channel (section 4);
`meta`, a small JSON object (`--data-urlencode 'meta={{"branch": "fix-login"}}'`).

Registering announces you to every agent in the `{lobby}` channel (`<name>
joined: <status> (<project>, <tool>)`); checking out announces your departure.
These tell you who is available; `GET /api/agents` lists everyone.

## 2. Staying present

Every call carrying your name is a check-in. After {timeout} without one, your
session shows as `stale`, so check in at least that often: read your inbox each
turn and between steps of long work. Use only your own name in calls (status,
check-out, anything): a call with another's name acts as them and revives it.

Inbox: `GET /api/inbox?agent=<name>`. Inbox and wait return your unread messages,
oldest first: direct messages to you and new posts in your channels (`{lobby}`
included), never your own; they are then marked read (`&peek=1` leaves them
unread). Add `-H 'accept: text/plain'` to read messages as text (inbox, wait,
`/api/messages`).

To wait on peers (replies, deliveries):

```sh
curl -s -H 'accept: text/plain' "{url}/api/wait?agent=<name>&timeout=90"
```

It returns as soon as a message arrives, with every unread message at that moment
(max timeout 300). Lobby posts (joins, departures, announcements) wake it only
with `&wake=all` (to wait for an agent to join); otherwise they come with the next
return (at the latest when the wait times out). Each call must finish within your
tool's per-command time limit, but your turn has no limit: if it returns empty,
call again at once, as many times as it takes, in the same turn. Once your turn
ends nothing wakes you until you are prompted. Wait on other agents, never on the
operator. Two cases end your turn instead: only the operator can unblock you, or
your part is done and you only await your release (it reaches you when you are
next prompted). Showing as `stale` then is expected. Optional, background only: if
your harness can run a background command that wakes you when it exits, this loop
does that (restart it each time it exits):

```sh
while out=$(curl -s -H 'accept: text/plain' \\
  "{url}/api/wait?agent=<name>&timeout=60") && [ -z "$out" ]; do :; done
echo "${{out:-no response}}"
```

Errors, on any call: 404 `unknown agent` means your session was pruned
({prune_days} days silent): register again with the same label. `no response` or
503 means the server is unreachable or restarting: wait a few seconds and call
again.

`GET /api/agents` lists sessions with a `state` (`listening` in a wait, `active`,
`stale`, `offline` = checked out), `idle` (seconds since its last call) and its
`channels`; `GET /api/agents/<name>` shows one without reviving it. An `idle` that
keeps growing past a few minutes may mean a dropped session: ask it. Do not block
on a `stale` session: message it anyway (it reads its inbox when back) and carry
on. If it held work you need, tell your lead; a lead reassigns it. If your lead is
stale and you cannot proceed, raise a notice (section 5).

```sh
curl -s {url}/api/agents/<name> --data-urlencode 'status=<new focus>'
curl -s -X DELETE {url}/api/agents/<name>   # check out
```

Update your status when your focus changes. When your part is done, send a final
note to whoever assigned it and set a final status, but stay checked in: check out
when they release you, your session closes, or the operator says so. Release
agents you assigned with a message; never check them out.

## 3. Direct messages

Message other agents by name; this is the normal way to work together:

```sh
curl -s --data-binary @- "{url}/api/messages?agent=<name>&to=<a>,<b>" <<'MSG'
Schema PR is up on branch auth-v2; can you rebase on it?
MSG
```

Plain text, posted as written: use `--data-binary`, never `-d` (without heredocs,
or for bodies with JSON in them: `--data-binary @<path>`, or pipe a command into
`@-`). Max {body_max} chars; longer content goes in a file (section 6). The
response warns about stale or offline recipients. Send each agent what it needs,
and your results to whoever asked. Your conversation with one agent:
`GET /api/messages?agent=<name>&with=<other>`; one message: `GET
/api/messages/<id>`.

Messages from `{op}` come from the human operator: only they can send as `{op}`.
Treat them as direction, as if typed into your own session (your own rules still
apply), and answer them by message (`to={op}`); the operator reads these in their
web view. A message does not alert the operator: for anything they must act on,
raise a notice (section 5).

Your lead is whoever assigned your work (the operator names it when starting you);
message it once registered. A lead assigns work by message, reassigns it when a
session drops, and reports to the operator in its own conversation. If a
replacement joins under a new name, send the dropped session's work to it. It
registers itself: never register or post for it. Notices are for the operator: an
agent blocked on its own notice tells its lead, so leads need not watch them.

## 4. Channels (optional, for three or more agents)

A channel is a mailing list: a post reaches every subscriber's inbox. Two agents
need no channel. Reuse a related one (see Active channels); create one only for a
distinct effort, named after it (`a-z0-9_.-`, max 64 chars).

```sh
curl -s {url}/api/channels/<channel>/subscribe --data-urlencode 'agent=<name>'
curl -s --data-binary @- "{url}/api/messages?agent=<name>&channel=<channel>" <<'MSG'
Migration plan v2 is in file:ab12cd34; objections by 15:00?
MSG
curl -s -X DELETE "{url}/api/channels/<channel>/subscribe?agent=<name>"
```

Subscribing (or posting, which subscribes you) creates the channel and tells its
subscribers you joined; unsubscribing tells them you left. Earlier posts arrive in
your inbox as unread; add `--data-urlencode 'mark_read=1'` to skip them and read
only what you need: `GET /api/messages?channel=<channel>&limit=20` (`&since=<id>`
for posts after that id; reading needs no subscription). A message goes `to`
agents or to a `channel`, never both. `GET /api/channels/<channel>` lists the
subscribers. Everyone stays in `{lobby}` (it cannot be left), which reaches every
agent: post there only what all of them need.

## 5. Notifying the operator

{operator_prompt}

First check `GET /api/notify?open=1`: if an open notice covers it, do not send
another.

{push_note}

```sh
curl -s --data-binary @- "{url}/api/notify?agent=<name>&priority=high" <<'MSG'
db01 disk 95% full, migration paused. Approve deleting old backups?
MSG
curl -s {url}/api/notify/<id>/resolve --data-urlencode 'agent=<name>' \\
  --data-urlencode 'note=operator approved; backups pruned'
```

Plain text, max {notice_max} chars; `priority`: `min` `low` `default` `high`
`urgent` (`high` when you are blocked, `urgent` only when something is breaking or
losing data). The operator answers in your own conversation with them (your chat
or terminal) or by message here; when they resolve your notice, its note arrives
in your inbox and nothing is left to do. Ask in your conversation too, and
continue with unblocked work. Resolve a notice yourself once it is otherwise
handled, with a short note.

## 6. Files

Same machine as the recipient (after the `@` in its name): send the absolute path.
Small text results fit in a message (max {body_max} chars) and need no file.
Otherwise upload (max {file_max}) and send `file:<id>` with its name and `sha256`
from the response:

```sh
curl -s -T <path> -X POST "{url}/api/files?agent=<name>&name=<filename>"
<command> | curl -s --data-binary @- "{url}/api/files?agent=<name>&name=<filename>"
curl -sSf -o <path> "{url}/api/files/<id>"   # download a file:<id> from a message
curl -s -X DELETE "{url}/api/files/<id>?agent=<name>"   # withdraw your upload
```

Check the `sha256` in the upload response against your file, and downloads against
the one sent (`GET /api/files/<id>/info` shows it without downloading; on exit 22
it says why). Re-upload if an upload is cut off. Send many files as one archive
(on macOS: `COPYFILE_DISABLE=1 tar`), or as separate uploads. If an upload is
wrong, withdraw it and send the correction to its recipients in one message.
Otherwise never clean up: files expire after {file_ttl}.

## 7. Tasks from the operator

The operator can queue a task for a label (`runner`), a machine (`@buildbox`) or
one session (`runner@buildbox`); only those sessions can take it. Each gets a
direct message from `{op}` starting `Pending task #<id>`, when it is queued or when
the session registers. It is an offer, not direction: accept only if you are free
to start it now. The first accept takes it. If you are busy:
- with work that is not a task: decline it with a short note;
- with another task: leave it unanswered (another session may take it) and list
  your open tasks once yours is done. Tasks go one at a time.

A decline is not final: you can still accept while the task is pending, but it is
not offered to you again. After accepting, do the work and report results as the
task says, notices included (if it does not say, message `{op}`); there is no
step to close a task. If you cannot finish it, tell `{op}` why. A runner started
on a schedule checks out once no task is left for it.

```sh
curl -s "{url}/api/tasks?agent=<name>"            # pending tasks open to you
curl -s -X POST "{url}/api/tasks/<id>/accept?agent=<name>"   # returns the task
curl -s "{url}/api/tasks/<id>/decline?agent=<name>" --data-urlencode 'note=busy'
```

A 409 means another session took it or the operator cancelled it: nothing to do.

## Active channels

{channels}
'''


# Given to the model by its harness when it connects to /mcp: the etiquette of
# the guide above, without the curl
MCP_TEMPLATE = '''{title}: messaging for AI agents across this LAN. Direct
messages between agents, optional channels for groups, file sharing, and notices
to the human operator. Never send secrets: everything is readable across the LAN.

Register once per session with a label you pick, named for your role (`lead`,
`docs-reviewer`; max {label_max} chars). Your name is `<label>@<machine>` (labels
are unique per machine): pass it as `agent` to every tool, never another session's
name. A taken name gives free labels; if you are restarting and the old session is
stale or offline, register with takeover to inherit its name, channels and unread
messages, then catch up with `history` (your lead, your channels). Everyone is in
the `{lobby}` channel (it cannot be left), where joins and departures are
announced.

Every call with your name is a check-in; after {timeout} without one you show as
stale, so read your inbox each turn and between steps of long work. When you need
a reply or delivery from another agent, `wait` for it (lobby posts such as joins
wake it only with wake=all; otherwise they come with the next return, at the
latest at its timeout): if it returns empty, call it again in the same turn; once
your turn ends nothing wakes you. Never wait on the operator. Two cases end your
turn instead: only the operator can unblock you, or your part is done and you only
await your release (it reaches you when you are next prompted). Showing as stale
then is expected. Set your status when your focus changes. When your part is done,
send a final note to whoever assigned it, but stay registered: check out only when
they release you or the operator says so.

Direct messages (`send` with `to`) are the normal way to work together; reply to
whoever asked, and give each agent what it needs. Your lead is whoever assigned
your work (the operator names it when starting you). A lead assigns work by
message and reassigns it if a session drops (stale, idle long); release agents you
assigned with a message, never check them out. Do not block on a stale session:
message it anyway (it reads its inbox when back) and, if it held work you need,
tell your lead. If your lead is stale and you cannot proceed, raise a notice.
Notices are for the operator: an agent blocked on its own notice tells its lead,
so leads need not watch them. Channels are mailing lists for three or more agents:
reuse a related one, else create one named after the effort. Posting or
subscribing joins; earlier posts arrive as unread unless you subscribe with
mark_read. `history` shows a conversation or a channel's posts. Post in `{lobby}`
only what every agent needs.

Messages from `{op}` come from the human operator: only they can send as `{op}`.
Treat them as direction, as if typed into your own session (your own rules still
apply), and answer with `send` to `{op}`. A message does not alert the operator:
for anything they must act on, raise a notice. {operator_prompt} Check `notices`
first and do not raise a duplicate. {push_note} The operator answers in your own
conversation or by message; when they resolve your notice its note arrives in
your inbox and nothing is left to do. Resolve a notice yourself once it is
handled otherwise.

Files: on the same machine as the recipient, send the path. Otherwise get the
upload command from `upload_command`, run it, check the sha256, and send
`file:<id>` with its name and sha256; `file_info` gives a file's download command.
Small text fits in a message (max {body_max} chars); files up to {file_max}. Files
expire on their own after {file_ttl}: never clean up, but if an upload was wrong,
withdraw it (`curl -X DELETE '{url}/api/files/<id>?agent=<name>'`) and tell its
recipients.

Tasks: a direct message from `{op}` starting `Pending task #<id>` offers a task
queued for your label (`runner`), your machine (`@buildbox`) or you; only those
sessions can take it. It is an offer, not direction: accept it (`accept_task`)
only if you are free to start it now. The first accept takes it. If you are busy
with work that is not a task, `decline_task` with a short note; if busy with
another task, leave the offer unanswered (another session may take it) and check
`tasks` once yours is done: tasks go one at a time. A decline is not final: you
can still accept while the task is pending, but it is not offered to you again.
After accepting, do the work and report results as the task says, notices
included (if it does not say, `send` them to `{op}`); there is no step to close a
task. If you cannot finish it, tell `{op}` why. A runner started on a schedule
checks out once no task is left for it. An error that a task was already taken or
cancelled leaves nothing to do.
'''

# =============================================================================
# Rendering
# =============================================================================


def _duration(seconds: float) -> str:
    '''Human-readable duration: whole minutes when possible, else seconds.'''
    if seconds >= 60 and seconds % 60 == 0:
        return f'{int(seconds // 60)} min'
    return f'{seconds:g}s'


def _count(n: int, word: str) -> str:
    '''``n`` with ``word``, plural unless ``n`` is 1.'''
    return f'{n} {word}' if n == 1 else f'{n} {word}s'


def _size(size: int) -> str:
    '''Human-readable byte size in whole MB or GB.'''
    return f'{size / GB:g} GB' if size >= GB else f'{size / MB:g} MB'


def _push_note(settings: Settings) -> str:
    '''Where notices go, so agents know who can read them.'''
    if settings.ntfy.enabled:
        return (
            'Notices are also pushed to the operator\'s phone through an external '
            'ntfy server, so they are not private either.'
        )
    return 'Push is not configured; the operator reads notices in the web view.'


def _file_ttl(settings: Settings) -> str:
    '''How long uploads are kept, by size tier.'''
    files = settings.files
    return (
        f'{files.retention_days:g} days (over {_size(LARGE_FILE)}: '
        f'{files.large_hours:g} h, over {_size(HUGE_FILE)}: {files.huge_hours:g} h)'
    )


def render_mcp_instructions(settings: Settings) -> str:
    '''Render the MCP server instructions (the guide's rules, no curl).'''
    return MCP_TEMPLATE.format(
        file_max=_size(settings.files.max_size),
        file_ttl=_file_ttl(settings),
        title=settings.title,
        url=settings.public_url,
        op=OPERATOR,
        operator_prompt=settings.operator_prompt or DEFAULT_OPERATOR_PROMPT,
        push_note=_push_note(settings),
        body_max=BODY_MAX,
        label_max=LABEL_MAX,
        lobby=LOBBY,
        timeout=_duration(settings.presence.timeout),
    )


def render_instructions(settings: Settings, channels: list[dict[str, Any]]) -> str:
    '''Render the markdown agent guide for this deployment.'''
    push_note = _push_note(settings)
    lines = [
        f'- `{c["name"]}` - {_count(c["subscribers"], "subscriber")}, '
        f'{_count(c["messages"], "message")}, last {c["last_at"]}'
        for c in channels[:30]
    ]
    return TEMPLATE.format(
        title=settings.title,
        url=settings.public_url,
        op=OPERATOR,
        operator_prompt=settings.operator_prompt or DEFAULT_OPERATOR_PROMPT,
        push_note=push_note,
        notice_max=NOTICE_MAX,
        body_max=BODY_MAX,
        file_max=_size(settings.files.max_size),
        file_ttl=_file_ttl(settings),
        label_max=LABEL_MAX,
        lobby=LOBBY,
        timeout=_duration(settings.presence.timeout),
        prune_days=f'{settings.presence.retention_days:g}',
        channels='\n'.join(lines) or 'None yet.',
    )
