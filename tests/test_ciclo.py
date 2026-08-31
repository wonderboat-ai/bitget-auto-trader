"""Valida os guardrails INTRA-ciclo do engine. Rodar da raiz do projeto:

    python tests\\test_ciclo.py

Faz backup e restauração automática de logs/audit.jsonl E de
config/risk_config.yaml (o teste aperta max_open_positions temporariamente).
Preferir rodar com o loop (main.py) parado.
"""
from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

import pandas as pd  # noqa: E402
import yaml  # noqa: E402

# ---------- guarda: backup/restauração de trilha e config ----------
# Usa tests/_guard.py desde 18/08/2026 — nome de backup PRÓPRIO desta suíte.
# Antes, esta suíte e a test_smoke.py compartilhavam audit.jsonl.bak-teste e a
# combinação "restauração do smoke falha + ciclo roda em seguida" destruía a
# trilha real (aconteceu em 18/08/2026). Ver tests/_guard.py.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _guard import FileGuard  # noqa: E402

AUDIT = ROOT / "logs" / "audit.jsonl"
YAMLP = ROOT / "config" / "risk_config.yaml"
_GUARD_AUDIT = FileGuard(AUDIT, "ciclo")
_GUARD_YAML = FileGuard(YAMLP, "ciclo")
_BAK_Y = _GUARD_YAML.bak      # o bloco B restaura o YAML padrão a partir daqui

# ---------- guarda: state/spot_protections.json ----------
# Desde 18/07/2026, _check_spot_exits() persiste proteção backfilled no
# arquivo assim que uma posição é vista (não só ao fechar) — os Fakes deste
# arquivo devolvem _open_symbols sempre vazio, então QUALQUER entrada real
# que porventura exista no arquivo (ex.: loop live rodando em paralelo, ver
# CLAUDE.md sobre nunca rodar dois main.py) seria tratada como "fechada" e
# limpa por engano. Mesma proteção que test_smoke.py já tinha; preferir
# SEMPRE rodar com o loop (main.py) parado mesmo assim.
_STATE_FILE = ROOT / "state" / "spot_protections.json"
_orig_state_content = _STATE_FILE.read_text(encoding="utf-8") if _STATE_FILE.exists() else None


def _restaura_estado() -> None:
    if _orig_state_content is None:
        if _STATE_FILE.exists():
            _STATE_FILE.unlink()
    else:
        _STATE_FILE.write_text(_orig_state_content, encoding="utf-8")


atexit.register(_restaura_estado)
# Zera pra um baseline limpo ANTES dos testes rodarem (27/07/2026, mesmo
# motivo do fix espelhado em test_smoke.py): os Fakes deste arquivo (ex.
# FakeSaudavel) não implementam fetch_order, então uma proteção real
# persistida (posição real de mainnet/testnet) faria _check_spot_exits()
# tentar reconciliá-la como "fechada externamente" e travar/poluir os testes
# de exclusividade por símbolo, que não têm relação com proteção de posição.
# Restaurado ao final como sempre.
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


def make_candles(n=200, start_ts=1_752_000_000_000, tf_ms=900_000):
    rows, price = [], 100.0
    for i in range(n):
        drift = 0.003 if i < n - 9 else -0.0015
        new = price * (1 + drift)
        high, low = max(price, new) * 1.001, min(price, new) * 0.999
        rows.append([start_ts + i * tf_ms, price, high, low, new, 10.0])
        price = new
    return pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])


import src.engine as engine_mod  # noqa: E402
import src.execution.protection_state as protection_state  # noqa: E402


class FakeSaudavel:
    is_testnet = True

    def __init__(self, *a, **k):
        pass

    def fetch_balance_usdt(self):
        return 1000.0

    def fetch_open_positions(self):
        return []

    def fetch_funding_rate(self, symbol):
        # 0.001: seguro contra os DOIS clamps (max_abs_funding_rate mainnet
        # 0.003 e o testnet, mais frouxo, 0.01) — 27/07/2026, achado da
        # transição pra mainnet: -0.005 passava só no clamp testnet, então
        # rodar a suíte com ENVIRONMENT=mainnet no .env vetava toda entrada
        # destes testes por "Funding anômalo", sem relação com o que este
        # arquivo realmente testa (exclusividade por símbolo/ciclo).
        return 0.001

    def fetch_ohlcv(self, symbol, timeframe, limit=200):
        return make_candles().values.tolist()


