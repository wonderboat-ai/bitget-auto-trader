# Plano de implementação — melhorias de edge/execução (30/08/2026)

> Gerado a partir da análise de PnL de 30/08/2026 (33 trades reais, PnL líquido
> estimado −12,78 USDT, cluster de 6 stops correlacionados em 25 minutos que
> zerou a carteira) e de um painel adversarial de 14 hipóteses (18 agentes,
> 4 lentes independentes + verificação cética individual de cada sugestão
> contra a pesquisa já documentada no `CLAUDE.md` e contra os dados do dia).
> O rascunho deste plano passou por uma segunda rodada de crítica adversarial
> (2 lentes: conformidade com as regras do projeto, e sequenciamento/lacunas)
> — os 8 achados dessa crítica já estão incorporados abaixo, marcados com
> **[crítica]** onde mudaram algo do rascunho original.
>
> **Nada aqui é edge.** O achado que continua de pé, reforçado mais uma vez:
> a família EMA20/50+RSI é a pior testada em múltiplos datasets independentes.
> Este plano tem duas categorias de valor: (1) instrumentação/eficiência que
> não muda expectativa, e (2) pesquisa que pode ou não achar edge — e que,
> se achar, ainda precisa do mesmo rigor adversarial que já reprovou 2
> tentativas anteriores de promover uma estratégia nova.

## Regras que este plano nunca pode violar (resumo operacional)

1. Nenhuma mudança de parâmetro de risco/YAML entra em produção sem aprovação
   explícita do Lucas, com o número específico — nunca decisão automática.
2. Nenhuma mudança de risco OU EXECUÇÃO vai a produção sem validação em
   backtest/walk-forward antes.
3. Resultado "promissor" isolado exige verificação adversarial completa antes
   de virar decisão — critério de aceitação ingênuo já provou não discriminar
   nada (grade de 300 configs, 100% medianas positivas na mesma janela).
4. Suíte de testes NUNCA roda com o motor ao vivo — sempre motor parado, de
   uma cópia fora da pasta do projeto.
5. Mudança em `engine.py`/`risk_manager.py` só vale no próximo `engine_start`
   — e religar `--live` é sempre um ato humano do Lucas, **decisão separada**
   da aprovação do parâmetro em si.
6. Todo campo novo de estado nasce com teste de regressão cobrindo **todos**
   os caminhos de código que gravam aquele registro — é a lição do bug #51
   (`opened_ts` apagado por um único caminho que esqueceu de repassar o
   campo).
7. Não reabrir sem evidência nova forte: `tp_rr` mais baixo (piorou, medido);
   desligar o piso de breakeven (decisão consciente, já não cria edge mas
   fica ligado); a hipótese "piso de breakeven libera espaço no cap agregado"
   (refutada nos dados de hoje — o cap nunca teve mais de 4 posições
   simultâneas).
8. `research/data_3/` está queimado para seleção — serve para medir uma regra
   **fixa**, nunca para escolher/ajustar um parâmetro novo olhando o mesmo
   dataset.

---

## Fase 0 — Instrumentação (risco zero, não muda comportamento de trade)

**0.1 — Gravar fee real e PnL líquido no evento `trade_closed`.**
Hoje `pnl_usdt` é sempre bruto; toda análise de PnL real precisa estimar a
fee na mão (0,06%/perna). Capturar o fee real via `fetch_my_trades` (o mesmo
mecanismo que `fetch_last_close_fill` já usa) em vez de aproximar.

- **[crítica]** `trade_closed` é emitido por pelo menos 6-7 caminhos
  distintos (TP spot, stop spot confirmado, `external_close_unconfirmed`, TP
  perp, stop perp, saída de trailing, liquidação de emergência). Antes de
  escrever o teste, **listar todos os caminhos existentes** e o teste de
  regressão precisa cobrir cada um deles nomeadamente — não um cenário
  representativo único. É exatamente a classe de erro do bug #51 (um
  caminho raro esquecido, campo sai `null` em silêncio).
- Motor parado, suíte completa antes de subir.

**0.2 — Gravar `mfe_r` e `fill_slippage_pct` em `trade_closed`.**
- `mfe_r`: derivado do `peak_price` já rastreado. **Rotular explicitamente
  como MFE amostrado por ciclo de ~60s, nunca como MFE de tick real** — é a
  mesma ressalva que a correção de 19/08 já documentou (`peak_price` só
  atualiza quando o trailing MOVE; agora com `_persist_peak_only`, atualiza
  a cada avanço, mas o motor ainda amostra por ciclo, não continuamente).
