// Testes do flow_spa_websocket.json — sem Node-RED, sem CLP, sem broker.
// Roda o código dos nós "function" direto do JSON, encadeado com o simulador do fluxo de ingestão.
// Rodar (raiz do projeto):  node node-red/tests/spa-websocket.test.js
const fs = require("fs"), path = require("path"), assert = require("assert");
const ROOT = path.join(__dirname, "..");
const ING = JSON.parse(fs.readFileSync(path.join(ROOT, "flow_ingestao_n2.json"), "utf8"));
const SPA = JSON.parse(fs.readFileSync(path.join(ROOT, "flow_spa_websocket.json"), "utf8"));
const NUV = JSON.parse(fs.readFileSync(path.join(ROOT, "flow_nuvem_broker.json"), "utf8"));
const ENV = { INPUT_MODE: "SIMULADOR" }; const G = {};
function mk(flow, name) {
    const n = flow.find(x => x.type === "function" && x.name === name); if (!n) throw new Error("Nó não encontrado: " + name);
    const ctx = {}, warns = [];
    const node = { status() {}, warn: w => warns.push(w), error: e => { throw new Error(e); } };
    const f = new Function("msg", "node", "flow", "global", "context", "env", n.func);
    return { run: m => f(m, node, { get() {}, set() {} }, { get: k => G[k], set: (k, v) => { G[k] = v; } },
        { get: k => ctx[k], set: (k, v) => { ctx[k] = v; } }, { get: k => ENV[k] }), warns };
}
const sim = mk(ING, "Simulador CLP"), fonte = mk(ING, "Fonte ativa (INPUT_MODE)"), norm = mk(ING, "Normaliza CLP → amostra");
const montar = mk(SPA, "montarTelemetria"), validar = mk(SPA, "validarComando"), aplicar = mk(SPA, "aplicarComando");
const consolidar = mk(SPA, "consolidar"), gravar = mk(SPA, "gravarPedido"), gate = mk(SPA, "Elipse habilitado?");

function ciclo(n = 3) { for (let i = 0; i < n; i++) { const m = sim.run({ payload: Date.now() }); if (!m) continue;
    const [a] = fonte.run(m); if (a) montar.run(norm.run(a)); } }
function comando(c, session = "s1") {            // simula: ws in -> validar -> switch -> aplicar
    const [ok, nack] = validar.run({ payload: c, _session: session });
    if (!ok) return { ack: nack && nack.payload, sim: null };
    const [toSim, ack] = aplicar.run(ok);
    if (toSim) sim.run(toSim);
    return { ack: ack.payload, sessao: ack._session, sim: toSim };
}
const pub = () => consolidar.run({}).payload;
const st = () => pub().estacoes;
const O = "unidade1-grupo1";

ciclo(); assert.strictEqual(st().processo.status, "AGUARDANDO"); console.log("ok  estado inicial AGUARDANDO");
let r = comando({ acao: "START", origem: O, id: "t1" }); ciclo(5);
assert.ok(r.ack.aceito && r.ack.id === "t1" && r.sessao === "s1"); // ack volta só para a sessão do remetente
assert.strictEqual(st().processo.status, "OPERANDO"); assert.strictEqual(pub().esteira.motorLigado, true);
console.log("ok  START aceito, ack só para o remetente, telemetria OPERANDO");
r = comando({ acao: "STOP", origem: O }); ciclo(5);
assert.ok(r.ack.aceito); assert.strictEqual(st().montagem.status, "AGUARDANDO"); assert.strictEqual(pub().esteira.motorLigado, false);
console.log("ok  STOP -> AGUARDANDO");
r = comando({ acao: "EMERGENCY_STOP", origem: "qualquer" }); ciclo(5);
assert.ok(r.ack.aceito); assert.ok(Object.values(st()).every(s => s.status === "EMERGENCIA"));
console.log("ok  EMERGENCY_STOP aceito de qualquer origem -> todas EMERGENCIA");
r = comando({ acao: "START", origem: O }); ciclo(5);
assert.strictEqual(st().processo.status, "EMERGENCIA"); console.log("ok  START bloqueado durante emergência (regra do simulador)");
r = comando({ acao: "RESET", origem: O }); ciclo(5);
assert.ok(r.ack.aceito); assert.strictEqual(st().processo.status, "AGUARDANDO"); console.log("ok  RESET limpa a emergência");