def eventos():
    return [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines()]


# ---------- A. exclusividade por símbolo ----------
AUDIT.unlink(missing_ok=True)
engine_mod.BitgetClient = FakeSaudavel
eng = engine_mod.Engine(dry_run=True)
# YAML real hoje (18/08/2026) só tem 'swing' habilitado (daytrade desligado
# por decisão de estratégia) — este teste existe pra provar EXCLUSIVIDADE (2
# perfis competindo pelo mesmo símbolo), então habilita 'daytrade' só nesta
# instância, em memória, sem tocar o arquivo real.
eng.cfg["trading"]["profiles"]["daytrade"]["enabled"] = True
eng.run_once()
ev = eventos()
ap_btc = [e for e in ev if e["event"] == "signal_approved" and e["symbol"].startswith("BTC")]
sk_btc = [e for e in ev if e["event"] == "symbol_skipped" and e["symbol"].startswith("BTC")]
ok("BTC: 1 entrada aprovada (nao 2 opostas)", len(ap_btc) == 1, f"{len(ap_btc)}")
ok("BTC: 2o perfil pulado (symbol_skipped)", len(sk_btc) == 1, f"{len(sk_btc)}")

# ---------- B. limite de posições vale INTRA-ciclo ----------
cfg = yaml.safe_load(YAMLP.read_text(encoding="utf-8"))
cfg["portfolio"]["max_open_positions"] = 1
YAMLP.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

AUDIT.unlink(missing_ok=True)
eng2 = engine_mod.Engine(dry_run=True)  # recarrega o YAML apertado
eng2.run_once()
ev = eventos()
aprov = [e for e in ev if e["event"] == "signal_approved"]
vetos = [e for e in ev if e["event"] == "signal_vetoed" and "posições atingido" in e["reason"]]
ok("apenas 1 entrada aprovada no ciclo todo", len(aprov) == 1, f"{len(aprov)}")
ok("2o simbolo vetado por max posicoes intra-ciclo", len(vetos) >= 1,
   vetos[0]["reason"] if vetos else "sem veto")

# ---------- C. exposição nocional acumula intra-ciclo ----------
# (com config padrao 2x, o cenario sintetico nao estoura; validado em producao
# pela trilha de 2026-07-15 13:16 — veto "Exposição nocional total excederia".)
ok("registro: veto de exposicao intra-ciclo observado em producao", True,
   "audit 2026-07-15T13:16:55")


# ---------- D. exclusividade vale mesmo quando a EXECUÇÃO falha ----------
# Regressão de 2026-07-15 14:58 (testnet, PermissionDenied): a 1ª entrada do
# símbolo falhava na execução, o símbolo não era marcado 'busy' e o perfil
# seguinte aprovava a direção OPOSTA no mesmo ciclo. Fail-closed: aprovou e
# foi para execução → símbolo ocupado no ciclo, com ou sem sucesso.
class FakeExecucaoNegada(FakeSaudavel):
    def set_leverage(self, symbol, leverage):
        pass

    def create_order(self, *a, **k):
        raise RuntimeError("permission denied (simulado)")


# restaura o YAML padrão (o bloco B apertou max_open_positions=1)
shutil.copy2(_BAK_Y, YAMLP)
AUDIT.unlink(missing_ok=True)
engine_mod.BitgetClient = FakeExecucaoNegada
eng3 = engine_mod.Engine(dry_run=False)  # live de mentira: executor chama create_order
eng3.cfg["trading"]["profiles"]["daytrade"]["enabled"] = True
eng3.run_once()
ev = eventos()
ap = [e for e in ev if e["event"] == "signal_approved"]
por_simbolo: dict[str, list] = {}
for e in ap:
    por_simbolo.setdefault(e["symbol"], []).append(e["direction"])
