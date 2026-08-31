"""Contrato do SINAL — a fronteira entre 'quem decide' e 'quem controla risco'.

Na Fase 1 o sinal vem de uma estratégia determinística. Na Fase 3, virá do Claude
com EXATAMENTE este mesmo formato. A camada de risco não sabe (nem precisa saber)
quem produziu o sinal — ela só valida e veta.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum


class Direction(str, Enum):
    LONG = "long"
    SHORT = "short"
    FLAT = "flat"  # nenhum trade


# Passo mínimo do trailing stop (fração do preço): o stop trailed só é
# efetivado quando melhora além disto. Definido AQUI (o contrato do trailing
# vive neste módulo) porque live (engine) e replay (backtester) precisam da
# MESMA constante — paridade é requisito, não coincidência. No live o passo
# evita churn de cancelar/recriar a ordem condicional a cada micro-avanço;
# no backtest ele existe só pra espelhar esse comportamento.
TRAIL_MIN_STEP_PCT = 0.001


def breakeven_price(entry_price: float, is_long: bool, fee_rate: float,
                    margin_rate: float = 0.0) -> float | None:
    """Preço de saída em que a operação fecha EXATAMENTE no zero, já pagas as
    DUAS taxas (a da entrada e a da saída). Acima dele (long) o trade é
    lucrativo líquido; abaixo, não.

    Vive aqui pelo mesmo motivo de `TRAIL_MIN_STEP_PCT`: live (engine) e replay
    (backtester) precisam da MESMA conta, senão o piso de breakeven medido na
    pesquisa não é o piso que a produção aplica.

    Dedução (long, quantidade q, taxa f por perna, cobrada sobre o nocional de
    cada perna — que é como a Bitget cobra):

        lucro_líquido = (saída − entrada)·q − entrada·q·f − saída·q·f ≥ 0
        saída − entrada ≥ entrada·f + saída·f
        saída·(1 − f)   ≥ entrada·(1 + f)
        saída           ≥ entrada·(1 + f)/(1 − f)

    Short é o espelho: `entrada·(1 − f)/(1 + f)`.

    Repare que NÃO é `entrada·(1 + 2f)`: a taxa de saída incide sobre o preço de
    SAÍDA, não sobre o de entrada. A diferença é de segunda ordem (com f=0,06%
    dá 0,12007% contra 0,12%), mas errar o sinal dessa correção põe o piso do
    lado errado do zero — que é exatamente o que esta função existe pra evitar.

    `margin_rate` (25/08/2026, medido: slippage médio de -0,011% entre o
    gatilho do piso e o fill real — 11 de 12 trades reais saíram abaixo do
    ponto teórico de zero, porque o piso dispara como ordem a MERCADO e o
    fill quase nunca cai exatamente no gatilho). Empurra o piso mais fundo no
    lado lucrativo do zero teórico, na mesma direção do fee — long multiplica
    por cima, short por baixo — pra que o fill esperado, mesmo com slippage
    típico, ainda feche com líquido positivo em vez de exatamente zero.
    0.0 (default) preserva o comportamento antigo, sem margem nenhuma.

    Devolve None quando não dá pra responder com honestidade (entrada ausente
    ou taxa fora de faixa) — o chamador trata isso como "sem piso", nunca como
    piso zero."""
    if not entry_price or entry_price <= 0 or not math.isfinite(entry_price):
        return None
    if fee_rate is None or not math.isfinite(fee_rate) or fee_rate < 0 or fee_rate >= 1:
        return None
    if margin_rate is None or not math.isfinite(margin_rate) or margin_rate < 0:
        margin_rate = 0.0
    if is_long:
        return entry_price * (1.0 + fee_rate) / (1.0 - fee_rate) * (1.0 + margin_rate)
    return entry_price * (1.0 - fee_rate) / (1.0 + fee_rate) * (1.0 - margin_rate)


def breakeven_armado(peak: float, entry_price: float, trail_distance: float,
                     piso: float, is_long: bool, arm_r: float) -> bool:
    """O piso de breakeven já pode entrar em vigor nesta posição?

    `arm_r` é o quanto o preço precisa ter andado A FAVOR, em múltiplos da
    distância do stop inicial (1R), antes de o piso armar:

        arm_r = 0    -> arma assim que o pico passa do breakeven
        arm_r = 0.5  -> arma só depois de meio R a favor
        arm_r = 1.0  -> arma só depois de 1R a favor

    Existe porque `arm_r = 0` foi MEDIDO e é ruim: com stop de 1,5×ATR, o preço
    passa a maior parte do trade perto da entrada, e um stop parado no
    breakeven é colhido pelo ruído — mais entradas, mais fee, menos alvos
    atingidos. Adiar o armamento troca "protege quase todo trade que ficou
    positivo" por "protege só os que andaram de verdade".

    O gatilho nunca fica ABAIXO do próprio breakeven (long): não faz sentido
    armar um piso num ponto onde a operação ainda perde dinheiro."""
    if piso is None or not trail_distance or arm_r is None or arm_r < 0:
        return False
    if is_long:
        gatilho = max(piso, entry_price + arm_r * trail_distance)
        return peak > gatilho
    gatilho = min(piso, entry_price - arm_r * trail_distance)
    return peak < gatilho


@dataclass(frozen=True)
class Signal:
    symbol: str
    direction: Direction
    conviction: float          # 0.0 a 1.0
    entry_price: float
    stop_price: float          # OBRIGATÓRIO se direction != FLAT
    take_profit: float | None
    profile: str               # "daytrade" | "swing"
    rationale: str             # por que esse trade (vai pra auditoria)
    # Trailing stop (20/07/2026): quando True, o stop desta posição sobe
    # travando lucro conforme o preço avança (distância = |fill - stop| da
    # entrada, mantida a partir do pico visto). Default False preserva o
    # comportamento validado (stop fixo + TP fixo) em todo chamador antigo.
    trailing: bool = False

    def is_actionable(self) -> bool:
        return self.direction in (Direction.LONG, Direction.SHORT)
