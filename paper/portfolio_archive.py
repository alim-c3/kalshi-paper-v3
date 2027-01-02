"""Archive configuration for the Dec 30 paper portfolios. No strategy logic."""
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "paper" / "portfolio_archive.json"
ARCHIVE = ROOT / "reports" / "archive_dec30"


def config():
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def has_exposure(name):
    p = ROOT / "live" / name / "state" / "portfolio.json"
    if not p.exists():
        return False
    st = json.loads(p.read_text(encoding="utf-8"))
    # Fail closed if the saved state is malformed.
    return bool(st["positions"] or st["open_orders"])


def is_archived(name):
    return name in config()["archived"] and not has_exposure(name)


def restore_reopened():
    """Restore reopened accounts once; the GitHub loop remains the only state writer."""
    for name in config().get("reopened", {}):
        if name == "refined" or name not in ("v3_revised", "v3_favorites", "v3_underdog_weather", "computer_one", "computer_two", "v5_weather_no"):
            raise RuntimeError("unsupported reopened account: " + name)
        if name in config()["archived"]:
            continue
        dest = ROOT / "live" / name
        if (dest / "state" / "portfolio.json").exists():
            continue
        src = ARCHIVE / name
        latest = ROOT / "reports" / "archive_jan2" / name
        if name in ("computer_two", "v5_weather_no"):
            src = latest
        if not (src / "state" / "portfolio.json").exists():
            raise RuntimeError("missing archived state for " + name)
        for part in ("state", "ledger", "proof"):
            if (src / part).exists():
                shutil.copytree(src / part, dest / part, dirs_exist_ok=True)
        if (src / "paper.yaml").exists():
            shutil.copy2(src / "paper.yaml", dest / "paper.yaml")
        print("Restored reopened account", name, flush=True)
