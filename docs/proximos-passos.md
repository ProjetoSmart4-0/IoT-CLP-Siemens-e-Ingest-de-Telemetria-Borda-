# Próximos passos (Grupo 1)

Faça na ordem. Nenhuma senha ou token vai para o GitHub.

## 1. Segurança, antes de tudo
- Troque a senha do banco no Neon, o `JWT_SECRET` (combine com o Grupo 5) e o `INGEST_API_KEY`: foram compartilhados fora do Render.
- No Render, confira que `DATABASE_URL` e `JWT_SECRET` **não** têm aspas dentro do campo de valor.
- O usuário do banco parece ser de outro grupo: confirme que vocês podem usá-lo.

## 2. Testar no seu computador (de graça)
```bat
node node-red\tests\edge-logic.test.js
node node-red\tests\ingestao-n2.test.js
node node-red\tests\spa-websocket.test.js
cd iot-service
pip install -r requirements-dev.txt
python -m pytest -q
```
Os testes Python **precisam passar antes do deploy** (não foram executados com o FastAPI real na revisão).
Se algum falhar, não suba; copie a mensagem de erro e peça a correção.

## 3. Banco (Neon → SQL Editor)
1. Procure duplicatas:
```sql
SELECT raw_payload->>'msg_id' AS msg_id, count(*) FROM telemetry_logs
WHERE raw_payload ? 'msg_id' GROUP BY 1 HAVING count(*) > 1 LIMIT 20;
```
2. Sem duplicatas, rode `db/001_telemetry_msg_id.sql`.

Se der erro de permissão, peça ao Grupo 3 (dono do banco).

## 4. MQTT privado e grátis (EMQX Serverless) — recomendado, pode ficar para depois do deploy
1. Crie um deployment *Serverless* em emqx.com com **limite de gasto 0**.
2. Crie duas credenciais: uma para o Node-RED e outra para o iot-service.
3. No Render, troque os **valores** de `MQTT_HOST`, `MQTT_PORT` (8883), `MQTT_TLS` (true), `MQTT_USER`, `MQTT_PASSWORD`.
4. No Node-RED, configure o nó de broker MQTT com o mesmo host, porta 8883, TLS e a credencial da borda.
   Se não conectar por certificado, baixe o CA na página do deployment e informe no nó TLS.

## 5. Variáveis no Render
**Nenhuma variável nova.** São as mesmas 25 que o serviço já usa. O broker WebSocket reaproveita:

| Quem conecta em `/ws?token=` | Token |
|---|---|
| Node-RED da bancada | o valor da `INGEST_API_KEY` |
| Painel ou SPA | o JWT do login no gateway (vale a matriz de perfis; expira junto com o login) |

Como a `INGEST_API_KEY` agora autentica também o Node-RED, use uma chave longa e aleatória, só com letras e números:
`python -c "import secrets;print(secrets.token_hex(32))"`

Para enviar START, STOP e RESET, o nome do usuário no JWT precisa conter o grupo (ex.: `operator.grupo1`).

## 6. GitHub
Enviar arquivos pelo site **não apaga** os antigos. Use o git, em uma branch:
```bash
git clone URL_DO_REPOSITORIO repo
cd repo
# guarda a versão antiga (use a branch que o Render publica, normalmente main)
git tag versao-antiga
git push origin versao-antiga
git checkout -b versao-0.5
git rm -r --ignore-unmatch grupo1-iot .flows.json.backup iot-service/caminho_a.py db/003_caminho_a.sql
# copie para cá todo o conteúdo do ZIP (substituindo os arquivos)
git add -A
git status          # confira: nenhum .env ou arquivo de credencial
git commit -m "Grupo 1: correcoes, broker, magazines e painel"
git push -u origin versao-0.5
```
Depois abra um Pull Request e faça o merge.

## 7. Deploy no Render
Após o merge, acompanhe o log do deploy e confira:
- `https://SEU-SERVICO.onrender.com/health/live` mostra `0.5.0-nuvem-gratis`
- `/health` mostra `"database": true` e `"mqtt_subscriber": true`
- a página inicial abre o painel, e cada estação mostra uma linha "magazine"

Se o serviço não for gerenciado por Blueprint, confira em Settings: *Root Directory* = `iot-service`.

## Voltar para a versão antiga
**Pelo Render (mais rápido):** serviço → *Deploys* → no deploy antigo que funcionava, **Rollback** → confirme.
- No plano grátis ficam guardados só os **dois deploys anteriores**. Mudar variáveis também gera deploy.
- O rollback **desliga o auto-deploy**. Depois de corrigir, religue em *Settings*.
- O rollback **traz de volta as variáveis daquele deploy**. Se você já trocou senha ou chaves, confira o
  *Environment* e coloque os valores novos.

**Se o Rollback não aparecer:** *Manual Deploy* → *Deploy a specific commit* → escolha o commit marcado como
`versao-antiga`. Também desliga o auto-deploy.

No Node-RED, para voltar, importe o backup dos fluxos antigos. Anote antes qual é o commit antigo no GitHub.

