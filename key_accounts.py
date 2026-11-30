"""Key Accounts tab (Phase 4).

Selection logic only. Card structure / computation / rendering live in
`client_pulse.py` because both tabs share them (scope §286 LOCKED — "Same
card structure on both tabs; only selection logic differs"). The two-module
split is in place so the orchestrator's wiring + the smoke test stay
explicit about which selection path runs.

Selection rule (scope §283): every client whose Group is flagged
Is_Key_Account=Y in `Client_Mapping.csv`. Always shown regardless of status
— this is the leadership-facing tab. No cap.

Sort order: same status-worst-first + exposure tie-break as Pulse (scope
§593 / O20 LOCKED), inherited from `build_all_cards`.
"""
from __future__ import annotations

import client_pulse


def build_dashboard_data(
    commitments: list[dict],
    actuals: list[dict],
    mrm_inv: dict,
    mapping: dict,
    resolver,
    today_str: str,
) -> dict:
    """Single entry point — same signature as the Pulse builder."""
    return client_pulse.build_key_accounts_dashboard_data(
        commitments, actuals, mrm_inv, mapping, resolver, today_str,
    )


def render_tab_html(data: dict) -> str:
    """Re-export the shared renderer."""
    return client_pulse.render_key_accounts_tab_html(data)


# Re-exports so `tracker.run` can wire Key Accounts into HTML the same way
# Phase 3 wires QA Production (constant strings + JS block).
TAB_BUTTON = client_pulse.KEY_ACCOUNTS_TAB_BUTTON
