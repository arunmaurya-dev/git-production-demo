"""HTTP that tells 'it did not happen' apart from 'we do not know if it happened'."""
import json
import random
import time
import urllib.error
import urllib.request


class Refused(Exception):
    """The server answered and did not do it."""
    def __init__(self, message, status=0, body=None, retry_after=None):
        super().__init__(message)
        self.status, self.body, self.retry_after = status, body or {}, retry_after


class Unclear(Exception):
    """Timeout, dropped connection or server error. It may have happened."""


def send(method, url, headers=None, data=None, timeout=60):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        err = body.get("error") if isinstance(body, dict) else None
        message = (err.get("message") if isinstance(err, dict) else None) or f"HTTP {e.code}"
        if e.code >= 500:
            raise Unclear(f"HTTP {e.code}: {message}") from e
        after = e.headers.get("Retry-After", "")
        raise Refused(message, e.code, body, int(after) if after.isdigit() else None) from e
    except OSError as e:  # URLError, timeouts, resets
        raise Unclear(f"No answer: {e}") from e
    try:
        return json.loads(raw)
    except ValueError as e:
        raise Unclear("The answer was not JSON.") from e


def retry(fn, tries=3, base=1.0, sleep=time.sleep):
    """Only for calls that are safe to repeat."""
    for n in range(tries):
        try:
            return fn()
        except (Refused, Unclear) as e:
            if n == tries - 1 or (isinstance(e, Refused) and e.status != 429):
                raise
            sleep(min(getattr(e, "retry_after", None) or base * 2 ** n + random.random(), 30))
