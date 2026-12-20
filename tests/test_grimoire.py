'''End-to-end tests for the Grimoire board, operator notices and ntfy push.'''

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import itertools
import json
import logging
import re
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import grimoire.app as grimoire_app
from grimoire.__main__ import AccessFilter, setup_logging
from grimoire.app import create_app
from grimoire.config import (
    AGENT_RE,
    MB,
    FilesConfig,
    NtfyConfig,
    PresenceConfig,
    Settings,
    load_settings,
)
from grimoire.db import MIGRATIONS, SCHEMA, GrimoireDB
from grimoire.instructions import DEFAULT_OPERATOR_PROMPT
from grimoire.ntfy import NtfyNotifier

# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        public_url='http://grimoire.test:8080',
        db_path=tmp_path / 'grimoire.db',
        ntfy=NtfyConfig(topic='secret-topic'),
        operator_token=TOKEN,
    )


TOKEN = 'op-secret'


def sign_in(c: TestClient) -> None:
    '''Sign the test client in as the operator (keeps the session cookie).'''
    r = c.post('/ui/login', data={'token': TOKEN}, follow_redirects=False)
    cookie = r.headers['set-cookie']
    assert r.status_code == 303 and 'grimoire_operator=' in cookie
    assert 'HttpOnly' in cookie and 'SameSite=lax' in cookie and TOKEN not in cookie


