# Ecom marketing agent

Runs Meta ads and posts for a small Indian D2C shop without wasting ad money.

**The AI writes and suggests. Python calculates and checks. You decide.**

## The problem it solves

A ₹1,499 chappal with 20% refused COD parcels (RTO) can pay at most **₹626** in ads per order. Ads Manager does not
know about refused parcels, so it calls a ₹700 order a success. This tool judges every ad against the real number.

## Start

Python 3.10+, nothing to install.

```bash
python run.py economics                                  # the money maths
python run.py import-ads ads.sample.csv                  # results from the last 7 days
python run.py daily                                      # judge every ad, queue the decisions
python run.py queue
python run.py approve 1                                  # dry run: nothing is sent
```

These need no AI key. For the AI, copy `.env.example` to `.env`, fill it in, then `set -a; . ./.env; set +a`:

```bash
python run.py ad CH01 --budget 200                       # one ad, normally one AI call
python run.py ask "Plan next week for CH01"              # the manager picks a specialist
python run.py ask --role social "Post on leather care"   # skip the manager, save calls
```

## How it is built

| File | Its one job |
| --- | --- |
| `brand.json` | Products, costs, true facts, limits |
| `ecom/economics.py` | Money maths and ad decisions |
| `ecom/guardrails.py` | Blocks false claims, wrong prices, overspending |
| `ecom/actions.py` | The approval gate |
| `ecom/agents.py` | Manager, 7 specialists, the loop |
| `ecom/gemini.py` | AI calls: retries, backup model, daily cap |
| `ecom/meta.py` | Sends approved work to Meta |
| `ecom/store.py` | Queue, budgets, AI spend, history (SQLite) |
| `config.json` | AI models, prices, caps |

## What stops a costly mistake

| Risk | What stops it |
| --- | --- |
| Overspending | ₹500/day cap, checked when queued and again, under a lock, when approved |
| AI raises a budget on a hunch | Raises need fresh results under target, max +20%, once per 72h |
| Meta times out while creating an ad | Marked `unknown`, money stays reserved, `retry` looks on Meta before creating |
| A post goes out twice | An unclear post is never re-sent; you look, then `resolve` |
| A new campaign spends at once | Always created paused |
| Going live with sample numbers | Live mode refuses while `is_sample` is true |
| False claims or old prices | Claims need a fact in `brand.json`; checked again at approval |
| AI bill runs away | The worst case is booked before each call, against ₹50/day |
| Gemini is down | Backup model; `economics`, `daily` and approvals need no AI |
| "Who did this?" | `history`: append-only, every tool call and approval |

## Where AI money is saved

- `daily` makes **no** AI calls. It is rules, so it is code.
- `ad` normally makes one call. The agent loop needs about five for the same ad.
- Budget and image are checked before paying for text.
- Cheap model for routing and cost work, better model only for writing.
- Google searches are cached for 72 hours.
- Your reasons for rejecting work go into the next prompt, so mistakes are not paid for twice.
- `costs` shows spend per role and how much of its work you approved.

## Going live

1. Put real costs, facts and your **measured** RTO rate in `brand.json`. Set `is_sample` to `false`.
2. Fill the `META_*` values. The token needs `ads_management`, `ads_read`, `pages_manage_posts`,
   `pages_read_engagement`, and for Instagram `instagram_basic` and `instagram_content_publish`.
3. Set an **account spending limit in Ads Manager**. The cap here only knows campaigns created or imported here, and
   Meta may spend above a daily budget on some days.
4. `ECOM_MODE=live python run.py check`, then approve **one** ad and inspect it in Ads Manager before switching it on.
5. Schedule: `15 9 * * * docker run --rm --env-file /srv/shop1/.env -v /srv/shop1:/shop ecom daily --sync`

The Docker image is untested. The shop folder must be writable by its user (`chown 1000 /srv/shop1`).

Many shops: one `ECOM_HOME` folder each, so data, caps and history never mix.

## Limits to know

- **No real ad or AI answer has been produced yet.** Tests use pretend servers. Gemini request fields were checked
  against Google's published v1beta schema; Meta fields were not. Step 4 is the real test.
- AI prices in `config.json` came from secondary sources on 2026-12-25. Confirm them, and `usd_inr`.
- `gemini-2.5-flash-image` is reported to shut down on 2027-03-15. Change `image_model` before then.
- Phrase checks catch known false claims, not new ones. Read everything before approving.
- Orders are what Meta reports. Compare them with your store's orders.
- The thresholds in `judge_ad` are starting rules. Tune them with your own data.

## Tests

`pip install pytest && python -m pytest`
