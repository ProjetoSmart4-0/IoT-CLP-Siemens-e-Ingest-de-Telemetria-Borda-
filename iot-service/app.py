"""
iot-service — Microsserviço de Ingestão de Telemetria (Grupo 1 · SMART 4.0 · Planta N2)
=======================================================================================
Recebe a telemetria publicada pelo gateway Node-RED (CLP Siemens S7-1200) e grava
na tabela `telemetry_logs` do Neon Serverless Postgres.

Duas formas de entrada (ambas usam a MESMA função de gravação):
1. Assinante MQTT  (MQTT_SUBSCRIBE=true) — escuta `industria40/telemetry/data` no HiveMQ Cloud.
2. HTTP            POST /api/v1/telemetry/ingest  (lote ou mensagem única, header X-API-Key).

Idempotência: cada mensagem traz `msg_id` gerado na borda. Mensagens reenviadas após uma
queda de rede (store-and-forward) NÃO são gravadas duas vezes.

Integração com o API Gateway do Grupo 5 (https://smart40-auth-gateway.onrender.com):
  O front faz login no gateway (/api/auth/login), recebe um JWT e chama o gateway com
  "Authorization: Bearer <token>". O gateway confere o perfil e repassa a chamada para
  /api/v1/telemetry/... deste serviço com o MESMO cabeçalho. Aqui o token é validado de novo
  com o JWT_SECRET compartilhado (defesa em profundidade: a URL pública do Render/Cloud Run
  também pode ser chamada direto, sem passar pelo gateway).

Rotas (contrato openapi-spec.yaml, prefixo /api/v1). Perfis: ver RBAC_PROFILE abaixo.
  GET  /                             -> painel de teste HTML (painel-teste/painel-teste-botoes.html)
  GET  /health                       -> teste do banco (503 se o banco cair)
  GET  /health/live                  -> liveness (não toca no banco; usado pelo Render)
  GET  /api/v1/telemetry             -> índice do serviço (sem JWT)
  POST /api/v1/telemetry/ingest      -> borda/bridge   (X-API-Key)
  GET  /api/v1/telemetry/whoami      -> qualquer perfil logado (diagnóstico da integração)
  GET  /api/v1/telemetry/status      -> ROLES_READ (JWT)
  GET  /api/v1/telemetry/history     -> ROLES_READ (JWT)
  POST /api/v1/telemetry/commands    -> ROLES_COMMAND (JWT); EMERGENCY_STOP: qualquer perfil logado
                                        (503 se o broker MQTT não confirmar a entrega)
  POST /api/v1/telemetry/log         -> formato simples da Sprint 3 (X-API-Key)
  WS   /ws?token=...  (ou /?token=)  -> broker WebSocket (broker.py): INGEST_API_KEY ou JWT

Executar localmente:
  pip install -r requirements.txt
  uvicorn app:app --reload --port 8080       (docs interativas em http://localhost:8080/docs)
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import secrets
import ssl
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple, Union

import jwt
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

import broker

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s [iot-service] %(message)s")
log = logging.getLogger("iot-service")

# =============================================================================
# CONFIGURAÇÃO (tudo via variáveis de ambiente — nunca coloque segredos no código)
# =============================================================================
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://admin_40:senha_segura_40@localhost:5432/industria40_db")
AUTH_ENABLED = os.getenv("AUTH_ENABLED", "true").lower() == "true"
JWT_SECRET = os.getenv("JWT_SECRET", "")
JWT_ALGORITHM = os.getenv("JWT_ALGORITHM", "HS256")
JWT_AUDIENCE = os.getenv("JWT_AUDIENCE", "").strip() or None   # só valida "aud" se for definido
JWT_ISSUER = os.getenv("JWT_ISSUER", "").strip() or None       # só valida "iss" se for definido
JWT_LEEWAY_SECONDS = int(os.getenv("JWT_LEEWAY_SECONDS", "30"))  # tolerância de relógio gateway x serviço
INGEST_API_KEY = os.getenv("INGEST_API_KEY", "")

MQTT_SUBSCRIBE = os.getenv("MQTT_SUBSCRIBE", "false").lower() == "true"
MQTT_HOST = os.getenv("MQTT_HOST", "")
MQTT_PORT = int(os.getenv("MQTT_PORT", "8883"))
MQTT_TLS = os.getenv("MQTT_TLS", "true").lower() == "true"
MQTT_USER = os.getenv("MQTT_USER", "")
MQTT_PASSWORD = os.getenv("MQTT_PASSWORD", "")
MQTT_CLIENT_ID = os.getenv("MQTT_CLIENT_ID", "iot-service-grupo1")
MQTT_TOPIC_DATA = os.getenv("MQTT_TOPIC_DATA", "industria40/telemetry/data")
MQTT_TOPIC_COMMANDS = os.getenv("MQTT_TOPIC_COMMANDS", "industria40/telemetry/commands")

# Se a última telemetria tiver mais que isso, consideramos a borda DESCONECTADA
EDGE_STALE_SECONDS = int(os.getenv("EDGE_STALE_SECONDS", "15"))
CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()]

# -----------------------------------------------------------------------------
# MATRIZ DE PERFIS (RBAC) — precisa ser IGUAL à do API Gateway do Grupo 5.
#   RBAC_PROFILE=roteiro (padrão): a matriz do roteiro, que o gateway do G5 aplica.
#                                  MANAGER não lê telemetria; ENGINEER não envia comandos.
#   RBAC_PROFILE=g1              : a matriz proposta pelo G1 na Sprint 1 (D-G1, parecer do OpenAPI).
#   ROLES_READ / ROLES_COMMAND   : listas explícitas (ex.: "OPERATOR,ADMIN"); têm prioridade.
# EMERGENCY_STOP é exceção: qualquer perfil logado pode pedir, com registro em log (acordo com o G5).
# -----------------------------------------------------------------------------
RBAC_PRESETS = {
    "roteiro": ({"OPERATOR", "ENGINEER", "ADMIN"}, {"OPERATOR", "ADMIN"}),
    "g1": ({"OPERATOR", "ENGINEER", "MANAGER", "ADMIN"}, {"OPERATOR", "ENGINEER", "ADMIN"}),
}
RBAC_PROFILE = os.getenv("RBAC_PROFILE", "roteiro").strip().lower()
if RBAC_PROFILE not in RBAC_PRESETS:
    raise RuntimeError(f"RBAC_PROFILE inválido: {RBAC_PROFILE!r} (use 'roteiro' ou 'g1')")


def _roles_env(name: str, default: set) -> set:
    raw = os.getenv(name, "").strip()
    return {r.strip().upper() for r in raw.split(",") if r.strip()} if raw else set(default)


ROLES_READ = _roles_env("ROLES_READ", RBAC_PRESETS[RBAC_PROFILE][0])
ROLES_COMMAND = _roles_env("ROLES_COMMAND", RBAC_PRESETS[RBAC_PROFILE][1])
EMERGENCY_ANY_ROLE = os.getenv("EMERGENCY_ANY_ROLE", "true").lower() == "true"
EMERGENCY_COMMANDS = {"EMERGENCY", "EMERGENCY_STOP"}
# Comandos comuns expiram: a borda descarta um START que chegue atrasado (ex.: broker reentregou).
COMMAND_TTL_SECONDS = int(os.getenv("COMMAND_TTL_SECONDS", "10"))

MachineState = Literal["STOPPED", "RUNNING", "PAUSED", "EMERGENCY", "ALARM"]  # = ENUM do banco


# =============================================================================
# MODELOS (contrato da mensagem Borda -> Nuvem)
# =============================================================================
class Buttons(BaseModel):
    start_pressed: bool = False
    stop_pressed: bool = False
    emergency_pressed: bool = False
    reset_pressed: bool = False


class TelemetryIn(BaseModel):
    """Mensagem publicada pelo Node-RED. Campos extras (stations, flags...) são aceitos
    e preservados integralmente em raw_payload (JSONB)."""
    model_config = ConfigDict(extra="allow")

    schema_version: str = Field("1.0", pattern=r"^1\.\d+$", description="Versão do contrato (contracts/events). Só aceita 1.x")
    msg_id: str = Field(..., min_length=8, max_length=120, description="Chave de idempotência gerada na borda")
    machine_id: str = Field("SMART-40-PLANTA-N2", max_length=60)
    timestamp: datetime = Field(..., description="Momento da LEITURA no CLP (não o da gravação)")
    machine_state: MachineState
    # A coluna é NUMERIC(5,2); acima de 999,99 o valor fica só em raw_payload (ver _coluna_velocidade).
    belt_speed: Optional[float] = Field(None, ge=0, le=1_000_000)
    buttons: Buttons = Buttons()
    event: Optional[str] = None
    seq: Optional[int] = None
    buffered: bool = False

    @field_validator("timestamp")
    @classmethod
    def _ensure_tz(cls, v: datetime) -> datetime:
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


class TelemetryLogIn(BaseModel):
    """Formato simples pedido no guia da Sprint 3 (POST /api/v1/telemetry/log)."""
    machine_id: str = Field(..., min_length=1, max_length=60)
    belt_speed: Optional[float] = Field(None, ge=0, le=1_000_000)
    is_running: bool
    created_at: Optional[datetime] = None
    msg_id: Optional[str] = Field(None, min_length=8, max_length=120)

    def to_telemetry(self) -> TelemetryIn:
        quando = self.created_at or datetime.now(timezone.utc)
        msg_id = self.msg_id
        if not msg_id:
            if self.created_at:      # mesmo registro reenviado = mesma chave (não duplica)
                base = f"{self.machine_id}|{self.created_at.isoformat()}|{self.belt_speed}|{self.is_running}"
                msg_id = "log-" + hashlib.sha256(base.encode()).hexdigest()[:32]
            else:
                msg_id = "log-" + uuid.uuid4().hex
        return TelemetryIn(msg_id=msg_id, machine_id=self.machine_id, timestamp=quando,
                           machine_state="RUNNING" if self.is_running else "STOPPED",
                           belt_speed=self.belt_speed, belt_running=self.is_running, source="LOG_API")


class IngestResult(BaseModel):
    received: int
    inserted: int
    duplicates: int


class MachineCommand(BaseModel):
    model_config = ConfigDict(extra="allow")
    command: Literal["START", "STOP", "RESET", "EMERGENCY", "EMERGENCY_STOP"]
    parameters: Optional[Dict[str, Any]] = None


# =============================================================================
# REPOSITÓRIO (acesso ao Postgres/Neon)
# =============================================================================
INSERT_SQL = """
INSERT INTO telemetry_logs
    (timestamp, machine_state, belt_speed, start_button_pressed, stop_button_pressed,
     emergency_pressed, reset_pressed, raw_payload)