- `fill_slippage_pct`: `null` sempre que `exit_price_source` for aproximado
  (`external_close_unconfirmed`/`stop_price_target_approx`) — nesse caso
  `exit_price` É o alvo por construção, então "slippage zero" seria um
  número espúrio, não uma medição.
- **[crítica]** Mesma exigência do item 0.1: teste de regressão explícito
  cobrindo **todos** os pontos que chamam `set_protection`/equivalente,
  provando que `mfe_r` não é zerado/descartado por nenhum caminho — nomeando
  o padrão do bug #51 como o cenário a cobrir. Isto não é opcional só porque
  o campo "parece" aditivo/de baixo risco.

---

## Fase 1 — Pesquisa pura offline (a pergunta que importa: existe edge?)

**1a. Poder preditivo puro do sinal.** Medir hit-rate/information coefficient
do cruzamento EMA20/50 + RSI **sem** simular stop/TP/trailing, com null de
permutação, reportando IC ajustado por fee (nunca IC bruto). Pode rodar sobre
`research/data_3/` — é medição de uma regra **fixa**, não seleção de
parâmetro (permitido pela regra 8).

**1b. Estudo de eventos.** Formalizar "cluster" (N símbolos com `stop_loss`
numa janela curta) e medir, na trilha real completa + `research/data_3/`,
que fração do R negativo agregado vem de clusters correlacionados vs.
sangria trade-a-trade. Também é medição sobre regra fixa — permitido.

**1c. Valor relativo cross-sectional entre os 5 símbolos** (ranking por força
relativa, dimensionado pra beta~0) — sinal **novo**, nunca testado.
- **[crítica] Isto NÃO pode ser validado só em `research/data_3/`.** Rodar
  uma hipótese de sinal nova sobre um dataset já queimado é seleção sobre
  dataset visto, mesmo com painel adversarial depois — o painel audita a
  qualidade da análise, não resolve o problema de amostra. **Baixar um
  dataset fresco antes de qualquer resultado de 1c virar decisão** (mesmo
  "promissor"); o painel adversarial entra DEPOIS dessa confirmação fora de
  amostra, nunca no lugar dela.
- Breadth estatístico é pequeno (N=5) — ceticismo redobrado, mais forte que
  o argumento de correlação que motiva a ideia.

**Gate da Fase 1**: qualquer resultado promissor em 1a/1b/1c exige o mesmo
painel adversarial (6 lentes + céticos) já usado 3x neste projeto antes de
qualquer promoção — sem exceção, mesmo pra 1a/1b que usam dataset já visto
mas de forma permitida (regra fixa).

---

## Fase 2 — Pesquisa de portfólio/correlação

**Pré-requisito de engenharia (novo, adicionado pela crítica) — [crítica]**:
confirmar ou construir um harness que simule os 5 símbolos **simultaneamente**
com estado de portfólio compartilhado (posições abertas, risco agregado) e
com o **cooldown por símbolo (3 níveis) ativo dentro do mesmo harness** —
os harnesses existentes (`harness.py`/`harness_perp.py`) rodam por série
independente, o que não mede o efeito de portfólio corretamente. Sem isso,
o benefício de 2c fica superestimado (o cooldown individual já pausaria
muitos casos sozinho).

**2a. Efeito de baixar `max_open_positions` de 5 para um valor fixo.**
- **[crítica]** Fixar **um único valor candidato antes de rodar** (ex.: 3,
  não uma faixa "2-3") — testar uma faixa e escolher o melhor resultado
  depois de ver o dataset é exatamente o erro que a regra 8/achado #7 existe
  para impedir.

**2b. Efeito de sizing decrescente por posição concorrente já aberta
(soft cap).**
- **[crítica]** Mesma exigência: documentar a escada final (ex.: 100/75/50/
  25/25%) **antes** de medir, nunca ajustar olhando o resultado no mesmo
  dataset.

**2c. Efeito de um disjuntor de portfólio** (pausar só entradas NOVAS,
nunca fechar posição aberta, se N stops de prejuízo baterem em símbolos
diferentes numa janela curta).
- **[crítica] Depende de 1b, não é paralelo de verdade.** A definição de
  "cluster" (N símbolos, janela) que 2c precisa pra desenhar o disjuntor é
  exatamente o que 1b formaliza e valida contra o histórico. Se 1b achar
  outro N/janela, o número já medido em 2c fica obsoleto. **Sequenciar 2c
  para começar só depois de 1b entregar a definição formalizada** — ou, se
  precisar rodar em paralelo por tempo, marcar o limiar usado em 2c como
  placeholder explícito a recalibrar com o resultado de 1b.

