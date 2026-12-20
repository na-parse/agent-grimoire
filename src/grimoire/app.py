'''FastAPI application: agent API, self-describing instructions and operator UI.'''

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import string
import time
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import parse_qs, quote

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from starlette.requests import ClientDisconnect

from .config import (
    AGENT_RE,
    BODY_MAX,
    CHANNEL_RE,
    LABEL_MAX,
    LABEL_RE,
    LOBBY,
    MACHINE_MAX,
    MACHINE_RE,
    OPERATOR,
    TASK_MAX,
    Settings,
    load_settings,
)
from .db import GrimoireDB
from .files import FileStore
from .instructions import NOTICE_MAX, render_instructions, render_mcp_instructions
from .ntfy import NtfyNotifier
from .tools import CLIENT, build_mcp
from .ui import (
    FAVICON_SVG,
    Nav,
    render_agents,
    render_channel,
    render_channels,
    render_files,
    render_inbox,
    render_login,
    render_overview,
    render_tasks,
)

log = logging.getLogger(__name__)

Priority = Literal['min', 'low', 'default', 'high', 'urgent']
MAX_WAIT = 300.0
# open waits check this often whether their client has gone
DISCONNECT_CHECK = 5.0
# a wait woken by a message lingers this long so a burst comes back together
BATCH_DELAY = 0.5
META_MAX = 2000
NAME_CHARS = string.ascii_lowercase + string.digits
LIVE = ('listening', 'active')
BAD_NAME = 'invalid agent name; register with POST /api/agents to get one'
BAD_CHANNEL = 'invalid channel name; use a-z0-9_.- (max 64)'
# Default sidebar/list cap for the operator UI
UI_AGENTS = 30
# Stale/offline sessions stay in the default agent list this long
RECENT = 24 * 3600.0
# Seconds between file garbage collection passes
FILES_GC_INTERVAL = 600.0
FILE_ID_LEN = 8
# Largest message/notice request body read (bytes); covers BODY_MAX in any encoding
REQUEST_MAX = 64 * 1024
# Operator sign-in: a browser cookie derived from the token, kept this long
SESSION_COOKIE = 'grimoire_operator'
SESSION_DAYS = 30
SIGN_IN_FIRST = 'sign in as the operator first'
OPERATOR_ONLY = 'operator only: send the operator token as Authorization: Bearer'
BAD_TARGET = (
    'target must be a worker label (runner), a machine (@buildbox) or one '
    'session (runner@buildbox)'
)


def _slug(text: str) -> str:
    '''Lowercase ``a-z0-9-`` form of a host name for session names.'''
    slug = re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')
    return slug[:MACHINE_MAX].strip('-')


def _token(length: int) -> str:
    '''Random ``a-z0-9`` string (file ids).'''
    return ''.join(secrets.choice(NAME_CHARS) for _ in range(length))


def _names(csv: str) -> list[str]:
    '''Split a comma-separated name list from a query string.'''
    return [n.strip() for n in csv.split(',') if n.strip()]


def _where(msg: dict[str, Any]) -> str:
    '''Where a message went, for the log: ``channel <name>`` or ``to <names>``.'''
    if msg['channel']:
        return f"channel {msg['channel']}"
    return f"to {','.join(msg['recipients'])}"


def _ids(msgs: list[dict[str, Any]]) -> str:
    '''Message ids for the log (a range past a few).'''
    if len(msgs) > 5:
        return f"#{msgs[0]['id']}..#{msgs[-1]['id']} ({len(msgs)})"
    return ','.join(f"#{m['id']}" for m in msgs)


def _client(request: Request) -> str:
    '''The caller's address, for the log.'''
    return request.client.host if request.client else '?'


def _as_text(msgs: list[dict[str, Any]]) -> str:
    '''Messages as plain text: a ``=== #<id> from ... to ... at ...`` line, then
    the body. ``to`` is ``#<channel>`` or the recipients (older posts: both).'''
    blocks = []
    for m in msgs:
        to = [*m['recipients'], *([f'#{m["channel"]}'] if m['channel'] else [])]
        head = f'=== #{m["id"]} from {m["agent"]} to {",".join(to)}'
        blocks.append(f'{head} at {m["created_at"]}\n{m["body"]}\n')
    return '\n'.join(blocks)


def _check_channel(name: str) -> str:
    '''Validate a channel name.'''
    if not CHANNEL_RE.match(name):
        raise ValueError(BAD_CHANNEL)
    return name


def _split_target(target: str) -> tuple[str | None, str | None]:
    '''A task target as (label, machine): ``label``, ``@machine`` or both.'''
    label, at, machine = target.partition('@')
    return label or None, machine if at else None


def _targets(task: dict[str, Any], name: str) -> bool:
    '''True if session ``name`` is one of the task's targets.'''
    label, _, machine = name.partition('@')
    return task['label'] in (None, label) and task['machine'] in (None, machine)


def _ago(seconds: float) -> str:
    '''ISO-8601 UTC timestamp ``seconds`` in the past (matches db timestamps).'''
    then = datetime.now(UTC) - timedelta(seconds=seconds)
    return then.isoformat(timespec='seconds')


# =============================================================================
# Request Models - bodies are JSON, plain text (messages, notices) or form fields
# =============================================================================


async def _read_body(request: Request) -> tuple[str, bytes, str]:
    '''Read a capped request body: its content type, raw bytes and UTF-8 text.

    The text is empty for JSON bodies, which pydantic decodes itself.
    '''
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > REQUEST_MAX:
            raise HTTPException(413, f'request body exceeds {REQUEST_MAX} bytes')
    kind = request.headers.get('content-type', '').split(';')[0].strip().lower()
    if kind == 'application/json':
        return kind, bytes(raw), ''
    try:
        return kind, bytes(raw), raw.decode()
    except UnicodeDecodeError as exc:
        raise HTTPException(422, 'body must be UTF-8 text') from exc


def _validate[M: BaseModel](model: type[M], data: dict[str, Any] | bytes) -> M:
    '''Validate a dict or raw JSON, reporting errors like FastAPI's own.'''
    try:
        if isinstance(data, bytes):
            return model.model_validate_json(data)
        return model.model_validate(data)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_url=False)) from exc


async def parse_body[M: BaseModel](
    request: Request, model: type[M], **fields: Any
) -> M:
    '''Validate a JSON body, or a plain-text ``body`` plus query ``fields``.

    ``content-type: application/json`` selects JSON; anything else (curl's default
    included) is the raw UTF-8 body text.
    '''
    kind, raw, text = await _read_body(request)
    if kind == 'application/json':
        return _validate(model, raw)
    given = {k: v for k, v in fields.items() if v is not None}
    return _validate(model, {**given, 'body': text.strip()})