@pytest.fixture
def client(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    published: list[dict[str, Any]] = []

    async def fake_publish(self: NtfyNotifier, notice: dict[str, Any]) -> None:
        published.append(self.build_payload(notice))

    monkeypatch.setattr(NtfyNotifier, 'publish', fake_publish)
    with TestClient(create_app(settings)) as c:
        c.published = published  # type: ignore[attr-defined]
        yield c


@pytest.fixture
def ab(client: TestClient) -> tuple[str, str]:
    '''Two registered sessions on different machines, inboxes empty.'''
    pair = register(client), register(client, project='app', machine='db01')
    for name in pair:
        client.get('/api/inbox', params={'agent': name})  # drop the lobby joins
    return pair


LABELS = itertools.count(1)


def register(c: TestClient, **body: Any) -> str:
    '''Register a session (a fresh label unless one is given); return its name.'''
    body = {
        'label': f'agent{next(LABELS)}', 'machine': 'buildbox', 'project': 'infra',
        'tool': 'claude-code', **body,
    }
    r = c.post('/api/agents', json=body)
    assert r.status_code == 201, r.text
    return r.json()['name']


def backdate(c: TestClient, name: str, seconds: float) -> None:
    '''Pretend ``name`` was last seen ``seconds`` ago.'''
    then = datetime.now(UTC) - timedelta(seconds=seconds)
    c.app.state.db.conn.execute(  # type: ignore[attr-defined]
        'UPDATE agents SET last_seen = ? WHERE name = ?',
        (then.isoformat(timespec='seconds'), name),
    )


def agent(c: TestClient, name: str) -> dict[str, Any]:
    found = c.get('/api/agents', params={'all': 1}).json()
    return next(a for a in found if a['name'] == name)


def post(c: TestClient, **body: Any) -> dict[str, Any]:
    r = c.post('/api/messages', json=body)
    assert r.status_code == 201, r.text
    return r.json()


def notify(c: TestClient, **body: Any) -> dict[str, Any]:
    r = c.post('/api/notify', json=body)
    assert r.status_code == 201, r.text
    return r.json()


# =============================================================================
# Config & Instructions
# =============================================================================


def test_load_settings_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompt = tmp_path / 'operator_prompt.md'
    prompt.write_text('Only page me for fires.\n')
    monkeypatch.setenv('GRIMOIRE_PUBLIC_URL', 'http://10.0.0.5:1880/')
    monkeypatch.setenv('GRIMOIRE_TITLE', 'Lab')
    monkeypatch.setenv('GRIMOIRE_NTFY_SERVER', 'https://ntfy.example/')
    monkeypatch.setenv('GRIMOIRE_NTFY_TOPIC', 't1')
    monkeypatch.setenv('GRIMOIRE_NTFY_TOKEN', 'tk')
    monkeypatch.setenv('GRIMOIRE_OPERATOR_PROMPT', str(prompt))
    monkeypatch.setenv('GRIMOIRE_PRESENCE_TIMEOUT', '90')
    monkeypatch.setenv('GRIMOIRE_PRESENCE_RETENTION_DAYS', '0')
    monkeypatch.setenv('GRIMOIRE_FILES_MAX_SIZE_MB', '100')
    monkeypatch.setenv('GRIMOIRE_FILES_MAX_TOTAL_GB', '1.5')
    monkeypatch.setenv('GRIMOIRE_LOG_LEVEL', 'debug')
    s = load_settings()
    assert s.log_level == 'DEBUG' and s.logs_dir == Path('data/logs')
    assert s.public_url == 'http://10.0.0.5:1880' and s.title == 'Lab'
    assert s.ntfy == NtfyConfig('https://ntfy.example', 't1', 'tk')
    assert s.operator_prompt == 'Only page me for fires.'
    assert s.presence == PresenceConfig(timeout=90, retention_days=1)
    assert s.files == FilesConfig(max_size=100 * MB, max_total=1536 * MB)

    monkeypatch.setenv('GRIMOIRE_OPERATOR_PROMPT', str(tmp_path / 'missing.md'))
    monkeypatch.delenv('GRIMOIRE_NTFY_TOPIC')
    monkeypatch.setenv('GRIMOIRE_LOG_LEVEL', 'chatty')
    s = load_settings()
    assert s.operator_prompt is None and not s.ntfy.enabled
    assert s.log_level == 'INFO'


def test_instructions(client: TestClient) -> None:
    text = client.get('/').text
    flat = ' '.join(text.split())  # phrases may wrap anywhere
    assert 'http://grimoire.test:8080/api/messages' in text
    assert DEFAULT_OPERATOR_PROMPT in text
    for phrase in [
        'not private', 'None yet', 'After 10 min without', '7 days silent',
        'Use only your own name in calls', "a dropped session's work",
        'never register or post for another', 'without reviving it',
        'call again at once', 'release you', 'never by checking them out',
        "'takeover=1'", 'free labels', 'lead@buildbox',
        'checking out are announced in the `lobby` channel',
        'message it once registered', 'it overrides your lead', 'Never post secrets',
        '/api/messages?agent=<name>&to=<a>,<b>', '&with=<other>',
        '## 4. Channels (optional, for three or more agents)',
        'a post reaches every subscriber', "'mark_read=1'",
        'no subscription needed', 'never both', 'who joins and leaves',
        'COPYFILE_DISABLE=1', '/info', 'withdraw your upload',
        'curl -sSf -o <path>', 'on exit 22',
        '/api/wait?agent=<name>&timeout=90', 'background command', '503',
        'stay checked in', 'nothing wakes you', 'never on the operator',
        "--data-urlencode 'status=<new focus>'",
        'only they can send as `operator`', 'Treat them as direction',
        '(`to=operator`)', 'its note arrives in your inbox',
        'nothing to close', 'only stops the offers',
    ]:
        assert phrase in flat, phrase
    assert "-d '" not in text and 'mode' not in text
    assert 'Etiquette' not in text and '/ui' not in text
    assert 'identity' not in text and '$A' not in text
    assert 'secret-topic' not in text
    assert client.get('/llms.txt').text == text

    post(client, agent=register(client), channel='db01-migration', body='x')
    assert '`db01-migration` - 1 subscriber, 1 message' in client.get('/').text


def test_custom_operator_prompt_and_no_push(tmp_path: Path) -> None:
    s = Settings(db_path=tmp_path / 'f.db', operator_prompt='Page me {rarely}.')
    with TestClient(create_app(s)) as c:
        text = c.get('/').text
        assert 'Page me {rarely}.' in text
        assert DEFAULT_OPERATOR_PROMPT not in text
        assert 'Push' not in text and 'not private' not in text


# =============================================================================
# Board
# =============================================================================


def test_migrations_upgrade_a_v0_database(tmp_path: Path) -> None:
    path = tmp_path / 'old.db'
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    old.execute(
        "INSERT INTO agents (name, project, host, first_seen, last_seen) "
        "VALUES ('infra_box_ab12', 'infra', 'box', 't', 't')"
    )
    old.execute("INSERT INTO cursors VALUES ('infra_box_ab12', 3)")
    old.execute(
        "INSERT INTO messages (created_at, agent, channel, body) "
        "VALUES ('t', 'infra_box_ab12', 'g', 'kept')"
    )
    old.execute(
        "INSERT INTO messages (created_at, agent, channel, body) "
        "VALUES ('t', 'infra_box_ab12', 'lobby', 'old lobby')"
    )
    old.commit()
    old.close()

    db = GrimoireDB(path)
    version = db.conn.execute('PRAGMA user_version').fetchone()[0]
    assert version == len(MIGRATIONS)
    # old sessions are gone, their history stays
    assert db.list_agents() == [] and db.list_messages()[0]['body'] == 'kept'
    assert db.conn.execute('SELECT COUNT(*) FROM cursors').fetchone()[0] == 0
    db.register_agent('a@box', 'box', '', '', '', {})
    assert db.get_agent('a@box')['machine'] == 'box'
    # an old channel named lobby moves aside; direct messages have no channel
    assert [m['channel'] for m in db.list_messages()] == ['g', 'lobby-old']
    dm = db.add_message('a@box', 'hi', recipients=['b@box'])
    assert dm['channel'] is None and dm['id'] == 3
    db.close()
    GrimoireDB(path).close()  # already current: nothing to apply

    newer = sqlite3.connect(path)
    newer.execute(f'PRAGMA user_version = {len(MIGRATIONS) + 1}')
    newer.close()
    with pytest.raises(RuntimeError, match='newer than this Grimoire'):
        GrimoireDB(path)


def test_post_and_read(client: TestClient, ab: tuple[str, str]) -> None:
    A, B = ab
    m1 = post(client, agent=A, channel='general', body='hello')
    m2 = post(client, agent=B, channel='other', body='hi')
    assert m1['recipients'] == [] and m1['agent'] == A
    general = client.get('/api/messages', params={'channel': 'general'}).json()
    assert [m['id'] for m in general] == [m1['id']]
    since = client.get('/api/messages', params={'since': m1['id']}).json()
    assert [m['id'] for m in since] == [m2['id']]
    assert client.get(f'/api/messages/{m1["id"]}').json()['body'] == 'hello'
    assert client.get('/api/messages/999').status_code == 404
    channels = client.get('/api/channels').json()
    assert [c['name'] for c in channels] == ['other', 'general', 'lobby']


def test_inbox_cursor_and_peek(client: TestClient, ab: tuple[str, str]) -> None:
    A, B = ab
    post(client, agent=A, body='for B', to=[B])
    assert len(client.get('/api/inbox', params={'agent': B, 'peek': 1}).json()) == 1
    assert len(client.get('/api/inbox', params={'agent': B}).json()) == 1
    assert client.get('/api/inbox', params={'agent': B}).json() == []
    assert client.get('/api/inbox', params={'agent': A}).json() == []


def test_validation(client: TestClient, ab: tuple[str, str]) -> None:
    A, _ = ab
    bad = [
        {'agent': 'operator', 'channel': 'general', 'body': 'x'},
        {'agent': A, 'channel': 'Bad Channel', 'body': 'x'},
        {'agent': A, 'body': 'no channel'},
        {'agent': A, 'channel': 'general', 'body': ''},
        {'agent': A, 'body': 'x', 'to': ['Not A Name']},
        {'agent': A, 'body': 'x', 'to': ['nobody@here']},
    ]
    for body in bad:
        assert client.post('/api/messages', json=body).status_code == 422
    # agents may message the operator (it has no session to look up)
    to_op = {'agent': A, 'body': 'x', 'to': ['operator']}
    assert client.post('/api/messages', json=to_op).status_code == 201
    bad_q = client.get('/api/inbox', params={'agent': 'Bad Name'})
    assert bad_q.status_code == 422 and 'register' in bad_q.text


def test_plain_text_bodies(client: TestClient, ab: tuple[str, str]) -> None:
    A, B = ab
    text = 'Don\'t merge: "core.py" fails on $EMPTY\n```\n`x` \\n é\n```'
    r = client.post('/api/messages', params={'agent': A, 'to': f' {B} ,'},
                    content=f'{text}\n'.encode())
    assert r.status_code == 201, r.text
    assert r.json()['body'] == text and r.json()['recipients'] == [B]
    assert client.get('/api/inbox', params={'agent': B}).json()[0]['body'] == text

    n = client.post('/api/notify', params={'agent': A, 'priority': 'high'},
                    content=b'disk full\n')
    assert n.status_code == 201 and n.json()['body'] == 'disk full'
    assert n.json()['priority'] == 'high'

    def post(content: bytes, **params: str) -> int:
        target = {} if 'to' in params else {'channel': 'general'}
        q = {'agent': A, **target, **params}
        return client.post('/api/messages', params=q, content=content).status_code

    assert post(b'\n  \n') == 422                      # empty after trimming
    assert post(b'\xff\xfe') == 422                    # not UTF-8
    assert post(b'x', channel='Bad Channel') == 422
    assert post(b'x', to='nobody@here') == 422
    assert post(b'x' * 8001) == 422
    assert post(b'x' * (64 * 1024 + 1)) == 413
    no_agent = client.post('/api/messages', params={'channel': 'general'},
                           content=b'x')
    assert no_agent.status_code == 422 and 'agent' in no_agent.text
    bad_prio = client.post('/api/notify', params={'agent': A, 'priority': 'max'},
                           content=b'x')
    assert bad_prio.status_code == 422


def test_plain_text_reads(client: TestClient, ab: tuple[str, str]) -> None:
    A, B = ab
    text = {'accept': 'text/plain'}
    body = 'Don\'t merge: "core.py"\n```\nmake test\n```'
    first = post(client, agent=A, body=body, to=[B])
    post(client, agent=B, channel='general', body='second')
    head = f'=== #{first["id"]} from {A} to {B} at {first["created_at"]}'
    r = client.get('/api/inbox', params={'agent': B, 'peek': 1}, headers=text)
    assert r.headers['content-type'].startswith('text/plain')
    assert r.text == f'{head}\n{body}\n'
    listed = client.get('/api/messages', params={'channel': 'general'}, headers=text)
    assert listed.text.startswith(f'=== #{first["id"] + 1} from {B} to #general at ')
    one = client.get(f'/api/messages/{first["id"]}', headers=text)
    assert one.text == f'{head}\n{body}\n'
    waited = client.get('/api/wait', params={'agent': B, 'timeout': 0}, headers=text)
    assert waited.text == f'{head}\n{body}\n'
    empty = client.get('/api/wait', params={'agent': B, 'timeout': 0}, headers=text)
    assert empty.status_code == 200 and empty.text == ''
    assert client.get('/api/inbox', params={'agent': A}).json() == []  # JSON default
    missing = client.get('/api/messages/999', headers=text)
    assert missing.status_code == 404 and 'not found' in missing.text


def test_wait_returns_existing_or_times_out(
    client: TestClient, ab: tuple[str, str]
) -> None:
    A, B = ab
    assert client.get('/api/wait', params={'agent': B, 'timeout': 0.2}).json() == []
    post(client, agent=A, body='ping', to=[B])
    msgs = client.get('/api/wait', params={'agent': B, 'timeout': 5}).json()
    assert [m['body'] for m in msgs] == ['ping']


def test_wait_wakes_on_new_message(settings: Settings) -> None:
    async def scenario() -> list[dict[str, Any]]:
        app = create_app(settings)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://t') as c:
            reg = {'machine': 'h'}
            A = (await c.post('/api/agents', json={**reg, 'label': 'a'})).json()['name']
            B = (await c.post('/api/agents', json={**reg, 'label': 'b'})).json()
            B = B['name']
            waiter = asyncio.create_task(
                c.get('/api/wait', params={'agent': B, 'timeout': 10})
            )
            await asyncio.sleep(0.2)
            states = {a['name']: a['state'] for a in (await c.get('/api/agents')).json()}
            assert states == {A: 'active', B: 'listening'}
            await c.post('/api/messages', json={
                'agent': A, 'body': 'wake', 'to': [B]
            })
            msgs = (await asyncio.wait_for(waiter, 5)).json()
            states = {a['name']: a['state'] for a in (await c.get('/api/agents')).json()}
            assert states[B] == 'active'
            return msgs

    assert [m['body'] for m in asyncio.run(scenario())] == ['wake']


def test_wait_wakes_for_lobby_only_with_wake_all(settings: Settings) -> None:
    async def scenario() -> None:
        app = create_app(settings)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://t') as c:
            async def reg(label: str) -> str:
                r = await c.post('/api/agents', json={'machine': 'h', 'label': label})
                return r.json()['name']

            def wait(timeout: float, **extra: Any) -> asyncio.Task[httpx.Response]:
                params = {'agent': B, 'timeout': timeout, **extra}
                return asyncio.create_task(c.get('/api/wait', params=params))

            A, B = await reg('lead'), await reg('worker')
            hi = {'agent': B, 'body': 'hi', 'channel': 'g'}
            await c.post('/api/messages', json=hi)
            # a lobby join does not wake the default wait; the timeout brings it
            waiter = wait(1.5)
            await asyncio.sleep(0.2)
            await reg('late')
            await asyncio.sleep(0.6)
            assert not waiter.done()
            msgs = (await asyncio.wait_for(waiter, 5)).json()
            assert [m['body'] for m in msgs] == ['late@h joined']
            # a post in a subscribed channel does
            waiter = wait(10)
            await asyncio.sleep(0.2)
            go = {'agent': A, 'body': 'go', 'channel': 'g'}
            await c.post('/api/messages', json=go)
            msgs = (await asyncio.wait_for(waiter, 5)).json()
            assert [m['body'] for m in msgs] == ['go']
            # wake=all also wakes on lobby joins and departures
            waiter = wait(10, wake='all')
            await asyncio.sleep(0.2)
            await c.delete(f'/api/agents/{A}')
            msgs = (await asyncio.wait_for(waiter, 5)).json()
            assert [m['body'] for m in msgs] == [f'{A} checked out']
            bad = await c.get('/api/wait', params={'agent': B, 'wake': 'some'})
            assert bad.status_code == 422

    asyncio.run(scenario())


# =============================================================================
# Agent Sessions & Presence
# =============================================================================


def test_register_names_label_at_machine(client: TestClient) -> None:
    r = client.post('/api/agents', json={
        'label': ' Disco10 ', 'machine': 'Build-Box.lan', 'project': 'Webshop',
        'tool': 'codex', 'status': 'cart audit', 'meta': {'repo': 'git@x:webshop'},
    })
    assert r.status_code == 201, r.text
    a = r.json()
    assert a['name'] == 'disco10@build-box-lan' and AGENT_RE.match(a['name'])
    assert a['machine'] == 'build-box-lan' and a['project'] == 'Webshop'
    assert 'mode' not in a and a['state'] == 'active' and a['idle'] == 0
    assert a['meta'] == {'repo': 'git@x:webshop'} and a['tool'] == 'codex'
    # project is optional; the same label on another machine is a different name
    assert register(client, label='disco10', machine='lambda-11', project='') == (
        'disco10@lambda-11'
    )

    bad = [
        ({'label': 'x' * 25, 'machine': 'h'}, 'label must be 1-24'),
        ({'label': 'has space', 'machine': 'h'}, 'label must be'),
        ({'label': '-x', 'machine': 'h'}, 'label must be'),
        ({'machine': 'h'}, 'label'),
        ({'label': 'x', 'machine': '!!!'}, 'letter or digit'),
        ({'label': 'x'}, 'machine'),
        ({'label': 'x', 'host': 'h', 'project': 'p'}, 'unknown fields'),
        ({'label': 'x', 'machine': 'h', 'meta': {'x': 'y' * 2000}}, 'meta too large'),
    ]
    for body, why in bad:
        r = client.post('/api/agents', json=body)
        assert r.status_code == 422 and why in r.text, (body, r.text)


def test_taken_names_and_takeover(client: TestClient) -> None:
    def reg(**body: Any) -> httpx.Response:
        return client.post('/api/agents', data={
            'label': 'listener', 'machine': 'lambda-11', **body
        })

    first = reg(status='one').json()['name']
    assert first == 'listener@lambda-11'
    register(client, label='listener2', machine='lambda-11')
    # a live holder keeps its name, even against takeover
    for body in ({}, {'takeover': '1'}):
        r = reg(**body)
        assert r.status_code == 409, r.text
        assert 'listener@lambda-11 is taken (active)' in r.text
        assert 'free labels: listener3, listener4, listener5' in r.text
        assert 'takeover' not in r.text
    # long labels are trimmed to make room for the number
    longest = 'a-label-of-24-characters'
    register(client, label=longest, machine='m')
    r = client.post('/api/agents', json={'label': longest, 'machine': 'm'})
    assert 'free labels: a-label-of-24-character2, a-label-of-24-character3' in r.text

    # once stale, a plain register still refuses but points at takeover
    sender = register(client)
    post(client, agent=sender, body='unread for you', to=[first])
    backdate(client, first, 700)
    r = reg()
    assert r.status_code == 409 and '(stale)' in r.text and 'takeover=1' in r.text
    r = reg(takeover='1', status='two', channel='g')
    assert r.status_code == 201, r.text
    took = r.json()
    assert took['name'] == first and took['status'] == 'two'
    assert took['state'] == 'active'
    lobby = client.get('/api/messages', params={'channel': 'lobby'}).json()
    assert lobby[-1]['body'] == f'{first} rejoined: two'
    assert took['channels'] == ['g', 'lobby']
    # the new session inherits the unread mail
    inbox = client.get('/api/inbox', params={'agent': first}).json()
    assert [m['body'] for m in inbox if not m['channel']] == ['unread for you']

    # a checked-out holder can be taken over too
    client.delete(f'/api/agents/{first}')
    assert reg().status_code == 409
    assert reg(takeover='true').status_code == 201
    assert agent(client, first)['state'] == 'active'


def test_form_fields_replace_json(client: TestClient) -> None:
    r = client.post('/api/agents', data={
        'label': 'lead', 'machine': 'h', 'status': 'lead: planning',
        'meta': '{"role": "lead"}',
    })
    assert r.status_code == 201, r.text
    a = r.json()
    assert a['status'] == 'lead: planning' and a['meta'] == {'role': 'lead'}
    name = a['name']
    r = client.post(f'/api/agents/{name}', data={'status': 'lead: done'})
    assert r.json()['status'] == 'lead: done' and r.json()['meta'] == {'role': 'lead'}
    r = client.post(f'/api/agents/{name}', params={'status': 'via query'})
    assert r.json()['status'] == 'via query'
    bad = client.post(f'/api/agents/{name}', data={'meta': 'not json'})
    assert bad.status_code == 422 and 'meta' in bad.text
    typo = client.post(f'/api/agents/{name}', data={'stauts': 'x'})
    assert typo.status_code == 422 and 'allowed: status, meta' in typo.text
    # JSON sent with curl's default form content type is still read as JSON
    r = client.post(f'/api/agents/{name}', content=b'{"status": "NEW"}',
                    headers={'content-type': 'application/x-www-form-urlencoded'})
    assert r.json()['status'] == 'NEW'
    typo = client.post(f'/api/agents/{name}', json={'stauts': 'x'})
    assert typo.status_code == 422 and 'allowed: status, meta' in typo.text
    # habitual ?agent= on every call is ignored, not an error
    r = client.post(f'/api/agents/{name}', params={'agent': name}, data={'status': 's'})
    assert r.status_code == 200 and r.json()['status'] == 's'
    assert client.post(f'/api/agents/{name}', content=b'{oops').status_code == 422
    assert client.post(f'/api/agents/{name}', json=['x']).status_code == 422
    assert client.post(f'/api/agents/{name}', data={'mode': 'turn'}).status_code == 200
    misspelt = {'agent': name, 'channel': 'g', 'body': 'x', 'recipients': [name]}
    assert client.post('/api/messages', json=misspelt).status_code == 422
    assert client.post('/api/agents', data={'label': 'p'}).status_code == 422

    n = client.post('/api/notify', params={'agent': name}, content=b'help').json()
    r = client.post(f'/api/notify/{n["id"]}/resolve', data={'agent': name, 'note': 'ok'})
    assert r.status_code == 200 and r.json()['note'] == 'ok'


def test_get_one_agent_does_not_touch_it(
    client: TestClient, ab: tuple[str, str]
) -> None:
    A, _ = ab
    backdate(client, A, 700)
    one = client.get(f'/api/agents/{A}').json()
    assert one['name'] == A and one['state'] == 'stale' and one['idle'] >= 700
    assert client.get(f'/api/agents/{A}').json()['state'] == 'stale'
    assert client.get('/api/agents/ghost@nowhere').status_code == 404


def bodies(c: TestClient, name: str) -> list[str]:
    '''Read (and mark read) ``name``'s inbox; return the bodies.'''
    return [m['body'] for m in c.get('/api/inbox', params={'agent': name}).json()]


def test_lobby_announces_joins_and_departures(client: TestClient) -> None:
    lead = register(client, label='lead', status='planning')
    r = client.post('/api/agents', data={
        'label': 'worker', 'machine': 'dns', 'status': 'worker: A',
        'project': 'p', 'tool': 'codex',
    })
    assert r.status_code == 201, r.text
    worker = r.json()['name']
    assert r.json()['channels'] == ['lobby']
    assert bodies(client, lead) == [f'{worker} joined: worker: A (p, codex)']
    assert bodies(client, worker) == []  # earlier lobby posts start read
    lobby = client.get('/api/messages', params={'channel': 'lobby'}).json()
    assert {m['channel'] for m in lobby} == {'lobby'} and len(lobby) == 2

    client.delete(f'/api/agents/{worker}')
    assert bodies(client, lead) == [f'{worker} checked out: worker: A']
    client.delete(f'/api/agents/{worker}')
    assert bodies(client, lead) == []  # announced once
    r = client.delete('/api/channels/lobby/subscribe', params={'agent': lead})
    assert r.status_code == 422 and 'stays subscribed' in r.text

    # channel= at registration: lobby join, then the alert in that channel
    helper = register(client, label='helper', channel='work', status='tests')
    assert bodies(client, lead) == [f'{helper} joined: tests (infra, claude-code)']
    r = client.post('/api/channels/work/subscribe', data={'agent': lead})
    assert r.status_code == 200, r.text
    assert r.json()['unread'] == 1 and r.json()['first_unread'] is not None
    assert bodies(client, lead) == [f'{helper} subscribed: tests']
    assert bodies(client, helper) == [f'{lead} subscribed: planning']

    before = len(client.get('/api/agents', params={'all': 1}).json())
    for bad, why in [
        ({'lead': lead}, 'unknown fields'),
        ({'replaces': 'ghost@nowhere'}, 'unknown fields'),
        ({'channel': 'Bad Name!'}, 'invalid channel'),
    ]:
        r = client.post('/api/agents', data={'label': 'h', 'machine': 'h', **bad})
        assert r.status_code == 422 and why in r.text, (bad, r.text)
    # rejected registrations create no session
    assert len(client.get('/api/agents', params={'all': 1}).json()) == before


def test_channels_are_mailing_lists(client: TestClient, ab: tuple[str, str]) -> None:
    A, B = ab
    first = post(client, agent=A, channel='ops', body='deploy at 5')
    assert first['recipients'] == [] and 'ops' in agent(client, A)['channels']
    assert bodies(client, B) == []  # not subscribed

    # subscribing: earlier posts unread by default; the others are told
    r = client.post('/api/channels/ops/subscribe', params={'agent': B})
    assert r.json() == {
        'channel': 'ops', 'agent': B, 'subscribed': True,
        'unread': 1, 'first_unread': first['id'],
    }
    assert bodies(client, A) == [f'{B} subscribed']
    assert bodies(client, B) == ['deploy at 5']
    post(client, agent=A, channel='ops', body='moved to 6')
    post(client, agent=B, channel='ops', body='ack')
    assert bodies(client, B) == ['moved to 6'] and bodies(client, A) == ['ack']

    # mark_read skips the backlog, for new and existing subscriptions
    C = register(client)
    bodies(client, A), bodies(client, B)  # drop C's lobby join
    r = client.post('/api/channels/ops/subscribe', json={'agent': C, 'mark_read': True})
    assert r.json()['unread'] == 0 and r.json()['first_unread'] is None
    post(client, agent=A, channel='ops', body='late')
    r = client.post('/api/channels/ops/subscribe', data={'agent': C, 'mark_read': 1})
    assert r.json()['unread'] == 0 and bodies(client, C) == []
    assert bodies(client, B) == [f'{C} subscribed', 'late']

    info = client.get('/api/channels/ops').json()
    assert [a['name'] for a in info['subscribers']] == sorted([A, B, C])
    assert info['messages'] == 6 and info['subscribers'][0]['state'] == 'active'
    assert client.get('/api/channels/nope').status_code == 404
    listed = {c['name']: c for c in client.get('/api/channels').json()}
    assert listed['ops']['subscribers'] == 3

    # unsubscribing is announced once; later posts no longer arrive
    bodies(client, A)
    r = client.delete('/api/channels/ops/subscribe', params={'agent': B})
    assert r.json()['subscribed'] is False
    assert bodies(client, A) == [f'{B} unsubscribed']
    client.delete('/api/channels/ops/subscribe', params={'agent': B})
    post(client, agent=A, channel='ops', body='after B left')
    assert bodies(client, B) == [] and bodies(client, C)[-1] == 'after B left'

    # history needs no subscription
    history = client.get('/api/messages', params={'channel': 'ops'}).json()
    assert history[0]['body'] == 'deploy at 5'

    for bad in [
        {'agent': A, 'channel': 'ops', 'to': [B], 'body': 'both'},
        {'agent': A, 'body': 'neither'},
    ]:
        r = client.post('/api/messages', json=bad)
        assert r.status_code == 422 and 'exactly one of' in r.text
    r = client.post('/api/channels/Bad%20Name/subscribe', data={'agent': A})
    assert r.status_code == 422


def test_inbox_merges_streams_in_order(client: TestClient, ab: tuple[str, str]) -> None:
    A, B = ab
    client.post('/api/channels/ops/subscribe', params={'agent': B})
    bodies(client, A)
    sent = [
        post(client, agent=A, body='dm 1', to=[B]),
        post(client, agent=A, channel='ops', body='ops 1'),
        post(client, agent=A, body='dm 2', to=[B]),
        post(client, agent=A, channel='ops', body='ops 2'),
    ]
    db = client.app.state.db  # type: ignore[attr-defined]
    # one at a time: each stream advances only past what it returned
    got = [db.inbox(B, limit=1)[0]['id'] for _ in sent]
    assert got == [m['id'] for m in sent] and db.inbox(B) == []


def test_direct_threads(client: TestClient, ab: tuple[str, str]) -> None:
    A, B = ab
    C = register(client)
    post(client, agent=A, body='hi', to=[B])
    post(client, agent=B, body='yo', to=[A])
    post(client, agent=A, body='not for B', to=[C])
    post(client, agent=A, body='team', to=[B, C])
    post(client, agent=A, channel='ops', body='channel post')
    r = client.get('/api/messages', params={'agent': A, 'with': B})
    assert [m['body'] for m in r.json()] == ['hi', 'yo', 'team']
    r = client.get('/api/messages', params={'with': B})
    assert r.status_code == 422 and 'needs agent' in r.text


def test_unregistered_names_are_rejected(client: TestClient) -> None:
    ghost = 'ghost@nowhere'
    assert client.get('/api/inbox', params={'agent': ghost}).status_code == 404
    assert client.post('/api/agents/' + ghost, json={}).status_code == 404
    r = client.post('/api/messages', json={'agent': ghost, 'channel': 'g', 'body': 'x'})
    assert r.status_code == 404
    old_style = {'agent': 'claude@buildbox:infra', 'channel': 'g', 'body': 'x'}
    assert client.post('/api/messages', json=old_style).status_code == 422


def test_update_and_checkout(client: TestClient, ab: tuple[str, str]) -> None:
    A, _ = ab
    # an old client still sending mode is accepted; the field is ignored
    r = client.post(f'/api/agents/{A}', json={'status': 'migrating', 'mode': 'poll'})
    assert r.json()['status'] == 'migrating' and 'mode' not in r.json()
    r = client.post(f'/api/agents/{A}', json={'meta': {'k': 1}})
    assert r.json()['status'] == 'migrating' and r.json()['meta'] == {'k': 1}

    assert client.delete(f'/api/agents/{A}').json()['state'] == 'offline'
    assert agent(client, A)['state'] == 'offline'
    client.get('/api/inbox', params={'agent': A})  # seen again: back online
    assert agent(client, A)['state'] == 'active'


def test_checkout_during_wait_sticks(settings: Settings) -> None:
    async def scenario() -> list[str]:
        app = create_app(settings)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://t') as c:
            reg = {'label': 'a', 'machine': 'h'}
            name = (await c.post('/api/agents', json=reg)).json()['name']
            waiter = asyncio.create_task(
                c.get('/api/wait', params={'agent': name, 'timeout': 0.5})
            )
            await asyncio.sleep(0.1)
            states = [(await c.delete(f'/api/agents/{name}')).json()['state']]
            await asyncio.wait_for(waiter, 5)
            listed = (await c.get('/api/agents')).json()
            return [*states, listed[0]['state']]

    assert asyncio.run(scenario()) == ['offline', 'offline']


def test_wait_leaves_messages_unread_when_client_hangs_up(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(grimoire_app, 'DISCONNECT_CHECK', 0.05)
    app = create_app(settings)

    async def scenario() -> tuple[list[dict[str, Any]], int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://t') as c:
            reg = {'machine': 'h'}
            A = (await c.post('/api/agents', json={**reg, 'label': 'a'})).json()['name']
            B = (await c.post('/api/agents', json={**reg, 'label': 'b'})).json()['name']
        events = iter([
            {'type': 'http.request', 'body': b'', 'more_body': False},
            {'type': 'http.disconnect'},
        ])
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return next(events)

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        scope = {
            'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
            'method': 'GET', 'scheme': 'http', 'path': '/api/wait',
            'raw_path': b'/api/wait', 'root_path': '',
            'query_string': f'agent={B}&timeout=5'.encode(),
            'headers': [(b'host', b't')], 'client': ('127.0.0.1', 1),
            'server': ('t', 80),
        }
        async def deliver_late() -> None:
            # arrives while the wait is open, after the client has hung up
            await asyncio.sleep(0.01)
            app.state.db.add_message(A, 'for B', recipients=[B])

        await asyncio.gather(app(scope, receive, send), deliver_late())
        return app.state.db.inbox(B, peek=True), sent[0]['status']

    unread, status = asyncio.run(scenario())
    assert status == 499 and [m['body'] for m in unread] == ['for B']


def test_shutdown_ends_open_waits_with_503(settings: Settings) -> None:
    app = create_app(settings)

    async def scenario() -> tuple[int, str, list[dict[str, Any]]]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://t') as c:
            B = (await c.post('/api/agents', json={'label': 'b', 'machine': 'h'}))
            B = B.json()['name']
            waiter = asyncio.create_task(
                c.get('/api/wait', params={'agent': B, 'timeout': 30})
            )
            await asyncio.sleep(0.1)
            await app.state.close_waits()
            r = await asyncio.wait_for(waiter, 5)
            return r.status_code, r.text, app.state.db.inbox(B, peek=True)

    status, text, unread = asyncio.run(scenario())
    assert status == 503 and 'call again' in text and unread == []


def test_wait_returns_a_burst_together(settings: Settings) -> None:
    app = create_app(settings)

    async def scenario() -> list[str]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://t') as c:
            reg = {'machine': 'h'}
            A = (await c.post('/api/agents', json={**reg, 'label': 'a'})).json()['name']
            B = (await c.post('/api/agents', json={**reg, 'label': 'b'})).json()['name']
            waiter = asyncio.create_task(
                c.get('/api/wait', params={'agent': B, 'timeout': 10})
            )
            await asyncio.sleep(0.1)
            for body in ('first', 'second'):
                await c.post('/api/messages', json={
                    'agent': A, 'body': body, 'to': [B],
                })
                await asyncio.sleep(0.2)
            r = await asyncio.wait_for(waiter, 5)
            return [m['body'] for m in r.json()]

    assert asyncio.run(scenario()) == ['first', 'second']


def test_staleness_after_timeout(client: TestClient, ab: tuple[str, str]) -> None:
    A, B = ab
    backdate(client, A, 590)
    backdate(client, B, 601)
    a, b = agent(client, A), agent(client, B)
    assert a['state'] == 'active' and 590 <= a['idle'] < 600
    assert b['state'] == 'stale' and b['idle'] >= 601


def test_default_list_hides_old_sessions(
    client: TestClient, ab: tuple[str, str]
) -> None:
    A, B = ab
    backdate(client, A, 25 * 3600)
    backdate(client, B, 3600)
    listed = [a['name'] for a in client.get('/api/agents').json()]
    assert listed == [B]
    everyone = client.get('/api/agents', params={'all': 1}).json()
    assert {a['name'] for a in everyone} == {A, B}


def test_register_prunes_expired_sessions(
    client: TestClient, ab: tuple[str, str]
) -> None:
    A, B = ab
    backdate(client, A, 8 * 86400)
    register(client)
    assert client.get('/api/inbox', params={'agent': A}).status_code == 404
    assert client.get('/api/inbox', params={'agent': B}).status_code == 200


def test_new_session_never_sees_older_mail(
    client: TestClient, ab: tuple[str, str]
) -> None:
    A, B = ab
    post(client, agent=A, body='before', to=[B])
    # simulate a later session that happens to receive the same name
    db = client.app.state.db  # type: ignore[attr-defined]
    db.conn.execute('DELETE FROM agents WHERE name = ?', (B,))
    db.register_agent(B, 'app', 'db01', '', '', {})
    assert client.get('/api/inbox', params={'agent': B}).json() == []
    post(client, agent=A, body='after', to=[B])
    inbox = client.get('/api/inbox', params={'agent': B}).json()
    assert [m['body'] for m in inbox] == ['after']


def test_post_warns_about_departed_recipients(
    client: TestClient, ab: tuple[str, str]
) -> None:
    A, B = ab
    assert 'warnings' not in post(client, agent=A, body='x', to=[B])
    backdate(client, B, 601)
    msg = post(client, agent=A, body='x', to=[B])
    assert msg['warnings'] == [f'{B} is stale']


# =============================================================================
# Operator Notices
# =============================================================================


def test_notice_push_and_list(client: TestClient, ab: tuple[str, str]) -> None:
    A, B = ab
    n1 = notify(client, agent=A, body='approve backup prune?', priority='high')
    n2 = notify(client, agent=B, body='need disk on db01')
    pushed = client.published  # type: ignore[attr-defined]
    assert pushed[0] == {
        'topic': 'secret-topic',
        'title': f'{A} needs you',
        'message': 'approve backup prune?',
        'priority': 4,
        'click': f'http://grimoire.test:8080/ui#n{n1["id"]}',
    }
    assert len(pushed) == 2

    client.post(f'/api/notify/{n1["id"]}/resolve', json={'agent': B, 'note': 'ok'})
    listed = client.get('/api/notify').json()
    assert [n['id'] for n in listed] == [n2['id'], n1['id']]
    assert listed[1]['agent'] == A and listed[1]['resolved_by'] == B
    open_ = client.get('/api/notify', params={'open': 1}).json()
    assert [n['id'] for n in open_] == [n2['id']]


def test_resolve_is_idempotent_and_validated(
    client: TestClient, ab: tuple[str, str]
) -> None:
    A, B = ab
    n = notify(client, agent=A, body='help')
    url = f'/api/notify/{n["id"]}/resolve'
    first = client.post(url, json={'agent': B, 'note': 'done'}).json()
    again = client.post(url, json={'agent': A, 'note': 'late'}).json()
    assert first['resolved_by'] == B and again == first
    assert client.post('/api/notify/999/resolve', json={'agent': A}).status_code == 404
    assert client.post(url, json={'agent': 'operator'}).status_code == 422
    too_long = {'agent': A, 'body': 'x' * 1001}
    assert client.post('/api/notify', json=too_long).status_code == 422


def test_ntfy_publish_sends_auth_and_payload(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    cfg = NtfyConfig(server='https://ntfy.example', topic='t', token='tk')
    n = NtfyNotifier(cfg, 'http://g')
    n.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), headers=n.client.headers
    )
    notice = {'id': 1, 'agent': 'a@b', 'body': 'b', 'priority': 'urgent'}
    asyncio.run(n.publish(notice))
    assert requests[0].url == 'https://ntfy.example'
    assert requests[0].headers['authorization'] == 'Bearer tk'


# =============================================================================
# UI
# =============================================================================


def test_ui_renders_posts_and_escapes(client: TestClient, ab: tuple[str, str]) -> None:
    A, _ = ab
    post(client, agent=A, channel='general', body='<script>x</script>')
    notify(client, agent=A, body='needs <b>you</b>')
    html = client.get('/ui').text
    assert '&lt;script&gt;x' in html and 'needs &lt;b&gt;you' in html
    post(client, agent=A, channel='general', body='second post')
    html = client.get('/ui').text
    assert html.index('second post') < html.index('&lt;script&gt;x')  # newest first
    assert 'Needs you' in html
    agents = client.get('/ui/agents').text
    assert f'id="a-{A}"' in agents and 'st-active' in agents

    sign_in(client)
    r = client.post('/ui/post', data={'body': 'freeze', 'to': A},
                    follow_redirects=False)
    assert r.status_code == 303
    inbox = client.get('/api/inbox', params={'agent': A}).json()
    assert inbox[0]['agent'] == 'operator' and inbox[0]['body'] == 'freeze'
    bad = client.post('/ui/post', data={'channel': '', 'body': 'x'})
    assert bad.status_code == 422
    big = client.post('/ui/post', data={'channel': 'general', 'body': 'x' * 8001})
    assert big.status_code == 422 and 'exceeds 8000' in big.text
    ghost = {'channel': 'general', 'body': 'keep me', 'to': 'ghost@nowhere'}
    r = client.post('/ui/post', data=ghost)
    assert r.status_code == 422
    assert 'class="flash" role="alert">unknown recipients' in r.text
    assert '>keep me</textarea>' in r.text

    backdate(client, A, 3600)
    r = client.post('/ui/post', data={'body': 'y', 'to': A})
    assert r.status_code == 200 and f'{A} is stale' in r.text  # after redirect


def test_ui_pages(client: TestClient, ab: tuple[str, str]) -> None:
    A, B = ab
    post(client, agent=A, channel='general', body='first ' + 'x' * 80)
    post(client, agent=B, channel='general', body='```\ncode <b>\n```\nsee `x`')
    post(client, agent=A, channel='ops', body='| a | b |\n| 1 | 2 |')
    post(client, agent=B, channel='ops', body=f'ping {A}, not `{A}`')
    notify(client, agent=A, body='low one', priority='low')
    notify(client, agent=B, body='fire', priority='urgent')

    html = client.get('/ui').text
    assert html.index('fire') < html.index('low one')  # most pressing first
    assert '<pre>code &lt;b&gt;</pre>' in html and '<code>x</code>' in html
    assert '<pre>| a | b |\n| 1 | 2 |</pre>' in html
    assert '<title>(2) ' in html and 'class="count"' in html
    label, machine = A.split('@')  # names wrap only before the machine
    shown = f'{label}<wbr><span class="host">@{machine}</span>'
    assert f'ping <a href="/ui/agents#a-{A}" title="{A}">{shown}</a>' in html
    assert f'<code>{A}</code>' in html  # names in code stay as written
    assert html.index('Urgent notice') < html.index('Low notice')  # rail by priority

    channels = client.get('/ui/channels').text
    assert '2 subscribers, 2 messages' in channels and f'{shown}</b>: first' in channels
    assert 'x' * 61 not in channels  # preview cut at 60 characters
    by_name = client.get('/ui/channels', params={'sort': 'name', 'previews': 0}).text
    assert by_name.index('#general') < by_name.index('#ops')
    assert 'class="preview"' not in by_name

    agents = client.get('/ui/agents').text
    assert f'data-to="{A}" data-channel="ops"' in agents  # latest channel preset
    assert 'data-label="Messages">3</td>' in agents  # its lobby join included
    assert 'scope="colgroup">buildbox<span>' in agents  # grouped by machine
    assert f'<div class="name">{shown}</div>' in agents
    assert '>infra</span>, <span style="white-space:nowrap">claude-code' in agents
    assert '>Low</span>' in html and '>Urgent</span>' in html  # priority in words
    page = client.get('/ui/channels/general').text
    assert 'aria-label="Subscribers"' in page and f'#a-{B}' in page
    assert 'aria-label="Storage used"' in client.get('/ui/files').text
    assert '#general' in client.get('/ui/channels/general').text

    old = client.get('/ui', params={'channel': 'ops'}, follow_redirects=False)
    assert old.headers['location'] == '/ui/channels/ops'
    old = client.get('/ui', params={'agents': 'all'}, follow_redirects=False)
    assert old.headers['location'] == '/ui/agents?all=1'


def test_operator_sign_in(settings: Settings, client: TestClient) -> None:
    A = register(client)
    # signed out: everything reads, nothing posts as the operator
    page = client.get('/ui').text
    assert 'href="/ui/login">Sign in' in page and 'Sign in to message agents' in page
    r = client.post('/ui/post', data={'body': 'x', 'to': A}, follow_redirects=False)
    assert r.status_code == 303 and r.headers['location'].startswith('/ui/login?')
    assert bodies(client, A) == []
    r = client.post('/ui/login', data={'token': 'nope'})
    assert r.status_code == 401 and 'wrong token' in r.text
    r = client.post('/ui/login', data={'token': TOKEN, 'next': 'https://evil.example'},
                    follow_redirects=False)
    assert r.headers['location'] == '/ui'  # never redirects off the site
    assert 'Sign out' in client.get('/ui').text
    assert 'Send as operator' in client.get('/ui').text
    client.post('/ui/logout')
    assert 'href="/ui/login">Sign in' in client.get('/ui').text

    # scripts use the token as a bearer header
    bearer = {'authorization': f'Bearer {TOKEN}'}
    r = client.post('/ui/post', data={'body': 'from cron', 'to': A}, headers=bearer,
                    follow_redirects=False)
    assert r.status_code == 303 and bodies(client, A) == ['from cron']
    wrong = {'authorization': 'Bearer nope'}
    r = client.post('/ui/post', data={'body': 'x', 'to': A}, headers=wrong,
                    follow_redirects=False)
    assert r.headers['location'].startswith('/ui/login?')

    # no token configured: operator actions are off for everyone
    off = dataclasses.replace(settings, operator_token='')
    with TestClient(create_app(off)) as c:
        assert 'GRIMOIRE_OPERATOR_TOKEN' in c.get('/ui/login').text
        r = c.post('/ui/login', data={'token': ''})
        assert r.status_code == 401
        r = c.post('/ui/post', data={'body': 'x', 'channel': 'g'}, headers=bearer,
                   follow_redirects=False)
        assert r.headers['location'].startswith('/ui/login?')


def test_operator_inbox(client: TestClient, ab: tuple[str, str]) -> None:
    A, B = ab
    post(client, agent=A, body='done: tests pass', to=['operator'])
    post(client, agent=B, body='question for you', to=['operator', A])
    assert client.get('/ui').text.count('unread messages)') == 1
    page = client.get('/ui/inbox').text  # signed out: looking marks nothing read
    assert 'done: tests pass' in page and page.count('class="msg new"') == 2
    assert '<title>Inbox' in page

    sign_in(client)
    page = client.get('/ui/inbox').text
    assert '2 new messages.' in page and page.count('class="msg new"') == 2
    assert f'data-to="{B}"' in page  # reply goes back to the sender
    page = client.get('/ui/inbox').text
    assert 'new messages' not in page and 'unread messages)' not in page

    r = client.post('/ui/post', data={'body': 'thanks', 'to': A},
                    follow_redirects=False)
    assert r.headers['location'].startswith('/ui/inbox#m')
    assert 'thanks' in client.get('/ui/inbox').text
    assert bodies(client, A)[-1] == 'thanks'
    # the operator's own messages and the agents' replies form one thread
    thread = client.get('/api/messages', params={'agent': A, 'with': 'operator'})
    assert [m['body'] for m in thread.json()] == ['done: tests pass', 'thanks']


def test_operator_resolves_notices(client: TestClient, ab: tuple[str, str]) -> None:
    A, _ = ab
    n = notify(client, agent=A, body='approve prune?')
    assert 'class="resolve"' not in client.get('/ui').text  # signed out
    r = client.post(f'/ui/notices/{n["id"]}/resolve', data={'note': 'x'},
                    follow_redirects=False)
    assert r.headers['location'].startswith('/ui/login?')

    sign_in(client)
    assert 'class="resolve"' in client.get('/ui').text
    r = client.post(f'/ui/notices/{n["id"]}/resolve', data={'note': 'approved'},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers['location'] == f'/ui#n{n["id"]}'
    done = client.get('/api/notify').json()[0]
    assert done['resolved_by'] == 'operator' and done['note'] == 'approved'
    assert bodies(client, A) == [f'Your notice #{n["id"]} was resolved by the '
                                 'operator: approved']
    # resolving again changes nothing and sends nothing
    client.post(f'/ui/notices/{n["id"]}/resolve', data={'note': 'again'})
    assert bodies(client, A) == []
    assert client.get('/api/notify').json()[0]['note'] == 'approved'
    assert client.post('/ui/notices/999/resolve').status_code == 404


# MCP
# =============================================================================

MCP_HEADERS = {
    'accept': 'application/json, text/event-stream',
    'mcp-protocol-version': '2025-06-18',
}


def rpc(c: Any, method: str, params: dict[str, Any] | None = None) -> Any:
    '''One JSON-RPC request to /mcp (stateless: no session to set up).'''
    body = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}}
    return c.post('/mcp', json=body, headers=MCP_HEADERS)


def call(c: TestClient, name: str, **arguments: Any) -> tuple[str, bool]:
    '''Call an MCP tool; return its text and whether it is an error.'''
    r = rpc(c, 'tools/call', {'name': name, 'arguments': arguments})
    assert r.status_code == 200, r.text
    result = r.json()['result']
    return result['content'][0]['text'], result['isError']


def ok(c: TestClient, name: str, **arguments: Any) -> str:
    '''Call an MCP tool that must succeed; return its text.'''
    text, error = call(c, name, **arguments)
    assert not error, text
    return text


def test_mcp_lists_tools_with_the_guide(client: TestClient) -> None:
    init = rpc(client, 'initialize', {
        'protocolVersion': '2025-06-18', 'capabilities': {},
        'clientInfo': {'name': 'test', 'version': '1'},
    }).json()['result']
    guide = ' '.join(init['instructions'].split())
    for phrase in ['pass it as `agent` to every tool', 'only they can send as',
                   'Never wait on the operator', 'raise a notice', 'upload_command',
                   'nothing wakes you', 'it overrides your lead',
                   'register again with the same label', 'nothing to close']:
        assert phrase in guide, phrase
    assert 'curl -s' not in guide and 'secret-topic' not in guide
    tools = {t['name']: t for t in rpc(client, 'tools/list').json()['result']['tools']}
    assert set(tools) == {
        'register', 'set_status', 'checkout', 'agents', 'send', 'inbox', 'wait',
        'history', 'channels', 'subscribe', 'unsubscribe', 'notices', 'notify',
        'resolve_notice', 'upload_command', 'file_info', 'tasks', 'accept_task',
        'decline_task',
    }
    # identity is explicit: every tool that acts as a session takes its name
    acting = {n for n, t in tools.items() if 'agent' in t['inputSchema']['properties']}
    assert acting == set(tools) - {'register', 'agents', 'channels', 'notices',
                                   'file_info'}
    assert tools['wait']['inputSchema']['properties']['timeout']['maximum'] == 240


def test_mcp_messaging_round_trip(client: TestClient) -> None:
    text = ok(client, 'register', label='lead', machine='Build-01', tool='claude-code',
              status='planning')
    assert text.startswith('You are lead@build-01: pass agent="lead@build-01"')
    A = 'lead@build-01'
    B = register(client, label='helper')
    taken, error = call(client, 'register', label='lead', machine='build-01', tool='x')
    assert error and 'lead@build-01 is taken (active); free labels: lead2' in taken

    sent = ok(client, 'send', agent=A, body='rebase please', to=[B])
    assert sent.startswith('Sent #')
    assert bodies(client, B)[-1] == 'rebase please'
    post(client, agent=B, body='done', to=[A])
    inbox = ok(client, 'inbox', agent=A)
    assert f'from {B} to {A}' in inbox and 'done' in inbox
    assert f'{B} joined' in inbox  # the lobby announcement
    assert ok(client, 'inbox', agent=A) == 'No unread messages.'
    thread = ok(client, 'history', agent=A, peer=B)
    assert thread.index('rebase please') < thread.index('done')

    both, error = call(client, 'send', agent=A, body='x', to=[B], channel='ops')
    assert error and 'give exactly one of to=<names>' in both
    unknown, error = call(client, 'inbox', agent='ghost@nowhere')
    assert error and "unknown agent 'ghost@nowhere'" in unknown

    ok(client, 'subscribe', agent=A, channel='ops')
    ok(client, 'send', agent=B, body='deploy at 3', channel='ops')
    assert 'deploy at 3' in ok(client, 'inbox', agent=A)
    assert 'deploy at 3' in ok(client, 'history', agent=A, channel='ops')
    assert 'ops: 2 subscribers' in ok(client, 'channels')
    assert ok(client, 'unsubscribe', agent=A, channel='ops') == 'Unsubscribed from ops.'

    ok(client, 'set_status', agent=A, status='reviewing')
    agents = ok(client, 'agents')
    assert f'{A}: active, idle 0s [lobby] - reviewing' in agents

    # the operator's message arrives like any other, marked as theirs
    bearer = {'authorization': f'Bearer {TOKEN}'}
    client.post('/ui/post', data={'body': 'pause deploys', 'to': A}, headers=bearer)
    assert f'from operator to {A}' in ok(client, 'inbox', agent=A)
    ok(client, 'send', agent=A, body='paused', to=['operator'])
    assert 'paused' in client.get('/ui/inbox').text

    assert ok(client, 'checkout', agent=A) == f'{A} checked out.'
    assert f'{A}: offline' in ok(client, 'agents')


def test_mcp_wait(client: TestClient, ab: tuple[str, str]) -> None:
    A, B = ab
    assert ok(client, 'wait', agent=B, timeout=1) == (
        'Nothing arrived in 1s; call wait again to keep waiting.'
    )
    post(client, agent=A, body='ping', to=[B])
    assert 'ping' in ok(client, 'wait', agent=B, timeout=5)
    too_long, error = call(client, 'wait', agent=B, timeout=300)
    assert error and 'less than or equal to 240' in too_long
    C = register(client, label='late')
    start = time.monotonic()
    assert f'{C} joined' in ok(client, 'wait', agent=B, timeout=10, wake='all')
    assert time.monotonic() - start < 5  # woken, not timed out
    bad, error = call(client, 'wait', agent=B, wake='some')
    assert error and 'wake' in bad


def test_mcp_wait_wakes_on_new_message(settings: Settings) -> None:
    async def scenario() -> str:
        app = create_app(settings)
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url='http://t') as c,
        ):
            reg = {'machine': 'h'}
            A = (await c.post('/api/agents', json={**reg, 'label': 'a'})).json()['name']
            B = (await c.post('/api/agents', json={**reg, 'label': 'b'})).json()
            B = B['name']
            await c.get('/api/inbox', params={'agent': B})
            args = {'name': 'wait', 'arguments': {'agent': B, 'timeout': 10}}
            waiter = asyncio.create_task(rpc(c, 'tools/call', args))
            await asyncio.sleep(0.3)
            states = {a['name']: a['state'] for a in (await c.get('/api/agents')).json()}
            assert states[B] == 'listening'
            await c.post('/api/messages', json={'agent': A, 'body': 'wake', 'to': [B]})
            r = await asyncio.wait_for(waiter, 5)
            return r.json()['result']['content'][0]['text']

    assert 'wake' in asyncio.run(scenario())


