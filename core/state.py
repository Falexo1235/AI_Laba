"""Durable tasks, reminders, memory and structured traces shared by every interface."""
from contextlib import contextmanager, closing
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import secrets
import sqlite3
import time
from urllib.request import Request, urlopen

ACTIVE_SPAN=ContextVar("komoder_span",default=None)


def vector(text):
    """Signed feature hashing of words and character trigrams, normalized for cosine search."""
    values = [0.0] * 512
    words = re.findall(r"\w+", text.casefold())
    for word in words:
        features = [word, *(word[i:i+3] for i in range(len(word)-2))]
        for feature in features:
            key = hashlib.sha256(feature.encode()).digest()
            values[int.from_bytes(key[:2], "big") % len(values)] += 1 if key[2] & 1 else -1
    norm = math.sqrt(sum(x*x for x in values)) or 1
    return [x/norm for x in values]


def message_parts(text):
    """Keep Telegram text within the limit, including supplementary Unicode characters."""
    start = size = 0
    for end, character in enumerate(text):
        width = 2 if ord(character) > 0xffff else 1
        if size + width > 3500:
            yield start, text[start:end]
            start, size = end, 0
        size += width
    if start < len(text):
        yield start, text[start:]


class Store:
    def __init__(self, path):
        self.path = path
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, chat TEXT, text TEXT, channel TEXT, created REAL,
                    state TEXT, result TEXT, source TEXT UNIQUE);
                CREATE TABLE IF NOT EXISTS memory (
                    id TEXT PRIMARY KEY, chat TEXT, text TEXT, embedding TEXT, created REAL);
                CREATE TABLE IF NOT EXISTS reminders (
                    id TEXT PRIMARY KEY, chat TEXT, text TEXT, due REAL, interval INTEGER,
                    state TEXT, created REAL);
                CREATE TABLE IF NOT EXISTS outbox (
                    id TEXT PRIMARY KEY, target INTEGER, text TEXT, due REAL, attempts INTEGER DEFAULT 0,
                    sent REAL, error TEXT, reply_markup TEXT);
                CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS spans (
                    id TEXT PRIMARY KEY, trace TEXT, parent TEXT, name TEXT, start INTEGER, end INTEGER,
                    ok INTEGER, attributes TEXT);
                CREATE TABLE IF NOT EXISTS llm (
                    id TEXT PRIMARY KEY, trace TEXT, model TEXT, purpose TEXT, created REAL,
                    input INTEGER, output INTEGER, reserved INTEGER, cost REAL, state TEXT,
                    local INTEGER NOT NULL DEFAULT 0);
            """)
            db.execute("BEGIN IMMEDIATE")
            if not any(row["name"] == "local" for row in db.execute("PRAGMA table_info(llm)")):
                db.execute("ALTER TABLE llm ADD COLUMN local INTEGER NOT NULL DEFAULT 0")
            if not any(row["name"] == "reply_markup" for row in db.execute("PRAGMA table_info(outbox)")):
                db.execute("ALTER TABLE outbox ADD COLUMN reply_markup TEXT")

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=20)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def get(self, key, default=None):
        with self.db() as db:
            row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def put(self, key, value):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (key, json.dumps(value)))

    def enqueue(self, chat, text, channel="web", source=None):
        task = secrets.token_hex(16)
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO tasks VALUES(?,?,?,?,?,'queued',NULL,?)",
                       (task, chat, text, channel, time.time(), source))
            if source:
                task = db.execute("SELECT id FROM tasks WHERE source=?", (source,)).fetchone()[0]
        return task

    def claim(self):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM tasks WHERE state='queued' ORDER BY created LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE tasks SET state='running' WHERE id=?", (row["id"],))
                return dict(row)

    def tasks(self, chat=None):
        with self.db() as db:
            rows = db.execute("SELECT * FROM tasks WHERE (? IS NULL OR chat=?) ORDER BY created DESC LIMIT 50",
                              (chat, chat)).fetchall()
            return [dict(row) for row in rows]

    def finish(self, task, state, result):
        with self.db() as db:
            db.execute("UPDATE tasks SET state=?,result=? WHERE id=?", (state, result, task))

    def cancel(self, task):
        with self.db() as db:
            return db.execute("UPDATE tasks SET state='cancelled' WHERE id=? AND state='queued'",(task,)).rowcount > 0

    def remember(self, chat, text, embedding=None):
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError("Память должна содержать 1–4000 символов.")
        key = hashlib.sha256((chat+"\n"+text).encode()).hexdigest()[:32]
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO memory VALUES(?,?,?,?,?)",
                       (key, chat, text, json.dumps(embedding or vector(text)), time.time()))
        return key

    def recall(self, chat, query):
        needle = vector(query)
        with self.db() as db:
            rows = db.execute("SELECT * FROM memory WHERE chat=? ORDER BY created DESC LIMIT 2000", (chat,)).fetchall()
        found = []
        for row in rows:
            values = json.loads(row["embedding"])
            score = sum(a*b for a,b in zip(needle,values))
            if score > .08:
                found.append({"id":row["id"],"text":row["text"],"score":round(score,3)})
        return sorted(found,key=lambda r:r["score"],reverse=True)[:5]

    def reminder(self, chat, text, when, interval):
        if not isinstance(text,str) or not 1 <= len(text) <= 3000 or type(interval) is not int or interval < 0:
            raise ValueError("Укажите текст и интервал в секундах.")
        date = datetime.fromisoformat(when)
        if date.tzinfo is None:
            raise ValueError("Укажите часовой пояс в ISO 8601, например +07:00.")
        due = date.timestamp()
        if due < time.time()-30 or due > time.time()+366*86400 or (interval and interval < 60):
            raise ValueError("Время должно быть в ближайшем году, повторение от 60 секунд.")
        item = secrets.token_hex(8)
        with self.db() as db:
            db.execute("INSERT INTO reminders VALUES(?,?,?,?,?,'scheduled',?)",(item,chat,text,due,interval,time.time()))
        return {"id":item,"time":date.isoformat(),"interval_seconds":interval}

    def reminders(self, chat=None):
        with self.db() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM reminders WHERE (? IS NULL OR chat=?) ORDER BY due DESC LIMIT 100",(chat,chat))]

    def cancel_reminder(self, chat, item):
        with self.db() as db:
            return bool(db.execute("UPDATE reminders SET state='cancelled' WHERE id=? AND chat=? AND state='scheduled'",
                                   (item,chat)).rowcount)

    def due(self, target):
        now = time.time()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT * FROM reminders WHERE due<=? AND state='scheduled'", (now,)).fetchall():
                key = "reminder-" + row["id"] + "-" + str(int(row["due"]))
                db.execute("INSERT OR IGNORE INTO outbox(id,target,text,due) VALUES(?,?,?,?)",
                           (key,target,"Напоминание\n"+row["text"],now))
                if row["interval"]:
                    due = row["due"] + (int((now-row["due"])/row["interval"])+1)*row["interval"]
                    db.execute("UPDATE reminders SET due=? WHERE id=?",(due,row["id"]))
                else:
                    db.execute("UPDATE reminders SET state='queued' WHERE id=?",(row["id"],))

    def notify(self, key, target, text, *, reply_markup=None):
        markup = json.dumps(reply_markup, ensure_ascii=False) if reply_markup is not None else None
        with self.db() as db:
            for offset, part in message_parts(text):
                db.execute("INSERT OR IGNORE INTO outbox(id,target,text,due,reply_markup) VALUES(?,?,?,?,?)",
                           (key+"-"+str(offset), target, part, time.time(), markup if offset == 0 else None))

    @contextmanager
    def span(self, name, trace=None, parent="", **attributes):
        active=ACTIVE_SPAN.get()
        trace = trace or secrets.token_hex(16)
        if active and active[0]==trace and not parent:
            parent=active[1]
        item = secrets.token_hex(8)
        start = time.time_ns()
        ok = False
        outcome={"id":item,"ok":True}
        token=ACTIVE_SPAN.set((trace,item))
        try:
            yield outcome
            ok = outcome["ok"]
        finally:
            ACTIVE_SPAN.reset(token)
            end = time.time_ns()
            with self.db() as db:
                db.execute("INSERT INTO spans VALUES(?,?,?,?,?,?,?,?)",
                           (item,trace,parent,name,start,end,int(ok),json.dumps(attributes,ensure_ascii=False)))
            log = {"time":datetime.now(timezone.utc).isoformat(),"trace_id":trace,"span_id":item,
                   "parent_span_id":parent,"event":name,"ok":ok,"duration_ms":(end-start)/1e6,**attributes}
            logfile = self.path.parent / "events.jsonl"
            # Bound routine telemetry on disk.
            if logfile.exists() and logfile.stat().st_size > 8*1024*1024:
                logfile.replace(logfile.with_suffix(".previous.jsonl"))
            with logfile.open("a",encoding="utf-8") as stream:
                stream.write(json.dumps(log,ensure_ascii=False)+"\n")

    def traces(self):
        with self.db() as db:
            rows=db.execute("SELECT * FROM spans ORDER BY start DESC LIMIT 200").fetchall()
        return [dict(row) for row in rows]

    def otlp(self):
        spans = []
        for row in self.traces():
            span = {"traceId":row["trace"],"spanId":row["id"],"name":row["name"],"kind":1,
                    "startTimeUnixNano":str(row["start"]),"endTimeUnixNano":str(row["end"]),
                    "status":{"code":1 if row["ok"] else 2},
                    "attributes":[{"key":k,"value":{"stringValue":str(v)}} for k,v in json.loads(row["attributes"]).items()]}
            if row["parent"]:
                span["parentSpanId"]=row["parent"]
            spans.append(span)
        return {"resourceSpans":[{"resource":{"attributes":[{"key":"service.name","value":{"stringValue":"komoder"}}]},
                                  "scopeSpans":[{"scope":{"name":"komoder.harness"},"spans":spans}]}]}

    def export_traces(self, endpoint):
        request = Request(endpoint,json.dumps(self.otlp()).encode(),{"Content-Type":"application/json"})
        with urlopen(request,timeout=10) as response:
            return response.status
