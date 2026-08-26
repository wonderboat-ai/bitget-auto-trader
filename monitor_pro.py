"""Monitor PRO — modo hightech "pit wall" pra quem já é fluente no sistema.

Versão SEPARADA do `monitor.py` simples (que continua existindo, intocado, pra
checagem eventual/qualquer pessoa). Este arquivo é pra quem vai deixar a tela
aberta o dia inteiro operando de verdade: mais denso, mais cru, pensado pra
escanear por COR e FORMA em vez de ler frase.

Conceito: "PIT WALL TELEMETRY" — mesa de telemetria de F1 (tempos gigantes,
deltas, grade de posições) cruzada com um terminal quant moderno. A paleta
reaproveita a semântica REAL de cor de um painel de tempos de F1:

    ROXO    = recorde da SESSÃO DESTE MONITOR (novo pico de equity desde que
              esta tela foi aberta — nunca "recorde histórico", isso mentiria)
    VERDE   = a favor / lucro
    AMARELO = atenção (perto do stop, cooldown ativo, sinal vetado)
    VERMELHO= perigo / prejuízo / kill switch / erro crítico

Regra de cor inegociável (achado comparando os 3 conceitos candidatos): a cor
de PREÇO/24H%/TRACE reflete o MERCADO (subiu=verde, caiu=vermelho, sempre,
não importa se você está long ou short); a cor de uPNL reflete a POSIÇÃO.
Nunca misturar as duas — pintar a sparkline de um short pela perspectiva da
posição é o erro clássico que faz a tela mentir pro olho treinado.

SÓ LEITURA — mesma garantia de `monitor.py`/`src/supervision/state_reader.py`:
nunca cria, cancela ou modifica ordem, nunca escreve em `state/control.json`.

    .venv\\Scripts\\python.exe monitor_pro.py
    .venv\\Scripts\\python.exe monitor_pro.py --demo      (dados falsos, sem rede)
    .venv\\Scripts\\python.exe monitor_pro.py --demo --uma-vez   (1 frame, sai)

Terminal mínimo: 100 colunas x 20 linhas. Abaixo disso o painel se RECUSA a
desenhar (é deliberadamente denso — não existe versão dele que fique legível
numa janela minúscula) e sugere `monitor.py` no lugar.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# UTF-8 sempre (mesmo fix de monitor.py): console do Windows abre em cp1252
# por padrão, e os blocos/glifos usados aqui quebrariam sem isto.
sys.stdout.reconfigure(encoding="utf-8")

from rich import box  # noqa: E402
from rich.align import Align  # noqa: E402
from rich.console import Console, Group  # noqa: E402
from rich.live import Live  # noqa: E402
from rich.panel import Panel  # noqa: E402
from rich.table import Table  # noqa: E402
from rich.text import Text  # noqa: E402

AUDIT_PATH = ROOT / "logs" / "audit.jsonl"
KILL_SWITCH_PATH = ROOT / "state" / "kill_switch_state.json"
COOLDOWN_PATH = ROOT / "state" / "cooldown_state.json"

MONITOR_VERSION = "1.0-pitwall"
# Piso com folga: `rich.console.Console` mede a largura real do terminal, e
# em alguns terminais Windows (modo "legacy") ela vem 1 coluna MENOR que a
# largura pedida/real (medido: Console(width=100).width == 99) — sem a
# folga, um terminal genuinamente de 100 colunas seria recusado à toa.
LARGURA_MINIMA = 96
ALTURA_MINIMA = 18
LARGURA_CHEIA = 170          # acima disto: layout "cheio" (hero em glifo, exposição própria)

# ---------------------------------------------------------------------------
# Paleta — semântica F1 (ver docstring do módulo). Cor só carrega significado,
# nunca decoração: bordas/rótulos ficam em tons neutros de propósito.
# ---------------------------------------------------------------------------
COR_BORDA = "grey42"
COR_BORDA_HERO = "bold grey85"
COR_LABEL = "grey58"
COR_VALOR = "bold bright_white"
COR_ROXO = "bold #b967ff"
COR_VERDE = "bold #00ff9f"
COR_VERDE_DIM = "dim #00ff9f"
COR_AMARELO = "bold #ffd400"
COR_VERMELHO = "bold #ff3860"
COR_VERMELHO_PULSO = "bold white on #ff3860"
COR_CIANO = "bold #39d0ff"
COR_TITULO = "bold #39d0ff"
COR_LIVE_ON = "bold #00ff9f"
COR_LIVE_OFF = "dim #00ff9f"
COR_NEUTRO = "grey58"
COR_APAGADO = "grey42"

# ASCII de propósito, não Unicode "block element" (U+2580-259F: █▓▒░▁-▇).
# Achado ao vivo (25/08/2026, print do Lucas): nessa faixa específica de
# glifo, a fonte do terminal do usuário desenha 2 células de largura, mas o
# rich (e o próprio terminal, no avanço do cursor) conta 1 — a run de vários
# desses caracteres em sequência (sparkline/gauge/barra) desalinha e "borra"
# linhas adjacentes; quanto mais caracteres na sequência, pior. Box-drawing
# (┌│─), os glifos gigantes de dígito e ▰▱ do heartbeat usam faixas Unicode
# DIFERENTES e renderizaram limpos no mesmo print — o problema é só esta
# faixa. ASCII puro (largura 1 garantida em qualquer fonte/terminal) resolve
# na raiz, sem precisar adivinhar a fonte de quem está rodando.
# Ramp de BRAILLE (U+2800-28FF) — 3ª tentativa (25/08/2026, achado no 3º
# print do Lucas: dígitos coloridos ainda lêem como "números", não como
# barra/gráfico). Cada caractere braille é uma matriz de pontos 2x4; a rampa
# abaixo acende os pontos de BAIXO PRA CIMA (as duas colunas, linha a linha)
# — visualmente é uma barrinha vertical de verdade, a mesma técnica que
# ferramentas reais de gráfico em terminal usam (ex.: cava, cli-visualizer).
# Faixa Unicode DIFERENTE da que quebrou (U+2580-259F "Block Elements") — e,
# ao contrário daquela, braille tem `east_asian_width` "Narrow" confirmado
# (nunca "Ambiguous"), e fontes raramente redefinem glifo de braille pra
# largura dupla (não é uma faixa comumente usada como "ícone" por fontes
# tipo Nerd Font, que é a explicação mais provável do bug original).
NIVEIS_SPARK = "⡀⣀⣄⣤⣦⣶⣷⣿"

# Eventos que entram no feed "RACE CONTROL", mesmo catálogo de monitor.py.
EVENTOS_FEED = {
    "order_executed", "trade_closed", "trailing_stop_moved",
    "cooldown_triggered", "cooldown_reset", "kill_switch_tripped",
    "kill_switch_reset", "naked_position_close", "naked_position_close_failed",
    "symbol_cycle_error", "cycle_error", "engine_crash_restart",
    "engine_supervisor_giveup", "engine_start", "engine_stop",
    "perp_close_reconcile_deferred",
}
EVENTOS_SINAL = {"signal_approved", "signal_vetoed"}


# ---------------------------------------------------------------------------
# Formatação (funções puras)
# ---------------------------------------------------------------------------
def _curto(symbol: str) -> str:
    """'BTC/USDT:USDT' -> 'BTC'."""
    return symbol.split("/")[0]


def _br(texto: str) -> str:
    return texto.replace(",", "_").replace(".", ",").replace("_", ".")


def _fmt_preco(v) -> str:
    if v is None:
        return "—"
    v = float(v)
    if v >= 1000:
        return _br(f"{v:,.2f}")
    if v >= 1:
        return _br(f"{v:,.4f}")
    return f"{v:.6f}".replace(".", ",")


def _fmt_qtd(v) -> str:
    if v is None:
        return "—"
    v = float(v)
    if v == int(v):
        return _br(f"{int(v):,d}")
    return f"{v:,.8f}".rstrip("0").replace(",", "_").replace(".", ",").replace("_", ".")


def _fmt_usd(v, signed: bool = True) -> str:
    if v is None:
        return "—"
    v = float(v)
    sinal = "+" if (signed and v >= 0) else ""
    return _br(f"{sinal}{v:,.2f}")


def _fmt_pct(v, signed: bool = True, casas: int = 2) -> str:
    if v is None:
        return "—"
    sinal = "+" if (signed and v >= 0) else ""
    return f"{sinal}{v:.{casas}f}%".replace(".", ",")


def _cor_valor(v) -> str:
    """Perspectiva da POSIÇÃO — usar só em uPnL/PnL, nunca em preço/24h%."""
    if v is None:
        return COR_APAGADO
    return COR_VERDE if float(v) >= 0 else COR_VERMELHO


def _cor_mercado(delta) -> str:
    """Perspectiva do MERCADO — usar em preço/24h%/sparkline, nunca em uPnL."""
    if delta is None:
        return COR_NEUTRO
    return COR_VERDE if float(delta) >= 0 else COR_VERMELHO


def _parse_ts(ts_iso: str | None) -> datetime | None:
    if not ts_iso:
        return None
    try:
        dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _idade_seg(seg: float | None) -> str:
    if seg is None:
        return "?"
    seg = max(0.0, seg)
    if seg < 60:
        return f"{int(seg)}s"
    if seg < 3600:
        return f"{int(seg // 60)}min"
    if seg < 86400:
        h = int(seg // 3600)
        m = int((seg % 3600) // 60)
        return f"{h}h{m:02d}" if m else f"{h}h"
    d = int(seg // 86400)
    h = int((seg % 86400) // 3600)
    return f"{d}d{h:02d}h" if h else f"{d}d"


def _idade(ts_iso: str | None, agora: datetime) -> str:
    dt = _parse_ts(ts_iso)
    if dt is None:
        return "?"
    return _idade_seg((agora - dt).total_seconds())


def _hora(ts_iso: str | None, local: bool = False) -> str:
    dt = _parse_ts(ts_iso)
    if dt is None:
        return "--:--:--"
    if local:
        dt = dt.astimezone()
    return f"{dt:%H:%M:%S}"


# ---------------------------------------------------------------------------
# Números gigantes — fonte de blocos 5x5 feita à mão (sem dependência nova).
# Só usada na tela CHEIA, e só pra 1-2 números por painel — mais que isso vira
# poluição, não "big number, small context".
# ---------------------------------------------------------------------------
# ASCII puro (`#`), não bloco Unicode — mesma razão de NIVEIS_SPARK. Este
# glifo especificamente rendeu limpo no print que motivou o fix (fonte do
# usuário aparentemente só distorce a faixa U+2580-259F em RUNS longas —
# cada linha do dígito é curta e isolada), mas é a mesma classe de risco;
# trocar por `#` custa zero e elimina a dependência de sorte de fonte.
_DIGITOS = {
    "0": [" ### ", "#   #", "#   #", "#   #", " ### "],
    "1": ["  #  ", " ##  ", "  #  ", "  #  ", " ### "],
    "2": [" ### ", "#   #", "   # ", "  #  ", "#####"],
    "3": [" ### ", "#   #", "  ## ", "#   #", " ### "],
    "4": ["#   #", "#   #", "#####", "    #", "    #"],
    "5": ["#####", "#    ", "#### ", "    #", "#### "],
    "6": [" ### ", "#    ", "#### ", "#   #", " ### "],
    "7": ["#####", "    #", "   # ", "  #  ", "  #  "],
    "8": [" ### ", "#   #", " ### ", "#   #", " ### "],
    "9": [" ### ", "#   #", " ####", "    #", " ### "],
    ".": ["   ", "   ", "   ", "   ", " # "],
    ",": ["   ", "   ", "   ", " # ", "#  "],
    "+": ["     ", "  #  ", "#####", "  #  ", "     "],
    "-": ["     ", "     ", "#####", "     ", "     "],
    " ": ["   ", "   ", "   ", "   ", "   "],
}


def _glifo(texto: str, cor: str) -> list[Text]:
    """5 linhas de `Text` renderizando `texto` em algarismo gigante."""
    linhas = ["", "", "", "", ""]
    for ch in texto:
        rows = _DIGITOS.get(ch, _DIGITOS[" "])
        for i in range(5):
            linhas[i] += rows[i] + " "
    return [Text(l.rstrip(), style=cor) for l in linhas]


# ---------------------------------------------------------------------------
# Sparkline / gauges — string pura, nenhuma lib de gráfico.
# ---------------------------------------------------------------------------
def _sparkline(valores: list[float]) -> Text:
    """Traço colorido por SEGMENTO (delta ponto-a-ponto) — reflete o MERCADO,
    nunca a posição. Um short com preço caindo a favor continua mostrando o
    traço VERMELHO, porque o preço caiu; quem traduz "bom pra mim" é o uPnL."""
    if not valores:
        return Text("", style=COR_APAGADO)
    if len(valores) == 1:
        return Text(NIVEIS_SPARK[3], style=COR_NEUTRO)
    lo, hi = min(valores), max(valores)
    span = (hi - lo) or 1.0
    t = Text()
    for i, v in enumerate(valores):
        idx = min(7, max(0, round((v - lo) / span * 7)))
        if i == 0:
            cor = COR_NEUTRO
        else:
            cor = _cor_mercado(v - valores[i - 1]) if v != valores[i - 1] else COR_NEUTRO
        t.append(NIVEIS_SPARK[idx], style=cor)
    return t


def _gauge_stop_alvo(preco, stop, alvo, side: str, largura: int) -> Text:
    """Barra STOP<-->ALVO com marcador sólido (espaço em vídeo reverso) no
    preço atual. Cor pela DISTÂNCIA até o perigo (perto do stop = vermelho),
    não pelo mercado nem pela posição — é uma terceira grandeza (risco
    geométrico), tratada à parte de propósito.

    ASCII puro (`=`/`.`), não bloco Unicode — ver nota em NIVEIS_SPARK. `=`
    no lugar de `#`: o `#` tem vãos internos no próprio glifo e lê como
    treliça, não como barra sólida — achado no 2º print do Lucas (25/08/2026).
    O marcador é um espaço em branco com estilo `reverse`: sem glifo nenhum
    por baixo, o vídeo reverso pinta a CÉLULA inteira sólida — o bloco
    colorido mais limpo possível, sem depender de nenhum caractere específico."""
    if preco is None or not stop or not alvo or stop == alvo:
        return Text("—" + " " * (largura - 1), style=COR_APAGADO)
    if side == "short":
        frac = (float(stop) - float(preco)) / (float(stop) - float(alvo))
    else:
        frac = (float(preco) - float(stop)) / (float(alvo) - float(stop))
    frac_disp = max(0.0, min(1.0, frac))
    pos = min(largura - 1, round(frac_disp * (largura - 1)))
    cor = COR_VERDE if frac >= 0.55 else (COR_AMARELO if frac >= 0.15 else COR_VERMELHO)
    t = Text()
    if pos > 0:
        t.append("=" * pos, style=cor)
    t.append(" ", style=f"{cor} reverse")
    resto = largura - pos - 1
    if resto > 0:
        t.append("." * resto, style="grey27")
    return t


def _barra_exposicao(pct: float, largura: int = 20) -> Text:
    """ASCII puro — ver nota em `_gauge_stop_alvo`/NIVEIS_SPARK."""
    pct_disp = max(0.0, min(1.0, pct))
    cheio = round(pct_disp * largura)
    cor = COR_VERMELHO if pct_disp >= 0.9 else (COR_AMARELO if pct_disp >= 0.6 else COR_VERDE)
    t = Text()
    t.append("=" * cheio, style=cor)
    t.append("." * (largura - cheio), style="grey27")
    return t


def _barra_heartbeat(seg_desde_evento: float | None, ciclo_esperado_seg: float, largura: int = 16) -> Text:
    """Enche de 0 a `ciclo_esperado_seg` e deveria RESETAR toda vez que um
    evento novo chega (ciclo do motor ~60s por padrão). Se o motor morrer sem
    avisar, esta barra para de resetar e TRAVA CHEIA/vermelha — é o antídoto
    visual direto pra "silêncio não é sucesso" (lição já paga caro neste
    projeto: um monitor que só olha erro fica mudo quando o motor cai)."""
    if seg_desde_evento is None:
        return Text("?" * largura, style=COR_APAGADO)
    fracao = min(1.0, seg_desde_evento / max(1.0, ciclo_esperado_seg))
    cheio = round(fracao * largura)
    if fracao >= 1.0:
        cor = COR_VERMELHO
    elif fracao >= 0.7:
        cor = COR_AMARELO
    else:
        cor = COR_VERDE
    t = Text()
    t.append("▰" * cheio, style=cor)
    t.append("▱" * (largura - cheio), style="grey27")
    return t


# ---------------------------------------------------------------------------
# Leitura da trilha de auditoria — mesmo padrão incremental de monitor.py.
# ---------------------------------------------------------------------------
class Feed:
    def __init__(self) -> None:
        self._offset = 0
        self.ultimo_sinal: dict[str, dict] = {}
        self.recentes: deque[dict] = deque(maxlen=30)
        self.trailing_count: dict[str, int] = {}
        self.ultimo_evento_ts: str | None = None
        self.ultimo_engine_start: dict | None = None
        self.ultimo_engine_stop: dict | None = None
        self.hoje_pnl: float = 0.0
        self.trades_hoje: int = 0
        self.wins_hoje: int = 0
        self.perdas_hoje: int = 0
        self.soma_ganhos: float = 0.0
        self.soma_perdas: float = 0.0
        self.melhor_trade: tuple[float, str] | None = None
        self.pior_trade: tuple[float, str] | None = None
        self._hoje_utc = datetime.now(timezone.utc).date()
        self._falha_coleta_ativa = False

    def _processa(self, ev: dict, protecoes_atuais: dict[str, dict]) -> None:
        tipo = ev.get("event")
        self.ultimo_evento_ts = ev.get("ts")
        if tipo in EVENTOS_SINAL and ev.get("symbol"):
            self.ultimo_sinal[ev["symbol"]] = ev
        if tipo in EVENTOS_FEED:
            self.recentes.append(ev)
        if tipo == "engine_start":
            self.ultimo_engine_start = ev
        if tipo == "engine_stop":
            self.ultimo_engine_stop = ev
        if tipo == "trailing_stop_moved" and ev.get("symbol"):
            sym = ev["symbol"]
            sid = protecoes_atuais.get(sym, {}).get("stop_id")
            if sid and ev.get("stop_id") == sid:
                self.trailing_count[sym] = self.trailing_count.get(sym, 0) + 1
        if tipo == "trade_closed" and ev.get("pnl_usdt") is not None:
            dt = _parse_ts(ev.get("ts"))
            if dt is not None and dt.date() == self._hoje_utc:
                pnl = float(ev["pnl_usdt"])
                symbol = ev.get("symbol", "?")
                self.hoje_pnl += pnl
                self.trades_hoje += 1
                if pnl > 0:
                    self.wins_hoje += 1
                    self.soma_ganhos += pnl
                    if self.melhor_trade is None or pnl > self.melhor_trade[0]:
                        self.melhor_trade = (pnl, symbol)
                elif pnl < 0:
                    self.perdas_hoje += 1
                    self.soma_perdas += pnl
                    if self.pior_trade is None or pnl < self.pior_trade[0]:
                        self.pior_trade = (pnl, symbol)

    def registra_falha_coleta(self, mensagem: str, agora: datetime) -> None:
        if not self._falha_coleta_ativa:
            self._falha_coleta_ativa = True
            self.recentes.append({"event": "monitor_bug", "ts": agora.isoformat(), "mensagem": mensagem})

    def registra_coleta_ok(self) -> None:
        self._falha_coleta_ativa = False

    def atualiza(self, protecoes_atuais: dict[str, dict]) -> None:
        if datetime.now(timezone.utc).date() != self._hoje_utc:
            self._hoje_utc = datetime.now(timezone.utc).date()
            self.hoje_pnl = 0.0
            self.trades_hoje = 0
            self.wins_hoje = 0
            self.perdas_hoje = 0
            self.soma_ganhos = 0.0
            self.soma_perdas = 0.0
            self.melhor_trade = None
            self.pior_trade = None
        if not AUDIT_PATH.exists():
            return
        try:
            with open(AUDIT_PATH, "r", encoding="utf-8") as fh:
                fh.seek(self._offset)
                novas = fh.readlines()
                self._offset = fh.tell()
        except OSError:
            return
        for ln in novas:
            ln = ln.strip()
            if not ln:
                continue
            try:
                ev = json.loads(ln)
            except json.JSONDecodeError:
                continue
            self._processa(ev, protecoes_atuais)

    def semeia(self, protecoes_atuais: dict[str, dict]) -> None:
        """1ª leitura: arquivo INTEIRO (custo de uma vez só) — mesmo motivo já
        documentado em monitor.py: um corte por linha erraria a contagem de
        trailing e os agregados do dia se a posição/entrada ficasse fora da
        janela cortada."""
        if not AUDIT_PATH.exists():
            return
        with open(AUDIT_PATH, "r", encoding="utf-8") as fh:
            linhas = fh.readlines()
            self._offset = fh.tell()
        for ln in linhas:
            ln = ln.strip()
            if not ln:
                continue
            try:
                ev = json.loads(ln)
            except json.JSONDecodeError:
                continue
            self._processa(ev, protecoes_atuais)

    @property
    def motor_ligado(self) -> bool:
        ini = _parse_ts((self.ultimo_engine_start or {}).get("ts"))
        fim = _parse_ts((self.ultimo_engine_stop or {}).get("ts"))
        return ini is not None and (fim is None or ini > fim)

    @property
    def motor_desde(self) -> str | None:
        if self.motor_ligado:
            return (self.ultimo_engine_start or {}).get("ts")
        return (self.ultimo_engine_stop or {}).get("ts")

    @property
    def winrate_hoje(self) -> float | None:
        if self.trades_hoje == 0:
            return None
        return self.wins_hoje / self.trades_hoje * 100

    @property
    def profit_factor_hoje(self) -> float | None:
        if self.trades_hoje == 0:
            return None
        if self.soma_perdas == 0:
            return None  # sem perdas hoje: PF indefinido, nunca fabricar "infinito"
        return self.soma_ganhos / abs(self.soma_perdas)

    @property
    def payoff_hoje(self) -> float | None:
        if self.wins_hoje == 0 or self.perdas_hoje == 0:
            return None
        ganho_medio = self.soma_ganhos / self.wins_hoje
        perda_media = abs(self.soma_perdas) / self.perdas_hoje
        if perda_media == 0:
            return None
        return ganho_medio / perda_media


# ---------------------------------------------------------------------------
# Tradução do feed "RACE CONTROL" — técnico e cru (a audiência já é fluente),
# ao contrário do monitor.py simples que traduz tudo em frase pra leigo.
# ---------------------------------------------------------------------------
def _detalhe_evento(ev: dict) -> tuple[str, str]:
    tipo = ev.get("event")
    if tipo == "order_executed":
        lado = "LONG" if ev.get("side") == "buy" else "SHORT"
        return (f"{lado} {_fmt_qtd(ev.get('size'))} @ {_fmt_preco(ev.get('entry_price'))} · "
                f"stop {_fmt_preco(ev.get('stop_price'))} · alvo {_fmt_preco(ev.get('take_profit'))}",
                COR_CIANO)
    if tipo == "trade_closed":
        pnl = ev.get("pnl_usdt")
        cor = _cor_valor(pnl)
        return (f"{ev.get('reason', '?')}  entry {_fmt_preco(ev.get('entry_price'))} → "
                f"exit {_fmt_preco(ev.get('exit_price'))}  pnl {_fmt_usd(pnl)}", cor)
    if tipo == "trailing_stop_moved":
        # `breakeven_floor` (25/08/2026): o movimento veio do PISO DE BREAKEVEN
        # (stop travado na entrada + as duas taxas), não do trailing normal.
        # São coisas diferentes e a distinção importa na hora de julgar o
        # resultado: um stop no piso significa "este trade não perde mais",
        # não "este trade está indo bem". Eventos antigos não têm o campo.
        marca = "  [breakeven]" if ev.get("breakeven_floor") else ""
        return (f"stop {_fmt_preco(ev.get('old_stop'))} → {_fmt_preco(ev.get('new_stop'))}  "
                f"(pico {_fmt_preco(ev.get('peak_price'))}){marca}", COR_CIANO)
    if tipo == "cooldown_triggered":
        return (f"{ev.get('consecutive_stops', '?')}º stop do dia → cooldown "
                f"{ev.get('cooldown_minutes', '?')}min", COR_AMARELO)
    if tipo == "cooldown_reset":
        return ("cooldown liberado manualmente", COR_CIANO)
    if tipo == "kill_switch_tripped":
        return (f"DISPAROU — {ev.get('reason', '')}", COR_VERMELHO_PULSO)
    if tipo == "kill_switch_reset":
        return ("resetado manualmente", COR_VERDE)
    if tipo == "naked_position_close":
        return ("fechamento de emergência (posição estava sem stop)", COR_AMARELO)
    if tipo == "naked_position_close_failed":
        return ("SEM PROTEÇÃO — fechamento falhou, checar a exchange AGORA", COR_VERMELHO_PULSO)
    if tipo in ("symbol_cycle_error", "cycle_error"):
        return (str(ev.get("error", ""))[:72], COR_VERMELHO)
    if tipo == "engine_crash_restart":
        return ("caiu e religou sozinho (supervisor.py)", COR_VERMELHO)
    if tipo == "engine_supervisor_giveup":
        return ("PAROU — supervisor desistiu de religar", COR_VERMELHO_PULSO)
    if tipo == "engine_start":
        return (f"supervisor.py → main.py --live  ({ev.get('environment', '?')})", COR_VERDE)
    if tipo == "engine_stop":
        return (f"motor desligado ({ev.get('reason', '?')})", COR_AMARELO)
    if tipo == "perp_close_reconcile_deferred":
        return (f"fechamento incerto, adiado ({ev.get('reason', '')})", COR_NEUTRO)
    if tipo == "monitor_bug":
        return (f"MONITOR não leu a exchange: {str(ev.get('mensagem', ''))[:60]}", COR_VERMELHO)
    return (tipo or "?", COR_NEUTRO)


def _traduz_veto(motivo: str) -> str:
    m = (motivo or "").strip()
    baixo = m.lower()
    if "flat" in baixo:
        return "FLAT"
    if "cooldown" in baixo or "castigo" in baixo:
        return "cooldown"
    if "máx. posições" in baixo or "max. posições" in baixo:
        return "limite posições"
    if "funding" in baixo:
        return "funding anômalo"
    if "defasado" in baixo:
        return "cotação atrasada"
    if "equity" in baixo or "saldo" in baixo:
        return "sem saldo"
    if "exposição" in baixo or "exposicao" in baixo:
        return "exposição excede"
    return m[:24] if m else "?"


# ---------------------------------------------------------------------------
# Estado do sistema — o "retrato" que cada tick de coleta produz.
# ---------------------------------------------------------------------------
@dataclass
class Retrato:
    momento: datetime
    erro: str | None = None
    equity: float | None = None
    upnl: float = 0.0
    posicoes: dict = field(default_factory=dict)
    protecoes: dict = field(default_factory=dict)
    precos: dict = field(default_factory=dict)         # symbol -> {"last":..,"percentage":..}
    kill: dict = field(default_factory=dict)
    cooldowns: dict = field(default_factory=dict)


@dataclass
class Sessao:
    """Estado que sobrevive entre ticks (histórico pra sparkline, pico de
    equity pra detectar recorde) — nunca persistido em disco, some ao fechar
    o monitor (é telemetria de tela, não trilha de auditoria)."""
    historico_precos: dict = field(default_factory=dict)   # symbol -> deque[float]
    historico_equity: deque = field(default_factory=lambda: deque(maxlen=60))
    pico_equity: float | None = None
    flash_ticks: int = 0
    tick: int = 0

    def atualiza(self, precos: dict, equity: float | None) -> bool:
        """Alimenta os históricos e devolve True se um NOVO pico de equity da
        sessão do monitor foi batido agora (dispara o flash roxo)."""
        self.tick += 1
        for symbol, info in precos.items():
            last = info.get("last") if isinstance(info, dict) else info
            if last is None:
                continue
            dq = self.historico_precos.setdefault(symbol, deque(maxlen=60))
            dq.append(float(last))
        novo_recorde = False
        if equity is not None:
            self.historico_equity.append(float(equity))
            if self.pico_equity is None:
                self.pico_equity = float(equity)
            elif equity > self.pico_equity:
                self.pico_equity = float(equity)
                self.flash_ticks = 3
                novo_recorde = True
        if self.flash_ticks > 0:
            self.flash_ticks -= 1
        return novo_recorde


# ---------------------------------------------------------------------------
# Painéis
# ---------------------------------------------------------------------------
def _cabecalho(feed: Feed, agora: datetime, sessao: Sessao) -> Group:
    live_on = (sessao.tick % 4) < 2
    cor_live = COR_LIVE_ON if live_on else COR_LIVE_OFF
    amb = (feed.ultimo_engine_start or {}).get("environment", "?")
    amb_txt = "MAINNET · DINHEIRO REAL" if amb == "mainnet" else amb.upper()

    l1 = Text()
    l1.append(" ● ", style=cor_live)
    l1.append("PIT WALL", style="bold white")
    l1.append(" // TELEMETRIA DE MESA   ", style=COR_NEUTRO)
    l1.append("BITGET PERP", style=COR_CIANO)
    l1.append(" · ", style=COR_APAGADO)
    l1.append(amb_txt, style=COR_AMARELO if amb != "mainnet" else "bold white")
    l1.append("   MOTOR: ", style=COR_NEUTRO)
    if feed.motor_ligado:
        l1.append("LIVE", style=cor_live)
    else:
        l1.append("DESLIGADO", style=COR_VERMELHO)

    l2 = Text()
    if feed.motor_ligado:
        l2.append(f"  uptime {_idade(feed.motor_desde, agora)}", style=COR_NEUTRO)
    else:
        l2.append(f"  parado há {_idade(feed.motor_desde, agora)}", style=COR_VERMELHO)
    l2.append("   ·   UTC ", style=COR_APAGADO)
    l2.append(f"{agora:%H:%M:%S}", style=COR_VALOR)
    l2.append("   BRT ", style=COR_APAGADO)
    l2.append(f"{agora.astimezone():%H:%M:%S}", style=COR_VALOR)
    l2.append("   ·   dados há ", style=COR_APAGADO)
    l2.append(_idade(feed.ultimo_evento_ts, agora), style=COR_NEUTRO)

    for t in (l1, l2):
        t.no_wrap = True
        t.overflow = "ellipsis"
    return Group(l1, l2)


def _hero(r: Retrato, feed: Feed, sessao: Sessao, cheio: bool) -> Panel:
    upnl_pct = (r.upnl / r.equity * 100) if (r.equity and r.equity > 0) else None
    ambiente = (feed.ultimo_engine_start or {}).get("environment", "?")
    cfg_lev = getattr(_hero, "_cfg_leverage", "?")

    cor_equity = COR_ROXO if sessao.flash_ticks > 0 else "bold white"
    cor_pnl = _cor_valor(feed.hoje_pnl)

    if cheio:
        col_equity = [Text("EQUITY (USDT)", style=COR_LABEL)]
        col_equity += _glifo(_fmt_usd(r.equity, signed=False), cor_equity)
        col_equity.append(_sparkline(list(sessao.historico_equity)))
        pico_txt = _fmt_usd(sessao.pico_equity, signed=False) if sessao.pico_equity else "—"
        col_equity.append(Text(f"pico da sessão {pico_txt}   uPnL aberto {_fmt_usd(r.upnl)} "
                                f"({_fmt_pct(upnl_pct)})", style=COR_LABEL))

        col_pnl = [Text("PNL HOJE (realizado)", style=COR_LABEL)]
        col_pnl += _glifo(_fmt_usd(feed.hoje_pnl), cor_pnl)
        wr = feed.winrate_hoje
        wr_txt = f"{wr:.0f}%" if wr is not None else "—"
        col_pnl.append(Text(f"{feed.trades_hoje} trades · {feed.wins_hoje}W/{feed.perdas_hoje}L · "
                             f"{wr_txt} acerto", style=COR_LABEL))
        pf = feed.profit_factor_hoje
        pf_txt = f"{pf:.2f}" if pf is not None else "—"
        po = feed.payoff_hoje
        po_txt = f"{po:.2f}" if po is not None else "—"
        col_pnl.append(Text(f"profit factor {pf_txt} · payoff {po_txt}", style=COR_LABEL))
    else:
        col_equity = [
            Text("EQUITY", style=COR_LABEL),
            Text(f"{_fmt_usd(r.equity, signed=False)} USDT", style=f"bold {cor_equity}" if cor_equity != "bold white" else cor_equity),
            _sparkline(list(sessao.historico_equity)),
            Text(f"uPnL {_fmt_usd(r.upnl)} ({_fmt_pct(upnl_pct)})", style=_cor_valor(r.upnl)),
        ]
        wr_txt = f"{feed.winrate_hoje:.0f}%" if feed.winrate_hoje is not None else "—"
        col_pnl = [
            Text("PNL HOJE", style=COR_LABEL),
            Text(f"{_fmt_usd(feed.hoje_pnl)} USDT", style=cor_pnl),
            Text(f"{feed.trades_hoje} trades · {wr_txt} acerto", style=COR_LABEL),
        ]

    melhor_txt = (f"+{_fmt_usd(feed.melhor_trade[0], signed=False)}  {_curto(feed.melhor_trade[1])}"
                  if feed.melhor_trade else "—")
    pior_txt = (f"{_fmt_usd(feed.pior_trade[0], signed=False)}  {_curto(feed.pior_trade[1])}"
                if feed.pior_trade else "—")
    ks_txt = "TRAVADO" if r.kill.get("halted") else "LIVRE"
    ks_cor = COR_VERMELHO if r.kill.get("halted") else COR_VERDE
    n_abertas = len(r.posicoes)
    n_simbolos = getattr(_hero, "_n_simbolos", n_abertas)

    col_sessao = [
        Text("SESSÃO", style=COR_LABEL),
        Text.from_markup(f"[{COR_ROXO}]★[/] Melhor trade   {melhor_txt}"),
        Text.from_markup(f"  Pior trade      {pior_txt}", style=COR_APAGADO if not feed.pior_trade else None),
        Text(f"  Posições abertas   {n_abertas}/{n_simbolos}", style=COR_VALOR),
        Text(f"  Alavancagem máx.   {cfg_lev}x", style=COR_LABEL),
    ]
    if cheio:
        col_sessao.append(Text(f"  Ambiente           {ambiente}", style=COR_LABEL))
    col_sessao.append(Text.from_markup(f"  Kill switch        [{ks_cor}]{ks_txt}[/]"))

    grid = Table.grid(expand=True, padding=(0, 2))
    grid.add_column(ratio=2)
    grid.add_column(ratio=2)
    grid.add_column(ratio=2)
    grid.add_row(Group(*col_equity), Group(*col_pnl), Group(*col_sessao))

    return Panel(grid, box=box.DOUBLE, border_style=COR_BORDA_HERO, padding=(0, 1))


def _track_status(r: Retrato, feed: Feed, agora: datetime) -> Panel:
    partes = []

    cds = [(s, c) for s, c in (r.cooldowns or {}).items() if c.get("cooldown_until")]
    if cds:
        cds.sort(key=lambda sc: sc[1]["cooldown_until"])
        s, c = cds[0]
        extra = f" (+{len(cds) - 1})" if len(cds) > 1 else ""
        partes.append(Text.from_markup(
            f"[{COR_AMARELO}]⚠ {len(cds)} EM COOLDOWN[/]  {_curto(s)} até {_hora(c['cooldown_until'], local=True)}{extra}"))
    else:
        partes.append(Text.from_markup(f"[{COR_VERDE}]🟢 PISTA LIVRE[/] — mesa liberada p/ novas entradas"))

    if r.kill.get("halted"):
        partes.append(Text.from_markup(f"[{COR_VERMELHO_PULSO}] 🛑 KILL SWITCH TRAVADO — {r.kill.get('reason', '')} [/]"))
    else:
        partes.append(Text.from_markup(f"[{COR_VERDE}]🛑 KILL SWITCH[/]  livre"))

    equity = r.equity or 0
    exposicao_total = sum(float(p.get("notional") or 0) for p in r.posicoes.values())
    exp_pct = (exposicao_total / equity * 100) if equity else None
    exp_txt = f"{exp_pct:.0f}%" if exp_pct is not None else "—"
    cor_exp = COR_VERMELHO if (exp_pct or 0) >= 90 else (COR_AMARELO if (exp_pct or 0) >= 60 else COR_VERDE)
    partes.append(Text.from_markup(f"[{COR_LABEL}]EXPOSIÇÃO TOTAL[/]  [{cor_exp}]{exp_txt}[/] do equity"))

    linha = Text("   │   ").join(partes)
    linha.no_wrap = True
    linha.overflow = "ellipsis"
    return Panel(linha, border_style=COR_BORDA, padding=(0, 1))


def _exposicao(symbols: list[str], r: Retrato) -> Panel:
    equity = r.equity or 0
    linhas = []
    for symbol in symbols:
        pos = r.posicoes.get(symbol)
        notional = float(pos.get("notional") or 0) if pos else 0.0
        pct = (notional / equity) if equity else 0.0
        linha = Text()
        linha.append(f" {_curto(symbol):<5}", style=COR_VALOR if pos else COR_APAGADO)
        linha.append_text(_barra_exposicao(pct, 22))
        linha.append(f"  {pct * 100:>4.1f}%", style=COR_LABEL)
        if notional:
            linha.append(f"   {_fmt_usd(notional, signed=False)} USDT", style=COR_APAGADO)
        linha.no_wrap = True
        linhas.append(linha)
    return Panel(Group(*linhas), title="EXPOSIÇÃO POR SÍMBOLO (% do equity)", title_align="left",
                 border_style=COR_BORDA, padding=(0, 1))


def _tabela_grade(symbols: list[str], r: Retrato, feed: Feed, sessao: Sessao,
                   cfg_leverage, cheio: bool) -> Table:
    # Larguras EXATAS nas duas colunas desenhadas à mão (trace/gauge) — sem
    # isso o rich pode encolhê-las com "…" bem no meio do desenho quando a
    # soma de todas as colunas aperta a largura do console (medido: 40+30
    # em 190 cols estourava por pouco e cortava justo essas duas).
    largura_trace = 26 if cheio else 14
    largura_gauge = 24 if cheio else 14

    colunas = [("#", "right", 2), ("SÍMBOLO", "left", 8), ("LADO", "center", 7),
               ("PREÇO", "right", 11), ("ENTRADA", "right", 11), ("TRACE", "left", largura_trace)]
    if cheio:
        colunas += [("STOP", "right", 11), ("ALVO", "right", 11)]
    colunas += [("STOP ◄──► ALVO", "left", largura_gauge), ("LEV", "right", 4),
                ("TRAIL", "right", 6), ("uPNL", "right", 10), ("SINAL", "left", 15)]

    t = Table(box=box.SIMPLE_HEAD, border_style=COR_BORDA, expand=False, show_edge=False,
              pad_edge=False, padding=(0, 1), header_style=COR_TITULO)
    for titulo, alinhamento, largura in colunas:
        t.add_column(titulo, justify=alinhamento, no_wrap=True, overflow="ellipsis", width=largura)

    n = 0
    for symbol in symbols:
        pos = r.posicoes.get(symbol)
        if not pos:
            continue
        n += 1
        prot = r.protecoes.get(symbol) or {}
        side = pos.get("side") or prot.get("side") or "long"
        preco_info = r.precos.get(symbol) or {}
        preco = preco_info.get("last") if isinstance(preco_info, dict) else preco_info

        entrada = prot.get("entry_price") or pos.get("entryPrice")
        stop = prot.get("stop_price")
        alvo = prot.get("take_profit")
        lev = pos.get("leverage")
        lev_txt = f"{float(lev):.0f}x" if lev else f"{cfg_leverage}x"
        trail_n = feed.trailing_count.get(symbol, 0)
        trail_txt = (f"⟳x{trail_n}" if prot.get("trailing") else "—")
        upnl = pos.get("unrealizedPnl")

        sinal = feed.ultimo_sinal.get(symbol)
        if sinal and sinal.get("event") == "signal_approved":
            sinal_txt = Text("✓ APROVADO", style=COR_VERDE)
        elif sinal:
            sinal_txt = Text(f"· {_traduz_veto(sinal.get('reason', '?'))}"[:16], style=COR_NEUTRO)
        else:
            sinal_txt = Text("—", style=COR_APAGADO)

        historico = list(sessao.historico_precos.get(symbol, []))[-largura_trace:]

        linha = [
            Text(str(n), style=COR_APAGADO),
            Text(_curto(symbol), style=COR_VALOR),
            Text(" LONG " if side == "long" else " SHORT ",
                 style="bold black on #00ff9f" if side == "long" else "bold black on #ff3860"),
            Text(_fmt_preco(preco), style="bold white"),
            Text(_fmt_preco(entrada), style=COR_NEUTRO),
            _sparkline(historico),
        ]
        if cheio:
            linha += [Text(_fmt_preco(stop), style=COR_NEUTRO),
                      Text(_fmt_preco(alvo), style=COR_NEUTRO)]
        linha += [
            _gauge_stop_alvo(preco, stop, alvo, side, largura_gauge),
            Text(lev_txt, style=COR_NEUTRO),
            Text(trail_txt, style=COR_CIANO if trail_n else COR_APAGADO),
            Text(_fmt_usd(upnl), style=_cor_valor(upnl)),
            sinal_txt,
        ]
        t.add_row(*linha)

    return t


def _tabela_observacao(symbols: list[str], r: Retrato, feed: Feed, sessao: Sessao, cheio: bool) -> Table | None:
    largura_trace = 26 if cheio else 14
    parados = [s for s in symbols if s not in r.posicoes]
    if not parados:
        return None

    colunas = [("#", "right", 2), ("SÍMBOLO", "left", 8), ("PREÇO", "right", 11),
               ("Δ24H", "right", 8), ("TRACE", "left", largura_trace), ("STATUS", "left", 40)]
    t = Table(box=box.SIMPLE_HEAD, border_style=COR_BORDA, expand=False, show_edge=False,
              pad_edge=False, padding=(0, 1), header_style=COR_TITULO)
    for titulo, alinhamento, largura in colunas:
        t.add_column(titulo, justify=alinhamento, no_wrap=True, overflow="ellipsis", width=largura)

    for i, symbol in enumerate(parados, start=1):
        preco_info = r.precos.get(symbol) or {}
        preco = preco_info.get("last") if isinstance(preco_info, dict) else preco_info
        delta_pct = preco_info.get("percentage") if isinstance(preco_info, dict) else None
        historico = list(sessao.historico_precos.get(symbol, []))[-largura_trace:]

        cooldown = (r.cooldowns or {}).get(symbol) or {}
        if cooldown.get("cooldown_until"):
            status = Text(f"⏳ cooldown até {_hora(cooldown['cooldown_until'], local=True)}", style=COR_AMARELO)
        else:
            sinal = feed.ultimo_sinal.get(symbol)
            if not sinal:
                status = Text("aguardando 1º sinal", style=COR_APAGADO)
            elif sinal.get("event") == "signal_approved":
                status = Text(f"{sinal.get('direction', '?').upper()} aprovado — executando", style=COR_CIANO)
            else:
                status = Text(_traduz_veto(sinal.get("reason", "?")), style=COR_NEUTRO)

        t.add_row(
            Text(str(i), style=COR_APAGADO), Text(_curto(symbol), style=COR_NEUTRO),
            Text(_fmt_preco(preco), style=COR_NEUTRO), Text(_fmt_pct(delta_pct), style=_cor_mercado(delta_pct)),
            _sparkline(historico), status,
        )
    return t


def _race_control(feed: Feed, agora: datetime, altura: int) -> Panel:
    eventos = list(reversed(feed.recentes))[:max(1, altura)]
    if not eventos:
        corpo = Text("(nenhum evento ainda)", style=COR_APAGADO)
        return Panel(corpo, title="RACE CONTROL — atividade (mais recente no topo)", title_align="left",
                     border_style=COR_BORDA, padding=(0, 1))

    # Linhas compostas por concatenação de largura FIXA (não Table) — o mesmo
    # motivo do resto do arquivo: largura previsível, sem o auto-fit de
    # coluna do rich.Table cortar justo a coluna que importa (o detalhe).
    linhas = []
    for ev in eventos:
        detalhe, cor = _detalhe_evento(ev)
        simbolo = _curto(ev.get("symbol", "")) if ev.get("symbol") else "—"
        linha = Text()
        linha.append(f" {_hora(ev.get('ts'), local=True)}", style=COR_APAGADO)
        linha.append(f"  {simbolo:<6}", style=COR_NEUTRO)
        linha.append(f" {str(ev.get('event', '?')):<30}", style=COR_CIANO)
        linha.append(f" {detalhe}", style=cor)
        linha.no_wrap = True
        linha.overflow = "ellipsis"
        linhas.append(linha)
    return Panel(Group(*linhas), title="RACE CONTROL — atividade (mais recente no topo)", title_align="left",
                 border_style=COR_BORDA, padding=(0, 1))


def _rodape(feed: Feed, agora: datetime, ciclo_esperado_seg: float, intervalo: float, versao_motor: str) -> Group:
    seg_evento = None
    dt = _parse_ts(feed.ultimo_evento_ts)
    if dt is not None:
        seg_evento = (agora - dt).total_seconds()

    l1 = Text()
    l1.append(" LEGENDA   ", style=COR_LABEL)
    l1.append("ROXO", style=COR_ROXO)
    l1.append("=recorde da sessão   ", style=COR_LABEL)
    l1.append("VERDE", style=COR_VERDE)
    l1.append("=a favor/lucro   ", style=COR_LABEL)
    l1.append("AMARELO", style=COR_AMARELO)
    l1.append("=atenção   ", style=COR_LABEL)
    l1.append("VERMELHO", style=COR_VERMELHO)
    l1.append("=perigo/prejuízo", style=COR_LABEL)

    l2 = Text()
    l2.append(" SOMENTE LEITURA", style="bold " + COR_VERDE)
    l2.append(" — nunca cria/cancela ordem   ·   ciclo do motor ", style=COR_LABEL)
    l2.append_text(_barra_heartbeat(seg_evento, ciclo_esperado_seg, 16))
    l2.append(f"  {_idade_seg(seg_evento)}", style=COR_LABEL)
    l2.append(f"   ·   refresh {intervalo:.0f}s   ·   motor {versao_motor}", style=COR_APAGADO)
    l2.append(f"   ·   monitor_pro v{MONITOR_VERSION}", style=COR_APAGADO)
    l2.append("   [Q] sair", style=COR_APAGADO)

    for t in (l1, l2):
        t.no_wrap = True
        t.overflow = "ellipsis"
    return Group(l1, l2)


# ---------------------------------------------------------------------------
# Montagem da tela — orçamento de altura EXATO, mesmo princípio de monitor.py:
# nada aqui pode transbordar, o que sobra vai pro feed (elástico).
# ---------------------------------------------------------------------------
def _tela_apertada(largura: int, altura: int, n_abertas: int, n_simbolos: int) -> Group:
    """Fallback quando o conteúdo mínimo real (que depende de QUANTAS posições
    existem agora, não só da largura/altura) não cabe no espaço disponível —
    ex.: terminal na borda do piso estático, mas com mais posições abertas do
    que o normal. Nunca renderiza o layout cheio truncado/estourado; prefere
    admitir o limite, mesmo padrão do `monitor.py` original."""
    msg = Text(justify="center")
    msg.append("PIT WALL — terminal apertado demais pro estado atual\n\n", style="bold " + COR_AMARELO)
    msg.append(f"{n_abertas}/{n_simbolos} posições abertas precisam de mais altura do que "
                f"{largura}x{altura} oferece.\n", style=COR_NEUTRO)
    msg.append("Aumente a janela do terminal, ou use  ", style=COR_NEUTRO)
    msg.append("monitor.py", style=COR_CIANO)
    msg.append("  no lugar.", style=COR_NEUTRO)
    return Group(Panel(Align.center(msg), border_style=COR_AMARELO, padding=(1, 2)))


def montar(symbols: list[str], r: Retrato, feed: Feed, sessao: Sessao, agora: datetime,
           largura: int, altura: int, intervalo: float, cfg_leverage, versao_motor: str) -> Group:
    cheio = largura >= LARGURA_CHEIA
    _hero._cfg_leverage = cfg_leverage
    _hero._n_simbolos = len(symbols)

    n_abertas = len(r.posicoes)
    n_observ = len(symbols) - n_abertas

    cabecalho = _cabecalho(feed, agora, sessao)
    hero = _hero(r, feed, sessao, cheio)
    track = _track_status(r, feed, agora)
    grade = _tabela_grade(symbols, r, feed, sessao, cfg_leverage, cheio)
    observacao = _tabela_observacao(symbols, r, feed, sessao, cheio) if n_observ else None
    rodape = _rodape(feed, agora, 60.0, intervalo, versao_motor)

    # Orçamento EXATO — cada peça listada com a altura real que ela ocupa:
    #   cabeçalho(2, sem borda) + hero(conteúdo+2 de borda) + track(1+2)
    #   + título "posições"(1) + grade(2+n_abertas) + [título "observação"(1)
    #   + observação(2+n_observ)] + rodapé(2). O que sobra é do RACE CONTROL
    # (mínimo 3: 2 de borda + 1 evento) — se nem isso couber, desiste do
    # layout cheio e mostra o aviso de "apertado demais" em vez de estourar.
    # Altura real do CONTEÚDO do hero (sem borda) = max entre as 3 colunas:
    # cheio usa glifo gigante (label+5 linhas+sparkline+meta = 8) nas duas
    # primeiras colunas; compacto usa 1 linha só de valor (a 3ª coluna,
    # SESSÃO, é quem manda: 6 linhas nos dois formatos).
    altura_hero = 8 if cheio else 6
    gasto = 2 + (altura_hero + 2) + 3
    gasto += 1 + (2 + n_abertas)
    if observacao is not None:
        gasto += 1 + (2 + n_observ)
    gasto += 2  # rodapé

    RACE_MINIMO = 3
    if altura < gasto + RACE_MINIMO:
        return _tela_apertada(largura, altura, n_abertas, len(symbols))

    mostra_exposicao = cheio and (altura - gasto - RACE_MINIMO) >= (2 + len(symbols))
    if mostra_exposicao:
        exposicao = _exposicao(symbols, r)
        gasto += 2 + len(symbols)
    else:
        exposicao = None

    sobra_feed = max(RACE_MINIMO, altura - gasto)
    race = _race_control(feed, agora, sobra_feed - 2)

    partes: list = [cabecalho, hero, track]
    if exposicao is not None:
        partes.append(exposicao)
    if n_abertas:
        partes.append(Text(f" POSIÇÕES ABERTAS ({n_abertas}/{len(symbols)})", style="bold " + COR_TITULO))
    else:
        partes.append(Text(" NENHUMA POSIÇÃO ABERTA — mesa observando", style="bold " + COR_NEUTRO))
    partes.append(grade)
    if observacao is not None:
        partes.append(Text(f" EM OBSERVAÇÃO ({n_observ})", style="bold " + COR_TITULO))
        partes.append(observacao)
    partes.append(race)
    partes.append(rodape)

    if r.erro:
        partes.append(Text(f" ⚠ falha de coleta: {r.erro[:100]}", style=COR_VERMELHO))

    return Group(*partes)


# ---------------------------------------------------------------------------
# Coleta ao vivo
# ---------------------------------------------------------------------------
def _versao_motor() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                              capture_output=True, text=True, timeout=3, check=True)
        return out.stdout.strip() or "?"
    except Exception:  # noqa: BLE001
        return "?"


def _coleta(symbols: list[str], client, protection_state_mod) -> tuple[Retrato, str | None]:
    agora = datetime.now(timezone.utc)
    protecoes = protection_state_mod.load()

    try:
        posicoes = {p["symbol"]: p for p in client.fetch_open_positions() if p.get("symbol")}
        erro_pos = None
    except Exception as exc:  # noqa: BLE001
        posicoes, erro_pos = {}, str(exc)

    try:
        equity = client.fetch_balance_usdt()
        erro_saldo = None
    except Exception as exc:  # noqa: BLE001
        equity, erro_saldo = None, str(exc)

    precos: dict[str, dict] = {}
    for symbol in symbols:
        pos = posicoes.get(symbol)
        if pos and pos.get("markPrice"):
            precos[symbol] = {"last": float(pos["markPrice"]), "percentage": None}
            continue
        try:
            t = client.fetch_ticker(symbol)
            precos[symbol] = {"last": t.get("last"), "percentage": t.get("percentage")}
        except Exception:  # noqa: BLE001
            precos[symbol] = {"last": None, "percentage": None}

    try:
        kill = json.loads(KILL_SWITCH_PATH.read_text(encoding="utf-8")) if KILL_SWITCH_PATH.exists() else {}
    except (OSError, json.JSONDecodeError):
        kill = {}
    try:
        cooldowns = json.loads(COOLDOWN_PATH.read_text(encoding="utf-8")) if COOLDOWN_PATH.exists() else {}
    except (OSError, json.JSONDecodeError):
        cooldowns = {}

    upnl = sum(float(p.get("unrealizedPnl") or 0) for p in posicoes.values())
    erro = "; ".join(m for m in (erro_pos, erro_saldo) if m) or None

    r = Retrato(momento=agora, erro=erro, equity=equity, upnl=upnl, posicoes=posicoes,
                protecoes=protecoes, precos=precos, kill=kill, cooldowns=cooldowns)
    return r, erro


# ---------------------------------------------------------------------------
# Modo demonstração — dados falsos, nenhuma rede, nenhuma credencial.
# ---------------------------------------------------------------------------
def _demo_retrato(symbols: list[str], agora: datetime) -> Retrato:
    import random

    posicoes = {
        "BTC/USDT:USDT": {"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 0.0009,
                          "entryPrice": 64230.10, "markPrice": 64980.55, "notional": 58.48,
                          "unrealizedPnl": 0.68, "leverage": 2},
        "ETH/USDT:USDT": {"symbol": "ETH/USDT:USDT", "side": "short", "contracts": 0.031,
                          "entryPrice": 3412.80, "markPrice": 3398.10, "notional": 105.34,
                          "unrealizedPnl": 0.46, "leverage": 2},
        "BNB/USDT:USDT": {"symbol": "BNB/USDT:USDT", "side": "long", "contracts": 0.82,
                          "entryPrice": 586.40, "markPrice": 584.12, "notional": 478.98,
                          "unrealizedPnl": -1.87, "leverage": 2},
        "XRP/USDT:USDT": {"symbol": "XRP/USDT:USDT", "side": "short", "contracts": 17.0,
                          "entryPrice": 0.5021, "markPrice": 0.5142, "notional": 8.74,
                          "unrealizedPnl": -0.21, "leverage": 2},
    }
    protecoes = {
        "BTC/USDT:USDT": {"entry_price": 64230.10, "stop_price": 63588.40, "take_profit": 66410.90,
                          "side": "long", "trailing": True, "profile": "swing"},
        "ETH/USDT:USDT": {"entry_price": 3412.80, "stop_price": 3458.20, "take_profit": 3322.00,
                          "side": "short", "trailing": True, "profile": "swing"},
        "BNB/USDT:USDT": {"entry_price": 586.40, "stop_price": 579.90, "take_profit": 596.80,
                          "side": "long", "trailing": True, "profile": "swing"},
        "XRP/USDT:USDT": {"entry_price": 0.5021, "stop_price": 0.5168, "take_profit": 0.4790,
                          "side": "short", "trailing": False, "profile": "swing"},
    }
    precos = {s: {"last": posicoes[s]["markPrice"], "percentage": random.uniform(-1.5, 1.5)}
              for s in posicoes}
    for s in symbols:
        if s not in precos:
            precos[s] = {"last": 148.72, "percentage": -0.31}

    return Retrato(
        momento=agora, equity=298.27, upnl=sum(p["unrealizedPnl"] for p in posicoes.values()),
        posicoes=posicoes, protecoes=protecoes, precos=precos,
        kill={"halted": False, "reason": ""},
        cooldowns=({"SOL/USDT:USDT": {"cooldown_until": datetime.fromtimestamp(
            agora.timestamp() + 2520, tz=timezone.utc).isoformat()}}
            if "SOL/USDT:USDT" in symbols else {}),
    )


def _demo_feed(symbols: list[str], agora: datetime) -> Feed:
    """Feed 100% sintético — NUNCA lê `logs/audit.jsonl` real (diferente do
    Feed ao vivo, que sempre `semeia()` do arquivo). Timestamps deliberadamente
    dentro das últimas ~2h pra cair no filtro 'hoje UTC' e mostrar os
    agregados do dia (winrate/profit factor/melhor-pior trade) preenchidos."""
    feed = Feed()
    ts = lambda seg: datetime.fromtimestamp(agora.timestamp() - seg, tz=timezone.utc).isoformat()  # noqa: E731
    eventos = [
        {"event": "engine_start", "ts": ts(7200), "environment": "mainnet"},
        {"event": "order_executed", "ts": ts(6800), "symbol": "SOL/USDT:USDT", "side": "buy",
         "size": 3.1, "entry_price": 149.80, "stop_price": 148.10, "take_profit": 152.90},
        {"event": "trailing_stop_moved", "ts": ts(5400), "symbol": "BTC/USDT:USDT",
         "old_stop": 63900.00, "new_stop": 63212.10, "peak_price": 64510.20},
        {"event": "trade_closed", "ts": ts(5100), "symbol": "BTC/USDT:USDT", "side": "long",
         "entry_price": 61200.0, "exit_price": 61264.20, "size": 0.001, "pnl_usdt": 0.064,
         "reason": "take_profit", "exit_price_source": "tp_order_fill"},
        {"event": "order_executed", "ts": ts(4300), "symbol": "ETH/USDT:USDT", "side": "sell",
         "size": 0.031, "entry_price": 3412.80, "stop_price": 3458.20, "take_profit": 3322.00},
        {"event": "trade_closed", "ts": ts(3600), "symbol": "ETH/USDT:USDT", "side": "short",
         "entry_price": 3500.0, "exit_price": 3435.6, "size": 0.02, "pnl_usdt": 1.288,
         "reason": "take_profit", "exit_price_source": "tp_order_fill"},
        {"event": "order_executed", "ts": ts(2600), "symbol": "BNB/USDT:USDT", "side": "buy",
         "size": 0.82, "entry_price": 586.40, "stop_price": 579.90, "take_profit": 596.80},
        {"event": "trailing_stop_moved", "ts": ts(1200), "symbol": "ETH/USDT:USDT",
         "old_stop": 3470.00, "new_stop": 3458.20, "peak_price": 3398.10},
        {"event": "signal_vetoed", "ts": ts(600), "symbol": "XRP/USDT:USDT",
         "reason": "Exposição agregada excederia limite"},
        {"event": "trade_closed", "ts": ts(315), "symbol": "SOL/USDT:USDT", "side": "long",
         "entry_price": 149.80, "exit_price": 148.55, "size": 3.1, "pnl_usdt": -6.20,
         "reason": "stop_loss", "exit_price_source": "stop_order_fill"},
        {"event": "cooldown_triggered", "ts": ts(315), "symbol": "SOL/USDT:USDT",
         "consecutive_stops": 2, "cooldown_minutes": 60, "cooldown_until": ts(-2205)},
    ]
    for ev in eventos:
        feed._processa(ev, {})
    return feed


def _demo_sessao(symbols: list[str], agora: datetime) -> Sessao:
    import random
    sessao = Sessao()
    base = {"BTC/USDT:USDT": 64000, "ETH/USDT:USDT": 3420, "SOL/USDT:USDT": 148,
            "BNB/USDT:USDT": 588, "XRP/USDT:USDT": 0.505}
    for s in symbols:
        b = base.get(s, 100.0)
        preco = b
        hist = deque(maxlen=60)
        for _ in range(48):
            preco *= 1 + random.uniform(-0.004, 0.004)
            hist.append(preco)
        sessao.historico_precos[s] = hist
    equity = 280.0
    for _ in range(40):
        equity += random.uniform(-1.2, 1.6)
        sessao.historico_equity.append(equity)
    sessao.pico_equity = max(sessao.historico_equity)
    return sessao


def _checa_tamanho(console: Console) -> bool:
    if console.width < LARGURA_MINIMA or console.height < ALTURA_MINIMA:
        console.print(
            f"[bold red]Terminal pequeno demais para o Pit Wall "
            f"({console.width}x{console.height}, mínimo {LARGURA_MINIMA}x{ALTURA_MINIMA}).[/]\n"
            f"Este painel é deliberadamente denso — não existe versão legível dele numa "
            f"janela minúscula.\nUse o monitor simples no lugar:\n\n"
            f"  .venv\\Scripts\\python.exe monitor.py\n")
        return False
    return True


def main() -> None:
    ap = argparse.ArgumentParser(description="Monitor PRO — pit wall telemetry (só leitura).")
    ap.add_argument("--interval", type=float, default=5.0, help="segundos entre atualizações (padrão: 5)")
    ap.add_argument("--demo", action="store_true", help="dados falsos, sem rede/credencial")
    ap.add_argument("--uma-vez", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--largura", type=int, default=None, help=argparse.SUPPRESS)
    ap.add_argument("--altura", type=int, default=None, help=argparse.SUPPRESS)
    args = ap.parse_args()

    console = Console(width=args.largura, height=args.altura)
    if not _checa_tamanho(console):
        sys.exit(1)

    versao_motor = _versao_motor()

    if args.demo:
        agora = datetime.now(timezone.utc)
        symbols = ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT", "BNB/USDT:USDT", "XRP/USDT:USDT"]
        feed = _demo_feed(symbols, agora)
        sessao = _demo_sessao(symbols, agora)
        r = _demo_retrato(symbols, agora)
        sessao.atualiza(r.precos, r.equity)
        tela = montar(symbols, r, feed, sessao, agora, console.width, console.height,
                      args.interval, 2, versao_motor)
        if args.uma_vez:
            console.print(tela)
            return
        with Live(console=console, screen=True, auto_refresh=False) as live:
            try:
                while True:
                    agora = datetime.now(timezone.utc)
                    r = _demo_retrato(symbols, agora)
                    sessao.atualiza(r.precos, r.equity)
                    live.update(montar(symbols, r, feed, sessao, agora, console.width, console.height,
                                       args.interval, 2, versao_motor))
                    live.refresh()
                    time.sleep(1.0)
            except KeyboardInterrupt:
                pass
        print("Modo demonstração encerrado. Nenhum dado real foi lido.")
        return

    import config.settings as settings
    from src.execution import protection_state
    from src.exchange.bitget_client import BitgetClient

    console.print("Conectando à Bitget e lendo a trilha do robô...", style=COR_APAGADO)
    cfg = settings.load_risk_config()
    symbols = list(cfg["trading"]["symbols"])
    cfg_leverage = ((cfg.get("per_trade") or {}).get("max_leverage")) or "?"
    client = BitgetClient(settings.get_bitget_credentials())

    feed = Feed()
    feed.semeia(protection_state.load())
    sessao = Sessao()

    if args.uma_vez:
        # `Live(screen=True)` desenha no buffer ALTERNADO do terminal, que é
        # descartado ao sair do `with` — um `--uma-vez` dentro dele nunca
        # aparece em saída capturada (pipe/redirecionamento). Mesmo desvio já
        # usado no caminho `--demo`: imprime direto, sem tela alternada.
        agora = datetime.now(timezone.utc)
        r, erro = _coleta(symbols, client, protection_state)
        feed.atualiza(r.protecoes)
        (feed.registra_falha_coleta(erro, agora) if erro else feed.registra_coleta_ok())
        sessao.atualiza(r.precos, r.equity)
        console.print(montar(symbols, r, feed, sessao, agora, console.width, console.height,
                             args.interval, cfg_leverage, versao_motor))
        return

    try:
        with Live(console=console, screen=True, auto_refresh=False) as live:
            while True:
                agora = datetime.now(timezone.utc)
                r, erro = _coleta(symbols, client, protection_state)
                feed.atualiza(r.protecoes)
                if erro:
                    feed.registra_falha_coleta(erro, agora)
                else:
                    feed.registra_coleta_ok()
                sessao.atualiza(r.precos, r.equity)
                live.update(montar(symbols, r, feed, sessao, agora, console.width, console.height,
                                   args.interval, cfg_leverage, versao_motor))
                live.refresh()
                time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    print("Monitor PRO encerrado. O motor continua como estava — este painel nunca o toca.")


if __name__ == "__main__":
    main()
