'''SQLite persistence for board messages, operator notices, presence, inbox
cursors, operator tasks and file records (file contents live in
``files.FileStore``).

All access happens on the asyncio event loop thread (endpoints are async and
queries are sub-millisecond at LAN scale), so a single connection is sufficient.
'''

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import LOBBY

log = logging.getLogger(__name__)

# Unread for :me (alias m = messages): direct messages past its cursor and posts
# past each subscription's read position, never its own
_UNREAD = '''m.agent != :me AND (
    (m.channel IS NULL
      AND m.id > COALESCE((SELECT last_id FROM cursors WHERE agent = :me), 0)
      AND EXISTS (SELECT 1 FROM json_each(m.recipients) WHERE value = :me))
    OR EXISTS (SELECT 1 FROM subscriptions s
               WHERE s.agent = :me AND s.channel = m.channel
                 AND m.id > s.last_id))'''

# =============================================================================
# Schema
# =============================================================================

# Version 0 baseline: never edit it; change the schema with a new MIGRATIONS entry.
# It runs on every start (IF NOT EXISTS), so a migration may rebuild these tables
# but never drop one for good.
SCHEMA = '''
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL,
    agent       TEXT NOT NULL,
    channel     TEXT NOT NULL,
    recipients  TEXT NOT NULL DEFAULT '[]',
    body        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_channel ON messages(channel, id);

CREATE TABLE IF NOT EXISTS notices (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL,
    agent       TEXT NOT NULL,
    priority    TEXT NOT NULL DEFAULT 'default',
    body        TEXT NOT NULL,
    resolved_at TEXT,
    resolved_by TEXT,
    note        TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS agents (
    name        TEXT PRIMARY KEY,
    project     TEXT NOT NULL,
    host        TEXT NOT NULL,
    tool        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT '',
    meta        TEXT NOT NULL DEFAULT '{}',
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    offline_at  TEXT
);

CREATE TABLE IF NOT EXISTS cursors (
    agent       TEXT PRIMARY KEY,
    last_id     INTEGER NOT NULL DEFAULT 0
);

-- one row per upload; rows with the same sha256 share one blob on disk
CREATE TABLE IF NOT EXISTS files (
    id          TEXT PRIMARY KEY,
    agent       TEXT NOT NULL,
    name        TEXT NOT NULL,
    size        INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'uploading',
    sha256      TEXT,
    created_at  TEXT NOT NULL,
    expires_at  TEXT
);
'''

# Migration N (1-based) takes the database from user_version N-1 to N; each runs
# in one transaction with the version bump.
MIGRATIONS: tuple[str, ...] = (
    # 1: session names become <label>@<machine> (host -> machine, project
    # optional); sessions are short-lived, so old ones and their cursors go
    '''
    DROP TABLE agents;
    CREATE TABLE agents (
        name        TEXT PRIMARY KEY,
        machine     TEXT NOT NULL,
        project     TEXT NOT NULL DEFAULT '',
        tool        TEXT NOT NULL DEFAULT '',
        status      TEXT NOT NULL DEFAULT '',
        meta        TEXT NOT NULL DEFAULT '{}',
        first_seen  TEXT NOT NULL,
        last_seen   TEXT NOT NULL,
        offline_at  TEXT
    );
    DELETE FROM cursors;
    ''',
    # 2: direct messages have no channel; channels become mailing lists with
    # per-subscription read positions (cursors now track direct messages only);
    # every session is in the reserved lobby channel
    f'''
    CREATE TABLE messages_v2 (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at  TEXT NOT NULL,
        agent       TEXT NOT NULL,
        channel     TEXT,
        recipients  TEXT NOT NULL DEFAULT '[]',
        body        TEXT NOT NULL
    );
    INSERT INTO messages_v2 SELECT * FROM messages;
    DROP TABLE messages;
    ALTER TABLE messages_v2 RENAME TO messages;
    CREATE INDEX idx_messages_channel ON messages(channel, id);
    UPDATE messages SET channel = '{LOBBY}-old' WHERE channel = '{LOBBY}';
    CREATE TABLE subscriptions (
        agent       TEXT NOT NULL,
        channel     TEXT NOT NULL,
        last_id     INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (agent, channel)
    );
    INSERT INTO subscriptions (agent, channel, last_id)
        SELECT name, '{LOBBY}', (SELECT COALESCE(MAX(id), 0) FROM messages)
        FROM agents;
    ''',
    # 3: operator tasks offered to sessions matching a label and/or machine;
    # closed once by an accept (closed_by = the worker) or a cancel (operator)
    '''
    CREATE TABLE tasks (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at  TEXT NOT NULL,
        label       TEXT,
        machine     TEXT,
        body        TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'pending',
        closed_at   TEXT,
        closed_by   TEXT
    );
    CREATE TABLE task_declines (
        task_id     INTEGER NOT NULL,
        agent       TEXT NOT NULL,
        declined_at TEXT NOT NULL,
        note        TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (task_id, agent)
    );
    ''',
)


