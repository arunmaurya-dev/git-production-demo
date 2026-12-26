import copy
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

import run as cli
from ecom import config, net
from ecom.actions import Actions, Blocked
from ecom.agents import ROLES, TOOLS, Agents
from ecom.economics import judge_ad, unit_economics
from ecom.gemini import AIUnavailable, Gemini
from ecom.guardrails import check_copy
from ecom.meta import Meta
from ecom.net import Refused, Unclear
from ecom.store import CapReached, Store

ROOT = Path(__file__).parent.parent
PNG = b"\x89PNG fake"
AD = {"sku": "CH01", "daily_budget": 200, "headline": "Handmade Kolhapuri", "primary_text": "Genuine leather. ₹1,499."}


@pytest.fixture
def brand():
    return json.loads((ROOT / "brand.json").read_text())


@pytest.fixture
def cfg():
    return json.loads((ROOT / "config.json").read_text())


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("ECOM_HOME", str(tmp_path))
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    for name in ("META_TOKEN", "META_AD_ACCOUNT_ID", "META_PAGE_ID", "META_PIXEL_ID", "META_IG_USER_ID"):
        monkeypatch.setenv(name, "1")
    (tmp_path / "images").mkdir()
    (tmp_path / "images/a.png").write_bytes(PNG)
    (tmp_path / ".env").write_bytes(PNG)
    return Store(tmp_path / "ecom.db")


@pytest.fixture
def acts(store, brand):
    return Actions(store, brand)


def add_campaign(store, mode="dry_run", budget=100, spend=2000.0, orders=8, age_h=0, sku="CH01"):
    return store.db.execute(
        "INSERT INTO campaigns(name,mode,sku,daily_budget,status,spend,orders,metrics_at,meta_campaign_id,meta_adset_id)"
        " VALUES(?,?,?,?,'active',?,?,?,'c','s')",
        (f"c{time.time_ns()}", mode, sku, budget, spend, orders, time.time() - age_h * 3600)).lastrowid


# --- money
def test_worked_example(brand):
    e = unit_economics(brand["products"][0], brand["shop"])
    assert (e["net_price"], e["profit_if_delivered"], e["loss_if_refused"]) == (1427.62, 837.64, 220)
    assert e["max_ad_cost_per_order"] == 626.11


def test_more_refusals_lower_the_maximum(brand):
    before = unit_economics(brand["products"][0], brand["shop"])["max_ad_cost_per_order"]
    brand["shop"]["rto_rate"] = 0.4
    assert unit_economics(brand["products"][0], brand["shop"])["max_ad_cost_per_order"] < before


@pytest.mark.parametrize("spend,orders,budget,want,new", [
    (1300, 0, 100, "pause", None), (600, 0, 100, "hold", None), (900, 4, 100, "hold", None),
    (5100, 4, 100, "pause", None), (2000, 5, 100, "raise", 120), (3000, 5, 100, "hold", None),
    (3500, 5, 200, "cut", 140), (3500, 5, 110, "pause", None), (5000, 5, 200, "pause", None)])
def test_judge(brand, spend, orders, budget, want, new):
    v = judge_ad(spend, orders, budget, unit_economics(brand["products"][0], brand["shop"]))
    assert (v["decision"], v["new_budget"]) == (want, new)


# --- copy
@pytest.mark.parametrize("text", [
    "Only 3 left!", "Only 3 pairs left", "ＯＮＬＹ 3 left", "On\u200bly 3 left", "sirf 2 bache hain", "Hurry, sale ends today",
    "India's best chappal", "#1 in Kolhapur", "Waterproof sole", "Relieves back pain", "50% off", "Was ₹2,999",
    "Now Rs. 999", "just 1299/-", "10,000 happy customers", "Rated 4.8/5", "Free shipping", "7 day returns", " "])
def test_false_copy_is_blocked(brand, text):
    assert check_copy(text, brand, "CH01")


@pytest.mark.parametrize("text", [
    "Handmade in genuine leather. ₹1,499. COD available.", "Rs 1499 only. Sizes 6 to 11.",
    "No one makes them like this. We offer cash on delivery."])
def test_true_copy_passes(brand, text):
    assert check_copy(text, brand, "CH01") == []


def test_one_products_fact_or_price_is_not_anothers(brand):
    assert check_copy("Genuine leather", brand, "SN01")
    assert check_copy("₹1,499", brand, "SN01")
    assert check_copy("Genuine leather", brand)