r = comando({ acao: "START", origem: "hacker" }); assert.strictEqual(r.ack.aceito, false); assert.match(r.ack.motivo, /origem/);
r = comando({ acao: "START" }); assert.strictEqual(r.ack.aceito, false);
r = comando({ acao: "EXPLODIR", origem: O }); assert.strictEqual(r.ack.aceito, false); assert.match(r.ack.motivo, /desconhecida/);
console.log("ok  origem inválida / ausente / ação desconhecida rejeitadas com ack");
assert.strictEqual(validar.run({ payload: { roboUR: {}, estacoes: {} } }), null);
assert.strictEqual(validar.run({ payload: { tipo: "ack", acao: "START" } }), null);
assert.strictEqual(validar.run({ payload: { foo: 1 } }), null);
assert.strictEqual(validar.run({ payload: "lixo{" }), null);
console.log("ok  eco de telemetria/ack e lixo são descartados");
const [v] = validar.run({ payload: JSON.stringify({ acao: "STOP", origem: O }) }); assert.ok(v); console.log("ok  payload string JSON aceito");

ENV.WS_TOKEN = "segredo";
assert.match(comando({ acao: "START", origem: O }).ack.motivo, /token/);
assert.ok(comando({ acao: "START", origem: O, token: "segredo" }).ack.aceito);
assert.ok(comando({ acao: "EMERGENCY_STOP" }).ack.aceito); delete ENV.WS_TOKEN;
console.log("ok  WS_TOKEN opcional (E-Stop continua sempre aceito)");

ENV.INPUT_MODE = "CLP"; r = comando({ acao: "START", origem: O });
assert.strictEqual(r.ack.aceito, false); assert.strictEqual(r.sim, null); assert.match(r.ack.motivo, /somente leitura/);
ENV.INPUT_MODE = "SIMULADOR"; console.log("ok  modo CLP: nada é escrito, ack aceito=false");

const antes = pub().pedidoAtual; gravar.run({ payload: { trackingCode: "OP7", componentId: 2 } });
assert.strictEqual(pub().pedidoAtual.trackingCode, "OP7"); assert.strictEqual(antes, null); console.log("ok  pedido do Elipse entra na telemetria");
assert.strictEqual(gate.run({}), null); ENV.ELIPSE_ENABLED = "true"; assert.ok(gate.run({}).url.includes("/api/Events/order/current"));
console.log("ok  Elipse só consultado com ELIPSE_ENABLED=true");

const t = pub(); for (const k of ["timestamp", "roboUR", "esteira", "estacoes", "pedidoAtual"]) assert.ok(k in t);
assert.deepStrictEqual(Object.keys(t.estacoes).sort(), ["estoque", "expedicao", "montagem", "processo"]);
console.log("ok  contrato da telemetria completo (4 estações)");

const ids = new Set([...ING, ...SPA, ...NUV].map(n => n.id)); assert.strictEqual(ids.size, ING.length + SPA.length + NUV.length, "ids duplicados");
for (const n of SPA) { for (const w of (n.wires || []).flat()) assert.ok(ids.has(w), "wire órfão " + w); for (const l of (n.links || [])) assert.ok(ids.has(l), "link órfão " + l); }
const lo = ING.find(n => n.id === "spa_lo_amostra"), li = SPA.find(n => n.id === "spa_li_amostra");
assert.ok(lo.links.includes(li.id) && li.links.includes(lo.id)); assert.ok(!SPA.concat(ING, NUV).some(n => n.type === "s7 out"));
console.log("ok  links entre as abas íntegros, sem wires órfãos, sem s7 out");

// ------------------------------------------------------------------ TRILHO 5: comandos do API Gateway G5 via MQTT
const nuvem = mk(SPA, "validarComandoNuvem");
function cmdNuvem(env) {                              // mqtt in -> validarComandoNuvem -> aplicarComando
    const out = nuvem.run({ payload: JSON.stringify(env), topic: "industria40/telemetry/commands" });
    if (!out) return { dup: true };
    const [ok, nack] = out;
    if (!ok) return { ackMqtt: nack.payload, sim: null };
    const [toSim, wsAck, mqttAck] = aplicar.run(ok);
    if (toSim) sim.run(toSim);
    return { ackMqtt: mqttAck && mqttAck.payload, wsAck, sim: toSim };
}
const agora = () => new Date().toISOString();
const daqui = (s) => new Date(Date.now() + s * 1000).toISOString();
const env5 = (o) => Object.assign({ command_id: "c-" + Math.random().toString(36).slice(2), parameters: {},
    requested_by: "operator.grupo1", role: "OPERATOR", timestamp: agora(), expires_at: daqui(10) }, o);

