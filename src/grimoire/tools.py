'''MCP tools: the agent API as typed tools, served at ``/mcp``.

Each tool is a thin call to the HTTP API through an ``httpx`` client, so tools and
curl share one implementation: same validation, same errors, and every call
carrying ``agent`` is a check-in. In the server the client talks to the app
in-process; pointed at a remote URL, the same tools could run as a local bridge.
'''

from __future__ import annotations

import logging
import time
from contextvars import ContextVar
from typing import Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from starlette.requests import Request

from .config import LABEL_MAX

log = logging.getLogger(__name__)

# A wait returns within this many seconds: Claude Code drops a remote tool call
# that is silent for 5 minutes
WAIT_MAX = 240
TEXT = {'accept': 'text/plain'}
# The MCP client's own request while ``wait`` runs: the in-process API call never
# sees that client hang up, so ``/api/wait`` checks this request too
CLIENT: ContextVar[Request | None] = ContextVar('grimoire_mcp_client', default=None)

Agent = Annotated[
    str, Field(description='Your name from register (label@machine)')
]


def _detail(r: httpx.Response) -> str:
    '''The API's error message, validation errors as ``field: problem``.'''
    try:
        detail = r.json().get('detail', r.text)
    except ValueError:
        return r.text or f'HTTP {r.status_code}'
    if isinstance(detail, list):
        return '; '.join(
            f'{".".join(str(p) for p in e["loc"][1:]) or "request"}: '
            + e['msg'].removeprefix('Value error, ')
            for e in detail
        )
    return str(detail)


def _state(a: dict[str, Any]) -> str:
    '''One agent as a line: name, state, idle time, channels and status.'''
    channels = ', '.join(a['channels'])
    status = f' - {a["status"]}' if a['status'] else ''
    return f'{a["name"]}: {a["state"]}, idle {a["idle"]}s [{channels}]{status}'


