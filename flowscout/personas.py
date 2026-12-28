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
