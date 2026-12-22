"""Reader for verified X (Twitter) beat-reporter & sports-media news cache.

Because the standalone Python paper daemon runs unattended on the box without MCP access,
verified X checks (filtered to is:verified authors with high follower counts / known sports
media & beat reporters) are written into state/x_news_cache.json and read on every cycle.
If a game has an active 'veto' entry (e.g., breaking star scratch or unpriced late injury
news), the consensus engine skips trading that game and logs the X snapshot.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path


def load_x_check(cache_path: Path, game_key: str, an_game_id: int | None = None) -> dict:
    if not cache_path.exists():
        return {"status": "unchecked", "note": "no x_news_cache.json present"}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"status": "unchecked", "note": f"cache read error: {exc}"}
    games = data.get("games") or {}
    entry = games.get(game_key) or (games.get(str(an_game_id)) if an_game_id is not None else None)
    if not entry:
        return {"status": "unchecked", "cache_updated_utc": data.get("updated_utc")}
    exp = entry.get("expires_utc")
    if exp:
        try:
            exp_dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
            if datetime.now(timezone.utc) > exp_dt:
                return {"status": "expired", "checked_utc": entry.get("checked_utc")}
        except ValueError:
            pass
    return entry