comando({ acao: "RESET", origem: O }); ciclo(5);
r = cmdNuvem(env5({ command: "START" })); ciclo(5);
assert.ok(r.ackMqtt.aceito && r.wsAck === null, "ack de comando da nuvem vai por MQTT, não por WebSocket");
assert.strictEqual(st().processo.status, "OPERANDO"); console.log("ok  G5: START do OPERATOR chega ao simulador, ack por MQTT");

r = cmdNuvem(env5({ command: "STOP", role: "ENGINEER", requested_by: "engineer.grupo1" }));
assert.strictEqual(r.ackMqtt.aceito, false); assert.match(r.ackMqtt.motivo, /ENGINEER/);
r = cmdNuvem(env5({ command: "START", role: "MANAGER" })); assert.strictEqual(r.ackMqtt.aceito, false);
console.log("ok  G5: ENGINEER e MANAGER não comandam (matriz do roteiro, CMD_ROLES)");

r = cmdNuvem(env5({ command: "STOP", timestamp: daqui(-30), expires_at: daqui(-20) }));
assert.strictEqual(r.ackMqtt.aceito, false); assert.match(r.ackMqtt.motivo, /expirado/);
console.log("ok  G5: comando comum expirado é descartado");

nuvem.warns.length = 0;
const e = env5({ command: "EMERGENCY", role: "MANAGER", requested_by: "manager.grupo1", emergency_override: true, expires_at: null, timestamp: daqui(-3600) });
r = cmdNuvem(e); ciclo(5);
assert.ok(r.ackMqtt.aceito); assert.ok(Object.values(st()).every(x => x.status === "EMERGENCIA"));
assert.ok(nuvem.warns.some(w => /AUDITORIA EMERGENCY_STOP/.test(w) && /perfil=MANAGER/.test(w)));
console.log("ok  G5: EMERGENCY_STOP de qualquer perfil (exceção), nunca expira, registrado em log");

assert.ok(cmdNuvem(e).dup); console.log("ok  G5: reentrega do mesmo command_id é ignorada");
r = cmdNuvem(env5({ command: "DESTRUIR" })); assert.match(r.ackMqtt.motivo, /desconhecida/);
assert.strictEqual(nuvem.run({ payload: "lixo{" }), null); console.log("ok  G5: ação desconhecida / lixo rejeitados");

ENV.EMERGENCY_ANY_ROLE = "false";
r = cmdNuvem(env5({ command: "EMERGENCY", role: "MANAGER", expires_at: null })); assert.strictEqual(r.ackMqtt.aceito, false);
delete ENV.EMERGENCY_ANY_ROLE; console.log("ok  G5: exceção da emergência pode ser desligada (EMERGENCY_ANY_ROLE=false)");

ENV.INPUT_MODE = "CLP"; r = cmdNuvem(env5({ command: "EMERGENCY", expires_at: null }));
assert.strictEqual(r.ackMqtt.aceito, false); assert.strictEqual(r.sim, null); assert.match(r.ackMqtt.motivo, /somente leitura/);
ENV.INPUT_MODE = "SIMULADOR"; console.log("ok  G5: modo CLP continua somente leitura (ack aceito=false)");
comando({ acao: "RESET", origem: O }); ciclo(5);

// ------------------------------------------------------------------ correções: modo desconhecido, segurança, dado velho
delete ENV.INPUT_MODE; delete G.edge_input_mode;
r = comando({ acao: "EMERGENCY_STOP" }); assert.strictEqual(r.ack.aceito, false); assert.strictEqual(r.sim, null);
assert.strictEqual(r.ack.modo, "DESCONHECIDO"); ENV.INPUT_MODE = "SIMULADOR"; console.log("ok  modo desconhecido: comando recusado");

const amostra = (seg) => ({ payload: { stations: { processo: { seguranca_ok: seg } }, buttons: {}, flags: {} } });
montar.run(amostra(false)); assert.strictEqual(st().processo.segurancaOK, false); assert.strictEqual(st().montagem.segurancaOK, null);
montar.run(amostra(true)); assert.strictEqual(st().processo.segurancaOK, true); console.log("ok  segurancaOK por estação");
assert.strictEqual(pub().stale, false); G.telemetria_lida_em = Date.now() - 10000;
assert.strictEqual(pub().stale, true); assert.ok(pub().ultimaLeitura); console.log("ok  sem leitura nova -> stale=true");

