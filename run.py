#!/usr/bin/env python3
"""The commands you type. Run `python run.py -h`."""
import argparse
import getpass
import json
import sys
import time

from ecom import config
from ecom.actions import Blocked, build
from ecom.agents import ROLES, Agents
from ecom.economics import unit_economics
from ecom.gemini import AIUnavailable, Gemini
from ecom.meta import missing_settings
from ecom.net import Refused, Unclear
from ecom.store import CapReached, Store


def describe(a):
    lines = [f"#{a['id']} {a['type']} [{a['status']}, {a['mode']}] from {a['role']}"]
    lines += [f"    {k}: {v}" for k, v in a["payload"].items()]
    if a["reason"]:
        lines.append(f"    note: {a['reason']}")
    return "\n".join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def cmd(name, text, *args):
        c = sub.add_parser(name, help=text)
        for flags, options in args:
            c.add_argument(*flags, **options)

    num = (("id",), {"type": int})
    cmd("check", "check settings before going live")
    cmd("economics", "the money maths for each product (free)")
    cmd("daily", "judge every ad and queue the decisions (free)",
        (("--sync",), {"action": "store_true", "help": "read results from Meta first"}))
    cmd("ad", "write one ad with one AI call", (("sku",), {}), (("--budget",), {"type": float, "required": True}),
        (("--image",), {"help": "file in images/ or out/"}))
    cmd("ask", "ask the agents for anything", (("text",), {}),
        (("--role",), {"choices": list(ROLES), "default": "manager", "help": "skip the manager to save calls"}))
    cmd("queue", "what waits for you")
    cmd("show", "one action in full", num)
    cmd("approve", "send one action", num)
    cmd("reject", "refuse one action; the reason teaches the agents", num, (("reason",), {}))
    cmd("retry", "try a failed or unclear action again", num)
    cmd("resolve", "say whether an unclear post was published", num, (("happened",), {"choices": ["yes", "no"]}))
    cmd("import-ads", "load ad results from a CSV", (("file",), {}))
    cmd("sync", "read ad results from Meta")
    cmd("drafts", "saved plans and messages")
    cmd("costs", "AI spend and approval rate")
    cmd("history", "who did what", (("--ref",), {"help": "action number or run ID"}))
    a = p.parse_args(argv)

    brand, cfg, mode = config.load_brand(), config.load_config(), config.mode()
    store = Store(config.home() / "ecom.db")
    actions = build(store, brand, mode, cfg)
    agents = Agents(brand, cfg, store, Gemini(cfg, store), actions)
    actor = "owner:" + getpass.getuser()

    def show_queue():
        actions.expire()
        rows = store.all("SELECT id FROM actions WHERE status IN ('pending','failed','unknown') AND mode=? ORDER BY id",
                         mode)
        print("\n".join(describe(store.action(r["id"])) for r in rows) or "Nothing waits for you.")

    def outcome(x):
        print(describe(x))
        if x["status"] == "done" and mode == "dry_run":
            print("Dry run: nothing was sent to Meta.")
        elif x["status"] == "done" and x["type"] == "create_ad":
            print("Created PAUSED on Meta. Switch the campaign on in Ads Manager when ready.")
        elif x["status"] == "unknown":
            print(f"Meta did not answer clearly. Run `retry {x['id']}`, or for a post look first and then `resolve`.")
        return 0 if x["status"] == "done" else 1

    def need_live():
        if mode != "live":
            raise Blocked("sync needs ECOM_MODE=live. In dry run use import-ads.")
        if names := missing_settings():
            raise Blocked(f"Missing settings: {', '.join(names)}.")

    if a.cmd == "check":
        print(f"Mode: {mode}. brand.json and config.json are valid.")
        print("Sample numbers: " + ("YES, live mode will refuse" if brand["is_sample"] else "no"))
        print("Missing Meta settings: " + (", ".join(missing_settings()) or "none"))
        print(f"AI cap: ₹{cfg['llm_daily_cap_inr']:g} a day, ₹{store.llm_today():.2f} used today.")
        print(actions.over_cap() or f"Ads committed: ₹{store.committed(mode):g} of "
              f"₹{brand['limits']['daily_ad_cap']:g} a day.")
    elif a.cmd == "economics":
        for product in brand["products"]:
            e = unit_economics(product, brand["shop"])
            print(f"{e['sku']} at ₹{e['price']:,}: earns ₹{e['profit_if_delivered']:,} delivered, loses "
                  f"₹{e['loss_if_refused']:,} refused ({e['rto_rate']:.0%}).\n     Most for one order in ads: "
                  f"₹{e['max_ad_cost_per_order']:,}. Target: ₹{e['target_ad_cost_per_order']:,}.")
    elif a.cmd == "daily":
        if a.sync:
            need_live()
            actions.sync()
        for r in actions.daily():
            mark = f" -> action #{r['queued']}" if r["queued"] else ""
            print(f"[{r['campaign_id']}] {r['name']}: {r['decision'].upper()}. {r['reason']}{mark}")
        if warning := actions.over_cap():
            print(warning)
    elif a.cmd == "ad":
        print(describe(store.action(agents.make_ad(a.sku, a.budget, a.image))))
    elif a.cmd == "ask":
        run_id, answer = agents.ask(a.text, a.role)
        print(answer)
        rows = store.all("SELECT id FROM actions WHERE run_id=?", run_id)
        print(f"\nActually queued by run {run_id}:")  # from the database, not from what the AI says it did
        print("\n".join(describe(store.action(r["id"])) for r in rows) or "nothing")
    elif a.cmd == "queue":
        show_queue()
    elif a.cmd == "show":
        x = store.action(a.id)
        if not x:
            raise Blocked(f"There is no action {a.id}.")
        print(describe(x))
    elif a.cmd == "approve":
        return outcome(actions.approve(a.id, actor))
    elif a.cmd == "retry":
        return outcome(actions.retry(a.id, actor))
    elif a.cmd == "reject":
        actions.reject(a.id, actor, a.reason)
        print(f"Rejected #{a.id}.")
    elif a.cmd == "resolve":
        actions.resolve(a.id, a.happened == "yes", actor)
        print(describe(store.action(a.id)))
    elif a.cmd == "import-ads":
        print(f"Imported {actions.import_csv(a.file)} campaigns.")
        if warning := actions.over_cap():
            print(warning)
    elif a.cmd == "sync":
        need_live()
        print(f"Updated {actions.sync()} campaigns.")
        if warning := actions.over_cap():
            print(warning)
    elif a.cmd == "drafts":
        for d in store.all("SELECT * FROM drafts ORDER BY id DESC LIMIT 10"):
            print(f"#{d['id']} {d['title']} ({d['role']})\n{d['body']}\n")
    elif a.cmd == "costs":
        print(f"Today: ₹{store.llm_today():.2f} of ₹{cfg['llm_daily_cap_inr']:g}")
        for r in store.all("SELECT role, model, COUNT(*) n, SUM(cost_inr) c FROM llm_calls WHERE at>=? "
                           "GROUP BY role, model ORDER BY c DESC", time.time() - 30 * 86400):
            print(f"  {r['role']}, {r['model']}: {r['n']} calls, ₹{r['c']:.2f} in 30 days")
        for r in store.all("SELECT role, SUM(status='done') yes, SUM(status='rejected') no FROM actions GROUP BY role"):
            print(f"  {r['role']}: {r['yes']} approved and sent, {r['no']} rejected")
    elif a.cmd == "history":
        rows = store.all("SELECT * FROM events WHERE (? IS NULL OR ref=?) ORDER BY id DESC LIMIT 50", a.ref, a.ref)
        for e in reversed(rows):
            when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(e["at"] + 5.5 * 3600))
            print(f"{when} {e['actor']} {e['kind']} {e['ref'] or ''} {json.loads(e['detail'])}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Blocked, CapReached, AIUnavailable, config.ConfigError, Refused, Unclear, OSError) as e:
        sys.exit(f"Stopped: {e}")