SELECT %s, %s::machine_state, %s, %s, %s, %s, %s, %s::jsonb
WHERE NOT EXISTS (SELECT 1 FROM telemetry_logs WHERE raw_payload->>'msg_id' = %s)
ON CONFLICT DO NOTHING
RETURNING id;
"""
# WHERE NOT EXISTS  -> evita duplicata mesmo sem o índice único (mais lento)
# ON CONFLICT       -> garantia forte quando a migração 001 (índice único em msg_id) existir

SELECT_COLS = """id, timestamp, machine_state::text AS machine_state, belt_speed,
                 start_button_pressed, stop_button_pressed, emergency_pressed, reset_pressed, raw_payload"""


def _coluna_velocidade(v: Optional[float]) -> Optional[float]:
    """NUMERIC(5,2) aceita até 999,99. Valores maiores (ex.: RPM) ficam apenas no raw_payload."""
    return v if v is None or round(v, 2) <= 999.99 else None


class PostgresRepository:
    def __init__(self, dsn: str):
        self.dsn = dsn
        self._pool = None
        self._lock = threading.Lock()

    def _get_pool(self):
        from psycopg2.pool import ThreadedConnectionPool
        with self._lock:
            if self._pool is None:
                self._pool = ThreadedConnectionPool(1, 5, dsn=self.dsn, connect_timeout=10)
            return self._pool

    def _run(self, fn):
        """Executa fn(cursor) numa transação. Se o Neon derrubou a conexão ociosa
        (scale-to-zero), descarta a conexão e tenta mais uma vez."""
        import psycopg2
        from psycopg2.extras import RealDictCursor
        for attempt in (1, 2):
            pool = self._get_pool()
            conn = pool.getconn()
            broken = False
            try:
                with conn:
                    with conn.cursor(cursor_factory=RealDictCursor) as cur:
                        return fn(cur)
            except (psycopg2.OperationalError, psycopg2.InterfaceError):
                broken = True
                if attempt == 2:
                    raise
                log.warning("Conexão com o banco perdida; reconectando...")
            finally:
                pool.putconn(conn, close=broken)

    def insert_many(self, items: List[TelemetryIn]) -> Tuple[int, int]:
        def work(cur):
            inserted = 0
            for t in items:
                raw = t.model_dump(mode="json")
                cur.execute(INSERT_SQL, (
                    t.timestamp, t.machine_state, _coluna_velocidade(t.belt_speed),
                    t.buttons.start_pressed, t.buttons.stop_pressed,
                    t.buttons.emergency_pressed, t.buttons.reset_pressed,
                    json.dumps(raw, ensure_ascii=False), t.msg_id))
                if cur.fetchone():
                    inserted += 1
            return inserted
        inserted = self._run(work)
        return inserted, len(items) - inserted

    def latest(self, machine_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        def work(cur):
            if machine_id:
                cur.execute(f"SELECT {SELECT_COLS} FROM telemetry_logs WHERE raw_payload->>'machine_id' = %s "
                            "ORDER BY timestamp DESC LIMIT 1", (machine_id,))
            else:
                cur.execute(f"SELECT {SELECT_COLS} FROM telemetry_logs ORDER BY timestamp DESC LIMIT 1")
            return cur.fetchone()
        return self._run(work)

    def history(self, minutes: int, limit: int) -> List[Dict[str, Any]]:
        def work(cur):
            cur.execute(f"SELECT {SELECT_COLS} FROM telemetry_logs WHERE timestamp >= NOW() - %s::interval "
                        "ORDER BY timestamp DESC LIMIT %s", (f"{minutes} minutes", limit))
            return cur.fetchall()
        return self._run(work)

    def ping(self) -> bool:
        return self._run(lambda cur: (cur.execute("SELECT 1 AS ok"), cur.fetchone())[1]["ok"] == 1)


def ingest(repo, items: List[TelemetryIn]) -> IngestResult:
    """Ponto ÚNICO de gravação (usado pelo HTTP e pelo assinante MQTT)."""
    if not items:
        return IngestResult(received=0, inserted=0, duplicates=0)
    inserted, dup = repo.insert_many(items)
    if dup:
        log.info("Ignoradas %d mensagens duplicadas (reenvio pós-reconexão)", dup)
    return IngestResult(received=len(items), inserted=inserted, duplicates=dup)


# =============================================================================
# ASSINANTE MQTT (HiveMQ Cloud -> banco)
# =============================================================================
class MqttBridge:
    """Sessão persistente (clean_session=False + QoS 1) com PUBACK MANUAL: a mensagem só é
    confirmada ao broker DEPOIS de gravada no banco. Se o banco cair, tenta de novo; se o
    serviço ou a conexão cair antes da confirmação, o broker reentrega (msg_id evita duplicata)."""

    def __init__(self, repo):
        self.repo = repo
        self.client = None
        self.connected = False
        self._fila: "queue.Queue" = queue.Queue()
        self._geracao = 0                       # muda a cada desconexão
        self._parar = threading.Event()
        self._worker = None

    def start(self):
        import paho.mqtt.client as mqtt
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=MQTT_CLIENT_ID,
                                  clean_session=False, protocol=mqtt.MQTTv311, manual_ack=True)
        if MQTT_USER:
            self.client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
        if MQTT_TLS:
            self.client.tls_set(cert_reqs=ssl.CERT_REQUIRED, tls_version=ssl.PROTOCOL_TLS_CLIENT)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self._worker = threading.Thread(target=self._consumir, name="mqtt-gravador", daemon=True)
        self._worker.start()
        self.client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=30)
        self.client.loop_start()
        log.info("Assinante MQTT iniciado -> %s:%s (TLS=%s)", MQTT_HOST, MQTT_PORT, MQTT_TLS)

    def stop(self):
        self._parar.set()
        if self.client:
            self.client.loop_stop()
            self.client.disconnect()

    def publish(self, topic: str, payload: Dict[str, Any]) -> bool:
        if not (self.client and self.connected):
            return False
        info = self.client.publish(topic, json.dumps(payload), qos=1)
        if info.rc != 0:
            return False
        try:
            info.wait_for_publish(timeout=3)    # espera o PUBACK do broker
        except (RuntimeError, ValueError):
            return False
        return info.is_published()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code == 0:
            self.connected = True
            client.subscribe(MQTT_TOPIC_DATA, qos=1)
            log.info("MQTT conectado; inscrito em %s", MQTT_TOPIC_DATA)
        else:
            log.error("Falha na conexão MQTT: %s", reason_code)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.connected = False
        self._geracao += 1                      # o que não foi confirmado será reentregue
        log.warning("MQTT desconectado (%s). Reconectando automaticamente...", reason_code)

    def _on_message(self, client, userdata, msg):
        try:
            item = TelemetryIn.model_validate(json.loads(msg.payload))
        except (ValueError, ValidationError) as e:
            log.warning("Mensagem inválida descartada em %s: %s", msg.topic, str(e)[:300])
            client.ack(msg.mid, msg.qos)        # reentregar não adiantaria
            return
        # Não grava aqui: a thread de rede do MQTT precisa continuar livre (keepalive).
        self._fila.put((self._geracao, msg.mid, msg.qos, item))

    def _consumir(self):
        while not self._parar.is_set():
            try:
                entrada = self._fila.get(timeout=0.5)
            except queue.Empty:
                continue
            self._gravar_e_confirmar(*entrada)

    def _gravar_e_confirmar(self, geracao, mid, qos, item):
        espera = 1
        while geracao == self._geracao and not self._parar.is_set():
            try:
                ingest(self.repo, [item])
                break
            except Exception as e:
                if _erro_permanente(e):
                    log.error("Telemetria %s recusada pelo banco (descartada): %s", item.msg_id, e)
                    break
                log.error("Banco indisponível; %s será gravada de novo em %ss: %s", item.msg_id, espera, e)
                self._parar.wait(espera)
                espera = min(espera * 2, 30)
        else:
            return                              # sem PUBACK: o broker reentrega
        if geracao == self._geracao:
            self.client.ack(mid, qos)


def _erro_permanente(e: Exception) -> bool:
    """Classe 22 (dado inválido) e 23 (restrição) do Postgres: tentar de novo não resolve."""
    return str(getattr(e, "pgcode", "") or "")[:2] in ("22", "23")


# =============================================================================
# SEGURANÇA (JWT emitido pelo Grupo 5 + API key da borda)
# =============================================================================
def _extract_role(claims: Dict[str, Any]) -> Optional[str]:
    """O perfil pode vir com nomes diferentes conforme a biblioteca do gateway:
    role | perfil | roles[] | authorities[] (com ou sem prefixo ROLE_). Devolve em MAIÚSCULAS."""
    for key in ("role", "perfil", "profile", "roles", "perfis", "authorities"):
        val = claims.get(key)
        if isinstance(val, (list, tuple)):
            val = next((v for v in val if isinstance(v, str) and v.strip()), None)
        if isinstance(val, dict):            # ex.: {"name": "OPERATOR"}
            val = val.get("name") or val.get("role")
        if isinstance(val, str) and val.strip():
            role = val.strip().upper()
            return role[5:] if role.startswith("ROLE_") else role
    return None


def _extract_user(claims: Dict[str, Any]) -> Optional[str]:
    for key in ("sub", "username", "usuario", "user", "email", "id"):
        if claims.get(key) not in (None, ""):
            return str(claims[key])
    return None


def _decodificar_jwt(token: str) -> Dict[str, Any]:
    return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM], audience=JWT_AUDIENCE, issuer=JWT_ISSUER,
                      leeway=JWT_LEEWAY_SECONDS, options={"verify_aud": JWT_AUDIENCE is not None})


def _jwt_do_broker(token: str) -> Optional[Dict[str, Any]]:
    """Mesma validação da API, mas o WebSocket exige token válido mesmo com AUTH_ENABLED=false."""
    if not JWT_SECRET:
        return None
    try:
        claims = _decodificar_jwt(token)
    except jwt.InvalidTokenError as e:
        log.warning("WebSocket: JWT recusado: %s", type(e).__name__)
        return None
    claims["role"] = _extract_role(claims)
    claims["sub"] = _extract_user(claims)
    return claims


def get_current_user(authorization: Optional[str] = Header(None)) -> Dict[str, Any]:
    if not AUTH_ENABLED:
        return {"sub": "dev-local", "role": "ADMIN"}
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token JWT ausente",
                            headers={"WWW-Authenticate": "Bearer"})
    if not JWT_SECRET:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "JWT_SECRET não configurado")
    try:
        claims = _decodificar_jwt(authorization[7:].strip())
    except jwt.ExpiredSignatureError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token expirado", headers={"WWW-Authenticate": "Bearer"})
    except jwt.InvalidTokenError as e:
        log.warning("JWT recusado: %s", type(e).__name__)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token inválido", headers={"WWW-Authenticate": "Bearer"})
    claims["role"] = _extract_role(claims)
    claims["sub"] = _extract_user(claims)
    if not claims["role"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Token sem perfil (claim role/perfil/roles)")
    return claims


def require_roles(allowed):
    """allowed: conjunto de perfis ou função que devolve o conjunto (lida a cada chamada)."""
    def checker(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        roles = allowed() if callable(allowed) else allowed
        if user.get("role") not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"Perfil '{user.get('role')}' sem permissão")
        return user
    return checker


def require_ingest_key(x_api_key: Optional[str] = Header(None)) -> None:
    if not AUTH_ENABLED:
        return
    if not INGEST_API_KEY:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "INGEST_API_KEY não configurada")
    if not x_api_key or not secrets.compare_digest(x_api_key, INGEST_API_KEY):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "X-API-Key inválida")


# =============================================================================
# APLICAÇÃO
# =============================================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    if getattr(app.state, "repo", None) is None:      # testes podem injetar um repositório falso
        app.state.repo = PostgresRepository(DATABASE_URL)
    app.state.mqtt = None
    if MQTT_SUBSCRIBE and not (MQTT_TLS and MQTT_USER):
        log.warning("MQTT SEM TLS e/ou SEM usuário: em broker público qualquer pessoa pode ler a "
                    "telemetria, enviar dados falsos e publicar comandos. Use um broker privado.")
    if MQTT_SUBSCRIBE:
        if not MQTT_HOST:
            log.error("MQTT_SUBSCRIBE=true, mas MQTT_HOST está vazio")
        else:
            app.state.mqtt = MqttBridge(app.state.repo)
            app.state.mqtt.start()
    yield
    if app.state.mqtt:
        app.state.mqtt.stop()


SERVICE_VERSION = "0.5.0-nuvem-gratis"
app = FastAPI(title="iot-service — Telemetria SMART 4.0 (Grupo 1)", version=SERVICE_VERSION, lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["GET", "POST"],
                   allow_headers=["Authorization", "Content-Type", "X-API-Key"])
broker.instalar_filtro_de_log()      # nunca registrar o token do WebSocket
broker.configurar(
    chave_agente=INGEST_API_KEY, ler_jwt=_jwt_do_broker, tolerancia_s=JWT_LEEWAY_SECONDS,
    pode_ler=lambda papel: papel in ROLES_READ,
    pode_comandar=lambda papel, acao: papel in ROLES_COMMAND or (EMERGENCY_ANY_ROLE and acao in EMERGENCY_COMMANDS))
app.include_router(broker.router)
log.info("RBAC=%s | leitura=%s | comandos=%s | EMERGENCY_STOP de qualquer perfil=%s",
         RBAC_PROFILE, sorted(ROLES_READ), sorted(ROLES_COMMAND), EMERGENCY_ANY_ROLE)


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")


@app.middleware("http")
async def access_log(request: Request, call_next):
    """Uma linha por chamada. Ajuda a conferir o que o gateway do G5 está repassando
    (caminho, origem) e por que algo deu 401/403/404. Nunca registra o token."""
    t0 = time.perf_counter()
    response = await call_next(request)
    if request.url.path not in ("/health", "/health/live"):
        level = logging.WARNING if response.status_code in (401, 403, 404) else logging.INFO
        log.log(level, "%s %s -> %d (%.0f ms) ip=%s via=%s", request.method, request.url.path,
                response.status_code, (time.perf_counter() - t0) * 1000, _client_ip(request),
                request.headers.get("x-forwarded-host") or request.headers.get("via") or "-")
    return response


def get_repo(request: Request):
    return request.app.state.repo


def _to_status(row: Dict[str, Any]) -> Dict[str, Any]:
    raw = row.get("raw_payload") or {}
    if isinstance(raw, str):
        raw = json.loads(raw)
    ts: datetime = row["timestamp"]
    age = (datetime.now(timezone.utc) - ts).total_seconds()
    speed = row.get("belt_speed")
    if speed is None:
        speed = raw.get("belt_speed")
    speed = float(speed) if speed is not None else None
    state = row["machine_state"]
    return {
        "timestamp": ts.isoformat(),
        "machine_id": raw.get("machine_id"),
        "machine_state": state,                                           # ENUM do banco
        "system_status": "EMERGENCY_STOP" if state == "EMERGENCY" else state,  # enum do openapi-spec.yaml
        "edge_online": age <= EDGE_STALE_SECONDS,                         # p/ Grupo 4 exibir DESCONECTADO
        "age_seconds": round(age, 1),
        "buttons": {
            "start_pressed": row["start_button_pressed"],
            "stop_pressed": row["stop_button_pressed"],
            "emergency_active": row["emergency_pressed"],
            "reset_pressed": row["reset_pressed"],
        },
        "conveyor_speed_m_s": speed,
        "belt_running": raw.get("belt_running"),
        "stations": raw.get("stations"),
        "presence": raw.get("presence"),
        # --- compatibilidade com test_integration.py do professor (remover após unificar o contrato) ---
        "start_button": row["start_button_pressed"],
        "emergency_button": row["emergency_pressed"],
        "conveyor_speed": speed,
    }


@app.get("/", include_in_schema=False)
def abrir_painel():
    painel = Path(__file__).parent / "painel-teste" / "painel-teste-botoes.html"
    if not painel.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Painel de teste não encontrado")
    return FileResponse(painel)


@app.get("/health", tags=["infra"])
def health(request: Request):
    db_ok = True
    try:
        request.app.state.repo.ping()
    except Exception as e:
        db_ok = False
        log.error("Health: banco indisponível: %s", e)
    mqtt = request.app.state.mqtt
    body = {"status": "ok" if db_ok else "degraded", "database": db_ok,
            "mqtt_subscriber": None if mqtt is None else mqtt.connected}
    if not db_ok:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, body)
    return body


@app.get("/health/live", tags=["infra"])
def health_live():
    """Liveness: responde mesmo sem banco (o Render só publica o serviço se isto der 200)."""
    return {"status": "ok", "version": SERVICE_VERSION}


@app.get("/api/v1/telemetry", tags=["Grupo 1: Telemetria & CLP"])
def telemetry_index():
    """Índice público (sem dados de máquina): útil para o gateway do G5 testar a rota."""
    return {"service": "iot-service", "group": "G1", "version": SERVICE_VERSION,
            "rbac": {"profile": RBAC_PROFILE, "read": sorted(ROLES_READ), "command": sorted(ROLES_COMMAND),
                     "emergency_stop_any_authenticated_role": EMERGENCY_ANY_ROLE},
            "routes": ["GET /api/v1/telemetry/status", "GET /api/v1/telemetry/history",
                       "POST /api/v1/telemetry/commands", "GET /api/v1/telemetry/whoami"]}


@app.get("/api/v1/telemetry/whoami", tags=["Grupo 1: Telemetria & CLP"])
def telemetry_whoami(user=Depends(get_current_user)):
    """Mostra como ESTE serviço entendeu o token repassado pelo gateway (sem devolver o token)."""
    role = user.get("role")
    return {"user": user.get("sub"), "role": role, "exp": user.get("exp"),
            "can_read": role in ROLES_READ, "can_command": role in ROLES_COMMAND,
            "can_emergency_stop": EMERGENCY_ANY_ROLE or role in ROLES_COMMAND}


@app.post("/api/v1/telemetry/ingest", response_model=IngestResult, tags=["Grupo 1: Telemetria & CLP"],
          dependencies=[Depends(require_ingest_key)])
def ingest_http(payload: Union[TelemetryIn, List[TelemetryIn]] = Body(...), repo=Depends(get_repo)):
    items = payload if isinstance(payload, list) else [payload]
    if len(items) > 500:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Máximo de 500 mensagens por lote")
    return ingest(repo, items)


@app.post("/api/v1/telemetry/log", response_model=IngestResult, tags=["Grupo 1: Telemetria & CLP"],
          dependencies=[Depends(require_ingest_key)])
def telemetry_log(registro: TelemetryLogIn, repo=Depends(get_repo)):
    return ingest(repo, [registro.to_telemetry()])


@app.get("/api/v1/telemetry/status", tags=["Grupo 1: Telemetria & CLP"])
def telemetry_status(machine_id: Optional[str] = Query(None), repo=Depends(get_repo),
                     user=Depends(require_roles(lambda: ROLES_READ))):
    row = repo.latest(machine_id)
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nenhuma telemetria registrada ainda")
    return _to_status(row)


@app.get("/api/v1/telemetry/history", tags=["Grupo 1: Telemetria & CLP"])
def telemetry_history(minutes: int = Query(60, ge=1, le=10080), limit: int = Query(500, ge=1, le=5000),
                      repo=Depends(get_repo), user=Depends(require_roles(lambda: ROLES_READ))):
    rows = repo.history(minutes, limit)
    return {"count": len(rows), "items": [_to_status(r) for r in rows]}


@app.post("/api/v1/telemetry/commands", status_code=status.HTTP_202_ACCEPTED, tags=["Grupo 1: Telemetria & CLP"])
def telemetry_command(cmd: MachineCommand, request: Request, user=Depends(get_current_user)):
    """Valida, registra e publica o comando em industria40/telemetry/commands (QoS 1) para a borda.

