# Integração do Grupo 1 com o API Gateway do Grupo 5

Gateway: **https://smart40-auth-gateway.onrender.com** (guia do G5: `docs/integracao-grupos.md`, repositório Grupo5).

```
Front (G4) ──login──► Gateway G5 /api/auth/login ──► JWT
Front (G4) ──Bearer──► Gateway G5 /api/v1/telemetry/... ──(confere perfil, repassa o MESMO token)──► iot-service G1
                                                                                                        │
                                       valida o JWT de novo com o JWT_SECRET compartilhado + matriz do roteiro
                                                                                                        │
                    comandos ─► MQTT industria40/telemetry/commands ─► Node-RED (trilho 5) ─► simulador
                                                                         └─► ack em industria40/telemetry/commands/ack
```

## O que mudou no código (resumo)

| Onde | Mudança |
|---|---|
| `iot-service/app.py` | Matriz de perfis do roteiro por padrão (`RBAC_PROFILE`); `EMERGENCY_STOP` de qualquer perfil logado com `AUDITORIA` no log; perfil lido de `role`, `perfil`, `roles[]` ou `authorities[]` (com ou sem `ROLE_`); tolerância de relógio de 30 s; `aud`/`iss` opcionais; rotas `GET /api/v1/telemetry` (índice), `/whoami` (diagnóstico) e `/health/live` (Render); log de cada chamada (sem o token); comandos comuns com validade de 10 s |
| `node-red/flow_spa_websocket.json` | **Trilho 5:** assina `industria40/telemetry/commands`, confere perfil (`CMD_ROLES`) e validade, trata `EMERGENCY_STOP` como exceção (aceito e registrado), ignora reentrega e responde no tópico de ack. O trilho 3 (WebSocket) também registra a emergência |
| `node-red/flow_ingestao_n2.json` | Publica o `INPUT_MODE` no contexto global, para a aba SPA saber se está no simulador (antes ela sempre achava que estava) |
| `render.yaml` | Blueprint para publicar o iot-service no Render com URL pública |
| `tools/testar-gateway-g5.py` | Login com as 4 credenciais e conferência da matriz, pelo gateway e direto no serviço |
| `contracts/events/asyncapi-...yaml` | v1.1.0-rc1: comando com `emergency_override` e `expires_at`; canal de ack |
| Testes | `iot-service/tests/test_gateway_g5.py` (28 casos) e 8 cenários novos em `node-red/tests/spa-websocket.test.js` |

## Passo 1 — Publicar o iot-service (URL pública para mandar ao G5)

**Render (mesmo provedor do gateway, gratuito):**

1. Suba este repositório no GitHub (sem `.env`, sem `.env.gateway`, sem o `.txt` de credenciais).
2. render.com → **New → Blueprint** → escolha o repositório. Ele lê o `render.yaml`.
3. Preencha os campos pedidos:
   - `JWT_SECRET`: o segredo que o G5 mandou no privado (exatamente igual, sem espaço no fim).
   - `DATABASE_URL`: a string do Neon (G3). Sem ela o serviço sobe, mas `/status` dá erro de banco.
   - `MQTT_HOST` e `MQTT_PASSWORD`: do HiveMQ Cloud (credencial `iot-service`).
4. Ao terminar, teste no navegador: `https://SEU-SERVICO.onrender.com/health/live` → `{"status":"ok"}`.
5. Mande ao G5: **`https://SEU-SERVICO.onrender.com`** (sem barra no fim; as rotas ficam em `/api/v1/telemetry/...`).

Cuidados do plano gratuito do Render: o serviço dorme após ~15 min sem chamadas e a primeira chamada depois disso leva
cerca de 1 minuto (o gateway pode dar timeout nessa primeira). Enquanto dorme, o assinante MQTT fica parado e o HiveMQ
guarda as mensagens na sessão persistente. Para o laboratório, um monitor gratuito (ex.: UptimeRobot) chamando
`/health/live` a cada 10 min mantém o serviço acordado.

**Cloud Run (alternativa já documentada no README):** acrescente `RBAC_PROFILE=roteiro` às variáveis do
`gcloud run deploy` e use a URL que o comando devolver.

## Passo 2 — Testar o login e a matriz

```bash
cp .env.gateway.example .env.gateway      # preencha com o arquivo credenciais-unidade1-grupo1.txt
python tools/testar-gateway-g5.py                                  # login + leitura pelo gateway
python tools/testar-gateway-g5.py --direto https://SEU-SERVICO.onrender.com --comandos
```

A saída mostra o nome da claim de perfil que o G5 usa, a validade do token e, para cada perfil, o código esperado e o
recebido. `--comandos` envia `STOP` (seguro) por perfil e um `EMERGENCY_STOP` do MANAGER; no simulador, mande
`RESET` depois. No banco vazio, `GET status` responde **404** (ainda não há telemetria): isso está correto.

Como ler os erros mais comuns:

| Resultado | Causa provável |
|---|---|
| 401 em tudo, direto e via gateway | `JWT_SECRET` do Render diferente do enviado pelo G5 |
| 401 só via gateway | O gateway não está repassando o cabeçalho `Authorization` |
| 404 com `/api/v1/telemetry/...` no log do Render | O gateway está cortando ou trocando o prefixo do caminho (o log mostra o caminho recebido) |
| 403 "Token sem perfil" | A claim de perfil tem outro nome; ver a saída do script e avisar |
| 502/504 só na primeira chamada | Serviço acordando no Render |

## Passo 3 — Borda (Node-RED)

1. Importe de novo `node-red/flow_spa_websocket.json` e `flow_ingestao_n2.json` (substituindo) → Deploy.
2. No HiveMQ Cloud, a credencial `edge-grupo1` precisa de **SUBSCRIBE** em `industria40/telemetry/commands` e
   **PUBLISH** em `industria40/telemetry/commands/ack`.
3. Aba "Grupo 1 - SPA WebSocket": `CMD_ROLES=OPERATOR,ADMIN` (igual ao iot-service), `EMERGENCY_ANY_ROLE=true`,
   `CMD_TTL_S=10`.

## Matriz de perfis (D-G1-12) e exceção da emergência (D-G1-13)

| Rota | OPERATOR | ENGINEER | MANAGER | ADMIN |
|---|---|---|---|---|
| `GET /telemetry/status`, `/history` | ✅ | ✅ | ❌ | ✅ |
| `POST /telemetry/commands` START/STOP/RESET | ✅ | ❌ | ❌ | ✅ |
| `POST /telemetry/commands` EMERGENCY_STOP | ✅ log | ✅ log | ✅ log | ✅ log |

Se a turma decidir pela matriz do G1, basta `RBAC_PROFILE=g1` no iot-service e `CMD_ROLES=OPERATOR,ENGINEER,ADMIN` na
borda, e o G5 ajusta o gateway.

## Segurança

- `JWT_SECRET`, senhas de teste e `.env.gateway` **nunca** vão para o Git (`.gitignore` já cobre `.env`, `.env.gateway`
  e `credenciais*.txt`). Se algum desses vazar, peçam ao G5 um segredo novo.
- O iot-service valida o token mesmo atrás do gateway, porque a URL pública também pode ser chamada direto.
- Nenhum log registra o token; os logs de auditoria guardam só usuário, perfil, IP e id do comando.