def _now(offset: float = 0) -> str:
    '''UTC time ``offset`` seconds from now as an ISO-8601 string (seconds).'''
    when = datetime.now(UTC) + timedelta(seconds=offset)
    return when.isoformat(timespec='seconds')


def _row_to_agent(row: sqlite3.Row) -> dict[str, Any]:
    '''Convert an agents row into an API-friendly dict.'''
    agent = dict(row)
    agent['meta'] = json.loads(agent['meta'])
    return agent


def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
    '''Convert a messages row into an API-friendly dict.'''
    msg = dict(row)
    msg['recipients'] = json.loads(msg['recipients'])
    return msg


# =============================================================================
# Database
# =============================================================================


class GrimoireDB:
    '''Thin data-access layer over a single SQLite connection.'''

    def __init__(self, path: Path | str) -> None:
        if str(path) != ':memory:':
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('PRAGMA journal_mode=WAL')
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        '''Apply pending migrations, refusing a database newer than this code.'''
        version = self.conn.execute('PRAGMA user_version').fetchone()[0]
        if version > len(MIGRATIONS):
            raise RuntimeError(
                f'database schema v{version} is newer than this Grimoire '
                f'(v{len(MIGRATIONS)}); upgrade Grimoire'
            )
        for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
            try:
                self.conn.executescript(
                    f'BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;'
                )
            except sqlite3.Error:
                if self.conn.in_transaction:
                    self.conn.rollback()
                raise
            log.info('database migrated to schema v%d', number)

    def close(self) -> None:
        '''Close the underlying connection.'''
        self.conn.close()

    # -------------------------------------------------------------------------
    # Agents
    # -------------------------------------------------------------------------

    def get_agent(self, name: str) -> dict[str, Any] | None:
        '''Fetch a registered agent session by name.'''
        row = self.conn.execute(
            'SELECT * FROM agents WHERE name = ?', (name,)
        ).fetchone()
        return _row_to_agent(row) if row else None

    def register_agent(
        self,
        name: str,
        machine: str,
        project: str,
        tool: str,
        status: str,
        meta: dict[str, Any],
        takeover: bool = False,
    ) -> dict[str, Any]:
        '''Create an agent session, or with ``takeover`` reassign an existing one.

        A new session's inbox cursor starts at the newest message, so it never
        receives mail sent before it existed (even under a pruned session's name).
        A takeover keeps the cursor: the new session inherits the unread messages.
        '''
        now = _now()
        fields = (machine, project, tool, status, json.dumps(meta), now, now)
        if takeover:
            self.conn.execute(
                '''UPDATE agents SET machine = ?, project = ?, tool = ?, status = ?,
                     meta = ?, first_seen = ?, last_seen = ?, offline_at = NULL
                   WHERE name = ?''',
                (*fields, name),
            )
        else:
            self.conn.execute(
                '''INSERT INTO agents (machine, project, tool, status, meta,
                     first_seen, last_seen, name)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                (*fields, name),
            )
            self.conn.execute(
                '''INSERT OR REPLACE INTO cursors (agent, last_id)
                   VALUES (?, (SELECT COALESCE(MAX(id), 0) FROM messages))''',
                (name,),
            )
        self.conn.commit()
        agent = self.get_agent(name)
        assert agent is not None
        return agent

    def update_agent(
        self,
        name: str,
        status: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        '''Update the given fields of an agent session (``None`` = unchanged).'''
        self.conn.execute(
            '''UPDATE agents SET status = COALESCE(?, status),
                 meta = COALESCE(?, meta)
               WHERE name = ?''',
            (status, None if meta is None else json.dumps(meta), name),
        )
        self.conn.commit()
        agent = self.get_agent(name)
        assert agent is not None
        return agent

    def touch_agent(self, name: str, revive: bool = True) -> None:
        '''Record that an agent was seen; ``revive`` also clears a check-out.'''
        clear = ', offline_at = NULL' if revive else ''
        self.conn.execute(
            f'UPDATE agents SET last_seen = ?{clear} WHERE name = ?', (_now(), name)
        )
        self.conn.commit()

    def checkout_agent(self, name: str) -> dict[str, Any]:
        '''Mark an agent session offline; the row is kept until pruned.'''
        now = _now()
        self.conn.execute(
            'UPDATE agents SET last_seen = ?, offline_at = ? WHERE name = ?',
            (now, now, name),
        )
        self.conn.commit()
        agent = self.get_agent(name)
        assert agent is not None
        return agent

    def list_agents(self) -> list[dict[str, Any]]:
        '''All agent sessions, most recently seen first.'''
        rows = self.conn.execute('SELECT * FROM agents ORDER BY last_seen DESC')
        return [_row_to_agent(r) for r in rows]

    def prune_agents(self, before: str) -> list[str]:
        '''Delete sessions (and their inbox cursors) last seen before ``before``;
        return their names.'''
        names = [r[0] for r in self.conn.execute(
            'SELECT name FROM agents WHERE last_seen < ?', (before,)
        )]
        if not names:
            return names
        for table in ('cursors', 'subscriptions'):
            self.conn.execute(
                f'''DELETE FROM {table} WHERE agent IN
                     (SELECT name FROM agents WHERE last_seen < ?)''',
                (before,),
            )
        self.conn.execute('DELETE FROM agents WHERE last_seen < ?', (before,))
        self.conn.commit()
        return names

    # -------------------------------------------------------------------------
    # Messages
    # -------------------------------------------------------------------------

    def get_message(self, message_id: int) -> dict[str, Any] | None:
        '''Fetch a single message by id.'''
        row = self.conn.execute(
            'SELECT * FROM messages WHERE id = ?', (message_id,)
        ).fetchone()
        return _row_to_message(row) if row else None

    def add_message(
        self,
        agent: str,
        body: str,
        channel: str | None = None,
        recipients: list[str] | None = None,
    ) -> dict[str, Any]:
        '''Insert a message: a channel post, or a direct one to ``recipients``.'''
        cur = self.conn.execute(
            '''INSERT INTO messages (created_at, agent, channel, recipients, body)
               VALUES (?, ?, ?, ?, ?)''',
            (_now(), agent, channel, json.dumps(list(dict.fromkeys(recipients or []))),
             body),
        )
        self.conn.commit()
        msg = self.get_message(cur.lastrowid)
        assert msg is not None
        return msg

    def list_messages(
        self,
        channel: str | None = None,
        since: int | None = None,
        limit: int = 50,
        between: tuple[str, str] | None = None,
        party: str | None = None,
    ) -> list[dict[str, Any]]:
        '''List messages in ascending id order.

        With ``since``: the first ``limit`` messages after that id.
        Without: the most recent ``limit`` messages.
        ``between``: only direct messages between those two sessions.
        ``party``: only direct messages sent by or to that name.
        '''
        where: list[str] = []
        args: list[Any] = []
        if channel is not None:
            where.append('channel = ?')
            args.append(channel)
        if between is not None:
            where.append(
                '''channel IS NULL AND (
                     (agent = ? AND EXISTS
                       (SELECT 1 FROM json_each(recipients) WHERE value = ?))
                  OR (agent = ? AND EXISTS
                       (SELECT 1 FROM json_each(recipients) WHERE value = ?)))'''
            )
            a, b = between
            args += [a, b, b, a]
        if party is not None:
            where.append(
                '''channel IS NULL AND (agent = ? OR EXISTS
                     (SELECT 1 FROM json_each(recipients) WHERE value = ?))'''
            )
            args += [party, party]
        if since is not None:
            where.append('id > ?')
            args.append(since)
        clause = f'WHERE {" AND ".join(where)}' if where else ''
        order = 'ASC' if since is not None else 'DESC'
        rows = self.conn.execute(
            f'SELECT * FROM messages {clause} ORDER BY id {order} LIMIT ?',
            (*args, limit),
        ).fetchall()
        msgs = [_row_to_message(r) for r in rows]
        return msgs if since is not None else msgs[::-1]

    def list_channels(self) -> list[dict[str, Any]]:
        '''Channels that contain messages, with counts and last activity.

        ``agents`` counts the distinct sessions that posted in the channel,
        ``subscribers`` the sessions on its list.
        '''
        rows = self.conn.execute(
            '''SELECT channel AS name, COUNT(*) AS messages,
                      COUNT(DISTINCT agent) AS agents,
                      (SELECT COUNT(*) FROM subscriptions s
                         WHERE s.channel = m.channel) AS subscribers,
                      MAX(id) AS last_id, MAX(created_at) AS last_at
               FROM messages m WHERE channel IS NOT NULL
               GROUP BY channel ORDER BY last_id DESC'''
        )
        return [dict(r) for r in rows]

    def channel_previews(self, per: int = 2) -> dict[str, list[dict[str, Any]]]:
        '''The ``per`` newest messages of every channel, newest first.'''
        rows = self.conn.execute(
            '''SELECT * FROM (SELECT *, ROW_NUMBER() OVER
                 (PARTITION BY channel ORDER BY id DESC) AS rank FROM messages
                 WHERE channel IS NOT NULL)
               WHERE rank <= ? ORDER BY id DESC''',
            (per,),
        )
        previews: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            msg = _row_to_message(r)
            del msg['rank']
            previews.setdefault(msg['channel'], []).append(msg)
        return previews

    def agent_activity(self) -> dict[str, dict[str, Any]]:
        '''Per posting session: message count and channels, most recent first.

        The lobby is left out of the channels: every session is in it.
        '''
        rows = self.conn.execute(
            '''SELECT agent, channel, COUNT(*) AS messages FROM messages
               GROUP BY agent, channel ORDER BY MAX(id) DESC'''
        )
        activity: dict[str, dict[str, Any]] = {}
        for r in rows:
            entry = activity.setdefault(r['agent'], {'messages': 0, 'channels': []})
            entry['messages'] += r['messages']
            if r['channel'] not in (None, LOBBY):
                entry['channels'].append(r['channel'])
        return activity

    # -------------------------------------------------------------------------
    # Inbox
    # -------------------------------------------------------------------------

    def inbox(
        self, agent: str, peek: bool = False, limit: int = 100
    ) -> list[dict[str, Any]]:
        '''Unread direct messages to ``agent`` and posts in its channels.

        Marks them read unless ``peek``. Each stream (direct messages, every
        subscription) has its own read position; the oldest ``limit`` unread
        messages across all of them come back, so each stream advances to the
        newest message it returned.
        '''
        rows = self.conn.execute(
            f'SELECT m.* FROM messages m WHERE {_UNREAD} '
            'ORDER BY m.id ASC LIMIT :limit',
            {'me': agent, 'limit': limit},
        ).fetchall()
        msgs = [_row_to_message(r) for r in rows]
        if msgs and not peek:
            newest: dict[str | None, int] = {}
            for m in msgs:
                newest[m['channel']] = m['id']
            for channel, last_id in newest.items():
                if channel is None:
                    self.conn.execute(
                        '''INSERT INTO cursors (agent, last_id) VALUES (?, ?)
                           ON CONFLICT(agent) DO UPDATE
                           SET last_id = excluded.last_id''',
                        (agent, last_id),
                    )
                else:
                    self.mark_read(agent, channel, last_id)
            self.conn.commit()
        return msgs

    def has_unread(self, agent: str, lobby: bool = True) -> bool:
        '''True if ``agent`` has unread messages (lobby posts only if ``lobby``).'''
        skip = '' if lobby else 'AND m.channel IS NOT :lobby'
        row = self.conn.execute(
            f'SELECT 1 FROM messages m WHERE {_UNREAD} {skip} LIMIT 1',
            {'me': agent, 'lobby': LOBBY},
        ).fetchone()
        return row is not None

    # -------------------------------------------------------------------------
    # Subscriptions
    # -------------------------------------------------------------------------

    def subscribe(self, agent: str, channel: str, mark_read: bool) -> bool:
        '''Put ``agent`` on ``channel``'s list; False if it already was.

        A new subscription starts with every earlier post unread, or with all of
        them read when ``mark_read``; an existing one is left as it is.
        '''
        start = self.last_id() if mark_read else 0
        cur = self.conn.execute(
            '''INSERT OR IGNORE INTO subscriptions (agent, channel, last_id)
               VALUES (?, ?, ?)''',
            (agent, channel, start),
        )
        self.conn.commit()
        return bool(cur.rowcount)

    def unsubscribe(self, agent: str, channel: str) -> bool:
        '''Take ``agent`` off ``channel``'s list; False if it was not on it.'''
        cur = self.conn.execute(
            'DELETE FROM subscriptions WHERE agent = ? AND channel = ?',
            (agent, channel),
        )
        self.conn.commit()
        return bool(cur.rowcount)

    def mark_read(self, agent: str, channel: str, last_id: int) -> None:
        '''Move a subscription's read position forward to ``last_id``.'''
        self.conn.execute(
            '''UPDATE subscriptions SET last_id = MAX(last_id, ?)
               WHERE agent = ? AND channel = ?''',
            (last_id, agent, channel),
        )
        self.conn.commit()

    def unread(self, agent: str, channel: str) -> list[int]:
        '''Ids of the unread posts in one of ``agent``'s channels.'''
        rows = self.conn.execute(
            '''SELECT m.id FROM messages m JOIN subscriptions s
                 ON s.channel = m.channel AND s.agent = ?
               WHERE m.channel = ? AND m.id > s.last_id AND m.agent != ?
               ORDER BY m.id''',
            (agent, channel, agent),
        )
        return [r[0] for r in rows]

    def subscriptions(self, agent: str) -> list[str]:
        '''Channels ``agent`` is subscribed to, by name.'''
        rows = self.conn.execute(
            'SELECT channel FROM subscriptions WHERE agent = ? ORDER BY channel',
            (agent,),
        )
        return [r[0] for r in rows]

    def subscribers(self, channel: str) -> list[str]:
        '''Sessions on ``channel``'s list, by name.'''
        rows = self.conn.execute(
            'SELECT agent FROM subscriptions WHERE channel = ? ORDER BY agent',
            (channel,),
        )
        return [r[0] for r in rows]

    def last_id(self) -> int:
        '''Id of the newest message (0 when there are none).'''
        row = self.conn.execute('SELECT COALESCE(MAX(id), 0) FROM messages')
        return int(row.fetchone()[0])

    # -------------------------------------------------------------------------
    # Notices
    # -------------------------------------------------------------------------

    def get_notice(self, notice_id: int) -> dict[str, Any] | None:
        '''Fetch a single operator notice by id.'''
        row = self.conn.execute(
            'SELECT * FROM notices WHERE id = ?', (notice_id,)
        ).fetchone()
        return dict(row) if row else None

    def add_notice(self, agent: str, body: str, priority: str) -> dict[str, Any]:
        '''Insert an operator notice and return it.'''
        cur = self.conn.execute(
            '''INSERT INTO notices (created_at, agent, priority, body)
               VALUES (?, ?, ?, ?)''',
            (_now(), agent, priority, body),
        )
        self.conn.commit()
        notice = self.get_notice(cur.lastrowid)
        assert notice is not None
        return notice

    def list_notices(
        self, open_only: bool = False, limit: int = 50
    ) -> list[dict[str, Any]]:
        '''Notices with open ones first (oldest first), then resolved (newest first).'''
        clause = 'WHERE resolved_at IS NULL' if open_only else ''
        rows = self.conn.execute(
            f'''SELECT * FROM notices {clause}
                ORDER BY resolved_at IS NOT NULL,
                         CASE WHEN resolved_at IS NULL THEN id ELSE -id END
                LIMIT ?''',
            (limit,),
        )
        return [dict(r) for r in rows]

    def resolve_notice(self, notice_id: int, agent: str, note: str) -> dict[str, Any]:
        '''Mark a notice resolved (idempotent: keeps the first resolution).

        Raises:
            LookupError: the notice does not exist.
        '''
        self.conn.execute(
            '''UPDATE notices SET resolved_at = ?, resolved_by = ?, note = ?
               WHERE id = ? AND resolved_at IS NULL''',
            (_now(), agent, note, notice_id),
        )
        self.conn.commit()
        notice = self.get_notice(notice_id)
        if notice is None:
            raise LookupError(f'notice {notice_id} not found')
        return notice

    # -------------------------------------------------------------------------
    # Tasks
    # -------------------------------------------------------------------------

    def _with_declines(self, row: sqlite3.Row) -> dict[str, Any]:
        '''A tasks row with its ``target`` as written (``label``, ``@machine`` or
        ``label@machine``) and its declines, oldest first.'''
        task = dict(row)
        machine = f'@{task["machine"]}' if task['machine'] else ''
        task['target'] = f'{task["label"] or ""}{machine}'
        task['declines'] = [dict(d) for d in self.conn.execute(
            '''SELECT agent, declined_at, note FROM task_declines
               WHERE task_id = ? ORDER BY declined_at, rowid''',
            (task['id'],),
        )]
        return task

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        '''Fetch one task with its declines.'''
        row = self.conn.execute(
            'SELECT * FROM tasks WHERE id = ?', (task_id,)
        ).fetchone()
        return self._with_declines(row) if row else None

    def add_task(
        self, body: str, label: str | None, machine: str | None
    ) -> dict[str, Any]:
        '''Queue a pending task for sessions matching ``label`` and/or ``machine``.'''
        cur = self.conn.execute(
            '''INSERT INTO tasks (created_at, label, machine, body)
               VALUES (?, ?, ?, ?)''',
            (_now(), label, machine, body),
        )
        self.conn.commit()
        task = self.get_task(cur.lastrowid)
        assert task is not None
        return task

    def list_tasks(
        self, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        '''Tasks (optionally of one ``status``): pending first, then newest first.'''
        clause = 'WHERE status = ?' if status else ''
        rows = self.conn.execute(
            f'''SELECT * FROM tasks {clause}
                ORDER BY status != 'pending', id DESC LIMIT ?''',
            (*([status] if status else []), limit),
        )
        return [self._with_declines(r) for r in rows.fetchall()]

    def open_tasks(self, agent: str) -> list[dict[str, Any]]:
        '''Pending tasks whose target matches ``agent``, oldest first; ``declined``
        says whether it turned one down (a decline only stops offers to it).'''
        label, _, machine = agent.partition('@')
        rows = self.conn.execute(
            '''SELECT * FROM tasks WHERE status = 'pending'
                 AND (label IS NULL OR label = ?)
                 AND (machine IS NULL OR machine = ?)
               ORDER BY id''',
            (label, machine),
        )
        tasks = [self._with_declines(r) for r in rows.fetchall()]
        for t in tasks:
            t['declined'] = any(d['agent'] == agent for d in t['declines'])
        return tasks

    def close_task(self, task_id: int, status: str, by: str) -> bool:
        '''Close a pending task as ``status`` by ``by``; False if it was not pending.

        One conditional update, so of two racing accepts exactly one wins.
        '''
        cur = self.conn.execute(
            '''UPDATE tasks SET status = ?, closed_at = ?, closed_by = ?
               WHERE id = ? AND status = 'pending' ''',
            (status, _now(), by, task_id),
        )
        self.conn.commit()
        return bool(cur.rowcount)

    def decline_task(self, task_id: int, agent: str, note: str) -> None:
        '''Record that ``agent`` declined a task (a repeat updates the note).'''
        self.conn.execute(
            '''INSERT INTO task_declines (task_id, agent, declined_at, note)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(task_id, agent) DO UPDATE
               SET declined_at = excluded.declined_at, note = excluded.note''',
            (task_id, agent, _now(), note),
        )
        self.conn.commit()

    def clear_declines(
        self, agent: str | None = None, task_id: int | None = None
    ) -> None:
        '''Forget declines of pending tasks, by ``agent`` and/or of ``task_id``,
        so they are offered again; closed tasks keep theirs as history.'''
        self.conn.execute(
            '''DELETE FROM task_declines
               WHERE (:agent IS NULL OR agent = :agent)
                 AND (:task IS NULL OR task_id = :task)
                 AND task_id IN (SELECT id FROM tasks WHERE status = 'pending')''',
            {'agent': agent, 'task': task_id},
        )
        self.conn.commit()

    # -------------------------------------------------------------------------
    # Files
    # -------------------------------------------------------------------------

    def add_upload(self, file_id: str, agent: str, name: str, size: int) -> None:
        '''Record an upload in progress (``size`` is the declared size).'''
        self.conn.execute(
            '''INSERT INTO files (id, agent, name, size, created_at)
               VALUES (?, ?, ?, ?, ?)''',
            (file_id, agent, name, size, _now()),
        )
        self.conn.commit()

    def store_file(
        self, file_id: str, sha256: str, size: int, ttl: float
    ) -> dict[str, Any]:
        '''Mark an upload stored with its hash, actual size and expiry.'''
        self.conn.execute(
            '''UPDATE files SET status = 'stored', sha256 = ?, size = ?,
                 expires_at = ? WHERE id = ?''',
            (sha256, size, _now(ttl), file_id),
        )
        self.conn.commit()
        record = self.get_file(file_id)
        assert record is not None
        return record

    def drop_file(self, file_id: str) -> None:
        '''Delete a file record (used for failed uploads).'''
        self.conn.execute('DELETE FROM files WHERE id = ?', (file_id,))
        self.conn.commit()

    def withdraw_file(self, file_id: str) -> None:
        '''Mark a stored file withdrawn: kept as a tombstone until it expires.'''
        self.conn.execute(
            "UPDATE files SET status = 'withdrawn' WHERE id = ?", (file_id,)
        )
        self.conn.commit()

    def get_withdrawn(self, file_id: str) -> dict[str, Any] | None:
        '''Fetch the tombstone of a withdrawn, unexpired file.'''
        row = self.conn.execute(
            '''SELECT * FROM files
               WHERE id = ? AND status = 'withdrawn' AND expires_at > ?''',
            (file_id, _now()),
        ).fetchone()
        return dict(row) if row else None

    def file_exists(self, file_id: str) -> bool:
        '''True if any record (uploading, stored or expired) uses ``file_id``.'''
        row = self.conn.execute('SELECT 1 FROM files WHERE id = ?', (file_id,))
        return row.fetchone() is not None

    def get_file(self, file_id: str) -> dict[str, Any] | None:
        '''Fetch a stored, unexpired file record.'''
        row = self.conn.execute(
            '''SELECT * FROM files
               WHERE id = ? AND status = 'stored' AND expires_at > ?''',
            (file_id, _now()),
        ).fetchone()
        return dict(row) if row else None

    def list_files(self, limit: int = 50) -> list[dict[str, Any]]:
        '''Stored, unexpired file records, newest first.'''
        rows = self.conn.execute(
            '''SELECT * FROM files WHERE status = 'stored' AND expires_at > ?
               ORDER BY created_at DESC, rowid DESC LIMIT ?''',
            (_now(), limit),
        )
        return [dict(r) for r in rows]

    def files_usage(self) -> int:
        '''Bytes on disk (each blob once) plus declared sizes of open uploads.'''
        row = self.conn.execute(
            '''SELECT
                 (SELECT COALESCE(SUM(size), 0) FROM (SELECT MAX(size) AS size
                    FROM files WHERE status = 'stored' GROUP BY sha256))
               + (SELECT COALESCE(SUM(size), 0) FROM files
                    WHERE status = 'uploading')'''
        ).fetchone()
        return int(row[0])

    def stored_hashes(self) -> set[str]:
        '''Hashes still referenced by a stored record (expired ones included).'''
        rows = self.conn.execute(
            "SELECT DISTINCT sha256 FROM files WHERE status = 'stored'"
        )
        return {r[0] for r in rows}

    def expire_files(self) -> int:
        '''Delete stored records and tombstones past their expiry; return how many.'''
        cur = self.conn.execute(
            '''DELETE FROM files
               WHERE status IN ('stored', 'withdrawn') AND expires_at <= ?''',
            (_now(),),
        )
        self.conn.commit()
        return cur.rowcount

    def clear_uploads(self) -> None:
        '''Delete records of uploads in progress (only safe at startup).'''
        self.conn.execute("DELETE FROM files WHERE status = 'uploading'")
        self.conn.commit()
