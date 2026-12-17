-- 0100_observadores_gerenciamento.sql
-- Permite que observadores ("em cópia") vejam a lista completa de cópias e
-- adicionem novos colegas durante o chamado, mantendo a remoção restrita ao
-- autor, staff do setor de destino ou ADMIN global.
-- Reutiliza `auth_eh_observador(uuid)` (SECURITY DEFINER da 0036) para
-- evitar recursão infinita entre `chamados` e `chamados_observadores`.

BEGIN;

DROP POLICY IF EXISTS chamados_observadores_select ON chamados_observadores;
CREATE POLICY chamados_observadores_select ON chamados_observadores
  FOR SELECT TO authenticated
  USING (
    perfil_id = auth.uid()
    OR auth_eh_observador(chamados_observadores.chamado_id)
    OR EXISTS (
      SELECT 1 FROM chamados c
       WHERE c.id = chamados_observadores.chamado_id
         AND (
           c.cliente_id = auth.uid()
           OR (auth_role() = 'ADMIN' AND auth_departamento_id() IS NULL)
           OR (
             auth_role() = ANY (ARRAY['OPERADOR','ADMIN']::papel_usuario[])
             AND auth_departamento_id() IS NOT NULL
             AND c.departamento_id = auth_departamento_id()
           )
           OR (
             auth_role() = 'ADMIN'
             AND auth_departamento_id() IS NOT NULL
             AND EXISTS (
               SELECT 1 FROM perfis autor
                WHERE autor.id = c.cliente_id
                  AND autor.departamento_id = auth_departamento_id()
             )
           )
         )
    )
  );

DROP POLICY IF EXISTS chamados_observadores_insert ON chamados_observadores;
CREATE POLICY chamados_observadores_insert ON chamados_observadores
  FOR INSERT TO authenticated
  WITH CHECK (
    auth_eh_observador(chamados_observadores.chamado_id)
    OR EXISTS (
      SELECT 1 FROM chamados c
       WHERE c.id = chamados_observadores.chamado_id
         AND (
           c.cliente_id = auth.uid()
           OR (auth_role() = 'ADMIN' AND auth_departamento_id() IS NULL)
           OR (
             auth_role() = ANY (ARRAY['OPERADOR','ADMIN']::papel_usuario[])
             AND auth_departamento_id() IS NOT NULL
             AND c.departamento_id = auth_departamento_id()
           )
         )
    )
  );

DROP POLICY IF EXISTS chamados_observadores_delete ON chamados_observadores;
CREATE POLICY chamados_observadores_delete ON chamados_observadores
  FOR DELETE TO authenticated
  USING (
    EXISTS (
      SELECT 1 FROM chamados c
       WHERE c.id = chamados_observadores.chamado_id
         AND (
           c.cliente_id = auth.uid()
           OR (auth_role() = 'ADMIN' AND auth_departamento_id() IS NULL)
           OR (
             auth_role() = ANY (ARRAY['OPERADOR','ADMIN']::papel_usuario[])
             AND auth_departamento_id() IS NOT NULL
             AND c.departamento_id = auth_departamento_id()
           )
         )
    )
  );

COMMIT;
