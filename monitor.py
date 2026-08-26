"""Monitor ao vivo do motor, no próprio terminal — sem barra de rolagem.

A cada atualização a tela inteira é REESCRITA no lugar (buffer alternado do
terminal, como `htop`/`less`) em vez de imprimir linha após linha: nunca
acumula histórico pra rolar, sempre mostra o estado ATUAL.

SÓ LEITURA — mesma garantia de `src/supervision/state_reader.py` e do MCP:
nunca cria, cancela ou modifica ordem, nunca escreve em `state/control.json`.
Fontes de dado:
  - BitgetClient (cotação/posições/saldo AO VIVO, direto na exchange)
  - state/spot_protections.json (stop/alvo/trailing rastreados por símbolo)
  - state/kill_switch_state.json / cooldown_state.json
  - logs/audit.jsonl (sinal mais recente por símbolo, atividade recente,
    contagem de quantas vezes o trailing já moveu a posição atual)

Roda em paralelo ao motor — é um processo INDEPENDENTE, só observa.

    .venv\\Scripts\\python.exe monitor.py [--interval N]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# UTF-8 sempre (mesmo fix já aplicado em run_backtest.py/run_walkforward.py):
# o console do Windows abre em cp1252 por padrão, e os símbolos usados aqui
# (●, █, ▲...) quebrariam com UnicodeEncodeError na primeira atualização.
sys.stdout.reconfigure(encoding="utf-8")

from rich.align import Align  # noqa: E402
from rich.console import Console, Group  # noqa: E402
from rich.live import Live  # noqa: E402
from rich.panel import Panel  # noqa: E402
from rich.table import Table  # noqa: E402
from rich.text import Text  # noqa: E402

import config.settings as settings  # noqa: E402
from src.exchange.bitget_client import BitgetClient  # noqa: E402
from src.execution import protection_state  # noqa: E402

AUDIT_PATH = ROOT / "logs" / "audit.jsonl"
KILL_SWITCH_PATH = ROOT / "state" / "kill_switch_state.json"
COOLDOWN_PATH = ROOT / "state" / "cooldown_state.json"

MONITOR_VERSION = "1.1"


# Eventos que entram no feed de "atividade recente", traduzidos abaixo.
EVENTOS_FEED = {
    "order_executed", "trade_closed", "trailing_stop_moved",
    "cooldown_triggered", "cooldown_reset", "kill_switch_tripped",
    "kill_switch_reset", "naked_position_close", "naked_position_close_failed",
    "symbol_cycle_error", "cycle_error", "engine_crash_restart",
    "engine_supervisor_giveup", "engine_start", "engine_stop",
    "perp_close_reconcile_deferred",
}
EVENTOS_SINAL = {"signal_approved", "signal_vetoed"}


def _curto(symbol: str) -> str:
    """'BTC/USDT:USDT' -> 'BTC'."""
    return symbol.split("/")[0]


def _fmt_preco(v) -> str:
    if v is None:
        return "—"
    v = float(v)
    if v >= 1000:
        return f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    if v >= 1:
        return f"{v:,.4f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f"{v:.6f}"


def _fmt_usd(v, signed: bool = True) -> str:
    if v is None:
        return "—"
    v = float(v)
    sinal = "+" if (signed and v >= 0) else ""
    return f"{sinal}{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _fmt_pct(v) -> str:
    if v is None:
        return "—"
    sinal = "+" if v >= 0 else ""
    return f"{sinal}{v:.2f}%".replace(".", ",")


def _idade(ts_iso: str | None, agora: datetime) -> str:
    if not ts_iso:
        return "?"
    try:
        dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00"))
    except ValueError:
        return "?"
    seg = (agora - dt).total_seconds()
    if seg < 60:
        return f"{int(seg)}s"
    if seg < 3600:
        return f"{int(seg // 60)}min"
    if seg < 86400:
        h = seg / 3600
        return f"{h:.1f}h"
    return f"{seg / 86400:.1f}d"


LARGURA_PCT = 5          # " 100%" — o sufixo tem largura fixa em qualquer caso
# Mínimo: 3 blocos + " 27%" = 8 colunas, pra que o PERCENTUAL sobreviva num
# terminal apertado (a barra vira decoração, o número é o dado).
GAUGE_MIN_BLOCOS = 3
# Teto ANUNCIADO à tabela (via __rich_measure__). Com expand=True o rich
# reparte a sobra de largura em proporção ao máximo de cada coluna — anunciar
# um teto alto demais faz esta coluna sugar a folga da tabela inteira e
# espremer Cotação/Stop/Alvo. 21 blocos já lê bem e é a largura do próprio
# cabeçalho ("Progresso (stop→alvo)"), que é o piso da coluna de qualquer jeito.
GAUGE_MAX_ANUNCIADO = 21
# Teto de DESENHO: se mesmo assim a coluna receber mais que o anunciado, a
# barra acompanha em vez de deixar buraco morto à direita.
GAUGE_MAX_BLOCOS = 60


class Gauge:
    """Barra entre STOP (0%, perigo) e ALVO (100%, lucro), do tamanho da COLUNA.

    Antes eram 10 blocos fixos. O cabeçalho "Progresso (stop→alvo)" tem 21
    caracteres, então a coluna nunca ficava menor que isso — e a barra de 14
    (10 blocos + " 27%") deixava um buraco morto de 7 colunas em toda linha,
    numa tabela que já disputa cada caractere de largura.

    Um `Text` não tem como saber quanto espaço recebeu; um renderable, sim: o
    rich passa a largura disponível em `options.max_width` na hora de desenhar,
    e `__rich_measure__` diz de quanto ele precisa no mínimo/máximo pra tabela
    dimensionar a coluna. Com isso a barra passa a ocupar exatamente o que a
    coluna tem, em qualquer largura de terminal."""

    def __init__(self, preco, stop, alvo, side: str) -> None:
        if preco is None or stop is None or not alvo or stop == alvo:
            self.pct = None
        elif side == "short":
            self.pct = max(0.0, min(1.0, (stop - preco) / (stop - alvo)))
        else:
            self.pct = max(0.0, min(1.0, (preco - stop) / (alvo - stop)))

    def __rich_measure__(self, console, options):
        from rich.measure import Measurement
        if self.pct is None:
            return Measurement(1, 1)
        return Measurement(GAUGE_MIN_BLOCOS + LARGURA_PCT, GAUGE_MAX_ANUNCIADO + LARGURA_PCT)

    def __rich_console__(self, console, options):
        if self.pct is None:
            yield Text("—", style="dim")
            return
        blocos = max(GAUGE_MIN_BLOCOS, min(GAUGE_MAX_BLOCOS, options.max_width - LARGURA_PCT))
        cheio = round(self.pct * blocos)
        cor = "red" if self.pct < 0.25 else ("yellow" if self.pct < 0.6 else "green")
        barra = Text(no_wrap=True, overflow="crop")
        barra.append("█" * cheio, style=cor)
        barra.append("░" * (blocos - cheio), style="grey37")
        barra.append(f" {self.pct * 100:>3.0f}%", style=cor)
        yield barra


class Feed:
    """Lê logs/audit.jsonl de forma incremental (só as linhas NOVAS a cada
    ciclo) e mantém em memória: (a) o último sinal por símbolo, (b) um feed
    curto de atividade recente, (c) quantas vezes o trailing já moveu a
    posição ATUAL de cada símbolo (zera se o stop_id mudar — posição nova).
    Evita reler o arquivo inteiro (milhares de linhas) a cada atualização."""

    def __init__(self) -> None:
        self._offset = 0
        self.ultimo_sinal: dict[str, dict] = {}
        self.recentes: deque[dict] = deque(maxlen=8)
        self.trailing_count: dict[str, int] = {}
        self.ultimo_evento_ts: str | None = None
        self.ultimo_engine_start: dict | None = None
        self.ultimo_engine_stop: dict | None = None
        self.hoje_pnl: float = 0.0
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
            ts = ev.get("ts", "")
            try:
                d = datetime.fromisoformat(ts.replace("Z", "+00:00")).date()
            except ValueError:
                d = None
            if d == self._hoje_utc:
                self.hoje_pnl += float(ev["pnl_usdt"])

    def registra_falha_coleta(self, mensagem: str, agora: datetime) -> None:
        """Chamado pelo `render()` quando a leitura AO VIVO na exchange (posição/
        saldo) falha neste ciclo — não é o motor que caiu, é o PRÓPRIO monitor que
        não conseguiu coletar. Só empilha uma linha nova em "atividade recente" na
        TRANSIÇÃO ok→falha (senão cada refresh de 5s duplicaria a mesma linha)."""
        if not self._falha_coleta_ativa:
            self._falha_coleta_ativa = True
            self.recentes.append({
                "event": "monitor_bug", "ts": agora.isoformat(), "mensagem": mensagem,
            })

    def registra_coleta_ok(self) -> None:
        self._falha_coleta_ativa = False

    def atualiza(self, protecoes_atuais: dict[str, dict]) -> None:
        if datetime.now(timezone.utc).date() != self._hoje_utc:
            self._hoje_utc = datetime.now(timezone.utc).date()
            self.hoje_pnl = 0.0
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
        """Primeira leitura: o arquivo INTEIRO (mesma escolha de
        `state_reader._read_audit()` — poucos ms mesmo com dezenas de
        milhares de linhas, e é custo de UMA vez só, não por ciclo), pra já
        abrir com sinal/atividade/contagem de trailing preenchidos em vez de
        uma tela vazia até o próximo evento real acontecer.

        Um corte por linha aqui (ex.: só as últimas N) já foi tentado e
        descartado: `_processa` só conta um `trailing_stop_moved` pro total
        de um símbolo se o `stop_id` do evento bate com o da proteção ATUAL
        — ou seja, precisa alcançar o `order_executed` que abriu essa
        posição pra contar certo desde o início. Numa posição aberta há
        mais de 1 dia (comum neste projeto — trailing move é raro, o
        símbolo pode passar dias sem stop novo), um corte de milhares de
        linhas ainda fica AQUÉM do order_executed, e o contador sai errado
        silenciosamente (medido: cortar nas últimas 4000 linhas subestimou
        o trailing do ETH em 2 movimentos reais)."""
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


TRADUCAO_EVENTO = {
    "order_executed": lambda e: f"[green]entrada[/] {_curto(e['symbol'])} {e.get('side','')} @ {_fmt_preco(e.get('entry_price'))}",
    "trade_closed": lambda e: (
        f"[{'green' if (e.get('pnl_usdt') or 0) >= 0 else 'red'}]fechou[/] "
        f"{_curto(e['symbol'])} ({e.get('reason','?')}) pnl={_fmt_usd(e.get('pnl_usdt'))}"
    ),
    # `breakeven_floor` (25/08/2026): distingue o trailing normal do PISO DE
    # BREAKEVEN (stop travado na entrada + as duas taxas). Eventos antigos não
    # têm o campo e caem no rótulo de sempre.
    "trailing_stop_moved": lambda e: (
        f"[cyan]{'breakeven' if e.get('breakeven_floor') else 'trailing'}[/] "
        f"{_curto(e['symbol'])} stop {_fmt_preco(e.get('old_stop'))}→{_fmt_preco(e.get('new_stop'))}"
    ),
    "cooldown_triggered": lambda e: f"[yellow]cooldown[/] {_curto(e['symbol'])} por {e.get('cooldown_minutes','?')}min",
    "cooldown_reset": lambda e: f"[cyan]cooldown liberado[/] {_curto(e['symbol'])}",
    "kill_switch_tripped": lambda e: f"[bold red]KILL SWITCH DISPAROU[/] {e.get('reason','')}",
    "kill_switch_reset": lambda e: "[bold cyan]kill switch resetado[/]",
    "naked_position_close": lambda e: f"[yellow]fechamento de emergência[/] {_curto(e.get('symbol','?'))}",
    "naked_position_close_failed": lambda e: f"[bold red]POSIÇÃO SEM PROTEÇÃO[/] {_curto(e.get('symbol','?'))}",
    "symbol_cycle_error": lambda e: f"[red]erro[/] {_curto(e.get('symbol','?'))}: {str(e.get('error',''))[:60]}",
    "cycle_error": lambda e: f"[red]erro de ciclo[/]: {str(e.get('error',''))[:60]}",
    "engine_crash_restart": lambda e: "[red]motor caiu e reiniciou sozinho[/]",
    "engine_supervisor_giveup": lambda e: "[bold red]MOTOR PAROU — supervisor desistiu de reiniciar[/]",
    "engine_start": lambda e: f"[green]motor ligou[/] ({e.get('environment','?')})",
    "engine_stop": lambda e: f"[yellow]motor desligou[/] ({e.get('reason','?')})",
    "perp_close_reconcile_deferred": lambda e: f"[dim]{_curto(e.get('symbol','?'))}: fechamento incerto, adiado ({e.get('reason','')})[/]",
    "monitor_bug": lambda e: f"[bold red]BUG[/] falha coletando dados da exchange: {str(e.get('mensagem',''))[:70]}",
}


def _traduz(ev: dict, agora: datetime) -> Text:
    fn = TRADUCAO_EVENTO.get(ev.get("event"))
    corpo = fn(ev) if fn else ev.get("event", "?")
    linha = f"[dim]{_idade(ev.get('ts'), agora):>5}[/] {corpo}"
    return Text.from_markup(linha)


def _painel_cabecalho(feed: Feed, saldo: dict, kill: dict, cooldowns: dict, agora: datetime,
                       falha_coleta: str | None) -> Panel:
    # Estado DECLARADO do motor: o último engine_start/engine_stop na trilha,
    # o que quer que tenha acontecido por último — nunca a idade de um evento
    # qualquer (achado em 25/08/2026: "ligado há Xmin" e o farol "PARADO"
    # discordando entre si, porque cada um usava uma fonte diferente).
    start_ts = (feed.ultimo_engine_start or {}).get("ts")
    stop_ts = (feed.ultimo_engine_stop or {}).get("ts")
    motor_ligado = bool(start_ts) and (not stop_ts or start_ts > stop_ts)
    amb = (feed.ultimo_engine_start or {}).get("environment", "?")

    seg_evento = None
    if feed.ultimo_evento_ts:
        try:
            dt = datetime.fromisoformat(feed.ultimo_evento_ts.replace("Z", "+00:00"))
            seg_evento = (agora - dt).total_seconds()
        except ValueError:
            pass

    if falha_coleta:
        # O MONITOR não conseguiu ler a exchange agora — não diz nada sobre o
        # motor em si (ele é um processo à parte). Nunca reportar PARADO/LIGADO
        # com base em dado que não foi coletado de verdade.
        status = Text(f"○ CARREGANDO (falha lendo a exchange: {falha_coleta[:60]})", style="bold grey62")
    elif motor_ligado:
        if seg_evento is not None and seg_evento >= 300:
            # Motor nunca auditou um engine_stop, mas também não escreve nada
            # na trilha há minutos — pode ter travado/caído sem deixar rastro
            # (o mesmo risco de "silêncio não é sucesso" já documentado no
            # CLAUDE.md). Continua contado como ligado (é o que a trilha diz),
            # mas com aviso em vez do verde comum.
            status = Text(f"● LIGADO (sem eventos há {_idade(feed.ultimo_evento_ts, agora)} — pode ter travado)",
                          style="bold yellow")
        else:
            status = Text("● LIGADO", style="bold green")
    else:
        status = Text("○ PARADO", style="bold red")

    if motor_ligado:
        estado_txt = f"ligado há: {_idade(start_ts, agora)}"
    elif stop_ts:
        estado_txt = f"desligado há: {_idade(stop_ts, agora)}"
    else:
        estado_txt = "estado: ?"

    ks_txt = Text("livre", style="green") if not kill.get("halted") else Text(
        f"TRAVADO ({kill.get('reason','')})", style="bold red")

    cds = [s for s, c in cooldowns.items() if c.get("cooldown_until")]
    cd_txt = Text(", ".join(_curto(s) for s in cds), style="yellow") if cds else Text("livre", style="green")

    equity = saldo.get("equity")
    upnl = saldo.get("upnl_total")
    upnl_pct = (upnl / equity * 100) if (equity and upnl is not None and equity) else None

    linha1 = Text()
    linha1.append_text(status)
    linha1.append(f"   ambiente: {amb}   {estado_txt}   ")
    linha1.append("kill switch: ")
    linha1.append_text(ks_txt)
    linha1.append("   cooldown: ")
    linha1.append_text(cd_txt)

    linha2 = Text()
    linha2.append(f"Equity: {_fmt_usd(equity, signed=False)} USDT   ")
    linha2.append("uPnL aberto: ")
    linha2.append(f"{_fmt_usd(upnl)} ({_fmt_pct(upnl_pct)})", style="green" if (upnl or 0) >= 0 else "red")
    linha2.append("   PnL realizado hoje: ")
    linha2.append(f"{_fmt_usd(feed.hoje_pnl)}", style="green" if feed.hoje_pnl >= 0 else "red")

    return Panel(Group(linha1, linha2), title="Bitget Auto Trader — monitor ao vivo", border_style="cyan")


def _resultado_em(nivel, entrada, contratos, side: str) -> float | None:
    """Quanto ENTRA (positivo) ou SAI (negativo) da conta se o preço encostar
    em `nivel`, medido desde a entrada.

    É a mesma informação que "Stop: 79.544,59" já dava, traduzida pra unidade
    em que a pessoa de fato decide. Um preço só vira risco depois de uma conta
    de cabeça com o tamanho da posição — e essa conta muda por símbolo (0,0009
    BTC e 17 XRP não doem igual), então ninguém faz de relance.

    Em SHORT o sinal inverte: preço menor que a entrada é lucro. NÃO desconta
    a taxa da corretora (~0,06% por perna) — é aproximação de propósito, o que
    importa aqui é a ordem de grandeza."""
    if not nivel or not entrada or not contratos:
        return None
    direcao = 1.0 if side == "long" else -1.0
    return (float(nivel) - float(entrada)) * float(contratos) * direcao


def _celula_nivel(nivel, entrada, contratos, side: str) -> Text:
    """Preço do stop/alvo com a consequência em USDT colada do lado."""
    celula = Text(_fmt_preco(nivel))
    resultado = _resultado_em(nivel, entrada, contratos, side)
    if resultado is not None:
        celula.append(f"  {_fmt_usd(resultado)}", style="green" if resultado >= 0 else "red")
    return celula


def _tabela_simbolos(symbols: list[str], precos: dict, posicoes: dict, protecoes: dict,
                      feed: Feed, cfg_leverage: int) -> Table:
    t = Table(expand=True, border_style="grey37")
    for col, justify in (("Símb.", "left"), ("Cotação", "right"), ("Posição", "center"),
                         ("Entrada", "right"), ("Stop → perde", "right"), ("Alvo → ganha", "right"),
                         ("Progresso (stop→alvo)", "left"), ("Alav.", "center"),
                         ("Trailing", "center"), ("uPnL", "right"), ("Sinal / status", "left")):
        t.add_column(col, justify=justify)

    for symbol in symbols:
        curto = _curto(symbol)
        preco = precos.get(symbol)
        pos = posicoes.get(symbol)
        prot = protecoes.get(symbol)

        if pos:
            side = pos.get("side", "long")
            pill = Text(" LONG " if side == "long" else " SHORT ",
                        style="bold black on green" if side == "long" else "bold black on red")
            entrada = prot.get("entry_price") if prot else pos.get("entryPrice")
            stop = prot.get("stop_price") if prot else None
            alvo = prot.get("take_profit") if prot else None
            lev = pos.get("leverage")
            if not lev:
                alav = "?"
            else:
                alav = f"{lev:.0f}x" if float(lev).is_integer() else f"{lev}x"
            trail_n = feed.trailing_count.get(symbol, 0)
            trailing_txt = (f"▲ {trail_n}x" if trail_n else "ainda não") if (prot or {}).get("trailing") else "desligado"
            upnl = pos.get("unrealizedPnl")
            notional = pos.get("notional") or 0
            upnl_pct = (upnl / notional * 100) if (upnl is not None and notional) else None
            upnl_txt = Text(f"{_fmt_usd(upnl)} ({_fmt_pct(upnl_pct)})",
                             style="green" if (upnl or 0) >= 0 else "red")
            perfil = (prot or {}).get("profile") or "?"
            status = Text(f"aberta ({perfil})", style="dim")
            gauge = Gauge(preco, stop, alvo, side)
        else:
            pill = Text(" — ", style="dim")
            entrada = stop = alvo = None
            alav = f"cfg: {cfg_leverage}x"
            trailing_txt = "—"
            upnl_txt = Text("—", style="dim")
            gauge = Text("—", style="dim")
            sinal = feed.ultimo_sinal.get(symbol)
            if not sinal:
                status = Text("sem sinal ainda", style="dim")
            elif sinal.get("event") == "signal_approved":
                status = Text(f"{sinal.get('direction','?').upper()} aprovado (aguardando execução)", style="cyan")
            else:
                motivo = sinal.get("reason", "?")
                if "FLAT" in motivo:
                    status = Text("FLAT — sem sinal", style="dim")
                else:
                    status = Text(f"vetado: {motivo}"[:48], style="yellow")

        # Tamanho real da posição: `contracts` vem da exchange; `size` do
        # arquivo de proteção é o fallback (posição rastreada mas ausente da
        # leitura deste ciclo). Sem ele a conta em USDT não sai, e a célula
        # degrada sozinha pro preço puro, como era antes.
        contratos = (pos or {}).get("contracts") or (prot or {}).get("size") or 0
        lado = (pos or {}).get("side", "long")

        t.add_row(
            curto, _fmt_preco(preco), pill, _fmt_preco(entrada),
            _celula_nivel(stop, entrada, contratos, lado),
            _celula_nivel(alvo, entrada, contratos, lado),
            gauge, alav, trailing_txt, upnl_txt, status,
        )
    return t


def _painel_atividade(feed: Feed, agora: datetime) -> Panel:
    if not feed.recentes:
        corpo = Text("(nenhum evento relevante ainda)", style="dim")
    else:
        linhas = [_traduz(e, agora) for e in reversed(feed.recentes)]
        corpo = Group(*linhas)
    return Panel(corpo, title="Atividade recente (últimos 8 eventos)", border_style="grey37")


def render(symbols: list[str], client: BitgetClient, cfg: dict, feed: Feed) -> Group:
    agora = datetime.now(timezone.utc)

    protecoes = protection_state.load()

    try:
        posicoes_lista = client.fetch_open_positions()
        posicoes = {p["symbol"]: p for p in posicoes_lista if p.get("symbol")}
        erro_posicoes = None
    except Exception as exc:  # noqa: BLE001
        posicoes, erro_posicoes = {}, str(exc)

    try:
        equity = client.fetch_balance_usdt()
        erro_saldo = None
    except Exception as exc:  # noqa: BLE001
        equity, erro_saldo = None, str(exc)

    upnl_total = sum(float(p.get("unrealizedPnl") or 0) for p in posicoes.values())
    saldo = {"equity": equity, "upnl_total": upnl_total}

    precos: dict[str, float | None] = {}
    for symbol in symbols:
        if symbol in posicoes and posicoes[symbol].get("markPrice"):
            precos[symbol] = posicoes[symbol]["markPrice"]
            continue
        try:
            precos[symbol] = client.fetch_ticker(symbol).get("last")
        except Exception:  # noqa: BLE001
            precos[symbol] = None

    feed.atualiza(protecoes)

    falha_coleta = None
    if erro_posicoes or erro_saldo:
        falha_coleta = "; ".join(m for m in (erro_posicoes, erro_saldo) if m)
        feed.registra_falha_coleta(falha_coleta, agora)
    else:
        feed.registra_coleta_ok()

    try:
        kill = json.loads(KILL_SWITCH_PATH.read_text(encoding="utf-8")) if KILL_SWITCH_PATH.exists() else {}
    except (OSError, json.JSONDecodeError):
        kill = {}
    try:
        cooldowns = json.loads(COOLDOWN_PATH.read_text(encoding="utf-8")) if COOLDOWN_PATH.exists() else {}
    except (OSError, json.JSONDecodeError):
        cooldowns = {}

    cfg_leverage = ((cfg.get("per_trade") or {}).get("max_leverage")) or "?"

    partes = [
        _painel_cabecalho(feed, saldo, kill, cooldowns, agora, falha_coleta),
        _tabela_simbolos(symbols, precos, posicoes, protecoes, feed, cfg_leverage),
        _painel_atividade(feed, agora),
    ]
    avisos = []
    if erro_posicoes:
        avisos.append(f"[red]falha lendo posições: {erro_posicoes}[/]")
    if erro_saldo:
        avisos.append(f"[red]falha lendo saldo: {erro_saldo}[/]")
    if avisos:
        partes.append(Panel(Text.from_markup("\n".join(avisos)), border_style="red"))
    partes.append(Align.center(Text(
        "Ctrl+C pra sair — este monitor é só leitura, não mexe no motor.", style="dim")))
    partes.append(Align.center(Text(
        f"Criado por Wonder BOAT | WonderHUB.AI — monitor v{MONITOR_VERSION} · motor auto trader AI",
        style="dim")))
    return Group(*partes)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--interval", type=float, default=5.0, help="segundos entre atualizações (padrão: 5)")
    args = ap.parse_args()

    cfg = settings.load_risk_config()
    symbols = list(cfg["trading"]["symbols"])
    client = BitgetClient(settings.get_bitget_credentials())

    feed = Feed()
    feed.semeia(protection_state.load())

    console = Console()
    with Live(console=console, screen=True, auto_refresh=False) as live:
        try:
            while True:
                live.update(render(symbols, client, cfg, feed))
                live.refresh()
                time.sleep(args.interval)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
