"""Who walks the site: the personas of a config, and the rule for one that has nothing to sign in with.

A named persona (an entry of `personas`) needs a value for each of its credentials, or has to be declared a guest
(`"guest": true`). Nobody's sign-in form is filled with made-up values unless the persona is a declared guest: an
empty password used to be typed over with "FlowScout!1", and the run looked like any other. A config with no
`personas` is one unnamed persona; it does not stop the run for having no credentials, but the sign-in rule holds
for it too (`"guest": true` at the top of the config declares it)."""

from __future__ import annotations

from . import redaction

NO_CREDENTIALS = "no credentials for this persona"


class Credentials(dict):
    """A persona's field values, and whether the persona is a declared guest."""

    def __init__(self, values: dict | None = None, guest: bool = False):
        super().__init__(values or {})
        self.guest = guest


class NoCredentials(Exception):
    """A sign-in form that was not sent: the persona has no value for `fields`."""

    def __init__(self, fields: list[str]):
        super().__init__(f"{NO_CREDENTIALS}: {', '.join(fields)}")
        self.fields = fields


def _entries(config: dict) -> list[dict]:
    return config.get("personas") or [{"name": "default", "credentials": config.get("credentials", {}),
                                       "guest": config.get("guest", False)}]


def of(config: dict) -> list[dict]:
    """[{"name", "credentials": Credentials, ...}] in the config's order."""
    return [{**p, "name": p.get("name", "default"),
             "credentials": Credentials(p.get("credentials"), p.get("guest") is True)} for p in _entries(config)]


def sign_in_pages(run) -> list[str]:
    """The states of the run that show a password field."""
    return sorted(fp for fp in run.states if (run.seen_facts.get(fp) or {}).get("passwords"))


def who(run) -> dict[str, str]:
    """{persona: who walked, for the report}: the name the user gave, never a login or a password. "Signed in" is said
    only where a sign-in form was sent and the page it led to asks for no password: a card number is a credential and
    signs nobody in."""
    return {person["name"]: _who(run, person) for person in of(run.config)}


def _who(run, person: dict) -> str:
    name, values = str(person["name"]), person["credentials"]
    if name == "default" or "${" in name:          # no name was given, or the name is one of the values
        name = ""
    signed = "Signed in as: " + name if name else "Signed in (the user was given no name)"
    named = f" as {name}" if name else ""
    if not values:
        saved = run.config.get("storage_state") and not values.guest
        return "Signed in with a saved session" if saved else "Guest (not signed in)"
    asks = any("pass" in str(key).lower() or "pwd" in str(key).lower() for key in values)
    if run.sign_in_pages is None:
        return f"Credentials given{named}; signing in was not recorded" if asks else "Guest (not signed in)"
    worked, refused, lost = _sign_ins(run, person["name"])
    if worked:
        return signed + (f". The sign-in form came back on path #{lost}: signed out, or the session was lost"
                         if lost else "")
    if refused:
        return f"Guest (not signed in): signing in{named} failed"
    return f"Guest (not signed in): no sign-in form was sent{named}" if asks else "Guest (not signed in)"


def _sign_ins(run, persona: str) -> tuple[bool, bool, int | None]:
    """(a sign-in worked, one was refused, the first path on which the form came back after it had worked)."""
    pages, worked, refused, lost = set(run.sign_in_pages or []), False, False, None
    for flow in run.flows:
        if flow.persona != persona:
            continue
        forms: set = set()                      # the sign-in forms this path got through
        for t in flow.transitions:
            if t.to_fp is None:
                continue
            if t.from_fp in pages and t.form_fields and not t.made_up_fields:
                if t.to_fp in pages:
                    refused = True
                else:
                    worked = True
                    forms.add(t.from_fp)
            elif t.to_fp in forms and lost is None:
                lost = flow.id
    return worked, refused, lost


def check(config: dict) -> None:
    """Raises redaction.ConfigError before a browser starts. `config`: with `${NAME}` already filled in."""
    named = bool(config.get("personas"))
    for person in _entries(config):
        name = person.get("name", "default")
        who = f'persona "{name}"' if named else "the config"
        guest = person.get("guest", False)
        values = person.get("credentials") or {}
        if not isinstance(guest, bool):
            raise redaction.ConfigError(f'{who}: "guest" must be true or false, not {guest!r}')
        if guest:
            if values:
                raise redaction.ConfigError(f'{who}: a guest has no credentials. Remove them, or remove "guest".')
        elif named:
            if not values:
                raise redaction.ConfigError(
                    f'{who}: no credentials. Give it values, or declare the persona a guest ("guest": true).')
            for key, value in values.items():
                if value is None or str(value) == "":
                    raise redaction.ConfigError(
                        f'{who}: "{key}" is empty. Give it a value, or declare the persona a guest.')