def test_negative_fact_supports_nothing(brand):
    brand["products"][0]["facts"].append("Not waterproof")
    assert check_copy("Waterproof", brand, "CH01")


# --- the gate
def test_approve_only_once(acts):
    n = acts.propose("create_ad", AD, "ads")
    assert acts.approve(n, "me")["status"] == "done"
    with pytest.raises(Blocked, match="is done"):
        acts.approve(n, "me")


def test_cap_is_checked_again_at_approval(acts):
    a = acts.propose("create_ad", AD | {"daily_budget": 300}, "ads")
    b = acts.propose("create_ad", AD | {"daily_budget": 250}, "ads")
    acts.approve(a, "me")
    with pytest.raises(Blocked, match="Daily cap"):
        acts.approve(b, "me")
    assert acts.store.action(b)["status"] == "pending"


def test_two_people_approving_at_once_cannot_pass_the_cap(acts, brand, tmp_path):
    ids = [acts.propose("create_ad", AD | {"daily_budget": 300 + i}, "ads") for i in range(4)]
    done, gate = [], threading.Barrier(4)

    def go(n):
        other = Actions(Store(tmp_path / "ecom.db"), brand)
        gate.wait()
        try:
            done.append(other.approve(n, "me")["status"])
        except Blocked:
            pass
    threads = [threading.Thread(target=go, args=(n,)) for n in ids]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert done == ["done"] and acts.store.committed("dry_run") <= 500


def test_price_change_after_queueing_blocks_approval(acts):
    n = acts.propose("create_ad", AD, "ads")
    acts.brand["products"][0]["price"] = 1599
    with pytest.raises(Blocked, match="not the price"):
        acts.approve(n, "me")


@pytest.mark.parametrize("bad", [
    {"daily_budget": float("nan")}, {"daily_budget": -5}, {"daily_budget": "200"}, {"daily_budget": True},
    {"sku": "NOPE"}, {"image_path": ".env"}, {"image_path": "images/../.env"}, {"status": "ACTIVE"},
    {"daily_budget": 501}])
def test_bad_ads_cannot_queue(acts, bad):
    with pytest.raises(Blocked):
        acts.propose("create_ad", AD | bad, "ads")


def test_old_approval_expires(acts):
    n = acts.propose("create_ad", AD, "ads")
    acts.store.db.execute("UPDATE actions SET created=created-73*3600")
    with pytest.raises(Blocked, match="expired"):
        acts.approve(n, "me")


def test_raise_must_be_earned(acts, store):
    good, bad, stale = add_campaign(store), add_campaign(store, spend=9000), add_campaign(store, age_h=60)
    acts.propose("set_budget", {"campaign_id": good, "daily_budget": 120}, "x")
    for cid, amount in ((good, 121), (bad, 110), (stale, 110)):
        with pytest.raises(Blocked):
            acts.propose("set_budget", {"campaign_id": cid, "daily_budget": amount}, "x")


def test_daily_does_not_compound(acts, store):
    add_campaign(store)
    n = acts.daily()[0]["queued"]
    acts.approve(n, "me")
    assert acts.daily()[0]["decision"] == "hold"


def test_history_cannot_be_edited(acts, store):
    acts.propose("create_ad", AD, "ads")
    for sql in ("DELETE FROM events", "UPDATE events SET actor='x'"):
        with pytest.raises(sqlite3.IntegrityError):
            store.db.execute(sql)


def test_import_is_all_or_nothing(acts, tmp_path):
    f = tmp_path / "x.csv"
    f.write_text("campaign,sku,daily_budget,spend,orders\na,CH01,100,10,1\nb,NOPE,100,10,1\n")
    with pytest.raises(Blocked, match="line 3"):
        acts.import_csv(f)
    assert acts.store.all("SELECT * FROM campaigns") == []


# --- Meta, with a pretend server
class FakeMeta:
    def __init__(self):
        self.made, self.fail, self.calls, self.budget = {}, {}, [], 10000

    def __call__(self, method, url, headers, data):
        from urllib.parse import parse_qs, urlparse
        path = urlparse(url).path.split("/", 2)[2]
        edge = path.split("/")[-1]
        p = {k: v[0] for k, v in parse_qs((data or b"").decode() or urlparse(url).query).items()}
        self.calls.append((method, edge, p))
        assert "1" not in p.get("access_token", "")
        if method == "GET":
            if edge in ("campaigns", "adsets", "ads"):
                return {"data": [{"id": f"{edge}-id", "name": n} for n in self.made.get(edge, [])]}
            return {"daily_budget": str(self.budget), "access_token": "page"}
        mishap = self.fail.pop(edge, None)
        if mishap == "refuse":
            raise Refused("bad request", 400)
        if mishap != "lost request":
            self.made.setdefault(edge, []).append(p.get("name"))
        if mishap:
            raise Unclear("timeout")
        return {"images": {"bytes": {"hash": "h"}}} if edge == "adimages" else {"id": f"{edge}-id"}


