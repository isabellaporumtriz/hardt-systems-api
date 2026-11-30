# Análise de Frota do Argos

O painel fica em `/argos → Análise de Frota` e exige a permissão administrativa
existente. A migração `db/migrations/20261128_argos_fleet_analytics.sql` cria
tabelas próprias e colunas aditivas para os snapshots. Iniciar uma auditoria no painel cria uma solicitação
para o worker. O worker pode consultar e enviar resultados pela API dedicada,
sem passar pela fila de jobs legados.

## Worker local

Execute a partir de `api/`, usando o Python do backend. Configure
`ARGOS_FLEET_API_BASE` com a base existente terminada em `/api/v1`,
`ARGOS_WORKER_TOKEN` pelo mecanismo de segredos do worker, e
`ARGOS_FLEET_ADSPOWER_GROUPS` com os IDs dos grupos explicitamente autorizados,
separados por vírgulas. O worker reutiliza a configuração local do AdsPower e
o item `ARGOS_ADSPOWER_API_KEY` do Keychain, como no Frota histórico.
`ADSPOWER_API_KEY` pode vir do armazenamento local de segredos do worker.
A URL opcional `ADSPOWER_LOCAL_API` deve apontar para loopback.

1. Liste as auditorias abertas com `python -m ops.argos_fleet_worker audits`.
2. Envie o inventário com `python -m ops.argos_fleet_worker inventory ID_AUDITORIA`.
   A consulta AdsPower é paginada e apenas os IDs dos perfis são enviados.
3. Liste os perfis pendentes com `python -m ops.argos_fleet_worker pending ID_AUDITORIA`.
   Passe `--after ID_PERFIL` para avançar após o último perfil retornado.
4. Para cada perfil, utilize um processo com a credencial Meta oficialmente
   autorizada para aquele perfil, em `ARGOS_FLEET_META_ACCESS_TOKEN`, e a versão
   Graph aprovada pela operação em `ARGOS_FLEET_META_GRAPH_VERSION`. Execute
   `python -m ops.argos_fleet_worker meta ID_AUDITORIA ID_PERFIL`. O servidor resolve o
   vínculo por importações AdsPower bem-sucedidas e recupera as BMs vinculadas
   às operações ativas com autorização vigente. Vínculos ambíguos ficam
   pendentes de reconciliação. A credencial oficial da Meta continua sendo
   necessária e vinculada ao perfil. O worker usa GET no recurso oficial Business para consultar ID,
   verificação empresarial e limite de mensagens documentado. Credenciais,
   cookies e respostas brutas não são enviados ao Render.
5. Para registrar uma observação obtida por outra fonte oficial e autorizada,
   use `python -m ops.argos_fleet_worker observation ID_AUDITORIA ID_PERFIL`.
   Envie pela entrada padrão um JSON no formato `Observation`, com fonte
   `meta_official`, data ISO 8601 com fuso e estado de acesso. Informe
   `businesses_complete` somente quando a fonte comprovar cobertura integral.
   Omitir limites, verificação, status WABA e capacidade sem evidência
   preserva o estado desconhecido.

Uma recusa de acesso da Meta não confirma ausência de BMs. Falhas transitórias
deixam o perfil pendente para nova consulta. Os resultados armazenados são
imutáveis dentro de uma auditoria. O reenvio do mesmo resultado é idempotente.
Para atualizar uma observação concluída, inicie outra auditoria. Workers podem
dividir os perfis pendentes entre si. Se consultarem o mesmo perfil, somente
o primeiro resultado é gravado e uma observação divergente recebe HTTP 409.