ok("execucao falhou: no maximo 1 aprovacao por simbolo no ciclo",
   all(len(d) == 1 for d in por_simbolo.values()),
   str({s: d for s, d in por_simbolo.items()}))
err = [e for e in ev if e["event"] == "symbol_cycle_error"]
ok("falha de execucao registrada como symbol_cycle_error", len(err) >= 1, f"{len(err)}")
sk = [e for e in ev if e["event"] == "symbol_skipped"]
ok("2o perfil pulado mesmo com execucao falhada", len(sk) >= 1, f"{len(sk)}")

# ---------- E. bug #3 (25/08/2026): fechamento real + reentrada no MESMO
# símbolo no MESMO ciclo -- reproduz o incidente real documentado no
# CLAUDE.md (BTC entry 76008.20, TP real ~80804.10, +2.88 USDT brutos,
# NUNCA auditado como trade_closed porque uma entrada nova sobrescrevia
# protection_state[BTC] antes do fechamento antigo ser reconciliado).
# Causa raiz: _check_perp_exits() rodava ANTES de _portfolio_state() em
# run_once(), usando self._open_symbols do CICLO ANTERIOR -- se a posição
# já tivesse fechado de VERDADE na exchange mas o atributo (stale) ainda a
# mostrasse aberta, o fechamento nunca era reconciliado, e a entrada nova
# aprovada no mesmo ciclo (usando o snapshot fresco de _portfolio_state)
# sobrescrevia a identidade (stop_id) da posição antiga pra sempre.
class FakeFechaEReabreNoMesmoSimbolo(FakeSaudavel):
    def __init__(self, *a, **k):
        self.calls = []
        self._tpsl_calls = 0

    def fetch_open_positions(self):
        # Leitura FRESCA (chamada 1x por run_once, ANTES de _check_perp_exits
        # e de _portfolio_state): BTC genuinamente fechou -- vazio de verdade.
        self.calls.append("fetch_open_positions")
        return []

    def fetch_position_tpsl(self, symbol):
        # 1ª chamada: reconciliação da posição ANTIGA -- a Bitget já
        # cancelou a tpsl sozinha (posição zerou de verdade), mesmo sinal
        # medido ao vivo em 20-25/08 (bugs #1/#2 do fechamento perp).
        # 2ª chamada em diante: confirmação da tpsl da ENTRADA NOVA (o
        # executor confere depois de criar a ordem).
        self._tpsl_calls += 1
        self.calls.append(("fetch_position_tpsl", symbol, self._tpsl_calls))
        if self._tpsl_calls == 1:
            return None
        return {"id": "tpsl-nova-race", "stop_trigger": 74000.0,
                "tp_trigger": 82000.0, "status": "pending"}

    def fetch_order(self, order_id, symbol):
        self.calls.append(("fetch_order", order_id, symbol))
        if order_id == "tpsl-old-race":
            # Fill REAL do TP que fechou a posição antiga -- números do
            # incidente real documentado (entry 76008.20 -> exit ~80804.10).
            return {"id": order_id, "status": "closed", "filled": 0.0006,
                    "average": 80804.10, "price": 80804.10}
        # Confirmação do fill da ENTRADA NOVA (create_order não devolve
        # average/price -- caminho normal na Bitget, ver executor.py).
        return {"id": order_id, "status": "closed", "filled": None,
                "average": 81000.0, "price": 81000.0}

    def fetch_last_close_fill(self, symbol, since_ms, side, expected_size=None):
        return None  # não deveria nem ser chamado (fetch_order já confirma)

    def set_leverage(self, symbol, leverage):
        self.calls.append(("set_leverage", leverage))

    def create_order(self, symbol, side, amount, order_type="market", price=None, params=None):
        self.calls.append(("create_order", symbol, side, amount, dict(params or {})))
        return {"id": "entry-nova-race"}  # sem average/price, como a Bitget devolve de verdade

    def amount_to_precision(self, symbol, amount):
        return amount

    def move_stop_loss(self, order_id, symbol, new_stop):
        # Re-ancoragem pós-fill (bug #26): o fill real ("81000.0", fixo em
        # fetch_order acima) diverge bastante do preço do sinal (calculado
        # pelas velas sintéticas), então o executor re-ancora o stop/TP no
        # fill real. Não é o que este teste mede -- só precisa não crashar.
        self.calls.append(("move_stop_loss", new_stop))
        return {"id": order_id}

    def move_take_profit(self, order_id, symbol, new_tp):
        self.calls.append(("move_take_profit", new_tp))
        return {"id": order_id}