@pytest.fixture
def live(store, brand):
    brand = copy.deepcopy(brand)
    brand["is_sample"] = False
    server = FakeMeta()
    a = Actions(store, brand, "live", Meta("v26.0", server, sleep=lambda s: None))
    a.server = server
    return a


LIVE_AD = AD | {"image_path": "images/a.png"}


def test_live_refuses_sample_numbers(live):
    live.brand["is_sample"] = True
    n = live.propose("create_ad", LIVE_AD, "ads")
    with pytest.raises(Blocked, match="is_sample"):
        live.approve(n, "me")
    assert live.server.calls == []


def test_live_ad_is_created_paused_in_paise(live):
    n = live.propose("create_ad", LIVE_AD, "ads")
    assert live.approve(n, "me")["status"] == "done"
    sent = {edge: p for m, edge, p in live.server.calls if m == "POST"}
    assert sent["campaigns"]["status"] == "PAUSED"
    assert sent["adsets"]["daily_budget"] == "20000"


@pytest.mark.parametrize("edge", ["campaigns", "adsets", "ads"])
@pytest.mark.parametrize("mishap", ["lost request", "lost answer"])
def test_unclear_create_keeps_money_and_retry_never_doubles(live, edge, mishap):
    live.server.fail[edge] = mishap
    n = live.propose("create_ad", LIVE_AD, "ads")
    assert live.approve(n, "me")["status"] == "unknown"
    assert live.store.committed("live") == 200
    assert live.retry(n, "me")["status"] == "done"
    assert all(len(v) == 1 for v in live.server.made.values())
    assert live.store.committed("live") == 200


def test_clear_refusal_releases_the_money(live):
    live.server.fail["adsets"] = "refuse"
    n = live.propose("create_ad", LIVE_AD, "ads")
    assert live.approve(n, "me")["status"] == "failed"
    assert live.store.committed("live") == 0
    assert live.retry(n, "me")["status"] == "done"
    assert len(live.server.made["campaigns"]) == 1


def test_unclear_post_is_never_sent_again(live):
    live.server.fail["feed"] = "lost answer"
    n = live.propose("create_post", {"channel": "facebook", "text": "How we stitch a sole."}, "social")
    assert live.approve(n, "me")["status"] == "unknown"
    with pytest.raises(Blocked, match="may already be public"):
        live.retry(n, "me")
    live.resolve(n, True, "me")
    assert live.store.action(n)["status"] == "done"


def test_budget_changed_by_hand_on_meta_is_noticed(live, store):
    cid = add_campaign(store, "live")
    n = live.propose("set_budget", {"campaign_id": cid, "daily_budget": 120}, "x")
    live.server.budget = 30000
    a = live.approve(n, "me")
    assert a["status"] == "failed" and "Someone changed it" in a["reason"]
    assert store.campaign(cid, "live")["daily_budget"] == 100


def test_crash_while_sending_becomes_unknown(live, store):
    n = live.propose("create_ad", LIVE_AD, "ads")
    store.db.execute("UPDATE actions SET status='executing', updated=updated-3600")
    live.recover()
    assert store.action(n)["status"] == "unknown"


# --- AI
def says(text=None, call=None, args=None, finish="STOP"):
    part = {"text": text} if text else {"functionCall": {"name": call, "args": args or {}, "id": "1"}, "thoughtSignature": "sig"}
    return {"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": finish}],
            "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 100}}


class Script:
    """A pretend Gemini that plays back answers and keeps what it was sent."""
    def __init__(self, *replies):
        self.replies, self.sent = list(replies), []

    def __call__(self, method, url, headers, data):
        self.sent.append((url.split("/")[-1].split(":")[0], json.loads(data)))
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return copy.deepcopy(r)


def team(brand, cfg, store, acts, *replies):
    script = Script(*replies)
    return Agents(brand, cfg, store, Gemini(cfg, store, script, sleep=lambda s: None), acts), script


