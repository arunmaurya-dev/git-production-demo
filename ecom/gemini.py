"""All Gemini calls: retries, a backup model, and a hard daily rupee cap."""
import base64
import json
import os
import time

from . import net
from .net import Refused, Unclear
from .store import CapReached

URL = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent"


class AIUnavailable(Exception):
    """No model gave a usable answer. Money maths, daily checks and approvals still work."""


def flatten(contents):
    """Turns tool turns into plain text. A backup model cannot accept another model's signed tool calls."""
    out = []
    for turn in contents:
        parts = []
        for p in turn["parts"]:
            if "functionCall" in p:
                call = p["functionCall"]
                parts.append({"text": f"[asked for {call['name']} with {json.dumps(call.get('args', {}), ensure_ascii=False)}]"})
            elif "functionResponse" in p:
                r = p["functionResponse"]
                parts.append({"text": f"[{r['name']} returned {json.dumps(r['response'], ensure_ascii=False)}]"})
            elif "text" in p and not p.get("thought"):
                parts.append({"text": p["text"]})
        if parts:
            out.append({"role": turn["role"], "parts": parts})
    return out


class Gemini:
    def __init__(self, cfg, store, send=net.send, sleep=time.sleep):
        self.cfg, self.store, self.send, self.sleep = cfg, store, send, sleep

    def cost(self, model, tokens_in, tokens_out, fee=0.0):
        m = self.cfg["models"][model]
        return ((tokens_in * m["input"] + tokens_out * m["output"]) / 1e6 + fee) * self.cfg["usd_inr"]

    def _call(self, model, body, run_id, role, fee=0.0, most_in=None):
        """One paid call. The worst case is booked first and corrected to the real cost after."""
        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise AIUnavailable("GEMINI_API_KEY is not set.")
        data = json.dumps(body, ensure_ascii=False).encode()
        limit = body["generationConfig"]["maxOutputTokens"]
        # Counting bytes as tokens always overestimates text, so the cap cannot be passed by a bad guess.
        worst = self.cost(model, most_in or len(data), limit, fee)

        def once():
            call = self.store.reserve_llm(self.cfg["llm_daily_cap_inr"], worst, run_id, role, model)
            try:
                reply = self.send("POST", URL.format(model),
                                  {"Content-Type": "application/json", "x-goog-api-key": key}, data)
            except Refused as e:
                self.store.settle_llm(call, f"refused {e.status}", 0)
                raise
            except Unclear:
                self.store.settle_llm(call, "unclear", worst)  # it may be billed, so count it
                raise
            use = reply.get("usageMetadata", {})
            tin = use.get("promptTokenCount", 0) + use.get("toolUsePromptTokenCount", 0)
            tout = use.get("candidatesTokenCount", 0) + use.get("thoughtsTokenCount", 0)
            self.store.settle_llm(call, "ok", self.cost(model, tin, tout, fee) if use else worst, tin, tout)
            reply["_tokens"] = tin + tout
            return reply

        return net.retry(once, sleep=self.sleep)

    def chat(self, tier, system, contents, tools=None, run_id=None, role=None, start=0, schema=None):
        """Returns (parts, tokens, model_index, contents). Pass model_index back so a loop stays on one model."""
        models, why, tokens = self.cfg["tiers"][tier], "", 0
        for i in range(start, len(models)):
            model = models[i]
            body = {
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": contents,
                "generationConfig": {"maxOutputTokens": self.cfg["max_output_tokens"]},
            }
            if thinking := self.cfg["models"][model].get("thinking"):
                body["generationConfig"]["thinkingConfig"] = thinking
            if tools:
                body["tools"] = [{"functionDeclarations": tools}]
            if schema:
                body["generationConfig"] |= {"responseMimeType": "application/json", "responseJsonSchema": schema}
            for _ in range(2):  # an empty answer gets one more try
                try:
                    reply = self._call(model, body, run_id, role)
                except (Refused, Unclear) as e:
                    why = f"{model}: {e}"
                    break
                tokens += reply["_tokens"]
                candidate = (reply.get("candidates") or [{}])[0]
                parts = candidate.get("content", {}).get("parts") or []
                if any("functionCall" in p or (p.get("text") and not p.get("thought")) for p in parts):
                    if candidate.get("finishReason") != "MAX_TOKENS":
                        return parts, tokens, i, contents
                why = f"{model}: empty or cut-off answer ({candidate.get('finishReason', 'no reason given')})"
            contents = flatten(contents)
        raise AIUnavailable(f"No AI model answered. {why}")

    def search(self, query, run_id=None, role=None):
        """Google search. Cached, because the same question the same week is paid for once."""
        key = "search:" + " ".join(query.lower().split())
        if hit := self.store.cache_get(key, self.cfg["search_cache_hours"]):
            return json.loads(hit)
        body = {"contents": [{"role": "user", "parts": [{"text": query}]}], "tools": [{"googleSearch": {}}],
                "generationConfig": {"maxOutputTokens": 1024}}
        try:
            reply = self._call(self.cfg["search_model"], body, run_id, role, self.cfg["search_fee_usd"])
        except (Refused, Unclear) as e:
            raise AIUnavailable(f"Search failed: {e}") from e
        candidate = (reply.get("candidates") or [{}])[0]
        text = "".join(p.get("text", "") for p in candidate.get("content", {}).get("parts", []))
        chunks = candidate.get("groundingMetadata", {}).get("groundingChunks", [])
        out = {"answer": text, "sources": [c["web"].get("title") or c["web"].get("uri") for c in chunks if "web" in c]}
        if text:
            self.store.cache_set(key, json.dumps(out, ensure_ascii=False))
        return out

    def photo(self, image, instructions, run_id=None, role=None):
        """Re-stages a real product photo. It always starts from your photo, so the product stays the real one."""
        mime = "image/png" if image.startswith(b"\x89PNG") else "image/jpeg"
        body = {"contents": [{"role": "user", "parts": [
            {"inlineData": {"mimeType": mime, "data": base64.b64encode(image).decode()}},
            {"text": "Change only the background and lighting. Keep the product's shape, colour, material and "
                     "stitching exactly as they are. Add no text, logos or people. " + instructions}]}],
            "generationConfig": {"maxOutputTokens": 2048, "responseModalities": ["IMAGE"]}}
        try:
            reply = self._call(self.cfg["image_model"], body, run_id, role, self.cfg["image_fee_usd"],
                               most_in=10_000)  # images are billed per tile, not per byte
        except (Refused, Unclear) as e:
            raise AIUnavailable(f"Photo failed: {e}") from e
        for p in (reply.get("candidates") or [{}])[0].get("content", {}).get("parts", []):
            if "inlineData" in p:
                return base64.b64decode(p["inlineData"]["data"])
        raise AIUnavailable("The image model returned no image.")


__all__ = ["AIUnavailable", "CapReached", "Gemini", "flatten"]
