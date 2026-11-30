# Central de BMs

A Central usa o portal e a sessão existentes em `/central-bms`. Apenas
administradores globais têm acesso. A migração aditiva cria o schema
`central_bms` no PostgreSQL compartilhado. O Argos é consultado para oferecer
WABAs oficialmente registradas com autorização vigente.

## Corte e rollback

1. Registre os deployments ativos, gere o backup PostgreSQL em formato custom
   com TLS verificado e valide com `pg_restore --list` e SHA-256.
2. Aplique somente `api/db/migrations/20261130_central_bms.sql` e compare
   os usuários e as publicações Argos antes e depois.
3. Importe de forma idempotente a configuração Infobip, BMs e números do SQLite.
   As chaves devem entrar criptografadas com a configuração Fernet já
   provisionada no Render. Preserve histórico de campanhas fora dessa importação.
4. Publique o backend Render, verifique os endpoints e o heartbeat contínuo.
   Promova o frontend existente na Vercel e teste os três perfis de acesso.
5. Caso haja regressão crítica, restaure os deployments anteriores. Mantenha o
   schema aditivo e os dados de auditoria. Preserve a configuração anterior
   de deploy automático após estabilizar.

## Configuração dos provedores

As credenciais são provisionadas fora do navegador por entrada protegida.
`meta_token` deve pertencer ao usuário de sistema autorizado. `meta_app_secret`,
`meta_verify_token` e `infobip_webhook_secret` são segredos distintos.

- Meta: `https://hardt-systems-api.onrender.com/webhooks/whatsapp/meta`.
  No painel do app Hardt API, configure o objeto WhatsApp Business Account e
  os campos `messages` e `message_template_status_update`, usando o verify
  token provisionado. Confira o vínculo de cada WABA ao app antes de receber
  eventos. Preserve callbacks existentes de outros produtos.
- Infobip: `https://hardt-systems-api.onrender.com/webhooks/whatsapp/infobip`.
  Configure o perfil de notificação da Infobip com autenticação Basic, usuário
  `central-bms` e o segredo provisionado como senha. Use o mesmo endpoint para
  entregas, leitura e mensagens recebidas. A fila informa `notifyUrl` sem
  segredos na URL. A Infobip aplica a autenticação do perfil associado à URL.

## Envio

Mantenha `sending_enabled=false` durante a validação. Habilite somente após
aprovar um piloto com o número interno indicado pela administradora e validar
os callbacks reais. O CSV exige telefone internacional e indicação de
consentimento do destinatário. Remetentes precisam estar conectados, ativos e
ter um template aprovado. Um limite manual pode restringir o tier confirmado.

O dispatcher fica no processo de API pago do Render. Um advisory lock do
PostgreSQL e uma reivindicação persistente impedem envios concorrentes
duplicados. Se o processo cair depois de iniciar uma chamada, o item mantém a
identidade original e aguarda retorno do provedor como `uncertain`. Ele não
volta automaticamente à fila. A Meta recebe o identificador no
`biz_opaque_callback_data` e a Infobip no `messageId`.

Os códigos de restrição interrompem o remetente e a campanha. Redistribuição
opera apenas sobre itens ainda na fila de uma campanha sem restrição. O uso
24h contabilizado é o uso observado pela própria Central.

## Integração com o Argos

A Central lê resultados oficiais do Fleet e jobs `WABA` concluídos com vínculo
empresarial e autorização vigente. O Business ID deve coincidir com a operação e
com o resultado. Vendas, descartes, vínculos ambíguos e metadados manuais sem
proveniência de WABA ficam fora da importação.

**Importar do Argos** confere o compartilhamento já concedido ao portfólio
hardt.studiio. Se a credencial confirmar a identidade do usuário de sistema
central-bms, a Central pede sua atribuição com `MANAGE` somente quando falta.
Depois confirma a atribuição por leitura e só importa WABAs com número real
`CONNECTED`. A importação preserva contas arquivadas e audita a autoria.

**SHARE_WITH_HARDT** permanece isolada e desativada. Antes da ativação, valide
a autorização específica do titular, a parceria com o portfólio e o ponto de
retomada do run. A chave de checkpoint é WABA, Business ID e parceiro. Sem
compartilhamento comprovado, o estado solicita o fluxo oficial do titular.
Recusas da Meta gravam um estado de bloqueio e retornam indicação de pausa.
A integração com o orquestrador e qualquer concessão automática de parceria
dependem de aprovação separada e validação da API suportada.
