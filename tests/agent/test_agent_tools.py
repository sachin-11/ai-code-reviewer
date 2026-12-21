from agent.tools.agent_tools import apply_fix


def test_apply_fix_reports_snippet_line_range(tmp_path):
    (tmp_path / "m.py").write_text("a = 1\nb = 2\nc = 3\nd = 4\n", encoding="utf-8")
    result = apply_fix("m.py", "b = 2\nc = 3", "b = 20\nc = 30", str(tmp_path))
    assert result["staged"] is True
    assert (result["line_start"], result["line_end"]) == (2, 3)


def test_apply_fix_rejects_snippet_not_in_file(tmp_path):
    (tmp_path / "m.py").write_text("a = 1\n", encoding="utf-8")
    result = apply_fix("m.py", "zzz", "yyy", str(tmp_path))
    assert result["staged"] is False
