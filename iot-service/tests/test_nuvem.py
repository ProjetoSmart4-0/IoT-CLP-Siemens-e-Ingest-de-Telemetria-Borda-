"""Broker WebSocket e ponte MQTT (PUBACK só depois de gravar)."""
import asyncio
import json
import logging
import time

import jwt

from test_app import msg  # noqa: F401,I001  (primeiro: define as variáveis de ambiente do teste)

import app as svc
import broker


class Sock:
    def __init__(self):
        self.recebidas, self.fechado = [], None

    async def send_text(self, texto):
        self.recebidas.append(json.loads(texto))

    async def close(self, code=1000, reason=""):
        self.fechado = code


def _token(usuario, papel, segundos=600, segredo="segredo-de-teste"):
    return jwt.encode({"sub": usuario, "role": papel, "exp": int(time.time()) + segundos}, segredo, algorithm="HS256")


def test_broker_autentica_so_com_chave_de_ingestao_ou_jwt():
    hub = broker.hub                                           # o configurado pelo app.py
    assert hub.identificar("chave-borda").agente
    op = hub.identificar(_token("operator.grupo1", "OPERATOR"))
    assert not op.agente and op.papel == "OPERATOR" and op.origem() == "unidade1-grupo1"
    for ruim in (None, "", "unidade1-grupo1", _token("x", "ADMIN", segredo="outro"),
                 _token("operator.grupo1", "OPERATOR", segundos=-3600),
                 jwt.encode({"sub": "sem-perfil"}, "segredo-de-teste", algorithm="HS256")):
        assert hub.identificar(ruim) is None


def test_broker_roteamento_e_perfis():
    async def cenario():
        hub = broker.hub
        hub.conexoes.clear()
        agente, s_op, s_man, s_eng = Sock(), Sock(), Sock(), Sock()
        t_op = _token("operator.grupo1", "OPERATOR")
        op = hub.identificar(t_op)
        man = hub.identificar(_token("manager.grupo2", "MANAGER"))
        eng = hub.identificar(_token("engenheiro", "ENGINEER"))
        for sessao, sock in ((op, s_op), (man, s_man), (eng, s_eng)):
            await hub.conectar(sessao, sock)
        await hub.receber(op, '{"acao":"START","id":"1"}')
        assert s_op.recebidas[-1]["mensagem"] == "Agente offline"
        ag = hub.identificar("chave-borda")
        await hub.conectar(ag, agente)
        await hub.receber(op, '{"acao":"STOP","origem":"unidade1-grupo5","token":"x"}')
        assert agente.recebidas == [{"acao": "STOP", "origem": "unidade1-grupo1"}]
        # perfis: matriz do roteiro (MANAGER não lê nem comanda; ENGINEER lê, não comanda)
        await hub.receber(man, '{"acao":"START"}')
        await hub.receber(eng, '{"acao":"STOP"}')
        assert "MANAGER" in s_man.recebidas[-1]["mensagem"] and "ENGINEER" in s_eng.recebidas[-1]["mensagem"]
        assert len(agente.recebidas) == 1
        await hub.receber(man, '{"acao":"EMERGENCY_STOP"}')    # emergência: qualquer perfil logado
        assert agente.recebidas[-1] == {"acao": "EMERGENCY_STOP", "origem": "unidade1-grupo2"}
        await hub.receber(ag, '{"estacoes":{}}')
        assert s_op.recebidas[-1] == {"estacoes": {}} == s_eng.recebidas[-1]
        assert {"estacoes": {}} not in s_man.recebidas and agente.recebidas[-1]["acao"] == "EMERGENCY_STOP"
        await hub.receber(ag, '{"tipo":"ack","aceito":true}')
        assert s_man.recebidas[-1]["tipo"] == "ack"
        # mesmo token de novo: a conexão antiga cai com 4002 e não derruba a nova
        novo = Sock()
        await hub.conectar(hub.identificar(t_op), novo)
        assert s_op.fechado == 4002
        hub.desconectar(op, s_op)
        assert hub.conexoes[op.chave][1] is novo and t_op not in hub.conexoes
        # token que expira com a conexão aberta: é desconectado e não recebe nem comanda
        eng.expira = time.time() - 1
        antes = len(s_eng.recebidas)
        await hub.receber(ag, '{"estacoes":{}}')
        assert s_eng.fechado == 4001 and len(s_eng.recebidas) == antes and eng.chave not in hub.conexoes
        hub.conexoes.clear()
    asyncio.run(cenario())