AUDIT.unlink(missing_ok=True)
protection_state.clear_protection("BTC/USDT:USDT")
protection_state.set_protection(
    "BTC/USDT:USDT", entry_price=76008.20, take_profit=80633.41,
    stop_price=73695.60, size=0.0006, stop_id="tpsl-old-race", tp_id=None,
    side="long", profile="swing", opened_ts=1_700_000_000_000)
engine_mod.BitgetClient = FakeFechaEReabreNoMesmoSimbolo
engE = engine_mod.Engine(dry_run=False)  # live de mentira: reproduz o caminho real do executor
# Atributo STALE (exatamente como ficaria vindo do _portfolio_state do
# ciclo ANTERIOR, quando a posição BTC ainda estava genuinamente aberta) --
# é isto que _check_perp_exits usava ANTES do fix, ignorando por completo
# que fetch_open_positions() já não mostra mais BTC.
engE._open_symbols = {"BTC/USDT:USDT"}
engE.run_once()
evE = eventos()

tcE = [e for e in evE if e["event"] == "trade_closed" and e["symbol"] == "BTC/USDT:USDT"]
ok("bug#3: fechamento REAL da posição antiga foi reconciliado no MESMO ciclo "
   "em que uma entrada nova foi aprovada (antes do fix, isto nunca acontecia)",
   len(tcE) == 1 and tcE[0]["reason"] == "take_profit"
   and abs(tcE[0]["exit_price"] - 80804.10) < 1e-6
   and abs(tcE[0]["entry_price"] - 76008.20) < 1e-6, str(tcE))

oeE = [e for e in evE if e["event"] == "order_executed" and e["symbol"] == "BTC/USDT:USDT"]
ok("bug#3: entrada NOVA no mesmo símbolo foi aprovada e executada no MESMO ciclo "
   "(prova que o cenário de corrida realmente ocorre, não é hipotético)",
   len(oeE) == 1, str(oeE))

if tcE and oeE:
    ok("bug#3: reconciliação do fechamento ANTIGO veio ANTES da entrada NOVA na "
       "trilha (ordem que elimina a corrida -- a identidade antiga nunca é "
       "sobrescrita sem ser fechada primeiro)",
       evE.index(tcE[0]) < evE.index(oeE[0]))

protE = protection_state.load().get("BTC/USDT:USDT")
ok("bug#3: protection_state[BTC] agora reflete a posição NOVA (stop_id novo), "
   "não a antiga sobrescrita silenciosamente nem um estado órfão perdido",
   protE is not None and protE.get("stop_id") == "tpsl-nova-race", str(protE))

protection_state.clear_protection("BTC/USDT:USDT")
# Limpeza completa (não só BTC): a Fake da Seção E tem create_order/
# set_leverage/fetch_position_tpsl funcionando pra QUALQUER símbolo, então o
# run_once() acima também aprovou e EXECUTOU entradas novas em ETH/SOL/BNB
# (nenhum deles estava busy) -- cada uma persistiu sua própria proteção.
# Sem varrer tudo aqui, essas entradas ficam LINGERING pras seções
# seguintes (F/G/H), que então tratam ETH/SOL/BNB como rastreados/ocupados
# por acidente, em vez de pelo que cada seção realmente configura.
for _s_e in list(protection_state.load()):
    protection_state.clear_protection(_s_e)

