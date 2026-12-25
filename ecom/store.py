"""Remembers the queue, the budgets, the AI spend and an append-only history."""
import json
import sqlite3
import time
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS actions(
  id INTEGER PRIMARY KEY, type TEXT NOT NULL, payload TEXT NOT NULL, dedupe TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', mode TEXT, role TEXT, run_id TEXT, reason TEXT,
  progress TEXT NOT NULL DEFAULT '{}', created REAL NOT NULL, updated REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_open ON actions(dedupe)
  WHERE status IN ('pending','executing','unknown');
CREATE TABLE IF NOT EXISTS campaigns(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, mode TEXT NOT NULL, sku TEXT NOT NULL,
  daily_budget REAL NOT NULL, status TEXT NOT NULL, action_id INTEGER UNIQUE,
  meta_campaign_id TEXT, meta_adset_id TEXT, spend REAL, orders INTEGER, metrics_at REAL,
  budget_changed REAL, UNIQUE(mode, name));
CREATE TABLE IF NOT EXISTS llm_calls(
  id INTEGER PRIMARY KEY, at REAL NOT NULL, run_id TEXT, role TEXT, model TEXT, status TEXT NOT NULL,
  input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0, cost_inr REAL NOT NULL);
CREATE TABLE IF NOT EXISTS drafts(id INTEGER PRIMARY KEY, at REAL, role TEXT, title TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, at REAL, value TEXT);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, at REAL NOT NULL, actor TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT, detail TEXT);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
  BEGIN SELECT RAISE(ABORT, 'history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
  BEGIN SELECT RAISE(ABORT, 'history is append-only'); END;
"""

# Statuses whose budget counts against the cap. 'created' campaigns are paused on Meta,
# but one click there starts them, so their money is already promised.
COMMITTED = "('reserved','created','active')"
IST = 5.5 * 3600


class CapReached(Exception):
    pass


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    @contextmanager
    def tx(self):
        """Takes the write lock first, so check-then-write cannot interleave with another process."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def all(self, sql, *args):
        return [dict(r) for r in self.db.execute(sql, args)]

    def one(self, sql, *args):
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def log(self, actor, kind, ref=None, **detail):
        self.db.execute("INSERT INTO events(at,actor,kind,ref,detail) VALUES(?,?,?,?,?)",
                        (time.time(), actor, kind, None if ref is None else str(ref),
                         json.dumps(detail, ensure_ascii=False)))

    # --- actions
    def action(self, action_id):
        a = self.one("SELECT * FROM actions WHERE id=?", action_id)
        if a:
            a["payload"], a["progress"] = json.loads(a["payload"]), json.loads(a["progress"])
        return a

    def set_action(self, action_id, status, reason=None, progress=None):
        self.db.execute(
            "UPDATE actions SET status=?, reason=COALESCE(?,reason), progress=COALESCE(?,progress), updated=? WHERE id=?",
            (status, reason, None if progress is None else json.dumps(progress), time.time(), action_id))

    # --- budgets
    def committed(self, mode):
        return self.one(f"SELECT COALESCE(SUM(daily_budget),0) t FROM campaigns WHERE mode=? AND status IN {COMMITTED}",
                        mode)["t"]

    def campaign(self, campaign_id, mode):
        return self.one("SELECT * FROM campaigns WHERE id=? AND mode=?", campaign_id, mode)

    # --- AI spend
    @staticmethod
    def day_start(now=None):
        """Midnight in India, where the shop's day starts."""
        now = now or time.time()
        return ((now + IST) // 86400) * 86400 - IST

    def llm_today(self):
        return self.one("SELECT COALESCE(SUM(cost_inr),0) t FROM llm_calls WHERE at>=?", self.day_start())["t"]

    def reserve_llm(self, cap, worst_cost, run_id, role, model):
        """Books the worst case before calling, so parallel runs cannot pass the cap together."""
        with self.tx() as db:
            spent = self.llm_today()
            if spent + worst_cost > cap:
                raise CapReached(f"Daily AI cap: ₹{spent:.2f} used + up to ₹{worst_cost:.2f} is over ₹{cap:g}.")
            return db.execute("INSERT INTO llm_calls(at,run_id,role,model,status,cost_inr) VALUES(?,?,?,?,'open',?)",
                              (time.time(), run_id, role, model, worst_cost)).lastrowid

    def settle_llm(self, call_id, status, cost, input_tokens=0, output_tokens=0):
        self.db.execute("UPDATE llm_calls SET status=?,cost_inr=?,input_tokens=?,output_tokens=? WHERE id=?",
                        (status, cost, input_tokens, output_tokens, call_id))

    # --- cache
    def cache_get(self, key, max_age_hours):
        row = self.one("SELECT value FROM cache WHERE key=? AND at>=?", key, time.time() - max_age_hours * 3600)
        return row["value"] if row else None

    def cache_set(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?)", (key, time.time(), value))
