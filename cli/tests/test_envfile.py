from __future__ import annotations

from pathlib import Path

from graphico_cli import envfile


def test_update_keeps_other_keys_comments_and_order(tmp_path: Path) -> None:
    path = tmp_path / ".env.local"
    path.write_text("# mine\nA=1\nSECRET_KEY=abc\nA=2\nB=keep\n")
    envfile.update(path, {"A": "9", "NEW": "has space"})
    lines = path.read_text().splitlines()
    assert lines[0] == "# mine"
    assert lines[1] == "A=1"  # only the last line of a name changes
    assert "A=9" in lines
    assert "SECRET_KEY=abc" in lines
    assert "B=keep" in lines
    assert lines[-1] == "NEW='has space'"
    assert path.stat().st_mode & 0o777 == 0o600


def test_parse_handles_quotes_export_and_comments() -> None:
    values = envfile.parse("export A='x y'\n# B=1\nC=\"q\"\nD=plain # note\n")
    assert values == {"A": "x y", "C": "q", "D": "plain"}


def test_mask_hides_secrets_and_missing_reports_blank() -> None:
    assert envfile.mask("LLM_GATEWAY_API_KEY", "sk-123") == "•" * 8
    assert envfile.mask("GRAPH_LLM_MODEL", "m") == "m"
    assert envfile.missing({"A": " ", "B": "x"}, ("A", "B", "C")) == ["A", "C"]
