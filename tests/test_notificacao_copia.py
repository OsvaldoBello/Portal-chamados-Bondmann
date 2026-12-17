from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app import notification


class _FakeAdminClient:
    def __init__(self, emails: dict[str, str]):
        self._emails = emails
        self.auth = SimpleNamespace(admin=SimpleNamespace(get_user_by_id=self._get_user))

    async def _get_user(self, uid: str):
        return SimpleNamespace(user=SimpleNamespace(email=self._emails.get(str(uid))))


@pytest.mark.asyncio
async def test_notificar_observador_adicionado_inclui_resumo_e_anexos_com_escape():
    client = _FakeAdminClient({"obs-1": "direcao@bondmann.com.br"})
    enviados = []

    async def _fake_enviar(para, assunto, texto, html, reply_to=None):
        enviados.append((para, assunto, texto, html, reply_to))
        return True

    chamado = {
        "id": "c-123",
        "codigo": "BD-2026-09999",
        "titulo": "Registro de Ocorrência — Cliente <script>alert(1)</script>",
    }
    resumo = [
        ("Região", "001-COLOMBO"),
        ("Produto", "ALLIMP"),
        ("Descrição", "Teste <b>alerta</b>"),
    ]
    anexos = ["laudo-tecnico.pdf", "foto<1>.jpg"]

    with (
        patch.object(notification, "ensure_admin_client", AsyncMock(return_value=client)),
        patch.object(notification, "enviar_email", side_effect=_fake_enviar),
    ):
        await notification.notificar_observador_adicionado_email(
            chamado,
            "obs-1",
            "Representante",
            resumo_campos=resumo,
            nomes_anexos=anexos,
        )

    assert len(enviados) == 1
    para, assunto, texto, html, reply_to = enviados[0]
    assert para == "direcao@bondmann.com.br"
    assert "BD-2026-09999" in assunto
    assert reply_to is None
    assert "001-COLOMBO" in texto
    assert "laudo-tecnico.pdf" in texto
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "Teste &lt;b&gt;alerta&lt;/b&gt;" in html
    assert "laudo-tecnico.pdf" in html
    assert "foto&lt;1&gt;.jpg" in html


@pytest.mark.asyncio
async def test_notificar_nova_mensagem_lista_anexos_para_destinatario_e_observador():
    client = _FakeAdminClient(
        {
            "autor-1": "rep@bondmann.com.br",
            "op-1": "quimico@bondmann.com.br",
            "obs-1": "direcao@bondmann.com.br",
        }
    )
    enviados = []

    async def _fake_enviar(para, assunto, texto, html, reply_to=None):
        enviados.append((para, assunto, texto, html, reply_to))
        return True

    chamado = {
        "id": "c-123",
        "codigo": "BD-2026-09999",
        "titulo": "Registro de Ocorrência — Cliente X",
        "cliente_id": "autor-1",
        "operador_id": "op-1",
    }

    with (
        patch.object(notification, "ensure_admin_client", AsyncMock(return_value=client)),
        patch.object(notification, "enviar_email", side_effect=_fake_enviar),
    ):
        await notification.notificar_nova_mensagem_email(
            chamado,
            "op-1",
            "Segue parecer técnico anexo.",
            observadores=["obs-1"],
            nomes_anexos=["parecer_tecnico.pdf"],
        )

    assert len(enviados) == 2
    por_email = {e[0]: e for e in enviados}
    assert "rep@bondmann.com.br" in por_email
    assert "direcao@bondmann.com.br" in por_email

    for email_dest in ("rep@bondmann.com.br", "direcao@bondmann.com.br"):
        _, _, texto, html, _ = por_email[email_dest]
        assert "parecer_tecnico.pdf" in texto
        assert "parecer_tecnico.pdf" in html
