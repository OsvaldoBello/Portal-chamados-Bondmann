from pathlib import Path


def _bloco_policy(content: str, nome: str) -> str:
    marker = f"CREATE POLICY {nome} ON chamados_observadores"
    assert marker in content, f"Policy {nome} não encontrada"
    after = content.split(marker, 1)[1]
    return after.split(";", 1)[0]


def test_migration_0100_syntax_and_structure():
    migration_path = Path("supabase/migrations/0100_observadores_gerenciamento.sql")
    assert migration_path.exists()
    content = migration_path.read_text(encoding="utf-8")

    assert "BEGIN;" in content
    assert "COMMIT;" in content

    select_block = _bloco_policy(content, "chamados_observadores_select")
    insert_block = _bloco_policy(content, "chamados_observadores_insert")
    delete_block = _bloco_policy(content, "chamados_observadores_delete")

    assert "auth_eh_observador(chamados_observadores.chamado_id)" in select_block
    assert "auth_eh_observador(chamados_observadores.chamado_id)" in insert_block
    assert "auth_eh_observador" not in delete_block
