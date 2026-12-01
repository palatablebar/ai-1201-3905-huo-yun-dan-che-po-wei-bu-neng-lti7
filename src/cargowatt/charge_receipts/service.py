from collections import Counter
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3

from ..model import Conflict, ContractError, Missing, encoded
from .contracts import Exposure


DDL = '''
CREATE TABLE IF NOT EXISTS trace (
    kind TEXT NOT NULL CHECK (kind IN ('decision','outcome')),
    name TEXT NOT NULL, epoch INTEGER NOT NULL, token TEXT NOT NULL,
    occurred INTEGER NOT NULL, lane TEXT NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY (kind, epoch, name)
);
CREATE UNIQUE INDEX IF NOT EXISTS unique_feedback ON trace(token) WHERE kind='outcome';
CREATE INDEX IF NOT EXISTS trace_window ON trace(kind,epoch,occurred);
'''


class Trace:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.open() as store:
            store.execute('PRAGMA journal_mode=WAL')
            store.executescript(DDL)

    @contextmanager
    def open(self, lock=False):
        with closing(sqlite3.connect(self.path,timeout=8,isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            with conn:
                if lock:
                    conn.execute('BEGIN IMMEDIATE')
                yield conn


def locate(conn, epoch, name):
    command = "SELECT * FROM trace WHERE kind='decision' AND epoch=? AND name=?"
    return conn.execute(command, (epoch,name)).fetchone()


def unpack(known, key):
    if known is None:
        return None
    if known['token'] != key.request_hash:
        raise Conflict('REUSED_REQUEST_ID')
    return json.loads(known['body'])


class Receipts:
    def __init__(self, file):
        self.store = Trace(file)

    def replay(self, key):
        with self.store.open() as conn:
            return unpack(locate(conn,key.epoch,key.request_id), key)

    def save(self, key, lane, decision):
        with self.store.open(True) as conn:
            previous = unpack(locate(conn,key.epoch,key.request_id), key)
            if previous is not None:
                return previous
            message = decision | dict(run=key.request_id, epoch=key.epoch, version=key.version)
            statement = "INSERT INTO trace VALUES ('decision', ?, ?, ?, ?, ?, ?)"
            conn.execute(statement,(key.request_id,key.epoch,key.request_hash,key.at,lane,encoded(message)))
        return message

    def record_outcome(self, report):
        event = Exposure.parse(report)
        expected = encoded({'failed':event.failed})
        with self.store.open(lock=True) as conn:
            entry = locate(conn,event.epoch,event.run)
            if entry is None:
                raise Missing('EXPOSURE_NOT_FOUND')
            if event.at < entry['occurred']:
                raise ContractError('OUTCOME_PRECEDES_REQUEST')
            lane = entry['lane']
            sql = "SELECT * FROM trace WHERE kind='outcome' AND (token=? OR (epoch=? AND name=?))"
            matches = conn.execute(sql,(event.event,event.epoch,event.run)).fetchall()
            if matches and (len(matches)>1 or tuple(matches[0])[1:] != (event.run,event.epoch,event.event,event.at,lane,expected)):
                raise Conflict('OUTCOME_ALREADY_RECORDED')
            if not matches:
                conn.execute("INSERT INTO trace VALUES ('outcome', ?, ?, ?, ?, ?, ?)",
                             (event.run,event.epoch,event.event,event.at,lane,expected))
        return {'event':event.event,'route':lane,'duplicate':bool(matches)}

    def observations(self, edition, earliest, cutoff):
        stats = '''SELECT lane, count(*) AS seen, sum(json_extract(body,'$.failed')) AS bad
                   FROM trace WHERE kind='outcome' AND epoch=? AND occurred BETWEEN ? AND ? GROUP BY lane'''
        with self.store.open() as conn:
            return {lane:dict(total=seen,failed=bad) for lane,seen,bad in conn.execute(stats,(edition,earliest,cutoff-1))}

    def summary(self, epoch):
        reasons, routes = Counter(), Counter()
        with self.store.open() as conn:
            sql = "SELECT lane, json_extract(body,'$.filtered') FROM trace WHERE kind='decision' AND epoch=?"
            for lane, denied in conn.execute(sql,(epoch,)):
                routes[lane] += 1
                reasons.update(json.loads(denied or '{}'))
        return dict(requests=routes.total(),routes=dict(routes),filtered=dict(reasons))

    def recall_decision(self, epoch, run):
        with self.store.open() as conn:
            entry = locate(conn,epoch,run)
            if entry is None:
                raise Missing('RUN_NOT_FOUND')
            return dict(run=run,epoch=epoch,at=entry['occurred'],route=entry['lane'],response=json.loads(entry['body']))

    def timeline(self, epoch, after, limit):
        search = "SELECT name,occurred,lane FROM trace WHERE kind='decision' AND epoch=? AND occurred>=? ORDER BY occurred,name LIMIT ?"
        with self.store.open() as conn:
            return [dict(run=name,at=when,route=lane) for name,when,lane in conn.execute(search,(epoch,after,limit))]
