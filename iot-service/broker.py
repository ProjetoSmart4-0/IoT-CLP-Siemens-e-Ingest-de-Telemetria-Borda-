"""
Broker WebSocket dentro do próprio iot-service (um único serviço grátis no Render).
Usa só as variáveis que a API já usa:

  - Node-RED da bancada (agente):  wss://<serviço>/ws?token=<INGEST_API_KEY>
  - painel / SPA:                  wss://<serviço>/ws?token=<JWT do login no gateway>

  - telemetria: do agente para quem tem perfil de leitura (ROLES_READ)
  - comandos:   perfil de comando (ROLES_COMMAND); EMERGENCY_STOP segue EMERGENCY_ANY_ROLE
  - "origem":   carimbada pelo broker a partir do usuário do JWT (ex.: operator.grupo1 -> unidade1-grupo1)
  - 4001 = token inválido ou expirado · 4002 = substituída por nova conexão com o mesmo token

O broker NÃO escreve no CLP: ele só repassa mensagens. A borda decide o que fazer.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

log = logging.getLogger("iot-service.broker")

AGENTE = "agente"
ACOES = {"START", "STOP", "RESET", "EMERGENCY_STOP"}
GRUPO = re.compile(r"grupo[-_]?([1-5])(?!\d)", re.IGNORECASE)
MAX_BYTES = 16 * 1024
TEMPO_ENVIO_S = 1.0


@dataclass
class Sessao:
    chave: str                        # identifica a conexão (nunca é o token em si)
    agente: bool = False
    usuario: str = ""
    papel: str = ""
    expira: Optional[float] = None    # claim "exp" do JWT (+ tolerância)

    def expirada(self) -> bool:
        return self.expira is not None and time.time() > self.expira

    def origem(self) -> str:
        achado = GRUPO.search(self.usuario)
        return f"unidade1-grupo{achado.group(1)}" if achado else "unidade1-sem-grupo"


class Hub:
    """Regras de autenticação e roteamento. Um "socket" só precisa de send_text() e close() assíncronos.

    chave_agente: a INGEST_API_KEY.  ler_jwt(token): devolve as claims (com "sub" e "role") ou None.
    pode_ler(papel) / pode_comandar(papel, acao): a mesma matriz de perfis da API.
    """

    def __init__(self, chave_agente: str = "", ler_jwt: Callable = lambda _t: None,
                 pode_ler: Callable = lambda _p: False, pode_comandar: Callable = lambda _p, _a: False,
                 tolerancia_s: int = 0):
        self.chave_agente, self.ler_jwt = chave_agente, ler_jwt
        self.pode_ler, self.pode_comandar = pode_ler, pode_comandar
        self.tolerancia_s = tolerancia_s
        self.conexoes: Dict[str, tuple] = {}          # chave -> (sessao, socket)

    def identificar(self, token: Optional[str]) -> Optional[Sessao]:
        if not token:
            return None
        if self.chave_agente and hmac.compare_digest(token.encode(), self.chave_agente.encode()):
            return Sessao(chave=AGENTE, agente=True)
        claims = self.ler_jwt(token)
        if not claims or not claims.get("role"):
            return None
        exp = claims.get("exp")
        return Sessao(chave=hashlib.sha256(token.encode()).hexdigest(),
                      usuario=str(claims.get("sub") or ""), papel=str(claims["role"]),
                      expira=float(exp) + self.tolerancia_s if exp else None)

    async def conectar(self, sessao: Sessao, socket) -> None:
        anterior = self.conexoes.get(sessao.chave)
        self.conexoes[sessao.chave] = (sessao, socket)
        if anterior is not None:
            await self._fechar(anterior[1], 4002, "Substituída por nova conexão")
        log.info("[conectado] %s", AGENTE if sessao.agente else f"{sessao.usuario} ({sessao.papel})")

    def desconectar(self, sessao: Sessao, socket) -> None:
        atual = self.conexoes.get(sessao.chave)
        if atual is not None and atual[1] is socket:
            del self.conexoes[sessao.chave]
            log.info("[desconectado] %s", AGENTE if sessao.agente else sessao.usuario)

    async def receber(self, sessao: Sessao, texto: str) -> None:
        if len(texto.encode()) > MAX_BYTES:
            return
        try:
            msg = json.loads(texto)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if sessao.agente:
            await self._distribuir(msg)
            return
        if sessao.expirada():
            await self._expulsar(sessao.chave)
            return
        acao = msg.get("acao")
        if acao not in ACOES:
            return
        if not self.pode_comandar(sessao.papel, acao):
            await self._erro(sessao, msg, f"perfil {sessao.papel} sem permissão para {acao}")
            return
        msg.pop("token", None)
        msg["origem"] = sessao.origem()
        if acao == "EMERGENCY_STOP":
            log.warning("AUDITORIA EMERGENCY_STOP via broker usuario=%s perfil=%s id=%s",
                        sessao.usuario, sessao.papel, msg.get("id"))
        elif msg["origem"] == "unidade1-sem-grupo":
            await self._erro(sessao, msg, "usuário sem grupo no nome (esperado algo como operator.grupo1)")
            return
        agente = self.conexoes.get(AGENTE)
        if agente is None or not await self._enviar(agente[1], json.dumps(msg, ensure_ascii=False)):
            await self._erro(sessao, msg, "Agente offline")

    async def _distribuir(self, msg: dict) -> None:
        """Do agente para os clientes. Respostas (ack) vão a todos; telemetria só a quem pode ler."""
        resposta = msg.get("tipo") in ("ack", "erro")
        saida = json.dumps(msg, ensure_ascii=False)
        envios = []
        for chave, (sessao, socket) in list(self.conexoes.items()):
            if sessao.agente:
                continue
            if sessao.expirada():
                await self._expulsar(chave)
            elif resposta or self.pode_ler(sessao.papel):
                envios.append(self._enviar(socket, saida))
        await asyncio.gather(*envios)

    async def _erro(self, sessao: Sessao, msg: dict, motivo: str) -> None:
        atual = self.conexoes.get(sessao.chave)
        if atual is not None:
            await self._enviar(atual[1], json.dumps(
                {"tipo": "erro", "id": msg.get("id"), "acao": msg.get("acao"), "mensagem": motivo},
                ensure_ascii=False))

    async def _expulsar(self, chave: str) -> None:
        atual = self.conexoes.pop(chave, None)
        if atual is not None:
            await self._fechar(atual[1], 4001, "Token expirado")

    async def _enviar(self, socket, texto: str) -> bool:
        try:                                     # um cliente lento não pode travar os outros
            await asyncio.wait_for(socket.send_text(texto), TEMPO_ENVIO_S)
            return True
        except Exception:
            return False

    async def _fechar(self, socket, codigo: int, motivo: str) -> None:
        try:
            await socket.close(code=codigo, reason=motivo)
        except Exception:
            pass


class _SemToken(logging.Filter):
    """O uvicorn registra o caminho do WebSocket com a query string: esconde o token."""
    PADRAO = re.compile(r"(token=)[^&\s\"']+")

    def filter(self, record: logging.LogRecord) -> bool:
        # troca dentro de msg/args sem mudar a quantidade de argumentos (o uvicorn conta com ela)
        limpar = lambda v: self.PADRAO.sub(r"\1***", v) if isinstance(v, str) else v
        record.msg = limpar(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(limpar(a) for a in record.args)
        return True


def instalar_filtro_de_log() -> None:
    for nome in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(nome).addFilter(_SemToken())


hub = Hub()                       # sem configuração, recusa todas as conexões


def configurar(**kwargs) -> None:
    """Chamada pelo app.py com a chave de ingestão, a leitura do JWT e a matriz de perfis."""
    global hub
    hub = Hub(**kwargs)


def _criar_router():
    router = APIRouter()

    async def atender(websocket: WebSocket):
        await websocket.accept()                 # aceita para poder devolver o código 4001
        sessao = hub.identificar(websocket.query_params.get("token"))
        if not sessao:
            await websocket.close(code=4001, reason="Token inválido")
            return
        await hub.conectar(sessao, websocket)
        try:
            while True:
                await hub.receber(sessao, await websocket.receive_text())
        except (WebSocketDisconnect, RuntimeError, KeyError):
            pass
        finally:
            hub.desconectar(sessao, websocket)

    router.add_api_websocket_route("/ws", atender)
    router.add_api_websocket_route("/", atender)
    return router


router = _criar_router()
