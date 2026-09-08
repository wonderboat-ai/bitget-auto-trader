"""Caminho de `state/control.json` (canal MCP→engine de halt/reset), com
override por `CONTROL_STATE_PATH`.

Fecha um buraco de isolamento achado em
`research/PLANO-2026-08-31-estrategia-paralela-momentum.md` (item -1d, "achado
mais crítico da crítica"): ao contrário de `AUDIT_PATH`
(`src/logger.py`)/`KILL_SWITCH_STATE_PATH`/`COOLDOWN_STATE_PATH`
(`src/risk/*_state.py`)/`PROTECTION_STATE_PATH`
(`src/execution/protection_state.py`) — que já suportam override desde antes —
o caminho de `control.json` era hardcoded em dois lugares
(`src/engine.py:_apply_control_signal`, `mcp_server.py:_write_control_signal`),
sem nenhuma forma de isolar uma segunda instância do motor. Qualquer processo
que escrevesse `{"action": "halt", "environment": "mainnet", ...}` no caminho
default seria obedecido pelo motor perp real, mesmo que a intenção fosse para
outra instância.

Ao contrário de `kill_switch_state.py`, este módulo NÃO isola por
`ENVIRONMENT` por padrão — `control.json` sempre foi um arquivo só, com o
campo `environment` gravado DENTRO do payload e conferido por
`_apply_control_signal` (bug #33, 27/07/2026). Mudar esse comportamento aqui
seria alterar algo que já funciona; só a via de override explícito é nova."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent


def _resolve_state_path() -> Path:
    override = os.environ.get("CONTROL_STATE_PATH")
    if override:
        p = Path(override)
        return p if p.is_absolute() else ROOT / p
    return ROOT / "state" / "control.json"


STATE_PATH = _resolve_state_path()
