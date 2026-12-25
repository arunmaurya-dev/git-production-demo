"""Sends approved work to Facebook and Instagram. Only actions.py calls this, after approval."""
import base64
import json
import os
import time
from urllib.parse import urlencode

from . import net
from .net import Refused, Unclear

NEEDED = ("META_TOKEN", "META_AD_ACCOUNT_ID", "META_PAGE_ID", "META_PIXEL_ID")


def missing_settings(kind=None, channel=None):
    names = list(NEEDED) if kind != "create_post" else ["META_TOKEN", "META_PAGE_ID"]
    if channel == "instagram":
        names.append("META_IG_USER_ID")
    return [n for n in names if not os.environ.get(n)]


class Meta:
    def __init__(self, version, send=net.send, sleep=time.sleep):
        self.base = f"https://graph.facebook.com/{version}/"
        self.send, self.sleep = send, sleep
        self.token = os.environ.get("META_TOKEN", "")
        self.account = "act_" + os.environ.get("META_AD_ACCOUNT_ID", "").removeprefix("act_")

    def get(self, path, **params):
        return net.retry(lambda: self.send("GET", self.base + path + "?" + self._form(params),
                                           self._auth(), None), sleep=self.sleep)

    def post(self, path, token=None, **params):
        """One try only. Repeating a create could make two."""
        try:
            return self.send("POST", self.base + path, self._auth(token), self._form(params).encode())
        except Refused as e:
            err = e.body.get("error") if isinstance(e.body, dict) else None
            if isinstance(err, dict) and (err.get("is_transient") or err.get("code") in (1, 2)):
                raise Unclear(str(e)) from e
            raise

    def harmless_post(self, path, **params):
        """For steps nobody sees and nothing charges for: an unclear result can simply be tried again."""
        try:
            return self.post(path, **params)
        except Unclear as e:
            raise Refused(f"{e} (safe to retry)") from e

    def _auth(self, token=None):
        return {"Authorization": f"Bearer {token or self.token}"}

    @staticmethod
    def _form(params):
        return urlencode({k: json.dumps(v) if isinstance(v, (dict, list, bool)) else v for k, v in params.items()})

    def _find(self, edge, name):
        """Looks for something an earlier, unclear try may have created."""
        rows = self.get(f"{self.account}/{edge}", fields="id,name", limit=50,
                        filtering=[{"field": "name", "operator": "CONTAIN", "value": name}])["data"]
        return next((r["id"] for r in rows if r["name"] == name), None)

    # --- actions. `progress` holds finished steps; `save` stores it after each one.
    def create_ad(self, action, brand, progress, save, image):
        p = action["payload"]
        product = next(x for x in brand["products"] if x["sku"] == p["sku"])
        name = campaign_name(action["id"], p["sku"])
        link = brand["shop"]["url"].rstrip("/") + product["path"]

        def step(key, make, edge=None):
            if key in progress:
                return progress[key]
            found = self._find(edge, name) if edge and progress.get("tried") == key else None
            if not found:
                progress["tried"] = key
                save(progress)
                found = make()
            progress[key] = found
            save(progress)
            return found

        def upload():
            images = self.harmless_post(f"{self.account}/adimages", bytes=base64.b64encode(image).decode())["images"]
            return next(iter(images.values()))["hash"]

        image_hash = step("image_hash", upload)
        campaign = step("campaign_id", lambda: self.post(
            f"{self.account}/campaigns", name=name, objective="OUTCOME_SALES", status="PAUSED",
            special_ad_categories=[], is_adset_budget_sharing_enabled=False)["id"], "campaigns")
        # The campaign is paused, so nothing under it can spend. One switch in Ads Manager starts it.
        adset = step("adset_id", lambda: self.post(
            f"{self.account}/adsets", name=name, campaign_id=campaign, status="ACTIVE",
            daily_budget=int(round(p["daily_budget"] * 100)), billing_event="IMPRESSIONS",
            optimization_goal="OFFSITE_CONVERSIONS", bid_strategy="LOWEST_COST_WITHOUT_CAP",
            promoted_object={"pixel_id": os.environ["META_PIXEL_ID"], "custom_event_type": "PURCHASE"},
            targeting={"geo_locations": {"countries": ["IN"]}, "age_min": 18,
                       "targeting_automation": {"advantage_audience": 0}})["id"], "adsets")
        creative = step("creative_id", lambda: self.harmless_post(
            f"{self.account}/adcreatives", name=name, object_story_spec={
                "page_id": os.environ["META_PAGE_ID"],
                "link_data": {"link": link, "message": p["primary_text"], "name": p["headline"],
                              "image_hash": image_hash,
                              "call_to_action": {"type": "SHOP_NOW", "value": {"link": link}}}})["id"])
        step("ad_id", lambda: self.post(f"{self.account}/ads", name=name, adset_id=adset, status="ACTIVE",
                                        creative={"creative_id": creative})["id"], "ads")

    def create_post(self, action, brand, progress, save):
        p = action["payload"]
        if p["channel"] == "facebook":
            page = os.environ["META_PAGE_ID"]
            token = self.get(page, fields="access_token")["access_token"]
            progress["post_id"] = self.post(f"{page}/feed", token=token, message=p["text"])["id"]
            return save(progress)
        ig = os.environ["META_IG_USER_ID"]
        # A container is invisible until published and expires in a day, so always make a new one.
        container = self.harmless_post(f"{ig}/media", image_url=p["image_url"], caption=p["text"])["id"]
        for _ in range(10):
            state = self.get(container, fields="status_code").get("status_code")
            if state == "FINISHED":
                break
            if state in ("ERROR", "EXPIRED"):
                raise Refused(f"Instagram could not process the image ({state}).")
            self.sleep(3)
        else:
            raise Refused("Instagram is still processing the image. Nothing was published; retry later.")
        progress["post_id"] = self.post(f"{ig}/media_publish", creation_id=container)["id"]
        save(progress)

    def set_budget(self, campaign, new, old):
        """Sets an exact amount, so repeating it is safe."""
        actual = int(self.get(campaign["meta_adset_id"], fields="daily_budget").get("daily_budget") or 0) / 100
        if actual not in (old, new):
            raise Refused(f"The budget on Meta is ₹{actual:g}, not ₹{old:g}. Someone changed it. Run sync first.")
        self.post(campaign["meta_adset_id"], daily_budget=int(round(new * 100)))

    def pause(self, campaign):
        self.post(campaign["meta_campaign_id"], status="PAUSED")

    def read_campaign(self, campaign):
        """Last 7 full days, plus the current status and budget."""
        cid = campaign["meta_campaign_id"]
        status = self.get(cid, fields="effective_status")["effective_status"]
        rows = self.get(f"{cid}/insights", fields="spend,actions", date_preset="last_7d")["data"]
        row = rows[0] if rows else {}
        counts = {a["action_type"]: a["value"] for a in row.get("actions", [])}
        # These overlap, so take one and never add them.
        orders = next((counts[k] for k in ("omni_purchase", "purchase", "offsite_conversion.fb_pixel_purchase")
                       if k in counts), 0)
        out = {"status": status, "spend": float(row.get("spend", 0)), "orders": int(float(orders)), "budget": None}
        if campaign["meta_adset_id"]:
            budget = self.get(campaign["meta_adset_id"], fields="daily_budget").get("daily_budget")
            out["budget"] = int(budget) / 100 if budget else None
        return out


def campaign_name(action_id, sku):
    return f"{sku} [ecom-{action_id}]"