const broker = mk(NUV, "validarComandoBroker");
function cmdBroker(c) {
    const out = broker.run({ payload: JSON.stringify(c) }); if (!out) return null;
    const [ok, nack] = out; if (!ok) return { ack: nack.payload };
    const [toSim, ws, mq, nuvemAck] = aplicar.run(ok); assert.ok(ws === null && mq === null);
    return { ack: nuvemAck.payload, sim: toSim };
}
assert.ok(cmdBroker({ acao: "START", origem: O, id: "b1" }).ack.aceito);
assert.strictEqual(cmdBroker({ acao: "START", origem: "hacker" }).ack.aceito, false);
assert.strictEqual(cmdBroker({ tipo: "erro", acao: "START" }), null);
ENV.INPUT_MODE = "CLP"; r = cmdBroker({ acao: "EMERGENCY_STOP", origem: O });
assert.strictEqual(r.ack.aceito, false); assert.strictEqual(r.sim, null); ENV.INPUT_MODE = "SIMULADOR";
console.log("ok  broker da nuvem: valida origem, responde ao broker e não escreve no CLP");

// ------------------------------------------------------------------ contadores dos magazines
const MAG = JSON.parse(fs.readFileSync(path.join(ROOT, "flow_magazines.json"), "utf8"));
const gravarMag = mk(MAG, "gravarMagazine");
const ler = (estacao, v) => gravarMag.run(mk(MAG, "estação " + estacao).run({ payload: { magazine: v } }));

ENV.INPUT_MODE = "SIMULADOR"; delete G.magazines; ciclo(2);
assert.deepStrictEqual(Object.values(st()).map(x => x.magazine), [8, 6, 4, 2]);
assert.ok(Object.values(st()).every(x => x.magazineOrigem === "SIMULADOR" && x.magazineStale === false));
console.log("ok  magazines no simulador, marcados como SIMULADOR");

G.edge_input_mode = "CLP";                       // troca para o CLP: valor simulado não pode aparecer
assert.ok(Object.values(st()).every(x => x.magazine === 0 && x.magazineOrigem === null));
console.log("ok  modo CLP sem leitura: origem null (valor simulado não vaza)");

ler("estoque", 5); ler("montagem", 0);
assert.strictEqual(st().estoque.magazine, 5); assert.strictEqual(st().estoque.magazineOrigem, "CLP");
assert.strictEqual(st().montagem.magazine, 0); assert.strictEqual(st().montagem.magazineOrigem, "CLP");
assert.strictEqual(st().processo.magazineOrigem, null);
console.log("ok  leitura do CLP por estação; zero lido é diferente de sem leitura");

for (const ruim of [-1, 256, 1.5, "3", null, undefined]) ler("estoque", ruim);
assert.strictEqual(st().estoque.magazine, 5); console.log("ok  leitura inválida é ignorada");

G.magazines.estoque.lidoEm = Date.now() - 10000;
assert.strictEqual(st().estoque.magazine, 5); assert.strictEqual(st().estoque.magazineStale, true);
console.log("ok  CLP parado: mantém o último valor e marca como antigo");

G.edge_input_mode = "SIMULADOR"; delete G.magazines; ler("estoque", 7);
assert.strictEqual(G.magazines, undefined); console.log("ok  leitura do CLP é ignorada fora do modo CLP");

assert.strictEqual(MAG.find(n => n.type === "tab").disabled, true);
assert.ok(MAG.filter(n => n.type === "s7 endpoint").every(n => n.z === "mag_tab"));
assert.ok(!MAG.some(n => n.type === "s7 out"));
const todos = [...ING, ...SPA, ...NUV, ...MAG]; assert.strictEqual(new Set(todos.map(n => n.id)).size, todos.length);
console.log("ok  aba de magazines vem desligada, só leitura, sem ids repetidos");

// troca SIMULADOR -> CLP sem o CLP responder: o modo antigo não pode continuar valendo
ENV.INPUT_MODE = "SIMULADOR"; ciclo(2); assert.strictEqual(G.edge_input_mode, "SIMULADOR");
ENV.INPUT_MODE = "CLP"; ciclo(1); assert.strictEqual(G.edge_input_mode, "CLP");
delete ENV.INPUT_MODE;                               // a aba SPA não enxerga a variável da aba de ingestão
G.edge_input_mode = "CLP";
r = comando({ acao: "EMERGENCY_STOP" }); assert.strictEqual(r.ack.aceito, false); assert.strictEqual(r.ack.modo, "CLP");
assert.ok(Object.values(st()).every(x => x.magazineOrigem === null)); ENV.INPUT_MODE = "SIMULADOR";
console.log("ok  CLP sem resposta: modo atualizado, comando recusado e magazines sem leitura");

console.log("\nTODOS OS TESTES DO flow_spa_websocket.json PASSARAM");