def test_comando_comum_sem_grupo_no_usuario_e_recusado():
    async def cenario():
        hub = broker.hub
        hub.conexoes.clear()
        agente, sock = Sock(), Sock()
        await hub.conectar(hub.identificar("chave-borda"), agente)
        adm = hub.identificar(_token("admin", "ADMIN"))
        await hub.conectar(adm, sock)
        await hub.receber(adm, '{"acao":"START"}')
        assert agente.recebidas == [] and "grupo" in sock.recebidas[-1]["mensagem"]
        hub.conexoes.clear()
    asyncio.run(cenario())


def test_sem_configuracao_ninguem_entra():
    assert broker.Hub().identificar("qualquer") is None


class Cliente:
    def __init__(self):
        self.acks = []

    def ack(self, mid, qos):
        self.acks.append(mid)


class Msg:
    topic, qos = "t", 1

    def __init__(self, mid, corpo):
        self.mid, self.payload = mid, json.dumps(corpo).encode()


class RepoInstavel:
    def __init__(self, falhas, erro):
        self.falhas, self.erro, self.gravadas = falhas, erro, 0

    def insert_many(self, items):
        if self.falhas:
            self.falhas -= 1
            raise self.erro
        self.gravadas += len(items)
        return len(items), 0


def _processar(repo, ponte_cliente, mid=7):
    ponte = svc.MqttBridge(repo)
    ponte.client = ponte_cliente
    ponte._parar.wait = lambda _t: False                       # sem esperar de verdade
    ponte._on_message(ponte_cliente, None, Msg(mid, msg("m-00000001")))
    assert ponte_cliente.acks == []                            # nada confirmado antes de gravar
    ponte._gravar_e_confirmar(*ponte._fila.get_nowait())


def test_puback_so_depois_de_gravar():
    repo, cli = RepoInstavel(2, ConnectionError("banco fora")), Cliente()
    _processar(repo, cli)
    assert repo.gravadas == 1 and cli.acks == [7]


def test_erro_permanente_do_banco_nao_trava_a_fila():
    erro = Exception("overflow")
    erro.pgcode = "22003"
    repo, cli = RepoInstavel(1, erro), Cliente()
    _processar(repo, cli)
    assert repo.gravadas == 0 and cli.acks == [7]


def test_desconexao_deixa_para_o_broker_reentregar():
    repo, cli = RepoInstavel(0, None), Cliente()
    ponte = svc.MqttBridge(repo)
    ponte.client = cli
    ponte._on_message(cli, None, Msg(9, msg("m-00000001")))
    ponte._on_disconnect(cli, None, None, 1, None)
    ponte._gravar_e_confirmar(*ponte._fila.get_nowait())
    assert cli.acks == [] and repo.gravadas == 0


def test_velocidade_alta_nao_estoura_a_coluna():
    assert svc._coluna_velocidade(1200) is None and svc._coluna_velocidade(999.99) == 999.99
    assert svc._coluna_velocidade(999.999) is None and svc.TelemetryIn.model_validate(msg("m-00000001", belt_speed=1200))


def test_token_nao_aparece_no_log():
    r = logging.LogRecord("uvicorn.error", 20, "x", 1, '%s - "WebSocket %s" [accepted]',
                          ("1.2.3.4", "/ws?token=segredo123"), None)
    broker._SemToken().filter(r)
    assert "segredo123" not in r.getMessage() and "token=***" in r.getMessage() and len(r.args) == 2