## 8. Node-RED no notebook (Node.js 22.13 ou mais novo)
1. Exporte os fluxos atuais como backup.
2. Copie `node-red/settings.js` para `%USERPROFILE%\.node-red\settings.js`.
3. Apague as abas antigas e importe `flows.json` (os quatro fluxos juntos). Reconfigure o broker MQTT.
4. Inicie assim:
```bat
set "BROKER_WS_URL=wss://SEU-SERVICO.onrender.com/ws?token=VALOR_DA_INGEST_API_KEY"
set "NODE_OPTIONS=--tls-min-v1.3"
node-red
```
5. Deixe `INPUT_MODE=SIMULADOR` no primeiro teste.

O editor agora só abre no próprio notebook. Para liberar na rede, defina `NODE_RED_HOST=0.0.0.0` **e**
`NODE_RED_ADMIN_HASH` (gerado com `node-red admin hash-pw`).

## 9. Testes da ponte (Sprint 3)
- **A:** `npx wscat -c "wss://SEU-SERVICO.onrender.com/ws?token=SEU_JWT"` conecta; token errado fecha com 4001.
  O roteiro usa o token `unidade1-grupo1`; aqui é o JWT. Avise o professor.
- **B:** com o simulador ligado, as mensagens chegam no wscat a cada 500 ms.
- **C:** no painel publicado, fonte *Nuvem, tempo real*, cole o JWT, *Conectar*.
- **Resiliência:** desligue a rede por 2 minutos, religue e confira que a outbox reenviou sem duplicar.

Para a SPA do Grupo 4, só muda o endereço:
```js
const socket = new WebSocket('wss://SEU-SERVICO.onrender.com/ws?token=' + jwtDoLogin);
socket.onmessage = (e) => window.dispatchEvent(new CustomEvent('smart40:telemetria', { detail: JSON.parse(e.data) }));
```

## 10. Antes de ligar na máquina
- Confirme IP, DBs e offsets no TIA Portal com o responsável pela automação (os documentos da disciplina divergem).
  Nenhuma das 37 tags do inventário está marcada como confirmada.
- Primeira sessão só em leitura: compare cada estação e o botão de emergência com o painel.
- A emergência física prevalece. O botão do painel **não para a máquina** em modo CLP.
- Escrita no CLP continua desligada. Só com autorização por escrito.

## 11. Contadores dos magazines
A aba **G1 - Magazines (CLP)** vem **desligada**. No simulador os valores aparecem como "(simulado)" sem ativá-la.

Endereços tirados dos roteiros, **ainda não confirmados**:

| Estação | CLP | Endereço | Tipo |
|---|---|---|---|
| Estoque | 192.168.150.10 | DB1,B2 | byte (0 a 255) |
| Processo | 192.168.150.20 | DB1,B2 | byte |
| Montagem | 192.168.150.30 | DB1,B2 | byte |
| Expedição | 192.168.150.40 | DB1,B2 | byte |

Pergunte ao responsável pela automação:
1. O IP de cada CLP está certo?
2. `DB1,B2` é a **quantidade** de peças? Um roteiro chama de `posEstoque`, que pode ser **posição**.
3. No .30, o guia da Sprint 3 usa `DB1,INT2` para a velocidade, que ocupa o mesmo byte. Qual está certo?
4. PUT/GET está permitido e o DB1 está sem *Optimized block access*?

Depois de confirmar:
1. Corrija IP ou endereço nos nós `s7 endpoint` da aba, se preciso. Desative o nó de estação sem CLP.
2. Ative a aba (duplo clique no nome, *Enabled*), ponha `INPUT_MODE=CLP` na aba de ingestão e faça *Deploy*.
3. Mude a quantidade de peças em um magazine e compare com o painel. Repita nas quatro estações.
4. Desconecte um CLP: o painel deve manter o último número com a marca "(antigo)".

Avise os Grupos 4 e 5: cada estação ganhou `magazineOrigem` (`CLP`, `SIMULADOR` ou `null`) e `magazineStale`.
Com `magazineOrigem: null`, o `magazine: 0` significa "sem leitura", não "vazio".

Os contadores saem só na telemetria em tempo real. Não são gravados no banco.

## Limites dos planos grátis
| Serviço | Limite | Efeito |
|---|---|---|
| Render | 750 h/mês; dorme após 15 min sem tráfego; ~1 min para acordar | mantenha **um** serviço só |
| Neon | 1 GB; 100 CU-h/mês | ~1,8 KB por registro: cerca de **80 h acumuladas** a 500 ms enchem 1 GB |
| EMQX | 1 GB de tráfego e 1 milhão de minutos de sessão/mês | estimativa de **55 h/mês** a 500 ms |

Fora das demonstrações, na aba de ingestão use `PERIODIC_MS=5000` (envia na hora quando algo muda e,
parado, a cada 5 s). Volte para `500` nos testes que exigem 500 ms.
Para liberar espaço no Neon, combine antes com o Grupo 3 (a tabela é compartilhada).

## O que continua pendente
- Latência abaixo de 100 ms: não atendida (a agregação é de 500 ms, como pede o roteiro operacional).
- Contadores dos magazines: implementados, falta confirmar os endereços na bancada (seção 11).
- Posição do robô e velocidade da esteira: não são lidas (os endereços citados nos roteiros divergem).
- Pedido atual na telemetria: o fluxo só consulta o Elipse da bancada se `ELIPSE_ENABLED=true`.
- Um serviço único no Render e o Node-RED como agente local diferem do roteiro do Caminho A: avise o professor.
- `gateway-python` publica em `n2/v1/...`, que a nuvem não assina.