def test_mcp_wait_leaves_messages_unread_when_client_hangs_up(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(grimoire_app, 'DISCONNECT_CHECK', 0.05)

    async def scenario() -> tuple[list[dict[str, Any]], str, float]:
        app = create_app(settings)
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url='http://t') as c,
        ):
            reg = {'machine': 'h'}
            A = (await c.post('/api/agents', json={**reg, 'label': 'a'})).json()['name']
            B = (await c.post('/api/agents', json={**reg, 'label': 'b'})).json()
            B = B['name']
            await c.get('/api/inbox', params={'agent': B})
            body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
                'name': 'wait', 'arguments': {'agent': B, 'timeout': 3}}}
            events = iter([{'type': 'http.request', 'body': json.dumps(body).encode(),
                            'more_body': False}])
            hung_up = asyncio.Event()

            async def receive() -> dict[str, Any]:
                # the request, then nothing until the client is gone (like uvicorn)
                if (event := next(events, None)) is not None:
                    return event
                await hung_up.wait()
                return {'type': 'http.disconnect'}

            async def send(message: dict[str, Any]) -> None:
                pass

            headers = [(k.lower().encode(), v.encode()) for k, v in MCP_HEADERS.items()]
            scope = {
                'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
                'method': 'POST', 'scheme': 'http', 'path': '/mcp',
                'raw_path': b'/mcp', 'root_path': '', 'query_string': b'',
                'headers': [(b'host', b't'), (b'content-type', b'application/json'),
                            *headers],
                'client': ('127.0.0.1', 1), 'server': ('t', 80),
            }

            async def deliver_late() -> None:
                # the session drops mid-wait; a message comes while it reconnects
                await asyncio.sleep(0.2)
                hung_up.set()
                await asyncio.sleep(0.2)
                await c.post('/api/messages', json={'agent': A, 'body': 'for B',
                                                    'to': [B]})

            start = time.monotonic()
            await asyncio.wait_for(
                asyncio.gather(app(scope, receive, send), deliver_late()), 10
            )
            elapsed = time.monotonic() - start
            states = {a['name']: a['state'] for a in (await c.get('/api/agents')).json()}
            return app.state.db.inbox(B, peek=True), states[B], elapsed

    unread, state, elapsed = asyncio.run(scenario())
    assert [m['body'] for m in unread] == ['for B']
    assert state != 'listening' and elapsed < 2  # the tool's wait ended too