def test_the_example_from_the_doc(brand, cfg, store, acts):
    ad = {k: v for k, v in AD.items()} | {"type": "create_ad"}
    agents, script = team(brand, cfg, store, acts,
                          says(call="delegate", args={"specialist": "ads", "job": "Make one ad for CH01"}),
                          says(call="unit_economics", args={"sku": "CH01"}),
                          says(call="propose_action", args=ad), says("Queued."), says("One ad waits for you."))
    run_id, answer = agents.ask("Make one ad for CH01.")
    assert answer == "One ad waits for you."
    assert store.one("SELECT * FROM actions")["run_id"] == run_id
    result = script.sent[2][1]["contents"][-1]["parts"][0]["functionResponse"]
    assert result["id"] == "1" and result["response"]["max_ad_cost_per_order"] == 626.11
    assert script.sent[2][1]["contents"][-2]["parts"][0]["thoughtSignature"] == "sig"


def test_roles_cannot_step_outside_their_tools(brand, cfg, store, acts):
    agents, _ = team(brand, cfg, store, acts)
    assert "may not use" in agents.use_tool("strategist", "propose_action", {"type": "create_ad"}, None)["error"]
    assert "may not propose" in agents.use_tool("social", "propose_action", {"type": "create_ad"}, None)["error"]
    assert "must be" in agents.use_tool("ads", "unit_economics", {"sku": 5}, None)["error"]
    assert all(t in TOOLS and hasattr(Agents, "_" + t) for r in ROLES.values() for t in r["tools"])


def test_loop_always_stops(brand, cfg, store, acts):
    cfg["max_turns"] = 3
    agents, script = team(brand, cfg, store, acts, *[says(call="review_ads")] * 9)
    assert "too many steps" in agents.ask("x", "cost_optimiser")[1]
    assert len(script.sent) == 3
    cfg["max_turns"], cfg["max_run_tokens"] = 9, 2000
    assert "token limit" in agents.ask("x", "cost_optimiser")[1]


def test_backup_model_gets_plain_history(brand, cfg, store, acts):
    down = [Unclear("503")] * 3
    agents, script = team(brand, cfg, store, acts, says(call="review_ads"), *down, says("Done."))
    assert agents.ask("x", "cost_optimiser")[1] == "Done."
    model, body = script.sent[-1]
    assert model == cfg["tiers"]["cheap"][1]
    assert "functionCall" not in json.dumps(body["contents"]) and "thoughtSignature" not in json.dumps(body["contents"])
    assert "review_ads returned" in json.dumps(body["contents"])


def test_all_models_down_is_a_clear_message(brand, cfg, store, acts):
    agents, _ = team(brand, cfg, store, acts, *[Unclear("503")] * 6)
    assert agents.ask("x", "strategist")[1].startswith("Stopped early: No AI model answered")


def test_empty_answer_is_tried_again(brand, cfg, store, acts):
    agents, script = team(brand, cfg, store, acts, {"candidates": [{"finishReason": "STOP"}]}, says("Hi."))
    assert agents.ask("x", "strategist")[1] == "Hi."


def test_ai_cap_stops_before_the_call(brand, cfg, store, acts):
    cfg["llm_daily_cap_inr"] = 0.01
    agents, script = team(brand, cfg, store, acts, says("Hi."))
    assert "Daily AI cap" in agents.ask("x")[1]
    assert script.sent == []


def test_ai_cost_is_real_cost(cfg, store):
    ai = Gemini(cfg, store, Script(says("Hi."), Unclear("t"), Refused("no", 400)), sleep=lambda s: None)
    ai.chat("cheap", "s", [])
    assert store.llm_today() == pytest.approx((1000 * .10 + 100 * .40) / 1e6 * 95)
    before = store.llm_today()
    with pytest.raises(AIUnavailable):
        ai.chat("cheap", "s", [], start=1)
    assert store.llm_today() > before  # an unclear call is counted, a refused one is free


def test_one_call_ad_and_one_repair(brand, cfg, store, acts):
    bad, good = {"headline": "Only 3 left!", "primary_text": "x"}, {"headline": "Handmade", "primary_text": "₹1,499"}
    agents, script = team(brand, cfg, store, acts, says(json.dumps(bad)), says(json.dumps(good)))
    assert store.action(agents.make_ad("CH01", 200))["payload"]["headline"] == "Handmade"
    assert "false scarcity" in json.dumps(script.sent[1][1]["contents"])