[AdsPower Local API](https://localapi-doc-en.adspower.com/docs/u8m2Ie)
e [recurso Business da Meta](https://developers.facebook.com/documentation/ads-commerce/marketing-api/reference/business).

## Piloto e preparação do deploy

No Mac autorizado, confirme o acesso em **Automation → API** no AdsPower e
configure `ARGOS_FLEET_ADSPOWER_GROUPS` com os grupos efetivamente aprovados.
Execute `python -m ops.argos_fleet_worker pilot --prompt-adspower-key` em um
terminal local. O comando usa a credencial existente e, se necessário, abre
uma entrada protegida em memória. O piloto faz apenas GET e imprime a contagem
de perfis. Ele não grava resultados no Argos. Para o piloto Meta, confirme uma
BM elegível no cadastro Argos e use a autorização oficial do perfil correspondente.

Após validar o AdsPower, o cadastro e a persistência da evidência, e obter aprovação da janela de deploy:

1. Registre o deploy vigente do Render e da Vercel e faça backup do PostgreSQL
   existente. Confira os checksums do STABLE_WINNER.
2. No PostgreSQL `hardt-systems-db`, aplique somente
   `db/migrations/20261128_argos_fleet_analytics.sql` para esta entrega.
   A migração é aditiva e usa as tabelas existentes apenas para leitura via API.
3. Publique o backend no Render `hardt-systems-api`. Confirme o health check,
   as rotas administrativas e a autenticação do worker. Credenciais AdsPower
   e Meta ficam no worker autorizado. Preserve o token de worker no backend.
4. Publique o frontend no projeto Vercel `hardt-admin`. Confira
   `https://portal.hardtsystems.com/argos`, o acesso de administrador e o
   bloqueio para clientes. Verifique o painel de Domínios & LPs em seguida.
5. Em caso de falha, restaure os deployments anteriores. Preserve as tabelas
   aditivas e o histórico para diagnóstico.

Mantenha o worker autorizado em execução com
`python -m ops.argos_fleet_worker run`. O botão **Analisar frota completa**
registra uma solicitação que o worker coleta automaticamente. A lista completa
usa a visibilidade da credencial, respeitando a lista de grupos autorizados
quando configurada. Para ler a distribuição dos grupos localmente sem gravar
um snapshot, use `python -m ops.argos_fleet_worker pilot --full`.

O worker pode obter uma credencial por perfil de um item Keychain
`ARGOS_FLEET_META_GRAPH_TOKEN.<ID_DO_PERFIL>` provisionado de forma protegida.
Como alternativa, `ARGOS_FLEET_META_ACCESS_TOKEN` deve estar associado a um
único `ARGOS_FLEET_META_PROFILE_ID`. Configure a versão oficial aprovada em
`ARGOS_FLEET_META_GRAPH_VERSION`. A leitura da BM requer acesso ao ativo no
Graph e o escopo de gerenciamento empresarial pertinente. A listagem de WABAs
próprias e sua saúde depende das permissões documentadas para o recurso.
A coleta por vínculos conhecidos não comprova o inventário integral do perfil.

Os nomes de grupos são metadados do AdsPower. Histórico de tiers é derivado
dos snapshots oficiais e distingue tier ausente de `UNTIERED`.
A capacidade interna de dois por perfil não é uma autorização da Meta.
Vagas são apuradas apenas quando a cobertura daquele perfil é completa.

Para a implantação, guarde a saída de `pg_dump --format=custom` em
armazenamento protegido e valide o arquivo com `pg_restore --list`. Use conexão
TLS verificada e credencial provisionada fora do comando. Preserve os dois
IDs de deploy anteriores para restauração. Aplique a migração com
`psql -X -v ON_ERROR_STOP=1 -f db/migrations/20261128_argos_fleet_analytics.sql`,
a partir de `api/`, com o destino já verificado. Depois do backend e frontend,
confirme a auditoria autorizada, a negativa para cliente comum e o acesso a
Domínios & LPs. O rollback volta os dois deployments e preserva os snapshots.

O Graph é opcional para implantação da sincronização e do cadastro.
Sem credencial autorizada, seus indicadores permanecem desconhecidos.

## Origem dos indicadores

- `ADSPOWER_API`: inventário, nomes de perfis e grupos, com data do snapshot.
  O nome do grupo aparece como classificação declarada e não incrementa um
  contador de tier confirmado.
- `AR_GO_REGISTRY`: vínculos exatos importados e operações ativas ou concluídas
  com autorização empresarial vigente. O estado de venda ou descarte é lido
  do inventário existente. A capacidade manual histórica é exibida como tal.
  Os totais se referem ao escopo reconciliado da auditoria.
- `META_VERIFIED_EVIDENCE`: o administrador registra no perfil uma conferência
  realizada na interface oficial, com data e referência interna. O servidor
  atribui a revisão ao usuário autenticado e recusa vínculos vendidos,
  descartados, ambíguos ou sem autorização. Evidências são preservadas e o
  próximo snapshot inclui a mais recente por vínculo.
- `META_GRAPH_API`: retorno automatizado, quando o perfil dispõe de
  credencial autorizada. A disponibilidade do Graph não condiciona a
  sincronização das outras fontes. Somente cobertura integral sustenta vagas
  teóricas. Uma conferência isolada de tier não comprova cobertura.

O rollback restaura os deployments anteriores do Render e da Vercel e
interrompe o worker atualizado. A migração aditiva e as evidências podem
permanecer no PostgreSQL para auditoria.