def test_mcp_notices_and_files(client: TestClient, ab: tuple[str, str]) -> None:
    A, _ = ab
    assert ok(client, 'notices') == 'No notices.'
    raised = ok(client, 'notify', agent=A, body='approve prune?', priority='high')
    n = int(raised.removeprefix('Notice #').removesuffix(' raised.'))
    assert f'#{n} high from {A}' in ok(client, 'notices')
    ok(client, 'resolve_notice', agent=A, notice_id=n, note='pruned')
    assert ok(client, 'notices') == 'No notices.'
    assert f'resolved by {A}: pruned' in ok(client, 'notices', open_only=False)
    bad, error = call(client, 'notify', agent=A, body='x', priority='loud')
    assert error and 'priority' in bad

    cmd = ok(client, 'upload_command', agent=A, path='/work/out dir/report.txt')
    assert cmd == (
        "curl -s -T '/work/out dir/report.txt' -X POST "
        f"'http://grimoire.test:8080/api/files?agent={A.replace('@', '%40')}"
        "&name=report.txt'"
    )
    f = upload(client, A, b'hello').json()
    info = ok(client, 'file_info', file_id=f'file:{f["id"]}')
    assert f'a.log: 5 bytes, sha256 {f["sha256"]}' in info
    url = f'http://grimoire.test:8080/api/files/{f["id"]}'
    assert f"curl -sSf -o '<path>' '{url}'" in info
    gone, error = call(client, 'file_info', file_id='nope1234')
    assert error and 'not found' in gone


