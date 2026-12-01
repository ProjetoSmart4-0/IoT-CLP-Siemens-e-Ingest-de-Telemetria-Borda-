#!/usr/bin/env python3
"""
Teste de integração Grupo 1 <-> API Gateway do Grupo 5 (sem dependências: só Python 3.9+).

Faz login no gateway com cada credencial de teste, mostra o que vem dentro do JWT (nome da claim
de perfil, validade) e chama as rotas do iot-service ATRAVÉS do gateway, comparando com a matriz
de perfis do roteiro. Serve para os dois grupos verem o mesmo resultado.

Credenciais: NUNCA no Git. Crie o arquivo .env.gateway na raiz (já está no .gitignore) a partir de
.env.gateway.example, ou defina as mesmas variáveis no terminal.

Uso (na raiz do repositório):
  python tools/testar-gateway-g5.py                   # login + leitura por perfil
  python tools/testar-gateway-g5.py --comandos        # + STOP por perfil (seguro) e EMERGENCY_STOP do MANAGER
  python tools/testar-gateway-g5.py --direto https://SEU-IOT-SERVICE.onrender.com
                                                      # repete as chamadas direto no iot-service (mesmo token)
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PERFIS = ["OPERATOR", "ENGINEER", "MANAGER", "ADMIN"]
# Matriz do roteiro (a mesma do gateway G5 e do iot-service com RBAC_PROFILE=roteiro)
LEITURA = {"OPERATOR", "ENGINEER", "ADMIN"}
COMANDO = {"OPERATOR", "ADMIN"}


def carregar_env() -> None:
    arq = ROOT / ".env.gateway"
    if not arq.exists():
        return
    for linha in arq.read_text(encoding="utf-8").splitlines():
        linha = linha.strip()
        if linha and not linha.startswith("#") and "=" in linha:
            k, v = linha.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def http(method: str, url: str, body=None, token: str | None = None, timeout=90):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            code = r.status
    except urllib.error.HTTPError as e:
        raw, code = e.read().decode("utf-8", "replace"), e.code
    except (urllib.error.URLError, TimeoutError) as e:
        return 0, str(e)
    try:
        return code, json.loads(raw)
    except ValueError:
        return code, raw[:300]


def achar_token(resp) -> str | None:
    if isinstance(resp, dict):
        for k in ("token", "access_token", "accessToken", "jwt", "id_token"):
            if isinstance(resp.get(k), str):
                return resp[k]
        for k in ("data", "result", "body"):
            t = achar_token(resp.get(k))
            if t:
                return t
    return None


def claims(token: str) -> dict:
    try:
        parte = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(parte + "=" * (-len(parte) % 4)))
    except Exception:
        return {}


def login(gw: str, user: str, senha: str):
    for corpo in ({"username": user, "password": senha}, {"usuario": user, "senha": senha},
                  {"email": user, "password": senha}, {"login": user, "password": senha}):
        code, resp = http("POST", f"{gw}/api/auth/login", corpo)
        tok = achar_token(resp)
        if code == 200 and tok:
            return tok, list(corpo)[0], None
        ultimo = (code, resp)
    return None, None, ultimo


def marca(ok: bool) -> str:
    return "OK  " if ok else "FALHA"


def main() -> int:
    carregar_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--gateway", default=os.getenv("GATEWAY_URL", "https://smart40-auth-gateway.onrender.com"))
    ap.add_argument("--direto", default=os.getenv("IOT_SERVICE_URL", ""), help="URL pública do iot-service")
    ap.add_argument("--comandos", action="store_true", help="envia STOP por perfil e EMERGENCY_STOP do MANAGER")
    a = ap.parse_args()
    gw = a.gateway.rstrip("/")

    print(f"Acordando o gateway ({gw}) — no plano gratuito do Render pode levar ~1 min...")
    t0 = time.time()
    code, _ = http("GET", gw + "/", timeout=120)
    print(f"  GET / -> {code} em {time.time() - t0:.0f} s\n")
    if code == 0:
        print("Gateway inacessível. Confira a URL e a internet.")
        return 2

    falhas = 0
    tokens = {}
    for perfil in PERFIS:
        user = os.getenv(f"G5_USER_{perfil}")
        senha = os.getenv(f"G5_PASS_{perfil}")
        if not user or not senha:
            print(f"[{perfil}] sem credencial em .env.gateway (G5_USER_{perfil} / G5_PASS_{perfil}) — pulando")
            continue
        tok, campo, erro = login(gw, user, senha)
        if not tok:
            print(f"[{perfil}] {marca(False)} login de {user}: {erro}")
            falhas += 1
            continue
        c = claims(tok)
        claim_perfil = next((k for k in ("role", "perfil", "profile", "roles", "perfis", "authorities") if k in c), None)
        exp = c.get("exp")
        validade = f"{(exp - time.time()) / 60:.0f} min" if isinstance(exp, (int, float)) else "sem exp"
        print(f"[{perfil}] login OK (campo '{campo}'), claim de perfil='{claim_perfil}'={c.get(claim_perfil)!r}, "
              f"alg={json.loads(base64.urlsafe_b64decode(tok.split('.')[0] + '==')).get('alg')}, validade {validade}")
        tokens[perfil] = tok

    alvos = [("gateway", gw)] + ([("direto", a.direto.rstrip("/"))] if a.direto else [])
    for nome, base in alvos:
        print(f"\n=== Chamadas via {nome}: {base} ===")
        for perfil, tok in tokens.items():
            code, who = http("GET", f"{base}/api/v1/telemetry/whoami", token=tok)
            info = f"perfil entendido pelo iot-service={who.get('role')!r}" if isinstance(who, dict) and code == 200 else str(who)[:120]
            print(f"[{perfil}] whoami -> {code}  {info}")
            code, resp = http("GET", f"{base}/api/v1/telemetry/status", token=tok)
            esperado = {200, 404} if perfil in LEITURA else {403}
            ok = code in esperado
            falhas += not ok
            obs = " (404 = ainda sem telemetria no banco)" if code == 404 else ""
            print(f"[{perfil}] {marca(ok)} GET status -> {code} (esperado {sorted(esperado)}){obs}")
            if a.comandos:
                code, resp = http("POST", f"{base}/api/v1/telemetry/commands", {"command": "STOP"}, token=tok)
                esperado = 202 if perfil in COMANDO else 403
                falhas += code != esperado
                print(f"[{perfil}] {marca(code == esperado)} POST STOP -> {code} (esperado {esperado})")
        if a.comandos and "MANAGER" in tokens:
            code, resp = http("POST", f"{base}/api/v1/telemetry/commands", {"command": "EMERGENCY_STOP"},
                              token=tokens["MANAGER"])
            falhas += code != 202
            extra = f"emergency_override={resp.get('emergency_override')}" if isinstance(resp, dict) else str(resp)[:120]
            print(f"[MANAGER] {marca(code == 202)} POST EMERGENCY_STOP (exceção) -> {code} {extra}")
            print("          Depois mande RESET com OPERATOR/ADMIN pelo painel, se estiver no simulador.")

    print("\nResultado:", "TUDO CERTO" if not falhas else f"{falhas} divergência(s) — mande esta saída para o G5")
    return 1 if falhas else 0


if __name__ == "__main__":
    sys.exit(main())
