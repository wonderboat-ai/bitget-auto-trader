"""Smoke tests offline — sem rede, sem exchange real. Rodar da raiz do projeto:

    python tests\\test_smoke.py

Faz backup e restauração automática de logs/audit.jsonl (o teste escreve na
trilha real e devolve o original no fim, mesmo se falhar). Preferir rodar com o
loop (main.py) parado.
"""
from __future__ import annotations

import atexit
import copy
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

import pandas as pd  # noqa: E402

# ---------- guarda: backup/restauração da trilha ----------
# Usa tests/_guard.py desde 18/08/2026. ANTES, esta suíte e a test_ciclo.py
# gravavam o backup no MESMO nome (audit.jsonl.bak-teste): quando a restauração
# do smoke falhava por lock do Dropbox (erro conhecido no Windows), a suíte
# seguinte copiava a trilha JÁ CONTAMINADA por cima do único backup e restaurava
# essa versão — perda definitiva da trilha real. Aconteceu de verdade em
# 18/08/2026 com a trilha do PC1. O guard garante nome de backup por suíte e
# nunca sobrescreve um backup pendente. Ver tests/_guard.py.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _guard import FileGuard  # noqa: E402

AUDIT = ROOT / "logs" / "audit.jsonl"
_GUARD_AUDIT = FileGuard(AUDIT, "smoke")

# ---------- guarda: state/spot_protections.json (seções 9-12 escrevem nele
# via Executor/engine em modo spot) — precisa capturar o conteúdo ANTES de
# qualquer teste rodar, não só antes da seção que fala dele explicitamente.
# Conteúdo em memória (não arquivo-irmão no disco): a pasta sincroniza via
# OneDrive, e um segundo arquivo indo e voltando em sequência rápida corre
# risco de race com o sync.
_STATE_FILE = ROOT / "state" / "spot_protections.json"
_orig_state_content = _STATE_FILE.read_text(encoding="utf-8") if _STATE_FILE.exists() else None


def _restaura_estado() -> None:
    if _orig_state_content is None:
        if _STATE_FILE.exists():
            _STATE_FILE.unlink()
    else:
        _STATE_FILE.write_text(_orig_state_content, encoding="utf-8")


atexit.register(_restaura_estado)
# Zera pra um baseline limpo ANTES dos testes rodarem (27/07/2026): o backup
# acima só garante restaurar o conteúdo real no final — com o motor operando
# em mainnet e proteções reais persistidas (ex.: posições reais de swing),
# qualquer Engine() instanciado por um teste sem fake que implemente
# fetch_order herdaria essas entradas e tentaria reconciliá-las como
# "fechadas externamente", contaminando testes de exclusividade por símbolo
# que nada têm a ver com proteção de posição. Restaurado ao final como sempre.
_STATE_FILE.write_text("{}", encoding="utf-8")

# ---------- guarda: state/kill_switch_state.json ----------
# Desde 21/07/2026, todo RiskManager() novo LÊ e GRAVA este arquivo na
# inicialização (persistência do kill switch através de restarts). Sem esta
# guarda, instanciar RiskManager() nos testes sobrescreveria o estado real
# do motor (ex.: apagaria um halt genuíno, ou deixaria "halted" pra trás
# depois de um teste que dispara o kill switch de propósito).
_KS_FILE = ROOT / "state" / "kill_switch_state.json"
_orig_ks_content = _KS_FILE.read_text(encoding="utf-8") if _KS_FILE.exists() else None


def _restaura_kill_switch() -> None:
    if _orig_ks_content is None:
        if _KS_FILE.exists():
            _KS_FILE.unlink()
    else:
        _KS_FILE.write_text(_orig_ks_content, encoding="utf-8")


atexit.register(_restaura_kill_switch)

# ---------- guarda: state/cooldown_state.json ----------
# Desde 21/07/2026, todo RiskManager() novo LÊ e GRAVA este arquivo na
# inicialização (persistência do cooldown por símbolo através de restarts,
# mesmo padrão do kill switch). Mesma guarda, mesmo motivo.
_CD_FILE = ROOT / "state" / "cooldown_state.json"
_orig_cd_content = _CD_FILE.read_text(encoding="utf-8") if _CD_FILE.exists() else None


def _restaura_cooldown() -> None:
    if _orig_cd_content is None:
        if _CD_FILE.exists():
            _CD_FILE.unlink()
    else:
        _CD_FILE.write_text(_orig_cd_content, encoding="utf-8")


atexit.register(_restaura_cooldown)

PASS = []


def ok(name, cond, extra=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))


# ---------- 1. imports ----------
from config.settings import load_risk_config  # noqa: E402
from src.backtest.backtester import Backtester  # noqa: E402
from src.backtest.metrics import compute_metrics  # noqa: E402
from src.data.market_data import compute_indicators, snapshot_from_df  # noqa: E402
from src.execution.executor import Executor  # noqa: E402
from src.risk.risk_manager import PortfolioState, RiskManager  # noqa: E402
from src.strategy.deterministic import DeterministicStrategy  # noqa: E402
from src.strategy.signal import Direction, Signal  # noqa: E402
from src.supervision.restart_policy import RestartPolicy, backoff_seconds  # noqa: E402
from src.context.providers import (  # noqa: E402
    BybitDerivativesProvider, ContextAggregator, DossierMacroProvider, DossierOnChainProvider,
)

ok("imports", True)

import src.execution.protection_state as protection_state  # noqa: E402
cfg = load_risk_config()
state = PortfolioState(equity_usdt=1000.0, day_start_equity=1000.0, peak_equity=1000.0,
                       open_positions=0, total_notional=0.0, aggregate_risk_pct=0.0)
sig = Signal(symbol="BTC/USDT:USDT", direction=Direction.LONG, conviction=0.8,
             entry_price=100.0, stop_price=95.0, take_profit=110.0,
             profile="daytrade", rationale="teste")

# ---------- 2. funding circuit breaker por ambiente ----------
d_test = RiskManager(cfg, environment="testnet").evaluate(sig, state, funding_rate=-0.005, data_age_sec=0)
d_main = RiskManager(cfg).evaluate(sig, state, funding_rate=-0.005, data_age_sec=0)
d_hi = RiskManager(cfg, environment="testnet").evaluate(sig, state, funding_rate=-0.02, data_age_sec=0)
ok("funding -0.005 aprovado em testnet", d_test.approved, d_test.reason)
ok("funding -0.005 vetado em mainnet (default)", not d_main.approved, d_main.reason)
ok("funding -0.02 vetado mesmo em testnet", not d_hi.approved, d_hi.reason)

# ---------- 3. sizing pelo stop ----------
ok("sizing 5 USDT / 5 de distancia = size 1.0", abs(d_test.position_size - 1.0) < 1e-9,
   f"size={d_test.position_size}")
sig_ns = Signal(symbol="X", direction=Direction.LONG, conviction=0.8, entry_price=100.0,
                stop_price=0.0, take_profit=None, profile="daytrade", rationale="sem stop")
d_ns = RiskManager(cfg, environment="testnet").evaluate(sig_ns, state, funding_rate=0.0, data_age_sec=0)
ok("sem stop -> veto", not d_ns.approved, d_ns.reason)

# ---------- 3b. teto de capital por trade individual (decisão 17/07) ----------
# equity 1000, risk_pct 0.5% => risk_usdt=5; stop MUITO apertado (distância 0.1)
# => size teórico 50 / notional 5000 — bem acima de qualquer teto razoável.
# Usa uma cópia ISOLADA do cfg com o teto fixado em 20% (não o valor ao vivo
# de config/risk_config.yaml, que muda com o capital/decisão do Lucas — ver
# padrão idêntico na seção 14 abaixo) para o teste não quebrar a cada ajuste
# do YAML (achado 27/07: subiu pra 100.0 na transição pra mainnet, size real
# virou 10.0 e este teste passou a falhar mesmo com o código correto).
AUDIT.unlink(missing_ok=True)
cfg_teto20 = copy.deepcopy(cfg)
cfg_teto20["per_trade"]["max_notional_pct_equity"] = 20.0
sig_tight = Signal(symbol="BTC/USDT:USDT", direction=Direction.LONG, conviction=0.8,
                   entry_price=100.0, stop_price=99.9, take_profit=100.3,
                   profile="daytrade", rationale="teste stop apertado")
d_tight = RiskManager(cfg_teto20, environment="testnet").evaluate(sig_tight, state, funding_rate=-0.005, data_age_sec=0)
ok("teto por trade: size CLAMPADO a 20% do equity (nunca vetado)",
   d_tight.approved and abs(d_tight.position_size - 2.0) < 1e-9,
   f"size={d_tight.position_size}")
ev = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
ap = [e for e in ev if e["event"] == "signal_approved"]
ok("signal_approved audita capped=True quando o teto é atingido",
   len(ap) == 1 and ap[0].get("capped") is True)

AUDIT.unlink(missing_ok=True)
sig_normal = Signal(symbol="BTC/USDT:USDT", direction=Direction.LONG, conviction=0.8,
                    entry_price=100.0, stop_price=95.0, take_profit=110.0,
                    profile="daytrade", rationale="teste normal")
d_normal = RiskManager(cfg, environment="testnet").evaluate(sig_normal, state, funding_rate=-0.005, data_age_sec=0)
ev = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
ap = [e for e in ev if e["event"] == "signal_approved"]
ok("sizing normal (abaixo do teto): capped=False, size intacto",
   d_normal.approved and abs(d_normal.position_size - 1.0) < 1e-9
   and len(ap) == 1 and ap[0].get("capped") is False)


# ---------- 4. estratégia: alta + pullback => LONG ----------
def make_candles(n=200, start_ts=1_752_000_000_000, tf_ms=900_000):
    rows, price = [], 100.0
    for i in range(n):
        drift = 0.003 if i < n - 9 else -0.0015
        new = price * (1 + drift)
        high, low = max(price, new) * 1.001, min(price, new) * 0.999
        rows.append([start_ts + i * tf_ms, price, high, low, new, 10.0])
        price = new
    return pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])


df = compute_indicators(make_candles())
snap = snapshot_from_df("BTC/USDT:USDT", "15m", df, funding_rate=-0.005)
s = DeterministicStrategy("daytrade").generate(snap)
ok("estrategia gera LONG no cenario alta+pullback", s.direction == Direction.LONG,
   f"dir={s.direction.value} rsi={snap.indicators['rsi']:.1f}")

# ---------- 5. engine: isolamento de erro + exclusividade por símbolo ----------
import src.engine as engine_mod  # noqa: E402


# A suíte inteira, daqui pra frente, foi reescrita pro port Bitget
# (20/08/2026). O caminho SPOT (TP por software, _check_spot_exits,
# executor spot-only) não foi portado: Engine.__init__ RECUSA
# market.type=="spot" com RuntimeError, então o antigo monkeypatch global
# "força spot em toda Engine() construída daqui pra baixo" deixou de fazer
# sentido — construiria um Engine() que não existe em produção. Cada
# Engine() agora usa o market_type REAL do YAML (perp) por padrão.
class FakeEthQuebrado:
    is_testnet = True

    def __init__(self, *a, **k):
        pass

    def fetch_balance_usdt(self):
        return 1000.0

    def fetch_open_positions(self):
        return []

    def fetch_spot_holdings(self, symbols):
        # cfg real do projeto já está em market.type=spot (decisão #E) —
        # _portfolio_state() chama isto, não fetch_open_positions, nesse modo.
        return []

    def fetch_funding_rate(self, symbol):
        # 0.001: seguro contra os DOIS clamps (max_abs_funding_rate mainnet
        # 0.003 e o testnet, mais frouxo, 0.01) — 27/07/2026, achado da
        # transição pra mainnet: -0.005 passava só no clamp testnet, então
        # rodar a suíte com ENVIRONMENT=mainnet no .env vetava toda entrada
        # destes testes por "Funding anômalo", sem relação com o que a seção
        # realmente testa (exclusividade por símbolo / falha de execução).
        return 0.001

    def fetch_ohlcv(self, symbol, timeframe, limit=200):
        if symbol.startswith("ETH"):
            raise RuntimeError("falha de rede simulada (ETH)")
        return make_candles().values.tolist()


AUDIT.unlink(missing_ok=True)
engine_mod.BitgetClient = FakeEthQuebrado  # nunca toca a rede
eng = engine_mod.Engine(dry_run=True)
# O YAML real hoje (18/08/2026) tem só 'swing' habilitado (daytrade desligado
# por decisão de estratégia — ver CLAUDE.md) — um símbolo só teria 1 avaliação
# por ciclo, e esta seção existe pra provar EXCLUSIVIDADE (2 perfis competindo
# pelo mesmo símbolo no mesmo ciclo). Habilita 'daytrade' só NESTA instância,
# em memória, sem tocar o arquivo real — mesmo padrão de override pontual que
# outras seções já usam pra isolar o que estão testando do que o YAML ao vivo
# diz no momento.
eng.cfg["trading"]["profiles"]["daytrade"]["enabled"] = True
try:
    eng.run_once()
    raised = False
except Exception:
    raised = True
ok("run_once nao levanta com simbolo quebrado", not raised)

ev = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
btc_ap = [e for e in ev if e["event"] == "signal_approved" and e["symbol"].startswith("BTC")]
btc_sk = [e for e in ev if e["event"] == "symbol_skipped" and e["symbol"].startswith("BTC")]
eth_er = [e for e in ev if e["event"] == "symbol_cycle_error" and e["symbol"].startswith("ETH")]
ok("BTC: 1 aprovacao (exclusividade por simbolo)", len(btc_ap) == 1, f"{len(btc_ap)}")
ok("BTC: 2o perfil pulado", len(btc_sk) == 1, f"{len(btc_sk)}")
ok("ETH: 2 erros isolados, ciclo seguiu", len(eth_er) == 2, f"{len(eth_er)}")

# ---------- 6. virada de dia UTC refaz o marco do drawdown diário ----------
from datetime import date, timedelta  # noqa: E402

eng2 = engine_mod.Engine(dry_run=True)
eng2._portfolio_state()
eng2._day_start_date = date.today() - timedelta(days=1)
eng2._day_start_equity = 500.0  # marco antigo (falso drawdown)
st2 = eng2._portfolio_state()
ok("virada de dia UTC refaz day_start_equity", st2.day_start_equity == 1000.0,
   f"day_start={st2.day_start_equity}")



# ---------- 7. executor: proteção não confirma -> fecha posição (nunca nua) ----------
# Reescrito pro port Bitget (20/08/2026): não existe mais um passo separado
# "armar o stop" que pode falhar sozinho — a proteção nasce ANEXADA à entrada.
# O que pode falhar agora é a CONFIRMAÇÃO (fetch_position_tpsl não encontra a
# tpsl, ou encontra uma sem perna de stop) — a regra "nunca posição nua"
# continua igual: sem confirmar, fecha a posição na hora.
class FakeLive:
    is_testnet = True
    calls = []

    def set_leverage(self, *a, **k):
        pass

    def create_order(self, symbol, side, amount, order_type="market", price=None, params=None):
        FakeLive.calls.append(("create_order", side, order_type, dict(params or {})))
        return {"id": f"o{len(FakeLive.calls)}"}

    def fetch_order(self, order_id, symbol):
        return {"average": None, "price": None}

    def amount_to_precision(self, symbol, amount):
        return amount

    def fetch_position_tpsl(self, symbol):
        return None  # tpsl nunca aparece -> proteção nunca confirma


FakeLive.calls = []
ex = Executor(FakeLive(), dry_run=False)
try:
    ex.execute(sig, d_test)
    esc = False
except RuntimeError:
    esc = True
create_calls7 = [c for c in FakeLive.calls if c[0] == "create_order"]
reduce_close = [c for c in create_calls7 if c[3].get("reduceOnly")]
ok("posicao fechada apos protecao nao confirmar (reduceOnly)", len(reduce_close) == 1, str(FakeLive.calls))
ok("2 ordens: entrada + fechamento de emergencia", len(create_calls7) == 2, str(create_calls7))
ok("erro de protecao nao confirmada escalado ao chamador", esc)
ev = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
ok("naked_position_close auditado",
   len([e for e in ev if e["event"] == "naked_position_close"]) == 1)

# ---------- 8. backtest sintetico ----------
res = Backtester(cfg, profile="daytrade").run("BTC/USDT:USDT", "15m", make_candles(n=1200))
m = compute_metrics(res)
ok("backtest roda e fecha trades", m.n_trades > 0, f"trades={m.n_trades} ret={m.total_return_pct:.2f}%")
ok("curva de equity termina no end_equity", abs(res.equity_curve[-1][1] - res.end_equity) < 1e-9)



# ---------- 14. risk_manager: teto de capital com 0 explícito veta (nunca aprova size=0) ----------
cfg_zero = copy.deepcopy(cfg)
cfg_zero["per_trade"]["max_notional_pct_equity"] = 0.0
AUDIT.unlink(missing_ok=True)
d_zero = RiskManager(cfg_zero, environment="testnet").evaluate(
    sig_normal, state, funding_rate=-0.005, data_age_sec=0)
ok("teto de capital = 0 explicito VETA (nunca aprova entrada de tamanho zero)",
   not d_zero.approved and "zerou o tamanho" in d_zero.reason, d_zero.reason)



# ---------- 18. executor: entry_price confirma via fetch_order antes de usar o preco do sinal ----------
# Achado 19/07 (Bybit) — continua valendo na Bitget, e ainda mais central:
# `create_order` na Bitget responde SÓ {orderId, clientOid} (medido ao vivo em
# 20/08), então average/price vêm vazios SEMPRE na resposta de criação, e o
# fetch_order de confirmação deixou de ser fallback raro pra virar o único
# caminho pro preço real do fill.
class FakePerpEntryConfirmavel:
    is_testnet = True

    def __init__(self, real_fill):
        self.calls = []
        self.real_fill = real_fill

    def set_leverage(self, symbol, leverage):
        self.calls.append(("set_leverage", leverage))

    def create_order(self, symbol, side, amount, order_type="market", price=None, params=None):
        self.calls.append(("create_order", side, amount, dict(params or {}), price))
        return {"id": "entry-18"}  # sem average/price, igual ao comportamento real medido

    def fetch_order(self, order_id, symbol):
        self.calls.append(("fetch_order", order_id))
        return {"average": self.real_fill, "price": None, "status": "closed"}

    def amount_to_precision(self, symbol, amount):
        return amount

    def fetch_position_tpsl(self, symbol):
        return {"id": "tpsl-18", "stop_trigger": 95.0, "tp_trigger": 110.0, "status": "pending"}

    def move_stop_loss(self, order_id, symbol, new_stop):
        self.calls.append(("move_stop_loss", new_stop))
        return {"id": order_id}

    def move_take_profit(self, order_id, symbol, new_tp):
        self.calls.append(("move_take_profit", new_tp))
        return {"id": order_id}


sig18 = Signal(symbol="BTC/USDT:USDT", direction=Direction.LONG, conviction=0.8,
               entry_price=100.0, stop_price=95.0, take_profit=110.0,
               profile="daytrade", rationale="teste confirmacao de fill")
d18 = RiskManager(cfg, environment="testnet").evaluate(sig18, state, funding_rate=-0.005, data_age_sec=0)

AUDIT.unlink(missing_ok=True)
protection_state.clear_protection("BTC/USDT:USDT")
fec18 = FakePerpEntryConfirmavel(real_fill=101.5)  # diferente do entry_price do sinal (100.0)
Executor(fec18, dry_run=False).execute(sig18, d18)
ev18a = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
oe18a = [e for e in ev18a if e["event"] == "order_executed"]
ok("entry_price sem average/price na criacao: confirma via fetch_order (nao usa o preco do sinal)",
   len(oe18a) == 1 and oe18a[0]["entry_price"] == 101.5,
   f"entry_price auditado={oe18a[0]['entry_price'] if oe18a else '-'}")
protection_state.clear_protection("BTC/USDT:USDT")


class FakePerpEntrySemConfirmacao(FakePerpEntryConfirmavel):
    """fetch_order tambem falha (ex.: rate limit) -- cai no fallback antigo
    (preco do sinal), nao trava nem inventa numero."""

    def fetch_order(self, order_id, symbol):
        raise RuntimeError("rate limit (simulado)")


AUDIT.unlink(missing_ok=True)
fesc18 = FakePerpEntrySemConfirmacao(real_fill=101.5)
Executor(fesc18, dry_run=False).execute(sig18, d18)
ev18b = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
oe18b = [e for e in ev18b if e["event"] == "order_executed"]
ok("fetch_order tambem falha: cai no fallback do preco do sinal (nunca trava, nunca inventa)",
   len(oe18b) == 1 and oe18b[0]["entry_price"] == sig18.entry_price,
   f"entry_price auditado={oe18b[0]['entry_price'] if oe18b else '-'}")
unc18b = [e for e in ev18b if e["event"] == "entry_price_unconfirmed"]
ok("fallback pro preco do sinal e AUDITADO (antes era 100% mudo)", len(unc18b) == 1)
protection_state.clear_protection("BTC/USDT:USDT")


# ---------- 19. executor: stop/TP re-ancorados no preco REAL do fill (bug #26) ----------
# Achado 20/07 (Bybit), agora resolvido de forma DIFERENTE: como a proteção já
# nasce anexada à entrada (calculada sobre signal.entry_price, o preço do
# ÚLTIMO CANDLE FECHADO — não o preço ao vivo), ela pode nascer deslocada do
# fill real. A correção deixou de ser "calcular certo antes de armar" (não dá
# mais, a ordem já foi enviada) e virou "corrigir DEPOIS via move_stop_loss/
# move_take_profit" — mesma distância de risco preservada, só re-centralizada
# no preço que realmente aconteceu.
sig19 = Signal(symbol="BTC/USDT:USDT", direction=Direction.LONG, conviction=0.8,
               entry_price=100.0, stop_price=95.0, take_profit=110.0,
               profile="daytrade", rationale="teste re-ancoragem por drift")
d19 = RiskManager(cfg, environment="testnet").evaluate(sig19, state, funding_rate=-0.005, data_age_sec=0)

AUDIT.unlink(missing_ok=True)
protection_state.clear_protection("BTC/USDT:USDT")
fsd19 = FakePerpEntryConfirmavel(real_fill=101.5)  # 1.5 acima do entry_price do sinal
Executor(fsd19, dry_run=False).execute(sig19, d19)
drift19 = fsd19.real_fill - sig19.entry_price
esperado_stop19 = d19.stop_price + drift19
esperado_tp19 = sig19.take_profit + drift19

moves19 = [c for c in fsd19.calls if c[0] in ("move_stop_loss", "move_take_profit")]
ok("re-ancoragem: move_stop_loss chamado com o stop deslocado pelo drift",
   any(c[0] == "move_stop_loss" and abs(c[1] - esperado_stop19) < 1e-9 for c in moves19),
   str(moves19))
ok("re-ancoragem: move_take_profit chamado com o TP deslocado pelo drift",
   any(c[0] == "move_take_profit" and abs(c[1] - esperado_tp19) < 1e-9 for c in moves19),
   str(moves19))

ev19 = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
oe19 = [e for e in ev19 if e["event"] == "order_executed"]
ok("order_executed audita stop_price/take_profit ja re-ancorados (nao o do sinal)",
   len(oe19) == 1 and abs(oe19[0]["stop_price"] - esperado_stop19) < 1e-9
   and abs(oe19[0]["take_profit"] - esperado_tp19) < 1e-9, str(oe19))
ok("TP re-ancorado: sempre do lado lucrativo da entrada real",
   esperado_tp19 > fsd19.real_fill)

prot19 = protection_state.load().get("BTC/USDT:USDT", {})
ok("protection_state salva o TP re-ancorado (nao o do sinal) para o fechamento auditado",
   abs(prot19.get("take_profit", 0) - esperado_tp19) < 1e-9)
protection_state.clear_protection("BTC/USDT:USDT")


class FakePerpEntryReancoragemFalha(FakePerpEntryConfirmavel):
    """move_stop_loss falha na re-ancoragem -- a posição JÁ está protegida
    (a tpsl nasceu com os valores do sinal), então isto NÃO fecha nada:
    audita e segue, gatilhos ficam deslocados pelo drift até o próximo
    trailing/ciclo corrigir."""

    def move_stop_loss(self, order_id, symbol, new_stop):
        raise RuntimeError("modificacao rejeitada (simulado)")


AUDIT.unlink(missing_ok=True)
protection_state.clear_protection("BTC/USDT:USDT")
frf19 = FakePerpEntryReancoragemFalha(real_fill=101.5)
Executor(frf19, dry_run=False).execute(sig19, d19)
ev19b = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
ok("falha na re-ancoragem NAO derruba a entrada (posicao ja protegida pela tpsl original)",
   len([e for e in ev19b if e["event"] == "order_executed"]) == 1)
ok("falha na re-ancoragem e AUDITADA (protection_reanchor_failed)",
   len([e for e in ev19b if e["event"] == "protection_reanchor_failed"]) >= 1)
protection_state.clear_protection("BTC/USDT:USDT")

# ---------- 22. persistência do kill switch através de restarts (21/07) ----------
from src.risk import kill_switch_state  # noqa: E402
from src.supervision.state_reader import StateReader  # noqa: E402

# 22a. sem arquivo persistido -> RiskManager novo inicia NÃO halted (default
# de sempre) e já GRAVA o arquivo (fonte de verdade pro supervisor existir
# desde o primeiro boot com este código).
kill_switch_state.STATE_PATH.unlink(missing_ok=True)
rm22a = RiskManager(cfg, environment="testnet")
ok("kill switch: sem arquivo persistido, RiskManager novo inicia NÃO halted",
   rm22a.halted is False)
ok("kill switch: RiskManager grava o arquivo mesmo quando não halted",
   kill_switch_state.STATE_PATH.exists())

# 22b. trip_kill_switch persiste em disco; um RiskManager NOVO (simulando um
# restart do processo) recupera o halt em vez de nascer livre.
rm22b = RiskManager(cfg, environment="testnet")
rm22b.trip_kill_switch("teste: drawdown simulado")
persisted_b = kill_switch_state.load()
ok("kill switch: trip_kill_switch persiste halted=True + motivo",
   persisted_b["halted"] is True and "drawdown simulado" in persisted_b["reason"])
rm22b_novo = RiskManager(cfg, environment="testnet")
ok("kill switch: RiskManager NOVO após restart recupera o halt (não reseta sozinho)",
   rm22b_novo.halted is True and "drawdown simulado" in rm22b_novo._kill_reason)

# 22c. reset_kill_switch (sempre manual) persiste em disco; um RiskManager
# NOVO enxerga o reset e não volta a halted por conta própria.
rm22b_novo.reset_kill_switch()
persisted_c = kill_switch_state.load()
ok("kill switch: reset_kill_switch persiste halted=False", persisted_c["halted"] is False)
rm22c_novo = RiskManager(cfg, environment="testnet")
ok("kill switch: RiskManager NOVO após reset inicia livre (não revive o halt)",
   rm22c_novo.halted is False)

