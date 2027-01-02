# Local CLI wrapper applying the same entry controls as the combined runner.
import os
import sys
from pathlib import Path

from paper.v3_common import run_cli
from paper.v4_common import DEFAULT_UNTIL_V4
from paper.v5_common import DEFAULT_UNTIL_V5
from paper.entry_controls import CappedComputerOneDesk, PAUSED

if __name__ == "__main__":
    name = Path(os.environ.get("PAPER_HOME", "")).name
    classes = {"computer_one": CappedComputerOneDesk, **PAUSED}
    if name not in classes:
        raise SystemExit("unsupported account: " + name)
    until = DEFAULT_UNTIL_V5 if name == "v5_weather_no" else DEFAULT_UNTIL_V4
    sys.exit(run_cli(classes[name], default_until=until))