**Critério de decisão (2a/2b/2c)**: R/trade médio deve ficar ~igual (não é
pra mudar edge) — o que se mede é redução no percentil 5 de retorno diário e
na frequência de acionamento do kill switch de 3%.

**Gate da Fase 2 — [crítica, era mais fraco no rascunho]**: além da
metodologia A/B rigorosa (mesma do piso de breakeven, kill switch
neutralizado), qualquer achado de 2a/2b/2c exige o **mesmo painel
adversarial de 6 lentes + céticos** antes de virar candidata à aprovação do
Lucas — não basta "walk-forward + números concretos".

---

## Fase 3 — Eficiência de custo (não cria edge, mas legítima se validada)

**3a. Confirmar taxa maker da Bitget UTA** via API/documentação. Custo zero,
sem código.

**3b. Ordem limit de entrada com fallback a mercado** (só se 3a confirmar
ganho significativo).
- **[crítica]** Isto é mudança de EXECUÇÃO, não só engenharia de integração
  — precisa da mesma régua de 2/3c, não ficar de fora do gate:
  - Simulação/replay contra dados históricos (tick ou candle fino) medindo
    taxa de preenchimento e slippage esperado — não só "testar
    exaustivamente com motor parado".
  - Implementar atrás de uma chave YAML (ex.: `execution.order_type`) que
    permita reverter pra mercado puro sem mudança de código.
  - Enumerar e cobrir explicitamente os casos de borda antes de qualquer
    dinheiro real: preenchimento parcial, não-preenchimento, corrida entre
    fallback e fill tardio.

**3c. Freio de frequência pra chop sem prejuízo** (throttle de reentradas
near-zero no mesmo símbolo, contador **separado** do `consecutive_stops` já
existente — nunca reclassificar motivo de fechamento nem contaminar a
contagem de cooldown por perda já decidida). Testar em backtest primeiro,
comparando fee economizada vs. oportunidade perdida.

---

## Fase 4 — Gate de decisão com o Lucas

Toda mudança candidata das Fases 2 e 3 (incluindo **3b, que o rascunho
original deixava de fora** — [crítica]) só entra em produção depois de,
nesta ordem:

1. Validada em backtest/walk-forward com a metodologia rigorosa acima
   (harness de portfólio pra 2a/2b/2c; replay de fill/slippage pra 3b).
2. Passada pelo mesmo painel adversarial (6 lentes + céticos) já usado 3x
   no projeto.
3. Apresentada ao Lucas com números concretos de walk-forward — nunca
   estimativa extrapolada de um único dia.
4. Aprovação explícita dele, com o valor específico, documentada no YAML
   com o racional completo (mesmo padrão do comentário extenso que já existe
   pro piso de breakeven). — **[crítica]** adicionados os itens 5-6 abaixo,
   que faltavam no rascunho original:
5. Suíte de testes 100% verde, rodada com o motor **parado**, a partir de
   uma cópia fora da pasta do projeto.
6. Teste de regressão cobrindo cada caminho de código que grava o
   estado/campo novo (contador do disjuntor, tabela de sizing, contador de
   throttle) — mesmo padrão do bug #51.
7. **Depois** de tudo isso: parar o motor, aplicar a mudança, e o restart
   `--live` é sempre feito/confirmado pelo Lucas no momento — nunca
   automatizado pela sessão que implementou a mudança. Esta é uma decisão
   **separada** da aprovação do parâmetro (item 4).

---

## Não fazer (já decidido/refutado, não reabrir sem evidência nova forte)

- Baixar `tp_rr` (testado em walk-forward, piorou: −36,90% vs −23,29%).
- Desligar o piso de breakeven (testado em A/B rigoroso, decisão consciente
  do Lucas de manter mesmo sem edge).
- Reinvestigar "o piso de breakeven libera espaço no cap agregado" — já
  refutada pelos dados de 30/08 (o cap nunca teve mais de 4 posições
  simultâneas; a fórmula é contagem fixa, cega a estado de trailing).

## Ordem sugerida

Fase 0 primeiro (passivo, beneficia toda medição seguinte). Fase 1a/1b podem
rodar em paralelo com o pré-requisito de harness da Fase 2 sendo construído.
Fase 1c espera dataset fresco antes de qualquer conclusão. Fase 2c espera a
definição formalizada de 1b antes de fixar seu limiar. Fase 3a é imediata e
barata. Fase 3b só depois de 3a confirmar ganho, e entra no gate completo da
Fase 4 como qualquer outra mudança de risco/execução. Fase 4 é pontual, a
cada mudança candidata que sobreviver às fases anteriores — nunca em lote.
