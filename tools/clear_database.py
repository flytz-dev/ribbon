"""Clear the audit history before a presentation or a fresh start.

Removes every audit, its pages and its missing slips, and the document models created in the
assistant (the models shipped with the project stay). User accounts are kept, so the same
account can sign in afterwards.

    python -m tools.clear_database          # asks for confirmation
    python -m tools.clear_database --yes    # no question
"""
import argparse
import os
import sys

from core import profiles, storage

# Models that ship with the project and are never removed.
SHIPPED_MODELS = {"exemplo-codigo-z.json"}


def clear(remove_models: bool = True) -> dict:
    storage.create_schema()
    with storage._connection() as connection:
        counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("audit", "page", "missing_slip")
        }
        connection.execute("DELETE FROM missing_slip")
        connection.execute("DELETE FROM page")
        connection.execute("DELETE FROM audit")
    removed = []
    if remove_models and os.path.isdir(profiles.PROFILES_DIR):
        for name in sorted(os.listdir(profiles.PROFILES_DIR)):
            if name.endswith(".json") and name not in SHIPPED_MODELS:
                os.remove(os.path.join(profiles.PROFILES_DIR, name))
                removed.append(name)
    counts["models"] = removed
    return counts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Apaga o histórico de auditorias e os modelos criados no assistente.")
    parser.add_argument("--yes", action="store_true", help="não pedir confirmação")
    parser.add_argument("--keep-models", action="store_true", help="manter os modelos criados no assistente")
    args = parser.parse_args(argv)

    print(f"Banco: {storage.DATABASE_PATH}")
    print("Serão apagadas todas as auditorias" + ("" if args.keep_models else " e os modelos criados no assistente") + ".")
    print("As contas de usuário continuam.")
    if not args.yes:
        answer = input("Confirmar? Digite S para apagar: ").strip().lower()
        if answer not in ("s", "sim"):
            print("Nada foi apagado.")
            return 1
    counts = clear(remove_models=not args.keep_models)
    print(f"Apagadas {counts['audit']} auditorias ({counts['page']} páginas, {counts['missing_slip']} lançamentos sem guia).")
    if counts["models"]:
        print("Modelos removidos: " + ", ".join(counts["models"]))
    print("Pronto. Reinicie o servidor (start-server.bat) antes de usar.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
