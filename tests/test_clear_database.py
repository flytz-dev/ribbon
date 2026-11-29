"""The cleanup tool empties the history and the assistant's models, but keeps accounts."""

from api.auth import create_account
from core import profiles, storage
from tools import clear_database


def test_clear_removes_audits_and_created_models_but_keeps_accounts(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "PROFILES_DIR", str(tmp_path))
    (tmp_path / "exemplo-codigo-z.json").write_text("{}", encoding="utf-8")
    (tmp_path / "guia-municipal.json").write_text("{}", encoding="utf-8")
    create_account("demonstracao", "senha-de-teste")
    storage.register_audit("a1", "2026-11-28T10:00:00", 300, "guias.pdf", "lista.pdf", "demonstracao")
    storage.save_page("a1", {"Page": 1, "Overall Status": "OK"})
    storage.finish_audit("a1", 12.0, [{"line": 2, "code": "62600", "amount": "82,30"}])

    counts = clear_database.clear()

    assert (counts["audit"], counts["page"], counts["missing_slip"]) == (1, 1, 1)
    assert counts["models"] == ["guia-municipal.json"]
    assert storage.list_audits(10, owner="demonstracao") == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["exemplo-codigo-z.json"]
    with storage._connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM app_user").fetchone()[0] == 1


def test_clear_without_confirmation_deletes_nothing(monkeypatch):
    storage.register_audit("a1", "2026-11-28T10:00:00", 300, "guias.pdf", "lista.pdf", "demonstracao")
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")

    assert clear_database.main([]) == 1
    assert len(storage.list_audits(10, owner="demonstracao")) == 1
