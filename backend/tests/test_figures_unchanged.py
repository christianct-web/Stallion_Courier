"""Uploads, locks and labels must not move a figure.

figures_main.json was recorded from main at b4786b0, before this work. To
change a figure on purpose, get a broker's answer first, then record it again:
    python tests/figures_set.py record . tests/figures_main.json --small
"""
import json
from pathlib import Path

from tests.figures_set import collect, compare


def test_every_figure_is_what_main_gave(monkeypatch, tmp_path):
    for k in ("STALLION_ENV", "STALLION_API_KEY", "STALLION_BROKERS", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    now = json.loads(json.dumps(collect(True, tmp_path, monkeypatch.setattr)))
    main = json.loads(Path(__file__).with_name("figures_main.json").read_text())
    assert compare(main, now)[0] == []