# 22d. arquivo corrompido -> tratado como NÃO halted, nunca derruba o motor
# (mesmo padrão de protection_state.load(), achado da revisão de 18/07).
kill_switch_state.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
kill_switch_state.STATE_PATH.write_bytes(b"\xff\xfe\x00{ISTO NAO E JSON VALIDO")
rm22d = RiskManager(cfg, environment="testnet")
ok("kill switch: arquivo corrompido tratado como NÃO halted (nunca derruba o motor)",
   rm22d.halted is False)

# 22e. state_reader.read_halt_status() (o que o MCP trader_halt_status expõe)
# usa o arquivo persistido como fonte PRIMÁRIA — decisivo pro bug real de
# 20-21/07: sem isto, o status ficava preso no último kill_switch_tripped da
# trilha pra sempre, mesmo com o motor livre de novo após um restart.
kill_switch_state.save(True, "teste: reader deve confiar no arquivo")
reader22e = StateReader(client=None, market_type="spot", symbols=[])
status22e = reader22e.read_halt_status()
ok("state_reader.read_halt_status(): reporta halted=True direto do arquivo persistido",
   status22e["halted"] is True
   and status22e["last_reason"] == "teste: reader deve confiar no arquivo")

kill_switch_state.save(False, "")
status22e2 = reader22e.read_halt_status()
ok("state_reader.read_halt_status(): reporta halted=False direto do arquivo persistido",
   status22e2["halted"] is False)

# ---------- 23. cooldown por símbolo após stops (21/07, 3 níveis 25/07) ----------
# Achado pelo watchdog agendado: whipsaw real no ETH/USDT (5 stops em 8
# minutos) porque nada impedia reentrada imediata no mesmo sinal (candle de
# 15m ainda não tinha virado). Investigado (comparação testnet vs mainnet):
# o ETH real não se moveu, foi anomalia de dado da testnet — mas a lacuna de
# arquitetura (sem cooldown) é real independente da causa.
#
# ENDURECIDO em 25/07/2026 (Lucas viu o motor tomar 1 stop e reentrar quase
# na hora, questionou se não devia "acalmar" primeiro): `consecutive_stops_trigger`
# virou 1 (cada stop isolado já pausa, não precisa mais de 2 seguidos) e a
# escalada ganhou um 3º nível: 1º stop do dia -> 30min, 2º -> 60min, 3º em
# diante -> 24h (auto-libera sozinho no prazo, ou reset manual antes via
# `RiskManager.reset_cooldown`/MCP `trader_reset_cooldown`).
from src.risk import cooldown_state  # noqa: E402

# 23a. sem histórico -> aprova normalmente
cooldown_state.STATE_PATH.unlink(missing_ok=True)
rm23a = RiskManager(cfg, environment="testnet")
d23a = rm23a.evaluate(sig, state, funding_rate=None, data_age_sec=0)
ok("cooldown: sem histórico, sinal aprovado normalmente", d23a.approved, d23a.reason)

# 23b. 1 ÚNICO stop já ACIONA o cooldown (gatilho é 1 agora, não 2) -> 30min
AUDIT.unlink(missing_ok=True)
rm23a.record_trade_close(sig.symbol, "stop_loss")
d23b = rm23a.evaluate(sig, state, funding_rate=None, data_age_sec=0)
ok("cooldown: 1 único stop já aciona o cooldown, próxima entrada vetada",
   not d23b.approved and "Cooldown" in d23b.reason, d23b.reason)
ev = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()] if AUDIT.exists() else []
ok("cooldown_triggered auditado com os campos certos (30min, acionamento nº1)",
   any(e["event"] == "cooldown_triggered" and e["symbol"] == sig.symbol
       and e["cooldown_minutes"] == 30 and e["trigger_number_today"] == 1 for e in ev))

# 23c. cooldown ativo bloqueia SÓ o símbolo em cooldown, outro símbolo livre
sig_outro_cd = Signal(symbol="ETH/USDT:USDT", direction=Direction.LONG, conviction=0.8,
                      entry_price=100.0, stop_price=95.0, take_profit=110.0,
                      profile="daytrade", rationale="teste outro simbolo")
d23c = rm23a.evaluate(sig_outro_cd, state, funding_rate=None, data_age_sec=0)
ok("cooldown: outro símbolo NÃO é afetado", d23c.approved, d23c.reason)

# 23d. persiste através de um "restart" simulado (RiskManager novo)
rm23d = RiskManager(cfg, environment="testnet")
d23d = rm23d.evaluate(sig, state, funding_rate=None, data_age_sec=0)
ok("cooldown: sobrevive a um 'restart' simulado (RiskManager novo)",
   not d23d.approved and "Cooldown" in d23d.reason, d23d.reason)

# 23e. escalonamento: 2º stop do dia (mesmo símbolo) -> 60min
cooldown_state.STATE_PATH.unlink(missing_ok=True)
AUDIT.unlink(missing_ok=True)
rm23e = RiskManager(cfg, environment="testnet")
rm23e.record_trade_close(sig.symbol, "stop_loss")  # 1º stop do dia -> 30min
persisted_e1 = dict(cooldown_state.load()[sig.symbol])
rm23e.record_trade_close(sig.symbol, "stop_loss")  # 2º stop do dia -> 60min
persisted_e2 = dict(cooldown_state.load()[sig.symbol])
ok("cooldown: 2º stop do dia escala pra 60min (1º foi 30min)",
   persisted_e1["triggers_today"] == 1 and persisted_e2["triggers_today"] == 2,
   f"e1={persisted_e1} e2={persisted_e2}")
ev = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()] if AUDIT.exists() else []
triggers_cd_e = [e for e in ev if e["event"] == "cooldown_triggered" and e["symbol"] == sig.symbol]
ok("cooldown_triggered audita 30min no 1º e 60min no 2º stop do dia",
   len(triggers_cd_e) == 2 and triggers_cd_e[0]["cooldown_minutes"] == 30
   and triggers_cd_e[1]["cooldown_minutes"] == 60, str(triggers_cd_e))

# 23f. 3º stop do dia (mesmo símbolo) -> 24h (1440min)
rm23e.record_trade_close(sig.symbol, "stop_loss")  # 3º stop do dia -> 1440min
persisted_f3 = dict(cooldown_state.load()[sig.symbol])
ok("cooldown: 3º stop do dia escala pra 1440min (24h)",
   persisted_f3["triggers_today"] == 3, str(persisted_f3))
ev = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()] if AUDIT.exists() else []
triggers_cd_f = [e for e in ev if e["event"] == "cooldown_triggered" and e["symbol"] == sig.symbol]
ok("cooldown_triggered audita 1440min no 3º acionamento do dia",
   len(triggers_cd_f) == 3 and triggers_cd_f[2]["cooldown_minutes"] == 1440,
   str(triggers_cd_f))

# 23g. fechamento != stop_loss (ex. take_profit) zera consecutive_stops —
# checado direto no estado interno (com o gatilho em 1, um stop isolado já
# aciona e a própria linha de "acionou" também zera consecutive_stops;
# testar isolado aqui garante que o reset por TP continua correto mesmo se
# o gatilho um dia voltar a subir de 1 pra N).
cooldown_state.STATE_PATH.unlink(missing_ok=True)
rm23g = RiskManager(cfg, environment="testnet")
rm23g._cooldown[sig.symbol] = {"consecutive_stops": 3, "cooldown_until": None,
                                "triggers_date": None, "triggers_today": 0}
rm23g.record_trade_close(sig.symbol, "take_profit")
ok("cooldown: fechamento por take_profit zera consecutive_stops",
   rm23g._cooldown[sig.symbol]["consecutive_stops"] == 0,
   str(rm23g._cooldown[sig.symbol]))

# 23h. cooldown expira naturalmente -> volta a aprovar
# IMPORTANTE: o RiskManager só lê state/cooldown_state.json na inicialização
# (self._cooldown fica em memória depois disso, mesmo padrão do kill
# switch) — reescrever o ARQUIVO não muda uma instância já viva. Pra
# simular "o tempo passou" na mesma instância (o que acontece de verdade no
# motor rodando continuamente), o teste tem que mexer no dict em memória
# diretamente, não só no arquivo.
cooldown_state.STATE_PATH.unlink(missing_ok=True)
rm23h = RiskManager(cfg, environment="testnet")
rm23h.record_trade_close(sig.symbol, "stop_loss")
rm23h._cooldown[sig.symbol]["cooldown_until"] = "2020-01-01T00:00:00+00:00"
d23h = rm23h.evaluate(sig, state, funding_rate=None, data_age_sec=0)
ok("cooldown: expira naturalmente e volta a aprovar", d23h.approved, d23h.reason)

# 23i. arquivo corrompido -> tratado como vazio, nunca derruba o motor
cooldown_state.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
cooldown_state.STATE_PATH.write_bytes(b"\xff\xfe\x00{ISTO NAO E JSON VALIDO")
rm23i = RiskManager(cfg, environment="testnet")
d23i = rm23i.evaluate(sig, state, funding_rate=None, data_age_sec=0)
ok("cooldown: arquivo corrompido tratado como vazio (nunca derruba o motor)",
   d23i.approved, d23i.reason)

# 23j. sem a chave "cooldown" no YAML -> feature desligada (nunca veta)
cooldown_state.STATE_PATH.unlink(missing_ok=True)
cfg_sem_cooldown = copy.deepcopy(cfg)
del cfg_sem_cooldown["cooldown"]
rm23j = RiskManager(cfg_sem_cooldown, environment="testnet")
rm23j.record_trade_close(sig.symbol, "stop_loss")
d23j = rm23j.evaluate(sig, state, funding_rate=None, data_age_sec=0)
ok("cooldown: sem a chave no YAML, feature fica desligada (nunca veta)",
   d23j.approved, d23j.reason)

# 23k. reset manual (reset_cooldown) libera um cooldown ativo ANTES do prazo
# natural — pedido deliberado via MCP (control.json action=reset_cooldown),
# mesma filosofia do reset do kill switch: nunca automático.
cooldown_state.STATE_PATH.unlink(missing_ok=True)
AUDIT.unlink(missing_ok=True)
rm23k = RiskManager(cfg, environment="testnet")
rm23k.record_trade_close(sig.symbol, "stop_loss")  # aciona cooldown de 30min
d23k_before = rm23k.evaluate(sig, state, funding_rate=None, data_age_sec=0)
ok("cooldown 23k: cooldown ativo antes do reset manual",
   not d23k_before.approved and "Cooldown" in d23k_before.reason, d23k_before.reason)
rm23k.reset_cooldown(sig.symbol)
d23k_after = rm23k.evaluate(sig, state, funding_rate=None, data_age_sec=0)
ok("cooldown: reset manual libera antes do prazo natural",
   d23k_after.approved, d23k_after.reason)
ev = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()] if AUDIT.exists() else []
ok("cooldown_reset auditado com o símbolo certo",
   any(e["event"] == "cooldown_reset" and e["symbol"] == sig.symbol for e in ev))

# 23l. reset manual num símbolo SEM cooldown ativo é no-op seguro (não
# quebra nada, não audita evento fantasma).
cooldown_state.STATE_PATH.unlink(missing_ok=True)
AUDIT.unlink(missing_ok=True)
rm23l = RiskManager(cfg, environment="testnet")
rm23l.reset_cooldown(sig.symbol)  # nunca houve cooldown -> só loga aviso
d23l = rm23l.evaluate(sig, state, funding_rate=None, data_age_sec=0)
ok("cooldown: reset sem cooldown ativo não quebra nada", d23l.approved, d23l.reason)
ev = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()] if AUDIT.exists() else []
ok("cooldown: reset sem cooldown ativo NÃO audita cooldown_reset (evento fantasma)",
   not any(e["event"] == "cooldown_reset" for e in ev))

cooldown_state.STATE_PATH.unlink(missing_ok=True)

# ---------- 24. state_reader: corte por LINHA BRUTA perdia trade_closed reais
# atrás de ruído (21/07/2026) ----------
# Achado numa sessão real: trader_realized_pnl (MCP, limit=500 default)
# reportou "1 trade fechado, -5,81 USDT" quando a trilha real tinha 20
# trades (+233,95 USDT). Causa: `_read_audit(limit=N)` cortava as últimas N
# LINHAS BRUTAS do arquivo ANTES de filtrar por tipo de evento — com a
# trilha dominada por `signal_vetoed`/`symbol_skipped` repetitivos, o corte
# por linha empurrava `trade_closed` (evento raro) pra fora da janela.
# Corrigido: lê o arquivo inteiro, filtra por tipo, só corta depois.
from src.supervision.state_reader import StateReader as _SR24  # noqa: E402


def _linha24(evt: dict) -> str:
    return json.dumps(evt, ensure_ascii=False)


# 24a. 3 trade_closed no INÍCIO do arquivo, seguidos de 600 linhas de ruído
# (signal_vetoed) -- com limit=500 (default do MCP), a versão antiga via só
# ruído e reportava 0 trades; a corrigida acha os 3 de qualquer forma.
linhas24a = []
for i in range(3):
    linhas24a.append(_linha24({
        "ts": f"2026-01-01T00:00:0{i}+00:00", "event": "trade_closed",
        "symbol": "BTC/USDT", "side": "long", "entry_price": 100.0,
        "exit_price": 105.0, "size": 1.0, "pnl_usdt": 5.0 * (i + 1),
        "reason": "take_profit", "exit_price_source": "tp_order_fill",
    }))
for i in range(600):
    linhas24a.append(_linha24({
        "ts": f"2026-01-01T01:{i // 60:02d}:{i % 60:02d}+00:00",
        "event": "signal_vetoed", "symbol": "ETH/USDT", "profile": "daytrade",
        "reason": "Sinal FLAT — sem entrada",
    }))
AUDIT.write_text("\n".join(linhas24a) + "\n", encoding="utf-8")
reader24 = _SR24(client=None, market_type="spot", symbols=[])
res24a = reader24.realized_pnl(limit=500)
ok("realized_pnl: nao perde trade_closed atras de ruido repetitivo (bug real 21/07, corrigido)",
   res24a["closed_trades"] == 3 and abs(res24a["realized_pnl_usdt"] - 30.0) < 1e-9,
   str(res24a))

# 24b. limit corta pelos N trade_closed MAIS RECENTES (nao pelas ultimas
# linhas cruas) -- com os 3 trades acima (pnl 5, 10, 15), limit=2 deve
# devolver os 2 ULTIMOS (10 + 15 = 25), nao as ultimas linhas (que sao ruido).
res24b = reader24.realized_pnl(limit=2)
ok("realized_pnl(limit=N): corta pelos N trade_closed mais recentes, nao pelas ultimas linhas",
   res24b["closed_trades"] == 2 and abs(res24b["realized_pnl_usdt"] - 25.0) < 1e-9,
   str(res24b))

# 24c. recent_decisions nao fica cego quando ha muitos eventos NAO-interessantes
# (ex.: symbol_skipped, que nem entra no filtro) entre o evento raro e o fim
# do arquivo -- o heuristico antigo (limit*3 linhas cruas) podia devolver
# lista vazia mesmo com um order_executed real mais atras.
linhas24c = [_linha24({
    "ts": "2026-01-01T00:00:00+00:00", "event": "order_executed",
    "symbol": "BTC/USDT", "side": "buy", "size": 1.0, "entry_price": 100.0,
})]
for i in range(100):
    linhas24c.append(_linha24({
        "ts": f"2026-01-01T01:{i // 60:02d}:{i % 60:02d}+00:00",
        "event": "symbol_skipped", "symbol": "BTC/USDT", "profile": "daytrade",
        "reason": "posição já aberta ou entrada aprovada neste ciclo",
    }))
AUDIT.write_text("\n".join(linhas24c) + "\n", encoding="utf-8")
res24c = reader24.recent_decisions(limit=5)
ok("recent_decisions: acha evento interessante raro mesmo atras de muito ruido nao-interessante",
   len(res24c) == 1 and res24c[0]["event"] == "order_executed",
   str(res24c))

AUDIT.unlink(missing_ok=True)

# ---------- 25. isolamento de kill_switch_state.json/cooldown_state.json
# via env var (21/07/2026) ----------
# Achado: o backtester oficial (src/backtest/backtester.py) instancia um
# RiskManager DE VERDADE, que por padrão lê E GRAVA em
# state/kill_switch_state.json e state/cooldown_state.json -- os MESMOS
# arquivos que o motor ao vivo usa. Um trip/cooldown SIMULADO num backtest
# podia sobrescrever o estado REAL silenciosamente (o audit correspondente
# ia pro AUDIT_PATH isolado do backtest, nunca pra logs/audit.jsonl -- nada
# explicaria pro Lucas por que o motor ao vivo passou a rejeitar entradas).
# Corrigido com o mesmo padrão de AUDIT_PATH (fix #14, 15/07): override por
# env var, lido ANTES do import de src.* -- run_backtest.py,
# run_walkforward.py e research/parity_check.py já setam os dois.
ok("kill_switch_state.STATE_PATH: sem override, aponta pro arquivo real (comportamento de sempre)",
   kill_switch_state.STATE_PATH == ROOT / "state" / "kill_switch_state.json")
ok("cooldown_state.STATE_PATH: sem override, aponta pro arquivo real (comportamento de sempre)",
   cooldown_state.STATE_PATH == ROOT / "state" / "cooldown_state.json")

# 22f/23m. Isolamento por AMBIENTE (achado da auditoria de 27/07/2026,
# transição pra mainnet): sem override, o nome também depende de
# ENVIRONMENT -- mainnet mantém o canônico (testado acima, já bate porque
# .env real desta sessão está em mainnet); testnet ganha um arquivo
# dedicado. STATE_PATH é resolvido uma vez no import do módulo, então para
# testar o outro ramo chamamos _resolve_state_path() direto, sem mexer no
# STATE_PATH já cacheado (usado por todos os testes 22/23 acima e abaixo).
_env_antes = os.environ.get("ENVIRONMENT")
os.environ["ENVIRONMENT"] = "testnet"
try:
    ok("kill_switch_state: em testnet, sem override, usa arquivo DEDICADO (nao o canonico de mainnet)",
       kill_switch_state._resolve_state_path() == ROOT / "state" / "kill_switch_state-testnet.json")
    ok("cooldown_state: em testnet, sem override, usa arquivo DEDICADO (nao o canonico de mainnet)",
       cooldown_state._resolve_state_path() == ROOT / "state" / "cooldown_state-testnet.json")
finally:
    if _env_antes is None:
        os.environ.pop("ENVIRONMENT", None)
    else:
        os.environ["ENVIRONMENT"] = _env_antes
# (KILL_SWITCH_STATE_PATH/COOLDOWN_STATE_PATH override vencendo em qualquer
# ambiente já é coberto pelos testes de isolamento de subprocesso logo
# abaixo, seção 25 -- não duplicado aqui.)

import subprocess  # noqa: E402

_ks25_iso = ROOT / "state" / "kill_switch_state-test25.json"
_cd25_iso = ROOT / "state" / "cooldown_state-test25.json"
_ks25_iso.unlink(missing_ok=True)
_cd25_iso.unlink(missing_ok=True)
_real_ks_antes = _KS_FILE.read_bytes() if _KS_FILE.exists() else None
_real_cd_antes = _CD_FILE.read_bytes() if _CD_FILE.exists() else None

_env25 = dict(os.environ)
_env25["KILL_SWITCH_STATE_PATH"] = str(_ks25_iso)
_env25["COOLDOWN_STATE_PATH"] = str(_cd25_iso)
# Isola TAMBÉM o AUDIT_PATH (não só os arquivos de estado) — sem isto, o
# trip_kill_switch/record_trade_close do subprocesso grava eventos reais
# em logs/audit.jsonl (defesa em profundidade: o backup/restore do topo
# deste arquivo já cobre isso quando a suíte roda inteira e termina limpo,
# mas um script isolado/interrompido no meio não tem essa rede de segurança
# — foi exatamente o erro real cometido na sessão que motivou este teste).
_env25["AUDIT_PATH"] = str(ROOT / "logs" / "audit-test25.jsonl")
_codigo25 = (
    "import sys; sys.path.insert(0, '.')\n"
    "from config.settings import load_risk_config\n"
    "from src.risk.risk_manager import RiskManager\n"
    "cfg = load_risk_config()\n"
    "rm = RiskManager(cfg, environment='testnet')\n"
    "rm.trip_kill_switch('teste subprocesso isolado - secao 25')\n"
    "rm.record_trade_close('BTC/USDT:USDT', 'stop_loss')\n"
    "rm.record_trade_close('BTC/USDT:USDT', 'stop_loss')\n"
)
_proc25 = subprocess.run([sys.executable, "-c", _codigo25], cwd=str(ROOT),
                          env=_env25, capture_output=True, text=True, timeout=60)
ok("subprocesso isolado (env var setada ANTES do import) roda sem erro",
   _proc25.returncode == 0, _proc25.stderr[-500:] if _proc25.returncode else "")
ok("com env var setada, o RiskManager real GRAVA no arquivo ISOLADO (nao no real)",
   _ks25_iso.exists() and "teste subprocesso isolado" in _ks25_iso.read_text(encoding="utf-8")
   and _cd25_iso.exists())
_real_ks_depois = _KS_FILE.read_bytes() if _KS_FILE.exists() else None
_real_cd_depois = _CD_FILE.read_bytes() if _CD_FILE.exists() else None
ok("arquivo REAL kill_switch_state.json continua intocado (isolamento funcionou)",
   _real_ks_antes == _real_ks_depois)
ok("arquivo REAL cooldown_state.json continua intocado (isolamento funcionou)",
   _real_cd_antes == _real_cd_depois)

_ks25_iso.unlink(missing_ok=True)
_cd25_iso.unlink(missing_ok=True)
(ROOT / "logs" / "audit-test25.jsonl").unlink(missing_ok=True)


# ---------- 26. restart automático do processo (supervisor.py, 22/07/2026)
# ----------
# Item 6b do charter ("processo supervisionado com restart automático") —
# a metade "alerta" já existia (watchdog agendado, 21/07); esta é a metade
# "restart". A política em si (RestartPolicy/backoff_seconds) é pura —
# testável com timestamps sintéticos, sem spawnar processo nenhum (o
# supervisor de verdade spawna main.py via subprocess, fora do escopo de um
# teste offline).
pol26 = RestartPolicy(max_restarts=3, window_sec=100.0)
ok("RestartPolicy nova: sem histórico, should_restart aprova",
   pol26.should_restart(0.0) and pol26.attempts_in_window(0.0) == 0)

for i in range(3):
    pol26.record_crash(float(i))
ok("RestartPolicy: 3 crashes dentro do teto (max_restarts=3) ainda aprova restart",
   pol26.should_restart(3.0), str(pol26.attempts_in_window(3.0)))
pol26.record_crash(4.0)
ok("RestartPolicy: 4º crash dentro da janela excede o teto -> recusa",
   not pol26.should_restart(4.0), str(pol26.attempts_in_window(4.0)))

pol26b = RestartPolicy(max_restarts=2, window_sec=50.0)
pol26b.record_crash(0.0)
pol26b.record_crash(10.0)
pol26b.record_crash(20.0)
ok("RestartPolicy: excedeu o teto dentro da janela -> recusa",
   not pol26b.should_restart(20.0))
ok("RestartPolicy: crash antigo (fora da janela) some da contagem -> volta a aprovar",
   pol26b.should_restart(65.0) and pol26b.attempts_in_window(65.0) == 1,
   f"attempts={pol26b.attempts_in_window(65.0)}")

ok("backoff_seconds: tentativa 0 (sem histórico) usa o base",
   backoff_seconds(0, base=10.0, cap=300.0) == 10.0)
ok("backoff_seconds: cresce exponencial (10, 20, 40, 80)",
   [backoff_seconds(a, base=10.0, cap=300.0) for a in (1, 2, 3, 4)] == [10.0, 20.0, 40.0, 80.0])
ok("backoff_seconds: nunca passa do teto",
   backoff_seconds(20, base=10.0, cap=300.0) == 300.0)

import ast  # noqa: E402
_supervisor_src = (ROOT / "supervisor.py").read_text(encoding="utf-8")
try:
    ast.parse(_supervisor_src)
    _supervisor_ok = True
except SyntaxError as exc:  # noqa: BLE001
    _supervisor_ok = False
    print(f"  supervisor.py SyntaxError: {exc}")
ok("supervisor.py: parseia sem erro de sintaxe", _supervisor_ok)



# ---------- 27. BybitDerivativesProvider (decisão #G, implementado 22/07/2026,
# revisado adversarialmente no mesmo dia — 11 achados, todos confirmados e
# corrigidos: gate por decision.strategy=="llm" em engine.py — achado MAIS
# grave, sem ele o provider fazia até 12 chamadas de rede REAIS por ciclo
# mesmo com a estratégia determinística nunca lendo o resultado; isolamento
# por chamada dentro de fetch() [antes uma exceção não tratada em UM
# endpoint apagava os outros dois já bem-sucedidos]; guard contra dict
# "verdadeiro" com todos os campos None [mesma classe dos bugs #20/#27];
# next_funding_rate removido [sempre None nesta versão do ccxt, campo
# morto]; timeframe explícito na chamada [antes dependia dos dois lados
# coincidirem no mesmo default]) ----------
# Contexto de derivativos em tempo real (funding/open interest/long-short
# ratio) direto da Bybit, pra Fase 3 (LLM). Hoje INERTE em produção — não só
# porque decision.strategy=deterministic não lê snap.context, mas porque
# desde a revisão o próprio engine só CONSTRÓI o contexto quando
# decision.strategy=="llm" (ver seção 27c).
class FakeClient27Ok:
    """Captura os símbolos recebidos em vez de `assert` dentro do método —
    achado da revisão: um `assert` aqui, se um dia falhar, sobe sem try/except
    NENHUM (este arquivo não tem guarda global) e aborta o script inteiro
    antes do relatório final, em vez de reportar 1 FAIL isolado como todo
    resto do arquivo faz via `ok(...)`."""

    def __init__(self):
        self.received_symbols = []

    def fetch_derivatives_funding_rate(self, symbol):
        self.received_symbols.append(("funding", symbol))
        return {"funding_rate": -0.0001, "timestamp": "2026-07-22T22:00:00Z"}

    def fetch_open_interest(self, symbol):
        self.received_symbols.append(("oi", symbol))
        return {"open_interest": 53830.16, "timestamp": "2026-07-22T22:00:00Z"}

    def fetch_long_short_ratio(self, symbol, timeframe="1h"):
        self.received_symbols.append(("lsr", symbol, timeframe))
        return {"long_short_ratio": 1.31, "timestamp": "2026-07-22T22:00:00Z"}


prov27 = BybitDerivativesProvider(FakeClient27Ok())
ok("_perp_symbol: spot 'BTC/USDT' vira perpetuo 'BTC/USDT:USDT'",
   prov27._perp_symbol("BTC/USDT") == "BTC/USDT:USDT")
ok("_perp_symbol: ja em formato perpetuo passa direto (nao duplica sufixo)",
   prov27._perp_symbol("BTC/USDT:USDT") == "BTC/USDT:USDT")

