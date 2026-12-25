"""Loads and validates settings. A wrong number here makes every decision wrong, so fail at start."""
import json
import os
from pathlib import Path


class ConfigError(Exception):
    pass


def home():
    """One folder per shop: brand.json, config.json, ecom.db."""
    return Path(os.environ.get("ECOM_HOME", Path(__file__).resolve().parent.parent))


def mode():
    m = os.environ.get("ECOM_MODE", "dry_run")
    if m not in ("dry_run", "live"):
        raise ConfigError("ECOM_MODE must be dry_run or live.")
    return m


def _number(obj, key, where, low=0.0, high=float("inf")):
    v = obj.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not low <= v <= high:
        raise ConfigError(f"{where}.{key} must be a number from {low:g} to {high:g}, got {v!r}.")


def validate_brand(b):
    if not isinstance(b.get("is_sample"), bool):
        raise ConfigError("is_sample must be true or false.")
    for key in ("gst_rate", "payment_fee_rate", "rto_rate", "target_margin_rate"):
        _number(b["shop"], key, "shop", 0, 1)
    for key in ("daily_ad_cap", "min_daily_budget", "cooldown_hours", "metrics_max_age_hours", "approval_expiry_hours"):
        _number(b["limits"], key, "limits")
    _number(b["limits"], "max_raise_rate", "limits", 0, 1)
    skus = [p["sku"] for p in b["products"]]
    if not skus or len(set(skus)) != len(skus):
        raise ConfigError("products must be non-empty with unique SKUs.")
    for p in b["products"]:
        _number(p, "price", p["sku"], 1)
        for key in ("product_cost", "packing", "shipping", "return_shipping"):
            _number(p, key, p["sku"])
        if not isinstance(p.get("facts"), list) or not str(p.get("path", "")).startswith("/"):
            raise ConfigError(f"{p['sku']} needs a facts list and a path starting with /.")
    return b


def _load(name):
    try:
        return json.loads((home() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"Cannot read {home() / name}: {e}") from e


def load_brand():
    try:
        return validate_brand(_load("brand.json"))
    except (KeyError, TypeError) as e:
        raise ConfigError(f"brand.json is missing or has a wrong {e}.") from e


def load_config():
    c = _load("config.json")
    try:
        for key in ("usd_inr", "llm_daily_cap_inr", "max_turns", "max_run_tokens", "max_output_tokens"):
            _number(c, key, "config", 1)
        used = {m for tier in c["tiers"].values() for m in tier} | {c["search_model"], c["image_model"]}
        for m in used:
            if m not in c["models"]:
                raise ConfigError(f"config.json has no price for {m}, so its spend cannot be capped.")
            for key in ("input", "output"):
                _number(c["models"][m], key, m)
    except KeyError as e:
        raise ConfigError(f"config.json is missing {e}.") from e
    return c