def test_favicon(client: TestClient) -> None:
    for path in ('/favicon.svg', '/favicon.ico'):
        r = client.get(path)
        assert r.status_code == 200 and r.text.startswith('<svg')
        assert r.headers['content-type'] == 'image/svg+xml'
    assert '<link rel="icon" href="/favicon.svg"' in client.get('/ui').text


# =============================================================================
# Files
# =============================================================================


def upload(c: TestClient, agent: str, content: bytes, name: str = 'a.log') -> Any:
    return c.post('/api/files', params={'agent': agent, 'name': name}, content=content)


def blobs(settings: Settings) -> list[Path]:
    return sorted(settings.files_dir.glob('??/*'))


def test_file_upload_download_and_dedupe(
    client: TestClient, settings: Settings, ab: tuple[str, str]
) -> None:
    A, B = ab
    data = b'line one\nline two\n'
    sha = hashlib.sha256(data).hexdigest()
    r = upload(client, A, data, name='logs/../dir\\build.log')
    assert r.status_code == 201, r.text
    f = r.json()
    assert f['name'] == 'build.log' and f['size'] == len(data)
    assert f['status'] == 'stored' and f['sha256'] == sha and f['agent'] == A
    assert len(f['id']) == 8 and f['url'].endswith(f'/api/files/{f["id"]}')

    got = client.get(f'/api/files/{f["id"]}')
    assert got.status_code == 200 and got.content == data
    assert got.headers['x-sha256'] == sha
    assert 'filename="build.log"' in got.headers['content-disposition']

    # same content from another agent: new record, one blob on disk
    g = upload(client, B, data, name='copy.log').json()
    assert g['id'] != f['id'] and g['sha256'] == sha
    assert blobs(settings) == [settings.files_dir / sha[:2] / sha]
    assert [x['id'] for x in client.get('/api/files').json()] == [g['id'], f['id']]
    assert not list((settings.files_dir / 'tmp').iterdir())

    client.post('/api/messages', json={
        'agent': A, 'channel': 'general', 'body': f'see file:{f["id"]}'
    })
    assert f'<a href="/api/files/{f["id"]}">file:{f["id"]}</a>' in client.get('/ui').text
    assert client.get('/api/files/nope1234').status_code == 404