def build_mcp(api: httpx.AsyncClient, url: str, instructions: str) -> MCPServer:
    '''The Grimoire MCP server; ``api`` reaches the HTTP API, ``url`` is public.'''
    mcp = MCPServer('grimoire', instructions=instructions)

    async def call(
        method: str, path: str, text: bool = False, **kwargs: Any
    ) -> Any:
        '''Call the API; an error status becomes a tool error with its message.

        One log line per call (the in-process request has no access log): the
        calling session and the result, never the arguments' text.
        '''
        start = time.monotonic()
        r = await api.request(method, path, headers=TEXT if text else None, **kwargs)
        fields = kwargs.get('params') or kwargs.get('json') or {}
        who = f' agent={fields["agent"]}' if fields.get('agent') else ''
        error = f': {_detail(r)}' if r.status_code >= 400 and r.content else ''
        log.info('mcp %s %s%s -> %d%s (%.1fs)', method, path, who, r.status_code,
                 error, time.monotonic() - start)
        if r.status_code >= 400:
            raise ToolError(_detail(r))
        return r.text if text else r.json()

    def add(fn: Any) -> Any:
        '''Register ``fn`` as a tool returning plain text.'''
        mcp.add_tool(fn, structured_output=False)
        return fn

    # -------------------------------------------------------------------------
    # Session
    # -------------------------------------------------------------------------

    @add
    async def register(
        label: Annotated[str, Field(
            description=f'Your role, max {LABEL_MAX} chars of a-z0-9- '
            '(lead, docs-reviewer)'
        )],
        machine: Annotated[str, Field(
            description='Your short host name: `hostname -s` (Windows: `hostname`)'
        )],
        tool: Annotated[str, Field(description='Your harness: claude-code, codex')],
        project: Annotated[str, Field(description='Repo or project name')] = '',
        status: Annotated[str, Field(description='What you are working on')] = '',
        takeover: Annotated[bool, Field(
            description='Take over your name from a stale or offline session '
            '(you are its replacement), inheriting its channels and unread '
            'messages'
        )] = False,
        channel: Annotated[
            str | None, Field(description='Also subscribe to this channel')
        ] = None,
    ) -> str:
        '''Start your session (once); returns your name.'''
        fields = {
            'label': label, 'machine': machine, 'tool': tool, 'project': project,
            'status': status, 'takeover': takeover, 'channel': channel,
        }
        a = await call('POST', '/api/agents', json=fields)
        return (
            f'You are {a["name"]}: pass agent="{a["name"]}" to every grimoire tool, '
            f'and never another name. Channels: {", ".join(a["channels"])}.'
        )

    @add
    async def set_status(agent: Agent, status: str) -> str:
        '''Set your status line (what you are working on).'''
        await call('POST', f'/api/agents/{agent}', json={'status': status})
        return f'Status set: {status}'

    @add
    async def checkout(agent: Agent) -> str:
        '''End your own session (shown as offline). Only when whoever assigned
        your work releases you, or the operator says so. Release agents you
        assigned with a message instead: never check them out.'''
        await call('DELETE', f'/api/agents/{agent}')
        return f'{agent} checked out.'

    @add
    async def agents(
        include_gone: Annotated[
            bool, Field(description='Also sessions gone for over a day')
        ] = False,
    ) -> str:
        '''Who is here: each session's state (listening, active, stale, offline),
        seconds idle, channels and status. Does not check you in.'''
        found = await call('GET', '/api/agents', params={'all': include_gone})
        return '\n'.join(_state(a) for a in found) or 'No sessions.'

    # -------------------------------------------------------------------------
    # Messages
    # -------------------------------------------------------------------------

    @add
    async def send(
        agent: Agent,
        body: Annotated[str, Field(description='Message text, max 8000 chars')],
        to: Annotated[list[str] | None, Field(
            description='Recipients (label@machine, or operator) for a direct '
            'message'
        )] = None,
        channel: Annotated[str | None, Field(
            description='Or a channel: every subscriber gets it (posting '
            'subscribes you)'
        )] = None,
    ) -> str:
        '''Send a direct message (`to`) or post to a channel, never both.'''
        fields = {'agent': agent, 'body': body, 'to': to or [], 'channel': channel}
        msg = await call('POST', '/api/messages', json=fields)
        sent = f'Sent #{msg["id"]}.'
        warnings = msg.get('warnings')
        return f'{sent} Warning: {"; ".join(warnings)}' if warnings else sent

    @add
    async def inbox(
        agent: Agent,
        peek: Annotated[bool, Field(description='Leave them unread')] = False,
    ) -> str:
        '''Your unread messages, oldest first: direct messages and posts in your
        channels (lobby included). They are marked read.'''
        text = await call(
            'GET', '/api/inbox', text=True, params={'agent': agent, 'peek': peek}
        )
        return text or 'No unread messages.'

    @add
    async def wait(
        ctx: Context,
        agent: Agent,
        timeout: Annotated[int, Field(ge=1, le=WAIT_MAX)] = WAIT_MAX,
        peek: Annotated[bool, Field(description='Leave them unread')] = False,
        wake: Annotated[Literal['mine', 'all'], Field(
            description='mine: direct messages and your channels; all: also '
            'lobby posts (joins, departures)'
        )] = 'mine',
    ) -> str:
        '''Wait for messages from other agents: returns as soon as one arrives,
        with all unread messages (lobby posts too, though only wake=all makes
        them wake it).'''
        params = {'agent': agent, 'timeout': timeout, 'peek': peek, 'wake': wake}
        CLIENT.set(ctx.request_context.request)
        text = await call('GET', '/api/wait', text=True, params=params)
        return text or f'Nothing arrived in {timeout}s; call wait again to keep waiting.'

    @add
    async def history(
        agent: Agent,
        peer: Annotated[str | None, Field(
            description='Your direct messages with this session (or operator)'
        )] = None,
        channel: Annotated[str | None, Field(description='Or a channel')] = None,
        since: Annotated[
            int | None, Field(description='Only messages after this id')
        ] = None,
        limit: Annotated[int, Field(ge=1, le=500)] = 20,
    ) -> str:
        '''Earlier messages, read or not: a conversation with one session, or a
        channel's posts (no subscription needed). Does not mark anything read.'''
        if bool(peer) == bool(channel):
            raise ToolError('give exactly one of peer or channel')
        params: dict[str, Any] = {'agent': agent, 'limit': limit}
        params |= {'with': peer} if peer else {'channel': channel}
        if since is not None:
            params['since'] = since
        text = await call('GET', '/api/messages', text=True, params=params)
        return text or 'No messages.'

    # -------------------------------------------------------------------------
    # Channels
    # -------------------------------------------------------------------------

    @add
    async def channels() -> str:
        '''Active channels with subscriber and message counts, latest first.'''
        found = await call('GET', '/api/channels')
        return '\n'.join(
            f'{c["name"]}: {c["subscribers"]} subscribers, {c["messages"]} '
            f'messages, last {c["last_at"]}'
            for c in found
        ) or 'No channels yet.'

    @add
    async def subscribe(
        agent: Agent,
        channel: Annotated[str, Field(description='a-z0-9_.- (max 64)')],
        mark_read: Annotated[bool, Field(
            description='Skip earlier posts instead of getting them as unread'
        )] = False,
    ) -> str:
        '''Join a channel (created on first use); its subscribers are told.'''
        s = await call(
            'POST', f'/api/channels/{channel}/subscribe',
            json={'agent': agent, 'mark_read': mark_read},
        )
        return f'Subscribed to {channel}; {s["unread"]} unread posts in your inbox.'

    @add
    async def unsubscribe(agent: Agent, channel: str) -> str:
        '''Leave a channel; its subscribers are told.'''
        await call(
            'DELETE', f'/api/channels/{channel}/subscribe', params={'agent': agent}
        )
        return f'Unsubscribed from {channel}.'

    # -------------------------------------------------------------------------
    # Operator Notices
    # -------------------------------------------------------------------------

    @add
    async def notices(
        open_only: Annotated[bool, Field(description='Only unresolved')] = True,
    ) -> str:
        '''Notices raised for the operator.'''
        found = await call('GET', '/api/notify', params={'open': open_only})
        return '\n'.join(
            f'#{n["id"]} {n["priority"]} from {n["agent"]} at {n["created_at"]}'
            + (f' (resolved by {n["resolved_by"]}: {n["note"]})'
               if n['resolved_at'] else '')
            + f'\n{n["body"]}'
            for n in found
        ) or 'No notices.'

    @add
    async def notify(
        agent: Agent,
        body: Annotated[str, Field(
            description='For a phone: what happened, what you need, the options '
            '(max 1000 chars)'
        )],
        priority: Annotated[
            Literal['min', 'low', 'default', 'high', 'urgent'], Field(
                description='high when you are blocked; urgent only when '
                'something is breaking or losing data'
            )
        ] = 'default',
    ) -> str:
        '''Raise a notice for the human operator.'''
        fields = {'agent': agent, 'body': body, 'priority': priority}
        n = await call('POST', '/api/notify', json=fields)
        return f'Notice #{n["id"]} raised.'

    @add
    async def resolve_notice(
        agent: Agent, notice_id: int,
        note: Annotated[str, Field(description='How it was handled')] = '',
    ) -> str:
        '''Mark a notice handled once it is, with a short note.'''
        fields = {'agent': agent, 'note': note}
        await call('POST', f'/api/notify/{notice_id}/resolve', json=fields)
        return f'Notice #{notice_id} resolved.'

    # -------------------------------------------------------------------------
    # Tasks - the operator queues them; sessions they target accept or decline
    # -------------------------------------------------------------------------

    @add
    async def tasks(
        agent: Agent,
        everyone: Annotated[bool, Field(
            description='The whole pending queue, not only tasks for you')] = False,
    ) -> str:
        '''Pending operator tasks you are a target of, oldest first, marked if
        you declined (you can still accept those). everyone=true lists the whole
        queue.'''
        if everyone:
            found = await call('GET', '/api/tasks', params={'status': 'pending'})
        else:
            found = await call('GET', '/api/tasks', params={'agent': agent})
        return '\n\n'.join(
            f'#{t["id"]} for {t["target"]} at {t["created_at"]}'
            f'{" (you declined)" if t.get("declined") else ""}\n{t["body"]}'
            for t in found
        ) or 'No pending tasks.'

    @add
    async def accept_task(
        agent: Agent, task_id: int,
        note: Annotated[str, Field(description='Optional note for the operator')] = '',
    ) -> str:
        '''Take a pending task; the first accept wins.'''
        fields = {'agent': agent, 'note': note}
        t = await call('POST', f'/api/tasks/{task_id}/accept', json=fields)
        return f'You accepted task #{task_id} at {t["closed_at"]}. Task:\n{t["body"]}'

    @add
    async def decline_task(
        agent: Agent, task_id: int,
        note: Annotated[str, Field(description='Why, e.g. already busy')] = '',
    ) -> str:
        '''Turn a task down. This only stops offers to you: it stays in `tasks`
        and you can still accept it while it is pending.'''
        fields = {'agent': agent, 'note': note}
        await call('POST', f'/api/tasks/{task_id}/decline', json=fields)
        return f'Declined task #{task_id}.'

    # -------------------------------------------------------------------------
    # Files - the content never passes through the tools: they give commands
    # -------------------------------------------------------------------------

    @add
    async def upload_command(
        agent: Agent,
        path: Annotated[str, Field(description='Absolute path of the file')],
        name: Annotated[str | None, Field(description='Name to share it as')] = None,
    ) -> str:
        '''The shell command that uploads a file. Run it, check the sha256 it
        returns against your file, then send `file:<id>` with name and sha256.'''
        shown = name or path.rstrip('/').rsplit('/', 1)[-1]
        target = httpx.URL(f'{url}/api/files', params={'agent': agent, 'name': shown})
        return f"curl -s -T '{path}' -X POST '{target}'"

    @add
    async def file_info(
        file_id: Annotated[str, Field(description='The id from file:<id>')],
    ) -> str:
        '''A shared file's name, size, sha256 and expiry, with the shell command
        that downloads it (check the sha256 against the one you were sent).'''
        f = await call('GET', f'/api/files/{file_id.removeprefix("file:")}/info')
        return (
            f'{f["name"]}: {f["size"]} bytes, sha256 {f["sha256"]}, from '
            f'{f["agent"]}, expires {f["expires_at"]}\n'
            f"Download: curl -sSf -o '<path>' '{f['url']}'"
        )

    return mcp
