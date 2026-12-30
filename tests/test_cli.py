from __future__ import annotations

import builtins

from review_agent import cli
from review_agent.workspace import LocalWorkspace
from tests.test_graph import AFTER, DIFF, scripted_client


def test_cli_eof_on_prompt_defaults_to_no(tmp_path, monkeypatch, capsys):
    ws = LocalWorkspace(diff=DIFF, files={"app/db.py": AFTER})
    ws.owner = "owner"
    ws.repo = "repo"
    ws.number = 1

    monkeypatch.setattr(cli.GitHubWorkspace, "from_ref", classmethod(lambda cls, ref, **kw: ws))
    real_deps = cli.Deps
    monkeypatch.setattr(
        cli,
        "Deps",
        lambda **kw: real_deps(**{**kw, "client": scripted_client()}),
    )

    def raise_eof(_prompt=""):
        raise EOFError

    monkeypatch.setattr(builtins, "input", raise_eof)

    rc = cli.main(["review", "owner/repo#1", "--db", str(tmp_path / "cli.sqlite")])
    assert rc == 0
    assert ws.posted == []
    assert "Not posted." in capsys.readouterr().out