def test_no_ai_money_spent_on_an_ad_that_cannot_run(brand, cfg, store, acts):
    agents, script = team(brand, cfg, store, acts)
    with pytest.raises(Blocked, match="Daily cap"):
        agents.make_ad("CH01", 900)
    assert script.sent == []


def test_rejection_reason_reaches_the_next_prompt(brand, cfg, store, acts):
    acts.reject(acts.propose("create_ad", AD, "ads"), "me", "Too formal")
    agents, script = team(brand, cfg, store, acts, says("ok"))
    agents.ask("x", "ads")
    assert "Too formal" in json.dumps(script.sent[0][1]["contents"])
    assert "Too formal" not in json.dumps(script.sent[0][1]["systemInstruction"])


def test_search_is_paid_for_once(cfg, store):
    ai = Gemini(cfg, store, Script(says("Answer")))
    assert ai.search("Kolhapuri prices") == ai.search("kolhapuri  PRICES")


# --- network and settings
def test_retry_only_when_it_can_help():
    for error, want in ((Refused("x", 400), 1), (Refused("x", 429), 3), (Unclear("x"), 3)):
        calls = []

        def fn():
            calls.append(1)
            raise error
        with pytest.raises(type(error)):
            net.retry(fn, sleep=lambda s: None)
        assert len(calls) == want


@pytest.mark.parametrize("change", [
    lambda b: b["shop"].update(rto_rate=20), lambda b: b["products"][0].update(price="1499"),
    lambda b: b["products"].append(b["products"][0]), lambda b: b.update(is_sample="no")])
def test_bad_settings_fail_at_start(brand, change):
    change(brand)
    with pytest.raises(config.ConfigError):
        config.validate_brand(brand)


def test_commands_end_to_end(store, tmp_path, capsys):
    for f in ("brand.json", "config.json", "ads.sample.csv"):
        (tmp_path / f).write_text((ROOT / f).read_text())
    for args in (["check"], ["economics"], ["import-ads", str(tmp_path / "ads.sample.csv")], ["daily"], ["queue"],
                 ["show", "1"], ["approve", "1"], ["reject", "2", "wait"], ["costs"], ["history"], ["drafts"]):
        assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "RAISE" in out and "PAUSE" in out and "CUT" in out and "nothing was sent to Meta" in out


# --- reading results, and Instagram
def test_sync_reads_orders_once_and_starts_cooldown(store, brand):
    def server(method, url, headers, data):
        if "insights" in url:
            return {"data": [{"spend": "2000.5", "actions": [{"action_type": "purchase", "value": "8"},
                                                             {"action_type": "omni_purchase", "value": "8"}]}]}
        return {"effective_status": "PAUSED"} if "effective_status" in url else {"daily_budget": "15000"}
    cid = add_campaign(store, "live")
    a = Actions(store, brand, "live", Meta("v26.0", server))
    assert a.sync() == 1
    c = store.campaign(cid, "live")
    assert (c["spend"], c["orders"], c["daily_budget"], c["status"]) == (2000.5, 8, 150, "paused")
    assert c["budget_changed"]


def test_instagram_waits_for_the_image_and_checks_its_host(live):
    post = {"channel": "instagram", "text": "Made by hand.", "sku": "CH01", "image_url": "https://evil.example/x.jpg"}
    with pytest.raises(Blocked, match="image_url"):
        live.propose("create_post", post, "social")
    n = live.propose("create_post", post | {"image_url": "https://shop.example.com/x.jpg"}, "social")
    a = live.approve(n, "me")  # the pretend server never says FINISHED
    assert a["status"] == "failed" and "media_publish" not in live.server.made


def test_requests_match_googles_schema():
    """Checked against the v1beta discovery document, revision 20261223."""
    kinds = {"OBJECT", "STRING", "NUMBER", "INTEGER"}
    for tool in TOOLS.values():
        if "parameters" in tool:
            assert tool["parameters"]["type"] == "OBJECT" and tool["parameters"]["properties"]
            assert {p["type"] for p in tool["parameters"]["properties"].values()} <= kinds
    models = json.loads((ROOT / "config.json").read_text())["models"].values()
    assert all(m["thinking"].get("thinkingLevel", "LOW") in ("MINIMAL", "LOW", "MEDIUM", "HIGH", "XHIGH")
               for m in models if "thinking" in m)