async def parse_fields[M: BaseModel](request: Request, model: type[M]) -> M:
    '''Validate a JSON body, or form fields plus query parameters.

    Form bodies (``curl --data-urlencode 'status=...'``) avoid JSON quoting in the
    shell; ``meta`` is then a JSON object string. A body that looks like JSON is
    read as JSON whatever its content type (``curl -d '{...}'`` sends a form type).
    Unknown body keys are rejected with the allowed list, so a typo never silently
    does nothing; query parameters that are not fields (``?agent=``) are ignored.
    '''
    kind, raw, text = await _read_body(request)
    fields = model.model_fields
    query = {k: v for k, v in request.query_params.items() if k in fields}
    if kind == 'application/json' or text.lstrip().startswith('{'):
        try:
            body = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(422, f'body is not valid JSON: {exc}') from exc
        if not isinstance(body, dict):
            raise HTTPException(422, 'JSON body must be an object')
    else:
        body = {k: v[-1] for k, v in parse_qs(text, keep_blank_values=True).items()}
        if 'meta' in body:
            try:
                body['meta'] = json.loads(body['meta'])
            except json.JSONDecodeError as exc:
                raise HTTPException(422, 'meta must be a JSON object') from exc
    unknown = sorted(set(body) - set(fields))
    if unknown:
        allowed = ', '.join(n for n, f in fields.items() if not f.deprecated)
        raise HTTPException(422, f'unknown fields {unknown}; allowed: {allowed}')
    return _validate(model, {**query, **body})



def _check_agent(name: str) -> str:
    '''Validate a session name format (``operator`` can never match).'''
    if not AGENT_RE.match(name):
        raise ValueError(BAD_NAME)
    return name


def _check_meta(meta: dict[str, Any] | None) -> dict[str, Any] | None:
    '''Cap the size of free-form agent metadata.'''
    if meta is not None and len(json.dumps(meta)) > META_MAX:
        raise ValueError(f'meta too large (max {META_MAX} chars as JSON)')
    return meta


# Unknown fields are rejected so a typo never silently does nothing. ``mode`` is
# accepted and ignored: older guides had agents send it.
STRICT = ConfigDict(extra='forbid')
LEGACY_MODE = Field(default=None, deprecated='presence modes were removed; ignored')


class PostIn(BaseModel):
    '''Body for ``POST /api/messages``: a direct message (``to``) or a channel post.'''

    model_config = STRICT

    agent: str
    channel: str | None = None
    body: str = Field(min_length=1, max_length=BODY_MAX)
    to: list[str] = Field(default_factory=list)

    _agent = field_validator('agent')(_check_agent)
    _channel = field_validator('channel')(
        lambda v: None if v is None else _check_channel(v)
    )

    @model_validator(mode='after')
    def _one_target(self) -> PostIn:
        if bool(self.channel) == bool(self.to):
            raise ValueError(
                'give exactly one of to=<names> (a direct message) or '
                'channel=<name> (a post to its subscribers)'
            )
        return self

    @field_validator('to')
    @classmethod
    def _to(cls, v: list[str]) -> list[str]:
        bad = [n for n in v if n != OPERATOR and not AGENT_RE.match(n)]
        if bad:
            raise ValueError(f'invalid recipient names: {bad}')
        return v


class NoticeIn(BaseModel):
    '''Body for ``POST /api/notify``.'''

    model_config = STRICT

    agent: str
    body: str = Field(min_length=1, max_length=NOTICE_MAX)
    priority: Priority = 'default'

    _agent = field_validator('agent')(_check_agent)


class ResolveIn(BaseModel):
    '''Body for ``POST /api/notify/{id}/resolve``.'''

    model_config = STRICT

    agent: str
    note: str = Field(default='', max_length=500)

    _agent = field_validator('agent')(_check_agent)


class SubscribeIn(BaseModel):
    '''Body for ``POST /api/channels/{channel}/subscribe``.'''

    model_config = STRICT

    agent: str
    mark_read: bool = False

    _agent = field_validator('agent')(_check_agent)


class TaskIn(BaseModel):
    '''Body for ``POST /api/tasks`` (operator only).'''

    model_config = STRICT

    target: str
    body: str = Field(min_length=1, max_length=TASK_MAX)

    @field_validator('target')
    @classmethod
    def _target(cls, v: str) -> str:
        v = v.strip().lower()
        label, machine = _split_target(v)
        if not (label or machine) or (
            (label and not LABEL_RE.match(label))
            or (machine is not None and not MACHINE_RE.match(machine))
        ):
            raise ValueError(BAD_TARGET)
        return v


class TaskAnswerIn(BaseModel):
    '''Body for ``POST /api/tasks/{id}/accept`` and ``.../decline``.'''

    model_config = STRICT

    agent: str
    note: str = Field(default='', max_length=500)

    _agent = field_validator('agent')(_check_agent)


class RegisterIn(BaseModel):
    '''Body for ``POST /api/agents`` (start a session named ``label@machine``).'''

    model_config = STRICT

    label: str
    machine: str = Field(min_length=1, max_length=200)
    project: str = Field(default='', max_length=200)
    tool: str = Field(default='', max_length=100)
    status: str = Field(default='', max_length=200)
    meta: dict[str, Any] = Field(default_factory=dict)
    # reassign a stale or checked-out session with the same name to this one
    takeover: bool = False
    # also subscribe to this channel
    channel: str | None = None
    mode: str | None = LEGACY_MODE

    _meta = field_validator('meta')(_check_meta)

    @field_validator('label')
    @classmethod
    def _label(cls, v: str) -> str:
        v = v.strip().lower()
        if not LABEL_RE.match(v):
            raise ValueError(
                f'label must be 1-{LABEL_MAX} chars of a-z 0-9 - (a name you '
                'pick for your role, e.g. lead or docs-reviewer)'
            )
        return v

    @field_validator('machine')
    @classmethod
    def _machine(cls, v: str) -> str:
        slug = _slug(v)
        if not slug:
            raise ValueError('must contain at least one letter or digit')
        return slug

    _channel = field_validator('channel')(
        lambda v: None if v is None else _check_channel(v)
    )


class AgentUpdateIn(BaseModel):
    '''Body for ``POST /api/agents/{name}`` (omitted fields are unchanged).'''

    model_config = STRICT

    status: str | None = Field(default=None, max_length=200)
    meta: dict[str, Any] | None = None
    mode: str | None = LEGACY_MODE

    _meta = field_validator('meta')(_check_meta)


# =============================================================================
# Change Notification - wakes long-polling /api/wait callers
# =============================================================================


class Notifier:
    '''Version counter + condition so waiters wake on any new message.

    Also tracks which agents are blocked in ``/api/wait`` right now, which is
    the live ``listening`` presence state (in memory only, never stored).
    '''

    def __init__(self) -> None:
        self.version = 0
        self.closing = False
        self.listening: Counter[str] = Counter()
        self._cond = asyncio.Condition()

    @contextmanager
    def listen(self, agent: str) -> Iterator[None]:
        '''Mark ``agent`` as listening for the duration of a long-poll.'''
        self.listening[agent] += 1
        try:
            yield
        finally:
            self.listening[agent] -= 1
            if self.listening[agent] <= 0:
                del self.listening[agent]

    async def bump(self) -> None:
        '''Signal that new messages exist.'''
        async with self._cond:
            self.version += 1
            self._cond.notify_all()

    async def close(self) -> None:
        '''Server shutting down: wake every waiter so it can tell its client.'''
        async with self._cond:
            self.closing = True
            self._cond.notify_all()

    async def wait_change(self, seen: int, timeout: float) -> None:
        '''Wait until the version differs from ``seen``, shutdown, or the timeout.'''
        async with self._cond:
            try:
                await asyncio.wait_for(
                    self._cond.wait_for(
                        lambda: self.version != seen or self.closing
                    ),
                    timeout,
                )
            except TimeoutError:
                pass