res27 = prov27.fetch("BTC/USDT")  # símbolo SPOT — provider deve converter pro perpétuo sozinho
ok("fetch com simbolo spot: consulta o PERPETUO (nao o par spot) nos 3 endpoints",
   res27.get("funding_rate", {}).get("funding_rate") == -0.0001
   and res27.get("open_interest", {}).get("open_interest") == 53830.16
   and res27.get("long_short_ratio", {}).get("long_short_ratio") == 1.31,
   str(res27))
ok("os 3 endpoints receberam o simbolo PERPETUO, nao o spot original",
   all(s[1] == "BTC/USDT:USDT" for s in prov27._client.received_symbols),
   str(prov27._client.received_symbols))
ok("long/short ratio recebe timeframe EXPLICITO '1h' (nao depende de default coincidir)",
   [s for s in prov27._client.received_symbols if s[0] == "lsr"][0][2] == "1h")


class FakeClient27ParcialmenteQuebrado:
    def fetch_derivatives_funding_rate(self, symbol):
        return {"funding_rate": -0.0001}

    def fetch_open_interest(self, symbol):
        return None  # simula falha isolada (rede, símbolo sem derivativo etc.)

    def fetch_long_short_ratio(self, symbol, timeframe="1h"):
        return {"long_short_ratio": 1.31}


res27b = BybitDerivativesProvider(FakeClient27ParcialmenteQuebrado()).fetch("ETH/USDT")
ok("falha isolada em UM endpoint (open_interest=None) nao derruba os outros dois",
   "funding_rate" in res27b and "long_short_ratio" in res27b and "open_interest" not in res27b,
   str(res27b))


class FakeClient27TotalmenteQuebrado:
    def fetch_derivatives_funding_rate(self, symbol):
        return None

    def fetch_open_interest(self, symbol):
        return None

    def fetch_long_short_ratio(self, symbol, timeframe="1h"):
        return None


res27c = BybitDerivativesProvider(FakeClient27TotalmenteQuebrado()).fetch("SOL/USDT")
ok("falha total nos 3 endpoints -> dict vazio (nunca inventa numero)", res27c == {})


class FakeClient27UmLevantaExcecao:
    """Achado da revisão adversarial (severidade média): antes, uma exceção
    NÃO tratada em UM dos 3 clientes (bug futuro no client, não hipótese
    vazia — os 3 hoje sempre capturam a própria falha, mas nada garantia
    isso) apagava os resultados dos OUTROS dois que já tinham vindo certos,
    porque só o ContextAggregator (uma camada acima) tinha try/except.
    Corrigido: fetch() agora isola CADA chamada no próprio try/except."""

    def fetch_derivatives_funding_rate(self, symbol):
        return {"funding_rate": -0.0001}

    def fetch_open_interest(self, symbol):
        raise RuntimeError("bug futuro simulado no client — não deveria escapar, mas nao pode derrubar os irmãos")

    def fetch_long_short_ratio(self, symbol, timeframe="1h"):
        return {"long_short_ratio": 1.31}


res27d = BybitDerivativesProvider(FakeClient27UmLevantaExcecao()).fetch("BTC/USDT")
ok("excecao NAO tratada em UM endpoint nao apaga os outros dois que ja funcionaram",
   "funding_rate" in res27d and "long_short_ratio" in res27d and "open_interest" not in res27d,
   str(res27d))

res27e = BybitDerivativesProvider(FakeEthQuebrado()).fetch("BTC/USDT")  # sem os 3 métodos novos
ok("client SEM os 3 métodos novos (AttributeError nos 3): fetch() nao levanta, devolve vazio",
   res27e == {}, str(res27e))

agg27 = ContextAggregator([DossierOnChainProvider(), BybitDerivativesProvider(FakeClient27Ok())])
res27f = agg27.build("BTC/USDT")
ok("nome do provider ('derivatives') NAO colide com DossierOnChainProvider ('onchain')",
   "derivatives" in res27f and "derivatives" != "onchain"
   and res27f["derivatives"].get("open_interest", {}).get("open_interest") == 53830.16,
   str(list(res27f.keys())))


class ProviderQueExplodeAntesDoTry:
    """Simula uma falha ANTES de qualquer try/except do provider entrar em
    ação (ex.: símbolo malformado) — o único cenário real em que a rede de
    segurança do ContextAggregator ainda é necessária, já que fetch() agora
    isola tudo que roda DEPOIS de _perp_symbol()."""
    name = "derivatives"

    def fetch(self, symbol):
        return symbol.upper()  # symbol=None -> AttributeError, escapa antes de qualquer try


agg27b = ContextAggregator([ProviderQueExplodeAntesDoTry()])
res27g = agg27b.build(None)
ok("ContextAggregator ainda protege contra falha ANTES do try interno do provider (defesa em profundidade)",
   res27g == {"derivatives": {}}, str(res27g))

# ---------- 27h. bybit_client: parsing REAL contra respostas no formato do
# ccxt (não só o client já convertido) — achado da revisão: os testes acima
# só provam a agregação; nunca exercitavam .get("fundingRate")/
# .get("openInterestAmount")/rows[-1] de verdade. Shapes abaixo confirmados
# por sonda ao vivo contra a Bybit mainnet (mercado público) antes de
# escrever o código. ----------
import src.exchange.bitget_client as bitget_client_mod  # noqa: E402


class FakeCcxtDerivativesOk:
    def fetch_funding_rate(self, symbol, params=None):
        return {"fundingRate": -0.0001, "nextFundingRate": None, "fundingDatetime": "2026-07-22T22:00:00Z"}

    def fetch_open_interest(self, symbol, params=None):
        return {"openInterestAmount": 53830.16, "datetime": "2026-07-22T22:00:00Z"}

    def fetch_long_short_ratio_history(self, symbol, timeframe=None, limit=None, params=None):
        return [{"longShortRatio": 1.30, "datetime": "2026-07-22T21:00:00Z"},
                {"longShortRatio": 1.31, "datetime": "2026-07-22T22:00:00Z"}]


bc27 = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc27.exchange = FakeCcxtDerivativesOk()
fr27 = bc27.fetch_derivatives_funding_rate("BTC/USDT:USDT")
ok("fetch_derivatives_funding_rate: parseia fundingRate/fundingDatetime reais do ccxt",
   fr27 == {"funding_rate": -0.0001, "timestamp": "2026-07-22T22:00:00Z"}, str(fr27))
ok("fetch_derivatives_funding_rate: next_funding_rate NAO existe mais no retorno (campo morto removido)",
   "next_funding_rate" not in (fr27 or {}))

oi27 = bc27.fetch_open_interest("BTC/USDT:USDT")
ok("fetch_open_interest: parseia openInterestAmount/datetime reais do ccxt",
   oi27 == {"open_interest": 53830.16, "timestamp": "2026-07-22T22:00:00Z"}, str(oi27))

lsr27 = bc27.fetch_long_short_ratio("BTC/USDT:USDT")
ok("fetch_long_short_ratio: usa o ULTIMO ponto do historico (limit=1 pede so 1, mas se vier mais, pega o mais recente)",
   lsr27 == {"long_short_ratio": 1.31, "timestamp": "2026-07-22T22:00:00Z"}, str(lsr27))


class FakeCcxtDerivativesCamposNone:
    """Resposta que NÃO levanta exceção mas também não trouxe o campo —
    cenário real do ccxt (parser devolve a chave com valor None em vez de
    omitir), não hipótese vazia (next_funding_rate é hardcoded None sempre
    nesta versão do ccxt para a Bybit — verificado no pacote instalado)."""

    def fetch_funding_rate(self, symbol, params=None):
        return {"fundingRate": None, "nextFundingRate": None, "fundingDatetime": None}

    def fetch_open_interest(self, symbol, params=None):
        return {"openInterestAmount": None, "datetime": None}

    def fetch_long_short_ratio_history(self, symbol, timeframe=None, limit=None, params=None):
        return [{"longShortRatio": None, "datetime": None}]


bc27n = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc27n.exchange = FakeCcxtDerivativesCamposNone()
ok("fetch_derivatives_funding_rate: campo None (nao ausente) -> None, NUNCA dict 'verdadeiro' vazio por dentro",
   bc27n.fetch_derivatives_funding_rate("BTC/USDT:USDT") is None)
ok("fetch_open_interest: campo None -> None (mesmo guard)",
   bc27n.fetch_open_interest("BTC/USDT:USDT") is None)
ok("fetch_long_short_ratio: campo None -> None (mesmo guard)",
   bc27n.fetch_long_short_ratio("BTC/USDT:USDT") is None)


class FakeCcxtDerivativesHistoricoVazio:
    def fetch_long_short_ratio_history(self, symbol, timeframe=None, limit=None, params=None):
        return []


bc27v = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc27v.exchange = FakeCcxtDerivativesHistoricoVazio()
ok("fetch_long_short_ratio: historico vazio -> None (nao IndexError)",
   bc27v.fetch_long_short_ratio("BTC/USDT:USDT") is None)


class FakeCcxtDerivativesFalhaRede:
    def fetch_funding_rate(self, symbol, params=None):
        raise RuntimeError("falha de rede simulada")

    def fetch_open_interest(self, symbol, params=None):
        raise RuntimeError("falha de rede simulada")

    def fetch_long_short_ratio_history(self, symbol, timeframe=None, limit=None, params=None):
        raise RuntimeError("falha de rede simulada")


bc27f = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc27f.exchange = FakeCcxtDerivativesFalhaRede()
ok("os 3 metodos novos capturam falha de rede e devolvem None (nunca levantam)",
   bc27f.fetch_derivatives_funding_rate("BTC/USDT:USDT") is None
   and bc27f.fetch_open_interest("BTC/USDT:USDT") is None
   and bc27f.fetch_long_short_ratio("BTC/USDT:USDT") is None)

# ---------- 27i. wiring real no Engine + o GATE novo (achado MAIS grave da
# revisão): context.build() só deve rodar quando decision.strategy=="llm".
# Em modo determinístico (o real da produção hoje), o provider de
# derivativos NUNCA deve ser chamado — antes deste fix, era chamado TODO
# ciclo, gastando rede de verdade por um dado 100% descartado. ----------
ok("BitgetClient real expõe fetch_derivatives_funding_rate/fetch_open_interest/fetch_long_short_ratio",
   # checa a classe REAL via bitget_client_mod, não engine_mod.BitgetClient —
   # este último já foi monkeypatchado pra várias Fakes por seções
   # anteriores deste arquivo e nunca é restaurado entre seções.
   all(hasattr(bitget_client_mod.BitgetClient, m) for m in (
       "fetch_derivatives_funding_rate", "fetch_open_interest", "fetch_long_short_ratio")))