def test_file_info_and_delete(
    client: TestClient, settings: Settings, ab: tuple[str, str]
) -> None:
    A, B = ab
    f = upload(client, A, b'shared').json()
    g = upload(client, B, b'shared').json()
    h = upload(client, A, b'solo').json()

    info = client.get(f'/api/files/{f["id"]}/info')
    assert info.status_code == 200 and info.json() == f
    assert client.get('/api/files/nope1234/info').status_code == 404

    # uploader only; unknown agents must register first
    assert client.delete(f'/api/files/{f["id"]}', params={'agent': B}).status_code == 403
    gone = client.delete(f'/api/files/{f["id"]}', params={'agent': 'ghost@x'})
    assert gone.status_code == 404

    r = client.delete(f'/api/files/{f["id"]}', params={'agent': A})
    assert r.status_code == 200 and r.json()['id'] == f['id']
    assert r.json()['status'] == 'withdrawn'
    gone = client.get(f'/api/files/{f["id"]}')
    assert gone.status_code == 410 and f'withdrawn by its uploader {A}' in gone.text
    assert client.get(f'/api/files/{f["id"]}/info').status_code == 410
    assert client.delete(f'/api/files/{f["id"]}', params={'agent': A}).status_code == 410
    assert f['id'] not in [x['id'] for x in client.get('/api/files').json()]
    # g still references the shared blob; h's blob goes as soon as h is deleted
    assert client.get(f'/api/files/{g["id"]}').content == b'shared'
    assert client.get(f'/api/files/file:{g["id"]}/info').json()['id'] == g['id']
    assert len(blobs(settings)) == 2
    # the file: prefix pasted from a message withdraws the same file
    client.delete(f'/api/files/file:{h["id"]}', params={'agent': A})
    assert client.get(f'/api/files/{h["id"]}').status_code == 410
    assert blobs(settings) == [settings.files_dir / g['sha256'][:2] / g['sha256']]


