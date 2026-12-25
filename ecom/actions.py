"""The approval gate. Everything that costs money or is public passes through here.

pending -> executing -> done | failed | unknown        pending -> rejected | expired
'unknown' means Meta did not answer clearly. Its budget stays reserved until a person settles it.
"""
import csv
import hashlib
import json
import math
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlparse

from . import config
from .economics import judge_ad, unit_economics
from .guardrails import check_budget, check_copy, find_product
from .meta import Meta, campaign_name, missing_settings
from .net import Refused, Unclear

FIELDS = {  # type: (required, optional)
    "create_ad": ({"sku", "daily_budget", "headline", "primary_text"}, {"image_path"}),
    "create_post": ({"channel", "text"}, {"sku", "image_url"}),
    "set_budget": ({"campaign_id", "daily_budget"}, set()),
    "pause_campaign": ({"campaign_id"}, set()),
}
STUCK_AFTER = 15 * 60


class Blocked(Exception):
    """A rule said no. The message says which."""


def is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def read_image(path):
    """Only real images inside the shop's own folders. Stops an agent from uploading, say, .env."""
    root = config.home().resolve()
    full = (root / path).resolve()
    if not any(full.is_relative_to(root / d) for d in ("images", "out")):
        raise Blocked("The image must be inside images/ or out/.")
    try:
        data = full.read_bytes()
    except OSError as e:
        raise Blocked(f"Cannot read image {path}.") from e
    if not data.startswith((b"\x89PNG", b"\xff\xd8\xff")):
        raise Blocked("The image must be a PNG or JPEG.")
    return data


