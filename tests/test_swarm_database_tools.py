import subprocess

import pytest


@pytest.mark.parametrize("failure_at", [0, 1, 2])
def test_pre_commit_git_failure_is_not_a_clean_tree(monkeypatch, failure_at):
    import scripts.dual_model_mcp as dm

    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        result = subprocess.CompletedProcess(args, 1 if len(calls) - 1 == failure_at else 0,
                                             stdout="", stderr="git failed")
        if failure_at == 2 and len(calls) == 2:
            result.stdout = "diff --git a/x b/x"
        if kwargs.get("check"):
            result.check_returncode()
        return result

    monkeypatch.setattr(dm.subprocess, "run", fake_run)
    monkeypatch.setattr(dm, "_invoke_ai", lambda *a, **kw: pytest.fail("AI called"))
    dm.execute_pre_commit_check()
    assert dm._last_pre_commit_verdict == "FIX_REQUIRED"
    assert len(calls) == failure_at + 1
