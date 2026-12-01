"""Integração com o API Gateway do Grupo 5 (smart40-auth-gateway).
- Matriz de perfis do roteiro (a mesma aplicada pelo gateway): MANAGER não lê; ENGINEER não comanda.
- EMERGENCY_STOP: exceção — qualquer perfil logado, sempre registrado em log.
- Tokens do gateway com nomes de claim diferentes (role / perfil / roles[] / ROLE_ prefixo / aud).
Rodar: cd iot-service && python -m pytest -q
"""
import logging
from datetime import datetime, timedelta, timezone

from test_app import EDGE, auth, client, msg  # noqa: F401,I001  (primeiro: define as variáveis de ambiente do teste)

import jwt
import pytest

import app as svc

SECRET = "segredo-de-teste"


def bearer(claims, minutes=60):
    now = datetime.now(timezone.utc)
    body = {"iat": now, "exp": now + timedelta(minutes=minutes), **claims}
    return {"Authorization": "Bearer " + jwt.encode(body, SECRET, algorithm="HS256")}


def _com_dados(c):
    c.post("/api/v1/telemetry/ingest", json=msg("m-00000001"), headers=EDGE)


# ---------------------------------------------------------------- matriz do roteiro
def test_padrao_e_a_matriz_do_roteiro():
    assert svc.RBAC_PROFILE == "roteiro"
    assert "MANAGER" not in svc.ROLES_READ and "ENGINEER" not in svc.ROLES_COMMAND


@pytest.mark.parametrize("role,esperado", [("OPERATOR", 200), ("ENGINEER", 200), ("ADMIN", 200), ("MANAGER", 403)])
def test_leitura_por_perfil(client, role, esperado):  # noqa: F811
    _com_dados(client)
    assert client.get("/api/v1/telemetry/status", headers=auth(role)).status_code == esperado
    assert client.get("/api/v1/telemetry/history", headers=auth(role)).status_code == esperado


@pytest.mark.parametrize("role,esperado", [("OPERATOR", 202), ("ADMIN", 202), ("ENGINEER", 403), ("MANAGER", 403)])
def test_comando_comum_por_perfil(client, role, esperado):  # noqa: F811
    assert client.post("/api/v1/telemetry/commands", json={"command": "START"},
                       headers=auth(role)).status_code == esperado


def test_matriz_g1_pode_ser_ativada(client, monkeypatch):  # noqa: F811
    read, cmd = svc.RBAC_PRESETS["g1"]
    monkeypatch.setattr(svc, "ROLES_READ", read)
    monkeypatch.setattr(svc, "ROLES_COMMAND", cmd)
    _com_dados(client)
    assert client.get("/api/v1/telemetry/status", headers=auth("MANAGER")).status_code == 200
    assert client.post("/api/v1/telemetry/commands", json={"command": "STOP"},
                       headers=auth("ENGINEER")).status_code == 202


# ---------------------------------------------------------------- EMERGENCY_STOP (exceção)
@pytest.mark.parametrize("role", ["OPERATOR", "ENGINEER", "MANAGER", "ADMIN", "VISITANTE"])
def test_emergency_stop_qualquer_perfil_logado(client, role, caplog):  # noqa: F811
    with caplog.at_level(logging.WARNING, logger="iot-service"):
        r = client.post("/api/v1/telemetry/commands", json={"command": "EMERGENCY_STOP"}, headers=auth(role))
    assert r.status_code == 202, r.text
    d = r.json()
    assert d["command"] == "EMERGENCY" and d["expires_at"] is None
    assert d["emergency_override"] is (role not in svc.ROLES_COMMAND)
    assert any("AUDITORIA EMERGENCY_STOP" in m and f"perfil={role}" in m for m in caplog.messages)


def test_emergency_stop_exige_login(client):  # noqa: F811
    assert client.post("/api/v1/telemetry/commands", json={"command": "EMERGENCY_STOP"}).status_code == 401


def test_emergency_stop_excecao_pode_ser_desligada(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(svc, "EMERGENCY_ANY_ROLE", False)
    r = client.post("/api/v1/telemetry/commands", json={"command": "EMERGENCY_STOP"}, headers=auth("MANAGER"))
    assert r.status_code == 403


def test_comando_comum_tem_validade(client):  # noqa: F811
    d = client.post("/api/v1/telemetry/commands", json={"command": "STOP"}, headers=auth("OPERATOR")).json()
    ts = datetime.fromisoformat(d["timestamp"]); exp = datetime.fromisoformat(d["expires_at"])
    assert timedelta(seconds=1) <= exp - ts <= timedelta(seconds=svc.COMMAND_TTL_SECONDS)


# ---------------------------------------------------------------- formatos de token do gateway
@pytest.mark.parametrize("claims", [
    {"sub": "operator.grupo1", "role": "OPERATOR"},
    {"sub": "operator.grupo1", "role": "operator"},
    {"username": "operator.grupo1", "perfil": "OPERATOR"},
    {"sub": "operator.grupo1", "roles": ["OPERATOR"]},
    {"sub": "operator.grupo1", "authorities": ["ROLE_OPERATOR"]},
    {"sub": "operator.grupo1", "role": "OPERATOR", "aud": "smart40", "iss": "smart40-auth-gateway"},
])
def test_formatos_de_claim(client, claims):  # noqa: F811
    r = client.get("/api/v1/telemetry/whoami", headers=bearer(claims))
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "OPERATOR" and r.json()["user"] == "operator.grupo1"


def test_token_sem_perfil_403(client):  # noqa: F811
    assert client.get("/api/v1/telemetry/whoami", headers=bearer({"sub": "x"})).status_code == 403


def test_tolerancia_de_relogio(client):  # noqa: F811
    # expirou há 10 s: dentro da tolerância de 30 s entre gateway e serviço
    now = datetime.now(timezone.utc)
    tok = jwt.encode({"sub": "a", "role": "ADMIN", "exp": now - timedelta(seconds=10)}, SECRET, algorithm="HS256")
    assert client.get("/api/v1/telemetry/whoami", headers={"Authorization": f"Bearer {tok}"}).status_code == 200


def test_whoami_informa_permissoes(client):  # noqa: F811
    d = client.get("/api/v1/telemetry/whoami", headers=auth("MANAGER")).json()
    assert d == {**d, "role": "MANAGER", "can_read": False, "can_command": False, "can_emergency_stop": True}


# ---------------------------------------------------------------- infra
def test_indice_e_liveness_sem_token(client):  # noqa: F811
    assert client.get("/api/v1/telemetry").json()["rbac"]["profile"] == "roteiro"
    assert client.get("/health/live").json()["status"] == "ok"
