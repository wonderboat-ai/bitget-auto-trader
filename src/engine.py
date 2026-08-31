"""Loop principal — integra dados -> estratégia -> risco -> execução.

Fluxo de cada ciclo:
  1. Reconcilia estado da conta a partir da EXCHANGE (fonte da verdade).
  2. Avalia saúde do portfólio (drawdown / kill switch).
  3. Para cada símbolo/perfil: monta snapshot, gera sinal, valida no risco, executa.

Fase 1: estratégia determinística + DRY_RUN por padrão. Trocar para execução real
e plugar o Claude na geração de sinal são passos posteriores e deliberados.
"""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone

from config.settings import (
    get_bitget_credentials,
    get_environment,
    get_log_level,
    get_market_type,
    load_risk_config,
)
from src.context.providers import (
    BybitDerivativesProvider,
    ContextAggregator,
    DossierMacroProvider,
    DossierOnChainProvider,
)
from src.data.market_data import build_snapshot
from src.exchange.bitget_client import SPOT_DUST_USDT, BitgetClient
from src.execution import protection_state
from src.execution.executor import Executor
from src.logger import audit, get_logger
from src.risk.risk_manager import PortfolioState, RiskManager
from src.strategy.deterministic import DeterministicStrategy, StrategyParams
from src.strategy.signal import (TRAIL_MIN_STEP_PCT, breakeven_armado,
                                 breakeven_price)

log = get_logger("engine", get_log_level())


