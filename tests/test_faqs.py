"""FAQ drafts, the clinic's approval, and what may leave this repo."""
import json

import pytest
import yaml

from seo import faqs, store

CFG = yaml.safe_load(open("config.yaml"))
URL = "https://shambhavewellness.org/service/aba-therapy"
A = "ABA is a structured approach that works on communication and daily skills, planned for each child with the parents."
ROWS = [{"q": f"What is part {i} of ABA?", "a": A} for i in range(4)]


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA", tmp_path)
    return tmp_path


class FakeAI:
    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def ask(self, purpose, model, system, user, **kw):
        self.prompts.append(user)
        return self.reply, None


def _audit():
    return {"sites": [{"site": "wellness", "pages": [{"url": URL, "title": "ABA", "h1": ["ABA"], "text_sample": "t"}],
                       "issues": [{"rule": "faq_schema_missing", "url": URL}]}]}


def test_checks():
    assert faqs.check_faq("What is ABA?", A) == []
    assert faqs.check_faq("What is ABA", A)
    assert faqs.check_faq("What is ABA?", A + " It is the best.")
    assert faqs.check_faq("What is ABA?", A + " It cures anxiety.")
    assert faqs.check_faq("What is ABA?", A + " Sessions cost Rs. 4000.")
    assert faqs.check_faq("What is ABA?", A + " Sessions last [confirm with clinic].")


def test_unknown_facts_become_questions_for_the_clinic():
    good, ask, held = faqs.clean_set([{"q": "What is ABA?", "a": A + " Each session lasts [confirm with clinic]."}])
    assert good == [{"q": "What is ABA?", "a": A}] and not held
    assert ask == ["What is ABA? Each session lasts ____."]


def test_only_approved_faqs_are_exported(data):
    d = {}
    assert faqs.add_draft(d, URL, ROWS, "2026-12-15", "t")[0]
    assert faqs.export(d) == {} and faqs.waiting(d) == [URL]
    with pytest.raises(ValueError):
        faqs.approve(d, URL, " ", "2026-12-16")
    faqs.approve(d, URL, "Clinic contact", "2026-12-16")
    out = faqs.export(d)
    assert len(out["shambhavewellness.org"]["/service/aba-therapy"]) == 4 and "Clinic contact" not in json.dumps(out)
    assert not faqs.add_draft(d, URL, ROWS[:3], "2026-12-17", "t")[0]           # approved text is never overwritten
    d["shambhavewellness.org"]["/service/aba-therapy"]["faqs"][0]["a"] += " We guarantee results."
    assert len(faqs.export(d)["shambhavewellness.org"]["/service/aba-therapy"]) == 3


def test_daily_drafting_once_and_again_for_a_missed_question(data):
    ai = FakeAI(json.dumps([{"url": URL, "faqs": ROWS}, {"url": "https://other.test/x", "faqs": ROWS}]))
    assert faqs.draft_faqs(CFG, _audit(), "2026-12-16", ai)["drafted"] == [URL]
    assert list(faqs.load()) == ["shambhavewellness.org"]                        # pages not asked for are ignored
    assert faqs.draft_faqs(CFG, _audit(), "2026-12-17", ai)["drafted"] == []
    store.write_json(faqs.TARGETS, {"/service/aba-therapy": ["aba therapist in Gurgaon"]})
    assert faqs.draft_faqs(CFG, _audit(), "2026-12-18", ai)["drafted"] == [URL]
    assert "aba therapist in Gurgaon" in ai.prompts[-1] and len(ai.prompts) == 2
    assert faqs.draft_faqs(CFG, _audit(), "2026-12-19", ai)["drafted"] == []


def test_ai_off_or_broken_reply(data):
    for reply in (None, "sorry", "[1, 2]"):
        assert faqs.draft_faqs(CFG, _audit(), "2026-12-16", FakeAI(reply))["drafted"] == []
