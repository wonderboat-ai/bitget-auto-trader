"""Sonda de validação de SUB-CONTAS na Bitget — Fase 1b do plano de motores
paralelos (08-09/2026).

Responde CONTRA A CONTA REAL se dá pra isolar capital entre motores futuros
(spot, a estratégia momentum já planejada, pesquisa de edge) usando sub-conta
da Bitget, em vez de particionar risco só por código numa conta compartilhada.
Achado que motiva a prioridade disto: `fetch_balance_usdt()`
(bitget_client.py) já lê a equity UNIFICADA da conta — o mesmo número que o
kill switch de drawdown e o RiskManager do motor perp REAL usam. Um motor
novo na conta principal faria a equity dele contar pra essa mesma leitura.

Não existe método UNIFICADO do ccxt pra sub-conta (confirmado por leitura do
ccxt instalado) — é tudo chamada implícita/raw, e o NOME exato de vários
métodos (principalmente a trilha v3/UTA) não está documentado no próprio
ccxt. Por isso a Fase 0 deste script faz introspecção real (`dir(ex)`) antes
de qualquer chamada de rede — descobre o que EXISTE de verdade neste ccxt
instalado, em vez de supor.

AÇÃO SEMI-IRREVERSÍVEL: não há endpoint claro de EXCLUSÃO de sub-conta no
ccxt. Criar uma sub-conta de teste é o passo de maior consequência de toda a
sondagem — barreira de confirmação própria, separada e mais explícita que as
demais.

Mesma disciplina de probe_bitget.py/probe_bitget_spot.py: script AUTÔNOMO,
não importa `src/`, não escreve em `logs/`/`state/`.

    python probe_bitget_subaccounts.py                        # fase 0: só leitura
    python probe_bitget_subaccounts.py --create-uta            # cria via trilha v3/UTA
    python probe_bitget_subaccounts.py --create-classic        # cria via trilha v2 clássica
    python probe_bitget_subaccounts.py --create-apikey SUB_ID  # API key pra sub-conta já criada
    python probe_bitget_subaccounts.py --transfer SUB_ID --amount 1.0   # transferência mínima

Os payloads exatos de criação/transferência são MELHOR-PALPITE (o ccxt não
valida nem documenta o formato dessas rotas raw — só a documentação oficial
da Bitget tem os nomes de campo certos, não consultada aqui). Se a chamada
falhar com erro de parâmetro faltando/formato errado, a mensagem da própria
Bitget é a fonte de verdade sobre o que ajustar — nunca insista com o mesmo
payload uma segunda vez sem ler o erro.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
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


def resolve_uta_route(ex: ccxt.bitget) -> bool:
    """Mesma função duplicada em probe_bitget.py/probe_bitget_spot.py (cada
    sonda é autônoma) — fixa a rota ANTES de qualquer chamada uta-aware."""
    last: Exception | None = None
    for _ in range(3):
        try:
            ex.privateUtaGetV3AccountSettings({})
            return True
        except ccxt.AuthenticationError as exc:
            sys.exit(f"Credenciais recusadas pela Bitget: {exc}")
        except ccxt.NetworkError as exc:
            last = exc
            continue
        except ccxt.ExchangeError:
            return False
    sys.exit(f"INDETERMINADO: falha de rede ao sondar a rota UTA ({last}). NÃO seguir.")


def build_exchange() -> ccxt.bitget:
    key = os.getenv("BITGET_MAINNET_API_KEY", "").strip()
    secret = os.getenv("BITGET_MAINNET_API_SECRET", "").strip()
    password = os.getenv("BITGET_MAINNET_API_PASSPHRASE", "").strip()
    missing = [n for n, v in (
        ("BITGET_MAINNET_API_KEY", key),
        ("BITGET_MAINNET_API_SECRET", secret),
        ("BITGET_MAINNET_API_PASSPHRASE", password),
    ) if not v]
    if missing:
        sys.exit(f"Faltam variáveis no .env: {', '.join(missing)}")
    ex = ccxt.bitget({
        "apiKey": key, "secret": secret, "password": password,
        "enableRateLimit": True,
        "options": {"defaultType": "swap"},
    })
    ex.options["uta"] = resolve_uta_route(ex)
    out("ROTA FIXADA", "UTA (v3)" if ex.options["uta"] else "clássica (mix v2)")
    return ex


def call_raw(ex: ccxt.bitget, method_name: str, params: dict[str, Any] | None = None,
            label: str = "") -> Any | None:
    """Chama um método implícito do ccxt por NOME, sem supor que ele existe.

    Distingue explicitamente 'este método não existe neste ccxt instalado'
    (AttributeError na introspecção, não na chamada) de 'a Bitget recusou a
    chamada' (ExchangeError) — as duas parecem falha, mas significam coisas
    bem diferentes pra decidir qual trilha de API usar."""
    tag = label or method_name
    fn = getattr(ex, method_name, None)
    if fn is None:
        out(tag, "MÉTODO NÃO EXISTE neste ccxt instalado (getattr retornou None)")
        return None
    try:
        r = fn(params or {})
        out(tag, "OK")
        print(f"  resposta crua: {json.dumps(r, ensure_ascii=False)[:2000]}")
        return r
    except Exception as exc:  # noqa: BLE001
        out(tag, f"FALHOU — {type(exc).__name__}: {exc}")
        return None


def discover_subaccount_methods(ex: ccxt.bitget) -> list[str]:
    """Introspecção pura (zero chamada de rede): lista os métodos implícitos
    REAIS deste ccxt instalado que mencionam sub-conta. Resolve a ambiguidade
    sobre o nome exato dos endpoints v3/UTA sem precisar supor."""
    return sorted(
        m for m in dir(ex)
        if "sub" in m.lower() and (m.startswith("private") or m.startswith("public"))
    )


# --------------------------------------------------------------------------
# Fases
# --------------------------------------------------------------------------
def phase0(ex: ccxt.bitget) -> None:
    section("FASE 0 — introspecção + leitura (zero risco, nenhuma escrita)")

    print("-- métodos implícitos reais deste ccxt com 'sub' no nome --")
    metodos = discover_subaccount_methods(ex)
    for m in metodos:
        print(f"  {m}")
    if not metodos:
        out("!! ATENÇÃO", "nenhum método com 'sub' encontrado por introspecção — "
                          "a versão do ccxt instalada pode não ter estas rotas")

    print("\n-- trilha v2 clássica: listar sub-contas existentes --")
    call_raw(ex, "privateUserGetV2UserVirtualSubaccountList", {},
             "virtual-subaccount-list (v2)")

    print("\n-- trilha v3/UTA: ativos unificados de sub-conta (nome hipotético) --")
    # Nome inferido por convenção (privateUtaGetV3Account* já é o padrão de
    # bitget_client.py:fetch_balance_usdt) — CONFIRME contra a lista de
    # introspecção acima antes de confiar neste resultado.
    call_raw(ex, "privateUtaGetV3AccountSubUnifiedAssets", {},
             "sub-unified-assets (v3/UTA, hipotético)")

    print("\n-- API keys de sub-conta já existentes (v2) --")
    call_raw(ex, "privateUserGetV2UserVirtualSubaccountApikeyList", {},
             "virtual-subaccount-apikey-list (v2)")


def phase_create(ex: ccxt.bitget, trilha: str, label: str) -> None:
    section(f"FASE CRIAR ({trilha}) — cria UMA sub-conta de teste (AÇÃO SEMI-IRREVERSÍVEL)")
    print("Não há endpoint de EXCLUSÃO de sub-conta confirmado no ccxt — trate "
          "isto como permanente até confirmar o contrário na documentação/"
          "suporte da Bitget.")
    print(f"Apelido/label pretendido: {label!r} (ajuste com --label se a Bitget "
          "recusar por formato)")
    confirmar(f"ISTO CRIA UMA SUB-CONTA REAL na sua conta Bitget, trilha {trilha}.")

    if trilha == "uta":
        # Campos CONFIRMADOS por tentativas reais (03/09/2026):
        # {"subaccountName": label} -> 400172 "username not empty" (nome de
        # campo errado); {"username": label} sozinho -> 400172 "accountMode
        # not empty" (faltava este 2º campo). "unified" é o valor REAL do
        # accountMode da conta MASTER (lido de privateUtaGetV3AccountSettings
        # — ver phase0), usado aqui por analogia; se a Bitget recusar por
        # valor inválido, a mensagem de erro dirá o enum aceito.
        r = call_raw(ex, "privateUtaPostV3UserCreateSub",
                    {"username": label, "accountMode": "unified"},
                    "create-sub (v3/UTA)")
    else:
        r = call_raw(ex, "privateUserPostV2UserCreateVirtualSubaccount",
                    {"subaccountName": label}, "create-virtual-subaccount (v2)")
    if r is None:
        out("PRÓXIMO PASSO", "leia a mensagem de erro acima — provavelmente diz "
                             "qual campo falta/está errado no payload; ajuste "
                             "o script com o nome de campo real e tente de novo")
        return

    print("\n-- confirmando por RELEITURA (nunca confiar na resposta do POST) --")
    call_raw(ex, "privateUserGetV2UserVirtualSubaccountList", {}, "releitura da lista (v2)")
    call_raw(ex, "privateUtaGetV3AccountSubUnifiedAssets", {}, "releitura (v3/UTA, hipotético)")


def phase_create_apikey(ex: ccxt.bitget, sub_id: str, passphrase: str) -> None:
    section(f"FASE API-KEY — cria API key escopada à sub-conta {sub_id!r}")
    confirmar(f"ISTO CRIA UMA API KEY REAL escopada à sub-conta {sub_id!r}.")
    # v3/UTA, NÃO v2 clássico — a trilha v2 já provou estar bloqueada nesta
    # conta (40085) em toda tentativa até agora (--create-classic, releitura
    # da lista v2 depois do --create-uta). "subUid" é o único campo
    # CONFIRMADO (é o identificador real devolvido por --create-uta e usado
    # em sub-unified-assets); "passphrase"/"label" são palpite — se a Bitget
    # recusar, a mensagem de erro corrige, mesmo padrão que já resolveu
    # "username"/"accountMode" em --create-uta.
    # "permissions" CONFIRMADO obrigatório por tentativa real (03/09/2026:
    # 400172 "permissions not empty" sem ele). Valor ainda é palpite — lista
    # com leitura+trade, já que é pra isso que a sub-conta serviria; se o
    # enum estiver errado, o próximo erro real corrige.
    # "type" CONFIRMADO obrigatório por tentativa real (400172 "type not
    # empty" com "permissions" já aceito sem erro) — palpite: "trade", campo
    # separado de "permissions" pra descrever a categoria geral da key.
    # "note" CONFIRMADO obrigatório por tentativa real (400172 "note not
    # empty" com "type" já aceito sem erro) — campo de texto livre (o
    # create-sub devolveu "note": null antes de existir key nenhuma).
    r = call_raw(ex, "privateUtaPostV3UserCreateSubApi",
                {"subUid": sub_id, "passphrase": passphrase, "label": "probe-sondagem",
                 "permissions": ["trade", "readonly"], "type": "trade",
                 "note": "probe-sondagem"},
                "create-sub-api (v3/UTA)")
    if r is None:
        out("PRÓXIMO PASSO", "leia o erro acima — provavelmente diz qual campo "
                             "falta/está errado; ajuste o script e tente de novo")
        return
    out("PASSPHRASE USADA (guarde — não vai aparecer de novo)", passphrase)
    out("PRÓXIMO PASSO", "a resposta acima (se OK) traz key/secret da sub-conta — "
                         "NÃO cole isso no chat; salve direto no .env como "
                         "BITGET_SPOT_API_KEY/_SECRET, com BITGET_SPOT_API_PASSPHRASE "
                         "= a passphrase impressa acima")


def phase_transfer(ex: ccxt.bitget, sub_id: str, amount: float) -> None:
    section(f"FASE TRANSFERIR — {amount} USDT master -> sub-conta {sub_id!r} (DINHEIRO REAL)")
    print("Isto é o passo mais próximo de 'mover dinheiro' de toda a sondagem — "
          "testa se a sub-conta isola equity de verdade.")
    confirmar(f"ISTO TRANSFERE {amount} USDT REAIS da conta principal pra "
              f"sub-conta {sub_id!r}.")

    # v3/UTA, NÃO v2 clássico — mesma lição de phase_create_apikey (a trilha
    # v2 já provou estar bloqueada nesta conta). "subUid" é o único campo
    # CONFIRMADO; "fromType" CONFIRMADO obrigatório por tentativa real (400172
    # "fromType not empty") — "uta" nos dois lados, já que master e sub-conta
    # são UTA agora (achado desta sessão: a sub-conta foi upgradada). Se o
    # enum estiver errado, o próximo erro corrige.
    # "toUserId" CONFIRMADO obrigatório por tentativa real (400172 "toUserId
    # not empty", com fromType/toType já aceitos sem erro) — o campo do
    # destinatário não se chama "subUid" nesta rota especificamente. Mantido
    # "subUid" também, por precaução (campo extra costuma ser ignorado).
    # "fromUserId" CONFIRMADO obrigatório na tentativa seguinte (400172
    # "fromUserId not empty") — o UID da própria MASTER. Lido de verdade
    # (nunca fixado na mão) via a mesma chamada que já usamos pra ler
    # accountMode/holdMode.
    master = (ex.privateUtaGetV3AccountSettings({}) or {}).get("data") or {}
    from_uid = master.get("uid")
    if not from_uid:
        sys.exit("não consegui ler o UID da conta master — abortando sem enviar.")
    out("fromUserId (master, lido agora)", from_uid)
    r = call_raw(ex, "privateUtaPostV3AccountSubTransfer",
                {"subUid": sub_id, "toUserId": sub_id, "fromUserId": from_uid,
                 "coin": "USDT", "amount": str(amount),
                 "fromType": "uta", "toType": "uta"},
                "sub-transfer (v3/UTA)")
    if r is None:
        out("PRÓXIMO PASSO", "leia o erro acima — ajuste o payload conforme a "
                             "mensagem antes de tentar de novo")
        return

    print("\n-- a equity da conta MASTER caiu o valor transferido? --")
    d = (ex.privateUtaGetV3AccountAssets({}) or {}).get("data") or {}
    out("usdtEquity da MASTER, após a transferência", d.get("usdtEquity"))
    print("Compare manualmente contra o valor de ANTES (rode este script sem "
          "flag, ou olhe o probe_bitget.py --inspect, antes de transferir, pra "
          "ter o baseline).")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--create-uta", action="store_true")
    ap.add_argument("--create-classic", action="store_true")
    ap.add_argument("--create-apikey", metavar="SUB_ID", default=None)
    ap.add_argument("--passphrase", default=None,
                    help="Passphrase pra nova API key (fase --create-apikey); "
                         "se omitida, gera uma aleatória e mostra na tela")
    ap.add_argument("--transfer", metavar="SUB_ID", default=None)
    ap.add_argument("--amount", type=float, default=1.0,
                    help="USDT a transferir na fase --transfer (default: 1.0)")
    ap.add_argument("--label", default="probe-sondagem",
                    help="Apelido da sub-conta a criar (default: probe-sondagem)")
    args = ap.parse_args()

    ex = build_exchange()
    if args.create_uta:
        phase_create(ex, "uta", args.label)
    elif args.create_classic:
        phase_create(ex, "classic", args.label)
    elif args.create_apikey:
        passphrase = args.passphrase or secrets.token_urlsafe(12)
        phase_create_apikey(ex, args.create_apikey, passphrase)
    elif args.transfer:
        phase_transfer(ex, args.transfer, args.amount)
    else:
        phase0(ex)


if __name__ == "__main__":
    main()