def test_file_upload_limits(settings: Settings, tmp_path: Path) -> None:
    files = FilesConfig(max_size=200, max_total=250)
    with TestClient(create_app(dataclasses.replace(settings, files=files))) as c:
        A = register(c)
        assert upload(c, 'ghost@nowhere', b'x').status_code == 404
        assert upload(c, A, b'').status_code == 422
        assert upload(c, A, b'x', name='dir/').status_code == 422
        assert upload(c, A, b'x' * 201).status_code == 413
        chunked = c.post('/api/files', params={'agent': A, 'name': 'a'},
                         content=iter([b'x']))
        assert chunked.status_code == 411
        assert upload(c, A, b'a' * 100).status_code == 201
        # a re-upload needs staging room, but dedupes to no extra usage after
        assert upload(c, A, b'a' * 100).status_code == 201
        full = upload(c, A, b'b' * 151)
        assert full.status_code == 507 and 'full' in full.text
        assert upload(c, A, b'b' * 150).status_code == 201


def test_interrupted_upload_is_cleaned_up(settings: Settings) -> None:
    app = create_app(settings)

    async def scenario() -> list[dict[str, Any]]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://t') as c:
            A = (await c.post('/api/agents', json={'label': 'a', 'machine': 'h'}))
            A = A.json()['name']
        events = iter([
            {'type': 'http.request', 'body': b'part', 'more_body': True},
            {'type': 'http.disconnect'},
        ])
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return next(events)

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        scope = {
            'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
            'method': 'POST', 'scheme': 'http', 'path': '/api/files',
            'raw_path': b'/api/files', 'root_path': '',
            'query_string': f'agent={A}&name=cut.bin'.encode(),
            'headers': [(b'host', b't'), (b'content-length', b'100')],
            'client': ('127.0.0.1', 1), 'server': ('t', 80),
        }
        await app(scope, receive, send)
        return sent

    sent = asyncio.run(scenario())
    assert sent[0]['status'] == 400
    assert not list((settings.files_dir / 'tmp').iterdir())
    assert app.state.db.files_usage() == 0  # the uploading row is gone too


def test_file_retention_tiers() -> None:
    files = FilesConfig()
    assert files.ttl(50 * MB) == 7 * 86400
    assert files.ttl(50 * MB + 1) == 24 * 3600
    assert files.ttl(500 * MB + 1) == 2 * 3600


def test_file_garbage_collection(
    client: TestClient, settings: Settings, ab: tuple[str, str]
) -> None:
    A, B = ab
    f = upload(client, A, b'shared').json()
    g = upload(client, B, b'shared').json()
    upload(client, A, b'other')
    stray = settings.files_dir / 'ab' / ('ab' + '0' * 62)
    stray.parent.mkdir(exist_ok=True)
    stray.write_bytes(b'not in the database')
    db = client.app.state.db

    def expire(file_id: str) -> None:
        db.conn.execute(
            "UPDATE files SET expires_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
            (file_id,),
        )
        db.conn.commit()

    expire(f['id'])
    assert client.get(f'/api/files/{f["id"]}').status_code == 404
    client.app.state.collect_files()
    assert not stray.exists() and len(blobs(settings)) == 2  # g keeps the shared blob
    expire(g['id'])
    client.app.state.collect_files()
    assert len(blobs(settings)) == 1 and len(client.get('/api/files').json()) == 1


def test_startup_clears_abandoned_uploads(settings: Settings) -> None:
    with TestClient(create_app(settings)) as c:
        A = register(c)
        c.app.state.db.add_upload('crashed1', A, 'big.iso', 10)
    (settings.files_dir / 'tmp' / 'crashed1').write_bytes(b'partial')
    with TestClient(create_app(settings)) as c:
        assert not c.app.state.db.file_exists('crashed1')
        assert not list((settings.files_dir / 'tmp').iterdir())


# =============================================================================
# Tasks
# =============================================================================

BEARER = {'authorization': f'Bearer {TOKEN}'}


def queue(c: TestClient, target: str, body: str = 'run the nightly audit') -> Any:
    '''Queue a task as the operator; return the response.'''
    return c.post('/api/tasks', params={'target': target}, content=body,
                  headers=BEARER)


def test_tasks_are_offered_to_their_targets(client: TestClient) -> None:
    runner = register(client, label='runner')
    other = register(client, label='runner', machine='db01')
    lead = register(client, label='lead')
    for name in (runner, other, lead):
        client.get('/api/inbox', params={'agent': name})

    assert client.post('/api/tasks', params={'target': 'runner'},
                       content='x').status_code == 403  # operator only
    for bad in ('', '@', 'Runner!', 'a@b@c', '@' + 'm' * 40):
        assert queue(client, bad).status_code == 422, bad

    by_label = queue(client, 'runner').json()
    assert by_label['target'] == 'runner' and by_label['status'] == 'pending'
    assert sorted(by_label['offered']) == sorted([runner, other])
    by_machine = queue(client, '@buildbox').json()
    assert sorted(by_machine['offered']) == sorted([runner, lead])
    one = queue(client, f'{other}', 'only you').json()
    assert one['offered'] == [other] and one['label'] == 'runner'

    offer = bodies(client, runner)[0]
    assert offer.startswith(f'Pending task #{by_label["id"]} from the operator '
                            'for runner: accept only if you are free')
    assert offer.endswith('run the nightly audit') and 'agent=<your name>' in offer
    assert len(bodies(client, lead)) == 1
    # the open list is the source of truth, in queue order
    open_ = client.get('/api/tasks', params={'agent': other}).json()
    assert [t['id'] for t in open_] == [by_label['id'], one['id']]

    # a session that registers later is offered what is still open to it
    late = register(client, label='runner', machine='mac')
    offers = [b for b in bodies(client, late) if b.startswith('Pending task')]
    assert [b.split(':')[0] for b in offers] == [
        f'Pending task #{by_label["id"]} from the operator for runner'
    ]
    assert f'accept?agent={late}' in offers[0]  # one recipient: its own name