class Actions:
    def __init__(self, store, brand, mode="dry_run", meta=None):
        self.store, self.brand, self.mode, self.meta = store, brand, mode, meta
        self.limits = brand["limits"]

    # --- rules, run when queued and again when approved
    def problems(self, kind, p):
        if kind not in FIELDS:
            return [f"Unknown action {kind}."]
        required, optional = FIELDS[kind]
        if missing := required - p.keys():
            return [f"Missing: {', '.join(sorted(missing))}."]
        if extra := p.keys() - required - optional:
            return [f"Not allowed: {', '.join(sorted(extra))}."]
        return getattr(self, "_check_" + kind)(p)

    def _check_create_ad(self, p):
        product = find_product(self.brand, p["sku"])
        if not product:
            return [f"Unknown product {p['sku']}."]
        if not is_number(p["daily_budget"]) or p["daily_budget"] < self.limits["min_daily_budget"]:
            return [f"The daily budget must be a number of at least ₹{self.limits['min_daily_budget']}."]
        out = []
        for field, longest in (("headline", 60), ("primary_text", 600)):
            if not isinstance(p[field], str) or len(p[field]) > longest:
                out.append(f"{field} must be text of at most {longest} characters.")
            else:
                out += check_copy(p[field], self.brand, p["sku"])
        if unit_economics(product, self.brand["shop"])["max_ad_cost_per_order"] <= 0:
            out.append(f"{p['sku']} loses money on every order before ads.")
        out += check_budget(self.store.committed(self.mode), p["daily_budget"], self.limits["daily_ad_cap"])
        if p.get("image_path"):
            try:
                read_image(p["image_path"])
            except Blocked as e:
                out.append(str(e))
        elif self.mode == "live":
            out.append("A live ad needs image_path.")
        return out

    def _check_create_post(self, p):
        if p["channel"] not in ("facebook", "instagram"):
            return ["channel must be facebook or instagram."]
        if not isinstance(p["text"], str) or len(p["text"]) > 2000:
            return ["text must be at most 2000 characters."]
        out = check_copy(p["text"], self.brand, p.get("sku") or None)
        if p["channel"] == "instagram":
            url = urlparse(str(p.get("image_url", "")))
            hosts = {urlparse(self.brand["shop"]["url"]).hostname, *self.brand["shop"].get("image_hosts", [])}
            if url.scheme != "https" or url.hostname not in hosts:
                out.append("Instagram needs an https image_url on the shop's site (or shop.image_hosts).")
        elif p.get("image_url"):
            out.append("Facebook posts are text only here; leave out image_url.")
        return out

    def _open_campaign(self, p):
        c = self.store.campaign(p["campaign_id"], self.mode) if isinstance(p["campaign_id"], int) else None
        if not c:
            return None, [f"Unknown campaign {p['campaign_id']}."]
        if c["status"] not in ("created", "active"):
            return None, [f"Campaign {c['id']} is {c['status']}."]
        if self.mode == "live" and not c["meta_campaign_id"]:
            return None, [f"Campaign {c['id']} has no Meta campaign ID."]
        return c, []

    def _check_set_budget(self, p):
        c, out = self._open_campaign(p)
        if out:
            return out
        new = p["daily_budget"]
        if not is_number(new) or new < self.limits["min_daily_budget"]:
            return [f"The daily budget must be a number of at least ₹{self.limits['min_daily_budget']}."]
        if self.mode == "live" and not c["meta_adset_id"]:
            return [f"Campaign {c['id']} has no Meta ad set ID."]
        change = new - c["daily_budget"]
        if change > 0:  # spending more must be earned by fresh results, whoever asks for it
            verdict = self.judge(c)
            if verdict["decision"] != "raise":
                out.append(f"A raise is not supported by the results: {verdict['reason']}")
            elif new > verdict["new_budget"]:
                out.append(f"The most this campaign can go to now is ₹{verdict['new_budget']}.")
        return out + check_budget(self.store.committed(self.mode), change, self.limits["daily_ad_cap"])

    def _check_pause_campaign(self, p):
        return self._open_campaign(p)[1]

    # --- judging ads
    def judge(self, c):
        product = find_product(self.brand, c["sku"])
        age = None if c["metrics_at"] is None else (time.time() - c["metrics_at"]) / 3600
        hold = {"decision": "hold", "new_budget": None}
        if not product:
            return hold | {"reason": f"{c['sku']} is not in brand.json."}
        if age is None or age > self.limits["metrics_max_age_hours"]:
            return hold | {"reason": "No fresh results. Run sync or import-ads."}
        v = judge_ad(c["spend"], c["orders"], c["daily_budget"], unit_economics(product, self.brand["shop"]),
                     self.limits["min_daily_budget"], self.limits["max_raise_rate"])
        since = (time.time() - (c["budget_changed"] or 0)) / 3600
        if v["decision"] in ("raise", "cut") and since < self.limits["cooldown_hours"]:
            return hold | {"reason": f"The budget changed {since:.0f}h ago. Wait {self.limits['cooldown_hours']}h "
                                     "so the results reflect it."}
        return v

    def review(self):
        rows = self.store.all("SELECT * FROM campaigns WHERE mode=? AND status IN ('created','active') ORDER BY id",
                              self.mode)
        return [{"campaign_id": c["id"], "name": c["name"], "sku": c["sku"], "daily_budget": c["daily_budget"],
                 "spend": c["spend"], "orders": c["orders"], **self.judge(c)} for c in rows]

    def daily(self):
        """The whole daily check with no AI call. Queues what the rules decide."""
        self.recover()
        out = []
        for r in self.review():
            r["queued"] = None
            if r["decision"] != "hold":
                kind = "pause_campaign" if r["decision"] == "pause" else "set_budget"
                payload = {"campaign_id": r["campaign_id"]}
                if kind == "set_budget":
                    payload["daily_budget"] = r["new_budget"]
                try:
                    r["queued"] = self.propose(kind, payload, "daily_rules", reason=r["reason"])
                except Blocked as e:
                    r["reason"] += f" Not queued: {e}"
            out.append(r)
        return out

    # --- the queue
    def propose(self, kind, payload, role, run_id=None, reason=None):
        self.expire()
        with self.store.tx() as db:
            if found := self.problems(kind, payload):
                raise Blocked(" ".join(found))
            text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            key = f"{kind}:{payload['campaign_id']}" if "campaign_id" in payload else kind + ":" + text
            key = self.mode + ":" + hashlib.sha256(key.encode()).hexdigest()
            try:
                new = db.execute(
                    "INSERT INTO actions(type,payload,dedupe,mode,role,run_id,reason,created,updated) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (kind, text, key, self.mode, role, run_id, reason, time.time(), time.time())).lastrowid
            except sqlite3.IntegrityError as e:
                raise Blocked("The same action is already waiting.") from e
            self.store.log(role, "queued", new, type=kind, payload=payload)
        return new

    def expire(self):
        limit = time.time() - self.limits["approval_expiry_hours"] * 3600
        with self.store.tx() as db:
            for a in self.store.all("SELECT id FROM actions WHERE status='pending' AND created<?", limit):
                db.execute("UPDATE actions SET status='expired', updated=? WHERE id=?", (time.time(), a["id"]))
                self.store.log("system", "expired", a["id"])

    def recover(self):
        """A crash in the middle of sending leaves 'executing'. We cannot know, so say so."""
        with self.store.tx():
            for a in self.store.all("SELECT id FROM actions WHERE status='executing' AND updated<?",
                                    time.time() - STUCK_AFTER):
                self.store.set_action(a["id"], "unknown", "The program stopped while sending.")
                self.store.log("system", "unknown", a["id"], why="stopped while sending")

    def approve(self, action_id, actor):
        self.expire()
        self.recover()
        return self._start(action_id, actor, ("pending",), "approved")

    def retry(self, action_id, actor):
        self.recover()
        a = self.store.action(action_id)
        if a and a["status"] == "unknown" and a["type"] == "create_post":
            raise Blocked(f"The post may already be public. Look, then run: resolve {action_id} yes|no")
        return self._start(action_id, actor, ("failed", "unknown"), "retried")

    def reject(self, action_id, actor, reason):
        with self.store.tx():
            self._load(action_id, ("pending",))
            self.store.set_action(action_id, "rejected", reason)
            self.store.log(actor, "rejected", action_id, reason=reason)

    def resolve(self, action_id, happened, actor):
        """A person looked and knows what happened to an unclear post."""
        self.recover()
        with self.store.tx():
            a = self._load(action_id, ("unknown",))
            if a["type"] != "create_post":
                raise Blocked(f"Use retry {action_id}: it checks Meta first and does not create twice.")
            self.store.set_action(action_id, "done" if happened else "failed", "Settled by a person.")
            self.store.log(actor, "resolved", action_id, happened=happened)

    def _load(self, action_id, statuses):
        a = self.store.action(action_id)
        if not a:
            raise Blocked(f"There is no action {action_id}.")
        if a["mode"] != self.mode:
            raise Blocked(f"Action {action_id} was queued in {a['mode']} mode; this is {self.mode}.")
        if a["status"] not in statuses:
            raise Blocked(f"Action {action_id} is {a['status']}.")
        return a

    def _start(self, action_id, actor, statuses, word):
        with self.store.tx() as db:  # check, reserve and leave 'pending' as one step: it can only happen once
            a = self._load(action_id, statuses)
            p, progress = a["payload"], a["progress"]
            if self.mode == "live":
                if self.brand["is_sample"]:
                    raise Blocked("brand.json still has sample numbers (is_sample is true). Live mode refuses.")
                if names := missing_settings(a["type"], p.get("channel")):
                    raise Blocked(f"Missing settings: {', '.join(names)}.")
            # On a retry of an unclear ad its own reservation must not count against it.
            db.execute("UPDATE campaigns SET status='failed' WHERE action_id=? AND status='reserved'", (action_id,))
            if found := self.problems(a["type"], p):
                raise Blocked(" ".join(found))
            if a["type"] == "create_ad":
                again = db.execute("UPDATE campaigns SET status='reserved' WHERE action_id=?", (action_id,)).rowcount
                if not again:
                    db.execute("INSERT INTO campaigns(name,mode,sku,daily_budget,status,action_id) "
                               "VALUES(?,?,?,?,'reserved',?)",
                               (campaign_name(action_id, p["sku"]), self.mode, p["sku"], p["daily_budget"], action_id))
            elif a["type"] == "set_budget":
                c = self.store.campaign(p["campaign_id"], self.mode)
                progress.setdefault("old_budget", c["daily_budget"])
                db.execute("UPDATE campaigns SET daily_budget=MAX(daily_budget,?) WHERE id=?",
                           (p["daily_budget"], c["id"]))
            try:
                self.store.set_action(action_id, "executing", progress=progress)
            except sqlite3.IntegrityError as e:
                raise Blocked("A newer copy of this action is already waiting.") from e
            self.store.log(actor, word, action_id)
        return self._send(a)

    def _send(self, a):
        progress = a["progress"]

        def save(p):
            self.store.set_action(a["id"], "executing", progress=p)

        try:
            if self.mode == "live":
                self._send_live(a, progress, save)
            status, why = "done", None
        except (Refused, Blocked) as e:
            status, why = "failed", str(e)
        except Unclear as e:
            status, why = "unknown", str(e)
        except Exception as e:  # a bug or an odd answer: never assume that nothing happened
            status, why = "unknown", f"{type(e).__name__}: {e}"
        with self.store.tx():
            self._finish(a, status, progress)
            self.store.set_action(a["id"], status, why, progress)
            self.store.log("system", status, a["id"], why=why, mode=self.mode, progress=progress)
        return self.store.action(a["id"])

    def _send_live(self, a, progress, save):
        kind, p = a["type"], a["payload"]
        if kind == "create_ad":
            return self.meta.create_ad(a, self.brand, progress, save, read_image(p["image_path"]))
        if kind == "create_post":
            return self.meta.create_post(a, self.brand, progress, save)
        c = self.store.campaign(p["campaign_id"], self.mode)
        if kind == "set_budget":
            return self.meta.set_budget(c, p["daily_budget"], progress["old_budget"])
        return self.meta.pause(c)

    def _finish(self, a, status, progress):
        db, kind, p = self.store.db, a["type"], a["payload"]
        if status == "unknown":
            return  # keep the money reserved
        ok = status == "done"
        if kind == "create_ad":
            db.execute("UPDATE campaigns SET status=?, meta_campaign_id=?, meta_adset_id=? WHERE action_id=?",
                       ("created" if ok else "failed", progress.get("campaign_id"), progress.get("adset_id"), a["id"]))
        elif kind == "set_budget":
            old = progress.pop("old_budget")
            db.execute("UPDATE campaigns SET daily_budget=?, budget_changed=CASE WHEN ? THEN ? ELSE budget_changed END "
                       "WHERE id=?", (p["daily_budget"] if ok else old, ok, time.time(), p["campaign_id"]))
        elif kind == "pause_campaign" and ok:
            db.execute("UPDATE campaigns SET status='paused' WHERE id=?", (p["campaign_id"],))

    # --- results coming in
    def over_cap(self):
        total = self.store.committed(self.mode)
        cap = self.limits["daily_ad_cap"]
        return f"Warning: ₹{total:g} a day is committed, over the ₹{cap:g} cap." if total > cap else None

    def sync(self):
        """Reads status, budget and the last 7 days from Meta."""
        n = 0
        for c in self.store.all("SELECT * FROM campaigns WHERE mode=? AND meta_campaign_id IS NOT NULL "
                                "AND status IN ('created','active','paused')", self.mode):
            m = self.meta.read_campaign(c)
            status = c["status"]
            if m["status"] in ("ACTIVE", "IN_PROCESS", "WITH_ISSUES"):
                status = "active"
            elif status == "active" or m["status"] in ("DELETED", "ARCHIVED"):
                status = "paused"
            with self.store.tx() as db:
                busy = db.execute("SELECT 1 FROM actions WHERE status IN ('executing','unknown') AND mode=? "
                                  "AND json_extract(payload,'$.campaign_id')=?", (self.mode, c["id"])).fetchone()
                if busy:
                    continue  # an unsettled action owns this row
                changed = m["budget"] is not None and m["budget"] != c["daily_budget"]
                db.execute("UPDATE campaigns SET status=?,spend=?,orders=?,metrics_at=?,daily_budget=?,"
                           "budget_changed=? WHERE id=?",
                           (status, m["spend"], m["orders"], time.time(), m["budget"] if changed else c["daily_budget"],
                            time.time() if changed else c["budget_changed"], c["id"]))
            n += 1
        self.store.log("system", "synced", detail_count=n)
        return n

    def import_csv(self, path):
        """All rows or none. Columns: campaign, sku, daily_budget, spend, orders (last 7 days)."""
        with Path(path).open(newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        with self.store.tx() as db:
            for n, r in enumerate(rows, 2):
                try:
                    budget, spend, orders = float(r["daily_budget"]), float(r["spend"]), int(r["orders"])
                    name, sku = r["campaign"].strip(), r["sku"].strip()
                    if not (math.isfinite(budget + spend) and min(budget, spend, orders) >= 0 and name):
                        raise ValueError("numbers must be 0 or more, and campaign is required")
                    if not find_product(self.brand, sku):
                        raise ValueError(f"unknown sku {sku}")
                except (KeyError, TypeError, AttributeError, ValueError) as e:
                    raise Blocked(f"{path} line {n}: {e}. Nothing was imported.") from e
                db.execute(
                    "INSERT INTO campaigns(name,mode,sku,daily_budget,status,spend,orders,metrics_at,meta_campaign_id,"
                    "meta_adset_id) VALUES(?,?,?,?,'active',?,?,?,?,?) ON CONFLICT(mode,name) DO UPDATE SET "
                    "spend=excluded.spend, orders=excluded.orders, metrics_at=excluded.metrics_at, "
                    "daily_budget=excluded.daily_budget",
                    (name, self.mode, sku, budget, spend, orders, time.time(),
                     r.get("meta_campaign_id") or None, r.get("meta_adset_id") or None))
            self.store.log("system", "imported", path, rows=len(rows))
        return len(rows)


def build(store, brand, mode, cfg):
    return Actions(store, brand, mode, Meta(cfg["meta_api_version"]))