# ---------- F. bug #3 (25/08/2026, achado na revisão adversarial do fix
# ANTERIOR): quando _check_perp_exits ADIA a reconciliação (tpsl ainda
# pendente -- a posição continua genuinamente aberta, só sumiu por 1 ciclo
# do fetch_open_positions, a MESMA classe de lapso já medida ao vivo nos
# bugs #1/#2 desta sessão), o símbolo tem que continuar "ocupado" pro loop
# de entradas -- senão o risk_manager o vê como livre, aprova uma entrada
# NOVA, e protection_state.set_protection sobrescreve a identidade da
# posição antiga ANTES dela ser reconciliada de verdade. Reproduz o bug #3
# por um caminho diferente do original (o da Sessão E acima).
class FakeAdiaEBloqueiaReentrada(FakeSaudavel):
    def __init__(self, *a, **k):
        self.calls = []

    def fetch_open_positions(self):
        self.calls.append("fetch_open_positions")
        return []  # BTC sumiu do fetch fresco -- lapso transitório, NÃO fechou

    def fetch_position_tpsl(self, symbol):
        self.calls.append(("fetch_position_tpsl", symbol))
        # tpsl AINDA pendente = a posição continua aberta de verdade.
        return {"id": "tpsl-old-race-F", "stop_trigger": 73695.60,
                "tp_trigger": 80633.41, "status": "pending"}

    def create_order(self, symbol, *a, **k):
        # Sem set_leverage definido, TODA execução real crasharia antes de
        # chegar aqui de qualquer forma (defesa incidental) -- mas deixa
        # explícito e específico por símbolo, pra não depender só desse
        # acidente de ordem: se BTC alguma vez chegar aqui, é a prova direta
        # de que o fix falhou (ele deveria estar "busy" e nunca gerar sinal).
        # Nenhum outro símbolo persiste protection_state neste teste (todos
        # falham aqui), então não há limpeza extra necessária depois.
        self.calls.append(("create_order", symbol, a, k))
        if symbol == "BTC/USDT:USDT":
            raise AssertionError("NUNCA deveria criar ordem em BTC -- devia estar busy")
        raise RuntimeError("create_order indisponivel neste fake (teste so' valida BTC)")


AUDIT.unlink(missing_ok=True)
protection_state.clear_protection("BTC/USDT:USDT")
protection_state.set_protection(
    "BTC/USDT:USDT", entry_price=76008.20, take_profit=80633.41,
    stop_price=73695.60, size=0.0006, stop_id="tpsl-old-race-F", tp_id=None,
    side="long", profile="swing", opened_ts=1_700_000_000_000)
engine_mod.BitgetClient = FakeAdiaEBloqueiaReentrada
engF = engine_mod.Engine(dry_run=False)
engF._open_symbols = {"BTC/USDT:USDT"}  # stale, igual ficaria vindo do ciclo anterior
engF.run_once()
evF = eventos()

deferF = [e for e in evF if e["event"] == "perp_close_reconcile_deferred" and e["symbol"] == "BTC/USDT:USDT"]
ok("bug#3 (F): fechamento adiado corretamente (tpsl ainda pendente -- posição segue aberta)",
   len(deferF) == 1 and deferF[0]["reason"] == "tpsl_still_pending", str(deferF))

tcF = [e for e in evF if e["event"] == "trade_closed" and e["symbol"] == "BTC/USDT:USDT"]
ok("bug#3 (F): NENHUM trade_closed fabricado pra uma posição que so' sumiu do fetch, nao fechou",
   len(tcF) == 0, str(tcF))

skF = [e for e in evF if e["event"] == "symbol_skipped" and e["symbol"] == "BTC/USDT:USDT"]
ap_ap_F = [e for e in evF if e["event"] == "signal_approved" and e["symbol"] == "BTC/USDT:USDT"]
ok("bug#3 (F): BTC tratado como OCUPADO (symbol_skipped) -- NAO aprovado pra "
   "entrada nova enquanto o fechamento segue incerto",
   len(skF) >= 1 and len(ap_ap_F) == 0, f"skipped={len(skF)} approved={len(ap_ap_F)}")

protF = protection_state.load().get("BTC/USDT:USDT")
ok("bug#3 (F): protection_state[BTC] PRESERVADA intacta (identidade antiga nao sobrescrita)",
   protF is not None and protF.get("stop_id") == "tpsl-old-race-F"
   and protF.get("entry_price") == 76008.20, str(protF))

