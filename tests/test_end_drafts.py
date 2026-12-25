"""Drafts that end where FlowScout stopped: the last step is written, never performed."""
import ast
import json

import pytest

from flowscout import codegen
from flowscout.models import ElementCandidate, Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.shared_steps import split_flows
from flowscout.testcase_draft import add_end_drafts, build_drafts, render_markdown

SITE = "http://x.test"
PAGES = {"home": "/", "login": "/login", "next": "/login?next=%2Fa", "contact": "/contact", "pricing": "/pricing",
         "gen": "/generator"}


def meta(tag="button", type_="submit", kind="post", target="", in_form=True, text=""):
    return {"tag": tag, "type": type_, "formKind": kind, "formTarget": target, "inForm": in_form, "text": text,
            "role": "link" if tag == "a" else "button"}


def control(label, risk=Risk.MUTATING, choice=False, **m):
    return ElementCandidate(signature=label, norm_signature=label, label=label, is_choice=choice, risk=risk,
                            selector=json.dumps(meta(text=label, **m)))


def press(src, dst, label, outcome="ok", fields=(), choice=False, risk=Risk.SAFE, **m):
    return Transition(from_fp=src, to_fp=dst, action_label=f'Click "{label}"', action_norm_signature=label, risk=risk,
                      outcome=outcome, form_fields=list(fields), is_choice=choice,
                      replay_meta=json.dumps(meta(text=label, **m)))


def link(src, dst):
    return press(src, dst, f"go {dst}", tag="a", type_="", kind="", in_form=False)


def make_run(allow_mutating=False):
    post = "POST http://x.test/contact"
    controls = {
        "login": [control("Sign In"), control("Register"), control("Search", kind="get"),
                  control("Buy later", tag="a", type_="", kind="", in_form=False)],
        "next": [control("Sign In")],
        "contact": [control("Send", target=post), control("Payment", choice=True, type_="button", target=post)],
        "pricing": [control("3$ Coffee", type_="button", kind="loose"), control("Tip 5 €", type_="button", kind="loose")],
    }
    states = {fp: StateNode(fingerprint=fp, url_pattern=SITE + path, raw_url=SITE + path, title=fp,
                            candidates=controls.get(fp, [])) for fp, path in PAGES.items()}
    topic = lambda name: press("contact", "contact", name, outcome="no-effect", fields=["Your Name"], choice=True,  # noqa: E731
                               type_="button", kind="", target=post)
    ways = [[link("home", "login")], [link("home", "next")], [link("home", "pricing")],
            [link("home", "contact"), topic("Ideas")], [link("home", "contact"), topic("Website")],
            [link("home", "gen"), press("gen", "gen", "Create Plan", outcome="blocked", type_="button", kind="",
                                        in_form=False)]]
    flows = [Flow(id=i, transitions=steps, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="",
                  end_state_fp=steps[-1].to_fp) for i, steps in enumerate(ways, 1)]
    return RunResult(project="p", start_url=SITE + "/", config={"allow_mutating": allow_mutating}, states=states,
                     flows=flows)


def drafts(run):
    prefix, splits = split_flows(run.flows)
    cases = add_end_drafts(run, build_drafts(splits, run), prefix)
    return {c.title: c for c in cases if c.not_performed}, cases, prefix


def test_the_withheld_form_buttons_get_a_draft_and_nothing_else_does():
    ends, _, _ = drafts(make_run())
    titles = sorted(t.split(" on the ")[0] for t in ends)
    # not the form that only reads (method=get), not the link outside a form; the ?next= twin of Sign In is one draft
    assert titles == ["Create Plan", "Pay", "Register", "Send", "Sign In"]
    assert drafts(make_run(allow_mutating=True))[0].keys() == {t for t in ends if t.startswith("Create Plan")}


def test_the_last_step_is_written_as_not_performed_and_no_field_is_invented():
    ends, _, _ = drafts(make_run())
    sign_in = next(c for t, c in ends.items() if t.startswith("Sign In"))
    assert sign_in.steps[-1].startswith('Fill in the form and click "Sign In". **Not performed by FlowScout')
    assert len(sign_in.steps) == 2 and sign_in.test_data == [] and "no field names" in sign_in.notes[0]
    assert [t.action_norm_signature for t in sign_in.split.remainder] == ["go login"]      # nothing presses it
    assert "~" in sign_in.key


def test_the_choices_of_one_form_are_one_draft_and_keep_every_key():
    run = make_run()
    ends, cases, _ = drafts(run)
    send = next(c for t, c in ends.items() if t.startswith("Send"))
    assert [what for what, _ in send.choices] == ["Ideas", "Website"]
    assert all(key in send.keys for _, key in send.choices) and len(send.keys) == 3
    assert "one choice of the table below" in send.steps[-2] and "your name" in send.steps[-2]
    assert send.steps[-1].startswith('Click "Send".')
    assert "never chosen (withheld for safety): Payment." in " ".join(send.notes)
    others = [c for c in cases if not c.not_performed]
    assert not any(set(c.flow_ids) & {4, 5} for c in others)      # the two choice drafts moved into this one


def test_controls_with_an_amount_are_one_draft_with_a_table_and_a_warning():
    ends, cases, _ = drafts(make_run())
    pay = next(c for t, c in ends.items() if t.startswith("Pay"))
    assert [what for what, _ in pay.choices] == ["3$ Coffee", "Tip 5 €"]
    assert len({key for _, key in pay.choices}) == 2 and pay.notes == ["This may charge real money."]
    text = render_markdown(cases, make_run())
    assert "| 3$ Coffee | _(fill in)_ |" in text and "cannot be linked to a test case yet" in text


def test_a_blocked_press_says_it_was_pressed_and_is_not_pressed_again():
    ends, _, _ = drafts(make_run())
    plan = next(c for t, c in ends.items() if t.startswith("Create Plan"))
    assert plan.steps[-1].startswith('Click the "Create Plan" button. **Not performed by FlowScout')
    assert "FlowScout pressed it, the request was blocked: finish by hand on a test environment." in plan.notes
    assert [t.action_norm_signature for t in plan.split.remainder] == ["go gen"]


def test_a_form_button_that_was_pressed_gets_no_withheld_draft():
    run = make_run()
    run.flows.append(Flow(id=7, transitions=[link("home", "login"), press("login", "login", "Register", outcome="blocked")],
                          status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", end_state_fp="login"))
    _, cases, _ = drafts(run)
    register = [c for c in cases if c.not_performed and c.title.startswith("Register")]
    assert len(register) == 1 and any("request was blocked" in n for n in register[0].notes)


def test_the_generated_test_is_skipped_and_never_presses(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run = make_run()
    summary = codegen.generate(run, run.testable_flows(), tmp_path / "out")
    source = (tmp_path / "out" / "test_flowscout_drafts.py").read_text(encoding="utf-8")
    ast.parse(source)
    assert summary["not_performed"] == 5 and source.count("@pytest.mark.skip(") == 5 and "import pytest" in source
    for label in ("Sign In", "Register", "Send", "Create Plan"):
        clicks = [line for line in source.splitlines() if ".click()" in line and f'"{label}"' in line]
        assert clicks == [], label
    codegen.generate(run, run.testable_flows(), tmp_path / "approved", end_drafts=False)
    assert "not performed" not in (tmp_path / "approved" / "drafts.md").read_text(encoding="utf-8")