class Engine:
    def __init__(self, dry_run: bool = True) -> None:
        # Guardado aqui (não só repassado ao Executor) porque _check_spot_exits
        # fala direto com self.client, fora do Executor — precisa do próprio
        # gate de dry_run pra nunca mandar ordem real fora do fluxo --live.
        self.dry_run = dry_run
        self.cfg = load_risk_config()
        # "perp" | "spot" (decisão #E de 15/07/2026). Uma única leitura aqui
        # governa client (endpoints), executor (mecânica de ordem) e mapeamento
        # de símbolos; o RiskManager lê a MESMA chave do YAML por conta própria.
        self.market_type = get_market_type(self.cfg)
        if self.market_type == "spot":
            # Recusa ALTA, no boot, em vez de deixar o motor subir e descobrir
            # o problema no meio de uma operação. O caminho spot não foi
            # portado para a Bitget: `fetch_spot_holdings`/`fetch_free_base`
            # são stubs que levantam, e a Bitget nem aceita stop/take-profit em
            # spot pela API. Sem este guard, o motor abriria posição e só
            # falharia na hora de proteger — exatamente o cenário que a regra
            # "nunca posição nua" existe para impedir.
            raise RuntimeError(
                "market.type: 'spot' não é suportado na Bitget por este projeto. "
                "Use 'perp' em config/risk_config.yaml."
            )
        self.client = BitgetClient(get_bitget_credentials())
        # environment= habilita limiares específicos de testnet no risco (YAML).
        self.risk = RiskManager(self.cfg, environment=get_environment())
        self.executor = Executor(self.client, dry_run=dry_run,
                                 market_type=self.market_type)
        # macro/on-chain vindo do dossiê diário (dossier_fetch.py) + derivativos
        # em tempo real direto da Bybit (decisão #G, 18/07 — implementado
        # 22/07). Se uma fonte estiver ausente/desatualizada/fora do ar, o
        # provider volta {} sozinho — nunca derruba o ciclo. Hoje isso é
        # inerte: decision.strategy ainda é "deterministic" (não lê
        # snap.context); só passa a valer quando a Fase 3 (LLMStrategy) for
        # ligada no YAML.
        self.context = ContextAggregator([
            DossierMacroProvider(),
            DossierOnChainProvider(),
            BybitDerivativesProvider(self.client),
        ])

        # Camada de decisão escolhida no config: "deterministic" ou "llm".
        self._decision_cfg = self.cfg.get("decision", {"strategy": "deterministic"})
        self._llm_client_fn = None  # criado sob demanda quando strategy=llm
        self._strategies: dict[str, object] = {}

        self._day_start_equity: float | None = None
        self._day_start_date = None  # dia UTC a que o day_start_equity se refere
        self._peak_equity: float = 0.0
        self._open_symbols: set[str] = set()  # símbolos com posição na exchange
        # Gate de candle da camada LLM (preparo da Fase 3): guarda o ts do
        # último candle FECHADO já decidido por (símbolo, perfil). Com a
        # correção do candle em formação, a decisão só muda na virada — chamar
        # o Claude a cada ciclo de ~65s desperdiçaria ~14 de 15 chamadas pagas
        # devolvendo o mesmo sinal. A estratégia determinística NÃO usa o gate
        # (barata, e o comportamento por ciclo é o validado no soak de 15/07).
        self._last_decided_candle: dict[tuple[str, str], int] = {}

    def _market_symbol(self, symbol: str) -> str:
        """Mapeia o símbolo do YAML para a modalidade ativa.

        O YAML guarda o formato de perpétuo ("BTC/USDT:USDT"); em spot o par
        CCXT é só "BTC/USDT". Mapear aqui evita manter duas listas de símbolos
        que poderiam divergir."""
        return symbol.split(":")[0] if self.market_type == "spot" else symbol

    def _build_strategy(self, profile_name: str):
        """Cria (uma vez por perfil) a estratégia conforme o config."""
        if profile_name in self._strategies:
            return self._strategies[profile_name]

        mode = self._decision_cfg.get("strategy", "deterministic")
        if mode == "llm":
            from src.strategy.llm_strategy import LLMStrategy, anthropic_client_fn
            llm_cfg = self._decision_cfg.get("llm", {})
            if self._llm_client_fn is None:
                self._llm_client_fn = anthropic_client_fn(
                    model=llm_cfg.get("model", "claude-sonnet-5"),
                    temperature=float(llm_cfg.get("temperature", 0.2)),
                )
            strat = LLMStrategy(
                profile_name,
                client_fn=self._llm_client_fn,
                min_conviction=float(llm_cfg.get("min_conviction", 0.6)),
                market_type=self.market_type,
            )
        else:
            # Chaves OPCIONAIS de decision.deterministic no YAML (20/07/2026):
            # exit_on_signal/trailing. Ausentes -> defaults (False) -> live
            # idêntico ao validado. Ligar é decisão do Lucas via YAML, nunca
            # default de código.
            det_cfg = self._decision_cfg.get("deterministic") or {}
            strat = DeterministicStrategy(profile_name, params=StrategyParams(
                exit_on_signal=bool(det_cfg.get("exit_on_signal", False)),
                trailing=bool(det_cfg.get("trailing", False)),
            ))

        self._strategies[profile_name] = strat
        return strat

    @staticmethod
    def _extract_open_symbols(positions: list[dict]) -> set[str]:
        """Extrai o conjunto de símbolos de uma lista de posições (mesmo
        shape que fetch_open_positions/fetch_spot_holdings devolvem).
        Isolada em função própria (bug #3, 25/08/2026 — achado na revisão
        adversarial do fix): antes, run_once() e _portfolio_state tinham
        cada um a SUA PRÓPRIA cópia desta expressão — um erro de digitação
        na cópia de run_once() (ex.: chave errada) produziria um conjunto
        vazio, `_check_perp_exits` trataria toda posição real rastreada como
        fechada no PRÓXIMO ciclo ao vivo, e NENHUM teste da suíte pegaria
        isso (comprovado ao vivo pela revisão: mutar a chave nesse ponto não
        derrubou nenhum teste, porque todo run_once() de teste alimenta
        fetch_open_positions() com lista vazia ou nunca passa por ali). Com
        uma única cópia, o teste que já cobre _portfolio_state cobre as duas
        chamadas.
        """
        return {str(p.get("symbol")) for p in positions if p.get("symbol")}

    def _portfolio_state(self, positions: list[dict] | None = None) -> PortfolioState:
        equity = self.client.fetch_balance_usdt()
        if self.market_type == "spot":
            # Spot não tem posições — tem saldo de moeda. O client devolve os
            # holdings no MESMO shape de posição para o resto do fluxo
            # (exclusividade, limites, notional) não precisar de dois caminhos.
            symbols = [self._market_symbol(s) for s in self.cfg["trading"]["symbols"]]
            positions = self.client.fetch_spot_holdings(symbols)
        elif positions is None:
            # `positions` (bug #3, 25/08/2026): run_once() pode passar um
            # snapshot JÁ LIDO por _check_perp_exits neste mesmo ciclo —
            # reusar evita uma 2ª chamada de rede E garante que a mesma
            # fotografia da exchange decide fechamento E entrada nova. Sem
            # `positions` explícito (chamada avulsa, como todo teste desta
            # suíte já faz), o comportamento é IDÊNTICO ao de sempre: busca
            # sozinho.
            positions = self.client.fetch_open_positions()
        self._open_symbols = self._extract_open_symbols(positions)

        # 'Diário' de verdade: na virada do dia UTC, o marco zero do drawdown
        # diário é refeito. Antes, o marco ficava preso no equity do BOOT do
        # engine — depois de dias rodando, o limite 'diário' virava um stop
        # ancorado no passado. Kill switch disparado continua exigindo reset MANUAL.
        today = datetime.now(timezone.utc).date()
        # `equity > 0`: uma leitura genuinamente zerada (conta vazia — o único
        # jeito de fetch_balance_usdt devolver 0.0 hoje) NUNCA pode virar o
        # marco do dia. Se virasse, `_pct_drop` (risk_manager.py) trataria
        # qualquer referência <=0 como "sem queda" e o drawdown DIÁRIO ficaria
        # DESLIGADO em silêncio pelo resto do dia — proteção sumindo em vez de
        # disparando, o pior dos dois erros possíveis aqui.
        if equity > 0 and (self._day_start_equity is None or self._day_start_date != today):
            self._day_start_equity = equity
            self._day_start_date = today
        self._peak_equity = max(self._peak_equity, equity)

        total_notional = sum(abs(float(p.get("notional") or 0)) for p in positions)
        return PortfolioState(
            equity_usdt=equity,
            day_start_equity=self._day_start_equity,
            peak_equity=self._peak_equity,
            open_positions=len(positions),
            total_notional=total_notional,
            aggregate_risk_pct=len(positions) * self.cfg["per_trade"]["risk_pct"],
        )

    # ---------------------- Saída por take-profit (SPOT) ----------------------
    def _resolve_entry_price(self, symbol: str, protection: dict) -> float:
        """entry_price pode ter vindo null da trilha (bug pré-fix #17: o ccxt
        às vezes não devolve average/price na criação da ordem a mercado).
        Quando isso acontece e temos o entry_id do order_executed original,
        consulta a ordem na exchange para recuperar o preço REAL de fill —
        sem isto, esses trades nunca calculam pnl_usdt em nenhum fechamento
        (nem por TP, nem por stop). Chamado só UMA vez por posição, na
        primeira vez que ela é vista sem entrada no arquivo de proteção (ver
        _check_spot_exits) — o valor resolvido é persistido, não recalculado
        a cada ciclo. Falha aqui mantém 0.0 (desconhecido) PARA SEMPRE nesta
        posição — nunca inventa um número, mas também não reage sozinho."""
        entry_price = protection.get("entry_price") or 0.0
        entry_id = protection.get("entry_id")
        if entry_price or not entry_id:
            return entry_price
        try:
            order = self.client.fetch_order(entry_id, symbol)
            avg = order.get("average") or order.get("price")
            if avg:
                return float(avg)
        except Exception as exc:  # noqa: BLE001
            log.warning("Sem confirmação do preço de entrada via ordem %s (%s): %s",
                        entry_id, symbol, exc)
        return entry_price

    def _handle_spot_position_closed(self, symbol: str, protection: dict) -> None:
        """Uma proteção salva no arquivo não corresponde mais a uma posição
        aberta na exchange — ou o stop disparou, ou foi fechamento manual.
        Antes disto (18/07/2026), só o caminho de TP por software emitia
        `trade_closed`: a maioria das saídas reais (via stop, o caminho mais
        comum) ficava muda na trilha, mesmo com o alvo de TP arquivado.
        Confirma o fill REAL da ordem de stop quando possível (fetch_order);
        sem confirmação, audita como aproximado em vez de fingir uma precisão
        que não tem — nunca usa o preço de ticker atual como proxy (pode já
        ter se movido bem longe do fill de verdade)."""
        if not protection:
            return

        entry_price = protection.get("entry_price") or 0.0
        size = protection.get("size")
        stop_id = protection.get("stop_id")

        exit_price = None
        exit_source = "unknown"
        if stop_id:
            try:
                order = self.client.fetch_order(stop_id, symbol)
                if order.get("status") == "closed" and float(order.get("filled") or 0) > 0:
                    fill_price = order.get("average") or order.get("price")
                    # "if fill_price", não "is None": average/price podem vir
                    # 0 (não None) num status=closed+filled>0 legítimo — 0
                    # não é um fill confirmado, é dado ausente disfarçado de
                    # confirmado (mesma classe de bug já corrigida em
                    # _resolve_entry_price; achado da revisão adversarial de
                    # 18/07 — sem este guard, um average=0 virava
                    # reason="stop_loss" com pnl_usdt fabricado).
                    if fill_price:
                        exit_price = fill_price
                        exit_source = "stop_order_fill"
                        # Usa o quanto a ordem REALMENTE preencheu, não o
                        # tamanho rastreado original — um preenchimento
                        # parcial (livro raso) infla o pnl_usdt se
                        # calculado sobre o tamanho cheio (achado da revisão
                        # de 18/07). Resíduo abaixo do fill confirmado pode
                        # sobrar sem proteção — limitação aceita e
                        # documentada no CLAUDE.md (não há como re-armar
                        # stop pra sobra aqui: ao contrário do caminho de
                        # TP, aqui o fechamento já é externo/consumado).
                        filled_qty = float(order.get("filled"))
                        if size is None or filled_qty < size:
                            size = filled_qty
            except Exception as exc:  # noqa: BLE001
                log.warning("Sem confirmação da ordem de stop %s (%s): %s",
                            stop_id, symbol, exc)

        if exit_price is None:
            # Sem confirmação do fill real: o alvo configurado do stop é a
            # melhor aproximação disponível — nunca o preço de ticker atual.
            exit_price = protection.get("stop_price") or 0.0
            exit_source = "stop_price_target_approx"
        exit_price = float(exit_price)

        reason = "stop_loss" if exit_source == "stop_order_fill" else "external_close_unconfirmed"
        # exit_price também entra no guard (não só entry_price/size): um
        # exit_price=0.0 (stop_price ausente no fallback acima, ex. arquivo
        # corrompido) não pode virar pnl_usdt fabricado — mesma classe de
        # bug "0 tratado como confirmado" já corrigida 2x neste projeto
        # (achado da revisão adversarial de 18/07).
        pnl_usdt = ((exit_price - entry_price) * size
                    if entry_price and exit_price and size is not None else None)

        audit("trade_closed", symbol=symbol, side="long", entry_price=entry_price or None,
              exit_price=exit_price, size=size, pnl_usdt=pnl_usdt, reason=reason,
              exit_price_source=exit_source)
        log.info("Posição %s fechada fora do fluxo de TP (%s, exit~%.2f)",
                 symbol, reason, exit_price)
        # Cooldown por símbolo (21/07): só reason="stop_loss" (confirmado via
        # fetch_order) incrementa a sequência — "external_close_unconfirmed"
        # é tratado como reset (não dá pra confirmar que foi perda), mesma
        # postura conservadora do resto deste método (nunca afirma o que não
        # confirmou). Ver RiskManager.record_trade_close.
        self.risk.record_trade_close(symbol, reason)

    def _check_spot_exits(self) -> None:
        """A cada ciclo, para símbolos SPOT já com posição: confere se o preço
        atingiu o take-profit salvo e, se sim, fecha a mercado (a Bybit spot
        não tem OCO — ver executor.py e protection_state.py). O STOP em si
        NUNCA depende disto — é sempre uma ordem real na exchange, ativa
        mesmo com o engine parado; só a saída LUCRATIVA depende do loop
        rodando."""
        if self.market_type != "spot":
            return

        # `protections` é lido UMA vez aqui e usado pelos dois loops abaixo
        # sem recarregar — só é seguro porque os dois operam sobre conjuntos
        # de símbolos MUTUAMENTE EXCLUSIVOS por construção (loop de fechados
        # só toca símbolo AUSENTE de self._open_symbols; loop de TP só toca
        # símbolo PRESENTE nele) — nunca há overlap dentro de uma mesma
        # chamada. Precondição implícita, não garantida por tipo: se um dia
        # os dois loops passarem a poder tocar o MESMO símbolo na mesma
        # chamada, esta leitura única volta a ficar desatualizada em
        # relação às escritas feitas pelo loop de TP (achado da revisão
        # adversarial de 18/07 — não é bug hoje, mas fica documentado aqui
        # porque não seria óbvio numa mudança futura).
        protections = protection_state.load()

        # Proteção salva sem posição correspondente na exchange: ou o stop
        # disparou, ou foi fechamento manual. Roda ANTES do loop de TP pra
        # não tentar checar preço de algo que já não existe mais. Cobre
        # reinícios do engine (o arquivo sobrevive; memória de processo não)
        # — toda posição rastreada acaba com uma entrada aqui, inclusive as
        # abertas antes desta função existir (ver persistência no loop de TP
        # abaixo).
        #
        # Limitação aceita e NÃO mitigada (achado da revisão adversarial de
        # 18/07): se a MESMA posição fechar e uma posição NOVA reabrir no
        # MESMO símbolo dentro da janela de ~65s entre polls (recompra
        # manual na testnet, ou uma segunda instância do engine — proibida,
        # mas já documentada como risco real de confusão de processos no
        # Windows), este loop nunca vê o fechamento (o símbolo volta a
        # aparecer em self._open_symbols antes do próximo ciclo) e o loop
        # de TP herda a proteção STALE da posição antiga para a posição
        # nova — um TP antigo pode cancelar o stop real da posição nova e
        # vender um tamanho errado. Mitigar exigiria alguma forma de
        # identidade de posição que o spot não tem (só saldo, sem ID) ou
        # uma chamada extra de saldo a cada ciclo para todo símbolo aberto
        # — custo considerado desproporcional a um cenário estreito; risco
        # aceito, mesmo espírito da janela sem stop já documentada em
        # _execute_spot_take_profit.
        for symbol in list(protections):
            if symbol in self._open_symbols:
                continue
            try:
                self._handle_spot_position_closed(symbol, protections[symbol])
            except Exception as exc:  # noqa: BLE001
                log.exception("Erro apurando fechamento de %s: %s", symbol, exc)
                audit("symbol_cycle_error", symbol=symbol,
                      profile="position_closed_reconcile", error=str(exc))
            finally:
                # Limpa mesmo se a apuração falhou: o símbolo já não está
                # aberto e manter a entrada faria o próximo ciclo tentar TP
                # numa posição que não existe mais.
                try:
                    protection_state.clear_protection(symbol)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Falha ao limpar proteção de %s pós-fechamento: %s",
                                symbol, exc)

        for symbol in list(self._open_symbols):
            try:
                protection = protections.get(symbol)
                if protection is None:
                    protection = protection_state.backfill_from_audit(symbol)
                    # trailing conta como proteção rastreável mesmo sem TP
                    # (achado confirmado da revisão de 20/07 — sem isto, uma
                    # posição trailing recuperada do backfill nunca era
                    # re-persistida e o trailing morria em silêncio).
                    if protection and (protection.get("take_profit")
                                       or protection.get("trailing")):
                        # Persiste assim que vista: posições abertas ANTES
                        # desta função existir (ex.: BTC de 17/07) só tinham
                        # proteção via backfill em memória, nunca gravada no
                        # arquivo — se fechassem com o engine DESLIGADO entre
                        # ciclos, o loop de cima (que só olha o ARQUIVO) nunca
                        # saberia que existiram (a lacuna que motivou esta
                        # função, 18/07/2026). Resolve o entry_price (pode vir
                        # null na trilha — fix #17) UMA vez, aqui, e persiste
                        # já resolvido: depois disto o arquivo é a fonte da
                        # verdade, sem precisar consultar a exchange de novo.
                        resolved_entry = self._resolve_entry_price(symbol, protection)
                        protection_state.set_protection(
                            symbol, entry_price=resolved_entry,
                            take_profit=protection["take_profit"],
                            stop_price=protection.get("stop_price") or 0.0,
                            size=protection.get("size"), stop_id=protection.get("stop_id"),
                            # 20/07: sem repassar profile/trailing, a
                            # persistência do backfill APAGARIA a saída por
                            # sinal/trailing de uma posição recuperada.
                            profile=protection.get("profile"),
                            trailing=bool(protection.get("trailing")),
                            trail_distance=protection.get("trail_distance"),
                            peak_price=protection.get("peak_price"))
                        protection = {**protection, "entry_price": resolved_entry}
                if not protection:
                    continue
                try:
                    price = self.client.fetch_ticker(symbol).get("last")
                except Exception as exc:  # noqa: BLE001
                    log.warning("Sem preço pra checar saída de %s: %s", symbol, exc)
                    continue
                if price is None:
                    continue
                price = float(price)
                # math.isfinite descarta NaN/inf: `nan < alvo` é sempre False em
                # Python, então sem essa checagem um preço corrompido passava
                # direto pelo guard abaixo e disparava venda real (achado da
                # revisão adversarial de 17/07).
                if not math.isfinite(price):
                    continue
                # Trailing PRIMEIRO (20/07): sobe o stop antes de qualquer
                # decisão de saída — se a posição fechar neste mesmo ciclo
                # (TP/sinal), o trailing foi um no-op inofensivo; se não
                # fechar, o stop já está no lugar certo.
                if protection.get("trailing") and protection.get("trail_distance"):
                    protection = self._update_trailing_stop(symbol, protection, price)
                    if protection is None:
                        continue  # posição reconciliada como fechada no meio
                    if protection.pop("_trailing_exit_now", False):
                        # Preço já rompeu o nível trailed (ver comentário em
                        # _update_trailing_stop) — o disparo acontece por
                        # software, a mercado, agora.
                        self._execute_spot_exit(
                            symbol, protection, price, kind="trailing_exit",
                            rationale="nível do trailing rompido entre ciclos")
                        continue
                # TP primeiro: quando TP e saída por sinal dispararem no mesmo
                # ciclo, o TP é estritamente melhor (o preço já está no alvo
                # lucrativo) — e evita consultar OHLCV à toa.
                tp = protection.get("take_profit")
                if tp and price >= tp:
                    self._execute_spot_take_profit(symbol, protection, price)
                    continue
                # Saída por SINAL (20/07/2026): a estratégia do perfil que
                # abriu a posição pode mandar fechar (ex.: EMA descruzou).
                # Nunca passa pelo veto de risco — fechar reduz risco, mesma
                # filosofia do stop/kill switch (decisão #B).
                exit_rationale = self._check_signal_exit(symbol, protection)
                if exit_rationale:
                    self._execute_spot_signal_exit(symbol, protection, price,
                                                   exit_rationale)
            except Exception as exc:  # noqa: BLE001
                # Isola por símbolo — mesma regra do loop de entrada (fix #1 de
                # 15/07): um erro aqui não pode derrubar o ciclo inteiro nem
                # travar --once com traceback (achado da revisão de 17/07).
                log.exception("Erro checando saída de TP em %s: %s", symbol, exc)
                audit("symbol_cycle_error", symbol=symbol,
                      profile="take_profit_exit", error=str(exc))

    # ---------------------- Fechamento auditado (PERP) ----------------------
    def _handle_perp_position_closed(self, symbol: str, protection: dict) -> None:
        """Equivalente perp de _handle_spot_position_closed (28/07/2026,
        primeira vez que perp operou de verdade neste projeto — bloqueio de
        compliance impedia isto desde 15/07). Diferença chave: em perp o
        STOP e o TP são SEMPRE ordens reais na exchange (sem o problema de
        saldo ocupado do spot) — não existe "saída por software" a construir
        aqui, só: (1) confirmar qual das duas ordens disparou, (2) auditar
        trade_closed com o fill real, (3) alimentar o cooldown por símbolo,
        (4) cancelar a ordem IRMÃ que ficou órfã (Bybit não tem OCO nativo
        entre duas condicionais criadas separadamente — achado ao vivo: uma
        ordem de TP órfã de uma entrada anterior ficou ativa na exchange
        depois do stop dela disparar, podia executar contra uma posição
        NOVA e não relacionada se o preço voltasse a subir até o alvo velho)."""
        if not protection:
            return

        entry_price = protection.get("entry_price") or 0.0
        size = protection.get("size")
        # entry_size (30/08/2026, achado da revisão adversarial da Fase 0):
        # SNAPSHOT do tamanho de ENTRADA, tirado ANTES de `size` poder ser
        # reduzido mais abaixo pra `filled_qty` (fill parcial confirmado no
        # fechamento, tpsl_order_fill ou close_trade_fill). fee_entry_usdt
        # precisa do tamanho que foi ABERTO (a fee de entrada foi paga sobre
        # ele inteiro), nunca do tamanho que foi FECHADO — os dois só
        # coincidem quando o fechamento não foi parcial. Usar `size` mutado
        # ali (erro original desta mesma sessão) subestimava a fee de
        # entrada exatamente nos casos de fill parcial que o resto do
        # arquivo já trata como reais (bugs #17/#19/#25).
        entry_size = size
        stop_id = protection.get("stop_id")
        tp_id = protection.get("tp_id")
        # side (28/07/2026): default "long" cobre proteções persistidas
        # antes deste campo existir (nunca havia short em perp até hoje).
        side = protection.get("side") or "long"

        exit_price = None
        exit_source = "unknown"
        reason = "external_close_unconfirmed"
        filled_id = None
        # Fee real de SAÍDA (30/08/2026, Fase 0.1 — ver research/PLANO-2026-08-30-
        # melhorias-edge.md): só populado quando o fill de fechamento é
        # confirmado por alguma via (tpsl_order_fill ou close_trade_fill).
        # Continua None em stop_price_target_approx — não há trade real pra
        # somar taxa nenhuma; inventar um número aqui seria pior que omitir.
        exit_fee_usdt = None

        # Na Bitget existe UMA ordem de proteção (a `tpsl`, com as duas pernas
        # no mesmo id), então `stop_id` guarda o tpsl_id e não há "qual das duas
        # disparou" a descobrir por id. O laço de dois candidatos da era Bybit
        # saiu daqui — mantê-lo casaria SEMPRE no slot do stop e TODO trade
        # sairia rotulado `stop_loss`, inclusive os vencedores. Isso não é só
        # relatório errado: `record_trade_close` incrementa a sequência de stops
        # e, com `consecutive_stops_trigger: 1`, o símbolo entraria em cooldown
        # de 30/60/1440 min DEPOIS DE CADA TRADE QUE DEU CERTO.
        # "if fill_price" (não "is None"): average/price podem vir 0 num
        # status=closed+filled>0 legítimo — 0 não é fill confirmado, é dado
        # ausente disfarçado.
        tpsl_id = stop_id
        if tpsl_id:
            try:
                order = self.client.fetch_order(tpsl_id, symbol)
            except Exception as exc:  # noqa: BLE001
                log.warning("Sem confirmação da tpsl (%s) de %s: %s",
                            tpsl_id, symbol, exc)
                order = None
            if order and order.get("status") == "closed" \
                    and float(order.get("filled") or 0) > 0:
                fill_price = order.get("average") or order.get("price")
                if fill_price:
                    exit_price = float(fill_price)
                    exit_source = "tpsl_order_fill"
                    filled_qty = float(order.get("filled"))
                    if size is None or filled_qty < size:
                        size = filled_qty
                    filled_id = tpsl_id
                    # A resposta de fetch_order pra uma tpsl raramente carrega
                    # o campo `fee` (mesmo motivo pelo qual fetch_last_close_fill
                    # existe pra preço/tamanho — ver docstring do client).
                    # Busca best-effort SÓ pela taxa; preço/tamanho já vieram
                    # confirmados por esta via, então uma falha aqui nunca
                    # bloqueia o trade_closed, só deixa fee_exit_usdt em None.
                    try:
                        fee_fill = self.client.fetch_last_close_fill(
                            symbol, protection.get("opened_ts"), side,
                            expected_size=filled_qty)
                        if fee_fill:
                            exit_fee_usdt = fee_fill.get("fee_usdt")
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Sem taxa real de fechamento p/ %s: %s", symbol, exc)

        if exit_price is None:
            # A tpsl não confirmou fill. Na Bitget isso é ESPERADO em boa parte
            # dos fechamentos: quando a posição zera por qualquer via, a
            # exchange CANCELA a tpsl sozinha — ela vira `canceled` com
            # filled=0 e não guarda o preço de saída. Sem uma segunda fonte,
            # todo trade cairia em `external_close_unconfirmed` e o PnL da
            # trilha seria sempre aproximado.
            try:
                fill = self.client.fetch_last_close_fill(
                    symbol, protection.get("opened_ts"), side, expected_size=size)
            except Exception as exc:  # noqa: BLE001
                log.warning("Sem fill de fechamento para %s: %s", symbol, exc)
                fill = None
            if fill and fill.get("average"):
                exit_price = float(fill["average"])
                exit_source = "close_trade_fill"
                filled_qty = float(fill.get("filled") or 0)
                if filled_qty and (size is None or filled_qty < size):
                    size = filled_qty
                exit_fee_usdt = fill.get("fee_usdt")

        if exit_price is None:
            # Última linha: o alvo do stop, nunca o ticker atual (mesma
            # convenção do caminho spot). PnL fica aproximado e a trilha diz.
            exit_price = protection.get("stop_price") or 0.0
            exit_source = "stop_price_target_approx"
        exit_price = float(exit_price)

        # MOTIVO DA SAÍDA — derivado do PREÇO, não de qual ordem disparou.
        # Com uma tpsl única não há outro jeito, e este tem a vantagem de ser
        # side-agnóstico: funciona igual em long e short, sem ramo. Só vale
        # quando o preço de saída foi CONFIRMADO; aproximado continua
        # `external_close_unconfirmed`, porque aí o preço É o stop_price e a
        # comparação abaixo seria circular (concluiria "stop_loss" sempre).
        tp_target = protection.get("take_profit")
        stop_target = protection.get("stop_price")
        if exit_source != "stop_price_target_approx":
            if tp_target and stop_target:
                reason = ("take_profit"
                          if abs(exit_price - float(tp_target))
                          < abs(exit_price - float(stop_target))
                          else "stop_loss")
            elif stop_target:
                reason = "stop_loss"

        # entry_price/exit_price/size no guard (não só entry_price): mesma
        # classe de bug "0 tratado como confirmado" já corrigida 2x no
        # caminho spot. Sinal do PnL depende da DIREÇÃO (28/07/2026, achado
        # ao ligar short em perp): long lucra com o preço subindo, short
        # lucra com o preço caindo — a fórmula fixa "(exit - entry) * size"
        # dava PnL com sinal invertido pra toda posição short.
        pnl_usdt = None
        if entry_price and exit_price and size is not None:
            pnl_usdt = ((exit_price - entry_price) * size if side == "long"
                        else (entry_price - exit_price) * size)

        # ---- Fase 0.1 (30/08/2026, research/PLANO-2026-08-30-melhorias-edge.md):
        # fee real e PnL líquido ----
        # A perna de ENTRADA é sempre ordem a mercado com taxa taker fixa —
        # nada a reconsultar, é determinística (ao contrário da SAÍDA, que é
        # exatamente o motivo de fetch_last_close_fill existir). fee_usdt só
        # soma as duas pernas quando a de saída foi CONFIRMADA
        # (exit_fee_usdt); sem confirmação, fica None — nunca mistura um
        # valor real com metade estimada sem rotular, e nunca inventa o que
        # falta.
        det_cfg = self._decision_cfg.get("deterministic") or {}
        try:
            fee_rate = float(det_cfg.get("taker_fee_pct", 0.06)) / 100.0
        except (TypeError, ValueError):
            fee_rate = 0.0006
        fee_entry_usdt = (entry_price * entry_size * fee_rate
                           if entry_price and entry_size is not None else None)
        fee_usdt = None
        if fee_entry_usdt is not None and exit_fee_usdt is not None:
            fee_usdt = fee_entry_usdt + exit_fee_usdt
        pnl_usdt_net = (pnl_usdt - fee_usdt
                         if pnl_usdt is not None and fee_usdt is not None else None)

        # ---- Fase 0.2: MFE amostrado por ciclo e slippage do fill ----
        # mfe_r: derivado do peak_price já rastreado pelo trailing — o MELHOR
        # preço visto desde a entrada, amostrado por CICLO (~60s), nunca por
        # tick real (rotulado aqui de propósito para não ser lido como
        # medição contínua — mesma ressalva já documentada em 19/08/2026).
        # Só existe pra posição com trailing: sem trail_distance não há
        # unidade de R pra normalizar.
        mfe_r = None
        trail_distance = protection.get("trail_distance")
        peak_price = protection.get("peak_price")
        if trail_distance and peak_price is not None and entry_price:
            try:
                trail_distance_f = float(trail_distance)
                peak_price_f = float(peak_price)
                if trail_distance_f > 0:
                    mfe_r = ((peak_price_f - entry_price) / trail_distance_f if side == "long"
                             else (entry_price - peak_price_f) / trail_distance_f)
            except (TypeError, ValueError):
                mfe_r = None

        # fill_slippage_pct: só quando o fill foi CONFIRMADO — nunca em
        # stop_price_target_approx, onde exit_price JÁ É o alvo por
        # construção ("slippage zero" ali seria número espúrio, não medição).
        # Sinal normalizado pela direção que FAVORECE a posição: positivo é
        # fill melhor que o alvo teórico, negativo é pior — vale igual pra
        # TP/stop e long/short (mesma convenção de sinal de
        # breakeven_margin_pct).
        fill_slippage_pct = None
        if exit_source != "stop_price_target_approx":
            slip_target = tp_target if reason == "take_profit" else stop_target
            if slip_target:
                try:
                    slip_target_f = float(slip_target)
                    favor = 1.0 if side == "long" else -1.0
                    fill_slippage_pct = (favor * (exit_price - slip_target_f)
                                          / slip_target_f * 100.0)
                except (TypeError, ValueError, ZeroDivisionError):
                    fill_slippage_pct = None

        audit("trade_closed", symbol=symbol, side=side, entry_price=entry_price or None,
              exit_price=exit_price, size=size, pnl_usdt=pnl_usdt, reason=reason,
              exit_price_source=exit_source,
              fee_entry_usdt=fee_entry_usdt, fee_exit_usdt=exit_fee_usdt,
              fee_usdt=fee_usdt, pnl_usdt_net=pnl_usdt_net,
              mfe_r=mfe_r, fill_slippage_pct=fill_slippage_pct)
        log.info("Posição perp %s fechada (%s, exit~%.2f)", symbol, reason, exit_price)
        # Cooldown por símbolo: mesma regra do caminho spot — só stop_loss
        # CONFIRMADO incrementa a sequência; qualquer outro motivo (incl.
        # take_profit e external_close_unconfirmed) reseta.
        #
        # Refinamento de 25/08/2026 (pedido do Lucas, junto com o piso de
        # breakeven): stop que fechou NA ENTRADA OU ACIMA dela não é prejuízo —
        # é o piso (ou o trailing já acima da entrada) fazendo exatamente o que
        # deveria. Cooldown existe pra conter sequência de PERDA; acioná-lo
        # numa saída no zero pausaria o símbolo por estar dando certo.
        # A comparação é com a ENTRADA, não com o breakeven: é o critério que o
        # Lucas nomeou, e a faixa entre os dois (onde o bruto é positivo mas a
        # taxa come) tem a largura de uma taxa — 0,12% — e praticamente não
        # ocorre, porque o piso só arma ACIMA dela e o trailing só passa da
        # entrada em +1R.
        stop_sem_prejuizo = False
        if reason == "stop_loss" and entry_price and exit_price:
            stop_sem_prejuizo = (exit_price >= entry_price if side == "long"
                                 else exit_price <= entry_price)
        self.risk.record_trade_close(symbol, reason, no_loss=stop_sem_prejuizo)

        # NÃO existe "ordem irmã órfã" na Bitget, e por isso o bloco que a
        # cancelava (era o coração do bug #49 na Bybit) foi REMOVIDO em vez de
        # deixado inerte — código morto aqui convidaria alguém a repopular
        # `tp_id` no futuro e ressuscitar o problema.
        # Duas razões independentes: stop e TP são a MESMA ordem, então nunca
        # sobra uma perna viva; e a própria exchange cancela a tpsl quando a
        # posição zera (medido em 20/08 — com a posição fechada, as gavetas de
        # ordem ficaram vazias sem ninguém cancelar nada).

    def _check_perp_exits(self, open_symbols: set[str] | None = None) -> set[str]:
        """A cada ciclo, reconcilia posições PERP rastreadas que sumiram da
        exchange (28/07/2026). Roda ANTES do kill switch (mesma filosofia do
        stop/_check_spot_exits — decisão #B: isto é limpeza/saída, nunca uma
        entrada nova, então nunca é bloqueado). dry_run nunca chega a ter
        nada em `protections` pra perp (executor retorna antes de qualquer
        persistência em DRY_RUN) — guard aqui é defesa em profundidade, não
        estritamente necessária hoje, mesmo padrão paranoico do resto do
        arquivo.

        `open_symbols` (bug #3, 25/08/2026): run_once() roda este método
        ANTES de _portfolio_state() — que é quem normalmente atualiza
        self._open_symbols — de propósito (nunca bloquear reconciliação de
        fechamento/trailing por causa de um blip de leitura de equity). Sem
        um snapshot FRESCO passado explicitamente, este método usava sempre
        self._open_symbols do CICLO ANTERIOR: se uma posição fechasse de
        verdade entre o fim do ciclo anterior e agora, ela ainda aparecia
        'aberta' aqui e o fechamento nunca era reconciliado — daí, minutos
        depois no MESMO ciclo, o loop de entradas via o símbolo como livre
        (usando o snapshot fresco de _portfolio_state) e aprovava uma
        entrada nova, cujo protection_state sobrescrevia o da posição
        antiga ANTES dela jamais ser fechada na trilha (stop_id antigo
        perdido pra sempre — nenhum trade_closed, PnL real nunca contado).
        Passar `open_symbols` aqui usa a MESMA fotografia da exchange que
        decidirá 'símbolo livre?' daqui a pouco, garantindo que qualquer
        fechamento real seja reconciliado ANTES do símbolo poder reabrir
        neste ciclo. Sem o argumento (toda chamada isolada desta suíte, e
        qualquer falha da leitura antecipada em run_once), cai de volta em
        self._open_symbols — comportamento idêntico ao de antes do fix.

        Devolve o conjunto de símbolos com fechamento ADIADO nesta chamada
        (protection_state preservado, ainda rastreados) — run_once() força
        esses símbolos em `busy` (bug #3, 25/08/2026), senão a mesma classe
        de corrida deste bug reaparece pelo caminho do adiamento (ver
        comentário logo abaixo de `deferred = set()`)."""
        if self.market_type == "spot" or self.dry_run:
            return set()
        if open_symbols is None:
            open_symbols = self._open_symbols

        protections = protection_state.load()
        # Símbolos com fechamento ADIADO (bug #3, 25/08/2026 — achado na
        # revisão adversarial do próprio fix): tpsl_still_pending/
        # tpsl_check_failed preservam a proteção de propósito (nunca fabrica
        # fechamento sob incerteza), mas isso sozinho NÃO impedia uma
        # entrada nova no mesmo símbolo no MESMO ciclo — `busy`, em
        # run_once(), vem de self._open_symbols (só reflete presença na
        # exchange), nunca consultou protection_state nem soube que este
        # método tinha acabado de adiar uma decisão. Sem isto, o símbolo
        # reproduzia o bug #3 original por um caminho diferente: entrada
        # nova aprovada enquanto a posição antiga segue rastreada mas
        # "livre" pro risk_manager, sobrescrevendo a identidade dela. Devolvido
        # pra run_once() forçar esses símbolos em `busy` independente do que
        # o snapshot fresco da exchange diz.
        deferred: set[str] = set()

        for symbol in list(protections):
            if symbol in open_symbols:
                continue
            # Reconfirmação (achado 22/08/2026, 1º trade real nesta exchange):
            # fetch_open_positions deixou de listar uma posição genuinamente
            # aberta por 1 ciclo inteiro (lapso transitório do lado da Bitget,
            # sem NENHUM erro correspondente na trilha) — sem isto, ausência em
            # _open_symbols virava fechamento fabricado (trade_closed falso,
            # pnl aproximado pelo stop_price) enquanto a posição real seguia
            # intocada na exchange. A tpsl é uma fonte INDEPENDENTE de
            # _open_symbols: a Bitget cancela ela sozinha quando a posição
            # realmente zera (medido em 20/08 — gavetas vazias sem cancelar
            # nada), então tpsl ainda pendente = posição ainda aberta, não
            # importa o que _open_symbols diz neste ciclo específico. Falha na
            # PRÓPRIA reconfirmação também adia (não força fechamento às
            # cegas) — mesma filosofia de nunca fabricar estado sob incerteza
            # já aplicada no rearm de stop (bug #29) e no fechamento spot
            # (bugs #27/#36).
            try:
                tpsl_viva = self.client.fetch_position_tpsl(symbol)
            except Exception as exc:  # noqa: BLE001
                log.warning("Reconfirmação de tpsl falhou para %s (%s) — "
                            "adiando a reconciliação por precaução.", symbol, exc)
                audit("perp_close_reconcile_deferred", symbol=symbol,
                      reason="tpsl_check_failed", error=str(exc))
                deferred.add(symbol)
                continue
            if tpsl_viva and tpsl_viva.get("status") == "pending":
                log.info("Perp %s sumiu de _open_symbols mas a tpsl (%s) segue "
                         "pendente — adiando a reconciliação pro próximo ciclo.",
                         symbol, tpsl_viva.get("id"))
                audit("perp_close_reconcile_deferred", symbol=symbol,
                      reason="tpsl_still_pending", tpsl_id=tpsl_viva.get("id"))
                deferred.add(symbol)
                continue
            try:
                self._handle_perp_position_closed(symbol, protections[symbol])
            except Exception as exc:  # noqa: BLE001
                log.exception("Erro apurando fechamento perp de %s: %s", symbol, exc)
                audit("symbol_cycle_error", symbol=symbol,
                      profile="position_closed_reconcile", error=str(exc))
            finally:
                try:
                    protection_state.clear_protection(symbol)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Falha ao limpar proteção perp de %s pós-fechamento: %s",
                                symbol, exc)

        # Backfill na primeira vez que uma posição perp aberta é vista sem
        # registro em protection_state — cobre posições abertas ANTES deste
        # fix existir (a primeira entrada perp real do projeto, 28/07/2026,
        # já estava aberta quando este código foi escrito) ou perda do
        # arquivo de estado. Sem isto, o fechamento delas nunca seria
        # detectado pelo loop acima (nada rastreado pra reconciliar).
        for symbol in list(open_symbols):
            if symbol in protections:
                continue
            backfilled = protection_state.backfill_from_audit(symbol)
            if not backfilled:
                continue
            try:
                protection_state.set_protection(
                    symbol, entry_price=backfilled["entry_price"],
                    take_profit=backfilled.get("take_profit"),
                    stop_price=backfilled.get("stop_price") or 0.0,
                    size=backfilled.get("size"), stop_id=backfilled.get("stop_id"),
                    tp_id=backfilled.get("tp_id"), side=backfilled.get("side") or "long",
                    profile=backfilled.get("profile"),
                    trailing=bool(backfilled.get("trailing")),
                    trail_distance=backfilled.get("trail_distance"),
                    peak_price=backfilled.get("peak_price"),
                    opened_ts=backfilled.get("opened_ts"))
            except Exception as exc:  # noqa: BLE001
                log.warning("Falha ao persistir backfill perp de %s: %s", symbol, exc)

        # Trailing (28/07/2026): para posições perp RASTREADAS que continuam
        # abertas, move o stop REAL conforme o preço avança a favor — mesma
        # filosofia do trailing spot, mecânica mais simples (perp não
        # precisa cancelar/vender pra liberar saldo, só cancelar+recriar a
        # ordem do stop; o TP nunca é tocado aqui, fica intacto o tempo
        # todo). Recarrega do disco: o backfill acima pode ter acabado de
        # escrever entradas novas que `protections` (lido no topo da função)
        # ainda não reflete.
        # União com self._open_symbols (bug #3, 25/08/2026 — achado na
        # revisão adversarial): ANTES deste fix, este loop sempre lia
        # self._open_symbols do CICLO ANTERIOR (só _portfolio_state, chamado
        # depois em run_once, o atualiza) — um lapso de 1 ciclo no fetch
        # fresco (a mesma classe já medida ao vivo — bug #1/#2, posição
        # genuína ausente por 1 ciclo) não afetava o trailing, porque a
        # foto de ONTEM ainda a incluía. Usar SÓ `open_symbols` (o snapshot
        # fresco) removeu essa insulação incidental: um símbolo rastreado e
        # trailing=true que sumisse por 1 ciclo do fetch fresco deixaria de
        # ter o stop movido nesse ciclo, mesmo com o preço favorável. A
        # união restaura a cobertura (qualquer símbolo que QUALQUER uma das
        # duas fotos considere aberto entra na checagem) sem reabrir o risco
        # que motivou usar o snapshot fresco na reconciliação de FECHAMENTO
        # acima — _update_perp_trailing_stop reconfirma via
        # fetch_position_tpsl antes de mover qualquer coisa (linha abaixo),
        # então incluir um símbolo já genuinamente fechado aqui só custa uma
        # leitura extra, nunca move um stop indevido.
        fresh_protections = protection_state.load()
        for symbol in list(open_symbols | self._open_symbols):
            protection = fresh_protections.get(symbol)
            if not protection or not protection.get("trailing") or not protection.get("trail_distance"):
                continue
            try:
                price = self.client.fetch_ticker(symbol).get("last")
            except Exception as exc:  # noqa: BLE001
                log.warning("Sem preço pra checar trailing perp de %s: %s", symbol, exc)
                continue
            if price is None:
                continue
            price = float(price)
            if not math.isfinite(price):
                continue
            try:
                self._update_perp_trailing_stop(symbol, protection, price)
            except Exception as exc:  # noqa: BLE001
                log.exception("Erro no trailing perp de %s: %s", symbol, exc)
                audit("symbol_cycle_error", symbol=symbol,
                      profile="perp_trailing", error=str(exc))

        return deferred

    def _piso_breakeven(self, protection: dict, side: str) -> float | None:
        """Piso que o stop trailed não pode furar depois que a posição já esteve
        no lucro LÍQUIDO (25/08/2026). `None` = regra desligada ou sem dado.

        Por que existe: `trail_distance` é a distância do stop ORIGINAL, então
        `pico − trail` só ultrapassa a entrada depois de 1R inteiro a favor.
        Entre a entrada e +1R o stop fica abaixo da entrada e um trade que subiu
        e voltou fecha negativo — o caso que este piso elimina.

        Duas escolhas deliberadas:

        (a) O gatilho é o PICO, não o preço atual. Uma vez que o preço tenha
            passado do breakeven, o piso está armado PARA SEMPRE naquela
            posição, mesmo que o preço recue depois. Usar o preço atual faria o
            piso ligar e desligar a cada oscilação.

        (b) O piso NÃO é a entrada crua, é a entrada mais as duas taxas. Sair
            exatamente na entrada ainda perde as duas pernas de fee — seria um
            "breakeven" que dá prejuízo, que é justamente o que o pedido queria
            evitar. A conta fica em `signal.breakeven_price` porque o
            backtester usa a MESMA (paridade).

        (c) `breakeven_margin_pct` (25/08/2026): o piso teórico fecha em ZERO
            líquido, mas ele é executado como ordem a MERCADO — o fill real
            quase sempre sai um pouco pior que o gatilho (medido: 11 de 12
            trades reais, slippage médio -0,011%). Sem margem, "líquido zero
            na teoria" vira "líquido levemente negativo na prática" quase
            toda vez. A margem empurra o gatilho mais fundo no lado lucrativo
            pra sobrar folga pro slippage típico."""
        det = self._decision_cfg.get("deterministic") or {}
        if not det.get("breakeven_after_fees"):
            return None
        entry = protection.get("entry_price")
        if not entry:
            return None
        try:
            fee = float(det.get("taker_fee_pct", 0.06)) / 100.0
            margin = float(det.get("breakeven_margin_pct", 0.0) or 0.0) / 100.0
        except (TypeError, ValueError):
            return None
        return breakeven_price(float(entry), side == "long", fee, margin)

    def _update_perp_trailing_stop(self, symbol: str, protection: dict, price: float) -> None:
        """Move o stop REAL de uma posição perp com trailing ativo
        (28/07/2026). Diferente do spot (_update_trailing_stop): perp nunca
        tem o problema de saldo ocupado — mover é sempre cancelar a ordem de
        STOP antiga (por id) e criar outra; o TP (se houver) nunca é tocado,
        fica intacto o tempo todo. Suporta LONG e SHORT — a direção inverte
        a lógica inteira (pico vira fundo, sobe vira desce)."""
        side = protection.get("side") or "long"
        trail = float(protection["trail_distance"])
        stop_id = protection.get("stop_id")
        tp_id = protection.get("tp_id")
        size = protection.get("size")
        cur_stop = float(protection.get("stop_price") or 0.0)
        stored_peak = float(protection.get("peak_price") or protection.get("entry_price") or 0.0)

        # Piso de breakeven (ver _piso_breakeven). Entra ANTES do cálculo de
        # `breached`, de propósito: se o piso ficar do lado errado do preço
        # atual (pico já passou do breakeven mas o preço recuou pra baixo dele),
        # `breached` fica True e o método não move NADA — o stop antigo continua
        # valendo e o próximo ciclo tenta de novo. Nunca se tenta armar um stop
        # em cima ou além do mercado, que a exchange dispararia na hora.
        piso = self._piso_breakeven(protection, side)
        arm_r = float((self._decision_cfg.get("deterministic") or {}).get("breakeven_arm_r", 0.0) or 0.0)
        entrada = float(protection.get("entry_price") or 0.0)
        usou_piso = False

        if side == "long":
            peak = max(stored_peak, price)
            new_stop = peak - trail
            if (piso is not None and piso > new_stop
                    and breakeven_armado(peak, entrada, trail, piso, True, arm_r)):
                new_stop, usou_piso = piso, True
            breached = price <= new_stop
            improved = new_stop > cur_stop + price * TRAIL_MIN_STEP_PCT
        else:  # short: "peak" aqui é o FUNDO (menor preço visto desde a entrada)
            peak = min(stored_peak, price)
            new_stop = peak + trail
            if (piso is not None and piso < new_stop
                    and breakeven_armado(peak, entrada, trail, piso, False, arm_r)):
                new_stop, usou_piso = piso, True
            breached = price >= new_stop
            improved = new_stop < cur_stop - price * TRAIL_MIN_STEP_PCT

        def _persist_peak_only(stop_price: float) -> None:
            if peak == stored_peak:
                return
            try:
                protection_state.set_protection(
                    symbol, entry_price=protection.get("entry_price") or 0.0,
                    take_profit=protection.get("take_profit"), stop_price=stop_price,
                    size=size, stop_id=stop_id, tp_id=tp_id, side=side,
                    profile=protection.get("profile"), trailing=True,
                    trail_distance=trail, peak_price=peak,
                    # BUG ACHADO EM 25/08/2026, ao analisar uma sessão ao vivo:
                    # sem repassar `opened_ts` aqui, `set_protection` gravava o
                    # default None e APAGAVA a âncora temporal da entrada. Esta
                    # função roda a cada avanço de pico (muito mais vezes que o
                    # movimento de stop logo abaixo, que sempre preservou), então
                    # o campo era perdido no primeiro ou segundo ciclo de QUALQUER
                    # posição. Consequência em cadeia, medida na trilha:
                    # `fetch_last_close_fill` se recusa a responder sem âncora ->
                    # todo fechamento perp caía em `external_close_unconfirmed`
                    # com PnL aproximado do alvo do stop -> como só
                    # `reason="stop_loss"` alimenta o cooldown, o freio contra
                    # reentrada em rajada (bug #30) ficava PERMANENTEMENTE
                    # desarmado. 4 idas-e-voltas de BTC em 42 min sem um único
                    # cooldown foi o sintoma que expôs isto.
                    opened_ts=protection.get("opened_ts"))
            except Exception as exc:  # noqa: BLE001
                log.warning("Falha ao persistir pico do trailing perp de %s: %s", symbol, exc)

        if breached:
            # Nível trailed já rompido: perp SEMPRE tem stop real na
            # exchange (ao contrário do spot, que dispara por SOFTWARE
            # aqui) — o disparo é responsabilidade da própria ordem/
            # exchange. _check_perp_exits detecta o fechamento no próximo
            # ciclo via _open_symbols, como sempre. Só persiste o pico.
            _persist_peak_only(cur_stop)
            return
        if not improved:
            _persist_peak_only(cur_stop)
            return
        if not stop_id or size is None or size <= 0:
            log.warning("Trailing perp de %s sem stop_id/size rastreado — move abortado", symbol)
            return

        # Confirma o gatilho REAL vigente antes de mover: o arquivo pode
        # estar stale (persistência de um move anterior falhou, ou o
        # processo caiu entre cancelar e persistir) — mover com base no
        # valor velho rebaixaria (long) ou subiria (short) uma proteção
        # real já melhor. Mesmo raciocínio do trailing spot (20/07).
        #
        # fetch_order(stop_id) NÃO SERVE aqui (achado 23/08/2026, 1º trailing
        # real desta exchange — BTC preso em "adiado pro próximo ciclo" por 4
        # ciclos seguidos): ordem tpsl não é consultável por esse endpoint na
        # Bitget, pendente ou não — toda chamada devolve 25204 "Order does
        # not exist". Não era lapso transitório, era endpoint errado: nunca
        # teria sucesso. fetch_position_tpsl é a consulta certa (mesma troca
        # já feita em _check_perp_exits nesta sessão): None = a tpsl não
        # existe mais (disparou ou a exchange cancelou), dict = ainda viva,
        # com o gatilho real.
        try:
            tpsl_viva = self.client.fetch_position_tpsl(symbol)
        except Exception as exc:  # noqa: BLE001
            log.warning("Sem leitura da tpsl real de %s (%s) — trailing move "
                        "adiado pro próximo ciclo", symbol, exc)
            return
        if not tpsl_viva:
            # Já disparou, ou a exchange já cancelou a tpsl porque a posição
            # zerou — nos dois casos não é mais trabalho deste método; o
            # próximo ciclo de _check_perp_exits reconcilia via _open_symbols.
            # Sem cobrir isto o engine tentaria editar uma ordem inexistente a
            # CADA ciclo, gerando erro perpétuo — o padrão dos 13.759
            # `symbol_cycle_error` idênticos que este projeto já conhece.
            return
        real_trigger = tpsl_viva.get("stop_trigger")
        if real_trigger:
            real_trigger = float(real_trigger)
            stale = (side == "long" and real_trigger > cur_stop) or \
                    (side == "short" and real_trigger < cur_stop)
            if stale:
                log.warning("Trailing perp de %s: arquivo stale (stop %.2f vs "
                            "gatilho real %.2f) — curando registro",
                            symbol, cur_stop, real_trigger)
                cur_stop = real_trigger
                improved = (new_stop > cur_stop + price * TRAIL_MIN_STEP_PCT if side == "long"
                            else new_stop < cur_stop - price * TRAIL_MIN_STEP_PCT)
                if not improved:
                    _persist_peak_only(cur_stop)
                    return

        # MOVIMENTO ATÔMICO — uma chamada, sem janela sem proteção.
        # Aqui sumiu o trecho mais perigoso do trailing da Bybit: cancelar o
        # stop antigo, criar o novo, e — se a criação falhasse — re-armar o
        # antigo, com um `trailing_rearm_stop_failed` ("POSIÇÃO SEM STOP
        # NENHUM") no fim do caminho. Aquilo existia porque a Bybit não tem
        # modificação de condicional: entre o cancel e o create a posição
        # ficava REALMENTE descoberta.
        # Na Bitget, `edit_order` sobre a tpsl altera o gatilho de stop no
        # lugar, preserva o take-profit e mantém o mesmo orderId (validado ao
        # vivo em 20/08, dois movimentos consecutivos). Não existe estado
        # intermediário, então falhar aqui é inofensivo: a proteção anterior
        # continua valendo e o próximo ciclo tenta de novo — mesma postura do
        # `return` mudo lá em cima quando a leitura do stop real falha.
        try:
            new_order = self.client.move_stop_loss(stop_id, symbol, new_stop)
        except Exception as exc:  # noqa: BLE001
            log.warning("Trailing (perp) não conseguiu mover o stop de %s "
                        "(%.2f -> %.2f) — proteção ANTERIOR segue ativa, nova "
                        "tentativa no próximo ciclo: %s",
                        symbol, cur_stop, new_stop, exc)
            return

        try:
            audit("trailing_stop_moved", symbol=symbol, side=side, old_stop=cur_stop,
                  new_stop=new_stop, peak_price=peak, size=size,
                  stop_id=new_order.get("id"),
                  # Distingue na trilha o movimento normal do trailing do
                  # movimento causado pelo PISO de breakeven — sem isto, medir
                  # depois quanto a regra nova ajudou (ou atrapalhou) exigiria
                  # refazer a conta de fora, com a taxa da época.
                  breakeven_floor=usou_piso)
            log.info("TRAILING (perp) moveu stop de %s: %.2f -> %.2f (pico %.2f)%s",
                     symbol, cur_stop, new_stop, peak,
                     "  [piso de breakeven]" if usou_piso else "")
        except Exception as audit_exc:  # noqa: BLE001
            log.critical("Trailing (perp) moveu o stop de %s mas FALHA ao "
                         "auditar (trilha pode não refletir): %s", symbol, audit_exc)
        try:
            protection_state.set_protection(
                symbol, entry_price=protection.get("entry_price") or 0.0,
                take_profit=protection.get("take_profit"), stop_price=new_stop,
                size=size, stop_id=new_order.get("id"), tp_id=tp_id, side=side,
                profile=protection.get("profile"), trailing=True,
                trail_distance=trail, peak_price=peak,
                # Preserva a âncora temporal da ENTRADA original — sem repassar
                # isto aqui, o primeiro movimento do trailing apagaria
                # `opened_ts` e `fetch_last_close_fill` perderia a janela.
                opened_ts=protection.get("opened_ts"))
        except Exception as save_exc:  # noqa: BLE001
            log.warning("Trailing (perp) moveu o stop mas falhou ao persistir "
                        "novo stop_id de %s: %s", symbol, save_exc)

    def _check_signal_exit(self, symbol: str, protection: dict) -> str | None:
        """Consulta a estratégia do perfil que ABRIU a posição pra saber se
        ela manda fechar agora (20/07/2026). Devolve o racional ou None.

        Custo zero enquanto desligado: o snapshot (1 fetch de OHLCV por
        símbolo/ciclo) só é montado se a estratégia declarar
        `wants_exit_signals` — com `exit_on_signal` no default (False),
        nenhum tráfego novo é gerado. Posição sem `profile` gravado
        (aberta antes desta feature) degrada pro comportamento antigo."""
        profile = protection.get("profile")
        if not profile:
            return None
        pcfg = self.cfg["trading"]["profiles"].get(profile)
        if not pcfg:
            return None
        strategy = self._build_strategy(profile)
        if not getattr(strategy, "wants_exit_signals", False):
            return None
        should_exit = getattr(strategy, "should_exit", None)
        if should_exit is None:
            return None
        snap = build_snapshot(self.client, symbol, pcfg["timeframe"])
        return should_exit(snap, {**protection, "side": "long"})

    def _update_trailing_stop(self, symbol: str, protection: dict,
                              price: float) -> dict | None:
        """Sobe o stop de uma posição spot com trailing ativo (20/07/2026).

        Mantém `trail_distance` entre o PICO de preço visto e o stop: preço
        avança -> pico avança -> stop sobe junto (nunca desce). Mover o stop
        em spot é cancelar a ordem condicional e criar outra (não há "modify")
        — por isso o passo mínimo TRAIL_MIN_STEP_PCT e o mesmo padrão
        nunca-nua do caminho de saída: se a criação do stop NOVO falhar
        depois do cancelamento, re-arma no preço ANTIGO; se até isso falhar,
        audita `trailing_rearm_stop_failed` (intervenção manual).

        Devolve a proteção atualizada, ou None se a posição foi reconciliada
        como fechada no meio do caminho (stop disparou concorrente)."""
        trail = float(protection["trail_distance"])
        stored_peak = float(protection.get("peak_price") or
                            protection.get("entry_price") or 0.0)
        peak = max(stored_peak, price)
        new_stop = peak - trail
        cur_stop = float(protection.get("stop_price") or 0.0)
        # Preço atual JÁ rompeu o nível trailed (pico stale de um move que
        # falhou/não persistiu, ou queda forte entre ciclos): armar stop com
        # gatilho >= preço atual é REJEITADO pela Bybit (trigger de descida
        # precisa estar abaixo do last) e viraria um loop de cancelar/
        # re-armar a cada ciclo, com janela sem stop toda vez (achado da
        # revisão adversarial de 20/07). O nível trailed foi rompido — o
        # disparo do trailing acontece por SOFTWARE: sai a mercado agora
        # (o chamador roteia pra _execute_spot_exit, que já cobre dry_run,
        # nunca-nua e auditoria).
        if price <= new_stop:
            return {**protection, "peak_price": peak, "_trailing_exit_now": True}
        if new_stop <= cur_stop + price * TRAIL_MIN_STEP_PCT:
            # Melhora insuficiente — não mexe na exchange. Persiste só o pico
            # quando avançou (sobrevive a restart; sem isto o trailing
            # "esqueceria" o high entre ciclos e nunca subiria o stop num
            # mercado que sobe devagar).
            if peak > stored_peak and not self.dry_run:
                try:
                    protection_state.set_protection(
                        symbol, entry_price=protection.get("entry_price") or 0.0,
                        take_profit=protection.get("take_profit"),
                        stop_price=cur_stop, size=protection.get("size"),
                        stop_id=protection.get("stop_id"),
                        profile=protection.get("profile"),
                        trailing=True, trail_distance=trail, peak_price=peak)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Falha ao persistir pico do trailing de %s: %s",
                                symbol, exc)
            return {**protection, "peak_price": peak}

        if self.dry_run:
            # NUNCA toca a exchange fora de --live (mesma regra do caminho de
            # saída — achado crítico da revisão de 17/07 nesse caminho irmão).
            log.info("[DRY_RUN] TRAILING teria movido stop de %s: %.2f -> %.2f "
                     "(pico %.2f)", symbol, cur_stop, new_stop, peak)
            audit("dry_run_trailing_stop_move", symbol=symbol,
                  old_stop=cur_stop, new_stop=new_stop, peak_price=peak)
            return {**protection, "peak_price": peak}

        # Antes de mover, confirma o gatilho REAL vigente na exchange: o
        # arquivo pode estar stale (persistência do move anterior falhou por
        # lock do OneDrive, ou o processo caiu entre armar e persistir) — e
        # mover com base no valor velho CANCELARIA um stop mais alto pra
        # re-armar mais baixo, rebaixando a proteção real (achado confirmado
        # da revisão adversarial de 20/07). Falha nesta leitura -> aborta o
        # move deste ciclo (conservador: manter o stop atual é sempre seguro).
        try:
            real_orders = self.client.fetch_open_stop_orders(symbol)
        except Exception as exc:  # noqa: BLE001
            log.warning("Sem leitura das ordens de stop reais de %s (%s) — "
                        "trailing move adiado pro próximo ciclo", symbol, exc)
            return {**protection, "peak_price": peak}
        real_trigger, real_id = None, None
        for order in real_orders or []:
            trig = order.get("triggerPrice") or order.get("stopPrice") or \
                (order.get("info") or {}).get("triggerPrice")
            if trig and (real_trigger is None or float(trig) > real_trigger):
                real_trigger, real_id = float(trig), order.get("id")
        if real_trigger is not None and real_trigger > cur_stop:
            # Arquivo stale confirmado: cura o registro com o gatilho real e
            # reavalia o passo mínimo contra ELE.
            log.warning("Trailing de %s: arquivo stale (stop %.2f < gatilho real "
                        "%.2f) — curando registro", symbol, cur_stop, real_trigger)
            cur_stop = real_trigger
            protection = {**protection, "stop_price": cur_stop,
                          "stop_id": real_id or protection.get("stop_id")}
            if new_stop <= cur_stop + price * TRAIL_MIN_STEP_PCT:
                try:
                    protection_state.set_protection(
                        symbol, entry_price=protection.get("entry_price") or 0.0,
                        take_profit=protection.get("take_profit"),
                        stop_price=cur_stop, size=protection.get("size"),
                        stop_id=protection.get("stop_id"),
                        profile=protection.get("profile"),
                        trailing=True, trail_distance=trail, peak_price=peak)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Falha ao persistir cura do trailing de %s: %s",
                                symbol, exc)
                return {**protection, "peak_price": peak}

        try:
            self.client.cancel_all(symbol)
        except Exception as exc:  # noqa: BLE001
            log.warning("cancel_all falhou pra %s antes do trailing move: %s",
                        symbol, exc)
        try:
            free = self.client.fetch_free_base(symbol)
            tracked = protection.get("size")
            amount = min(free, tracked) if tracked is not None else free
            rearm_size = self.client.amount_to_precision(symbol, amount)
            if rearm_size <= 0:
                # Saldo zerado após cancelar tem DUAS causas possíveis (achado
                # da auditoria de 27/07/2026, mesmo raciocínio já aplicado em
                # _execute_spot_exit pelo fix #27 de 21/07, nunca propagado
                # pra cá): (a) o stop antigo disparou CONCORRENTE ao trailing
                # move — fechamento real; (b) o cancel_all() FALHOU (rede) e o
                # saldo continua preso na ordem de stop AINDA VIVA — a posição
                # está aberta. Tratar (b) como (a) fabricaria um trade_closed
                # falso e apagaria o rastreio de uma posição real e protegida.
                # Antes de reconciliar, confirma que o stop NÃO está mais
                # ativo.
                stop_id = protection.get("stop_id")
                if stop_id:
                    try:
                        stop_order = self.client.fetch_order(stop_id, symbol)
                        if (stop_order or {}).get("status") in ("open", "untriggered"):
                            log.error("Trailing de %s: saldo zerado mas o stop "
                                      "%s AINDA está ativo — cancel_all deve "
                                      "ter falhado; proteção mantida, retry no "
                                      "próximo ciclo", symbol, stop_id)
                            audit("trailing_move_stop_still_active", symbol=symbol,
                                  error="saldo base preso em stop ainda ativo "
                                        "(cancel_all provavelmente falhou)")
                            return {**protection, "peak_price": peak}
                    except Exception as exc:  # noqa: BLE001
                        # Sem confirmação -> segue o fluxo antigo (reconciliar
                        # é melhor que silenciar; _handle_spot_position_closed
                        # ainda tenta confirmar o fill por conta própria).
                        log.warning("Sem consulta do stop %s de %s: %s",
                                    stop_id, symbol, exc)
                # Fechamento concorrente confirmado (ou inconfirmável): o stop
                # antigo disparou CONCORRENTE ao trailing move — mesma
                # reconciliação do caminho de saída (nunca deixar fechamento
                # mudo na trilha).
                log.info("Trailing de %s: saldo base zerado após cancelar — "
                         "provável fechamento concorrente pelo stop; "
                         "reconciliando", symbol)
                try:
                    self._handle_spot_position_closed(symbol, protection)
                except Exception as exc:  # noqa: BLE001
                    log.exception("Erro reconciliando fechamento concorrente "
                                  "de %s: %s", symbol, exc)
                    audit("symbol_cycle_error", symbol=symbol,
                          profile="trailing_stop_move", error=str(exc))
                finally:
                    try:
                        protection_state.clear_protection(symbol)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Falha ao limpar proteção de %s: %s",
                                    symbol, exc)
                return None
            new_order = self.client.set_stop_loss(symbol, "buy", rearm_size,
                                                  new_stop)
            # Audit do sucesso em try PRÓPRIO: se a escrita da trilha falhar
            # (lock do OneDrive) DEPOIS do stop novo já armado, cair no
            # except principal re-armaria o stop ANTIGO — que falharia
            # (saldo já preso no novo) e auditaria trailing_rearm_stop_failed
            # FALSO com a posição perfeitamente protegida (achado da revisão
            # adversarial de 20/07).
            try:
                audit("trailing_stop_moved", symbol=symbol, old_stop=cur_stop,
                      new_stop=new_stop, peak_price=peak, size=rearm_size,
                      stop_id=new_order.get("id"))
                log.info("TRAILING moveu stop de %s: %.2f -> %.2f (pico %.2f)",
                         symbol, cur_stop, new_stop, peak)
            except Exception as audit_exc:  # noqa: BLE001
                log.critical("Trailing moveu o stop de %s mas FALHA ao auditar "
                             "(trilha pode não refletir): %s", symbol, audit_exc)
            try:
                protection_state.set_protection(
                    symbol, entry_price=protection.get("entry_price") or 0.0,
                    take_profit=protection.get("take_profit"),
                    stop_price=new_stop, size=rearm_size,
                    stop_id=new_order.get("id"),
                    profile=protection.get("profile"),
                    trailing=True, trail_distance=trail, peak_price=peak)
            except Exception as save_exc:  # noqa: BLE001
                log.warning("Trailing moveu o stop mas falhou ao persistir "
                            "novo stop_id de %s: %s", symbol, save_exc)
            return {**protection, "stop_price": new_stop, "size": rearm_size,
                    "stop_id": new_order.get("id"), "peak_price": peak}
        except Exception as exc:  # noqa: BLE001
            # NUNCA posição nua: o cancel_all pode ter derrubado o stop
            # antigo — re-arma no preço ANTIGO antes de desistir.
            log.error("Trailing move falhou em %s (%s) — re-armando stop "
                      "antigo em %.2f", symbol, exc, cur_stop)
            try:
                free_now = self.client.fetch_free_base(symbol)
                tracked = protection.get("size")
                amount = min(free_now, tracked) if tracked is not None else free_now
                rearm_size = self.client.amount_to_precision(symbol, amount)
                if rearm_size > 0:
                    old_order = self.client.set_stop_loss(symbol, "buy",
                                                          rearm_size, cur_stop)
                    audit("trailing_move_failed_stop_rearmed", symbol=symbol,
                          stop_price=cur_stop, error=str(exc),
                          stop_id=old_order.get("id"))
                    try:
                        protection_state.set_protection(
                            symbol,
                            entry_price=protection.get("entry_price") or 0.0,
                            take_profit=protection.get("take_profit"),
                            stop_price=cur_stop, size=rearm_size,
                            stop_id=old_order.get("id"),
                            profile=protection.get("profile"),
                            trailing=True, trail_distance=trail,
                            peak_price=peak)
                    except Exception as save_exc:  # noqa: BLE001
                        log.warning("Stop antigo re-armado mas falha ao "
                                    "persistir stop_id de %s: %s",
                                    symbol, save_exc)
            except Exception as rearm_exc:  # noqa: BLE001
                log.critical("FALHA AO RE-ARMAR STOP de %s apos trailing move "
                             "falhar — POSICAO SEM PROTECAO NENHUMA, intervir "
                             "manualmente: %s", symbol, rearm_exc)
                audit("trailing_rearm_stop_failed", symbol=symbol,
                      move_error=str(exc), rearm_error=str(rearm_exc))
            return {**protection, "peak_price": peak}

    def _execute_spot_take_profit(self, symbol: str, protection: dict, price: float) -> None:
        self._execute_spot_exit(symbol, protection, price, kind="take_profit")

    def _execute_spot_signal_exit(self, symbol: str, protection: dict, price: float,
                                  rationale: str) -> None:
        self._execute_spot_exit(symbol, protection, price, kind="signal_exit",
                                rationale=rationale)

    def _execute_spot_exit(self, symbol: str, protection: dict, price: float,
                           kind: str, rationale: str | None = None) -> None:
        """Fecha uma posição spot a mercado — caminho ÚNICO pra TP por
        software e saída por SINAL (20/07/2026). A mecânica é idêntica
        (cancelar o stop pra liberar o saldo, vender, auditar, re-armar em
        falha/parcial); só os nomes de evento e o `reason` do trade_closed
        mudam por `kind`. Generalizado a partir do caminho de TP já validado
        ao vivo — qualquer mudança aqui afeta os DOIS caminhos, testar ambos."""
        # target: alvo numérico do TP, ou o preço corrente na saída por sinal
        # (não existe "alvo" — o sinal mandou sair agora, no preço que tiver).
        target = protection.get("take_profit") if kind == "take_profit" else price
        # Nomes de evento por tipo de saída. take_profit mantém os nomes
        # históricos (catálogo documentado no CLAUDE.md, monitorados desde
        # 17/07); signal_exit ganha os espelhos com o mesmo shape.
        ev = {
            "take_profit": {
                "dry_run": "dry_run_take_profit",
                "exit_failed": "take_profit_exit_failed",
                "rearm_failed": "take_profit_rearm_stop_failed",
                "executed": "take_profit_executed",
                "closed_reason": "take_profit",
                "price_source": "tp_order_fill",
            },
            "signal_exit": {
                "dry_run": "dry_run_signal_exit",
                "exit_failed": "signal_exit_failed",
                "rearm_failed": "signal_exit_rearm_stop_failed",
                "executed": "signal_exit_executed",
                "closed_reason": "signal_exit",
                "price_source": "exit_order_fill",
            },
            # Disparo do trailing por software (20/07): o preço rompeu o
            # nível trailed entre ciclos — mesma semântica de fechamento do
            # trailing_stop do backtester (paridade de exit_reason).
            "trailing_exit": {
                "dry_run": "dry_run_trailing_exit",
                "exit_failed": "trailing_exit_failed",
                "rearm_failed": "trailing_exit_rearm_stop_failed",
                "executed": "trailing_exit_executed",
                "closed_reason": "trailing_stop",
                "price_source": "exit_order_fill",
            },
        }[kind]

        if self.dry_run:
            # NUNCA toca a exchange fora de --live — achado crítico da revisão
            # adversarial de 17/07: antes disto, este caminho ignorava
            # self.dry_run completamente (só o Executor checava), então rodar
            # `python main.py` sem --live ainda cancelava o stop e vendia de
            # verdade assim que o preço batesse o alvo salvo.
            log.info("[DRY_RUN] %s teria executado %s @ %.2f (alvo %.2f)",
                     kind.upper(), symbol, price, target or 0.0)
            audit(ev["dry_run"], symbol=symbol, target=target, price=price,
                  rationale=rationale)
            return

        # Cancela a condicional do stop ANTES de vender: em spot ela ocupa o
        # saldo-base (ver executor.py), então vender antes de liberar seria
        # rejeitado por saldo insuficiente. Janela breve sem stop entre os
        # dois passos — risco aceito e documentado, sem alternativa na API
        # atual da Bybit spot (sem OCO).
        try:
            self.client.cancel_all(symbol)
        except Exception as exc:  # noqa: BLE001
            log.warning("cancel_all falhou pra %s antes da saída (%s) — pode já "
                        "ter sido preenchido pelo stop: %s", symbol, kind, exc)

        try:
            free = self.client.fetch_free_base(symbol)
            # Nunca vende mais que a posição RASTREADA (mesmo padrão de
            # min(size, free) da entrada — executor.py): saldo extra da mesma
            # moeda-base (dust de outra origem, depósito manual) não pertence
            # a este trade e não deve ser liquidado junto (achado da revisão
            # adversarial de 17/07 — antes vendia `free` inteiro sem clamp).
            tracked = protection.get("size")
            # "is not None", não truthy: um tamanho rastreado de 0.0 (ex.:
            # state/spot_protections.json editado manualmente) não pode cair
            # no fallback "sem teto" — mesma classe de bug do teto de capital
            # (achado da 2ª rodada de revisão de 17/07).
            sell_amount = min(free, tracked) if tracked is not None else free
            size = self.client.amount_to_precision(symbol, sell_amount)
            if size <= 0:
                # Reconfirma UMA vez antes de diagnosticar (mesma classe de
                # leitura atrasada/racy do bug #29, 21/07/2026 — lá era a
                # leitura pós-COMPRA; aqui é a leitura pós-CANCEL_ALL): o
                # cancel_all acima pode ter liberado o saldo de verdade, só
                # que esta leitura específica ainda não o reflete assentado.
                # Sem isto, o diagnóstico via stop_id logo abaixo só distingue
                # "cancel_all falhou" (stop ainda aberto/untriggered) de
                # "fechou" — não distingue "cancel_all funcionou mas a
                # leitura veio atrasada" (posição ainda aberta, agora sem
                # stop) de "fechou de verdade", e trataria a primeira como a
                # segunda: fabricaria um trade_closed e apagaria o rastreio
                # de uma posição real e agora desprotegida (achado da revisão
                # adversarial de 27/07/2026).
                free = self.client.fetch_free_base(symbol)
                sell_amount = min(free, tracked) if tracked is not None else free
                size = self.client.amount_to_precision(symbol, sell_amount)
            if size <= 0:
                # Saldo zerado após cancelar tem DUAS causas possíveis:
                # (a) o stop real disparou CONCORRENTE à saída (cancel_all só
                #     libera o saldo depois de rodar) — fechamento real;
                # (b) o cancel_all FALHOU (rede) e o saldo continua preso na
                #     ordem de stop AINDA VIVA — a posição está aberta.
                # Tratar (b) como (a) fabricaria um trade_closed pra uma
                # posição viva e apagaria a proteção (achado da revisão
                # adversarial de 20/07, por 2 lentes independentes). Antes de
                # reconciliar, confirma que o stop NÃO está mais ativo.
                stop_id = protection.get("stop_id")
                if stop_id:
                    try:
                        stop_order = self.client.fetch_order(stop_id, symbol)
                        if (stop_order or {}).get("status") in ("open", "untriggered"):
                            log.error("%s de %s: saldo zerado mas o stop %s "
                                      "AINDA está ativo — cancel_all deve ter "
                                      "falhado; proteção mantida, retry no "
                                      "próximo ciclo", kind, symbol, stop_id)
                            audit(ev["exit_failed"], symbol=symbol, target=target,
                                  error="saldo base preso em stop ainda ativo "
                                        "(cancel_all provavelmente falhou)")
                            return
                    except Exception as exc:  # noqa: BLE001
                        # Sem confirmação -> segue o fluxo antigo (reconciliar
                        # é melhor que silenciar; _handle_spot_position_closed
                        # ainda tenta confirmar o fill por conta própria).
                        log.warning("Sem consulta do stop %s de %s: %s",
                                    stop_id, symbol, exc)
                # Fechamento concorrente confirmado (ou inconfirmável):
                # delega pra mesma reconciliação do loop de fechados —
                # confirma o fill via fetch_order(stop_id) quando possível,
                # em vez de silenciar (achado 3x independente, 18/07).
                log.info("%s de %s: saldo base zerado após cancelar — provável "
                         "fechamento concorrente pelo stop; reconciliando",
                         kind, symbol)
                try:
                    self._handle_spot_position_closed(symbol, protection)
                except Exception as exc:  # noqa: BLE001
                    log.exception("Erro reconciliando fechamento concorrente "
                                  "de %s: %s", symbol, exc)
                    audit("symbol_cycle_error", symbol=symbol,
                          profile=("take_profit_exit" if kind == "take_profit"
                                   else kind), error=str(exc))
                finally:
                    try:
                        protection_state.clear_protection(symbol)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Falha ao limpar proteção de %s: %s",
                                    symbol, exc)
                return
            order = self.client.create_order(symbol, "sell", size, order_type="market")
        except Exception as exc:  # noqa: BLE001
            log.error("Falha ao executar %s de %s (alvo %.2f): %s",
                      kind, symbol, target or 0.0, exc)
            audit(ev["exit_failed"], symbol=symbol,
                  target=target, error=str(exc))
            # Regra da casa: NUNCA posição nua. O cancel_all liberou o saldo
            # antes da venda (necessário pra ela não ser rejeitada) — se a
            # venda falhou, a posição ficou sem proteção. Tenta re-armar o
            # stop ORIGINAL agora, em vez de esperar até ~65s pelo próximo
            # ciclo (o alvo de TP continua salvo — o próximo ciclo tenta a
            # saída lucrativa de novo).
            try:
                free_now = self.client.fetch_free_base(symbol)
                tracked = protection.get("size")
                rearm_amount = min(free_now, tracked) if tracked is not None else free_now
                rearm_size = self.client.amount_to_precision(symbol, rearm_amount)
                if rearm_size > 0:
                    new_stop = self.client.set_stop_loss(symbol, "buy", rearm_size,
                                                         protection["stop_price"])
                    log.warning("Stop RE-ARMADO em %s (%.2f) apos falha na venda (%s)",
                               symbol, protection["stop_price"], kind)
                    # O stop re-armado tem um ID NOVO na exchange — sem
                    # atualizar o arquivo, a confirmação de fechamento
                    # (_handle_spot_position_closed) consultaria o ID antigo
                    # (já cancelado, nunca mais dispara) e nunca confirmaria
                    # o fill de verdade quando esta posição eventualmente
                    # fechar (achado ao implementar a confirmação de stop,
                    # 18/07/2026). Falha aqui não é crítica: a proteção
                    # continua válida na exchange, só a futura auditoria de
                    # fechamento cairia no caminho aproximado. profile/
                    # trailing preservados (20/07) — sem eles o re-arm
                    # apagaria a saída por sinal/trailing da posição.
                    try:
                        protection_state.set_protection(
                            symbol, entry_price=protection.get("entry_price") or 0.0,
                            take_profit=protection.get("take_profit"),
                            stop_price=protection["stop_price"],
                            size=rearm_size, stop_id=new_stop.get("id"),
                            profile=protection.get("profile"),
                            trailing=bool(protection.get("trailing")),
                            trail_distance=protection.get("trail_distance"),
                            peak_price=protection.get("peak_price"))
                    except Exception as save_exc:  # noqa: BLE001
                        log.warning("Stop re-armado mas falha ao persistir novo "
                                    "stop_id de %s: %s", symbol, save_exc)
                else:
                    # rearm_size <= 0: sem exceção nenhuma, então o except de
                    # baixo NUNCA disparava e o re-arm ficava mudo — nem log
                    # crítico, nem evento na trilha (achado da revisão
                    # adversarial de 27/07/2026). Duas causas possíveis, sem
                    # como distinguir só com este dado: (a) a venda teve
                    # sucesso real do lado da Bybit antes da exceção estourar
                    # no cliente (saldo de fato zerado — o loop de
                    # reconciliação do topo do ciclo confirma isso); ou (b) a
                    # venda falhou DE VERDADE e esta leitura veio
                    # atrasada/racy (mesma classe do bug #29 de 21/07, nunca
                    # replicado neste caminho) — a posição segue aberta e SEM
                    # NENHUM stop, já que o cancel_all no topo da função
                    # cancelou o antigo. Audita como falha de re-arm (mesmo
                    # evento crítico do except abaixo) em vez de silenciar.
                    log.critical(
                        "Re-arm de stop de %s (apos %s falhar) leu saldo "
                        "zerado/insuficiente (%.8f) pra re-armar — SEM "
                        "CONFIRMACAO se a posicao ja fechou ou se e leitura "
                        "atrasada; POSICAO PODE ESTAR SEM PROTECAO NENHUMA, "
                        "intervir manualmente: %s",
                        symbol, kind, rearm_amount, exc)
                    audit(ev["rearm_failed"], symbol=symbol,
                          exit_error=str(exc),
                          rearm_error=(f"saldo zerado/insuficiente ao tentar "
                                       f"re-armar (free_now={free_now}) — sem "
                                       "confirmacao se a posicao ja fechou"))
            except Exception as rearm_exc:  # noqa: BLE001
                log.critical("FALHA AO RE-ARMAR STOP de %s apos %s falhar — "
                             "tentando liquidacao de emergencia antes de "
                             "desistir: %s", symbol, kind, rearm_exc)
                # Última tentativa antes de desistir (achado da auditoria de
                # 27/07/2026): re-armar o stop usa set_stop_loss — a MESMA
                # chamada condicional (tpslOrder em spot) que o incidente de
                # hoje confirma sujeita a bloqueio de compliance. Uma venda a
                # MERCADO simples (sem stopLossPrice) não passa por essa
                # categoria — mesma filosofia do fechamento de emergência já
                # usado na ENTRADA (executor.py): não consegue proteger ->
                # elimina o risco fechando de vez, em vez de só alertar.
                try:
                    free_liq = self.client.fetch_free_base(symbol)
                    tracked_liq = protection.get("size")
                    liq_amount = (min(free_liq, tracked_liq)
                                  if tracked_liq is not None else free_liq)
                except Exception:  # noqa: BLE001
                    liq_amount = 0.0
                liquidated = self._emergency_liquidate(
                    symbol, liq_amount, kind,
                    prior_error=f"exit_error={exc}; rearm_error={rearm_exc}")
                if not liquidated:
                    audit(ev["rearm_failed"], symbol=symbol,
                          exit_error=str(exc), rearm_error=str(rearm_exc))
            return

        # Confere quanto REALMENTE foi vendido: uma ordem a mercado pode
        # preencher só parcialmente num livro raso (achado da revisão
        # adversarial de 18/07) — usar o `size` PEDIDO como se fosse o
        # vendido superestimaria o pnl_usdt e, pior, deixaria sobra de
        # posição real sem proteção (o stop original já foi cancelado) sem
        # ninguém perceber, já que a proteção era limpa incondicionalmente.
        filled = order.get("filled")
        # 'filled' vindo 0 EXPLÍCITO (diferente de ausente/None, que já cai
        # no fallback deliberado "assume 100% preenchido" logo abaixo — sem
        # risco, porque `remaining` fica 0 e nenhum re-arm é tentado) tem um
        # efeito bem mais perigoso: `sold` vira 0.0 e o bloco de "fill
        # parcial" mais abaixo tenta re-armar um stop pro TAMANHO INTEIRO de
        # uma posição que a resposta pode só não ter refletido ainda —
        # mesma classe de resposta incompleta/stale já documentada pra
        # average/price em ordem a mercado desta mesma exchange (bugs
        # #17/#19/#25). O re-arm do tamanho inteiro falharia por saldo
        # insuficiente e dispararia um alarme CRÍTICO falso de "posição sem
        # proteção" pra uma venda que na verdade teve sucesso (achado da
        # revisão adversarial de 27/07/2026). Reconfirma via fetch_order
        # (mesma técnica já usada em executor.py pro preço de entrada) antes
        # de aceitar um 0 explícito como venda realmente zerada.
        if filled == 0 and order.get("id"):
            try:
                confirmed = self.client.fetch_order(order.get("id"), symbol)
                if confirmed and confirmed.get("filled"):
                    filled = confirmed.get("filled")
                    order = confirmed
            except Exception as exc:  # noqa: BLE001
                log.warning("Sem confirmacao do fill via fetch_order de %s "
                            "(%s) apos 'filled'=0 na resposta da venda: %s",
                            symbol, order.get("id"), exc)
        sold = float(filled) if filled is not None else size
        fill_price = order.get("average") or order.get("price") or price
        entry_price = protection.get("entry_price") or 0.0

        try:
            audit(ev["executed"], symbol=symbol, target=target,
                  fill_price=fill_price, size=sold, order_id=order.get("id"),
                  rationale=rationale)
            # Sempre audita trade_closed, mesmo sem entry_price conhecido
            # (pnl fica None em vez do evento simplesmente não sair —
            # mesma filosofia do fechamento por stop em
            # _handle_spot_position_closed: a trilha registra QUE fechou
            # mesmo quando não dá pra confirmar o QUANTO).
            pnl_usdt = (fill_price - entry_price) * sold if entry_price else None
            audit("trade_closed", symbol=symbol, side="long", entry_price=entry_price or None,
                  exit_price=fill_price, size=sold, pnl_usdt=pnl_usdt,
                  reason=ev["closed_reason"], exit_price_source=ev["price_source"])
            log.info("%s executado %s @ %.2f (alvo %.2f)",
                     kind.upper(), symbol, fill_price, target or 0.0)
            # Cooldown por símbolo (21/07): este caminho é sempre TP/saída por
            # sinal/trailing (nunca stop_loss) — sempre QUEBRA a sequência de
            # stops seguidos, ver RiskManager.record_trade_close.
            self.risk.record_trade_close(symbol, ev["closed_reason"])
        except Exception as exc:  # noqa: BLE001
            # Dinheiro JÁ mudou de mãos (a venda foi aceita pela exchange) —
            # a falha aqui é só a ESCRITA na trilha (I/O, provável lock do
            # OneDrive — risco documentado em todo o projeto), nunca a
            # operação em si. A proteção é limpa/re-armada de qualquer
            # forma logo abaixo: preferir perder este evento específico
            # (raro) a deixar o PRÓXIMO ciclo reconciliar esta posição como
            # "fechamento externo" usando o stop_price (alvo de PERDA) —
            # inventaria um pnl com sinal errado pra um trade que na
            # verdade foi lucrativo (achado da revisão adversarial de
            # 18/07: reprocessamento duplicado/contraditório se a proteção
            # não for limpa aqui).
            log.critical("Venda (%s) de %s executada (%.8f @ %.2f) mas FALHA "
                         "ao auditar — dinheiro já mudou de mão, trilha pode "
                         "não refletir: %s", kind, symbol, sold, fill_price, exc)

        # Nunca posição nua: se a venda só preencheu PARCIALMENTE (sobra
        # acima do limiar de poeira), o stop original já foi cancelado —
        # re-arma um novo pro restante em vez de limpar a proteção como se
        # a posição tivesse fechado inteira (achado da revisão adversarial
        # de 18/07). Deliberadamente NÃO reconsulta fetch_free_base() aqui:
        # a sobra é `size PEDIDO - sold PREENCHIDO` (derivado da própria
        # resposta da ordem), não uma nova leitura de saldo — reconsultar o
        # saldo livre confundiria a sobra desta venda com saldo alheio na
        # mesma moeda-base (dust de outra origem, depósito manual), a MESMA
        # classe de bug que este arquivo já corrige em outros pontos com
        # `min(free, tracked)`.
        remaining = max(0.0, size - sold)
        remaining_notional = remaining * fill_price if fill_price else 0.0
        if remaining > 0 and remaining_notional >= SPOT_DUST_USDT:
            try:
                rearm_size = self.client.amount_to_precision(symbol, remaining)
                new_stop = self.client.set_stop_loss(symbol, "buy", rearm_size,
                                                      protection["stop_price"])
            except Exception as rearm_exc:  # noqa: BLE001
                log.critical("%s parcial em %s e FALHA ao re-armar stop do "
                             "restante — tentando liquidar o restante a "
                             "mercado antes de desistir: %s",
                             kind, symbol, rearm_exc)
                # Mesmo fallback do outro ponto de re-arm desta função (achado
                # da auditoria de 27/07/2026): `remaining` já é a sobra real
                # (size pedido - sold confirmado pela própria ordem), não uma
                # nova leitura de saldo — não reconsulta fetch_free_base aqui
                # de propósito (mesma razão já documentada acima, pra não
                # confundir a sobra com saldo alheio na mesma moeda-base).
                liquidated = self._emergency_liquidate(
                    symbol, remaining, kind, prior_error=str(rearm_exc))
                if not liquidated:
                    audit(ev["rearm_failed"], symbol=symbol,
                          error=str(rearm_exc))
                return
            # Persistência FORA do try do re-arm (achado da revisão de
            # 20/07): com o stop do restante JÁ armado, uma falha só de I/O
            # aqui não pode virar o alarme crítico de "posição sem proteção".
            try:
                protection_state.set_protection(
                    symbol, entry_price=entry_price,
                    take_profit=protection.get("take_profit"),
                    stop_price=protection["stop_price"], size=rearm_size,
                    stop_id=new_stop.get("id"),
                    profile=protection.get("profile"),
                    trailing=bool(protection.get("trailing")),
                    trail_distance=protection.get("trail_distance"),
                    peak_price=protection.get("peak_price"))
            except Exception as save_exc:  # noqa: BLE001
                log.warning("Stop do restante re-armado mas falha ao persistir "
                            "protecao de %s: %s", symbol, save_exc)
            log.warning("%s de %s preencheu so parcialmente (vendeu %.8f) "
                       "— stop RE-ARMADO pro restante (%.8f)",
                       kind, symbol, sold, rearm_size)
        else:
            # try/except próprio (achado da revisão de 20/07): a venda JÁ
            # aconteceu — uma falha de I/O na limpeza não pode propagar e
            # derrubar o processamento dos DEMAIS símbolos do ciclo. Mantém
            # o symbol_cycle_error na trilha (visibilidade, best-effort) —
            # o reprocessamento contraditório do próximo ciclo continua
            # possível se a limpeza falhar de verdade (mesma classe de
            # resíduo aceito do fix #21; raro, exige lock persistente).
            try:
                protection_state.clear_protection(symbol)
            except Exception as exc:  # noqa: BLE001
                log.critical("Venda (%s) de %s concluída mas FALHA ao limpar a "
                             "proteção — próximo ciclo pode reprocessar como "
                             "fechamento externo: %s", kind, symbol, exc)
                try:
                    audit("symbol_cycle_error", symbol=symbol,
                          profile=("take_profit_exit" if kind == "take_profit"
                                   else kind),
                          error=f"clear_protection falhou pós-venda: {exc}")
                except Exception:  # noqa: BLE001
                    pass

    def _emergency_liquidate(self, symbol: str, size: float, kind: str,
                             prior_error: str) -> bool:
        """Última tentativa antes de desistir de proteger uma posição spot
        (achado da auditoria de 27/07/2026, transição pra mainnet).

        Os dois pontos de re-arm de `_execute_spot_exit` chamam
        `set_stop_loss` — que em spot cria uma ordem condicional (categoria
        `tpslOrder`), a MESMA categoria que o incidente de 27/07 confirma
        sujeita a bloqueio de compliance da Bybit (retCode 10024,
        KYC_PROMPT_TOAST) no rearme do trailing. Uma venda a MERCADO comum
        (sem `stopLossPrice`) não passa por essa categoria — mesma filosofia
        já usada no fechamento de emergência da ENTRADA (executor.py): não
        consegue proteger -> elimina o risco fechando de vez, em vez de só
        alertar e deixar a posição exposta até o próximo ciclo.

        Deliberadamente NÃO mexe em `state/spot_protections.json` nem audita
        `trade_closed` aqui — o próximo ciclo de `_check_spot_exits` vê o
        símbolo sumir de `_open_symbols` (a venda é real) e reconcilia via
        `_handle_spot_position_closed`, reaproveitando a mesma lógica já
        testada de confirmação/pnl aproximado em vez de duplicá-la.

        Devolve True se a venda foi aceita pela exchange (risco eliminado,
        ainda que sem confirmação de preço aqui); False se também falhou —
        aí sim é `naked_position_close_failed` de verdade, intervenção
        manual imediata."""
        try:
            liq_size = self.client.amount_to_precision(symbol, size)
        except Exception:  # noqa: BLE001
            liq_size = size
        if liq_size <= 0:
            log.critical("Liquidação de emergência de %s (%s) impossível — "
                         "saldo lido como zero/insuficiente (%.8f). POSIÇÃO "
                         "PODE ESTAR SEM PROTEÇÃO NENHUMA, intervir "
                         "manualmente: %s", symbol, kind, size, prior_error)
            audit("naked_position_close_failed", symbol=symbol, side="long",
                  size=size, stop_error=prior_error,
                  close_error="saldo zero/insuficiente para liquidar")
            return False
        try:
            self.client.create_order(symbol, "sell", liq_size, order_type="market")
        except Exception as close_exc:  # noqa: BLE001
            log.critical("LIQUIDAÇÃO DE EMERGÊNCIA TAMBÉM FALHOU em %s — "
                         "POSIÇÃO NUA NA EXCHANGE, intervir manualmente: %s",
                         symbol, close_exc)
            audit("naked_position_close_failed", symbol=symbol, side="long",
                  size=liq_size, stop_error=prior_error,
                  close_error=str(close_exc))
            return False
        log.warning("Liquidação de emergência de %s (%s) bem-sucedida após "
                   "falha no stop — posição fechada a mercado (%.8f)",
                   symbol, kind, liq_size)
        audit("naked_position_close", symbol=symbol, side="long",
              size=liq_size, error=prior_error)
        return True

    def _apply_control_signal(self) -> None:
        """Lê sinais de controle deixados pelo MCP (state/control.json) e age.

        Mantém o MCP desacoplado do processo do engine: o MCP só grava o pedido;
        o engine decide. Halt trava novas entradas; reset (deliberado) retoma.

        Confere o campo "environment" gravado pelo MCP contra o ambiente REAL
        deste processo (achado de auditoria, lente "isolamento_estado",
        27/07/2026): sem isto, um pedido feito com o MCP apontando pra testnet
        podia ficar parado no arquivo e ser aplicado cegamente por um engine já
        reiniciado em mainnet (ou vice-versa) — sem qualquer registro de para
        qual ambiente o pedido era. Sinal de ambiente DIFERENTE do atual é
        descartado (nunca aplicado) e a auditoria registra o descarte. Sinal
        sem o campo (escrito antes deste fix) é aplicado como sempre foi —
        comportamento antigo preservado para não quebrar um sinal já em voo."""
        import json
        from pathlib import Path

        ctrl = Path(__file__).resolve().parent.parent / "state" / "control.json"
        if not ctrl.exists():
            return
        try:
            data = json.loads(ctrl.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        signal_env = data.get("environment")
        if signal_env is not None and signal_env != get_environment():
            log.warning(
                "Sinal de controle (%s) ignorado: escrito para ambiente '%s', "
                "processo atual é '%s' — descartado sem aplicar.",
                data.get("action"), signal_env, get_environment(),
            )
            try:
                audit("control_signal_environment_mismatch",
                      action=data.get("action"), signal_environment=signal_env,
                      current_environment=get_environment())
            except Exception:  # noqa: BLE001
                pass
            try:
                ctrl.unlink()
            except OSError:
                pass
            return
        action = data.get("action")
        if action == "halt" and not self.risk.halted:
            self.risk.trip_kill_switch(f"MCP: {data.get('reason', 'halt manual')}")
        elif action == "reset" and self.risk.halted:
            self.risk.reset_kill_switch()
        elif action == "reset_cooldown":
            # Reset manual de cooldown por símbolo (25/07/2026) — mesmo canal
            # desacoplado MCP->control.json->engine do halt/reset do kill
            # switch. Symbol ausente/vazio: ignora (sem símbolo não há o que
            # liberar); reset_cooldown() já trata símbolo sem cooldown ativo
            # como no-op (só loga aviso).
            symbol = data.get("symbol")
            if symbol:
                self.risk.reset_cooldown(symbol)
        # consome o sinal para não reaplicar todo ciclo
        try:
            ctrl.unlink()
        except OSError:
            pass

    def run_once(self) -> None:
        self._apply_control_signal()

        # TP em spot / fechamento auditado em perp rodam mesmo com kill
        # switch ativo: não são entrada nova, são saída/limpeza de posição
        # já existente (mesma lógica do stop, que também nunca é bloqueado
        # pelo kill switch — decisão #B de 16/07). Cada método se auto-gate
        # pelo market_type real — nunca os dois fazem trabalho no mesmo boot.
        # Rodam ANTES da leitura de equity, de propósito (port Bitget,
        # 20/08/2026): `fetch_balance_usdt` agora LEVANTA em vez de degradar
        # (correto — cair pro saldo livre seria o bug #3 antigo, da era
        # Bybit — não confundir com o bug #3 do port Bitget, 25/08/2026,
        # comentado logo abaixo), mas isso significa
        # que um blip transitório de rede não pode mais bloquear a
        # reconciliação de fechamento nem o trailing de uma posição JÁ
        # aberta — elas nunca dependeram de saldo pra existir.
        self._check_spot_exits()

        # Leitura antecipada de posições (bug #3, 25/08/2026): busca UMA VEZ
        # aqui e reusa tanto em _check_perp_exits quanto em _portfolio_state
        # logo abaixo — as duas decisões ("este símbolo fechou de verdade?" e
        # "este símbolo está livre pra uma entrada nova?") passam a enxergar
        # a MESMA fotografia da exchange, na MESMA ordem (fechamento
        # reconciliado ANTES do símbolo poder ser considerado livre). Antes,
        # _check_perp_exits usava self._open_symbols do ciclo ANTERIOR (só
        # _portfolio_state, chamado depois, atualiza esse atributo) — se uma
        # posição fechasse de verdade e uma entrada nova no MESMO símbolo
        # fosse aprovada no MESMO ciclo, a entrada nova sobrescrevia
        # protection_state[símbolo] antes do fechamento antigo ser
        # reconciliado, perdendo pra sempre a identidade (stop_id) da
        # posição fechada — nenhum trade_closed, PnL real nunca contado.
        # Falha aqui NUNCA bloqueia o fechamento/trailing (rodam com o
        # fallback stale de sempre, protegidos pela reconfirmação de tpsl) —
        # mas NÃO pode deixar _portfolio_state buscar uma foto NOVA e
        # DIFERENTE logo abaixo (achado na revisão adversarial do fix,
        # 25/08/2026): se a leitura antecipada falhasse aqui e
        # _portfolio_state tentasse sozinha (comportamento antigo com
        # positions=None), as duas metades da decisão voltariam a enxergar
        # fotografias DIFERENTES da exchange — exatamente o mecanismo do bug
        # #3 original, só que disparado por uma falha de rede em vez de
        # timing. `fetch_failed` marca esse caso pra pular a avaliação de
        # entradas DESTE ciclo inteiro (mesmo padrão já usado quando
        # _portfolio_state levanta abaixo) — nunca decide "símbolo livre?"
        # sem uma foto confiável e ÚNICA.
        fresh_positions: list[dict] | None = None
        fetch_failed = False
        if self.market_type != "spot" and not self.dry_run:
            try:
                fresh_positions = self.client.fetch_open_positions()
            except Exception as exc:  # noqa: BLE001
                fetch_failed = True
                log.warning("Leitura antecipada de posições falhou — "
                            "_check_perp_exits cai de volta pro snapshot do "
                            "ciclo anterior neste ciclo, avaliação de "
                            "entradas novas pulada: %s", exc)
        fresh_open_symbols = (
            self._extract_open_symbols(fresh_positions)
            if fresh_positions is not None else None
        )
        deferred_symbols = self._check_perp_exits(fresh_open_symbols)

        if fetch_failed:
            audit("portfolio_state_read_failed",
                  error="leitura antecipada de posições falhou neste ciclo "
                        "(bug #3): avaliação de entradas novas pulada pra "
                        "nunca decidir 'símbolo livre?' com foto diferente "
                        "da que _check_perp_exits usou")
            return

        try:
            state = self._portfolio_state(fresh_positions)
        except Exception as exc:  # noqa: BLE001
            log.warning("Leitura de portfólio falhou neste ciclo — saída/"
                        "trailing já rodaram acima; pulando avaliação de "
                        "entradas novas: %s", exc)
            audit("portfolio_state_read_failed", error=str(exc))
            return
        self.risk.check_portfolio_health(state)

        if self.risk.halted:
            log.error("Engine pausado pelo kill switch. Aguardando reset manual.")
            return

        profiles = self.cfg["trading"]["profiles"]
        # Símbolos "ocupados": já têm posição na exchange OU entrada aprovada
        # NESTE ciclo. Sem isto, daytrade e swing podiam aprovar LONG e SHORT
        # do mesmo símbolo no mesmo ciclo — em modo one-way da Bybit, a segunda
        # ordem não abre hedge: ela reduz/inverte a primeira. `| deferred_symbols`
        # (bug #3, 25/08/2026): um símbolo cujo fechamento _check_perp_exits
        # ADIOU por incerteza (tpsl_still_pending/tpsl_check_failed) continua
        # rastreado em protection_state, mas está AUSENTE de self._open_symbols
        # (a exchange não o listou neste ciclo) — sem forçá-lo aqui, o
        # risk_manager o veria como livre e aprovaria uma entrada nova que
        # sobrescreveria a identidade da posição antiga, reproduzindo o bug #3
        # por um caminho diferente do original.
        busy: set[str] = set(self._open_symbols) | deferred_symbols
        # Risco residual aceito e documentado (achado na revisão adversarial
        # do fix, 25/08/2026): `busy`/`open_positions`/`total_notional`
        # (acima, em _portfolio_state) ainda dependem de UMA leitura de
        # fetch_open_positions sem reconfirmação — a mesma proteção via
        # tpsl que cobre `deferred_symbols` só existe pra símbolos JÁ
        # rastreados em protection_state (a reconciliação de fechamento só
        # itera sobre eles). Um símbolo genuinamente aberto mas NUNCA
        # rastreado (não deveria existir — o executor persiste proteção em
        # TODA entrada real — mas não é impossível, ex. exatamente entre a
        # ordem e a persistência) escaparia dos dois. Idêntico ao
        # comportamento de ANTES deste fix (não é uma regressão); não
        # corrigido aqui por estar fora do escopo do bug #3 — mitigar
        # exigiria reconfirmação por tpsl pra TODA posição aberta, não só
        # pra fechamentos adiados.
        for cfg_symbol in self.cfg["trading"]["symbols"]:
            symbol = self._market_symbol(cfg_symbol)
            for profile_name, pcfg in profiles.items():
                if not pcfg.get("enabled", False):
                    continue
                if symbol in busy:
                    log.info("PULADO %s/%s: símbolo já com posição/entrada neste ciclo",
                             symbol, profile_name)
                    audit("symbol_skipped", symbol=symbol, profile=profile_name,
                          reason="posição já aberta ou entrada aprovada neste ciclo")
                    continue
                try:
                    snap = build_snapshot(self.client, symbol, pcfg["timeframe"])

                    # Gate de candle (só na camada LLM): o snapshot decide sobre
                    # o último candle FECHADO; se ele é o mesmo da última
                    # decisão deste símbolo/perfil, o sinal seria idêntico —
                    # não paga uma chamada de Claude para reouvir a mesma
                    # resposta. Determinística fica fora do gate de propósito.
                    llm_gate = self._decision_cfg.get("strategy") == "llm"
                    candle_ts = int(snap.candles.iloc[-1]["ts"])
                    gate_key = (symbol, profile_name)
                    if llm_gate and self._last_decided_candle.get(gate_key) == candle_ts:
                        log.debug("Candle %s inalterado p/ %s/%s — LLM não é rechamado",
                                  candle_ts, symbol, profile_name)
                        continue

                    if llm_gate:
                        # Só constrói contexto quando alguém de fato vai lê-lo.
                        # Achado da revisão adversarial de 22/07/2026 (decisão
                        # #G): sem este gate, o BybitDerivativesProvider novo
                        # (funding/open interest/long-short ratio da Bybit)
                        # fazia até 3 chamadas de rede REAIS por símbolo×perfil
                        # em TODO ciclo (~65s), mesmo com a estratégia
                        # determinística (que nunca lê snap.context) — custo
                        # de latência/rate-limit real na produção viva por um
                        # dado 100% descartado. DossierMacroProvider/
                        # DossierOnChainProvider são baratos (leitura de
                        # arquivo local) e toleravam isso; o provider novo não.
                        snap.context = self.context.build(symbol)  # macro/on-chain/derivativos p/ o Claude
                    strategy = self._build_strategy(profile_name)
                    signal = strategy.generate(snap)
                    if llm_gate:
                        # Marca DEPOIS do sinal sair: falha na chamada (rede/
                        # LLM) cai no except abaixo sem marcar, e o próximo
                        # ciclo (~65s) tenta o MESMO candle de novo em vez de
                        # perder a janela inteira de 15 minutos.
                        self._last_decided_candle[gate_key] = candle_ts

                    decision = self.risk.evaluate(
                        signal,
                        state,
                        funding_rate=snap.funding_rate,
                        data_age_sec=snap.age_sec(),
                        profile=profile_name,
                    )
                    if decision.approved:
                        # Fail-closed: o símbolo fica ocupado JÁ na aprovação,
                        # ANTES da execução. Quando a execução falhava (visto na
                        # testnet em 15/07: PermissionDenied na 1ª entrada do
                        # ETH), o símbolo não era marcado e o perfil seguinte
                        # aprovava a direção OPOSTA no mesmo ciclo — em one-way,
                        # a 2ª ordem não abre hedge: reduz/inverte a 1ª. Custo do
                        # fail-closed: uma falha bloqueia o símbolo só até o
                        # próximo ciclo (busy é reconstruído da exchange).
                        busy.add(symbol)
                    result = self.executor.execute(signal, decision)
                    if decision.approved and result is not None:
                        # Reflete a entrada recém-aprovada no estado usado pelas
                        # PRÓXIMAS avaliações deste mesmo ciclo. Sem isto, os
                        # limites agregados (posições, nocional, risco somado)
                        # só valiam entre ciclos: num único ciclo era possível
                        # aprovar 4 entradas cheias e estourar o teto de exposição.
                        # (Fica condicionado ao SUCESSO da execução de propósito:
                        # entrada que falhou não existe na exchange, não deve
                        # consumir teto de posições/nocional.)
                        state.open_positions += 1
                        state.total_notional += decision.position_size * signal.entry_price
                        state.aggregate_risk_pct += self.cfg["per_trade"]["risk_pct"]
                except Exception as exc:  # noqa: BLE001
                    # Falha num símbolo/perfil NÃO derruba o resto do ciclo.
                    # Antes, um erro de rede no 1º símbolo abortava a avaliação
                    # dos demais (e, em --once, matava o processo com traceback).
                    log.exception("Erro em %s/%s: %s", symbol, profile_name, exc)
                    audit("symbol_cycle_error", symbol=symbol,
                          profile=profile_name, error=str(exc))

    def run_forever(self, interval_sec: int = 60) -> None:
        env = get_environment()
        log.info("Engine iniciando em %s | DRY_RUN=%s", env.upper(), self.executor.dry_run)
        audit("engine_start", environment=env, dry_run=self.executor.dry_run)
        try:
            while True:
                try:
                    self.run_once()
                except Exception as exc:  # noqa: BLE001
                    # Erro num ciclo não derruba o loop; é logado e o ciclo é pulado.
                    log.exception("Erro no ciclo: %s", exc)
                    audit("cycle_error", error=str(exc))
                time.sleep(interval_sec)
        except KeyboardInterrupt:
            log.warning("Interrompido pelo operador (Ctrl+C). Encerrando.")
            audit("engine_stop", reason="manual")
