"""Sonda de upgrade de sub-conta (Clássica -> UTA) — extensão da Fase 1b do
plano de motores paralelos (08-09/2026).

Achado ao vivo (03/09/2026): uma sub-conta nova criada manualmente na Bitget
nasce em modo CLÁSSICO mesmo com a conta MASTER sendo UTA (comportamento
documentado pela própria Bitget como normal, não erro). Isso importa porque a
API clássica BLOQUEIA explicitamente bracket (stopLoss/takeProfit) em ordem
spot (confirmado no código do ccxt: `create_order_request` levanta
`InvalidOrder` pra `marketType == 'spot'` com stop/tp) — o "Caminho A" que
`probe_bitget_spot.py --open` validou na conta MASTER só se aplica direto se
esta sub-conta também virar UTA.

Autentica com a credencial da PRÓPRIA SUB-CONTA (BITGET_SPOT_API_* no .env),
não a da master — o endpoint de upgrade vive na categoria SPOT clássica
(`v2/spot/account/upgrade`), e a master já provou estar bloqueada em toda
rota clássica (40085) por ser UTA.

AÇÃO IRREVERSÍVEL: a Bitget documenta que uma sub-conta upgradada pra UTA
NÃO pode voltar a ser Clássica. Não há ambiguidade de payload aqui como nos
outros probes — é uma chamada sem corpo, mas a irreversibilidade pede
confirmação própria, redobrada.

    python probe_bitget_subaccount_upgrade.py            # fase 0: status (só leitura)
    python probe_bitget_subaccount_upgrade.py --upgrade  # AÇÃO IRREVERSÍVEL
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import ccxt
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")


def out(label: str, value: Any = "") -> None:
    print(f"{label:<40} {value}")


def section(title: str) -> None:
    print(f"\n{'=' * 74}\n{title}\n{'=' * 74}")


def confirmar(motivo: str) -> None:
    print(f"\n>> {motivo}")
    resposta = input("Confirmar? (digite SIM, ou qualquer outra coisa para abortar) ").strip()
    if resposta.upper() != "SIM":
        sys.exit(f"abortado — você digitou {resposta!r}; nada foi enviado à exchange.")


def build_exchange() -> ccxt.bitget:
    """Credencial da SUB-CONTA (BITGET_SPOT_API_*), não da master — e uta=False
    de propósito: a sub-conta está confirmadamente em modo Clássico agora
    (medido nesta sessão: 40084 "Classic Account mode" ao tentar rota UTA)."""
    key = os.getenv("BITGET_SPOT_API_KEY", "").strip()
    secret = os.getenv("BITGET_SPOT_API_SECRET", "").strip()
    password = os.getenv("BITGET_SPOT_API_PASSPHRASE", "").strip()
    missing = [n for n, v in (
        ("BITGET_SPOT_API_KEY", key),
        ("BITGET_SPOT_API_SECRET", secret),
        ("BITGET_SPOT_API_PASSPHRASE", password),
    ) if not v]
    if missing:
        sys.exit(f"Faltam variáveis no .env: {', '.join(missing)}")
    ex = ccxt.bitget({
        "apiKey": key, "secret": secret, "password": password,
        "enableRateLimit": True,
        "options": {"defaultType": "spot"},
    })
    ex.options["uta"] = False
    out("MODO", "clássico (fixo — é o modo atual conhecido desta sub-conta)")
    return ex


def phase0(ex: ccxt.bitget) -> None:
    section("FASE 0 — status de elegibilidade pro upgrade (só leitura)")
    try:
        r = ex.privateSpotGetV2SpotAccountUpgradeStatus({})
        out("upgrade-status", "OK")
        print(f"  resposta crua: {json.dumps(r, ensure_ascii=False, indent=2)}")
    except Exception as exc:  # noqa: BLE001
        out("upgrade-status", f"FALHOU — {type(exc).__name__}: {exc}")


def phase_upgrade(ex: ccxt.bitget) -> None:
    section("FASE UPGRADE — Clássico -> UTA (AÇÃO IRREVERSÍVEL)")
    print("A Bitget documenta que não é possível voltar a Clássico depois "
          "deste upgrade. É uma sub-conta de teste vazia (sem posição, sem "
          "histórico) — o risco é só de trabalho, não de dinheiro.")
    confirmar("ISTO CONVERTE ESTA SUB-CONTA PRA UTA, DE FORMA PERMANENTE.")
    try:
        r = ex.privateSpotPostV2SpotAccountUpgrade({})
        out("upgrade", "OK")
        print(f"  resposta crua: {json.dumps(r, ensure_ascii=False, indent=2)}")
    except Exception as exc:  # noqa: BLE001
        out("upgrade", f"FALHOU — {type(exc).__name__}: {exc}")
        out("PRÓXIMO PASSO", "leia o erro acima — a Bitget pode exigir "
                             "desvincular a API key primeiro (documentado como "
                             "requisito em alguns relatos, não confirmado nesta "
                             "sessão); se for isso, a mensagem deve dizer")
        return

    print("\n-- confirmando por RELEITURA (nunca confiar na resposta do POST) --")
    # Depois do upgrade, a MESMA key deveria passar a responder por rota UTA
    # (achado de pesquisa: "your existing API Key automatically gains UTA
    # access" — não confirmado nesta conta especificamente, é o que este
    # bloco testa).
    try:
        d = (ex.privateUtaGetV3AccountSettings({}) or {}).get("data") or {}
        out("accountMode pós-upgrade (via rota UTA, mesma key)", d.get("accountMode"))
    except Exception as exc:  # noqa: BLE001
        out("releitura via rota UTA", f"FALHOU — {type(exc).__name__}: {exc}")
        out("nota", "se falhar, a key pode precisar ser recriada — não é "
                    "necessariamente um problema do upgrade em si")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--upgrade", action="store_true")
    args = ap.parse_args()

    ex = build_exchange()
    if args.upgrade:
        phase_upgrade(ex)
    else:
        phase0(ex)


if __name__ == "__main__":
    main()