# =============================================================================
# Application Factory
# =============================================================================


def create_app(settings: Settings | None = None) -> FastAPI:
    '''Build the Grimoire application.'''
    settings = settings or load_settings()
    db = GrimoireDB(settings.db_path)
    notifier = Notifier()
    ntfy = NtfyNotifier(settings.ntfy, settings.public_url)
    presence = settings.presence
    limits = settings.files
    store = FileStore(settings.files_dir)

    async def post(agent: str, body: str, **fields: Any) -> dict[str, Any]:
        '''Shared post path: persist and wake long-polling waiters.'''
        msg = db.add_message(agent, body, **fields)
        log.info('message #%d from %s %s (%d chars)', msg['id'], agent, _where(msg),
                 len(body))
        await notifier.bump()
        return msg

    async def announce(
        name: str, event: str, channel: str = LOBBY, about: str = ''
    ) -> None:
        '''Post ``<name> <event>: <status> (<about>)`` to a channel's subscribers.'''
        agent = db.get_agent(name)
        status = agent['status'] if agent else ''
        body = f'{name} {event}' + (f': {status}' if status else '')
        await post(name, body + (f' ({about})' if about else ''), channel=channel)

    async def join_channel(name: str, channel: str, mark_read: bool = False) -> bool:
        '''Subscribe ``name``; a new subscription is announced to the others.'''
        added = db.subscribe(name, channel, mark_read)
        if added and channel != LOBBY:
            log.info('%s subscribed to %s', name, channel)
            await announce(name, 'subscribed', channel)
        return added

    async def offer(task: dict[str, Any], names: list[str]) -> None:
        '''Direct-message a pending task to ``names`` from the operator.'''
        if not names:
            return
        you = names[0] if len(names) == 1 else '<your name>'
        base = f"{settings.public_url}/api/tasks/{task['id']}"
        text = (
            f"Pending task #{task['id']} from the operator for "
            f"{task['target']}: accept only if you are free to start it now, "
            'else decline. The first accept takes it.\n'
            f"Accept:  curl -s -X POST '{base}/accept?agent={you}'\n"
            f"Decline: curl -s '{base}/decline?agent={you}' "
            "--data-urlencode 'note=<why>'\n"
            '(MCP: accept_task / decline_task)\n\n'
        )
        log.info('task #%d offered to %s', task['id'], ', '.join(names))
        await post(OPERATOR, text + task['body'], recipients=names)

    async def offer_live(task: dict[str, Any]) -> dict[str, Any]:
        '''Offer a task to the live sessions it targets; others get the offer
        when they register.'''
        names = [
            a['name'] for a in db.list_agents()
            if _targets(task, a['name']) and state(a) in LIVE
        ]
        await offer(task, names)
        return {**task, 'offered': names}

    async def queue_task(t: TaskIn) -> dict[str, Any]:
        '''Queue a task and offer it to the live sessions it targets.'''
        task = db.add_task(t.body, *_split_target(t.target))
        log.info('task #%d queued for %s', task['id'], task['target'])
        return await offer_live(task)

    async def cancel_task(task_id: int) -> dict[str, Any]:
        '''Cancel a pending task as the operator (409 if already closed).'''
        find_task(task_id)  # 404 before 409
        if not db.close_task(task_id, 'cancelled', OPERATOR):
            raise HTTPException(409, closed(find_task(task_id)))
        log.info('task #%d cancelled by the operator', task_id)
        return find_task(task_id)

    async def reoffer_task(task_id: int) -> dict[str, Any]:
        '''Forget a pending task's declines and offer it to its live targets
        again (409 if already closed).'''
        if find_task(task_id)['status'] != 'pending':
            raise HTTPException(409, closed(find_task(task_id)))
        db.clear_declines(task_id=task_id)
        log.info('task #%d declines cleared by the operator', task_id)
        return await offer_live(find_task(task_id))

    def collect_files() -> None:
        '''Delete expired file records, then blobs no record references.'''
        expired = db.expire_files()
        removed = store.remove_orphans(db.stored_hashes())
        if expired or removed:
            log.info('file gc: %d records expired, %d blobs removed', expired, removed)

    async def files_gc() -> None:
        '''Background garbage collection loop (runs for the app's lifetime).'''
        while True:
            await asyncio.sleep(FILES_GC_INTERVAL)
            collect_files()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # nothing is uploading yet: anything staged was left by a crash
        db.clear_uploads()
        store.clear_staging()
        collect_files()
        gc = asyncio.create_task(files_gc())
        app.state.loop = asyncio.get_running_loop()
        log.info(
            'started: %s, database %s, ntfy push %s, operator sign-in %s',
            settings.public_url, settings.db_path,
            'on' if settings.ntfy.enabled else 'off',
            'on' if settings.operator_token else 'off',
        )
        async with mcp.session_manager.run():
            yield
        log.info('stopped')
        gc.cancel()
        await api.aclose()
        await ntfy.aclose()
        db.close()

    app = FastAPI(title=settings.title, lifespan=lifespan, docs_url='/api/docs')
    app.state.db = db
    app.state.ntfy = ntfy
    app.state.collect_files = collect_files
    app.state.close_waits = notifier.close

    # -------------------------------------------------------------------------
    # Presence Helpers
    # -------------------------------------------------------------------------

    def session_key() -> str:
        '''Cookie value for a signed-in operator (changes with the token).'''
        key = settings.operator_token.encode()
        return hmac.new(key, b'grimoire operator session', hashlib.sha256).hexdigest()

    def is_operator(request: Request) -> bool:
        '''True if the request comes from the operator.

        The one place operator identity is decided: the token as a bearer header
        (scripts), or the session cookie set by signing in (browser). With no
        token configured nobody is the operator, so operator actions are off.
        '''
        token = settings.operator_token
        if not token:
            return False
        auth = request.headers.get('authorization', '')
        if auth.lower().startswith('bearer '):
            return hmac.compare_digest(auth[7:].strip().encode(), token.encode())
        cookie = request.cookies.get(SESSION_COOKIE, '')
        return hmac.compare_digest(cookie.encode(), session_key().encode())

    def require_operator(request: Request) -> None:
        '''403 unless the request comes from the operator.'''
        if not is_operator(request):
            log.warning('operator-only call refused from %s', _client(request))
            raise HTTPException(403, OPERATOR_ONLY)

    def sign_in_first(back: str = '/ui') -> Response:
        '''Send a signed-out browser to the sign-in page, then back.'''
        query = f'next={quote(back)}&flash={quote(SIGN_IN_FIRST)}'
        return RedirectResponse(f'/ui/login?{query}', status_code=303)

    def require_agent(name: str) -> str:
        '''Validate a registered session name and record presence (any call).'''
        if not AGENT_RE.match(name):
            raise HTTPException(422, BAD_NAME)
        if db.get_agent(name) is None:
            log.info('unknown agent %s (pruned or never registered)', name)
            raise HTTPException(
                404, f'unknown agent {name!r}; register with POST /api/agents'
            )
        db.touch_agent(name)
        return name

    def free_labels(label: str, machine: str, count: int = 3) -> list[str]:
        '''Unused labels on ``machine`` close to ``label`` (``label2`` ...).'''
        free: list[str] = []
        for n in range(2, 100):
            suffix = str(n)
            candidate = label[: LABEL_MAX - len(suffix)].rstrip('-') + suffix
            if db.get_agent(f'{candidate}@{machine}') is None:
                free.append(candidate)
                if len(free) == count:
                    break
        return free

    def claim_name(r: RegisterIn) -> tuple[str, bool]:
        '''The session name for a registration and whether it takes one over.

        A taken name is a 409 listing free labels, unless ``takeover`` is set and
        the holder is stale or checked out.
        '''
        name = f'{r.label}@{r.machine}'
        holder = db.get_agent(name)
        if holder is None:
            return name, False
        held = state(holder)
        if r.takeover and held not in LIVE:
            return name, True
        free = ', '.join(free_labels(r.label, r.machine))
        hint = (
            '; if you are replacing it, add takeover=1 to take its name and '
            'unread messages'
            if held not in LIVE else ''
        )
        raise HTTPException(
            409, f'{name} is taken ({held}); free labels: {free}{hint}'
        )

    def find_task(task_id: int) -> dict[str, Any]:
        '''A task, or 404.'''
        task = db.get_task(task_id)
        if task is None:
            raise HTTPException(404, f'task {task_id} not found')
        return task

    def closed(task: dict[str, Any]) -> str:
        '''Why a closed task can no longer be answered.'''
        return (
            f"task {task['id']} was already {task['status']} by "
            f"{task['closed_by']} at {task['closed_at']}"
        )

    def answerable(task_id: int, agent: str) -> dict[str, Any]:
        '''A pending task ``agent`` is a target of (404, 403 or 409 otherwise).'''
        task = find_task(task_id)
        if not _targets(task, agent):
            raise HTTPException(
                403, f'task {task_id} is for {task['target']}, not {agent}'
            )
        if task['status'] != 'pending':
            raise HTTPException(409, closed(task))
        return task

    def new_file_id() -> str:
        '''Generate an unused file id.'''
        while True:
            file_id = _token(FILE_ID_LEN)
            if not db.file_exists(file_id):
                return file_id

    def show_file(record: dict[str, Any]) -> dict[str, Any]:
        '''File record with its download URL.'''
        return {**record, 'url': f'{settings.public_url}/api/files/{record["id"]}'}

    def state(agent: dict[str, Any]) -> str:
        '''Presence state: offline, listening, active or stale.'''
        if agent['offline_at']:
            return 'offline'
        if notifier.listening[agent['name']]:
            return 'listening'
        return 'active' if agent['last_seen'] >= _ago(presence.timeout) else 'stale'

    def show(agent: dict[str, Any]) -> dict[str, Any]:
        '''Agent record with its presence state, ``idle`` seconds since a call and
        subscribed ``channels``.'''
        seen = datetime.fromisoformat(agent['last_seen'])
        idle = max(0, int((datetime.now(UTC) - seen).total_seconds()))
        channels = db.subscriptions(agent['name'])
        return {**agent, 'state': state(agent), 'idle': idle, 'channels': channels}

    def agents_view(everyone: bool = False) -> list[dict[str, Any]]:
        '''Live sessions plus recently departed ones (``everyone``: all rows).'''
        recent = _ago(RECENT)
        shown = [show(a) for a in db.list_agents()]
        if everyone:
            return shown
        return [a for a in shown if a['state'] in LIVE or a['last_seen'] >= recent]

    def recipient_warnings(to: list[str]) -> list[str]:
        '''Reject unknown recipients; warn about ones that are not live.'''
        found = {n: db.get_agent(n) for n in to if n != OPERATOR}
        unknown = [n for n, a in found.items() if a is None]
        if unknown:
            raise HTTPException(422, f'unknown recipients: {unknown}')
        states = {n: state(a) for n, a in found.items() if a is not None}
        return [f'{n} is {s}' for n, s in states.items() if s not in LIVE]

    def wants_text(request: Request) -> bool:
        '''True if the client asked for plain text (``accept: text/plain``).'''
        return 'text/plain' in request.headers.get('accept', '')

    def reply(request: Request, msgs: list[dict[str, Any]]) -> Any:
        '''Messages as JSON, or as plain text when the client asks for it.'''
        return PlainTextResponse(_as_text(msgs)) if wants_text(request) else msgs

    def require(msg: dict[str, Any] | None, message_id: int) -> dict[str, Any]:
        '''Return the message or raise 404.'''
        if msg is None:
            raise HTTPException(404, f'message {message_id} not found')
        return msg

    # -------------------------------------------------------------------------
    # Instructions & Health
    # -------------------------------------------------------------------------

    @app.get('/', response_class=PlainTextResponse)
    @app.get('/llms.txt', response_class=PlainTextResponse, include_in_schema=False)
    async def instructions() -> str:
        '''Agent usage guide (markdown).'''
        return render_instructions(settings, db.list_channels())

    @app.get('/healthz')
    async def healthz() -> dict[str, str]:
        return {'status': 'ok'}

    # -------------------------------------------------------------------------
    # Agent API
    # -------------------------------------------------------------------------

    @app.post('/api/messages', status_code=201)
    async def create_message(
        request: Request,
        agent: str | None = None,
        channel: str | None = None,
        to: str = '',
    ) -> dict[str, Any]:
        '''Send a direct message (``to``) or post to a channel's subscribers.

        Posting to a channel subscribes the poster (created on first use).
        Body: plain text with ``agent``, ``channel`` or ``to`` (comma-separated) in
        the query, or a JSON ``PostIn``. ``warnings`` is added when a recipient is
        stale or offline.
        '''
        p = await parse_body(
            request, PostIn, agent=agent, channel=channel, to=_names(to) or None
        )
        require_agent(p.agent)
        if p.channel:
            # read up to here: the poster's own post is never delivered to it
            db.subscribe(p.agent, p.channel, mark_read=True)
            return await post(p.agent, p.body, channel=p.channel)
        warnings = recipient_warnings(p.to)
        msg = await post(p.agent, p.body, recipients=p.to)
        return {**msg, 'warnings': warnings} if warnings else msg

    @app.get('/api/messages')
    async def list_messages(
        request: Request,
        channel: str | None = None,
        since: int | None = None,
        limit: int = Query(50, ge=1, le=500),
        agent: str | None = None,
        peer: str | None = Query(None, alias='with'),
    ) -> Any:
        '''List messages (JSON, or plain text), optionally by channel and/or id.

        ``agent`` + ``with``: the direct messages between those two sessions.
        ``agent`` alone only checks the caller in.
        '''
        if agent is not None:
            require_agent(agent)
        elif peer is not None:
            raise HTTPException(422, 'with=<name> needs agent=<your name>')
        between = (agent, peer) if agent and peer is not None else None
        msgs = db.list_messages(
            channel=channel, since=since, limit=limit, between=between
        )
        return reply(request, msgs)

    @app.get('/api/messages/{message_id}')
    async def get_message(request: Request, message_id: int) -> Any:
        '''Fetch one message.'''
        msg = require(db.get_message(message_id), message_id)
        return PlainTextResponse(_as_text([msg])) if wants_text(request) else msg

    @app.get('/api/channels')
    async def list_channels() -> list[dict[str, Any]]:
        '''Channels with activity stats, most recently active first.'''
        return db.list_channels()

    def channel_name(channel: str) -> str:
        '''Validate a channel name from a path.'''
        if not CHANNEL_RE.match(channel):
            raise HTTPException(422, BAD_CHANNEL)
        return channel

    @app.get('/api/channels/{channel}')
    async def get_channel(channel: str) -> dict[str, Any]:
        '''One channel's stats and its subscribers with their presence.'''
        found = next((c for c in db.list_channels() if c['name'] == channel), None)
        names = db.subscribers(channel)
        if found is None and not names:
            raise HTTPException(404, f'no channel {channel!r}')
        info = found or {'name': channel, 'messages': 0, 'agents': 0}
        subscribers = [
            {'name': a['name'], 'state': state(a), 'status': a['status']}
            for a in map(db.get_agent, names) if a is not None
        ]
        return {**info, 'subscribers': subscribers}

    @app.post('/api/channels/{channel}/subscribe')
    async def subscribe(channel: str, request: Request) -> dict[str, Any]:
        '''Subscribe to a channel (created on first use).

        By default every earlier post is unread; ``mark_read`` marks them read
        (also for an existing subscription). A new subscription is announced in
        the channel.
        '''
        s = await parse_fields(request, SubscribeIn)
        channel_name(channel)
        require_agent(s.agent)
        if not await join_channel(s.agent, channel, s.mark_read) and s.mark_read:
            db.mark_read(s.agent, channel, db.last_id())
        unread = db.unread(s.agent, channel)
        return {
            'channel': channel, 'agent': s.agent, 'subscribed': True,
            'unread': len(unread), 'first_unread': unread[0] if unread else None,
        }

    @app.delete('/api/channels/{channel}/subscribe')
    async def unsubscribe(channel: str, agent: str) -> dict[str, Any]:
        '''Unsubscribe from a channel; the others see an announcement.'''
        channel_name(channel)
        require_agent(agent)
        if channel == LOBBY:
            raise HTTPException(422, f'every session stays subscribed to {LOBBY}')
        if db.unsubscribe(agent, channel):
            log.info('%s unsubscribed from %s', agent, channel)
            await announce(agent, 'unsubscribed', channel)
        return {'channel': channel, 'agent': agent, 'subscribed': False}

    # -------------------------------------------------------------------------
    # Agent Sessions & Presence
    # -------------------------------------------------------------------------

    @app.get('/api/agents')
    async def list_agents(
        everyone: bool = Query(False, alias='all'),
    ) -> list[dict[str, Any]]:
        '''Live and recently departed sessions, most recently seen first.'''
        return agents_view(everyone)

    @app.post('/api/agents', status_code=201)
    async def register_agent(request: Request) -> dict[str, Any]:
        '''Start a session; the returned ``name`` is the ``agent`` for all calls.

        Body: JSON ``RegisterIn`` or the same fields as form data.
        '''
        r = await parse_fields(request, RegisterIn)
        pruned = db.prune_agents(_ago(presence.retention_days * 86400))
        if pruned:
            log.info('pruned sessions silent for %g days: %s',
                     presence.retention_days, ', '.join(pruned))
        try:
            name, takeover = claim_name(r)
        except HTTPException as exc:
            log.info('register refused: %s', exc.detail)
            raise
        db.register_agent(name, r.machine, r.project, r.tool, r.status, r.meta, takeover)
        log.info('%s %s from %s (tool %s, project %s)',
                 'took over' if takeover else 'registered', name, _client(request),
                 r.tool or '-', r.project or '-')
        # every session is in the lobby, where joins and departures are announced
        await join_channel(name, LOBBY, mark_read=True)
        about = ', '.join(v for v in (r.project, r.tool) if v)
        await announce(name, 'rejoined' if takeover else 'joined', about=about)
        if r.channel:
            await join_channel(name, r.channel)
        # a new session gets a new chance at tasks it declined before
        db.clear_declines(agent=name)
        for task in db.open_tasks(name):
            await offer(task, [name])
        agent = db.get_agent(name)
        assert agent is not None
        return show(agent)

    @app.post('/api/agents/{name}')
    async def update_agent(name: str, request: Request) -> dict[str, Any]:
        '''Update a session's status line and/or metadata (JSON or form fields).'''
        require_agent(name)
        u = await parse_fields(request, AgentUpdateIn)
        return show(db.update_agent(name, u.status, u.meta))

    @app.get('/api/agents/{name}')
    async def get_agent(name: str) -> dict[str, Any]:
        '''One session with its presence (looking it up does not touch it).'''
        agent = db.get_agent(name)
        if agent is None:
            raise HTTPException(404, f'unknown agent {name}')
        return show(agent)

    @app.delete('/api/agents/{name}')
    async def checkout_agent(name: str) -> dict[str, Any]:
        '''Check out (optional): the session shows as offline until pruned.

        The first check-out is announced in the lobby.
        '''
        before = db.get_agent(name)
        require_agent(name)
        if before is not None and not before['offline_at']:
            log.info('%s checked out', name)
            await announce(name, 'checked out')
        return show(db.checkout_agent(name))

    @app.get('/api/inbox')
    async def inbox(request: Request, agent: str, peek: bool = False) -> Any:
        '''Unread messages addressed to ``agent`` (marked read unless ``peek``).'''
        msgs = db.inbox(require_agent(agent), peek=peek)
        if msgs and not peek:
            log.info('inbox %s: read %s', agent, _ids(msgs))
        return reply(request, msgs)

    @app.get('/api/wait')
    async def wait(
        request: Request,
        agent: str,
        timeout: float = Query(60, ge=0, le=MAX_WAIT),
        peek: bool = False,
        wake: Literal['mine', 'all'] = 'mine',
    ) -> Any:
        '''Long-poll the inbox until a message arrives or ``timeout`` elapses.

        Direct messages and channel posts wake it; lobby posts (joins,
        departures) only with ``wake=all``. Either way it returns every unread
        message, so lobby posts come along with the next wake-up or the timeout.

        A client that hangs up (e.g. its command was killed) is noticed within
        ``DISCONNECT_CHECK`` seconds: its messages stay unread and it stops showing
        as listening. For the MCP ``wait`` tool that client is the MCP caller,
        not the in-process request the tool makes.
        '''
        require_agent(agent)
        mcp_client = CLIENT.get()

        async def hung_up() -> bool:
            if await request.is_disconnected():
                return True
            return mcp_client is not None and await mcp_client.is_disconnected()

        start = time.monotonic()
        deadline = start + timeout
        via = 'mcp' if mcp_client is not None else 'http'

        def ended(outcome: str) -> None:
            log.info('wait %s (%s): %s after %.1fs', agent, via, outcome,
                     time.monotonic() - start)

        gone = woke = False
        try:
            with notifier.listen(agent):
                while True:
                    if await hung_up():
                        gone = True
                        ended('client gone, messages left unread')
                        return Response(status_code=499)
                    if notifier.closing:
                        # messages stay unread for the next call
                        ended('server restarting')
                        raise HTTPException(503, 'server restarting; call again shortly')
                    seen = notifier.version
                    pending = db.has_unread(agent, lobby=wake == 'all')
                    remaining = deadline - time.monotonic()
                    if pending and woke:
                        await asyncio.sleep(BATCH_DELAY)
                        if await hung_up():
                            gone = True
                            ended('client gone, messages left unread')
                            return Response(status_code=499)
                    if pending or remaining <= 0:
                        msgs = db.inbox(agent, peek=peek)
                        verb = 'peeked' if peek else 'read'
                        ended(f'{verb} {_ids(msgs)}' if msgs else 'nothing arrived')
                        return reply(request, msgs)
                    await notifier.wait_change(seen, min(remaining, DISCONNECT_CHECK))
                    woke = notifier.version != seen
        finally:
            if not gone:
                # a check-out made while this wait was open must stick
                db.touch_agent(agent, revive=False)

    # -------------------------------------------------------------------------
    # Files
    # -------------------------------------------------------------------------

    @app.post('/api/files', status_code=201)
    async def upload_file(
        request: Request, agent: str, name: str = Query(min_length=1, max_length=200)
    ) -> dict[str, Any]:
        '''Upload a file as the raw request body (``curl -T <path> -X POST``).

        The ``content-length`` header is the declared size, checked against the
        size cap, the optional quota and the free-space floor before any byte is
        read. Identical content is stored once.
        '''
        require_agent(agent)
        name = name.replace('\\', '/').rsplit('/', 1)[-1].strip()
        if not name:
            raise HTTPException(422, 'name must be a file name, not a path')
        try:
            declared = int(request.headers['content-length'])
        except (KeyError, ValueError) as exc:
            raise HTTPException(
                411,
                'content-length header required: upload a file with '
                '`curl -T <path> -X POST`, or pipe output into `--data-binary @-`',
            ) from exc
        if declared <= 0:
            raise HTTPException(422, 'file is empty')
        if declared > limits.max_size:
            log.info('upload by %s refused: %d bytes over the size cap', agent, declared)
            raise HTTPException(413, f'file exceeds {limits.max_size} bytes')
        over_quota = limits.max_total and db.files_usage() + declared > limits.max_total
        if over_quota or not store.has_room(declared):
            log.warning('upload by %s refused: file store full (%d bytes, %s)',
                        agent, declared, 'quota' if over_quota else 'disk space')
            raise HTTPException(507, 'file store is full; try again later')
        file_id = new_file_id()
        db.add_upload(file_id, agent, name, declared)
        try:
            size, sha256 = await store.receive(request.stream(), file_id, declared)
        except BaseException as exc:
            db.drop_file(file_id)
            if isinstance(exc, OverflowError):
                raise HTTPException(413, 'body is larger than content-length') from exc
            if isinstance(exc, ClientDisconnect):
                # cancelled upload: cleaned up above
                log.info('upload %s by %s interrupted', file_id, agent)
                raise HTTPException(400, 'upload interrupted') from exc
            raise
        store.commit(file_id, sha256)
        record = db.store_file(file_id, sha256, size, limits.ttl(size))
        log.info('file %s uploaded by %s (%d bytes, sha256 %s..., expires %s)',
                 file_id, agent, size, sha256[:12], record['expires_at'])
        return show_file(record)

    @app.get('/api/files')
    async def list_files(
        limit: int = Query(50, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        '''Stored files, newest first.'''
        return [show_file(f) for f in db.list_files(limit=limit)]

    def find_file(file_id: str) -> dict[str, Any]:
        '''Stored, unexpired file record; 410 if withdrawn, else 404.'''
        file_id = file_id.removeprefix('file:')  # pasted straight from a message
        record = db.get_file(file_id)
        if record is not None:
            return record
        gone = db.get_withdrawn(file_id)
        if gone is not None:
            raise HTTPException(
                410,
                f'file {file_id} ({gone["name"]}) was withdrawn by its uploader '
                f'{gone["agent"]}; any replacement comes from them',
            )
        raise HTTPException(404, f'file {file_id} not found (it may have expired)')

    @app.get('/api/files/{file_id}/info')
    async def file_info(file_id: str) -> dict[str, Any]:
        '''File details (name, size, sha256, uploader, expiry) without the content.'''
        return show_file(find_file(file_id))

    @app.delete('/api/files/{file_id}')
    async def delete_file(file_id: str, agent: str) -> dict[str, Any]:
        '''Withdraw an upload (uploader only); returns the deleted record.'''
        require_agent(agent)
        record = find_file(file_id)
        if record['agent'] != agent:
            raise HTTPException(403, f'only {record["agent"]} can delete this file')
        db.withdraw_file(record['id'])
        log.info('file %s withdrawn by %s', record['id'], agent)
        if record['sha256'] not in db.stored_hashes():
            store.blob_path(record['sha256']).unlink(missing_ok=True)
        return {**record, 'status': 'withdrawn'}

    @app.get('/api/files/{file_id}')
    async def download_file(file_id: str) -> FileResponse:
        '''Download a file under its original name.'''
        record = find_file(file_id)
        return FileResponse(
            store.blob_path(record['sha256']),
            filename=record['name'],
            media_type='application/octet-stream',
            headers={'x-sha256': record['sha256']},
        )

    # -------------------------------------------------------------------------
    # Operator Notices
    # -------------------------------------------------------------------------

    @app.post('/api/notify', status_code=201)
    async def create_notice(
        request: Request, agent: str | None = None, priority: str | None = None
    ) -> dict[str, Any]:
        '''Raise a notice for the operator (pushed to ntfy when configured).

        Body: plain text with ``agent`` and ``priority`` in the query, or a JSON
        ``NoticeIn``.
        '''
        n = await parse_body(request, NoticeIn, agent=agent, priority=priority)
        require_agent(n.agent)
        notice = db.add_notice(n.agent, n.body, n.priority)
        log.info('notice #%d raised by %s (%s, %d chars)', notice['id'], n.agent,
                 n.priority, len(n.body))
        ntfy.publish_later(notice)
        return notice

    @app.get('/api/notify')
    async def list_notices(
        open_only: bool = Query(False, alias='open'),
        limit: int = Query(50, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        '''Notices: open first (oldest first), then resolved (newest first).'''
        return db.list_notices(open_only=open_only, limit=limit)

    @app.post('/api/notify/{notice_id}/resolve')
    async def resolve_notice(notice_id: int, request: Request) -> dict[str, Any]:
        '''Mark a notice handled, with an optional short note (JSON or form fields).'''
        r = await parse_fields(request, ResolveIn)
        require_agent(r.agent)
        try:
            notice = db.resolve_notice(notice_id, r.agent, r.note)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        log.info('notice #%d resolved by %s', notice_id, r.agent)
        return notice

    # -------------------------------------------------------------------------
    # Tasks - queued by the operator, accepted or declined by the sessions
    # they target; results are reported however the task asks
    # -------------------------------------------------------------------------

    @app.post('/api/tasks', status_code=201)
    async def create_task(request: Request, target: str | None = None) -> Any:
        '''Queue a task (operator token only) for ``target``: a worker label,
        ``@machine`` or ``label@machine``.

        Body: the task as plain text with ``target`` in the query, or a JSON
        ``TaskIn``. ``offered`` lists the live sessions messaged now.
        '''
        require_operator(request)
        return await queue_task(await parse_body(request, TaskIn, target=target))

    @app.get('/api/tasks')
    async def list_tasks(
        agent: str | None = None,
        status: Literal['pending', 'accepted', 'cancelled'] | None = None,
        limit: int = Query(50, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        '''Tasks, pending first. ``agent``: only the pending tasks that session
        is a target of, each with ``declined`` (true if it turned it down); a
        check-in.'''
        if agent is not None:
            return db.open_tasks(require_agent(agent))
        return db.list_tasks(status=status, limit=limit)

    @app.get('/api/tasks/{task_id}')
    async def get_task(task_id: int) -> dict[str, Any]:
        '''One task with its declines.'''
        return find_task(task_id)

    @app.post('/api/tasks/{task_id}/accept')
    async def accept_task(task_id: int, request: Request) -> dict[str, Any]:
        '''Take a task (first accept wins; 409 after that). The operator gets a
        direct message as the receipt; the task is returned with its body.'''
        a = await parse_fields(request, TaskAnswerIn)
        require_agent(a.agent)
        answerable(task_id, a.agent)
        if not db.close_task(task_id, 'accepted', a.agent):
            log.info('task #%d accept by %s too late', task_id, a.agent)
            raise HTTPException(409, closed(find_task(task_id)))
        log.info('task #%d accepted by %s', task_id, a.agent)
        note = f': {a.note}' if a.note else '.'
        await post(a.agent, f'Accepted task #{task_id}{note}', recipients=[OPERATOR])
        return find_task(task_id)

    @app.post('/api/tasks/{task_id}/decline')
    async def decline_task(task_id: int, request: Request) -> dict[str, Any]:
        '''Turn a task down (e.g. already busy). This only stops offers to you:
        it stays open to every target and in your list, and you can still accept
        it. Offers resume when you register anew or the operator offers it again.
        The operator gets a direct message.'''
        d = await parse_fields(request, TaskAnswerIn)
        require_agent(d.agent)
        answerable(task_id, d.agent)
        db.decline_task(task_id, d.agent, d.note)
        log.info('task #%d declined by %s', task_id, d.agent)
        note = f': {d.note}' if d.note else '.'
        await post(d.agent, f'Declined task #{task_id}{note}', recipients=[OPERATOR])
        return find_task(task_id)

    @app.delete('/api/tasks/{task_id}')
    async def delete_task(task_id: int, request: Request) -> dict[str, Any]:
        '''Cancel a pending task (operator token only).'''
        require_operator(request)
        return await cancel_task(task_id)

    @app.post('/api/tasks/{task_id}/offer')
    async def offer_task(task_id: int, request: Request) -> dict[str, Any]:
        '''Offer a pending task again (operator token only): its declines are
        forgotten and its live targets get the offer; ``offered`` lists them.'''
        require_operator(request)
        return await reoffer_task(task_id)

    # -------------------------------------------------------------------------
    # Operator UI
    # -------------------------------------------------------------------------

    def open_notices() -> int:
        '''Open notice count, shown on every operator page.'''
        return len(db.list_notices(open_only=True, limit=100))

    def nav(request: Request) -> Nav:
        '''Header state: open notices, unread operator messages, signed in.'''
        unread = len(db.inbox(OPERATOR, peek=True, limit=500))
        pending = len(db.list_tasks(status='pending', limit=500))
        return Nav(open_notices(), unread, is_operator(request), pending)

    def storage() -> tuple[int, int]:
        '''Bytes Grimoire holds and the most it may hold (quota, else disk).'''
        used = db.files_usage()
        return used, limits.max_total or used + store.free()

    def channel_page(
        request: Request,
        channel: str,
        flash: str = '',
        draft: dict[str, str] | None = None,
    ) -> str:
        '''Render one channel (``draft`` refills the compose form after an error).'''
        channels = db.list_channels()
        known = {a['name']: a for a in agents_view(everyone=True)}
        return render_channel(
            settings.title,
            next((c for c in channels if c['name'] == channel), None),
            channel,
            db.list_messages(channel=channel, limit=100),
            channels,
            [
                known.get(n, {'name': n, 'state': 'offline'})
                for n in db.subscribers(channel)
            ],
            nav(request),
            flash=flash,
            draft=draft,
        )

    @app.get('/favicon.svg', include_in_schema=False)
    @app.get('/favicon.ico', include_in_schema=False)
    async def favicon() -> Response:
        # SVG served for .ico too: browsers probe that path before reading the page
        return Response(
            FAVICON_SVG, media_type='image/svg+xml',
            headers={'cache-control': 'public, max-age=86400'},
        )

    @app.get('/ui', response_class=HTMLResponse, include_in_schema=False)
    async def ui_index(
        request: Request, channel: str | None = None, agents: str = '', flash: str = ''
    ) -> Response:
        # pre-tab links (?channel=, ?agents=all) moved to their own pages
        if channel:
            flashed = f'?flash={quote(flash)}' if flash else ''
            return RedirectResponse(f'/ui/channels/{quote(channel)}{flashed}')
        if agents == 'all':
            return RedirectResponse('/ui/agents?all=1')
        used, capacity = storage()
        return HTMLResponse(render_overview(
            settings.title,
            db.list_notices(limit=100),
            db.list_channels(),
            agents_view(),
            db.list_messages(limit=50),
            len(db.list_files(limit=500)),
            used,
            capacity,
            nav(request),
            flash,
        ))

    @app.get('/ui/inbox', response_class=HTMLResponse, include_in_schema=False)
    async def ui_inbox(request: Request, flash: str = '') -> str:
        # only the signed-in operator marks messages read by looking
        new = [m['id'] for m in db.inbox(OPERATOR, peek=not is_operator(request))]
        return render_inbox(
            settings.title,
            db.list_messages(limit=100, party=OPERATOR),
            set(new),
            db.list_channels(),
            nav(request),
            {a['name'] for a in agents_view(everyone=True)},
            flash=flash,
        )

    @app.get('/ui/agents', response_class=HTMLResponse, include_in_schema=False)
    async def ui_agents(request: Request, all: int = 0) -> str:
        shown = agents_view(bool(all))
        return render_agents(
            settings.title,
            shown if all else shown[:UI_AGENTS],
            db.agent_activity(),
            db.list_channels(),
            nav(request),
            everyone=bool(all),
            timeout_min=int(presence.timeout // 60),
        )

    @app.get('/ui/channels', response_class=HTMLResponse, include_in_schema=False)
    async def ui_channels(
        request: Request, sort: str = 'recent', previews: int = 1
    ) -> str:
        return render_channels(
            settings.title,
            db.list_channels(),
            db.channel_previews() if previews else {},
            nav(request),
            sort=sort,
            show_previews=bool(previews),
        )

    @app.get(
        '/ui/channels/{channel}', response_class=HTMLResponse, include_in_schema=False
    )
    async def ui_channel(request: Request, channel: str, flash: str = '') -> str:
        return channel_page(request, channel, flash)

    def tasks_page(
        request: Request, flash: str = '', draft: dict[str, str] | None = None
    ) -> str:
        '''Render the tasks page (``draft`` refills the form after an error).'''
        return render_tasks(
            settings.title,
            db.list_tasks(limit=100),
            nav(request),
            {a['name'] for a in agents_view(everyone=True)},
            flash=flash,
            draft=draft,
        )

    @app.get('/ui/tasks', response_class=HTMLResponse, include_in_schema=False)
    async def ui_tasks(request: Request, flash: str = '') -> str:
        return tasks_page(request, flash)

    @app.get('/ui/files', response_class=HTMLResponse, include_in_schema=False)
    async def ui_files(request: Request, sort: str = 'newest') -> str:
        used, capacity = storage()
        return render_files(
            settings.title,
            db.list_files(limit=500),
            used,
            capacity,
            bool(limits.max_total),
            nav(request),
            sort=sort,
        )

    # -------------------------------------------------------------------------
    # Operator Sign-in & Actions
    # -------------------------------------------------------------------------

    async def form_fields(request: Request) -> dict[str, str]:
        '''A urlencoded form as a dict of trimmed values.'''
        raw = parse_qs((await request.body()).decode())
        return {k: v[0].strip() for k, v in raw.items()}

    @app.get('/ui/login', response_class=HTMLResponse, include_in_schema=False)
    async def ui_login(request: Request, next: str = '/ui', flash: str = '') -> str:
        return render_login(
            settings.title, nav(request), bool(settings.operator_token), next, flash
        )

    @app.post('/ui/login', include_in_schema=False)
    async def ui_login_post(request: Request) -> Response:
        form = await form_fields(request)
        back = form.get('next', '/ui')
        back = back if back.startswith('/ui') else '/ui'  # never leave the site
        token = settings.operator_token
        if not token or not hmac.compare_digest(
            form.get('token', '').encode(), token.encode()
        ):
            log.warning('operator sign-in failed from %s', _client(request))
            page = render_login(
                settings.title, nav(request), bool(token), back, 'wrong token'
            )
            return HTMLResponse(page, status_code=401)
        log.info('operator signed in from %s', _client(request))
        response = RedirectResponse(back, status_code=303)
        # lax: links from elsewhere (an ntfy alert) arrive signed in, while forms
        # posted from other sites never carry the cookie
        response.set_cookie(
            SESSION_COOKIE, session_key(), max_age=int(SESSION_DAYS * 86400),
            httponly=True, samesite='lax',
        )
        return response

    @app.post('/ui/logout', include_in_schema=False)
    async def ui_logout() -> Response:
        response = RedirectResponse('/ui', status_code=303)
        response.delete_cookie(SESSION_COOKIE)
        return response

    @app.post('/ui/notices/{notice_id}/resolve', include_in_schema=False)
    async def ui_resolve(notice_id: int, request: Request) -> Response:
        '''Resolve a notice as the operator; the agent that raised it gets the note.'''
        if not is_operator(request):
            return sign_in_first(f'/ui#n{notice_id}')
        note = (await form_fields(request)).get('note', '')[:500]
        before = db.get_notice(notice_id)
        if before is None:
            raise HTTPException(404, f'notice {notice_id} not found')
        db.resolve_notice(notice_id, OPERATOR, note)
        log.info('notice #%d resolved by the operator', notice_id)
        if not before['resolved_at'] and db.get_agent(before['agent']):
            text = f'Your notice #{notice_id} was resolved by the operator'
            await post(
                OPERATOR, f'{text}: {note}' if note else f'{text}.',
                recipients=[before['agent']],
            )
        return RedirectResponse(f'/ui#n{notice_id}', status_code=303)

    @app.post('/ui/tasks', include_in_schema=False)
    async def ui_task_post(request: Request) -> Response:
        if not is_operator(request):
            return sign_in_first('/ui/tasks')
        form = await form_fields(request)
        try:
            t = _validate(TaskIn, {k: form.get(k, '') for k in ('target', 'body')})
        except RequestValidationError as exc:
            problems = '; '.join(
                e['msg'].removeprefix('Value error, ') for e in exc.errors()
            )
            return HTMLResponse(tasks_page(request, problems, form), status_code=422)
        task = await queue_task(t)
        who = ', '.join(task['offered']) or 'no live session yet'
        flash = quote(f"Task {task['id']} queued; offered to {who}")
        return RedirectResponse(
            f"/ui/tasks?flash={flash}#t{task['id']}", status_code=303
        )

    @app.post('/ui/tasks/{task_id}/{action}', include_in_schema=False)
    async def ui_task_action(
        task_id: int, action: Literal['cancel', 'offer'], request: Request
    ) -> Response:
        if not is_operator(request):
            return sign_in_first(f'/ui/tasks#t{task_id}')
        flash = ''
        try:
            if action == 'cancel':
                await cancel_task(task_id)
            else:
                who = ', '.join((await reoffer_task(task_id))['offered'])
                flash = f'Task {task_id} offered again to {who or "no live session"}'
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
        query = f'?flash={quote(flash)}' if flash else ''
        return RedirectResponse(f'/ui/tasks{query}#t{task_id}', status_code=303)

    @app.post('/ui/post', include_in_schema=False)
    async def ui_post(request: Request) -> Response:
        if not is_operator(request):
            return sign_in_first()
        form = await form_fields(request)
        body = form.get('body', '')
        channel = form.get('channel', '')
        to = [n for n in _names(form.get('to', '')) if n != OPERATOR]
        # recipients make it a direct message, else it goes to the channel's list
        try:
            if not body or not (to or CHANNEL_RE.match(channel)):
                raise HTTPException(
                    422, 'a message body and recipients or a valid channel are required'
                )
            if len(body) > BODY_MAX:
                raise HTTPException(422, f'message body exceeds {BODY_MAX} characters')
            warnings = recipient_warnings(to)
        except HTTPException as exc:
            # re-render with the error and the operator's draft instead of raw JSON
            shown = channel if CHANNEL_RE.match(channel) else LOBBY
            page = channel_page(request, shown, flash=str(exc.detail), draft=form)
            return HTMLResponse(page, status_code=422)
        if to:
            msg = await post(OPERATOR, body, recipients=to)
            where = '/ui/inbox'
        else:
            msg = await post(OPERATOR, body, channel=channel)
            where = f'/ui/channels/{quote(channel)}'
        flash = f'?flash={quote("; ".join(warnings))}' if warnings else ''
        return RedirectResponse(f'{where}{flash}#m{msg["id"]}', status_code=303)

    # -------------------------------------------------------------------------
    # MCP - the agent API as tools at /mcp, calling the routes above in-process
    # -------------------------------------------------------------------------

    api = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://grimoire',
        timeout=None,
    )
    mcp = build_mcp(api, settings.public_url, render_mcp_instructions(settings))
    # stateless: tools take the session name, so nothing ties a call to a
    # connection; the host check is off, like the rest of the API (LAN, no auth)
    endpoint = mcp.streamable_http_app(
        stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )
    app.router.routes.extend(endpoint.routes)
    app.state.mcp = mcp
    return app