- START/STOP/RESET: só ROLES_COMMAND; os demais recebem 403.
- EMERGENCY_STOP (ou EMERGENCY): EXCEÇÃO combinada com o Grupo 5 — qualquer perfil logado pode
      pedir, e o pedido é SEMPRE registrado em log (nível WARNING, com usuário, perfil e IP).
      A borda trata o mesmo comando como exceção (flow_spa_websocket.json, "validarComandoNuvem").
    Um comando web NUNCA substitui a emergência física, que atua direto no hardware. Fora do
    INPUT_MODE=SIMULADOR a borda é somente leitura e responde aceito=false no tópico de ack."""
    role = user.get("role")
    is_emergency = cmd.command in EMERGENCY_COMMANDS
    override = is_emergency and role not in ROLES_COMMAND
    if role not in ROLES_COMMAND and not (is_emergency and EMERGENCY_ANY_ROLE):
        log.warning("Comando %s NEGADO para %s (%s)", cmd.command, user.get("sub"), role)
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"Perfil '{role}' sem permissão para comandos")

    command = "EMERGENCY" if is_emergency else cmd.command
    now = datetime.now(timezone.utc)
    envelope = {
        "command_id": str(uuid.uuid4()),
        "command": command,
        "parameters": cmd.parameters or {},
        "requested_by": user.get("sub"),
        "role": role,
        "emergency_override": override,
        "timestamp": now.isoformat(),
        # Emergência não expira (parar é sempre o lado seguro); os demais expiram.
        "expires_at": None if is_emergency else (now + timedelta(seconds=COMMAND_TTL_SECONDS)).isoformat(),
    }
    mqtt = request.app.state.mqtt
    delivered = mqtt.publish(MQTT_TOPIC_COMMANDS, envelope) if mqtt else False
    if is_emergency:
        log.warning("AUDITORIA EMERGENCY_STOP id=%s usuario=%s perfil=%s excecao_de_perfil=%s ip=%s publicado=%s",
                    envelope["command_id"], user.get("sub"), role, override, _client_ip(request), delivered)
    else:
        log.info("Comando %s id=%s solicitado por %s (%s) - publicado=%s",
                 command, envelope["command_id"], user.get("sub"), role, delivered)
    if not delivered:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, {
            "status": "NOT_DELIVERED", **envelope, "delivered_to_broker": False,
            "note": "O broker MQTT NÃO confirmou o comando. Em emergência, use o botão físico."})
    return {"status": "ACCEPTED", **envelope, "delivered_to_broker": True,
            "note": "Comando publicado para a borda. Fora do simulador a borda é somente leitura "
                    "(ack em industria40/telemetry/commands/ack)."}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.getenv("PORT", "8080")))