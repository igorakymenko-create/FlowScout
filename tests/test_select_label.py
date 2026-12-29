"""A list's <label> is recorded for a reader and changes no key: the page with and without labels crawls alike."""
import json

from flowscout.crawler import crawl
from flowscout.identity import flow_identity

from tests.test_second_pass import _Site, chromium, site  # noqa: F401  (fixtures)

OPTIONS = '<option>One</option><option>Two</option>'
LABELLED = (f'<label for="qty">How many <b>items</b></label><select id="qty">{OPTIONS}</select>'
            f'<label>Currency <select name="currency">{OPTIONS}</select></label>')
BARE = f'<span>How many <b>items</b></span><select id="qty">{OPTIONS}</select>' \
       f'<div>Currency <select name="currency">{OPTIONS}</select></div>'


def _run(site, page):
    _Site.pages = {"/": page}
    return crawl({"project": "p", "start_url": site, "allowed_domains": ["127.0.0.1"],
                  "limits": {"max_depth": 2, "max_states": 10, "max_flows": 20}})


def _metas(run):
    return {(m.get("id") or m.get("selectName")): m["selectLabel"]
            for s in run.states.values() for c in s.candidates if (m := json.loads(c.selector)).get("tag") == "select"}


def _keys(run):
    return (sorted(run.states), sorted(c.norm_signature for s in run.states.values() for c in s.candidates),
            sorted((t.action_label, t.action_norm_signature) for f in run.flows for t in f.transitions),
            sorted(flow_identity(f, run.states) for f in run.flows))


def test_the_label_is_recorded_without_the_options_and_moves_no_key(site):
    with_label, without = _run(site, LABELLED), _run(site, BARE)
    assert _metas(with_label) == {"qty": "How many items", "currency": "Currency"}
    assert _metas(without) == {"qty": "", "currency": ""}
    assert _keys(with_label) == _keys(without) and _keys(with_label)[3]