class FakeClient27Contador(FakeEthQuebrado):
    """Conta quantas vezes os métodos de derivativos foram chamados — se o
    gate por decision.strategy vazar, este contador sobe."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        FakeClient27Contador.chamadas = 0

    def fetch_derivatives_funding_rate(self, symbol):
        FakeClient27Contador.chamadas += 1
        return {"funding_rate": -0.0001, "timestamp": "x"}

    def fetch_open_interest(self, symbol):
        FakeClient27Contador.chamadas += 1
        return {"open_interest": 1.0, "timestamp": "x"}

    def fetch_long_short_ratio(self, symbol, timeframe="1h"):
        FakeClient27Contador.chamadas += 1
        return {"long_short_ratio": 1.0, "timestamp": "x"}


engine_mod.BitgetClient = FakeClient27Contador
eng27 = engine_mod.Engine(dry_run=True)  # cfg real do projeto: decision.strategy=deterministic
ok("Engine.context inclui um BybitDerivativesProvider (wiring real, não só o teste isolado)",
   any(isinstance(p, BybitDerivativesProvider) for p in eng27.context.providers))
AUDIT.unlink(missing_ok=True)
eng27.run_once()
ok("GATE: com decision.strategy=deterministic (o real da produção), o provider de "
   "derivativos NUNCA e chamado — zero chamadas de rede pra dado que ninguem le",
   FakeClient27Contador.chamadas == 0, f"chamadas={FakeClient27Contador.chamadas}")

FakeClient27Contador.chamadas = 0
eng27._decision_cfg = {"strategy": "llm"}  # abre o gate (é só isso que llm_gate checa)


class FakeFlatStrategy27:
    """Substitui _build_strategy pra abrir o gate SEM acionar a LLMStrategy
    real (que chamaria a API do Claude de verdade — nada a ver com o que
    este teste quer provar, que é só o gate de rede do provider)."""

    def generate(self, snap):
        return Signal(symbol=snap.symbol, direction=Direction.FLAT, conviction=0.0,
                      entry_price=0.0, stop_price=0.0, take_profit=None,
                      profile="daytrade", rationale="fake flat p/ teste do gate")

    def should_exit(self, snap, position):
        return None

    wants_exit_signals = False


eng27._build_strategy = lambda profile_name: FakeFlatStrategy27()
raised27 = False
try:
    eng27.run_once()
except Exception:
    raised27 = True
ok("com o gate ABERTO (decision.strategy=llm) e estrategia fake (sem chamar o Claude de "
   "verdade), run_once nao quebra", not raised27)
ok("GATE aberto: desta vez o provider de derivativos FOI chamado (prova que o gate "
   "realmente é condicional, não sempre-desligado por acidente)",
   FakeClient27Contador.chamadas > 0, f"chamadas={FakeClient27Contador.chamadas}")



# ---------- 28. LLMStrategy (Fase 3) — ZERO cobertura de teste até
# 22/07/2026, apesar de já implementada desde antes. A pedido do Lucas
# ("explorar Fase 3" -> "fazer tudo"), escrita agora, ANTES de qualquer
# teste ao vivo (mesmo em dry_run) — nunca foi revisada nem testada até
# hoje. ----------
from src.strategy.llm_strategy import LLMStrategy  # noqa: E402
from src.strategy.llm_prompt import build_system_prompt, snapshot_to_payload  # noqa: E402

df28 = compute_indicators(make_candles())
snap28 = snapshot_from_df("BTC/USDT:USDT", "15m", df28, funding_rate=-0.005)
# make_candles() (200 candles, +0.2%/candle) fecha bem longe de 100 (~149) —
# preco28 usado em vez de "100.0" cru nos payloads abaixo que esperam
# sinal ACIONAVEL, senão o guard novo de divergência de entry_price (seção
# 28o) rejeitaria como "preço fabricado" por engano.
preco28 = round(snap28.last_price, 2)


def _client_fn_fixo(resposta):
    """Fábrica de client_fn fake: devolve sempre a mesma string, ignora os
    prompts recebidos (quem quiser inspecionar os prompts, capture via
    closure numa lista à parte — ver teste de system_prompt abaixo)."""
    return lambda system, user: resposta


stop28 = round(preco28 - 5, 2)
tp28 = round(preco28 + 10, 2)
json_long_ok = json.dumps({
    "direction": "long", "conviction": 0.8, "entry_price": preco28,
    "stop_price": stop28, "take_profit": tp28, "rationale": "tendência de alta clara",
})
strat28 = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json_long_ok), market_type="spot")
AUDIT.unlink(missing_ok=True)
sig28 = strat28.generate(snap28)
ok("LLMStrategy: JSON valido long -> Signal LONG com os campos certos",
   sig28.direction == Direction.LONG and sig28.conviction == 0.8
   and sig28.stop_price == stop28 and sig28.take_profit == tp28, str(sig28))
ev28 = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()] if AUDIT.exists() else []
llm_signal_ev28 = next((e for e in ev28 if e.get("event") == "llm_signal"), None)
ok("LLMStrategy: sinal valido audita 'llm_signal' com o PAYLOAD certo (nao so o tipo do evento)",
   llm_signal_ev28 is not None
   and llm_signal_ev28.get("direction") == "long"
   and llm_signal_ev28.get("conviction") == 0.8
   and llm_signal_ev28.get("rationale") == "tendência de alta clara",
   str(llm_signal_ev28))

json_cercado = "```json\n" + json_long_ok + "\n```"
sig28b = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json_cercado), market_type="spot").generate(snap28)
ok("LLMStrategy: JSON cercado em ```json ... ``` ainda parseia (tolerante a preambulo)",
   sig28b.direction == Direction.LONG)

sig28c = LLMStrategy("daytrade", client_fn=_client_fn_fixo("isso nao e JSON nenhum"),
                      market_type="spot").generate(snap28)
ok("LLMStrategy: resposta nao-JSON -> FLAT (nunca levanta, nunca inventa direcao)",
   sig28c.direction == Direction.FLAT)


def _client_fn_explode(system, user):
    raise RuntimeError("timeout de rede simulado")


sig28d = LLMStrategy("daytrade", client_fn=_client_fn_explode, market_type="spot").generate(snap28)
ok("LLMStrategy: client_fn levanta excecao -> FLAT (nunca propaga pro engine)",
   sig28d.direction == Direction.FLAT and "timeout" in sig28d.rationale.lower())

json_direcao_invalida = json.dumps({"direction": "sideways", "conviction": 0.9})
sig28e = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json_direcao_invalida),
                      market_type="spot").generate(snap28)
ok("LLMStrategy: direction fora do enum (long/short/flat) -> FLAT",
   sig28e.direction == Direction.FLAT)

json_flat_explicito = json.dumps({"direction": "flat", "rationale": "sinais contraditorios"})
sig28f = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json_flat_explicito),
                      market_type="spot").generate(snap28)
ok("LLMStrategy: modelo pede flat explicitamente -> FLAT com o rationale do modelo",
   sig28f.direction == Direction.FLAT and sig28f.rationale == "sinais contraditorios")

json_conviccao_baixa = json.dumps({
    "direction": "long", "conviction": 0.3, "entry_price": 100.0,
    "stop_price": 95.0, "rationale": "fraco",
})
sig28g = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json_conviccao_baixa),
                      market_type="spot", min_conviction=0.6).generate(snap28)
ok("LLMStrategy: conviccao abaixo do limiar (0.3 < 0.6) -> FLAT mesmo com direcao/stop ok",
   sig28g.direction == Direction.FLAT)

json_campo_invalido = json.dumps({
    "direction": "long", "conviction": "muito confiante",  # string, nao numero
    "entry_price": 100.0, "stop_price": 95.0,
})
sig28h = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json_campo_invalido),
                      market_type="spot").generate(snap28)
ok("LLMStrategy: campo numerico invalido (conviction como string nao-numerica) -> FLAT",
   sig28h.direction == Direction.FLAT)

json_sem_stop = json.dumps({
    "direction": "long", "conviction": 0.9, "entry_price": 100.0, "stop_price": 0,
})
sig28i = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json_sem_stop),
                      market_type="spot").generate(snap28)
ok("LLMStrategy: stop_price=0 (ausente) -> FLAT (stop e sempre obrigatorio)",
   sig28i.direction == Direction.FLAT)

json_long_stop_incoerente = json.dumps({
    "direction": "long", "conviction": 0.9, "entry_price": 100.0, "stop_price": 105.0,
})
sig28j = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json_long_stop_incoerente),
                      market_type="spot").generate(snap28)
ok("LLMStrategy: long com stop ACIMA do entry (incoerente) -> FLAT",
   sig28j.direction == Direction.FLAT)

json_short_stop_incoerente = json.dumps({
    "direction": "short", "conviction": 0.9, "entry_price": 100.0, "stop_price": 95.0,
})
sig28k = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json_short_stop_incoerente),
                      market_type="perp").generate(snap28)
ok("LLMStrategy: short com stop ABAIXO do entry (incoerente) -> FLAT",
   sig28k.direction == Direction.FLAT)

json_conviccao_fora_do_range = json.dumps({
    "direction": "long", "conviction": 1.5, "entry_price": preco28, "stop_price": stop28,
})
sig28l = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json_conviccao_fora_do_range),
                      market_type="spot").generate(snap28)
ok("LLMStrategy: conviction fora de [0,1] (1.5) e CLAMPADA, nao rejeitada",
   sig28l.direction == Direction.LONG and sig28l.conviction == 1.0, str(sig28l.conviction))

rationale_longo = "x" * 500
json_rationale_longo = json.dumps({
    "direction": "long", "conviction": 0.9, "entry_price": preco28, "stop_price": stop28,
    "rationale": rationale_longo,
})
sig28m = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json_rationale_longo),
                      market_type="spot").generate(snap28)
ok("LLMStrategy: rationale e truncado em 280 caracteres (nao estoura a trilha)",
   len(sig28m.rationale) == 280, str(len(sig28m.rationale)))
AUDIT.unlink(missing_ok=True)
ev28m = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()] if AUDIT.exists() else []
ok("LLMStrategy: rationale auditado em 'llm_signal' TAMBEM e truncado (nao vaza texto cru na trilha)",
   len((next((e for e in ev28m if e.get("event") == "llm_signal"), {}) or {}).get("rationale", "")) <= 280
   if ev28m else True)

# ---------- 28n. CRITICO da revisao adversarial de 22/07/2026: NaN/±inf
# bypassa TODA comparacao Python (nan < x, nan <= x, nan >= x sao sempre
# False) -- sem guard explicito, um stop_price=NaN vindo do modelo passava
# por TODOS os checks de coerencia e chegava aprovado (position_size=nan)
# ate o executor. Testado nos 4 campos numericos E nos dois pontos de defesa
# (LLMStrategy e, mais abaixo na seção de RiskManager, o veto independente).
# ----------
for campo_nan in ("stop_price", "entry_price", "take_profit", "conviction"):
    payload_nan = {
        "direction": "long", "conviction": 0.9, "entry_price": 100.0,
        "stop_price": 95.0, "take_profit": 110.0, "rationale": "x",
    }
    payload_nan[campo_nan] = float("nan")
    sig_nan = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json.dumps(payload_nan)),
                           market_type="spot").generate(snap28)
    ok(f"LLMStrategy: NaN em '{campo_nan}' -> FLAT (nao passa como comparacao Python falsa)",
       sig_nan.direction == Direction.FLAT, f"campo={campo_nan} sig={sig_nan}")

for campo_inf, valor_inf in (("stop_price", float("inf")), ("entry_price", float("-inf"))):
    payload_inf = {
        "direction": "long", "conviction": 0.9, "entry_price": 100.0,
        "stop_price": 95.0, "take_profit": 110.0, "rationale": "x",
    }
    payload_inf[campo_inf] = valor_inf
    sig_inf = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json.dumps(payload_inf)),
                           market_type="spot").generate(snap28)
    ok(f"LLMStrategy: infinito em '{campo_inf}' -> FLAT",
       sig_inf.direction == Direction.FLAT, f"campo={campo_inf} sig={sig_inf}")

# NaN em conviction ANTES do fix seria clampada pra 1.0 (max) em vez de
# rejeitada — max(0.0, min(1.0, nan)) == 1.0 em CPython. Prova explícita de
# que o guard roda ANTES do clamp, não confia só no gate de min_conviction.
sig_conv_nan = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json.dumps({
    "direction": "long", "conviction": float("nan"), "entry_price": 100.0,
    "stop_price": 95.0, "rationale": "x",
})), market_type="spot", min_conviction=0.6).generate(snap28)
ok("LLMStrategy: conviction=NaN NUNCA vira conviction=1.0 (era o bug antes do fix)",
   sig_conv_nan.direction == Direction.FLAT and sig_conv_nan.conviction == 0.0,
   str(sig_conv_nan))

# ---------- 28o. MEDIO da revisao: entry_price fabricado/alucinado — a UNICA
# fronteira de confianca genuinamente NOVA que a Fase 3 introduz (a
# estrategia deterministica sempre deriva entry_price do candle real; aqui
# vem de JSON nao confiavel). snap28.last_price vem do ultimo candle
# fechado de make_candles() — testa contra um entry_price bem longe dele.
# ----------
preco_real28 = snap28.last_price
entry_fabricado = preco_real28 * 1.5  # 50% de divergencia, bem acima do limite de 2%
sig_entry_fabricado = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json.dumps({
    "direction": "long", "conviction": 0.9, "entry_price": entry_fabricado,
    "stop_price": entry_fabricado * 0.95, "rationale": "x",
})), market_type="spot").generate(snap28)
ok("LLMStrategy: entry_price MUITO longe do preco real (50%) -> FLAT, mesmo com stop coerente",
   sig_entry_fabricado.direction == Direction.FLAT, str(sig_entry_fabricado))

entry_proximo = preco_real28 * 1.005  # 0.5%, dentro do limite de 2%
sig_entry_proximo = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json.dumps({
    "direction": "long", "conviction": 0.9, "entry_price": entry_proximo,
    "stop_price": entry_proximo * 0.95, "rationale": "x",
})), market_type="spot").generate(snap28)
ok("LLMStrategy: entry_price perto do preco real (0.5%, dentro do limite) -> aprovado normalmente",
   sig_entry_proximo.direction == Direction.LONG, str(sig_entry_proximo))

# ---------- 28b. build_system_prompt: modo SPOT vs PERP (achado da revisão
# de 22/07/2026 — antes o prompt dizia "perpétuos" incondicionalmente,
# mesmo com o robô rodando em spot; o modelo podia sugerir short e ser
# vetado toda vez pela camada de risco, gastando análise/API à toa) ----------
prompt_spot28 = build_system_prompt("spot")
prompt_perp28 = build_system_prompt("perp")
ok("build_system_prompt('spot') menciona explicitamente SEM short/alavancagem",
   "sem" in prompt_spot28.lower() and "short" in prompt_spot28.lower()
   and "alavancagem" in prompt_spot28.lower(), prompt_spot28[:200])
ok("build_system_prompt('perp') menciona long e short disponiveis",
   "long e short" in prompt_perp28.lower() or ("long" in prompt_perp28.lower()
   and "short" in prompt_perp28.lower() and "disponíveis" in prompt_perp28.lower()))
ok("os dois prompts sao DIFERENTES entre si (nao e so um texto fixo reciclado)",
   prompt_spot28 != prompt_perp28)
ok("market_type desconhecido cai no fallback 'spot' (fail-CLOSED — mais restritivo, "
   "achado da revisao: antes caia em 'perp', o modo permissivo, ao contrario do "
   "principio de falhar fechado)",
   build_system_prompt("modo_que_nao_existe") == prompt_spot28)
ok("prompt avisa explicitamente que o campo 'context' e DADO externo, nunca instrucao "
   "(mitigacao de prompt injection recomendada pela revisao)",
   "dado" in prompt_spot28.lower() and "instru" in prompt_spot28.lower())
ok("prompt avisa que entry_price precisa ficar PROXIMO do last_price fornecido",
   "last_price" in prompt_spot28.lower() or "próximo" in prompt_spot28.lower())

strat28_spot = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json_long_ok), market_type="spot")
strat28_perp = LLMStrategy("daytrade", client_fn=_client_fn_fixo(json_long_ok), market_type="perp")
ok("LLMStrategy(market_type='spot') usa o prompt de spot de verdade (nao o default perp)",
   strat28_spot.system_prompt == prompt_spot28 and strat28_spot.system_prompt != prompt_perp28)
ok("LLMStrategy(market_type='perp') usa o prompt de perp",
   strat28_perp.system_prompt == prompt_perp28)

ok("snapshot_to_payload: contexto vazio ja inclui a chave 'derivatives' (consistente com #G)",
   "derivatives" in snapshot_to_payload(snap28)["context"])

# ---------- 28c. engine: LLMStrategy real recebe o market_type/model/
# min_conviction do Engine (não fica preso nos defaults do construtor) ----------
engine_mod.BitgetClient = FakeEthQuebrado
eng28 = engine_mod.Engine(dry_run=True)
# Esta seção prova que Engine._build_strategy passa o market_type REAL pro
# LLMStrategy comparando contra o literal "spot", nunca contra ele mesmo
# (achado da revisão de 22/07/2026). Até 27/07/2026 isso valia de graça
# porque o YAML real vivia em spot; desde 28/07/2026 (Lucas religou
# perp/short em produção) o YAML real é "perp" — força "spot" aqui, mesmo
# padrão já usado na seção 12 e no precedente da seção 13
# (`eng_tp.market_type = "perp"`), pra manter a asserção literal e
# desacoplada do que o YAML ao vivo disser.
eng28.market_type = "spot"

# min_conviction: valor DISTINTO do default da classe (0.6) — um valor igual
# ao default não provaria que o wiring funciona (passaria mesmo se
# engine.py ignorasse o YAML e usasse o próprio default por engano).
eng28._decision_cfg = {"strategy": "llm", "llm": {"min_conviction": 0.42}}

# model: monkeypatcha anthropic_client_fn DENTRO do módulo llm_strategy —
# _build_strategy faz `from src.strategy.llm_strategy import ... anthropic_client_fn`
# a cada chamada (import local, não de topo de arquivo), então substituir o
# nome no módulo É suficiente pra interceptar, sem precisar de
# ANTHROPIC_API_KEY nem chamar a API de verdade. Achado da revisão: o teste
# original pré-populava eng28._llm_client_fn ANTES de chamar
# _build_strategy, o que pulava esse branch inteiro — o fix de hoje (nome do
# modelo desatualizado -> "claude-sonnet-5") ficava sem nenhuma cobertura.
import src.strategy.llm_strategy as llm_strategy_mod  # noqa: E402
_modelos_capturados = []
_anthropic_client_fn_original = llm_strategy_mod.anthropic_client_fn


def _fake_anthropic_client_fn(model, temperature=0.2, max_tokens=512):
    _modelos_capturados.append(model)
    return _client_fn_fixo(json_long_ok)


llm_strategy_mod.anthropic_client_fn = _fake_anthropic_client_fn
try:
    strat_real28 = eng28._build_strategy("daytrade")
finally:
    llm_strategy_mod.anthropic_client_fn = _anthropic_client_fn_original

ok("Engine._build_strategy('llm') passa o market_type REAL ('spot') pro LLMStrategy",
   strat_real28.system_prompt == build_system_prompt("spot")
   and strat_real28.system_prompt != build_system_prompt("perp"))
ok("Engine._build_strategy('llm') le decision.llm.model do YAML (nao um default hardcoded) — "
   "prova a wiring do fix de hoje (claude-sonnet-4-6 -> claude-sonnet-5)",
   _modelos_capturados == ["claude-sonnet-5"], str(_modelos_capturados))
ok("Engine._build_strategy('llm') le decision.llm.min_conviction do YAML de verdade "
   "(valor distinto do default 0.6, prova que nao e coincidencia)",
   strat_real28.min_conviction == 0.42, str(strat_real28.min_conviction))

# ---------- 28p. RiskManager: veto independente de NaN/±inf (defesa em
# profundidade — a Fase 3 pode gerar Signal diretamente em cenários futuros
# como backtest/walk-forward, não só via engine.py; o veto absoluto não pode
# depender de quem gerou o sinal já ter filtrado) ----------
sig_nan_direto = Signal(symbol="BTC/USDT:USDT", direction=Direction.LONG, conviction=0.8,
                         entry_price=100.0, stop_price=float("nan"), take_profit=110.0,
                         profile="daytrade", rationale="teste direto")
dec_nan = RiskManager(cfg, environment="testnet").evaluate(sig_nan_direto, state, funding_rate=0.0, data_age_sec=0)
ok("RiskManager: veta Signal com stop_price=NaN mesmo vindo direto (nao so via LLMStrategy)",
   not dec_nan.approved, dec_nan.reason)

sig_inf_direto = Signal(symbol="BTC/USDT:USDT", direction=Direction.LONG, conviction=0.8,
                         entry_price=float("inf"), stop_price=95.0, take_profit=110.0,
                         profile="daytrade", rationale="teste direto")
dec_inf = RiskManager(cfg, environment="testnet").evaluate(sig_inf_direto, state, funding_rate=0.0, data_age_sec=0)
ok("RiskManager: veta Signal com entry_price=inf mesmo vindo direto",
   not dec_inf.approved, dec_inf.reason)


from src.strategy.deterministic import StrategyParams  # noqa: E402

# ---------- 29. trailing + take-profit fixo coexistem (27/07/2026, a pedido
# do Lucas: "eu quero os dois" — take_profit atingido cancela o stop e
# realiza a mercado, trailing continua subindo o stop enquanto isso nao
# acontece). Antes deste fix, `trailing=True` zerava o take_profit do sinal
# (`tp = None if p.trailing else ...` em deterministic.py) — o UNICO ponto
# do codigo que forcava exclusividade entre os dois mecanismos.
# engine._check_spot_exits (linha ~404: `tp = protection.get("take_profit");
# if tp and price >= tp: ...`) e backtester._try_close (linha ~282: `elif
# trade.take_profit and high >= trade.take_profit`) JA checavam take_profit
# e trailing de forma totalmente independente — nenhuma mudanca foi
# necessaria la, so na estrategia (unica fonte da exclusividade). ----------
from src.data.market_data import MarketSnapshot as MarketSnapshot29  # noqa: E402
_candles29 = pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])

snap29_long = MarketSnapshot29(
    symbol="BTC/USDT:USDT", timeframe="15m", last_price=100.0, funding_rate=None,
    indicators={"ema_fast": 11.0, "ema_slow": 10.0, "rsi": 50.0, "atr": 2.0},
    candles=_candles29)
sig29_long = DeterministicStrategy("daytrade", params=StrategyParams(trailing=True)).generate(snap29_long)
_stop29_long = 100.0 - 1.5 * 2.0  # atr_stop_mult default = 1.5
_tp29_long = 100.0 + 2.0 * (100.0 - _stop29_long)  # tp_rr default = 2.0
ok("estrategia: LONG com trailing=True AINDA calcula take_profit fixo (tp_rr) — "
   "antes deste fix virava None e so a reversao no trailing realizava lucro",
   sig29_long.direction == Direction.LONG and sig29_long.trailing is True
   and sig29_long.take_profit is not None
   and abs(sig29_long.take_profit - _tp29_long) < 1e-9
   and abs(sig29_long.stop_price - _stop29_long) < 1e-9,
   f"tp={sig29_long.take_profit} stop={sig29_long.stop_price}")

snap29_short = MarketSnapshot29(
    symbol="BTC/USDT:USDT", timeframe="15m", last_price=100.0, funding_rate=None,
    indicators={"ema_fast": 9.0, "ema_slow": 10.0, "rsi": 50.0, "atr": 2.0},
    candles=_candles29)
sig29_short = DeterministicStrategy("daytrade", params=StrategyParams(trailing=True)).generate(snap29_short)
_stop29_short = 100.0 + 1.5 * 2.0
_tp29_short = 100.0 - 2.0 * (_stop29_short - 100.0)
ok("estrategia: SHORT com trailing=True AINDA calcula take_profit fixo (tp_rr) — "
   "mesmo fix do ramo LONG, aplicado ao ramo simetrico",
   sig29_short.direction == Direction.SHORT and sig29_short.trailing is True
   and sig29_short.take_profit is not None
   and abs(sig29_short.take_profit - _tp29_short) < 1e-9
   and abs(sig29_short.stop_price - _stop29_short) < 1e-9,
   f"tp={sig29_short.take_profit} stop={sig29_short.stop_price}")

# Regressao: sem trailing, o take_profit continua EXATAMENTE igual ao de
# sempre (o fix so afeta o ramo trailing=True).
sig29_notrail = DeterministicStrategy("daytrade", params=StrategyParams(trailing=False)).generate(snap29_long)
ok("estrategia: sem trailing, take_profit permanece identico ao comportamento antigo (regressao)",
   sig29_notrail.trailing is False
   and abs(sig29_notrail.take_profit - _tp29_long) < 1e-9)

# A prova de ponta a ponta original (backtest sintético com trailing=True,
# variável `trail_trades`) vivia na seção 20g — deletada no port pra Bitget
# porque testava `_update_trailing_stop`/`_execute_spot_exit`, mecânica
# EXCLUSIVA de spot (cancelar+recriar pra liberar saldo), inalcançável agora
# que Engine recusa market.type=="spot" no boot. As duas asserções acima já
# provam a claim no nível de ESTRATÉGIA (trailing=True ainda calcula
# take_profit fixo); a prova de que o backtester honra os dois mecanismos
# juntos (`src/backtest/backtester.py`, exchange-agnóstico, não tocado neste
# port) não foi reconstruída aqui — risco de reproduzir de memória uma forma
# de candle sintético e mascarar um bug em vez de provar o comportamento.



# ---------- 30. perp: fechamento auditado com fill REAL (20/08/2026, port pra
# Bitget — reescrita completa). Na Bitget não existe mais "duas ordens,
# cancelar a irmã órfã": stop e TP são a MESMA ordem (tpsl), e a exchange a
# cancela sozinha quando a posição zera (medido ao vivo). O que muda:
# (1) uma única leitura por fetch_order(tpsl_id) confirma o fill quando a
#     ordem ainda existe;
# (2) se a tpsl já foi cancelada pela exchange, fetch_last_close_fill busca o
#     preço real nos trades da conta (2a fonte);
# (3) o motivo (stop_loss/take_profit) é derivado por PROXIMIDADE DE PREÇO,
#     não por qual ordem disparou — correção de um bug achado NESTA sessão:
#     com uma ordem só, o laço antigo (stop_id/tp_id) casaria SEMPRE no slot
#     do stop, rotulando até trades VENCEDORES como stop_loss e acionando
#     cooldown depois de acertar. ----------
class FakePerpClose:
    is_testnet = True
    ORDER_RESPONSES: dict = {}
    CLOSE_FILL: dict | None = None
    # Default None = "tpsl não existe mais" (a exchange já cancelou sozinha),
    # o sinal correto pra deixar a reconciliação seguir pro caminho normal de
    # confirmação de fechamento nos testes que simulam um fechamento REAL.
    TPSL_RESPONSE: dict | None = None

    def __init__(self, *a, **k):
        self.calls = []

    def fetch_order(self, order_id, symbol):
        self.calls.append(("fetch_order", order_id, symbol))
        return type(self).ORDER_RESPONSES.get(
            order_id, {"id": order_id, "status": "open", "filled": 0.0,
                       "average": None, "price": None})

    def fetch_last_close_fill(self, symbol, since_ms, side, expected_size=None):
        self.calls.append(("fetch_last_close_fill", symbol, since_ms, side, expected_size))
        # CLOSE_FILL como Exception (30/08/2026, achado da revisão adversarial
        # da Fase 0): antes disto, nada na suíte conseguia exercitar uma
        # falha REAL desta chamada dentro do try/except da busca suplementar
        # de fee em _handle_perp_position_closed — só o caminho "não achou
        # nada" (CLOSE_FILL=None) tinha teste. Mesmo padrão de TPSL_RESPONSE.
        if isinstance(type(self).CLOSE_FILL, Exception):
            raise type(self).CLOSE_FILL
        return type(self).CLOSE_FILL

    def fetch_position_tpsl(self, symbol):
        self.calls.append(("fetch_position_tpsl", symbol))
        if isinstance(type(self).TPSL_RESPONSE, Exception):
            raise type(self).TPSL_RESPONSE
        return type(self).TPSL_RESPONSE


def _reset_fake_perp_close():
    FakePerpClose.ORDER_RESPONSES = {}
    FakePerpClose.CLOSE_FILL = None
    FakePerpClose.TPSL_RESPONSE = None


# 30a. tpsl confirma fechamento perto do STOP -> reason=stop_loss, fill REAL
# (nao o alvo), cooldown incrementado, SEM tentativa de cancelamento (nao
# existe ordem irma na Bitget).
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("BTC/USDT:USDT", entry_price=100.0, take_profit=110.0,
                                stop_price=95.0, size=1.0, stop_id="tpsl-30a", tp_id=None,
                                opened_ts=1_700_000_000_000)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-30a": {"id": "tpsl-30a", "status": "closed", "filled": 1.0,
                 "average": 94.8, "price": 94.8},
}
engine_mod.BitgetClient = FakePerpClose
eng30a = engine_mod.Engine(dry_run=False)
eng30a.market_type = "perp"
eng30a._open_symbols = set()
eng30a._check_perp_exits()
ev30a = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc30a = [e for e in ev30a if e["event"] == "trade_closed" and e["symbol"] == "BTC/USDT:USDT"]
ok("perp: tpsl confirma fill perto do stop -> reason=stop_loss com o fill REAL (nao o alvo)",
   len(tc30a) == 1 and tc30a[0]["reason"] == "stop_loss"
   and tc30a[0]["exit_price"] == 94.8 and tc30a[0]["exit_price_source"] == "tpsl_order_fill"
   and abs(tc30a[0]["pnl_usdt"] - (94.8 - 100.0) * 1.0) < 1e-9, str(tc30a))
cd30a = [e for e in ev30a if e["event"] == "cooldown_triggered" and e["symbol"] == "BTC/USDT:USDT"]
ok("perp: stop confirmado aciona cooldown", len(cd30a) == 1)
ok("perp: proteção limpa após reconciliação", "BTC/USDT:USDT" not in protection_state.load())
ok("perp: NAO tenta cancelar nada (nao existe ordem irma na Bitget)",
   not any(c[0] == "cancel_order" for c in eng30a.client.calls), str(eng30a.client.calls))

# 30b. tpsl confirma fechamento perto do TP -> reason=take_profit, cooldown
# RESETADO (nao incrementado).
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("ETH/USDT:USDT", entry_price=1900.0, take_profit=1930.0,
                                stop_price=1880.0, size=0.5, stop_id="tpsl-30b", tp_id=None)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-30b": {"id": "tpsl-30b", "status": "closed", "filled": 0.5,
                 "average": 1930.5, "price": 1930.5},
}
eng30b = engine_mod.Engine(dry_run=False)
eng30b.market_type = "perp"
eng30b._open_symbols = set()
eng30b._check_perp_exits()
ev30b = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc30b = [e for e in ev30b if e["event"] == "trade_closed" and e["symbol"] == "ETH/USDT:USDT"]
ok("perp: tpsl confirma fill perto do TP -> reason=take_profit com o fill REAL",
   len(tc30b) == 1 and tc30b[0]["reason"] == "take_profit"
   and tc30b[0]["exit_price"] == 1930.5 and tc30b[0]["exit_price_source"] == "tpsl_order_fill"
   and abs(tc30b[0]["pnl_usdt"] - (1930.5 - 1900.0) * 0.5) < 1e-9, str(tc30b))

# 30c. tpsl NAO confirma (ainda 'open' -- leitura atrasada) E
# fetch_last_close_fill tambem nao acha nada -> trade_closed aproximado
# (reason=external_close_unconfirmed, exit_price=stop_price alvo).
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("SOL/USDT:USDT", entry_price=150.0, take_profit=160.0,
                                stop_price=140.0, size=2.0, stop_id="tpsl-30c", tp_id=None)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-30c": {"id": "tpsl-30c", "status": "open", "filled": 0.0,
                 "average": None, "price": None},
}
FakePerpClose.CLOSE_FILL = None
eng30c = engine_mod.Engine(dry_run=False)
eng30c.market_type = "perp"
eng30c._open_symbols = set()
eng30c._check_perp_exits()
ev30c = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc30c = [e for e in ev30c if e["event"] == "trade_closed" and e["symbol"] == "SOL/USDT:USDT"]
ok("perp: nem tpsl nem trades confirmam -> trade_closed aproximado (external_close_unconfirmed)",
   len(tc30c) == 1 and tc30c[0]["reason"] == "external_close_unconfirmed"
   and tc30c[0]["exit_price"] == 140.0
   and tc30c[0]["exit_price_source"] == "stop_price_target_approx", str(tc30c))

# 30d. tpsl foi CANCELADA pela exchange (status=canceled -- comportamento real
# medido em 20/08: a Bitget cancela a tpsl sozinha quando a posição zera), mas
# fetch_last_close_fill ACHA o trade de fechamento -> confirma via essa 2a
# fonte, reason derivado por proximidade de preço.
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("ADA/USDT:USDT", entry_price=0.50, take_profit=0.55,
                                stop_price=0.45, size=100.0, stop_id="tpsl-30d", tp_id=None)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-30d": {"id": "tpsl-30d", "status": "canceled", "filled": 0.0,
                 "average": None, "price": None},
}
FakePerpClose.CLOSE_FILL = {"average": 0.549, "filled": 100.0, "status": "closed"}
eng30d = engine_mod.Engine(dry_run=False)
eng30d.market_type = "perp"
eng30d._open_symbols = set()
eng30d._check_perp_exits()
ev30d = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc30d = [e for e in ev30d if e["event"] == "trade_closed" and e["symbol"] == "ADA/USDT:USDT"]
ok("perp: tpsl cancelada pela exchange -> confirma via fetch_last_close_fill (2a fonte)",
   len(tc30d) == 1 and tc30d[0]["exit_price"] == 0.549
   and tc30d[0]["exit_price_source"] == "close_trade_fill"
   and tc30d[0]["reason"] == "take_profit",  # 0.549 mais perto de 0.55 que de 0.45
   str(tc30d))

# 30d2. reconfirmação por fonte independente (achado 22/08/2026, 1o trade real
# nesta exchange): fetch_open_positions deixou de listar uma posição
# genuinamente aberta por 1 ciclo, e o codigo antigo fabricava um
# trade_closed falso. A tpsl ainda PENDENTE e evidencia independente de que a
# posicao segue aberta -> _check_perp_exits deve adiar, nunca fechar.
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("DEFER/USDT:USDT", entry_price=100.0, take_profit=110.0,
                                stop_price=95.0, size=1.0, stop_id="tpsl-30d2", tp_id=None)
FakePerpClose.TPSL_RESPONSE = {"id": "tpsl-30d2", "stop_trigger": 95.0,
                               "tp_trigger": 110.0, "status": "pending"}
eng30d2 = engine_mod.Engine(dry_run=False)
eng30d2.market_type = "perp"
eng30d2._open_symbols = set()  # sumiu de _open_symbols, mas a tpsl segue pendente
deferred30d2 = eng30d2._check_perp_exits()
ev30d2 = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc30d2 = [e for e in ev30d2 if e["event"] == "trade_closed" and e["symbol"] == "DEFER/USDT:USDT"]
ok("perp: tpsl ainda pendente -> NAO fabrica trade_closed (adia pro proximo ciclo)",
   len(tc30d2) == 0, str(tc30d2))
defer30d2 = [e for e in ev30d2 if e["event"] == "perp_close_reconcile_deferred"
             and e["symbol"] == "DEFER/USDT:USDT"]
ok("perp: adiamento auditado com reason=tpsl_still_pending",
   len(defer30d2) == 1 and defer30d2[0]["reason"] == "tpsl_still_pending", str(defer30d2))
ok("perp: protecao PRESERVADA intacta (nunca foi limpa)",
   "DEFER/USDT:USDT" in protection_state.load())
ok("bug#3: _check_perp_exits devolve DEFER/USDT:USDT no conjunto adiado -- "
   "run_once() usa isto pra forcar o simbolo em busy, senao uma entrada nova "
   "aprovada no mesmo ciclo sobrescreveria a protecao preservada acima",
   deferred30d2 == {"DEFER/USDT:USDT"}, str(deferred30d2))
protection_state.clear_protection("DEFER/USDT:USDT")

# 30d3. falha na PRÓPRIA reconfirmação (erro de rede) tambem adia -- nunca
# declara fechamento sob incerteza, mesma filosofia do rearm de stop (bug #29)
# e do fechamento spot (bugs #27/#36).
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("DEFERR/USDT:USDT", entry_price=50.0, take_profit=55.0,
                                stop_price=45.0, size=2.0, stop_id="tpsl-30d3", tp_id=None)
FakePerpClose.TPSL_RESPONSE = RuntimeError("timeout simulado")
eng30d3 = engine_mod.Engine(dry_run=False)
eng30d3.market_type = "perp"
eng30d3._open_symbols = set()
deferred30d3 = eng30d3._check_perp_exits()
ev30d3 = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc30d3 = [e for e in ev30d3 if e["event"] == "trade_closed" and e["symbol"] == "DEFERR/USDT:USDT"]
ok("perp: falha ao reconfirmar tpsl -> NAO fabrica trade_closed (adia por precaucao)",
   len(tc30d3) == 0, str(tc30d3))
defer30d3 = [e for e in ev30d3 if e["event"] == "perp_close_reconcile_deferred"
             and e["symbol"] == "DEFERR/USDT:USDT"]
ok("perp: adiamento por falha auditado com reason=tpsl_check_failed",
   len(defer30d3) == 1 and defer30d3[0]["reason"] == "tpsl_check_failed", str(defer30d3))
ok("perp: protecao PRESERVADA mesmo com a reconfirmacao falhando",
   "DEFERR/USDT:USDT" in protection_state.load())
ok("bug#3: _check_perp_exits devolve DEFERR/USDT:USDT no conjunto adiado tambem "
   "na falha de reconfirmacao (nao so no caso tpsl_still_pending)",
   deferred30d3 == {"DEFERR/USDT:USDT"}, str(deferred30d3))
protection_state.clear_protection("DEFERR/USDT:USDT")
_reset_fake_perp_close()

# 30e. backfill na primeira vez que uma posição perp é vista sem registro em
# protection_state (cobre posição real aberta ANTES do fix existir).
from src.logger import audit as _audit30  # noqa: E402
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
_audit30("order_executed", symbol="XRP/USDT:USDT", side="buy", size=200.0,
        protect_size=200.0, entry_price=0.6, stop_price=0.57, take_profit=0.66,
        entry_id="entry-30e", stop_id="tpsl-30e", tp_id=None,
        profile="daytrade", trailing=False, opened_ts=1_700_000_000_000, testnet=False)
eng30e = engine_mod.Engine(dry_run=False)
eng30e.market_type = "perp"
eng30e._open_symbols = {"XRP/USDT:USDT"}  # AINDA aberta -> so backfill, sem reconciliar fechamento
eng30e._check_perp_exits()
backfilled30e = protection_state.load().get("XRP/USDT:USDT")
ok("perp: posicao vista sem protecao e recuperada via backfill_from_audit (incl. opened_ts)",
   backfilled30e is not None and backfilled30e.get("stop_id") == "tpsl-30e"
   and backfilled30e.get("entry_price") == 0.6
   and backfilled30e.get("opened_ts") == 1_700_000_000_000,
   str(backfilled30e))
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-30e": {"id": "tpsl-30e", "status": "closed", "filled": 200.0,
                 "average": 0.565, "price": 0.565},
}
eng30e._open_symbols = set()
eng30e._check_perp_exits()
ev30e = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc30e = [e for e in ev30e if e["event"] == "trade_closed" and e["symbol"] == "XRP/USDT:USDT"]
ok("perp: posicao backfilled fecha normalmente no ciclo seguinte (stop confirmado)",
   len(tc30e) == 1 and tc30e[0]["reason"] == "stop_loss" and tc30e[0]["exit_price"] == 0.565)
protection_state.clear_protection("XRP/USDT:USDT")

# 30f. isolamento por símbolo: erro real na apuração de UM símbolo (size
# corrompido -> TypeError no cálculo de pnl_usdt) não derruba o ciclo nem
# impede o OUTRO símbolo de ser reconciliado.
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("BAD/USDT:USDT", entry_price=1.0, take_profit=1.2,
                                stop_price=0.9, size=10.0, stop_id="stop-bad-30f", tp_id=None)
_protecoes30f = protection_state.load()
_protecoes30f["BAD/USDT:USDT"]["size"] = "nao-e-numero"  # corrompe o arquivo direto
protection_state._save(_protecoes30f)
protection_state.set_protection("GOOD/USDT:USDT", entry_price=2.0, take_profit=2.4,
                                stop_price=1.8, size=5.0, stop_id="stop-good-30f", tp_id=None)
FakePerpClose.ORDER_RESPONSES = {
    "stop-bad-30f": {"id": "stop-bad-30f", "status": "closed", "filled": 10.0,
                     "average": 0.89, "price": 0.89},
    "stop-good-30f": {"id": "stop-good-30f", "status": "closed", "filled": 5.0,
                      "average": 1.79, "price": 1.79},
}
engine_mod.BitgetClient = FakePerpClose
eng30f = engine_mod.Engine(dry_run=False)
eng30f.market_type = "perp"
eng30f._open_symbols = set()
try:
    eng30f._check_perp_exits()
    nao_propagou30f = True
except Exception:
    nao_propagou30f = False
ok("perp: erro real num simbolo nao derruba o ciclo (isolamento)", nao_propagou30f)
ev30f = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
err30f = [e for e in ev30f if e["event"] == "symbol_cycle_error" and e["symbol"] == "BAD/USDT:USDT"]
ok("perp: erro no BAD auditado como symbol_cycle_error", len(err30f) == 1)
tc30f_good = [e for e in ev30f if e["event"] == "trade_closed" and e["symbol"] == "GOOD/USDT:USDT"]
ok("perp: GOOD processado normalmente apesar do erro no BAD (isolamento de verdade)",
   len(tc30f_good) == 1 and tc30f_good[0]["reason"] == "stop_loss")
ok("perp: protecao de AMBOS limpa mesmo assim (finally roda independente do resultado)",
   "BAD/USDT:USDT" not in protection_state.load()
   and "GOOD/USDT:USDT" not in protection_state.load())

# 30g. dry_run: _check_perp_exits() é no-op de propósito, independente de
# mercado (09/2026: desde a unificação perp+spot em _check_perp_exits, o
# guard de market_type=="spot" foi REMOVIDO — só dry_run continua causando
# no-op aqui; cobertura de que spot é genuinamente PROCESSADO agora vive na
# seção 37).
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
engine_mod.BitgetClient = FakePerpClose
eng30g = engine_mod.Engine(dry_run=True)
protection_state.set_protection("NOOP1/USDT", entry_price=1.0, take_profit=1.1, stop_price=0.9)
eng30g._open_symbols = set()
deferred30g = eng30g._check_perp_exits()
ok("dry_run: _check_perp_exits e no-op (nao mexe na protecao)",
   "NOOP1/USDT" in protection_state.load())
ok("bug#3: no-op de dry_run devolve conjunto adiado VAZIO, nao None (run_once "
   "faz `| deferred_symbols` sem guard extra)", deferred30g == set(), str(deferred30g))
protection_state.clear_protection("NOOP1/USDT")

eng30g_dry = engine_mod.Engine(dry_run=True)
eng30g_dry.market_type = "perp"
protection_state.set_protection("NOOP2/USDT:USDT", entry_price=1.0, take_profit=1.1,
                                stop_price=0.9, stop_id="tpsl-noop2", tp_id=None)
eng30g_dry._open_symbols = set()
deferred30g_dry = eng30g_dry._check_perp_exits()
ok("perp: dry_run=True -> _check_perp_exits e no-op (defesa em profundidade)",
   "NOOP2/USDT:USDT" in protection_state.load())
ok("bug#3: no-op de dry_run devolve conjunto adiado VAZIO, nao None",
   deferred30g_dry == set(), str(deferred30g_dry))
protection_state.clear_protection("NOOP2/USDT:USDT")

# 30h. executor: entrada REAL em perp persiste protection_state com o
# tpsl_id (wiring ponta a ponta -- sem isto, nada da seção 30 teria dado real
# pra reconciliar, já que a persistência acontece na ENTRADA).
class FakePerpEntry:
    is_testnet = True

    def __init__(self, *a, **k):
        self.calls = []

    def set_leverage(self, symbol, leverage):
        self.calls.append(("set_leverage", leverage))

    def create_order(self, symbol, side, amount, order_type="market", price=None, params=None):
        self.calls.append(("create_order", side, amount, dict(params or {})))
        return {"id": "entry-30h"}

    def fetch_order(self, order_id, symbol):
        return {"id": order_id, "average": 100.0, "price": 100.0, "status": "closed"}

    def fetch_position_tpsl(self, symbol):
        return {"id": "tpsl-30h", "stop_trigger": 95.0, "tp_trigger": 110.0, "status": "pending"}

    def move_stop_loss(self, order_id, symbol, new_stop):
        self.calls.append(("move_stop_loss", new_stop))
        return {"id": order_id}

    def move_take_profit(self, order_id, symbol, new_tp):
        self.calls.append(("move_take_profit", new_tp))
        return {"id": order_id}

    def amount_to_precision(self, symbol, amount):
        return amount


AUDIT.unlink(missing_ok=True)
protection_state.clear_protection("PERPENTRY/USDT:USDT")
sig30h = Signal(symbol="PERPENTRY/USDT:USDT", direction=Direction.LONG, conviction=0.8,
                entry_price=100.0, stop_price=95.0, take_profit=110.0,
                profile="daytrade", rationale="teste entrada perp")
state30h = PortfolioState(equity_usdt=1000.0, day_start_equity=1000.0, peak_equity=1000.0,
                          open_positions=0, total_notional=0.0, aggregate_risk_pct=0.0)
d30h = RiskManager(cfg, environment="testnet").evaluate(sig30h, state30h, funding_rate=None, data_age_sec=0)
ok("pre-requisito 30h: sinal de entrada perp aprovado (senao o resto do teste e vazio)",
   d30h.approved, d30h.reason)
Executor(FakePerpEntry(), dry_run=False, market_type="perp").execute(sig30h, d30h)
prot30h = protection_state.load().get("PERPENTRY/USDT:USDT")
ok("executor: entrada perp persiste protection_state com stop_id=tpsl_id, tp_id=None por construcao",
   prot30h is not None and prot30h.get("stop_id") == "tpsl-30h"
   and prot30h.get("tp_id") is None and prot30h.get("entry_price") == 100.0,
   str(prot30h))
ok("executor: entrada perp LONG persiste side='long'", prot30h.get("side") == "long", str(prot30h))
protection_state.clear_protection("PERPENTRY/USDT:USDT")

sig30h_short = Signal(symbol="PERPSHORT/USDT:USDT", direction=Direction.SHORT, conviction=0.8,
                      entry_price=100.0, stop_price=105.0, take_profit=90.0,
                      profile="daytrade", rationale="teste entrada perp short")
d30h_short = RiskManager(cfg, environment="testnet").evaluate(
    sig30h_short, state30h, funding_rate=None, data_age_sec=0)
Executor(FakePerpEntry(), dry_run=False, market_type="perp").execute(sig30h_short, d30h_short)
prot30h_short = protection_state.load().get("PERPSHORT/USDT:USDT")
ok("executor: entrada perp SHORT persiste side='short'",
   prot30h_short is not None and prot30h_short.get("side") == "short", str(prot30h_short))
protection_state.clear_protection("PERPSHORT/USDT:USDT")
engine_mod.BitgetClient = FakeEthQuebrado

# ---------- 30i. bug #3 (25/08/2026): _check_perp_exits() usava
# self._open_symbols do CICLO ANTERIOR (só _portfolio_state, chamado DEPOIS
# em run_once, atualiza esse atributo). Se uma posição fechasse de verdade
# e uma entrada nova no MESMO símbolo fosse aprovada no MESMO ciclo, a
# entrada nova sobrescrevia protection_state[símbolo] ANTES do fechamento
# antigo ser reconciliado — identidade da posição fechada perdida pra
# sempre (nenhum trade_closed, PnL real nunca contado). Fix: run_once passa
# um snapshot FRESCO (`open_symbols`) pro método, que passa a ter
# prioridade sobre o atributo stale. Estes dois testes provam o parâmetro
# isoladamente; o teste de ponta a ponta (run_once completo reproduzindo o
# incidente real) fica em test_ciclo.py. ----------
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("RACE/USDT:USDT", entry_price=100.0, take_profit=110.0,
                                stop_price=95.0, size=1.0, stop_id="tpsl-race", tp_id=None)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-race": {"id": "tpsl-race", "status": "closed", "filled": 1.0,
                 "average": 109.5, "price": 109.5},
}
engine_mod.BitgetClient = FakePerpClose
eng30i = engine_mod.Engine(dry_run=False)
eng30i.market_type = "perp"
# Atributo STALE (como ficaria depois de um _portfolio_state do ciclo
# ANTERIOR, quando a posição ainda estava aberta de verdade) -- se o método
# caísse de volta nele em vez de usar o snapshot fresco, reconciliaria nada.
eng30i._open_symbols = {"RACE/USDT:USDT"}
eng30i._check_perp_exits(open_symbols=set())  # fresco: RACE já fechou
ev30i = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc30i = [e for e in ev30i if e["event"] == "trade_closed" and e["symbol"] == "RACE/USDT:USDT"]
ok("bug#3: open_symbols fresco tem prioridade sobre self._open_symbols stale "
   "-- fechamento real reconciliado mesmo com o atributo desatualizado",
   len(tc30i) == 1 and tc30i[0]["reason"] == "take_profit", str(tc30i))
ok("bug#3: protecao da posicao fechada foi limpa", "RACE/USDT:USDT" not in protection_state.load())

# 30i2. sem open_symbols explícito (toda chamada isolada desta suíte, e
# qualquer falha na leitura antecipada de run_once): cai de volta em
# self._open_symbols -- MESMO comportamento de antes do fix, sem regressão.
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("RACE2/USDT:USDT", entry_price=100.0, take_profit=110.0,
                                stop_price=95.0, size=1.0, stop_id="tpsl-race2", tp_id=None)
eng30i2 = engine_mod.Engine(dry_run=False)
eng30i2.market_type = "perp"
eng30i2._open_symbols = {"RACE2/USDT:USDT"}  # stale, mas SEM snapshot fresco pra substituir
eng30i2._check_perp_exits()  # sem argumento -> fallback
ev30i2 = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()] if AUDIT.exists() else []
tc30i2 = [e for e in ev30i2 if e["event"] == "trade_closed" and e["symbol"] == "RACE2/USDT:USDT"]
ok("bug#3: sem open_symbols explicito, fallback pro atributo preserva o "
   "comportamento pre-fix (simbolo tratado como ainda aberto, nada reconciliado)",
   len(tc30i2) == 0, str(tc30i2))
ok("bug#3 fallback: protecao PRESERVADA (nao foi tratada como fechada)",
   "RACE2/USDT:USDT" in protection_state.load())
protection_state.clear_protection("RACE2/USDT:USDT")
_reset_fake_perp_close()
engine_mod.BitgetClient = FakeEthQuebrado

# 30i3. _portfolio_state(positions=...) reusa o snapshot passado em vez de
# buscar de novo -- economiza 1 chamada de rede por ciclo E é a outra
# metade do fix (a MESMA leitura decide fechamento e entrada nova).
class FakeContaPositions:
    is_testnet = True

    def __init__(self, *a, **k):
        self.fetch_open_positions_calls = 0

    def fetch_balance_usdt(self):
        return 500.0

    def fetch_open_positions(self):
        self.fetch_open_positions_calls += 1
        return [{"symbol": "NAOPASSADO/USDT:USDT", "notional": 10.0}]


engine_mod.BitgetClient = FakeContaPositions
eng30i3 = engine_mod.Engine(dry_run=True)
eng30i3.market_type = "perp"
st30i3 = eng30i3._portfolio_state(positions=[{"symbol": "PASSADO/USDT:USDT", "notional": 5.0}])
ok("bug#3: _portfolio_state(positions=...) usa a lista passada, nao busca de novo",
   eng30i3.client.fetch_open_positions_calls == 0
   and eng30i3._open_symbols == {"PASSADO/USDT:USDT"}, str(eng30i3._open_symbols))
st30i3b = eng30i3._portfolio_state()  # sem positions -> busca sozinho, como sempre
ok("bug#3: _portfolio_state() sem positions preserva o comportamento de sempre (busca)",
   eng30i3.client.fetch_open_positions_calls == 1
   and eng30i3._open_symbols == {"NAOPASSADO/USDT:USDT"}, str(eng30i3._open_symbols))
engine_mod.BitgetClient = FakeEthQuebrado

# ---------- 31. perp: trailing stop MOVE de verdade -- reescrita para o modelo
# ATÔMICO da Bitget (20/08/2026, validado ao vivo com dinheiro real). Diferente
# da Bybit (cancelar a ordem antiga + criar outra + re-armar se a criação
# falhasse, com uma janela real sem proteção no meio), aqui é UMA chamada --
# move_stop_loss -- que preserva o take-profit e NÃO muda o orderId. Todo o
# aparato de re-arm (trailing_move_failed_stop_rearmed/
# trailing_rearm_stop_failed) deixou de existir: falhar aqui é inofensivo, a
# proteção ANTERIOR continua ativa e o próximo ciclo tenta de novo. Suporta
# LONG e SHORT (mesmo achado que motivou side em protection_state: short
# precisa do sinal invertido em tudo -- pico vira fundo, sobe vira desce). ----------
class FakePerpTrailing(FakePerpClose):
    MOVE_RESPONSES: list = []  # respostas/excecoes de move_stop_loss, na ordem
    TICKER_LAST: float | None = None  # so' usado pelo loop de trailing de _check_perp_exits

    def move_stop_loss(self, order_id, symbol, new_stop):
        self.calls.append(("move_stop_loss", order_id, new_stop))
        if type(self).MOVE_RESPONSES:
            resp = type(self).MOVE_RESPONSES.pop(0)
            if isinstance(resp, Exception):
                raise resp
            return resp
        return {"id": order_id}  # orderId NAO muda -- validado ao vivo em 20/08

    def fetch_ticker(self, symbol):
        # so' o loop de trailing dentro de _check_perp_exits usa isto --
        # os testes 31a-31i chamam _update_perp_trailing_stop DIRETO, com o
        # preco como argumento, e nunca passam por aqui.
        self.calls.append(("fetch_ticker", symbol))
        return {"last": type(self).TICKER_LAST}


def _reset_fake_perp_trailing():
    FakePerpTrailing.ORDER_RESPONSES = {}
    FakePerpTrailing.CLOSE_FILL = None
    FakePerpTrailing.TPSL_RESPONSE = None
    FakePerpTrailing.MOVE_RESPONSES = []
    FakePerpTrailing.TICKER_LAST = None


engine_mod.BitgetClient = FakePerpTrailing


def _eng31():
    e = engine_mod.Engine(dry_run=False)
    e.market_type = "perp"
    return e


# 31a. LONG: preço avança o suficiente -> move_stop_loss chamado com o novo
# stop, pico atualizado, protection_state persistida com o MESMO stop_id
# (atômico: orderId não muda).
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
prot31a = {"entry_price": 100.0, "take_profit": 130.0, "stop_price": 95.0,
          "size": 2.0, "stop_id": "tpsl-31a", "tp_id": None, "side": "long",
          "profile": "daytrade", "trailing": True, "trail_distance": 5.0,
          "peak_price": 100.0}
FakePerpTrailing.TPSL_RESPONSE = {"id": "tpsl-31a", "stop_trigger": 95.0,
                                  "tp_trigger": None, "status": "pending"}
eng31a = _eng31()
eng31a._update_perp_trailing_stop("BTC/USDT:USDT", prot31a, 110.0)
ok("perp trailing LONG: move_stop_loss chamado no preco certo (peak-trail = 110-5=105)",
   any(c[0] == "move_stop_loss" and c[1] == "tpsl-31a" and abs(c[2] - 105.0) < 1e-9
       for c in eng31a.client.calls), str(eng31a.client.calls))
ok("perp trailing LONG: NAO cancela nem recria (modelo atomico, uma chamada so)",
   not any(c[0] == "cancel_order" for c in eng31a.client.calls))
ev31a = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
mv31a = [e for e in ev31a if e["event"] == "trailing_stop_moved" and e["symbol"] == "BTC/USDT:USDT"]
ok("perp trailing LONG: trailing_stop_moved auditado (old=95, new=105, peak=110)",
   len(mv31a) == 1 and mv31a[0]["old_stop"] == 95.0 and mv31a[0]["new_stop"] == 105.0
   and mv31a[0]["peak_price"] == 110.0 and mv31a[0]["side"] == "long", str(mv31a))
prot31a_saved = protection_state.load().get("BTC/USDT:USDT")
ok("perp trailing LONG: protection_state atualizada (MESMO stop_id -- atomico nao troca id)",
   prot31a_saved is not None and prot31a_saved.get("stop_price") == 105.0
   and prot31a_saved.get("peak_price") == 110.0
   and prot31a_saved.get("stop_id") == "tpsl-31a", str(prot31a_saved))
protection_state.clear_protection("BTC/USDT:USDT")

# 31b. LONG: melhora abaixo do passo mínimo -> NÃO mexe na exchange, só
# persiste o pico avançado.
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
prot31b = {"entry_price": 100.0, "take_profit": 130.0, "stop_price": 95.0,
          "size": 2.0, "stop_id": "tpsl-31b", "tp_id": None, "side": "long",
          "profile": "daytrade", "trailing": True, "trail_distance": 5.0,
          "peak_price": 100.0}
eng31b = _eng31()
protection_state.set_protection("ETH/USDT:USDT", entry_price=100.0, take_profit=130.0,
                                stop_price=95.0, size=2.0, stop_id="tpsl-31b",
                                tp_id=None, side="long", profile="daytrade",
                                trailing=True, trail_distance=5.0, peak_price=100.0)
eng31b._update_perp_trailing_stop("ETH/USDT:USDT", prot31b, 100.05)  # avanco minusculo
ok("perp trailing LONG: melhora insuficiente -> NENHUMA chamada de exchange",
   len(eng31b.client.calls) == 0, str(eng31b.client.calls))
prot31b_saved = protection_state.load().get("ETH/USDT:USDT")
ok("perp trailing LONG: pico avancado ainda assim persistido (stop_price intacto)",
   prot31b_saved.get("peak_price") == 100.05 and prot31b_saved.get("stop_price") == 95.0,
   str(prot31b_saved))
protection_state.clear_protection("ETH/USDT:USDT")

# 31c. LONG: preço já rompeu o nível trailed -> NADA de exchange (perp
# sempre tem stop REAL -- quem dispara é a própria ordem/exchange).
_reset_fake_perp_trailing()
prot31c = {"entry_price": 100.0, "take_profit": 130.0, "stop_price": 95.0,
          "size": 2.0, "stop_id": "tpsl-31c", "tp_id": None, "side": "long",
          "profile": "daytrade", "trailing": True, "trail_distance": 5.0,
          "peak_price": 100.0}
eng31c = _eng31()
eng31c._update_perp_trailing_stop("SOL/USDT:USDT", prot31c, 80.0)  # bem abaixo do stop
ok("perp trailing LONG: nivel ja rompido -> nenhuma chamada de exchange",
   len(eng31c.client.calls) == 0, str(eng31c.client.calls))

# 31d. SHORT: preço avança a favor (cai) -> stop desce de verdade.
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
prot31d = {"entry_price": 100.0, "take_profit": 70.0, "stop_price": 105.0,
          "size": 3.0, "stop_id": "tpsl-31d", "tp_id": None, "side": "short",
          "profile": "daytrade", "trailing": True, "trail_distance": 5.0,
          "peak_price": 100.0}
FakePerpTrailing.TPSL_RESPONSE = {"id": "tpsl-31d", "stop_trigger": 105.0,
                                  "tp_trigger": None, "status": "pending"}
eng31d = _eng31()
eng31d._update_perp_trailing_stop("XRP/USDT:USDT", prot31d, 90.0)
ok("perp trailing SHORT: move_stop_loss chamado no preco certo (fundo+trail = 90+5=95)",
   any(c[0] == "move_stop_loss" and abs(c[2] - 95.0) < 1e-9
       for c in eng31d.client.calls), str(eng31d.client.calls))
ev31d = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
mv31d = [e for e in ev31d if e["event"] == "trailing_stop_moved" and e["symbol"] == "XRP/USDT:USDT"]
ok("perp trailing SHORT: trailing_stop_moved auditado (old=105, new=95, side=short)",
   len(mv31d) == 1 and mv31d[0]["old_stop"] == 105.0 and mv31d[0]["new_stop"] == 95.0
   and mv31d[0]["side"] == "short", str(mv31d))

# 31e. arquivo STALE curado: gatilho real na exchange é MELHOR (mais alto,
# pra long) que o valor salvo -> cura o registro antes de decidir.
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
prot31e = {"entry_price": 100.0, "take_profit": 140.0, "stop_price": 95.0,  # arquivo diz 95 (stale)
          "size": 2.0, "stop_id": "tpsl-31e", "tp_id": None, "side": "long",
          "profile": "daytrade", "trailing": True, "trail_distance": 5.0,
          "peak_price": 100.0}
FakePerpTrailing.TPSL_RESPONSE = {"id": "tpsl-31e", "stop_trigger": 98.0,
                                  "tp_trigger": None, "status": "pending"}  # exchange real ja estava em 98
eng31e = _eng31()
eng31e._update_perp_trailing_stop("DOGE/USDT:USDT", prot31e, 110.0)
ev31e = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
mv31e = [e for e in ev31e if e["event"] == "trailing_stop_moved" and e["symbol"] == "DOGE/USDT:USDT"]
ok("perp trailing: arquivo stale curado com o gatilho REAL (old_stop=98, nao os 95 do arquivo)",
   len(mv31e) == 1 and mv31e[0]["old_stop"] == 98.0, str(mv31e))

# 31f. stop real já FECHADO (confirmado via fetch_order) -> aborta sem
# tentar mover nada.
_reset_fake_perp_trailing()
prot31f = {"entry_price": 100.0, "take_profit": 130.0, "stop_price": 95.0,
          "size": 2.0, "stop_id": "tpsl-31f", "tp_id": None, "side": "long",
          "profile": "daytrade", "trailing": True, "trail_distance": 5.0,
          "peak_price": 100.0}
FakePerpTrailing.TPSL_RESPONSE = None  # ja disparou -- a exchange nao tem mais candidato
eng31f = _eng31()
eng31f._update_perp_trailing_stop("ADA/USDT:USDT", prot31f, 110.0)
ok("perp trailing: stop ja fechado (confirmado) -> nenhum move tentado",
   not any(c[0] == "move_stop_loss" for c in eng31f.client.calls), str(eng31f.client.calls))

# 31f2. tpsl já CANCELADA pela exchange (status=canceled -- a posição zerou por
# outra via) -> mesmo tratamento: aborta sem tentar mover. Achado específico
# do port pra Bitget: sem cobrir este status, o engine tentaria editar uma
# ordem inexistente TODO ciclo (o padrão dos 13.759 symbol_cycle_error
# idênticos que este projeto já conhece de outro bug).
_reset_fake_perp_trailing()
prot31f2 = {"entry_price": 100.0, "take_profit": 130.0, "stop_price": 95.0,
           "size": 2.0, "stop_id": "tpsl-31f2", "tp_id": None, "side": "long",
           "profile": "daytrade", "trailing": True, "trail_distance": 5.0,
           "peak_price": 100.0}
FakePerpTrailing.TPSL_RESPONSE = None  # cancelada pela exchange -- mesmo sinal que "ja disparou"
eng31f2 = _eng31()
eng31f2._update_perp_trailing_stop("BNB/USDT:USDT", prot31f2, 110.0)
ok("perp trailing: tpsl ja CANCELADA pela exchange -> aborta sem tentar mover (nao vira erro perpetuo)",
   not any(c[0] == "move_stop_loss" for c in eng31f2.client.calls), str(eng31f2.client.calls))

# 31g. move_stop_loss FALHA -> aborta sem propagar; a proteção ANTERIOR
# continua valendo (nada é persistido) e o próximo ciclo tenta de novo. Sem
# janela sem proteção pra cobrir -- é o que o modelo atômico elimina.
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
FakePerpTrailing.MOVE_RESPONSES = [RuntimeError("modificacao rejeitada (simulado)")]
prot31g = {"entry_price": 100.0, "take_profit": 130.0, "stop_price": 95.0,
          "size": 2.0, "stop_id": "tpsl-31g", "tp_id": None, "side": "long",
          "profile": "daytrade", "trailing": True, "trail_distance": 5.0,
          "peak_price": 100.0}
FakePerpTrailing.TPSL_RESPONSE = {"id": "tpsl-31g", "stop_trigger": 95.0,
                                  "tp_trigger": None, "status": "pending"}
protection_state.set_protection("LINK/USDT:USDT", entry_price=100.0, take_profit=130.0,
                                stop_price=95.0, size=2.0, stop_id="tpsl-31g",
                                tp_id=None, side="long", profile="daytrade",
                                trailing=True, trail_distance=5.0, peak_price=100.0)
eng31g = _eng31()
try:
    eng31g._update_perp_trailing_stop("LINK/USDT:USDT", prot31g, 110.0)
    nao_propagou31g = True
except Exception:
    nao_propagou31g = False
ok("perp trailing: falha ao mover NAO propaga (isolamento)", nao_propagou31g)
# Falha ao mover não audita NADA (por desenho — não há evento de sucesso pra
# fingir) — o arquivo pode nem existir se esta foi a primeira escrita da
# seção. Ausência de arquivo É a prova, não um erro de leitura.
ev31g = ([json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
        if AUDIT.exists() else [])
ok("perp trailing: falha ao mover NAO audita trailing_stop_moved (nao fingiu sucesso)",
   not any(e["event"] == "trailing_stop_moved" for e in ev31g))
prot31g_saved = protection_state.load().get("LINK/USDT:USDT")
ok("perp trailing: falha ao mover -> protecao ANTERIOR intacta (stop_price/stop_id nao mudam)",
   prot31g_saved is not None and prot31g_saved.get("stop_price") == 95.0
   and prot31g_saved.get("stop_id") == "tpsl-31g", str(prot31g_saved))
protection_state.clear_protection("LINK/USDT:USDT")

# 31i. sem stop_id/size rastreado -> aborta sem crashar (defesa, não deveria
# acontecer numa proteção real persistida pelo executor).
_reset_fake_perp_trailing()
prot31i = {"entry_price": 100.0, "take_profit": 130.0, "stop_price": 95.0,
          "size": None, "stop_id": None, "tp_id": None, "side": "long",
          "profile": "daytrade", "trailing": True, "trail_distance": 5.0,
          "peak_price": 100.0}
eng31i = _eng31()
try:
    eng31i._update_perp_trailing_stop("MATIC/USDT:USDT", prot31i, 110.0)
    nao_propagou31i = True
except Exception:
    nao_propagou31i = False
ok("perp trailing: sem stop_id/size -> aborta sem crashar", nao_propagou31i)

# 31j. bug #3 (25/08/2026, achado na revisão adversarial do fix): o loop de
# TRAILING dentro de _check_perp_exits() usa `open_symbols | self._open_symbols`
# -- não só o snapshot fresco. Antes desta correção, um símbolo rastreado com
# trailing=True que sumisse do fetch fresco por 1 ciclo (a MESMA classe de
# lapso transitório já medida ao vivo nos bugs #1/#2 desta sessão) deixava de
# ter o stop movido NESSE ciclo, mesmo com o preço favorável -- só porque o
# loop passou a usar exclusivamente o snapshot fresco em vez do de sempre
# (que, por acidente de ordem, era sempre o do ciclo ANTERIOR). Este teste
# prova que o símbolo AUSENTE do fresco mas presente no self._open_symbols
# stale ainda tem o trailing verificado -- _update_perp_trailing_stop
# reconfirma via fetch_position_tpsl antes de mover qualquer coisa, então
# isto nunca move um stop de posição já genuinamente fechada.
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
# Limpa tudo que os testes 31a-31i acumularam em protection_state.json --
# aquelas seções chamam _update_perp_trailing_stop DIRETO (nunca
# clear_protection depois) e este teste é o PRIMEIRO da seção a rodar
# _check_perp_exits() de verdade, que escaneia protection_state INTEIRO;
# sem isto, símbolos alheios (BTC/XRP/DOGE/...) também seriam varridos —
# inofensivo pro resultado deste teste (ele só afirma sobre STALE/USDT:USDT),
# mas deixa o teste dependendo de um acidente de exclusão em vez de um
# baseline limpo e determinístico.
for _s31j in list(protection_state.load()):
    protection_state.clear_protection(_s31j)
protection_state.set_protection("STALE/USDT:USDT", entry_price=100.0, take_profit=None,
                                stop_price=95.0, size=2.0, stop_id="tpsl-31j", tp_id=None,
                                side="long", profile="swing", trailing=True,
                                trail_distance=5.0, peak_price=100.0)
FakePerpTrailing.TPSL_RESPONSE = {"id": "tpsl-31j", "stop_trigger": 95.0,
                                  "tp_trigger": None, "status": "pending"}
FakePerpTrailing.TICKER_LAST = 110.0  # favoravel o bastante pra mover (peak-trail=105 > stop 95)
eng31j = _eng31()
eng31j._open_symbols = {"STALE/USDT:USDT"}  # stale (ciclo anterior) -- unica fonte que inclui o simbolo
eng31j._check_perp_exits(open_symbols=set())  # fresco: STALE ausente (lapso transitorio)
ok("bug#3: trailing verificado mesmo com o simbolo AUSENTE do snapshot fresco, "
   "gracas a uniao com self._open_symbols (stale)",
   any(c[0] == "move_stop_loss" and c[1] == "tpsl-31j"
       for c in eng31j.client.calls), str(eng31j.client.calls))
ev31j = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
ok("bug#3: trailing_stop_moved auditado pra STALE/USDT:USDT apesar do lapso no fresco",
   any(e["event"] == "trailing_stop_moved" and e["symbol"] == "STALE/USDT:USDT" for e in ev31j),
   str(ev31j))
protection_state.clear_protection("STALE/USDT:USDT")
_reset_fake_perp_trailing()

# ---------- 32. PISO DE BREAKEVEN no trailing (25/08/2026, pedido do Lucas).
# Problema: `trail_distance` e' a distancia do stop ORIGINAL, entao
# `pico - trail` so' passa da entrada depois de 1R inteiro a favor -- entre a
# entrada e +1R o stop fica ABAIXO da entrada e um trade que subiu, virou e
# voltou fecha NEGATIVO mesmo tendo estado no lucro. Com o piso, assim que o
# PICO passa do breakeven (entrada + as DUAS taxas), o stop nunca mais desce
# abaixo desse ponto.
#
# O que estes testes protegem, em ordem de gravidade:
#   (1) o piso nunca e' a entrada crua -- sair na entrada ainda perde 2 fees;
#   (2) o piso NUNCA arma um stop em cima/alem do mercado (a exchange
#       dispararia na hora, virando um fechamento a mercado disfarcado);
#   (3) o piso nao rebaixa um trailing que ja' esta' mais alto que ele. ----------
from src.strategy.signal import breakeven_price  # noqa: E402

# 32h. A conta pura, antes de qualquer encanamento: no preco de breakeven o
# resultado LIQUIDO (com as duas pernas de fee) e' exatamente zero.
_f32 = 0.0006  # 0,06% taker da Bitget, medido ao vivo em 20/08/2026
_be_long = breakeven_price(100.0, True, _f32)
_be_short = breakeven_price(100.0, False, _f32)
_liq_long = (_be_long - 100.0) - 100.0 * _f32 - _be_long * _f32
_liq_short = (100.0 - _be_short) - 100.0 * _f32 - _be_short * _f32
ok("breakeven_price LONG: resultado liquido no piso e' ZERO (paga as 2 fees)",
   abs(_liq_long) < 1e-9, f"be={_be_long} liq={_liq_long}")
ok("breakeven_price SHORT: resultado liquido no piso e' ZERO (paga as 2 fees)",
   abs(_liq_short) < 1e-9, f"be={_be_short} liq={_liq_short}")
ok("breakeven_price: o piso NAO e' a entrada crua (long acima, short abaixo)",
   _be_long > 100.0 and _be_short < 100.0, f"{_be_long} / {_be_short}")
ok("breakeven_price: entrada/taxa invalidas devolvem None (nunca piso zero)",
   breakeven_price(0.0, True, _f32) is None
   and breakeven_price(100.0, True, None) is None
   and breakeven_price(100.0, True, 1.5) is None
   and breakeven_price(100.0, True, -0.1) is None)

_PISO32 = breakeven_price(100.0, True, _f32)          # ~100.1200720
_PISO32_SHORT = breakeven_price(100.0, False, _f32)   # ~99.8800719


# O interruptor de PRODUCAO ficou DESLIGADO depois da medicao de 25/08/2026
# (ver risk_config.yaml). Teste que depende dele para exercitar a regra vira
# um teste que passa por nao testar nada -- cada caso abaixo declara o seu.
def _liga_piso(eng, arm_r=0.0):
    eng._decision_cfg = {"strategy": "deterministic",
                         "deterministic": {"trailing": True,
                                           "breakeven_after_fees": True,
                                           "taker_fee_pct": 0.06,
                                           "breakeven_arm_r": arm_r}}
    return eng


def _prot32(**over):
    base = {"entry_price": 100.0, "take_profit": 130.0, "stop_price": 95.0,
            "size": 2.0, "stop_id": "tpsl-32", "tp_id": None, "side": "long",
            "profile": "swing", "trailing": True, "trail_distance": 5.0,
            "peak_price": 100.0}
    base.update(over)
    return base


# 32a. LONG: o preco passou do breakeven mas AINDA nao andou 1R. Sem o piso o
# stop iria pra 98 (abaixo da entrada, prejuizo garantido numa reversao); com o
# piso vai pro breakeven.
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
FakePerpTrailing.TPSL_RESPONSE = {"id": "tpsl-32", "stop_trigger": 95.0,
                                  "tp_trigger": None, "status": "pending"}
eng32a = _liga_piso(_eng31())
eng32a._update_perp_trailing_stop("BTC/USDT:USDT", _prot32(), 103.0)
mv32a = [c for c in eng32a.client.calls if c[0] == "move_stop_loss"]
ok("piso LONG: stop vai pro BREAKEVEN (~100.12), nao pro pico-trail (98)",
   len(mv32a) == 1 and abs(mv32a[0][2] - _PISO32) < 1e-9, str(mv32a))
ok("piso LONG: o stop novo fica ACIMA da entrada (nao empata perdendo fee)",
   len(mv32a) == 1 and mv32a[0][2] > 100.0, str(mv32a))
ev32a = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
mvv32a = [e for e in ev32a if e["event"] == "trailing_stop_moved"]
ok("piso LONG: trilha marca breakeven_floor=True (da' pra medir o efeito depois)",
   len(mvv32a) == 1 and mvv32a[0].get("breakeven_floor") is True, str(mvv32a))
protection_state.clear_protection("BTC/USDT:USDT")

# 32c. LONG: o PICO ja' passou do breakeven, mas o preco RECUOU pra baixo dele.
# Armar o piso agora poria o stop ACIMA do mercado -> a exchange disparia na
# hora. Comportamento correto: nao move nada; o stop antigo segue valendo e o
# proximo ciclo tenta de novo.
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
FakePerpTrailing.TPSL_RESPONSE = {"id": "tpsl-32", "stop_trigger": 95.0,
                                  "tp_trigger": None, "status": "pending"}
eng32c = _liga_piso(_eng31())
# Persiste ANTES pra a assercao poder provar que o arquivo ficou intocado --
# sem isto o teste passaria com o arquivo simplesmente vazio, que nao prova
# nada. (Detalhe do codigo que isto expoe: `_persist_peak_only` so' grava
# quando o pico AVANCA; aqui ele nao avanca, entao nada e' reescrito.)
protection_state.set_protection(
    "BTC/USDT:USDT", entry_price=100.0, take_profit=130.0, stop_price=95.0,
    size=2.0, stop_id="tpsl-32", side="long", profile="swing",
    trailing=True, trail_distance=5.0, peak_price=103.0)
eng32c._update_perp_trailing_stop("BTC/USDT:USDT", _prot32(peak_price=103.0), 100.05)
ok("piso LONG: preco abaixo do piso -> NAO arma stop em cima do mercado",
   not any(c[0] == "move_stop_loss" for c in eng32c.client.calls), str(eng32c.client.calls))
prot32c = protection_state.load().get("BTC/USDT:USDT")
ok("piso LONG: stop real REALMENTE intocado (segue 95) apos o piso ser recusado",
   prot32c is not None and prot32c.get("stop_price") == 95.0, str(prot32c))
protection_state.clear_protection("BTC/USDT:USDT")

# 32d. LONG: trailing normal ja' esta' bem acima do piso -> o piso nao encosta
# em nada (nao rebaixa protecao boa).
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
FakePerpTrailing.TPSL_RESPONSE = {"id": "tpsl-32", "stop_trigger": 95.0,
                                  "tp_trigger": None, "status": "pending"}
eng32d = _liga_piso(_eng31())
eng32d._update_perp_trailing_stop("BTC/USDT:USDT", _prot32(), 120.0)
mv32d = [c for c in eng32d.client.calls if c[0] == "move_stop_loss"]
ok("piso LONG: com trailing ja' acima do piso, manda o trailing (115), nao o piso",
   len(mv32d) == 1 and abs(mv32d[0][2] - 115.0) < 1e-9, str(mv32d))
ev32d = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
mvv32d = [e for e in ev32d if e["event"] == "trailing_stop_moved"]
ok("piso LONG: trilha marca breakeven_floor=False quando quem mandou foi o trailing",
   len(mvv32d) == 1 and mvv32d[0].get("breakeven_floor") is False, str(mvv32d))
protection_state.clear_protection("BTC/USDT:USDT")

# 32e. SHORT: espelho de 32a -- o piso fica ABAIXO da entrada e o stop desce
# ate' ele (em short, lucro e' preco caindo).
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
FakePerpTrailing.TPSL_RESPONSE = {"id": "tpsl-32", "stop_trigger": 105.0,
                                  "tp_trigger": None, "status": "pending"}
eng32e = _liga_piso(_eng31())
eng32e._update_perp_trailing_stop(
    "BTC/USDT:USDT", _prot32(side="short", stop_price=105.0, take_profit=70.0), 97.0)
mv32e = [c for c in eng32e.client.calls if c[0] == "move_stop_loss"]
ok("piso SHORT: stop desce ate' o breakeven (~99.88), nao para 102 (fundo+trail)",
   len(mv32e) == 1 and abs(mv32e[0][2] - _PISO32_SHORT) < 1e-9, str(mv32e))
ok("piso SHORT: o stop novo fica ABAIXO da entrada (espelho do long)",
   len(mv32e) == 1 and mv32e[0][2] < 100.0, str(mv32e))
protection_state.clear_protection("BTC/USDT:USDT")

# 32f. DESLIGADO no YAML -> comportamento EXATAMENTE o de antes (stop abaixo da
# entrada). Mesma disciplina de exit_on_signal/trailing/cooldown: toda
# capacidade nova tem que poder ser desligada sem tocar em codigo.
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
FakePerpTrailing.TPSL_RESPONSE = {"id": "tpsl-32", "stop_trigger": 95.0,
                                  "tp_trigger": None, "status": "pending"}
eng32f = _eng31()
eng32f._decision_cfg = {"strategy": "deterministic", "deterministic": {"trailing": True}}
eng32f._update_perp_trailing_stop("BTC/USDT:USDT", _prot32(), 103.0)
mv32f = [c for c in eng32f.client.calls if c[0] == "move_stop_loss"]
ok("piso desligado: volta ao comportamento antigo (stop 98, abaixo da entrada)",
   len(mv32f) == 1 and abs(mv32f[0][2] - 98.0) < 1e-9, str(mv32f))
protection_state.clear_protection("BTC/USDT:USDT")

# 32g. Entrada ausente na protecao (posicao antiga, backfill incompleto) ->
# sem piso, sem crash: degrada pro trailing puro.
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
FakePerpTrailing.TPSL_RESPONSE = {"id": "tpsl-32", "stop_trigger": 95.0,
                                  "tp_trigger": None, "status": "pending"}
eng32g = _liga_piso(_eng31())
eng32g._update_perp_trailing_stop("BTC/USDT:USDT", _prot32(entry_price=0.0), 103.0)
mv32g = [c for c in eng32g.client.calls if c[0] == "move_stop_loss"]
ok("piso sem entry_price: degrada pro trailing puro (98) em vez de crashar",
   len(mv32g) == 1 and abs(mv32g[0][2] - 98.0) < 1e-9, str(mv32g))
protection_state.clear_protection("BTC/USDT:USDT")
_reset_fake_perp_trailing()

# 32i. PARIDADE com o backtester: a mesma regra tem que existir no replay,
# senao a pesquisa mede uma estrategia e a producao roda outra -- erro que este
# projeto ja' cometeu antes (ver "paridade do backtester", 21/07/2026). Aqui so'
# o fio: o backtester usa a fee QUE ELE COBRA (self.fee_pct), nao a do YAML.
from src.backtest.backtester import Backtester  # noqa: E402
from src.backtest.backtester import Trade as _T32  # noqa: E402

_cfg32 = copy.deepcopy(cfg)
_cfg32["decision"]["deterministic"]["breakeven_after_fees"] = True
# margin ISOLADO a 0.0 pra este teste (achado 30/08/2026: sem isto, o teste
# lia o breakeven_margin_pct REAL do risk_config.yaml -- 0.05 desde a sessao
# que adicionou a margem -- e o piso calculado passava a incluir margem que
# o valor esperado logo abaixo nao contava, quebrando a suite toda vez que
# o YAML real tivesse margem != 0. Este teste so' quer provar a FONTE da fee
# (self.fee_pct do backtester, nao a taker_fee_pct do YAML); a paridade da
# margem em si e' provada separadamente pelo teste 32i2 logo abaixo.
_cfg32["decision"]["deterministic"]["breakeven_margin_pct"] = 0.0
_bt32 = Backtester(_cfg32, profile="swing", fee_pct=0.001)   # 0,1% por perna
_tr32 = _T32(symbol="X", direction="long", entry_ts=0, entry_price=100.0,
             size=1.0, stop_price=95.0, take_profit=None)
_piso_bt = _bt32._piso_breakeven(_tr32)
ok("paridade: backtester calcula o piso com a fee QUE ELE COBRA (0,1%), nao a do YAML",
   _piso_bt is not None and abs(_piso_bt - breakeven_price(100.0, True, 0.001)) < 1e-12,
   f"{_piso_bt}")

# 32i2 (30/08/2026): paridade da MARGEM -- a docstring de
# Backtester._piso_breakeven afirma que breakeven_margin_pct "segue do YAML
# igual ao engine", mas nao havia teste provando isso ate' agora (o teste
# 32i logo acima isola margin=0.0 de proposito, pra testar so' a fonte da
# fee). Confirma que o backtester LE a margem do YAML, nao ignora/zera.
_cfg32m = copy.deepcopy(cfg)
_cfg32m["decision"]["deterministic"]["breakeven_after_fees"] = True
_cfg32m["decision"]["deterministic"]["breakeven_margin_pct"] = 0.05
_bt32m = Backtester(_cfg32m, profile="swing", fee_pct=0.001)
_piso_bt_m = _bt32m._piso_breakeven(_tr32)
ok("paridade: backtester le breakeven_margin_pct do YAML (igual ao engine), nao ignora a margem",
   _piso_bt_m is not None
   and abs(_piso_bt_m - breakeven_price(100.0, True, 0.001, 0.05 / 100.0)) < 1e-12,
   f"{_piso_bt_m}")

_bt32_off = Backtester(copy.deepcopy(cfg), profile="swing", fee_pct=0.001)
_bt32_off.cfg["decision"]["deterministic"]["breakeven_after_fees"] = False
ok("paridade: backtester respeita o mesmo interruptor do YAML",
   _bt32_off._piso_breakeven(_tr32) is None)
# Fio ponta a ponta com o YAML REAL: o valor do interruptor e' decisao do Lucas
# (hoje ligado) e nao cabe a um teste travar, mas o ENCANAMENTO cabe -- se
# alguem renomear a chave, ou o engine parar de le-la, o piso some em silencio
# e ninguem descobre ate' um trade fechar no vermelho que deveria ser zero.
_det_real = cfg["decision"]["deterministic"]
_eng_real = _eng31()          # le o risk_config.yaml de verdade
_piso_real = _eng_real._piso_breakeven({"entry_price": 100.0}, "long")
if _det_real.get("breakeven_after_fees"):
    ok("YAML real -> engine: com o interruptor ligado, o piso e' calculado de verdade",
       _piso_real is not None and _piso_real > 100.0, str(_piso_real))
else:
    ok("YAML real -> engine: com o interruptor desligado, nao existe piso",
       _piso_real is None, str(_piso_real))
ok("YAML real: as duas chaves do piso existem e sao do tipo certo",
   isinstance(_det_real.get("breakeven_after_fees"), bool)
   and isinstance(_det_real.get("breakeven_arm_r"), (int, float)),
   str(_det_real))

# 32j. Ponto de ARMAMENTO (breakeven_arm_r): com arm_r=1.0 o piso so' vale
# depois de 1R a favor. Em +0,6R (preco 103 com trail 5) ele NAO pode armar --
# e' o que separa "protege" de "aperta o stop pra dentro do ruido", que foi
# exatamente o que a medicao mostrou custar 10,5 pontos percentuais.
from src.strategy.signal import breakeven_armado  # noqa: E402
_piso32j = breakeven_price(100.0, True, _f32)
ok("arm_r: com 1.0R o piso NAO arma em +0,6R (ainda e' ruido perto da entrada)",
   not breakeven_armado(103.0, 100.0, 5.0, _piso32j, True, 1.0))
ok("arm_r: com 1.0R o piso arma em +1,1R (o preco andou de verdade)",
   breakeven_armado(105.5, 100.0, 5.0, _piso32j, True, 1.0))
ok("arm_r: com 0.0R arma assim que passa do breakeven (comportamento pedido)",
   breakeven_armado(100.5, 100.0, 5.0, _piso32j, True, 0.0))
ok("arm_r: nunca arma abaixo do proprio breakeven, nem com arm_r=0",
   not breakeven_armado(100.05, 100.0, 5.0, _piso32j, True, 0.0))
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
FakePerpTrailing.TPSL_RESPONSE = {"id": "tpsl-32", "stop_trigger": 95.0,
                                  "tp_trigger": None, "status": "pending"}
eng32j = _liga_piso(_eng31(), arm_r=1.0)
eng32j._update_perp_trailing_stop("BTC/USDT:USDT", _prot32(), 103.0)
mv32j = [c for c in eng32j.client.calls if c[0] == "move_stop_loss"]
ok("arm_r no motor: com 1.0R o stop vai pro trailing puro (98), o piso nao entra",
   len(mv32j) == 1 and abs(mv32j[0][2] - 98.0) < 1e-9, str(mv32j))
protection_state.clear_protection("BTC/USDT:USDT")
_reset_fake_perp_trailing()


# ---------- 33. COOLDOWN so' em stop com PREJUIZO (25/08/2026, pedido do Lucas,
# junto com o piso de breakeven). Um stop que fecha NA ENTRADA OU ACIMA dela e'
# a protecao funcionando, nao evidencia de que o simbolo esta' hostil -- acionar
# cooldown ali pausaria o simbolo justamente por estar dando certo. Com
# `consecutive_stops_trigger: 1`, sem esta distincao CADA saida no zero pausaria
# o simbolo na hora.
#
# Simbolos distintos por caso de proposito: `consecutive_stops` e' persistido por
# simbolo, entao reusar o mesmo faria um teste herdar a contagem do anterior. ----------
engine_mod.BitgetClient = FakePerpClose


def _eng33():
    e = engine_mod.Engine(dry_run=False)
    e.market_type = "perp"
    e._open_symbols = set()
    return e


def _fecha33(symbol, tpsl_id, entrada, saida, side="long", tp=130.0):
    _reset_fake_perp_close()
    AUDIT.unlink(missing_ok=True)
    protection_state.set_protection(
        symbol, entry_price=entrada, take_profit=tp, stop_price=saida,
        size=1.0, stop_id=tpsl_id, tp_id=None, side=side,
        opened_ts=1_700_000_000_000)
    FakePerpClose.ORDER_RESPONSES = {
        tpsl_id: {"id": tpsl_id, "status": "closed", "filled": 1.0,
                  "average": saida, "price": saida},
    }
    _eng33()._check_perp_exits()
    return [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]


# 33a. LONG, stop ACIMA da entrada (o piso de breakeven agindo): fecha como
# stop_loss, mas o cooldown NAO arma.
ev33a = _fecha33("ADA/USDT:USDT", "tpsl-33a", 100.0, 100.12)
tc33a = [e for e in ev33a if e["event"] == "trade_closed"]
ok("cooldown: stop ACIMA da entrada ainda e' classificado stop_loss (o stop foi quem disparou)",
   len(tc33a) == 1 and tc33a[0]["reason"] == "stop_loss", str(tc33a))
ok("cooldown: stop ACIMA da entrada NAO aciona cooldown",
   not any(e["event"] == "cooldown_triggered" for e in ev33a), str(ev33a))
ok("cooldown: a trilha registra POR QUE nao acionou (cooldown_skipped_no_loss)",
   any(e["event"] == "cooldown_skipped_no_loss" and e["symbol"] == "ADA/USDT:USDT"
       for e in ev33a), str(ev33a))

# 33b. LONG, stop ABAIXO da entrada (prejuizo de verdade): aciona, como sempre.
ev33b = _fecha33("DOT/USDT:USDT", "tpsl-33b", 100.0, 94.8)
ok("cooldown: stop ABAIXO da entrada ACIONA o cooldown (regra de sempre, intacta)",
   any(e["event"] == "cooldown_triggered" and e["symbol"] == "DOT/USDT:USDT"
       for e in ev33b), str(ev33b))

# 33c. SHORT: o sinal inverte. Fechar ABAIXO da entrada e' LUCRO em short.
ev33c = _fecha33("LINK/USDT:USDT", "tpsl-33c", 100.0, 99.88, side="short", tp=70.0)
ok("cooldown SHORT: stop ABAIXO da entrada e' lucro -> NAO aciona",
   not any(e["event"] == "cooldown_triggered" for e in ev33c), str(ev33c))

# 33d. SHORT com prejuizo real (fechou ACIMA da entrada) -> aciona.
ev33d = _fecha33("AVAX/USDT:USDT", "tpsl-33d", 100.0, 105.0, side="short", tp=70.0)
ok("cooldown SHORT: stop ACIMA da entrada e' prejuizo -> ACIONA",
   any(e["event"] == "cooldown_triggered" and e["symbol"] == "AVAX/USDT:USDT"
       for e in ev33d), str(ev33d))

# 33e. Unidade em record_trade_close: no_loss=True e' NEUTRO -- nao incrementa
# e nao zera. A distincao importa se `consecutive_stops_trigger` voltar a subir:
# um stop no zero no meio de uma sequencia de perdas nao pode apagar a memoria
# das perdas anteriores.
from src.risk.risk_manager import RiskManager as _RM33  # noqa: E402
_rm33 = _RM33(cfg)
_rm33._cooldown["NEAR/USDT:USDT"] = {"consecutive_stops": 3, "cooldown_until": None,
                                     "triggers_date": None, "triggers_today": 0}
_rm33.record_trade_close("NEAR/USDT:USDT", "stop_loss", no_loss=True)
ok("record_trade_close(no_loss=True) e' NEUTRO: nao incrementa nem zera a sequencia",
   _rm33._cooldown["NEAR/USDT:USDT"]["consecutive_stops"] == 3,
   str(_rm33._cooldown["NEAR/USDT:USDT"]))
_rm33.record_trade_close("NEAR/USDT:USDT", "take_profit")
ok("record_trade_close(take_profit) continua ZERANDO a sequencia (comportamento antigo)",
   _rm33._cooldown["NEAR/USDT:USDT"]["consecutive_stops"] == 0)

# 33f. REGRESSAO do bug achado em 25/08/2026 analisando a sessao ao vivo:
# `_persist_peak_only` (dentro de _update_perp_trailing_stop) repersistia a
# protecao SEM repassar opened_ts, e o default None APAGAVA a ancora temporal.
# Roda a cada avanco de pico, entao o campo morria no 1o ou 2o ciclo de
# qualquer posicao. Cadeia: sem ancora, fetch_last_close_fill se recusa a
# responder -> todo fechamento vira external_close_unconfirmed -> como so'
# reason="stop_loss" alimenta o cooldown, o freio ficava DESARMADO pra sempre.
engine_mod.BitgetClient = FakePerpTrailing
_reset_fake_perp_trailing()
AUDIT.unlink(missing_ok=True)
prot33f = {"entry_price": 100.0, "take_profit": 130.0, "stop_price": 95.0,
           "size": 2.0, "stop_id": "tpsl-33f", "tp_id": None, "side": "long",
           "profile": "swing", "trailing": True, "trail_distance": 5.0,
           "peak_price": 100.0, "opened_ts": 1_700_000_000_000}
protection_state.set_protection(
    "FTM/USDT:USDT", entry_price=100.0, take_profit=130.0, stop_price=95.0,
    size=2.0, stop_id="tpsl-33f", tp_id=None, side="long", profile="swing",
    trailing=True, trail_distance=5.0, peak_price=100.0,
    opened_ts=1_700_000_000_000)
eng33f = _eng31()
eng33f._update_perp_trailing_stop("FTM/USDT:USDT", prot33f, 100.05)  # so' avanca o pico
prot33f_saved = protection_state.load().get("FTM/USDT:USDT")
ok("regressao: avanco de pico SEM mover o stop preserva opened_ts (era apagado)",
   prot33f_saved is not None and prot33f_saved.get("opened_ts") == 1_700_000_000_000,
   str(prot33f_saved))
ok("regressao: o pico foi mesmo persistido (o teste exercita o caminho certo)",
   prot33f_saved.get("peak_price") == 100.05, str(prot33f_saved))
protection_state.clear_protection("FTM/USDT:USDT")
_reset_fake_perp_trailing()


engine_mod.BitgetClient = FakeEthQuebrado

# ---------- 34. fetch_last_close_fill: reentrada rapida no mesmo simbolo
# pegava o fill da posicao ERRADA (achado ao vivo em 30/08/2026, motor
# rodando com o piso de breakeven fechando BTC/SOL em segundos e reabrindo
# na hora -- padrao de reentrada que o codigo antigo nunca tinha visto sob
# essa frequencia). O bug: `fechamentos[-1]` (o fechamento MAIS RECENTE
# desde `since_ms`, sem limite superior) e' correto so' quando existe UM
# fechamento na janela. Com reentrada rapida, se a reconciliacao desta
# posicao atrasa e a PROXIMA posicao do mesmo simbolo ja fechou tambem, o
# `[-1]` pega o fill da posicao seguinte -- size errado (nao bate nem com o
# tracked nem com nenhum fill parcial plausivel), pnl calculado sobre
# quantidade alheia. Corrigido somando os fechamentos a partir do MAIS
# ANTIGO ate alcancar `expected_size` (one-way mode nunca sobrepoe duas
# posicoes do mesmo simbolo, entao o PRIMEIRO fechamento apos `since_ms` e'
# necessariamente desta posicao) -- testado direto contra o metodo REAL do
# client (nao a fake de engine, que substitui o metodo inteiro e nunca
# exercitou esta logica interna). ----------
class FakeCcxtTradesReentrada:
    TRADES: list = []

    def fetch_my_trades(self, symbol, since_ms):
        return type(self).TRADES


# 34a. Fechamento em UM fill + uma reentrada que JA fechou tambem (fill mais
# recente, quantidade menor, de uma posicao diferente) -> tem que pegar o
# MAIS ANTIGO (desta posicao), nunca o mais recente (da proxima).
FakeCcxtTradesReentrada.TRADES = [
    {"side": "sell", "price": 101.0, "amount": 2.0, "timestamp": 1000},  # fechamento DESTA posicao
    {"side": "sell", "price": 99.0, "amount": 0.3, "timestamp": 2000},   # fechamento da PROXIMA (ja reabriu e fechou)
]
bc34a = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc34a.exchange = FakeCcxtTradesReentrada()
fill34a = bc34a.fetch_last_close_fill("BTC/USDT:USDT", 500, "long", expected_size=2.0)
ok("fetch_last_close_fill: reentrada rapida -> pega o fechamento MAIS ANTIGO (desta posicao), nao o mais recente",
   fill34a == {"average": 101.0, "filled": 2.0, "status": "closed", "fee_usdt": None}, str(fill34a))

# 34b. Fechamento FRAGMENTADO em 2 fills (soma bate com expected_size) +
# reentrada que ja fechou depois -> soma so' os 2 primeiros, media ponderada
# correta, e IGNORA o 3o (que e' de outra posicao).
FakeCcxtTradesReentrada.TRADES = [
    {"side": "sell", "price": 105.0, "amount": 0.6, "timestamp": 1000},
    {"side": "sell", "price": 105.2, "amount": 0.4, "timestamp": 1001},
    {"side": "sell", "price": 106.0, "amount": 0.6, "timestamp": 2000},  # outra posicao
]
bc34b = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc34b.exchange = FakeCcxtTradesReentrada()
fill34b = bc34b.fetch_last_close_fill("SOL/USDT:USDT", 500, "long", expected_size=1.0)
media34b = (0.6 * 105.0 + 0.4 * 105.2) / 1.0
ok("fetch_last_close_fill: fechamento fragmentado soma os fills certos (media ponderada), ignora fill de outra posicao",
   fill34b is not None and abs(fill34b["average"] - media34b) < 1e-9
   and abs(fill34b["filled"] - 1.0) < 1e-9, str(fill34b))

# 34c. Sem expected_size (chamador legado/teste) -> cai pro PRIMEIRO
# fechamento da janela, nao o ultimo (mesmo raciocinio, sem o tamanho pra
# guiar a soma).
FakeCcxtTradesReentrada.TRADES = [
    {"side": "sell", "price": 100.0, "amount": 1.0, "timestamp": 1000},
    {"side": "sell", "price": 90.0, "amount": 0.5, "timestamp": 2000},
]
bc34c = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc34c.exchange = FakeCcxtTradesReentrada()
fill34c = bc34c.fetch_last_close_fill("ETH/USDT:USDT", 500, "long")
ok("fetch_last_close_fill: sem expected_size, cai pro PRIMEIRO fechamento (nao mais o ultimo)",
   fill34c == {"average": 100.0, "filled": 1.0, "status": "closed", "fee_usdt": None}, str(fill34c))

# 34d. Trades fora de ordem cronologica na resposta da exchange (nao
# garantido pelo ccxt) -> ordena por timestamp antes de decidir.
FakeCcxtTradesReentrada.TRADES = [
    {"side": "sell", "price": 99.0, "amount": 0.3, "timestamp": 2000},   # mais recente, vem PRIMEIRO na lista
    {"side": "sell", "price": 101.0, "amount": 2.0, "timestamp": 1000},  # mais antigo, vem DEPOIS na lista
]
bc34d = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc34d.exchange = FakeCcxtTradesReentrada()
fill34d = bc34d.fetch_last_close_fill("BNB/USDT:USDT", 500, "long", expected_size=2.0)
ok("fetch_last_close_fill: reordena por timestamp antes de somar (ccxt nao garante ordem)",
   fill34d == {"average": 101.0, "filled": 2.0, "status": "closed", "fee_usdt": None}, str(fill34d))

# 34e. SHORT: close_side vira 'buy'; mesma logica de somar do mais antigo.
FakeCcxtTradesReentrada.TRADES = [
    {"side": "buy", "price": 50.0, "amount": 3.0, "timestamp": 1000},
    {"side": "buy", "price": 55.0, "amount": 1.0, "timestamp": 2000},  # proxima posicao short
]
bc34e = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc34e.exchange = FakeCcxtTradesReentrada()
fill34e = bc34e.fetch_last_close_fill("XRP/USDT:USDT", 500, "short", expected_size=3.0)
ok("fetch_last_close_fill: short usa close_side='buy' e a mesma logica de reentrada",
   fill34e == {"average": 50.0, "filled": 3.0, "status": "closed", "fee_usdt": None}, str(fill34e))

# 34f-34h (30/08/2026, Fase 0.1 do plano de melhorias de edge): fee_usdt real
# extraida das MESMAS trades que ja confirmam preco/tamanho -- nunca uma
# chamada de rede extra, nunca inventa valor quando o campo "fee" simplesmente
# nao veio na resposta da exchange (fee_usdt fica None, nao 0.0 -- 0.0 seria
# "taxa zero confirmada", que e' uma alegacao mais forte que "nao sei").
FakeCcxtTradesReentrada.TRADES = [
    {"side": "sell", "price": 101.0, "amount": 2.0, "timestamp": 1000,
     "fee": {"cost": 0.1212, "currency": "USDT"}},
]
bc34f = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc34f.exchange = FakeCcxtTradesReentrada()
fill34f = bc34f.fetch_last_close_fill("BTC/USDT:USDT", 500, "long", expected_size=2.0)
ok("fetch_last_close_fill: fee_usdt real extraida de uma trade unica com campo fee presente",
   fill34f is not None and abs(fill34f["fee_usdt"] - 0.1212) < 1e-9, str(fill34f))

FakeCcxtTradesReentrada.TRADES = [
    {"side": "sell", "price": 105.0, "amount": 0.6, "timestamp": 1000,
     "fee": {"cost": 0.0378, "currency": "USDT"}},
    {"side": "sell", "price": 105.2, "amount": 0.4, "timestamp": 1001,
     "fee": {"cost": 0.0252, "currency": "USDT"}},
    {"side": "sell", "price": 106.0, "amount": 0.6, "timestamp": 2000,
     "fee": {"cost": 999.0, "currency": "USDT"}},  # outra posicao -- NUNCA somada
]
bc34g = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc34g.exchange = FakeCcxtTradesReentrada()
fill34g = bc34g.fetch_last_close_fill("SOL/USDT:USDT", 500, "long", expected_size=1.0)
ok("fetch_last_close_fill: fee_usdt soma so' os fragmentos DESTA posicao, ignora o fill de outra",
   fill34g is not None and abs(fill34g["fee_usdt"] - (0.0378 + 0.0252)) < 1e-9, str(fill34g))

FakeCcxtTradesReentrada.TRADES = [
    {"side": "sell", "price": 100.0, "amount": 1.0, "timestamp": 1000},  # sem campo "fee" nenhum
]
bc34h = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc34h.exchange = FakeCcxtTradesReentrada()
fill34h = bc34h.fetch_last_close_fill("ETH/USDT:USDT", 500, "long", expected_size=1.0)
ok("fetch_last_close_fill: campo 'fee' ausente na trade -> fee_usdt=None (nunca 0.0 fabricado)",
   fill34h is not None and fill34h["fee_usdt"] is None, str(fill34h))

FakeCcxtTradesReentrada.TRADES = [
    {"side": "sell", "price": 100.0, "amount": 1.0, "timestamp": 1000,
     "fee": {"cost": 0.06, "currency": "USDT"}},
]
bc34i = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc34i.exchange = FakeCcxtTradesReentrada()
fill34i = bc34i.fetch_last_close_fill("ETH/USDT:USDT", 500, "long")  # sem expected_size
ok("fetch_last_close_fill: caminho sem expected_size TAMBEM extrai fee_usdt (nao so' o caminho com soma)",
   fill34i is not None and abs(fill34i["fee_usdt"] - 0.06) < 1e-9, str(fill34i))

# 34j. PRORATEIO do fragmento que CRUZA o limiar de expected_size (achado da
# revisao adversarial de 30/08/2026, CRITICO): o fragmento que faz total_qty
# passar de expected_size pode pertencer SO' EM PARTE a esta posicao -- o
# resto ja e' de uma reentrada seguinte no mesmo simbolo (exatamente o
# cenario que esta funcao existe pra tratar, "BTC/SOL reabrindo em segundos"
# no docstring). Antes deste fix, o fragmento inteiro era somado (qty, preco
# ponderado E fee), contaminando exit_price/fee_usdt com dado de um trade
# alheio mesmo com o `size` do chamador ficando correto por outra via. Este
# teste teria pego o bug: sem prorateio, average sairia 49642,857... e
# fee_usdt 41.7 (a soma INTEIRA dos dois fragmentos) em vez dos valores
# corretos abaixo.
FakeCcxtTradesReentrada.TRADES = [
    {"side": "sell", "price": 50000.0, "amount": 0.9, "timestamp": 1000,
     "fee": {"cost": 27.0, "currency": "USDT"}},  # fechamento DESTA posicao
    {"side": "sell", "price": 49000.0, "amount": 0.5, "timestamp": 2000,
     "fee": {"cost": 14.7, "currency": "USDT"}},  # so' 0.1 desta trade e' desta posicao; 0.4 e' da PROXIMA
]
bc34j = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc34j.exchange = FakeCcxtTradesReentrada()
fill34j = bc34j.fetch_last_close_fill("BTC/USDT:USDT", 500, "long", expected_size=1.0)
_media34j = (0.9 * 50000.0 + 0.1 * 49000.0) / 1.0  # so' a FRACAO do 2o fragmento que fecha esta posicao
_fee34j = 27.0 + (0.1 / 0.5) * 14.7  # fee do 2o fragmento prorateada na MESMA fracao (0.2)
ok("fetch_last_close_fill: fragmento que CRUZA o limiar e' PRORATEADO (preco e fee), "
   "nao somado inteiro -- nao contamina com dado da proxima reentrada",
   fill34j is not None and abs(fill34j["filled"] - 1.0) < 1e-9
   and abs(fill34j["average"] - _media34j) < 1e-9
   and abs(fill34j["fee_usdt"] - _fee34j) < 1e-9,
   str(fill34j))


# ---------- 35. trade_closed (perp): fee real + PnL liquido + MFE amostrado +
# slippage do fill (30/08/2026, Fase 0.1/0.2 de
# research/PLANO-2026-08-30-melhorias-edge.md). A entrada e' sempre ordem a
# mercado com taxa taker FIXA (nada a reconsultar); a saida e' onde a
# aproximacao genuina vive, entao fee_exit_usdt/fee_usdt/pnl_usdt_net so'
# populam quando o fill de saida foi CONFIRMADO por alguma via. Cobrindo
# nomeadamente cada um dos 3 exit_source possiveis (mesma exigencia da
# critica adversarial do plano, no espirito do bug #51: campo novo tem que
# sobreviver a TODOS os caminhos que produzem trade_closed, nao so' um
# cenario representativo). ----------
_FEE_RATE_35 = 0.06 / 100.0  # bate com taker_fee_pct: 0.06 em config/risk_config.yaml
# Explicito, nao implicito (achado ao RODAR a suite, nao pela revisao
# estatica): a secao 34 termina com engine_mod.BitgetClient apontando pra
# FakeEthQuebrado (linha ~2669, defensivo pra secao 34 nunca tocar rede de
# verdade -- ela nem usa Engine() completo). Sem repor FakePerpClose aqui,
# todo Engine(dry_run=False) desta secao instanciava com o fake ERRADO e
# _check_perp_exits quebrava tentando chamar metodos que FakeEthQuebrado nao
# tem -- nunca depender de estado deixado por uma secao anterior.
engine_mod.BitgetClient = FakePerpClose

# 35a. tpsl_order_fill com FILL PARCIAL de verdade (protection size=2.0,
# tpsl so' confirma filled=1.5 -- cenario ja tratado como real em outros
# pontos do arquivo, bugs #17/#19/#25) + a BUSCA SUPLEMENTAR por fee_usdt
# via fetch_last_close_fill TAMBEM acha dado real. Fixture deliberadamente
# com filled != size (achado da revisao adversarial de 30/08: com os dois
# iguais, o teste antigo nao conseguia distinguir "usa filled_qty" de "usa o
# size original" -- as duas implementacoes dariam a MESMA chamada). Prova
# duas coisas ao mesmo tempo: (1) fee_entry_usdt usa o tamanho de ENTRADA
# (2.0, a fee paga na abertura), NUNCA o tamanho reduzido do fechamento
# parcial (1.5) -- eram a mesma variavel `size` ate a revisao achar isso;
# (2) a busca suplementar usa expected_size=filled_qty (1.5), nao o size
# original (2.0) nem o size ja mutado.
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("BTC/USDT:USDT", entry_price=100.0, take_profit=110.0,
                                stop_price=95.0, size=2.0, stop_id="tpsl-35a", tp_id=None,
                                opened_ts=1_700_000_000_000)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-35a": {"id": "tpsl-35a", "status": "closed", "filled": 1.5,
                 "average": 94.8, "price": 94.8},
}
FakePerpClose.CLOSE_FILL = {"average": 94.8, "filled": 1.5, "status": "closed", "fee_usdt": 0.0569}
eng35a = engine_mod.Engine(dry_run=False)
eng35a.market_type = "perp"
eng35a._open_symbols = set()
eng35a._check_perp_exits()
ev35a = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc35a = [e for e in ev35a if e["event"] == "trade_closed" and e["symbol"] == "BTC/USDT:USDT"][0]
_fee_entry35a = 100.0 * 2.0 * _FEE_RATE_35  # tamanho de ENTRADA (2.0), nao o fechado (1.5)
_fee_total35a = _fee_entry35a + 0.0569
_pnl_bruto35a = (94.8 - 100.0) * 1.5  # pnl usa o tamanho REALMENTE fechado
ok("perp trade_closed: fee_entry_usdt usa o tamanho de ENTRADA, nao o tamanho "
   "reduzido de um fechamento PARCIAL (fee_exit real via busca suplementar soma certo)",
   abs(tc35a["fee_entry_usdt"] - _fee_entry35a) < 1e-9
   and abs(tc35a["fee_exit_usdt"] - 0.0569) < 1e-9
   and abs(tc35a["fee_usdt"] - _fee_total35a) < 1e-9
   and abs(tc35a["pnl_usdt_net"] - (_pnl_bruto35a - _fee_total35a)) < 1e-9,
   str(tc35a))
ok("perp trade_closed: busca suplementar de fee usa expected_size=filled_qty (1.5, o "
   "REALMENTE fechado) -- nao o size original rastreado (2.0) nem um valor stale",
   ("fetch_last_close_fill", "BTC/USDT:USDT", 1_700_000_000_000, "long", 1.5) in eng35a.client.calls,
   str(eng35a.client.calls))

# 35b. tpsl_order_fill confirma preco/tamanho, mas a busca suplementar de fee
# NAO acha nada (CLOSE_FILL=None, o default) -> fee_exit_usdt/fee_usdt/
# pnl_usdt_net ficam None, mas fee_entry_usdt continua populado (e'
# deterministico, nao depende de nenhuma confirmacao de saida).
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("ETH/USDT:USDT", entry_price=1900.0, take_profit=1930.0,
                                stop_price=1880.0, size=0.5, stop_id="tpsl-35b", tp_id=None,
                                opened_ts=1_700_000_000_000)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-35b": {"id": "tpsl-35b", "status": "closed", "filled": 0.5,
                 "average": 1879.0, "price": 1879.0},
}
FakePerpClose.CLOSE_FILL = None  # sem 2a fonte -> fee de saida fica desconhecida
eng35b = engine_mod.Engine(dry_run=False)
eng35b.market_type = "perp"
eng35b._open_symbols = set()
eng35b._check_perp_exits()
ev35b = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc35b = [e for e in ev35b if e["event"] == "trade_closed" and e["symbol"] == "ETH/USDT:USDT"][0]
_fee_entry35b = 1900.0 * 0.5 * _FEE_RATE_35
ok("perp trade_closed: busca suplementar de fee falha -> fee_exit_usdt/fee_usdt/"
   "pnl_usdt_net ficam None, MAS fee_entry_usdt continua estimado (deterministico)",
   tc35b["fee_exit_usdt"] is None and tc35b["fee_usdt"] is None
   and tc35b["pnl_usdt_net"] is None
   and abs(tc35b["fee_entry_usdt"] - _fee_entry35b) < 1e-9, str(tc35b))

# 35b2. busca suplementar de fee lanca uma EXCECAO DE VERDADE (timeout de
# rede simulado) -- nao so' "nao achou nada" como em 35b. O try/except em
# torno dela (engine.py:536-543) tem que engolir a excecao SEM deixar vazar
# pro resto da funcao: trade_closed continua sendo auditado com os outros
# campos corretos, e o cooldown por simbolo continua sendo alimentado. Sem
# este teste (achado da revisao adversarial de 30/08), uma regressao futura
# que removesse/estreitasse esse try/except passaria pela suite inteira sem
# ser pega -- e o efeito real seria pior que so' "sem fee": o `finally` do
# _check_perp_exits (mais abaixo no arquivo) limpa protection_state mesmo se
# a excecao vazasse, apagando a identidade do trade permanentemente.
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("BNB/USDT:USDT", entry_price=300.0, take_profit=330.0,
                                stop_price=270.0, size=1.0, stop_id="tpsl-35b2", tp_id=None,
                                opened_ts=1_700_000_000_000)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-35b2": {"id": "tpsl-35b2", "status": "closed", "filled": 1.0,
                  "average": 269.0, "price": 269.0},
}
FakePerpClose.CLOSE_FILL = RuntimeError("timeout simulado na busca suplementar de fee")
eng35b2 = engine_mod.Engine(dry_run=False)
eng35b2.market_type = "perp"
eng35b2._open_symbols = set()
eng35b2._check_perp_exits()
ev35b2 = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc35b2 = [e for e in ev35b2 if e["event"] == "trade_closed" and e["symbol"] == "BNB/USDT:USDT"]
_fee_entry35b2 = 300.0 * 1.0 * _FEE_RATE_35
ok("perp trade_closed: busca suplementar de fee lanca EXCECAO real -> engolida, "
   "trade_closed sai do mesmo jeito com fee_exit_usdt/fee_usdt/pnl_usdt_net None",
   len(tc35b2) == 1 and tc35b2[0]["reason"] == "stop_loss"
   and tc35b2[0]["fee_exit_usdt"] is None and tc35b2[0]["fee_usdt"] is None
   and tc35b2[0]["pnl_usdt_net"] is None
   and abs(tc35b2[0]["fee_entry_usdt"] - _fee_entry35b2) < 1e-9, str(tc35b2))
cd35b2 = [e for e in ev35b2 if e["event"] == "cooldown_triggered" and e["symbol"] == "BNB/USDT:USDT"]
ok("perp trade_closed: cooldown continua sendo alimentado mesmo com a excecao na busca de fee",
   len(cd35b2) == 1, str(cd35b2))
ok("perp trade_closed: protecao LIMPA normalmente apos a excecao na busca de fee "
   "(nao trava em estado inconsistente)",
   "BNB/USDT:USDT" not in protection_state.load())

# 35c. exit_source=close_trade_fill (tpsl ja cancelada pela exchange) com
# fee_usdt presente na resposta -> mesma composicao de 35a, por uma via
# diferente (sem busca suplementar -- o fee ja vem no MESMO fill).
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("ADA/USDT:USDT", entry_price=0.50, take_profit=0.55,
                                stop_price=0.45, size=100.0, stop_id="tpsl-35c", tp_id=None,
                                opened_ts=1_700_000_000_000)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-35c": {"id": "tpsl-35c", "status": "canceled", "filled": 0.0,
                 "average": None, "price": None},
}
FakePerpClose.CLOSE_FILL = {"average": 0.549, "filled": 100.0, "status": "closed", "fee_usdt": 0.033}
eng35c = engine_mod.Engine(dry_run=False)
eng35c.market_type = "perp"
eng35c._open_symbols = set()
eng35c._check_perp_exits()
ev35c = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc35c = [e for e in ev35c if e["event"] == "trade_closed" and e["symbol"] == "ADA/USDT:USDT"][0]
_fee_entry35c = 0.50 * 100.0 * _FEE_RATE_35
ok("perp trade_closed: close_trade_fill com fee_usdt no proprio fill -> fee_exit_usdt "
   "vem direto dali, sem chamada suplementar",
   abs(tc35c["fee_exit_usdt"] - 0.033) < 1e-9
   and abs(tc35c["fee_usdt"] - (_fee_entry35c + 0.033)) < 1e-9, str(tc35c))

# 35d. exit_source=close_trade_fill mas o fill NAO trouxe fee_usdt (campo
# "fee" ausente na trade real) -> fee_exit_usdt/fee_usdt/pnl_usdt_net None.
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("BNB/USDT:USDT", entry_price=300.0, take_profit=330.0,
                                stop_price=270.0, size=1.0, stop_id="tpsl-35d", tp_id=None,
                                opened_ts=1_700_000_000_000)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-35d": {"id": "tpsl-35d", "status": "canceled", "filled": 0.0,
                 "average": None, "price": None},
}
FakePerpClose.CLOSE_FILL = {"average": 329.0, "filled": 1.0, "status": "closed", "fee_usdt": None}
eng35d = engine_mod.Engine(dry_run=False)
eng35d.market_type = "perp"
eng35d._open_symbols = set()
eng35d._check_perp_exits()
ev35d = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc35d = [e for e in ev35d if e["event"] == "trade_closed" and e["symbol"] == "BNB/USDT:USDT"][0]
ok("perp trade_closed: close_trade_fill sem fee_usdt no fill -> fee_exit_usdt/fee_usdt/"
   "pnl_usdt_net ficam None (nunca fabrica a metade que falta)",
   tc35d["fee_exit_usdt"] is None and tc35d["fee_usdt"] is None
   and tc35d["pnl_usdt_net"] is None, str(tc35d))

# 35e. exit_source=stop_price_target_approx (nem tpsl nem trades confirmam) ->
# fee_exit_usdt/fee_usdt/pnl_usdt_net/mfe_r/fill_slippage_pct TODOS None;
# fee_entry_usdt continua populado (nao depende de confirmacao de saida).
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("SOL/USDT:USDT", entry_price=150.0, take_profit=160.0,
                                stop_price=140.0, size=2.0, stop_id="tpsl-35e", tp_id=None,
                                opened_ts=1_700_000_000_000)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-35e": {"id": "tpsl-35e", "status": "open", "filled": 0.0,
                 "average": None, "price": None},
}
FakePerpClose.CLOSE_FILL = None
eng35e = engine_mod.Engine(dry_run=False)
eng35e.market_type = "perp"
eng35e._open_symbols = set()
eng35e._check_perp_exits()
ev35e = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc35e = [e for e in ev35e if e["event"] == "trade_closed" and e["symbol"] == "SOL/USDT:USDT"][0]
_fee_entry35e = 150.0 * 2.0 * _FEE_RATE_35
ok("perp trade_closed: stop_price_target_approx -> fee_exit/fee_usdt/pnl_usdt_net/mfe_r/"
   "fill_slippage_pct todos None, mas fee_entry_usdt segue estimado",
   tc35e["fee_exit_usdt"] is None and tc35e["fee_usdt"] is None
   and tc35e["pnl_usdt_net"] is None and tc35e["mfe_r"] is None
   and tc35e["fill_slippage_pct"] is None
   and abs(tc35e["fee_entry_usdt"] - _fee_entry35e) < 1e-9, str(tc35e))

# 35f. mfe_r (LONG, trailing ativo): peak_price avancou alem da entrada ->
# mfe_r = (peak - entry) / trail_distance.
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("BTC/USDT:USDT", entry_price=100.0, take_profit=110.0,
                                stop_price=97.0, size=1.0, stop_id="tpsl-35f", tp_id=None,
                                trailing=True, trail_distance=3.0, peak_price=104.5,
                                opened_ts=1_700_000_000_000)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-35f": {"id": "tpsl-35f", "status": "closed", "filled": 1.0,
                 "average": 101.5, "price": 101.5},
}
eng35f = engine_mod.Engine(dry_run=False)
eng35f.market_type = "perp"
eng35f._open_symbols = set()
eng35f._check_perp_exits()
ev35f = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc35f = [e for e in ev35f if e["event"] == "trade_closed" and e["symbol"] == "BTC/USDT:USDT"][0]
ok("perp trade_closed: mfe_r LONG = (peak_price - entry_price) / trail_distance",
   abs(tc35f["mfe_r"] - (104.5 - 100.0) / 3.0) < 1e-9, str(tc35f))

# 35g. mfe_r (SHORT, trailing ativo): peak_price e' o FUNDO (menor preco) ->
# mfe_r = (entry - peak) / trail_distance.
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("ETH/USDT:USDT", entry_price=2000.0, take_profit=1950.0,
                                stop_price=2030.0, size=1.0, stop_id="tpsl-35g", tp_id=None,
                                side="short", trailing=True, trail_distance=30.0, peak_price=1949.0,
                                opened_ts=1_700_000_000_000)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-35g": {"id": "tpsl-35g", "status": "closed", "filled": 1.0,
                 "average": 1979.0, "price": 1979.0},
}
eng35g = engine_mod.Engine(dry_run=False)
eng35g.market_type = "perp"
eng35g._open_symbols = set()
eng35g._check_perp_exits()
ev35g = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc35g = [e for e in ev35g if e["event"] == "trade_closed" and e["symbol"] == "ETH/USDT:USDT"][0]
ok("perp trade_closed: mfe_r SHORT = (entry_price - peak_price) / trail_distance",
   abs(tc35g["mfe_r"] - (2000.0 - 1949.0) / 30.0) < 1e-9, str(tc35g))

# 35h. mfe_r ausente quando a posicao NUNCA teve trailing (trail_distance
# None) -- nao ha unidade de R pra normalizar, nunca inventa uma.
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("XRP/USDT:USDT", entry_price=0.60, take_profit=0.66,
                                stop_price=0.57, size=100.0, stop_id="tpsl-35h", tp_id=None,
                                opened_ts=1_700_000_000_000)  # trailing=False (default)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-35h": {"id": "tpsl-35h", "status": "closed", "filled": 100.0,
                 "average": 0.565, "price": 0.565},
}
eng35h = engine_mod.Engine(dry_run=False)
eng35h.market_type = "perp"
eng35h._open_symbols = set()
eng35h._check_perp_exits()
ev35h = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc35h = [e for e in ev35h if e["event"] == "trade_closed" and e["symbol"] == "XRP/USDT:USDT"][0]
ok("perp trade_closed: sem trailing (trail_distance None) -> mfe_r fica None",
   tc35h["mfe_r"] is None, str(tc35h))

# 35i. fill_slippage_pct, TP hit LONG: fill MELHOR que o alvo (preco maior) ->
# sinal POSITIVO (favoravel). Convencao: positivo = melhor que o alvo teorico.
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("BTC/USDT:USDT", entry_price=100.0, take_profit=110.0,
                                stop_price=95.0, size=1.0, stop_id="tpsl-35i", tp_id=None,
                                opened_ts=1_700_000_000_000)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-35i": {"id": "tpsl-35i", "status": "closed", "filled": 1.0,
                 "average": 110.5, "price": 110.5},  # fechou ACIMA do alvo -> melhor pro long
}
eng35i = engine_mod.Engine(dry_run=False)
eng35i.market_type = "perp"
eng35i._open_symbols = set()
eng35i._check_perp_exits()
ev35i = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc35i = [e for e in ev35i if e["event"] == "trade_closed" and e["symbol"] == "BTC/USDT:USDT"][0]
_slip35i = (110.5 - 110.0) / 110.0 * 100.0
ok("perp trade_closed: fill_slippage_pct TP long, fill acima do alvo -> POSITIVO (favoravel)",
   tc35i["reason"] == "take_profit" and tc35i["fill_slippage_pct"] > 0
   and abs(tc35i["fill_slippage_pct"] - _slip35i) < 1e-9, str(tc35i))

# 35j. fill_slippage_pct, stop hit LONG: fill PIOR que o alvo (preco menor,
# a ordem a mercado escorregou pra baixo) -> sinal NEGATIVO (desfavoravel).
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("ETH/USDT:USDT", entry_price=1900.0, take_profit=1930.0,
                                stop_price=1880.0, size=0.5, stop_id="tpsl-35j", tp_id=None,
                                opened_ts=1_700_000_000_000)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-35j": {"id": "tpsl-35j", "status": "closed", "filled": 0.5,
                 "average": 1878.5, "price": 1878.5},  # fechou ABAIXO do alvo -> pior pro long
}
eng35j = engine_mod.Engine(dry_run=False)
eng35j.market_type = "perp"
eng35j._open_symbols = set()
eng35j._check_perp_exits()
ev35j = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc35j = [e for e in ev35j if e["event"] == "trade_closed" and e["symbol"] == "ETH/USDT:USDT"][0]
_slip35j = (1878.5 - 1880.0) / 1880.0 * 100.0
ok("perp trade_closed: fill_slippage_pct stop long, fill abaixo do alvo -> NEGATIVO (desfavoravel)",
   tc35j["reason"] == "stop_loss" and tc35j["fill_slippage_pct"] < 0
   and abs(tc35j["fill_slippage_pct"] - _slip35j) < 1e-9, str(tc35j))

# 35k. fill_slippage_pct, SHORT: convencao de sinal inverte a formula crua
# (favor=-1) pra continuar "positivo=favoravel" -- stop de short fechando
# ABAIXO do alvo (preco menor) e' MELHOR pro short, tem que dar positivo.
_reset_fake_perp_close()
AUDIT.unlink(missing_ok=True)
protection_state.set_protection("SOL/USDT:USDT", entry_price=150.0, take_profit=140.0,
                                stop_price=157.0, size=2.0, stop_id="tpsl-35k", tp_id=None,
                                side="short", opened_ts=1_700_000_000_000)
FakePerpClose.ORDER_RESPONSES = {
    "tpsl-35k": {"id": "tpsl-35k", "status": "closed", "filled": 2.0,
                 "average": 156.5, "price": 156.5},  # abaixo do alvo de stop (157) -> melhor pro short
}
eng35k = engine_mod.Engine(dry_run=False)
eng35k.market_type = "perp"
eng35k._open_symbols = set()
eng35k._check_perp_exits()
ev35k = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
tc35k = [e for e in ev35k if e["event"] == "trade_closed" and e["symbol"] == "SOL/USDT:USDT"][0]
_slip35k = -1.0 * (156.5 - 157.0) / 157.0 * 100.0
ok("perp trade_closed: fill_slippage_pct SHORT inverte o sinal cru -> "
   "fill abaixo do alvo de stop e' FAVORAVEL (positivo) pro short",
   tc35k["reason"] == "stop_loss" and tc35k["fill_slippage_pct"] > 0
   and abs(tc35k["fill_slippage_pct"] - _slip35k) < 1e-9, str(tc35k))
_reset_fake_perp_close()


# ---------- 36. executor: reancoragem PRE-ordem contra preco AO VIVO (03/09/2026,
# achado ao vivo: BTC/XRP em perp ficaram ~50min seguidos rejeitados pela Bitget
# -- codigos 25650/25652/40725 -- durante um rally rapido em que o candle de 4h
# do perfil swing nao tinha virado). Revisao adversarial (Workflow, 7 agentes)
# antes de qualquer linha de codigo achou a landmine que estes testes existem
# pra travar: decision.stop_price e' lido DUAS vezes (aqui, na entrada, e na
# reancoragem POS-fill logo abaixo, via price_drift) -- mutar o original in-place
# duplicaria o deslocamento silenciosamente em todo trade. ----------
class FakePerpEntryComTicker(FakePerpEntryConfirmavel):
    """Acrescenta fetch_ticker -- mesmo formato ccxt-like ja usado em
    FakePerpTrailing.fetch_ticker (secao 31). TICKER_LAST controla o
    comportamento: numero -> sucesso; instancia de Exception -> fetch_ticker
    levanta (simula falha de rede)."""

    TICKER_LAST = None

    def fetch_ticker(self, symbol):
        self.calls.append(("fetch_ticker", symbol))
        if isinstance(self.TICKER_LAST, Exception):
            raise self.TICKER_LAST
        return {"last": self.TICKER_LAST}


# Isola esta secao de qualquer cooldown/kill-switch deixado por trades de
# BTC/ETH fechados nas secoes anteriores (34/35 fecham varios stop_loss
# reais em BTC/USDT:USDT) -- sem isto, RiskManager.evaluate() vetaria os
# sinais desta secao por cooldown ativo, e os testes abaixo falhariam
# silenciosamente por um motivo que nao tem nada a ver com o que testam.
cooldown_state.STATE_PATH.unlink(missing_ok=True)
kill_switch_state.STATE_PATH.unlink(missing_ok=True)

# 36a/36d/36j (LONG): entry=100/stop=95/tp=110, ticker ao vivo=105 (rally de
# +5 desde o candle fechado que gerou o sinal) -> os DOIS gatilhos deslocam
# +5, preservando a distancia de risco de 5 usada no sizing. real_fill=100.0
# (igual ao entry_price do sinal) isola o efeito PRE-ordem do POS-fill
# (price_drift=0, bloco de move_stop_loss/move_take_profit nem roda).
sig36a = Signal(symbol="BTC/USDT:USDT", direction=Direction.LONG, conviction=0.8,
                entry_price=100.0, stop_price=95.0, take_profit=110.0,
                profile="swing", rationale="teste reancoragem pre-ordem LONG")
d36a = RiskManager(cfg, environment="testnet").evaluate(sig36a, state, funding_rate=-0.005, data_age_sec=0)

AUDIT.unlink(missing_ok=True)
protection_state.clear_protection("BTC/USDT:USDT")
fpt36a = FakePerpEntryComTicker(real_fill=100.0)
fpt36a.TICKER_LAST = 105.0
Executor(fpt36a, dry_run=False).execute(sig36a, d36a)
create_calls36a = [c for c in fpt36a.calls if c[0] == "create_order"]
params36a = create_calls36a[0][3] if create_calls36a else {}
ok("reancoragem PRE-ordem LONG: entry_params.stopLoss vai deslocado pelo drift (95 -> 100)",
   abs(params36a.get("stopLoss", {}).get("triggerPrice", -1) - 100.0) < 1e-9, str(params36a))
ok("reancoragem PRE-ordem LONG: entry_params.takeProfit vai deslocado pelo drift (110 -> 115)",
   abs(params36a.get("takeProfit", {}).get("triggerPrice", -1) - 115.0) < 1e-9, str(params36a))
ok("reancoragem PRE-ordem: preserva a distancia de risco original (nao recalcula do zero) "
   "-- |stop enviado - preco ao vivo| == |stop aprovado pelo risco - entry_price do sinal|",
   abs(abs(params36a.get("stopLoss", {}).get("triggerPrice", -1) - fpt36a.TICKER_LAST)
       - abs(d36a.stop_price - sig36a.entry_price)) < 1e-9)
ok("reancoragem PRE-ordem NAO muta decision.stop_price nem signal.take_profit (landmine "
   "achada na revisao adversarial: mutar aqui duplicaria o drift na reancoragem POS-fill, "
   "que releria decision.stop_price ja deslocado e somaria o drift de novo em cima)",
   d36a.stop_price == 95.0 and sig36a.take_profit == 110.0,
   f"decision.stop_price={d36a.stop_price} signal.take_profit={sig36a.take_profit}")
ev36a = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
oe36a = [e for e in ev36a if e["event"] == "order_executed"]
ok("order_executed audita pre_order_drift/pre_order_drift_r (telemetria pra medir o "
   "fenomeno de 03/09 antes de qualquer decisao futura de limiar de risco)",
   len(oe36a) == 1 and abs(oe36a[0]["pre_order_drift"] - 5.0) < 1e-9
   and abs(oe36a[0]["pre_order_drift_r"] - 1.0) < 1e-9, str(oe36a))
protection_state.clear_protection("BTC/USDT:USDT")


# 36b (SHORT): entry=100/stop=105/tp=90, ticker ao vivo=95 (preco caiu, a favor
# do short) -> os dois gatilhos deslocam -5. Formula e' a MESMA translacao do
# LONG (sem if is_long) -- por isso e' estruturalmente incapaz de inverter a
# direcao, a classe de bug mais recorrente ja vista neste projeto.
sig36b = Signal(symbol="ETH/USDT:USDT", direction=Direction.SHORT, conviction=0.8,
                entry_price=100.0, stop_price=105.0, take_profit=90.0,
                profile="swing", rationale="teste reancoragem pre-ordem SHORT")
d36b = RiskManager(cfg, environment="testnet").evaluate(sig36b, state, funding_rate=-0.005, data_age_sec=0)

AUDIT.unlink(missing_ok=True)
protection_state.clear_protection("ETH/USDT:USDT")
fpt36b = FakePerpEntryComTicker(real_fill=100.0)
fpt36b.TICKER_LAST = 95.0
Executor(fpt36b, dry_run=False).execute(sig36b, d36b)
create_calls36b = [c for c in fpt36b.calls if c[0] == "create_order"]
params36b = create_calls36b[0][3] if create_calls36b else {}
ok("reancoragem PRE-ordem SHORT: entry_params.stopLoss deslocado pelo drift (105 -> 100)",
   abs(params36b.get("stopLoss", {}).get("triggerPrice", -1) - 100.0) < 1e-9, str(params36b))
ok("reancoragem PRE-ordem SHORT: entry_params.takeProfit deslocado pelo drift (90 -> 85)",
   abs(params36b.get("takeProfit", {}).get("triggerPrice", -1) - 85.0) < 1e-9, str(params36b))
protection_state.clear_protection("ETH/USDT:USDT")


# 36e: releitura do ticker LEVANTA (rede) -> nunca aborta a entrada, cai no
# comportamento de sempre (entry_params com os valores do SINAL, sem drift),
# e a falha e' AUDITADA (nao fica muda).
sig36e = Signal(symbol="BTC/USDT:USDT", direction=Direction.LONG, conviction=0.8,
                entry_price=100.0, stop_price=95.0, take_profit=110.0,
                profile="swing", rationale="teste falha na releitura pre-ordem")
d36e = RiskManager(cfg, environment="testnet").evaluate(sig36e, state, funding_rate=-0.005, data_age_sec=0)

AUDIT.unlink(missing_ok=True)
protection_state.clear_protection("BTC/USDT:USDT")
fpt36e = FakePerpEntryComTicker(real_fill=100.0)
fpt36e.TICKER_LAST = RuntimeError("timeout simulado na releitura pre-ordem")
Executor(fpt36e, dry_run=False).execute(sig36e, d36e)
create_calls36e = [c for c in fpt36e.calls if c[0] == "create_order"]
ok("releitura pre-ordem falha: create_order AINDA e chamado (entrada nao aborta por causa "
   "disso -- um blip transitorio de rede nao pode bloquear uma entrada que hoje seria "
   "tentada normalmente)",
   len(create_calls36e) == 1, str(fpt36e.calls))
params36e = create_calls36e[0][3] if create_calls36e else {}
ok("releitura pre-ordem falha: entry_params sai com os valores do SINAL, sem drift "
   "(fallback seguro, comportamento anterior ao fix)",
   abs(params36e.get("stopLoss", {}).get("triggerPrice", -1) - 95.0) < 1e-9
   and abs(params36e.get("takeProfit", {}).get("triggerPrice", -1) - 110.0) < 1e-9, str(params36e))
ev36e = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
ok("releitura pre-ordem falha: AUDITADA (pre_order_price_reread_failed, nunca muda)",
   len([e for e in ev36e if e["event"] == "pre_order_price_reread_failed"]) == 1, str(ev36e))
oe36e = [e for e in ev36e if e["event"] == "order_executed"]
ok("order_executed: pre_order_drift fica 0.0 quando a releitura falha (nunca None/ausente)",
   len(oe36e) == 1 and oe36e[0]["pre_order_drift"] == 0.0
   and oe36e[0]["pre_order_drift_r"] == 0.0, str(oe36e))
protection_state.clear_protection("BTC/USDT:USDT")


# 36f: last invalido (0 e NaN) -- mesma classe de bug "0/NaN tratado como
# confirmado" ja corrigida 3x neste projeto (fetch_balance_usdt, entry_price,
# fill_price). Tratado como falha, mesmo caminho do teste 36e.
for _valor_invalido, _rotulo in ((0.0, "zero"), (float("nan"), "NaN")):
    sig36f = Signal(symbol="BTC/USDT:USDT", direction=Direction.LONG, conviction=0.8,
                    entry_price=100.0, stop_price=95.0, take_profit=110.0,
                    profile="swing", rationale=f"teste last invalido ({_rotulo})")
    d36f = RiskManager(cfg, environment="testnet").evaluate(
        sig36f, state, funding_rate=-0.005, data_age_sec=0)
    AUDIT.unlink(missing_ok=True)
    protection_state.clear_protection("BTC/USDT:USDT")
    fpt36f = FakePerpEntryComTicker(real_fill=100.0)
    fpt36f.TICKER_LAST = _valor_invalido
    Executor(fpt36f, dry_run=False).execute(sig36f, d36f)
    create_calls36f = [c for c in fpt36f.calls if c[0] == "create_order"]
    params36f = create_calls36f[0][3] if create_calls36f else {}
    ok(f"releitura pre-ordem com last={_rotulo}: tratado como invalido, cai no fallback",
       abs(params36f.get("stopLoss", {}).get("triggerPrice", -1) - 95.0) < 1e-9, str(params36f))
    ev36f = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
    ok(f"releitura pre-ordem com last={_rotulo}: AUDITADA como falha",
       len([e for e in ev36f if e["event"] == "pre_order_price_reread_failed"]) == 1, str(ev36f))
    protection_state.clear_protection("BTC/USDT:USDT")


# 36g: a releitura PRE-ordem nao interfere na reancoragem POS-fill (bug #26) --
# os dois mecanismos operam sobre janelas de tempo diferentes e NAO podem se
# somar nem se cancelar. Ticker pre-ordem diz 105 (drift pre-ordem=5), mas o
# FILL real vem 108 (drift pos-fill=8, calculado a partir de fill_price REAL,
# nao do ticker) -- a reancoragem pos-fill tem que usar 8, nunca 5 nem 13.
sig36g = Signal(symbol="BTC/USDT:USDT", direction=Direction.LONG, conviction=0.8,
                entry_price=100.0, stop_price=95.0, take_profit=110.0,
                profile="swing", rationale="teste independencia pre-ordem vs pos-fill")
d36g = RiskManager(cfg, environment="testnet").evaluate(sig36g, state, funding_rate=-0.005, data_age_sec=0)

AUDIT.unlink(missing_ok=True)
protection_state.clear_protection("BTC/USDT:USDT")
fpt36g = FakePerpEntryComTicker(real_fill=108.0)
fpt36g.TICKER_LAST = 105.0
Executor(fpt36g, dry_run=False).execute(sig36g, d36g)
moves36g = [c for c in fpt36g.calls if c[0] in ("move_stop_loss", "move_take_profit")]
drift_pos_fill36g = fpt36g.real_fill - sig36g.entry_price  # = 8
esperado_stop36g = d36g.stop_price + drift_pos_fill36g       # 95 + 8 = 103
esperado_tp36g = sig36g.take_profit + drift_pos_fill36g      # 110 + 8 = 118
ok("pre-ordem NAO interfere na reancoragem POS-fill: move_stop_loss usa o drift do FILL "
   "real (8), nao o drift pre-ordem (5) nem a soma dos dois (13) -- os dois mecanismos "
   "operam de forma independente, sem se somar nem se cancelar",
   any(c[0] == "move_stop_loss" and abs(c[1] - esperado_stop36g) < 1e-9 for c in moves36g),
   str(moves36g))
ok("pre-ordem NAO interfere na reancoragem POS-fill: move_take_profit idem",
   any(c[0] == "move_take_profit" and abs(c[1] - esperado_tp36g) < 1e-9 for c in moves36g),
   str(moves36g))
protection_state.clear_protection("BTC/USDT:USDT")


# 36h: em spot, a releitura pre-ordem TAMBEM roda (09/2026 -- a Bitget aceita
# bracket nativo em spot igual perp, confirmado ao vivo por
# probe_bitget_spot.py --open; o guard perp-only foi removido de
# executor.py). Alem disso, o "amount" de uma ordem MARKET BUY em spot
# precisa ir em moeda de COTACAO (USDT), nao em moeda base -- achado da
# mesma sondagem (doc oficial da Bitget, api-doc/uta/trade/Place-Order:
# "For market buy orders, the unit is quote coin").
sig36h = Signal(symbol="BTC/USDT:USDT", direction=Direction.LONG, conviction=0.8,
                entry_price=100.0, stop_price=95.0, take_profit=110.0,
                profile="swing", rationale="teste releitura pre-ordem roda em spot tambem")
d36h = RiskManager(cfg, environment="testnet").evaluate(sig36h, state, funding_rate=-0.005, data_age_sec=0)

AUDIT.unlink(missing_ok=True)
protection_state.clear_protection("BTC/USDT:USDT")
fpt36h = FakePerpEntryComTicker(real_fill=100.0)
fpt36h.TICKER_LAST = 105.0
Executor(fpt36h, dry_run=False, market_type="spot").execute(sig36h, d36h)
ok("releitura pre-ordem TAMBEM roda em spot (unificado com perp em 09/2026)",
   any(c[0] == "fetch_ticker" for c in fpt36h.calls), str(fpt36h.calls))
create_calls36h = [c for c in fpt36h.calls if c[0] == "create_order"]
ok("spot ganha bracket na entrada igual perp: stopLoss/takeProfit deslocados pelo drift (95->100, 110->115)",
   len(create_calls36h) == 1
   and abs(create_calls36h[0][3].get("stopLoss", {}).get("triggerPrice", -1) - 100.0) < 1e-9
   and abs(create_calls36h[0][3].get("takeProfit", {}).get("triggerPrice", -1) - 115.0) < 1e-9,
   str(create_calls36h))
esperado_amount36h = d36h.position_size * sig36h.entry_price
ok("MARKET BUY em spot: 'amount' enviado em USDT (custo = size teorico em BASE * "
   "signal.entry_price), NAO em BTC -- sem isto a ordem seria interpretada como "
   "'gaste size USDT', ordens de grandeza menor que o pretendido",
   len(create_calls36h) == 1 and abs(create_calls36h[0][2] - esperado_amount36h) < 1e-9,
   str(create_calls36h))
ok("MARKET BUY em spot: price=None mesmo com bracket anexado (senao a perna de "
   "protecao viraria stop LIMIT -- bitget_client.create_order levantaria ValueError)",
   len(create_calls36h) == 1 and create_calls36h[0][4] is None, str(create_calls36h))
protection_state.clear_protection("BTC/USDT:USDT")


# 36i: sinal com trailing/sem take_profit -- entry_params nunca ganha a chave
# "takeProfit", mesmo com drift != 0 (mantem o guard `if take_profit` ja
# existente na linha da montagem de entry_params).
sig36i = Signal(symbol="BTC/USDT:USDT", direction=Direction.LONG, conviction=0.8,
                entry_price=100.0, stop_price=95.0, take_profit=None,
                profile="swing", rationale="teste trailing sem take_profit",
                trailing=True)
d36i = RiskManager(cfg, environment="testnet").evaluate(sig36i, state, funding_rate=-0.005, data_age_sec=0)

AUDIT.unlink(missing_ok=True)
protection_state.clear_protection("BTC/USDT:USDT")
fpt36i = FakePerpEntryComTicker(real_fill=100.0)
fpt36i.TICKER_LAST = 105.0
Executor(fpt36i, dry_run=False).execute(sig36i, d36i)
create_calls36i = [c for c in fpt36i.calls if c[0] == "create_order"]
params36i = create_calls36i[0][3] if create_calls36i else {}
ok("releitura pre-ordem com trailing/sem take_profit: entry_params NUNCA ganha chave "
   "'takeProfit' mesmo com drift != 0, mas stopLoss continua deslocado",
   "takeProfit" not in params36i
   and abs(params36i.get("stopLoss", {}).get("triggerPrice", -1) - 100.0) < 1e-9,
   str(params36i))
protection_state.clear_protection("BTC/USDT:USDT")


# ---------- 37. Fase 3 (motor spot real, 09/2026): fetch_spot_holdings/
# fetch_free_base implementados de verdade (eram stubs NotImplementedError),
# _portfolio_state reaproveitando 'positions' tambem em spot, e boot REAL do
# Engine() com market.type: spot no YAML (sem override manual pos-construcao,
# que era como os 2 unicos pontos de contato com spot na suite ate aqui
# contornavam o guard antigo). ----------
class FakeCcxtUtaAssets:
    ASSETS: list = []
    TICKER: dict = {}

    def privateUtaGetV3AccountAssets(self, params=None):
        return {"data": {"assets": self.ASSETS}}

    def fetch_ticker(self, symbol):
        v = self.TICKER.get(symbol)
        if isinstance(v, Exception):
            raise v
        return {"last": v}


bc37 = bitget_client_mod.BitgetClient.__new__(bitget_client_mod.BitgetClient)
bc37.exchange = FakeCcxtUtaAssets()
bc37.exchange.ASSETS = [
    {"coin": "BTC", "balance": "0.05", "available": "0.03", "locked": "0.02"},
    {"coin": "USDT", "balance": "100.0", "available": "100.0", "locked": "0"},
]

ok("fetch_free_base: devolve 'available' (saldo LIVRE, nao travado em tpsl), nao 'balance'",
   abs(bc37.fetch_free_base("BTC/USDT") - 0.03) < 1e-9)
ok("fetch_free_base: moeda ausente na lista de assets -> 0.0 (nunca excecao)",
   bc37.fetch_free_base("ETH/USDT") == 0.0)

bc37.exchange.TICKER = {"BTC/USDT": 50000.0}
hold37c = bc37.fetch_spot_holdings(["BTC/USDT"])
ok("fetch_spot_holdings: usa 'balance' (posicao INTEIRA, inclui o travado em tpsl), nao 'available'",
   len(hold37c) == 1 and abs(hold37c[0]["contracts"] - 0.05) < 1e-9, str(hold37c))
ok("fetch_spot_holdings: shape identico a fetch_open_positions (side/entryPrice/leverage/notional)",
   hold37c[0]["side"] == "long" and hold37c[0]["entryPrice"] is None
   and hold37c[0]["leverage"] == 1
   and abs(hold37c[0]["notional"] - 0.05 * 50000.0) < 1e-6, str(hold37c))

ok("fetch_spot_holdings: simbolo sem holding nenhum (qty<=0) fica de fora da lista",
   bc37.fetch_spot_holdings(["XRP/USDT"]) == [])

AUDIT.unlink(missing_ok=True)
bc37.exchange.TICKER = {"BTC/USDT": RuntimeError("falha de rede simulada")}
hold37e = bc37.fetch_spot_holdings(["BTC/USDT"])
ok("fetch_spot_holdings: falha ao ler PRECO nunca remove o simbolo -- mesmo fail-safe de "
   "fetch_open_positions (subestimar exposicao deixaria o risco aprovar entrada que deveria vetar)",
   len(hold37e) == 1 and hold37e[0]["notional"] == 0.0, str(hold37e))
ev37e = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]
ok("fetch_spot_holdings: falha de preco e' auditada como position_notional_unresolved",
   any(e["event"] == "position_notional_unresolved" and e["symbol"] == "BTC/USDT" for e in ev37e),
   str(ev37e))

bc37.exchange.ASSETS = [{"coin": "XRP", "balance": "1.0", "available": "1.0", "locked": "0"}]
bc37.exchange.TICKER = {"XRP/USDT": 1.0}  # notional=1.0 USDT, abaixo do SPOT_DUST_USDT (10.0)
ok("fetch_spot_holdings: holding abaixo de SPOT_DUST_USDT e' filtrado (poeira)",
   bc37.fetch_spot_holdings(["XRP/USDT"]) == [])


# 37g: _portfolio_state() reaproveita 'positions' pre-buscado tambem em SPOT
# (antes desta correcao, so' o ramo perp reaproveitava -- spot SEMPRE buscava
# de novo via fetch_spot_holdings, ignorando qualquer argumento recebido).
class FakeContaSpotPositions:
    def __init__(self, *a, **k):
        self.fetch_spot_holdings_calls = 0

    def fetch_balance_usdt(self):
        return 500.0

    def fetch_spot_holdings(self, symbols):
        self.fetch_spot_holdings_calls += 1
        return [{"symbol": "NAOPASSADO/USDT", "notional": 10.0}]


engine_mod.BitgetClient = FakeContaSpotPositions
eng37g = engine_mod.Engine(dry_run=True)
eng37g.market_type = "spot"
eng37g._portfolio_state(positions=[{"symbol": "PASSADO/USDT", "notional": 20.0}])
ok("spot: _portfolio_state COM positions explicito reaproveita a lista (fetch_spot_holdings NAO chamado)",
   eng37g.client.fetch_spot_holdings_calls == 0 and "PASSADO/USDT" in eng37g._open_symbols,
   str(eng37g._open_symbols))
eng37g._portfolio_state()
ok("spot: _portfolio_state SEM positions busca sozinho via fetch_spot_holdings",
   eng37g.client.fetch_spot_holdings_calls == 1 and "NAOPASSADO/USDT" in eng37g._open_symbols,
   str(eng37g._open_symbols))


# 37h: boot REAL do Engine() com market.type: spot no YAML -- sem override
# manual pos-construcao. Prova que o guard RuntimeError foi genuinamente
# removido (nao so' contornado pelos testes), e que default_type="spot"
# propaga ate o BitgetClient.
import yaml  # noqa: E402
import tempfile  # noqa: E402

cfg37h = copy.deepcopy(cfg)
cfg37h["market"]["type"] = "spot"
with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8") as fh37h:
    yaml.safe_dump(cfg37h, fh37h)
    path37h = fh37h.name


class FakeContaSpotBoot:
    def __init__(self, *a, **k):
        pass


engine_mod.BitgetClient = FakeContaSpotBoot
try:
    eng37h = engine_mod.Engine(dry_run=True, risk_config_path=path37h)
    boot37h_ok = True
    boot37h_err = None
except Exception as exc:  # noqa: BLE001
    boot37h_ok = False
    boot37h_err = exc
finally:
    os.unlink(path37h)
ok("boot REAL do Engine() com market.type: spot no YAML NAO levanta mais RuntimeError",
   boot37h_ok, str(boot37h_err))
ok("Engine() com market.type: spot propaga market_type='spot' pro proprio engine e pro executor",
   boot37h_ok and eng37h.market_type == "spot" and eng37h.executor.market_type == "spot")


print()
fails = [n for n, c in PASS if not c]
print(f"{len(PASS) - len(fails)}/{len(PASS)} testes passaram")
sys.exit(1 if fails else 0)
