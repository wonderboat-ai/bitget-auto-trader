"""Sonda de validação SPOT na Bitget — Fase 1a do plano de motores paralelos
(08-09/2026, ver research/PLANO-*-estrategia-paralela-momentum.md e o plano
"Motores paralelos na Bitget" da mesma sessão).

Responde CONTRA A CONTA REAL a pergunta que nenhum comentário de código deste
projeto tinha medido: a Bitget aceita bracket nativo (`stopLoss`/`takeProfit`
anexado à ENTRADA, como já funciona em perp) para ordem SPOT sob UTA? O guard
em `Engine.__init__` (src/engine.py) afirma que não — mas isso é uma suposição
herdada da Bybit (onde nunca existiu OCO em spot), nunca validada nesta conta.

Mesma disciplina de `probe_bitget.py` (o irmão perp, já validado): script
AUTÔNOMO — não importa `src/`, não lê `config/risk_config.yaml`, não escreve
em `logs/audit.jsonl`/`state/`. Uma falha aqui não pode contaminar a trilha
real nem o estado do motor perp que já opera com dinheiro real.

A Bitget não tem testnet via ccxt — toda fase que compra/vende move DINHEIRO
REAL em mainnet, com o tamanho mínimo do par. Nenhuma roda por padrão.

    python probe_bitget_spot.py            # fase 0: só leitura, zero risco
    python probe_bitget_spot.py --open     # compra mínima + testa bracket nativo,
                                            # com fallback pra stop avulso, com
                                            # fechamento de emergência se os dois
                                            # falharem — TUDO com confirmação
                                            # humana antes de cada passo que gasta
                                            # dinheiro real (DINHEIRO REAL)
    python probe_bitget_spot.py --trail    # move o stop da posição aberta por --open,
                                            # sem fechar (DINHEIRO REAL — só modifica
                                            # ordem, não compra/vende)
    python probe_bitget_spot.py --inspect  # reconfere a proteção viva (só leitura)
    python probe_bitget_spot.py --close    # fecha posição e limpa ordens (DINHEIRO REAL)

Lição herdada de `probe_bitget.py`, vale igual aqui: a sonda VERIFICA, nunca
confia na resposta do POST. Ausência de sinal não é sucesso.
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

# Resolve o .env a partir do PRÓPRIO arquivo — mesma disciplina de
# probe_bitget.py/supervisor.py (lição de 19/08: não depender de `cd`).
ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

# Símbolo SPOT (sem o sufixo ":USDT" da notação de perpétuo) — o par mais
# líquido, mesmo escolhido em probe_bitget.py, minimiza slippage no teste.
SYMBOL = "BTC/USDT"
BASE = "BTC"

# Distâncias arbitrárias de SONDA (não têm relação com sizing de risco do
# motor) — longe o bastante do preço pra não disparar durante o teste.
STOP_PCT = 0.99
TP_PCT = 1.02


def out(label: str, value: Any = "") -> None:
    print(f"{label:<40} {value}")


def section(title: str) -> None:
    print(f"\n{'=' * 74}\n{title}\n{'=' * 74}")


def confirmar(motivo: str) -> None:
    """Barreira humana antes de CADA passo que gasta dinheiro real — nunca em
    lote, sempre imediatamente antes da chamada que ela protege."""
    print(f"\n>> {motivo}")
    resposta = input("Confirmar? (digite SIM, ou qualquer outra coisa para abortar) ").strip()
    if resposta.upper() != "SIM":
        sys.exit(f"abortado — você digitou {resposta!r}; nada foi enviado à exchange.")


def resolve_uta_route(ex: ccxt.bitget) -> bool:
    """Mesma função de probe_bitget.py, duplicada de propósito (cada sonda é
    autônoma) — grava a decisão UTA/clássica ANTES de qualquer chamada
    uta-aware, pra não depender do autodetector do ccxt (bug #48: um blip de
    rede no boot cacearia NÃO-UTA pro resto do processo)."""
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
        "options": {"defaultType": "spot"},
    })
    ex.options["uta"] = resolve_uta_route(ex)
    out("ROTA FIXADA", "UTA (v3)" if ex.options["uta"] else "clássica (spot v2)")
    return ex


# --------------------------------------------------------------------------
# Verificações compartilhadas
# --------------------------------------------------------------------------
def read_base_balance(ex: ccxt.bitget) -> tuple[float, bool]:
    """(saldo livre da moeda-base, leitura_ok). Em spot "posição" é saldo, não
    um objeto de posição — mesma distinção que fetch_spot_holdings/
    fetch_free_base terão que fazer de verdade em bitget_client.py."""
    try:
        bal = ex.fetch_balance()
        return float((bal.get(BASE) or {}).get("free") or 0.0), True
    except Exception as exc:  # noqa: BLE001
        out("fetch_balance", f"FALHOU — {type(exc).__name__}: {exc}")
        return 0.0, False


def dump_orders(ex: ccxt.bitget, header: str = "ordens abertas") -> dict[str, int | None]:
    """Duas gavetas: comuns e a de preset TP/SL (mesma view que
    fetch_position_tpsl já usa para perp, bitget_client.py:499-501) — testando
    se o formato se repete para spot ou se é outra gaveta."""
    views: tuple[tuple[str, dict[str, Any]], ...] = (
        ("comuns", {}),
        ("preset TP/SL", {"stop": True, "planType": "profit_loss"}),
    )
    counts: dict[str, int | None] = {}
    for label, params in views:
        try:
            orders = ex.fetch_open_orders(SYMBOL, params=dict(params))
            counts[label] = len(orders)
            out(f"{header} ({label})", len(orders))
            for o in orders:
                print(f"    {json.dumps(o.get('info'), ensure_ascii=False)}")
        except Exception as exc:  # noqa: BLE001
            counts[label] = None
            out(f"{header} ({label})", f"FALHOU — {type(exc).__name__}: {exc}")
    return counts


def confirm_protection(ex: ccxt.bitget, entry_id: str | None) -> bool | None:
    """True = protegida. False = leituras OK e nenhum stop encontrado.
    None = não consegui ler. Mesmas duas vias independentes de
    probe_bitget.py:confirm_protection — nenhuma sozinha é confiável, e nunca
    confiar na resposta do POST (a Bitget devolve só {orderId, clientOid})."""
    leu_algo = False
    if entry_id:
        try:
            o = ex.fetch_order(entry_id, SYMBOL)
            info = o.get("info") or {}
            leu_algo = True
            sl = info.get("presetStopLossPrice") or info.get("stopLoss")
            tp = info.get("presetStopSurplusPrice") or info.get("takeProfit")
            out("  via ordem: sl / tp", f"{sl!r} / {tp!r}")
            if sl:  # guard truthy: "" não é None mas também não é proteção
                return True
        except Exception as exc:  # noqa: BLE001
            out("  via ordem", f"FALHOU — {type(exc).__name__}: {exc}")
    try:
        orders = ex.fetch_open_orders(SYMBOL, params={"stop": True, "planType": "profit_loss"})
        leu_algo = True
        out("  via gaveta preset", f"{len(orders)} ordem(ns)")
        for o in orders:
            print(f"    {json.dumps(o.get('info'), ensure_ascii=False)}")
        if orders:
            return True
    except Exception as exc:  # noqa: BLE001
        out("  via gaveta preset", f"FALHOU — {type(exc).__name__}: {exc}")
    return False if leu_algo else None


def try_standalone_stop(ex: ccxt.bitget, amount: float, stop_price: float) -> bool | None:
    """Testa a hipótese do 'Caminho B': dá pra criar uma ordem de STOP AVULSA
    em spot (sem estar anexada a uma entrada), no formato 'plano' que
    move_stop_loss já usa pra perp (stopLossPrice, não o dict aninhado)?

    Espelha set_stop_loss da era Bybit (bybit_client.py:376-401): create_order
    de VENDA com stopLossPrice — não edit_order (não há ordem prévia pra
    editar aqui)."""
    try:
        r = ex.create_order(SYMBOL, "market", "sell", amount, None,
                            {"stopLossPrice": stop_price})
        out("stop avulso enviado, id", r.get("id"))
        print(f"  resposta crua: {json.dumps(r.get('info'), ensure_ascii=False)}")
    except Exception as exc:  # noqa: BLE001
        out("create_order (stopLossPrice avulso)", f"FALHOU — {type(exc).__name__}: {exc}")
        return False
    # Nunca confiar na resposta do POST — reconsulta.
    counts = dump_orders(ex, "pós stop-avulso")
    return bool(counts.get("preset TP/SL"))


def emergency_close_spot(ex: ccxt.bitget) -> None:
    """Última linha de defesa: vende TUDO que sobrar da moeda-base a mercado.
    Sem 'reduceOnly' (conceito de derivativos, não existe em spot) — é só uma
    venda a mercado do saldo livre."""
    free, ok = read_base_balance(ex)
    if not ok:
        sys.exit(f"NÃO consegui ler o saldo de {BASE} pra fechar. "
                 "FECHE NA MÃO NA BITGET AGORA.")
    if free <= 0:
        out("emergência", f"saldo de {BASE} já é zero — nada a fazer")
        return
    amount = float(ex.amount_to_precision(SYMBOL, free))
    try:
        r = ex.create_order(SYMBOL, "market", "sell", amount)
        out("venda de emergência", r.get("id"))
    except Exception as exc:  # noqa: BLE001
        sys.exit(f"SALDO EXPOSTO: falha ao vender ({exc}). "
                 f"{amount} {BASE} sem proteção. FECHE NA MÃO NA BITGET AGORA.")


# --------------------------------------------------------------------------
# Fases
# --------------------------------------------------------------------------
def phase0(ex: ccxt.bitget) -> None:
    section("FASE 0 — leitura (zero risco, nenhuma ordem)")
    ex.load_markets()
    m = ex.market(SYMBOL)
    out("símbolo", f"{SYMBOL} (id={m['id']})")
    out("precisão amount/price", f"{m['precision']['amount']} / {m['precision']['price']}")
    out("mínimo amount / custo", f"{m['limits']['amount']['min']} / {m['limits']['cost']['min']} USDT")
    out("fee taker / maker", f"{m.get('taker')} / {m.get('maker')}")

    print(f"\n-- saldo de {BASE} --")
    free, ok = read_base_balance(ex)
    out(f"{BASE} livre", free if ok else "LEITURA FALHOU")

    print("\n-- ordens abertas (resíduo de execução anterior?) --")
    dump_orders(ex)


def phase_open(ex: ccxt.bitget) -> None:
    section("FASE ABERTURA — compra mínima + testa bracket nativo em SPOT (DINHEIRO REAL)")
    ex.load_markets()
    m = ex.market(SYMBOL)

    counts0 = dump_orders(ex, "ordens ANTES de comprar")
    if any(c for c in counts0.values() if c):
        sys.exit("já há ordem aberta nesta conta pro par — rode --close primeiro.")

    min_cost = float(m["limits"]["cost"]["min"] or 0)
    # ACHADO (documentação oficial, api-doc/uta/trade/Place-Order, confirmado
    # depois de 2 tentativas reais rejeitadas com 45110 "less than the
    # minimum amount 1 USDT"): em SPOT, "qty" de ordem MARKET BUY é em moeda
    # de COTAÇÃO (USDT) — ao contrário de venda (market/limit) e compra
    # limit, que são em moeda BASE. As duas tentativas anteriores enviavam
    # uma quantidade de BTC minúscula (ex.: 0,000038) como se fosse USDT —
    # não era problema de margem, era unidade errada. `amount` do
    # create_order abaixo é literalmente o custo em USDT, não convertido pra
    # BTC. 3x o mínimo (não 1x): custo de errar pra cima é centavos.
    buy_cost = round(min_cost * 3.0, 2)

    price = float(ex.fetch_ticker(SYMBOL)["last"])
    stop = float(ex.price_to_precision(SYMBOL, price * STOP_PCT))
    tp = float(ex.price_to_precision(SYMBOL, price * TP_PCT))

    out("lado / custo (compra em USDT)", f"buy ~{buy_cost} USDT de {BASE}")
    out("preço de referência", price)
    out("stop / take-profit (bracket, estimativa)", f"{stop} / {tp}")
    confirmar(f"ISTO COMPRA ~{buy_cost} USDT de {BASE} com DINHEIRO REAL, "
              "testando stopLoss/takeProfit anexados na própria ordem.")

    # Repreça o stop/TP imediatamente antes de enviar (o preço de referência
    # pode ter mudado durante a confirmação humana) — o CUSTO em USDT não
    # precisa ser recalculado, já que (ao contrário de um tamanho em BTC) não
    # depende do preço.
    price = float(ex.fetch_ticker(SYMBOL)["last"])
    stop = float(ex.price_to_precision(SYMBOL, price * STOP_PCT))
    tp = float(ex.price_to_precision(SYMBOL, price * TP_PCT))
    out("preço no ENVIO (recalculado)", price)

    # Mesma convenção de dict aninhado já validada em perp (bitget_client.py:
    # create_order) — é exatamente essa convenção que este teste confirma ou
    # refuta pra spot. `amount=buy_cost` (USDT), não uma quantidade de BTC.
    order = ex.create_order(
        SYMBOL, "market", "buy", buy_cost, None,
        {"stopLoss": {"triggerPrice": stop}, "takeProfit": {"triggerPrice": tp}},
    )
    entry_id = order.get("id")
    out("ordem enviada, id", entry_id)
    print(f"  resposta crua: {json.dumps(order.get('info'), ensure_ascii=False)}")

    print("\n-- saldo real de BTC após a compra (nunca supor o tamanho) --")
    amount, ok = read_base_balance(ex)
    out(f"{BASE} livre (real, pós-compra)", amount if ok else "LEITURA FALHOU")
    if not ok or amount <= 0:
        sys.exit(f"não confirmei saldo de {BASE} após a compra — CONFIRA NA "
                 "BITGET AGORA (a ordem pode ter preenchido parcial ou nada).")

    print("\n-- reconciliação: o bracket existe MESMO? --")
    protegido = confirm_protection(ex, entry_id)
    if protegido is True:
        out("VEREDITO (bracket nativo)", "FUNCIONA — spot aceita stopLoss/takeProfit "
                                        "anexado à entrada, igual perp")
        out("consequência", "Caminho A viável: reaproveitar fetch_position_tpsl/"
                            "move_stop_loss/move_take_profit/cancel_order/cancel_all "
                            "sem mudança — rode --inspect e depois --close")
        return
    if protegido is None:
        sys.exit("INDETERMINADO (falha de leitura) com DINHEIRO REAL comprado. "
                 "NÃO tento mais nada às cegas. Rode --inspect e confira na "
                 "tela da Bitget AGORA.")

    out("VEREDITO (bracket nativo)", "NÃO CONFIRMADO — testando a hipótese do "
                                     "stop avulso antes de desistir")
    confirmar(f"ISTO CRIA UMA ORDEM DE VENDA CONDICIONAL AVULSA sobre os "
              f"{amount} {BASE} já comprados (dinheiro real já em risco).")
    standalone_ok = try_standalone_stop(ex, amount, stop)
    if standalone_ok:
        out("VEREDITO (stop avulso)", "FUNCIONA — Caminho B viável: criar "
                                      "create_spot_stop() novo em bitget_client.py")
        out("consequência", "rode --inspect pra confirmar o formato exato, "
                            "depois --close")
        return
    if standalone_ok is None:
        sys.exit("INDETERMINADO no teste de stop avulso, com DINHEIRO REAL "
                 "exposto. FECHE NA MÃO NA BITGET AGORA.")

    out("VEREDITO", "NEM bracket nem stop avulso funcionam — Caminho C "
                    "(decisão explícita do Lucas necessária antes de codar "
                    "qualquer execução spot)")
    print("Fechando de emergência — não deixo dinheiro real exposto sem "
          "proteção nenhuma.", file=sys.stderr)
    emergency_close_spot(ex)


def read_tpsl_spot(ex: ccxt.bitget) -> dict[str, Any] | None:
    """A ordem `tpsl` viva do par spot — mesmo padrão de
    probe_bitget.py:read_tpsl (perp), aqui pro SYMBOL spot."""
    try:
        orders = ex.fetch_open_orders(SYMBOL, params={"stop": True, "planType": "profit_loss"})
    except Exception as exc:  # noqa: BLE001
        out("leitura da tpsl", f"FALHOU — {type(exc).__name__}: {exc}")
        return None
    for o in orders:
        info = o.get("info") or {}
        if info.get("type") == "tpsl" or info.get("stopLoss"):
            return info
    return None


def phase_trail(ex: ccxt.bitget) -> None:
    """Move o stop de uma posição SPOT aberta (deixada por --open) sem
    fechá-la — mesmo teste que probe_bitget.py:phase5 já validou pra perp
    (edit_order com stopLossPrice plano, roteando pra ModifyStrategyOrder em
    UTA). Só faz sentido depois de --open confirmar bracket nativo."""
    section("FASE TRAIL — mover o stop de uma posição SPOT aberta (DINHEIRO REAL)")
    ex.load_markets()
    amount, ok = read_base_balance(ex)
    if not ok or amount <= 0:
        sys.exit(f"sem saldo de {BASE} — rode --open primeiro.")
    out(f"{BASE} livre", amount)

    tpsl = read_tpsl_spot(ex)
    if not tpsl:
        sys.exit("não achei a ordem tpsl — nada a mover (bracket não confirmado?).")
    order_id = tpsl.get("orderId")
    sl0, tp0 = tpsl.get("stopLoss"), tpsl.get("takeProfit")
    out("tpsl id", order_id)
    out("estado inicial sl / tp", f"{sl0} / {tp0}")
    if not tp0:
        sys.exit("a tpsl não tem takeProfit — sem TP inicial o teste não prova nada.")

    price = float(ex.fetch_ticker(SYMBOL)["last"])
    # Sobe o stop na direção do lucro (spot só tem long) — mesmas distâncias
    # de probe_bitget.py:phase5 (-0,8% e -0,6%, mais perto que o -1% original,
    # longe o bastante pra não disparar durante o teste).
    alvos = [float(ex.price_to_precision(SYMBOL, price * f)) for f in (0.992, 0.994)]
    out("preço atual", price)
    out("mover stop para", " -> ".join(str(a) for a in alvos))
    confirmar("ISTO ALTERA UMA ORDEM REAL. Não compra nem vende nada.")

    tp_atual = tp0
    for i, alvo in enumerate(alvos, 1):
        print(f"\n-- movimento {i}: stop -> {alvo} --")
        try:
            # stopLossPrice PLANO (não o dict aninhado do create_order) — é o
            # que roteia pra ModifyStrategyOrder em UTA. side="sell": única
            # direção que fecha uma posição spot (que só existe long).
            ex.edit_order(order_id, SYMBOL, "market", "sell", None, None,
                          {"stopLossPrice": alvo})
        except Exception as exc:  # noqa: BLE001
            out("edit_order", f"FALHOU — {type(exc).__name__}: {exc}")
            out("VEREDITO", "mover stop em spot NÃO funciona por modificação — "
                            "precisaria cancelar+recriar, como na Bybit")
            return
        ex.sleep(2000)
        # Releitura, nunca a resposta do POST.
        novo = read_tpsl_spot(ex)
        if not novo:
            out("VEREDITO", "a tpsl SUMIU após o edit — proteção perdida, "
                            "CONFIRA NA BITGET AGORA")
            sys.exit(1)
        sl1, tp1 = novo.get("stopLoss"), novo.get("takeProfit")
        out("  sl agora", f"{sl1} (pedido {alvo})")
        out("  tp agora", f"{tp1} (era {tp_atual})")
        out("  id agora", f"{novo.get('orderId')} (era {order_id})")
        if not sl1 or abs(float(sl1) - alvo) > 0.5:
            out("  !! stop NÃO foi movido como pedido", "")
        if not tp1:
            out("VEREDITO", "o takeProfit foi APAGADO ao mover o stop — o "
                            "client PRECISARIA reenviar o TP a cada movimento")
            sys.exit(1)
        if tp1 != tp_atual:
            out("  !! o tp MUDOU sozinho", f"{tp_atual} -> {tp1}")
        order_id = novo.get("orderId") or order_id
        tp_atual = tp1

    print()
    out("VEREDITO", "trailing por modificação FUNCIONA em spot também, e "
                    "preserva o takeProfit — igual perp, zero mecanismo novo "
                    "de cancelar+recriar necessário")


def phase_inspect(ex: ccxt.bitget) -> None:
    section("FASE INSPECT — reconfere proteção viva (só leitura)")
    ex.load_markets()
    free, ok = read_base_balance(ex)
    out(f"{BASE} livre", free if ok else "LEITURA FALHOU")
    dump_orders(ex, "ordens")


def phase_close(ex: ccxt.bitget) -> None:
    section("FASE CLOSE — vende o resíduo e cancela tudo (DINHEIRO REAL)")
    ex.load_markets()
    free, ok = read_base_balance(ex)
    if not ok:
        sys.exit("não consegui ler o saldo — não cancelo/vendo às cegas.")
    out(f"{BASE} livre antes", free)

    if free > 0:
        confirmar(f"ISTO VENDE {free} {BASE} a mercado.")
        amount = float(ex.amount_to_precision(SYMBOL, free))
        r = ex.create_order(SYMBOL, "market", "sell", amount)
        print(json.dumps(r.get("info"), ensure_ascii=False)[:400])

    print("\n-- cancelando ordens restantes --")
    try:
        r = ex.cancel_all_orders(SYMBOL)
        out("cancel_all_orders", json.dumps(r, ensure_ascii=False)[:200])
    except Exception as exc:  # noqa: BLE001
        out("cancel_all_orders", f"FALHOU — {type(exc).__name__}: {exc}")

    print("\n-- reconciliação final (nunca confiar na resposta do cancelamento) --")
    free_final, ok = read_base_balance(ex)
    counts = dump_orders(ex, "restantes")
    if free_final > 0:
        out("!! ATENÇÃO", f"ainda sobrou {free_final} {BASE} — confira na Bitget")
        sys.exit(1)
    if any(c for c in counts.values() if c):
        out("!! ATENÇÃO", "ainda há ordem aberta — CANCELE NA MÃO na Bitget")
        sys.exit(1)
    if any(c is None for c in counts.values()):
        out("!! ATENÇÃO", "alguma gaveta não pôde ser lida — CONFIRA na Bitget")
        sys.exit(1)
    out("CONFIRMADO", "zerado — sem saldo, sem ordem")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--open", action="store_true")
    ap.add_argument("--trail", action="store_true")
    ap.add_argument("--inspect", action="store_true")
    ap.add_argument("--close", action="store_true")
    args = ap.parse_args()

    ex = build_exchange()
    if args.open:
        phase_open(ex)
    elif args.trail:
        phase_trail(ex)
    elif args.inspect:
        phase_inspect(ex)
    elif args.close:
        phase_close(ex)
    else:
        phase0(ex)


if __name__ == "__main__":
    main()
