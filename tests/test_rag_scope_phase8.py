from pathlib import Path

import pytest

from rag import retriever
from rag.vector_store import _document_scope

pytestmark = pytest.mark.no_db


def test_document_scope_from_filename():
    assert _document_scope(Path("academy_football_faq.md")) == "academy_football"
    assert _document_scope(Path("academy_boxing_faq.md")) == "academy_boxing"
    assert _document_scope(Path("academy_shared_trial_policy.md")) == "academy_shared"
    assert _document_scope(Path("05_faq_and_short_answers.md")) == "arena"


def test_scope_filter_by_bot_name():
    assert retriever._scope_filter("dopsy_bot") == {"scope": "arena"}
    assert retriever._scope_filter("dopsy_fs_school") == {
        "$or": [{"scope": "academy_football"}, {"scope": "academy_shared"}]
    }
    assert retriever._scope_filter("dopsy_boxing") == {
        "$or": [{"scope": "academy_boxing"}, {"scope": "academy_shared"}]
    }
    assert retriever._scope_filter("unknown") is None


def _write_docs(tmp_path):
    for name in (
        "academy_boxing_faq.md",
        "academy_shared_trial_policy.md",
        "academy_football_faq.md",
        "05_faq_and_short_answers.md",
    ):
        (tmp_path / name).write_text(f"content of {name}", encoding="utf-8")


def test_boxing_bot_gets_full_boxing_and_shared_docs(tmp_path, monkeypatch):
    _write_docs(tmp_path)
    monkeypatch.setattr(retriever.config, "DOCUMENTS_PATH", str(tmp_path))
    monkeypatch.setattr(
        retriever, "_load_store",
        lambda: (_ for _ in ()).throw(AssertionError("vector store must not be used")),
    )

    context = retriever.retrieve_context("сколько стоит?", bot_name="dopsy_boxing")

    assert "content of academy_boxing_faq.md" in context
    assert "content of academy_shared_trial_policy.md" in context
    assert "academy_football_faq.md" not in context
    assert "05_faq_and_short_answers.md" not in context


def test_arena_bot_still_uses_vector_search(tmp_path, monkeypatch):
    _write_docs(tmp_path)
    monkeypatch.setattr(retriever.config, "DOCUMENTS_PATH", str(tmp_path))
    calls = []

    class FakeStore:
        def similarity_search(self, query, k, filter):
            calls.append(filter)
            return []

    monkeypatch.setattr(retriever, "_load_store", lambda: FakeStore())

    assert retriever.retrieve_context("q", bot_name="dopsy_bot") == ""
    assert calls == [retriever._scope_filter("dopsy_bot")]


def test_football_bot_gets_full_football_and_shared_docs(tmp_path, monkeypatch):
    for name in ("academy_football_faq.md", "academy_shared_x.md",
                 "academy_football_voucher_y.md", "academy_boxing_z.md"):
        (tmp_path / name).write_text(f"content of {name}", encoding="utf-8")
    monkeypatch.setattr(retriever.config, "DOCUMENTS_PATH", str(tmp_path))
    monkeypatch.setattr(
        retriever, "_load_store",
        lambda: (_ for _ in ()).throw(AssertionError("vector store must not be used")),
    )

    context = retriever.retrieve_context("сколько стоит?", bot_name="dopsy_fs_school")

    assert "content of academy_football_faq.md" in context
    assert "content of academy_shared_x.md" in context
    assert "voucher" not in context
    assert "boxing" not in context


class _BrokenFilterStore:
    def __init__(self):
        self.calls = []

    def similarity_search(self, query, k, filter=None):
        self.calls.append(filter)
        if filter is not None:
            raise ValueError("filter not supported")
        return []


def test_academy_bot_never_falls_back_to_unscoped_search(monkeypatch):
    # Both academies read their docs in full today; the guard stays for a
    # bot that goes back to similarity search.
    monkeypatch.setattr(retriever, "_FULL_CONTEXT_PREFIXES", {})
    store = _BrokenFilterStore()
    monkeypatch.setattr(retriever, "_load_store", lambda: store)

    with pytest.raises(ValueError):
        retriever.retrieve_context("q", bot_name="dopsy_fs_school")
    assert store.calls == [retriever._scope_filter("dopsy_fs_school")]


def test_arena_bot_keeps_unscoped_fallback(monkeypatch):
    store = _BrokenFilterStore()
    monkeypatch.setattr(retriever, "_load_store", lambda: store)

    assert retriever.retrieve_context("q", bot_name="dopsy_bot") == ""
    assert store.calls == [retriever._scope_filter("dopsy_bot"), None]


def test_shared_policies_reach_both_academy_bots():
    assert _document_scope(Path("academy_shared_policies.md")) == "academy_shared"
    for bot in ("dopsy_fs_school", "dopsy_boxing"):
        assert "academy_shared" in str(retriever._scope_filter(bot))
    names = [name for name, _ in retriever._full_context_docs("dopsy_boxing")]
    assert "academy_shared_policies.md" in names


def test_voucher_docs_get_their_own_scope():
    assert _document_scope(Path("academy_football_voucher_transfer_steps.md")) == "academy_voucher"
    # ...which no bot's similarity-search filter includes.
    for bot in ("dopsy_bot", "dopsy_fs_school", "dopsy_boxing"):
        assert "academy_voucher" not in str(retriever._scope_filter(bot))


def test_intent_context_loads_each_academys_voucher_doc_only_for_voucher(tmp_path, monkeypatch):
    (tmp_path / "academy_football_voucher_transfer_steps.md").write_text(
        "voucher steps", encoding="utf-8"
    )
    (tmp_path / "academy_boxing_voucher_queue_steps.md").write_text(
        "queue steps", encoding="utf-8"
    )
    monkeypatch.setattr(retriever.config, "DOCUMENTS_PATH", str(tmp_path))

    assert retriever.intent_context("dopsy_fs_school", "question_voucher") == (
        "[academy_football_voucher_transfer_steps.md]\nvoucher steps"
    )
    assert retriever.intent_context("dopsy_boxing", "question_voucher") == (
        "[academy_boxing_voucher_queue_steps.md]\nqueue steps"
    )
    assert retriever.intent_context("dopsy_fs_school", "question_price") is None
    assert retriever.intent_context("dopsy_boxing", "question_price") is None


def test_boxing_full_context_skips_voucher_doc(tmp_path, monkeypatch):
    (tmp_path / "academy_boxing_faq.md").write_text("faq", encoding="utf-8")
    (tmp_path / "academy_boxing_voucher_queue_steps.md").write_text(
        "queue steps", encoding="utf-8"
    )
    monkeypatch.setattr(retriever.config, "DOCUMENTS_PATH", str(tmp_path))

    assert retriever.retrieve_context("q", bot_name="dopsy_boxing") == "[academy_boxing_faq.md]\nfaq"


def test_voucher_docs_exist_in_documents():
    for name in retriever._INTENT_DOCS.values():
        assert (Path(__file__).parent.parent / "documents" / name).is_file()


def test_boxing_voucher_doc_names_portal_provider_and_trainer():
    name = retriever._INTENT_DOCS[("dopsy_boxing", "question_voucher")]
    text = (Path(__file__).parent.parent / "documents" / name).read_text(encoding="utf-8")
    assert "Local Academy" in text
    assert "Тимур Бейсенов" in text
    assert "Kezek" in text
    assert "Boxy Academy" not in text