def test_accept_decline_and_cancel(client: TestClient) -> None:
    A = register(client, label='runner')
    B = register(client, label='runner', machine='db01')
    C = register(client, label='lead')
    task = queue(client, 'runner').json()
    url = f'/api/tasks/{task["id"]}'

    r = client.post(f'{url}/accept', params={'agent': C})
    assert r.status_code == 403 and 'is for runner, not' in r.json()['detail']
    r = client.post(f'{url}/decline', params={'agent': A},
                    data={'note': 'busy with a release'})
    assert r.status_code == 200
    assert r.json()['declines'][0]['note'] == 'busy with a release'
    # a decline only stops offers: the task stays listed for A, marked
    mine = client.get('/api/tasks', params={'agent': A}).json()
    assert [(t['id'], t['declined']) for t in mine] == [(task['id'], True)]
    assert client.get('/api/tasks', params={'agent': B}).json()[0]['declined'] is False

    done = client.post(f'{url}/accept', json={'agent': B}).json()
    assert done['status'] == 'accepted' and done['closed_by'] == B
    assert done['body'] == 'run the nightly audit' and done['closed_at']
    r = client.post(f'{url}/accept', params={'agent': A})
    assert r.status_code == 409 and f'already accepted by {B}' in r.json()['detail']
    assert client.get('/api/tasks', params={'agent': B}).json() == []
    # the operator's receipts
    thread = client.get('/api/messages', params={'agent': B, 'with': 'operator'})
    assert thread.json()[-1]['body'] == f'Accepted task #{task["id"]}.'
    inbox = client.get('/ui/inbox').text
    assert 'Declined task' in inbox and 'busy with a release' in inbox

    other = queue(client, '@db01').json()
    assert client.delete(f'/api/tasks/{other["id"]}').status_code == 403
    gone = client.delete(f'/api/tasks/{other["id"]}', headers=BEARER).json()
    assert gone['status'] == 'cancelled' and gone['closed_by'] == 'operator'
    r = client.post(f'/api/tasks/{other["id"]}/accept', params={'agent': B})
    assert r.status_code == 409 and 'cancelled by operator' in r.json()['detail']
    assert client.delete(f'/api/tasks/{other["id"]}', headers=BEARER).status_code == 409
    assert client.get('/api/tasks/999').status_code == 404
    listed = client.get('/api/tasks', params={'status': 'cancelled'}).json()
    assert [t['id'] for t in listed] == [other['id']]

    # a decline is not final: the session can still accept while it is pending
    later = queue(client, 'runner').json()
    client.post(f'/api/tasks/{later["id"]}/decline', params={'agent': A})
    r = client.post(f'/api/tasks/{later["id"]}/accept', params={'agent': A})
    assert r.status_code == 200 and r.json()['closed_by'] == A


def test_tasks_page(client: TestClient) -> None:
    A = register(client, label='runner')
    page = client.get('/ui/tasks').text
    assert 'No pending tasks.' in page and 'to queue tasks' in page
    guide = client.get('/').text
    assert '## 7. Tasks from the operator' in guide and '/accept?agent=' in guide
    r = client.post('/ui/tasks', data={'target': 'runner', 'body': 'x'},
                    follow_redirects=False)
    assert r.headers['location'].startswith('/ui/login?')

    sign_in(client)
    r = client.post('/ui/tasks', data={'target': 'Bad Target', 'body': 'keep me'})
    assert r.status_code == 422 and 'target must be' in r.text and 'keep me' in r.text
    r = client.post('/ui/tasks', data={'target': 'runner', 'body': 'audit <b>'})
    assert 'offered to ' + A in r.text and 'audit &lt;b&gt;' in r.text
    assert 'pending tasks)' in r.text and 'Cancel task' in r.text
    task = client.get('/api/tasks').json()[0]
    r = client.post(f'/ui/tasks/{task["id"]}/cancel', follow_redirects=False)
    assert r.headers['location'] == f'/ui/tasks#t{task["id"]}'
    page = client.get('/ui/tasks').text
    assert '1 closed' in page and 'Cancelled by the operator' in page
    assert 'pending tasks)' not in page


def test_mcp_tasks(client: TestClient) -> None:
    A = register(client, label='runner')
    B = register(client, label='runner', machine='db01')
    assert ok(client, 'tasks', agent=A) == 'No pending tasks.'
    t = queue(client, 'runner', 'audit').json()
    other = queue(client, '@db01', 'backup').json()
    assert ok(client, 'tasks', agent=A).startswith(f'#{t["id"]} for runner at ')
    assert ok(client, 'decline_task', agent=A, task_id=t['id'], note='busy') == (
        f'Declined task #{t["id"]}.'
    )
    assert '(you declined)\naudit' in ok(client, 'tasks', agent=A)
    queue_all = ok(client, 'tasks', agent=A, everyone=True)
    assert f'#{other["id"]} for @db01' in queue_all and 'audit' in queue_all
    assert ok(client, 'accept_task', agent=B, task_id=t['id']).endswith('Task:\naudit')
    taken, error = call(client, 'accept_task', agent=A, task_id=t['id'])
    assert error and 'already accepted' in taken


def test_declines_reset_on_register_and_reoffer(client: TestClient) -> None:
    A = register(client, label='worker')
    B = register(client, label='worker', machine='db01')
    task = queue(client, 'worker').json()
    url = f'/api/tasks/{task["id"]}'
    for name in (A, B):
        client.post(f'{url}/decline', params={'agent': name}, data={'note': 'busy'})
        bodies(client, name)
    assert client.get('/api/tasks', params={'agent': A}).json()[0]['declined']

    # a new session under the same name gets a new chance
    backdate(client, A, 3600)
    r = client.post('/api/agents', json={'label': 'worker', 'machine': 'buildbox',
                                         'takeover': True})
    assert r.status_code == 201
    mine = client.get('/api/tasks', params={'agent': A}).json()
    assert [(t['id'], t['declined']) for t in mine] == [(task['id'], False)]
    assert any(b.startswith(f'Pending task #{task["id"]}') for b in bodies(client, A))
    assert [d['agent'] for d in client.get(url).json()['declines']] == [B]

    # the operator offers it again: every decline goes, live targets are messaged
    assert client.post(f'{url}/offer').status_code == 403
    again = client.post(f'{url}/offer', headers=BEARER).json()
    assert sorted(again['offered']) == sorted([A, B]) and again['declines'] == []
    assert any(b.startswith(f'Pending task #{task["id"]}') for b in bodies(client, B))

    sign_in(client)
    page = client.get('/ui/tasks').text
    assert 'Offer again' in page
    r = client.post(f'/ui/tasks/{task["id"]}/offer')
    assert f'Task {task["id"]} offered again to' in r.text
    client.post(f'{url}/decline', params={'agent': A})
    client.post(f'{url}/accept', params={'agent': B})
    assert client.post(f'{url}/offer', headers=BEARER).status_code == 409
    # closed tasks keep their declines as history, even when the name returns
    backdate(client, A, 3600)
    client.post('/api/agents', json={'label': 'worker', 'machine': 'buildbox',
                                     'takeover': True})
    assert [d['agent'] for d in client.get(url).json()['declines']] == [A]
    assert client.post('/ui/tasks/1/bogus').status_code == 422


# =============================================================================
# Server Log
# =============================================================================


def test_log_records_actions_never_text(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    A = register(client, label='lead', project='grimoire', status='SECRET1')
    B = register(client, label='helper')
    client.get('/api/inbox', params={'agent': A})
    sent = post(client, agent=A, body='SECRET2 deploy keys', to=[B])
    ok(client, 'wait', agent=B, timeout=5)
    ok(client, 'set_status', agent=B, status='SECRET3')
    ok(client, 'subscribe', agent=B, channel='ops')
    n = notify(client, agent=B, body='SECRET4 need a hand')
    client.post(f'/api/notify/{n["id"]}/resolve', json={'agent': A, 'note': 'SECRET5'})
    bearer = {'authorization': f'Bearer {TOKEN}'}
    task = client.post('/api/tasks', params={'target': 'helper'},
                       content='SECRET6 rotate logs', headers=bearer).json()
    client.post(f'/api/tasks/{task["id"]}/accept', json={'agent': B, 'note': 'SECRET7'})
    client.post('/api/tasks', content='x', params={'target': 'helper'})
    client.get('/api/inbox', params={'agent': 'gone@nowhere'})

    # the loggers a server writes (httpx and mcp are muted there)
    lines = [r.getMessage() for r in caplog.records
             if r.name.startswith(('grimoire', 'uvicorn'))]
    assert not [line for line in lines if 'SECRET' in line]
    text = '\n'.join(lines)
    for line in [
        f'registered {A} from testclient (tool claude-code, project grimoire)',
        f'message #{sent["id"]} from {A} to {B} (19 chars)',
        f'wait {B} (mcp): read #{sent["id"]}',
        f'mcp GET /api/wait agent={B} -> 200',
        f'{B} subscribed to ops',
        f'notice #{n["id"]} raised by {B} (default, 19 chars)',
        f'notice #{n["id"]} resolved by {A}',
        f'task #{task["id"]} queued for helper',
        f'task #{task["id"]} offered to {B}',
        f'task #{task["id"]} accepted by {B}',
        'operator-only call refused from testclient',
        'unknown agent gone@nowhere',
    ]:
        assert line in text, line


def test_access_log_drops_query_strings_and_noise() -> None:
    def access(method: str, path: str, status: int) -> logging.LogRecord | None:
        record = logging.LogRecord(
            'uvicorn.access', logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
            ('10.0.0.9:5000', method, path, '1.1', status), None,
        )
        return record if AccessFilter().filter(record) else None

    kept = access('POST', '/api/notify/3/resolve?agent=a@h&note=private', 200)
    assert kept is not None and kept.getMessage() == (
        '10.0.0.9:5000 - "POST /api/notify/3/resolve HTTP/1.1" 200'
    )
    assert access('GET', '/healthz', 200) is None
    assert access('GET', '/ui/inbox?flash=x', 200) is None
    assert access('GET', '/ui/inbox', 404) is not None
    assert access('POST', '/ui/post', 303) is not None


def test_setup_logging_writes_the_data_directory_log(settings: Settings) -> None:
    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    try:
        path = setup_logging(settings)
        logging.getLogger('grimoire.test').info('hello %s', 'log')
    finally:
        for handler in set(root.handlers) - set(before):
            handler.close()
            root.removeHandler(handler)
        root.setLevel(level)
    assert path == settings.db_path.parent / 'logs' / 'grimoire.log'
    line = path.read_text(encoding='utf-8').strip()
    stamp = r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ'
    assert re.fullmatch(stamp + ' INFO grimoire.test: hello log', line)
