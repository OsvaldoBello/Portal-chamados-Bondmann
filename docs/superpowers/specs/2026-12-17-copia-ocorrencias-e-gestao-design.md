# Design: Cópia Automática em Registro de Ocorrência e Gestão de "Em Cópia"

**Data:** 2026-12-17  
**Status:** Aprovado  

## Objetivo

Garantir visibilidade automática e contínua das ocorrências registradas no departamento **Dpto Químico** (`Registro de Ocorrência`) para a Direção, Gerência Comercial Interna, Gerência Comercial Regional e Supervisão Comercial da região, além de permitir a gestão de usuários em cópia durante o atendimento (Workspace e Portal) e enriquecer as notificações por e-mail com resumo da ocorrência e indicação de anexos.

---

## 1. Resolução Automática de "Em Cópia" no `Registro de Ocorrência`

- **Escopo:** Acionado automaticamente na criação de chamados da categoria `Registro de Ocorrência` (`CAT_OCORRENCIA`, departamento `Dpto Químico`), tanto via Portal (`POST /portal/chamados`) quanto via WhatsApp Intake (`app/ia/whatsapp_intake.py`).
- **Destinatários fixos:** Configuráveis via variável de ambiente `OCORRENCIA_COPIA_FIXOS_EMAILS` em `app/config.py`, com default:
  - Direção: `ernani@bondmann.com.br`, `william@bondmann.com.br`
  - Gerente Comercial Interno: `patricia.alves@bondmann.com.br`
- **Hierarquia comercial regional (via espelho SAP `public.sap_regioes_autores`):**
  - **Autor `representante`:** Resolve a região do representante no SAP (desempatando pelo campo `regiao` do formulário se houver múltiplas) e inclui o **Supervisor** e o **Gerente Regional** vigentes daquela região.
  - **Autor `supervisor`:** Usa a região do formulário (ou a primeira região do supervisor no SAP) e inclui apenas o **Gerente Regional** (o autor já é o supervisor).
  - **Autor interno / outro perfil:** Usa a região selecionada no formulário (exceto `VENDA DIRETA`) para incluir **Supervisor** e **Gerente Regional** da região.
- **Regras de integridade:**
  - Normalização pelo código numérico prefixo da região (ex.: `106- FRANCISCO BELTRAO` e `106-FRANCISCO BELTRAO` normalizam para `106`).
  - Desempate por `atualizado_em DESC` exigindo `perfis.ativo = true` para selecionar sempre o titular atual.
  - Deduplicação preservando ordem (manuais + automáticos) e exclusão do próprio autor (`cliente_id`).
  - Execução fail-safe: falhas transitórias ou perfis ausentes/inativos registram warning em log sem interromper a abertura do chamado.

---

## 2. Gestão de "Em Cópia" Durante o Chamado (RLS, Workspace e Portal)

- **Migration `0100_observadores_gerenciamento.sql`:**
  - Atualiza as policies de `chamados_observadores` utilizando a função `SECURITY DEFINER` `auth_eh_observador(chamado_id)` (migration `0036`) para evitar recursão de RLS:
    - **SELECT:** autor, equipe do departamento de destino, ADMIN global, líder do setor do autor e observadores em cópia veem a lista completa de observadores.
    - **INSERT:** autor, equipe do departamento de destino, ADMIN global e observadores em cópia podem adicionar novos usuários em cópia.
    - **DELETE:** restrito a autor, equipe do departamento de destino e ADMIN global (quem está apenas em cópia não remove participantes).
- **Workspace (`/workspace/chamados/{id}`):**
  - Exibe o card **"Em cópia"** mesmo quando ainda não há observadores, permitindo adicionar e remover usuários diretamente na tela de atendimento via `POST /workspace/chamados/{id}/observadores` e `POST /workspace/chamados/{id}/observadores/{perfil_id}/remover`.
- **Portal (`/portal/chamados/{id}`):**
  - Exibe o botão de remoção (`×`) apenas para quem tem permissão de remover (`autor`, `staff do setor de destino` ou `ADMIN global`) e exclui o autor (`cliente_id`) das opções de `usuarios_copia`.
- **Idempotência:** `MensagensRepo.adicionar_observador` retorna `bool` (`ON CONFLICT DO NOTHING RETURNING 1`), evitando e-mail duplicado quando um observador já existente é reenviado.

---

## 3. Enriquecimento de E-mails e Antiduplicação

- **Resumo na notificação de entrada em cópia (`notificar_observador_adicionado_email`):**
  - Aceita parâmetros opcionais `resumo_campos` (Região, Cliente, Cidade, Produto, Lote, Descrição) e `nomes_anexos`, renderizados com escape HTML (`html.escape`) tanto em texto puro quanto em HTML.
  - Atualiza a mensagem para refletir que o usuário em cópia acompanha mensagens, anexos e pode comentar pelo Portal.
- **Indicação de anexos em respostas e pareceres (`notificar_nova_mensagem_email`):**
  - Aceita `nomes_anexos` (Portal, Workspace e Inbound de e-mail) e lista os arquivos enviados no e-mail do destinatário principal e dos observadores com o link para acesso autenticado no Portal.
- **Antiduplicação na abertura:** Observadores que já pertencem à equipe de destino notificada pelo aviso de novo chamado na fila não recebem e-mail duplicado na abertura.
