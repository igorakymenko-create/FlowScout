"""The chat model that groups what a user can do into scenarios and places test cases on them. It cites ids only;
what a row says about evidence comes from the run (scenarios.py). Off unless the config says so, with the user's key:

  "scenarios": {"enabled": true, "provider": "gemini"}            (optional: "model", "api_key_env")

A view: nothing in the crawler reads it."""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

# provider -> (default model, the key's environment variable)
PROVIDERS = {"gemini": ("gemini-4-hydrogen", "GEMINI_API_KEY")}

GROUP = """You get ACTIONS a user can take in a web application that change something or produce a file, found by exploring
the site, and a team's test cases (any language). Write every text for a tester who knows the site but has never heard of
the tool that explored it: never use the words action, run, state, crawl or flow.

1. Group the actions into SCENARIOS as a tester would name them: a user's purpose. The fields, choices and steps of one
   wizard or one form are ONE scenario. Every action belongs to exactly one scenario. Name the purpose, not a button.
   An action marked "needs_sign_in" is ALWAYS its own scenario, never part of another: name it by what the user would get.
2. Put EVERY test case in exactly one place:
   - on a scenario, with a role: "test" (performs the scenario or its first part), "check" (verifies the result of the
     scenario), "way_in" (only brings the user to it by another route, without performing it);
   - or in "content_only": it only opens pages and looks at what they show;
   - or in "unseen": it is about parts of the site that the actions and pages given do not contain.
   Opening a page is not a test of anything.
For a "test" case that covers only the first part of the scenario give "up_to": a few words for the last thing it does
("the shipping data"), else "".
For each scenario give:
 "no_expected_result": ids of its "test" cases whose text never says what should be seen or verified at the end;
 "missing_step": a step that the scenario cannot be completed without and that no "test" case does, else "". A value the
   case does not name, a preselected value, an optional step or field, and wrong input are NOT missing steps;
 "named": ids of the actions whose value one of its test cases names;
 "last_action": the action that completes it;
 "suggested_check": what a tester should verify after the last action, one sentence.
Cite only given ids. Invent nothing. Answer JSON only:
{"scenarios":[{"name":"","actions":["A1"],"last_action":"A1","cases":[{"id":"X-1","role":"test","up_to":""}],
"no_expected_result":[],"missing_step":"","named":[],"suggested_check":""}],
"content_only":[{"id":"","reason":""}],"unseen":[{"id":"","reason":""}]}
"""
SECOND = """You read again, for a tester, how test cases were matched to the things a user can do in a web application.
You get ROWS (each: what a user can do, the recorded presses and forms of it) and CASES (test cases, any language).
For EVERY row, list EVERY case that has anything to do with it, with its role: "test" (performs it or its first part),
"check" (verifies its result), "way_in" (only brings the user to it). Give a quote copied exactly from that case.
A row no case is about gets an empty list. Cite only given ids. Answer JSON only:
{"rows":[{"row":"R1","cases":[{"id":"X-1","role":"test","quote":""}]}]}
"""


class Unavailable(Exception):
    """The configured model cannot answer now; the message says why. Another model is never tried instead."""


class DailyLimit(Unavailable):
    """The day's requests are used up: not waited for, not retried."""


class Settings:
    def __init__(self, provider: str, model: str, key_env: str):
        self.provider, self.model, self.key_env = provider, model, key_env

    @property
    def key(self) -> str:
        return os.environ.get(self.key_env, "")


def settings(config: dict) -> Settings | None:
    """None when the config does not switch the model on. ValueError for one that cannot be used."""
    given = config.get("scenarios") or {}
    if not isinstance(given, dict):
        raise ValueError('"scenarios" must be an object, for example {"enabled": true, "provider": "gemini"}')
    if not given.get("enabled"):
        return None
    provider = given.get("provider")
    if provider not in PROVIDERS:
        raise ValueError(f'"scenarios.provider" must be one of {", ".join(sorted(PROVIDERS))}, got {provider!r}')
    model, key_env = PROVIDERS[provider]
    return Settings(provider, given.get("model") or model, given.get("api_key_env") or key_env)


def request(s: Settings, text: str) -> tuple[str, dict]:
    """(address, body) of one question. No key in either."""
    body = {"contents": [{"parts": [{"text": text}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
    return f"https://generativelanguage.googleapis.com/v1beta/models/{s.model}:generateContent", body


def _post(url: str, body: bytes, headers: dict, sleep=time.sleep, opener=urllib.request.urlopen) -> dict:
    """The reply, after a few tries while the service is busy: each try may count against the day's requests."""
    for attempt in range(1, 4):
        try:
            with opener(urllib.request.Request(url, data=body, headers=headers), timeout=900) as reply:
                return json.loads(reply.read())
        except urllib.error.HTTPError as exc:
            said = exc.read().decode("utf-8", "replace")
            short = said[:300].replace("\n", " ")
            if exc.code == 429 and "PerDay" in said:
                raise DailyLimit("the model's daily limit is reached") from None
            if exc.code == 404:
                raise Unavailable(f"the model is not there (HTTP 404; retired, or its name is wrong): {short}") from None
            if exc.code not in (429, 500, 502, 503, 529) or attempt == 3:
                raise Unavailable(f"the model did not answer (HTTP {exc.code}): {short}") from None
        except (TimeoutError, ConnectionError, urllib.error.URLError) as exc:
            if attempt == 3:
                raise Unavailable(f"the model could not be reached: {exc}") from None
        sleep(60 * attempt)


def ask(s: Settings, text: str, cache: Path, **transport) -> tuple[dict, str]:
    """(the parsed answer, the model that gave it). A question already answered is not asked again."""
    saved = cache / (hashlib.sha256(f"{s.provider}\n{s.model}\n{text}".encode("utf-8")).hexdigest()[:24] + ".json")
    if saved.exists():
        kept = json.loads(saved.read_text(encoding="utf-8"))
        return kept["answer"], kept["answered"]
    if not s.key:
        raise Unavailable(f"{s.key_env} is not set")
    url, body = request(s, text)
    reply = _post(url, json.dumps(body).encode("utf-8"),
                  {"Content-Type": "application/json", "x-goog-api-key": s.key}, **transport)
    try:
        answer = json.loads("".join(p.get("text", "") for p in reply["candidates"][0]["content"]["parts"]
                                    if not p.get("thought")))
        if not isinstance(answer, dict):
            raise ValueError
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise Unavailable(f"the model's answer is not the asked JSON ({type(exc).__name__})") from None
    answered = reply.get("modelVersion") or "a model that did not name itself"
    cache.mkdir(parents=True, exist_ok=True)
    saved.write_text(json.dumps({"answered": answered, "answer": answer}, ensure_ascii=False), encoding="utf-8")
    return answer, answered