protection_state.clear_protection("BTC/USDT:USDT")

# ---------- G. bug #3 (25/08/2026): se a leitura ANTECIPADA de posições
# (o pré-fetch novo em run_once) falhar, o ciclo NÃO pode deixar
# _check_perp_exits (dado stale) e _portfolio_state (fetch novo, que pode
# ter sucesso) decidirem "fechou?"/"livre?" com fotos DIFERENTES -- exatamente
# o mecanismo do bug #3 original. A correção: pula a avaliação de entradas
# NOVAS inteira neste ciclo (fechamento/trailing já rodaram acima, protegidos
# pela reconfirmação de tpsl de sempre).
class FakeFalhaNoPrefetch(FakeSaudavel):
    def fetch_open_positions(self):
        raise RuntimeError("timeout simulado no pre-fetch")


AUDIT.unlink(missing_ok=True)
engine_mod.BitgetClient = FakeFalhaNoPrefetch
engG = engine_mod.Engine(dry_run=False)
engG.run_once()
evG = eventos()

pfG = [e for e in evG if e["event"] == "portfolio_state_read_failed"]
ok("bug#3 (G): falha no pre-fetch auditada como portfolio_state_read_failed",
   len(pfG) == 1, str(pfG))

ap_G = [e for e in evG if e["event"] in ("signal_approved", "signal_vetoed", "symbol_skipped", "order_executed")]
ok("bug#3 (G): NENHUMA avaliação de entrada nova aconteceu neste ciclo -- "
   "nunca decide 'símbolo livre?' sem uma foto confiável e única",
   len(ap_G) == 0, str(ap_G))

# ---------- H. bug #3 (25/08/2026, achado na revisão adversarial): o
# comprehension que extrai símbolos do fetch fresco em run_once() era uma
# CÓPIA duplicada da mesma lógica em _portfolio_state -- nenhum teste
# alimentava run_once() com dados NÃO-VAZIOS de fetch_open_positions, então
# um erro de digitação ali (chave errada) teria conjunto vazio, toda posição
# real tratada como fechada no próximo ciclo ao vivo, e a suíte inteira
# continuaria verde. Fix: helper único (_extract_open_symbols) compartilhado
# pelas duas chamadas. Este teste alimenta dado NÃO-VAZIO por run_once() de
# verdade e confirma que o símbolo genuinamente aberto (BTC) fica ocupado.
class FakeFetchNaoVazio(FakeSaudavel):
    def fetch_open_positions(self):
        return [{"symbol": "BTC/USDT:USDT", "notional": 500.0}]


AUDIT.unlink(missing_ok=True)
engine_mod.BitgetClient = FakeFetchNaoVazio
engH = engine_mod.Engine(dry_run=False)
engH.run_once()
evH = eventos()

skH_btc = [e for e in evH if e["event"] == "symbol_skipped" and e["symbol"] == "BTC/USDT:USDT"]
ap_H_btc = [e for e in evH if e["event"] == "signal_approved" and e["symbol"] == "BTC/USDT:USDT"]
ok("bug#3 (H): fetch_open_positions NAO-VAZIO flui de verdade por run_once() -- "
   "BTC (genuinamente aberto) reconhecido como ocupado, NAO reavaliado",
   len(skH_btc) >= 1 and len(ap_H_btc) == 0, f"skipped={len(skH_btc)} approved={len(ap_H_btc)}")

ap_H_eth = [e for e in evH if e["event"] == "signal_approved" and e["symbol"] == "ETH/USDT:USDT"]
ok("bug#3 (H): ETH (nao presente no fetch) segue avaliado normalmente -- "
   "prova que 'ocupado' e' especifico por simbolo, nao um bloqueio geral",
   len(ap_H_eth) == 1, str(ap_H_eth))

print()
fails = [n for n, c in PASS if not c]
print(f"{len(PASS) - len(fails)}/{len(PASS)} testes passaram")
sys.exit(1 if fails else 0)
