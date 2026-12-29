from unittest.mock import AsyncMock, Mock

import pytest

from devswarm.agents.qa_schema import QARedCheckError, QATestSuite
from devswarm.pipeline import _discard_failed_drafts, _interfaces
from devswarm.platform.outbound_filter import CloudGateway, PayloadSizeExceededError
from devswarm.providers.base import ChatMessage, ProviderResponse, ToolCall
from devswarm.reviewer import SwarmReviewer


def response(reason):
    return ProviderResponse("partial", "example", raw={"choices": [{"finish_reason": reason}]})


@pytest.mark.asyncio
async def test_gateway_compacts_and_rechecks_every_retry():
    policy = Mock()
    def validate(**kw):
        if len(kw["messages"]) > 5:
            raise PayloadSizeExceededError("large")
        return kw["messages"]
    policy.filter_and_validate.side_effect = validate
    budget = Mock()
    provider = Mock()
    provider.chat = AsyncMock(side_effect=[response("length"), response("stop")])
    messages = [ChatMessage("system", "rules"), ChatMessage("user", "task")]
    for key in ("first", "last"):
        messages.extend([ChatMessage("assistant", tool_calls=[ToolCall(key, "read_file", {})]),
                         ChatMessage("tool", "result", tool_call_id=key)])
    messages.append(ChatMessage("user", "correction"))
    await CloudGateway(policy, budget).chat(provider=provider, role="tester", model="example",
                                           messages=messages, content_classes=["source_code"])
    assert len(messages) == 7
    assert policy.filter_and_validate.call_count == 3
    assert budget.reserve.call_count == budget.commit.call_count == 2
    for call in provider.chat.call_args_list:
        assert call.kwargs["messages"] == messages[:2] + messages[4:]
    assert provider.chat.call_args.kwargs["max_tokens"] == 4096


@pytest.mark.asyncio
async def test_no_partial_dispatch_or_unbounded_retries():
    provider = Mock()
    provider.chat = AsyncMock(return_value=response("length"))
    policy = Mock()
    gateway = CloudGateway(policy)
    args = {"provider": provider, "model": "example", "messages": [ChatMessage("user", "task")],
                "role": "qa", "content_classes": ["spec"]}
    with pytest.raises(RuntimeError, match="output allowance"):
        await gateway.chat(**args)
    policy.filter_and_validate.side_effect = PayloadSizeExceededError("large")
    with pytest.raises(PayloadSizeExceededError):
        await gateway.chat(**args)
    assert provider.chat.await_count == 2


def test_failed_draft_cleanup_preserves_user_edits(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("class Handler: pass\ndef _secret(): pass\n")
    assert _interfaces(tmp_path, ["app.py"]) == {"app.py": ["Handler"]}
    with pytest.raises(QARedCheckError):
        _discard_failed_drafts(tmp_path, {"app.py": b"generated"})
    assert path.exists()
    draft = tmp_path / "test_generated.py"
    draft.write_bytes(b"generated")
    _discard_failed_drafts(tmp_path, {draft.name: b"generated"})
    assert not draft.exists()


@pytest.mark.parametrize("mark", ["skip", "xfail"])
def test_skip_placeholders_cannot_be_frozen(mark):
    with pytest.raises(ValueError, match="without skips"):
        QATestSuite(test_files=[{"path": "tests/test_a.py",
                                 "content": f"@pytest.mark.{mark}\ndef test_a(): assert False"}],
                    ac_mapping={"AC-1": ["test_a"]})


@pytest.mark.asyncio
@pytest.mark.parametrize("size,verdict", [(36500, "APPROVE"), (85000, "NEEDS_HUMAN")])
async def test_review_diff_coverage(tmp_path, size, verdict):
    reviewer = SwarmReviewer(repo_path=tmp_path, provider=Mock(), event_log=Mock())
    reviewer.get_diff = Mock(return_value="a" * size + "FINAL_HUNK")
    reviewer._invoke_chat = AsyncMock(return_value=ProviderResponse(
        '{"verdict":"APPROVE","summary":"OK","security_assessment":"OK"}', "example"))
    report = await reviewer.review_run("goal", "base", "branch", [])
    assert report.verdict == verdict
    assert ("FINAL_HUNK" in reviewer._invoke_chat.call_args.kwargs["user_content"]) == (size == 36500)


@pytest.mark.asyncio
async def test_real_collection_repair_with_changed_filename(tmp_path):
    import json
    import subprocess
    import sys
    from types import SimpleNamespace

    from devswarm.pipeline import PipelineController

    class FixtureSandbox:
        def run_command(self, command, worktree_dir):
            assert command in {"pytest --collect-only -q", "pytest -q"}
            result = subprocess.run([sys.executable, "-m", *command.split()],
                                    cwd=worktree_dir, check=False, capture_output=True, text=True, timeout=20)
            return SimpleNamespace(exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr)

    def draft(name, source):
        return ProviderResponse(json.dumps({
            "test_files": [{"path": name, "content": source}],
            "ac_mapping": {"AC-1": [name + "::test_handler"]},
        }), "example")

    (tmp_path / "app.py").write_text("class Handler: pass\n")
    original = tmp_path / "test_existing.py"
    original.write_text("def test_old(): assert True\n")
    pipe = PipelineController("test", tmp_path, tmp_path / "artifacts", Mock(), FixtureSandbox())
    provider = Mock()
    provider.chat = AsyncMock(side_effect=[
        draft("tests/test_bad.py", "from app import Missing\ndef test_handler(): assert Missing\n"),
        draft("tests/test_fixed.py", "from app import Handler\ndef test_handler(): assert hasattr(Handler,'render')\n"),
    ])
    await pipe.run_qa_test_first_stage(provider, "example")
    assert provider.chat.await_count == 2
    assert not (tmp_path / "tests/test_bad.py").exists()
    assert original.read_text() == "def test_old(): assert True\n"
    assert (tmp_path / "tests/test_fixed.py").is_file()
    assert (pipe.artifacts_dir / "qa_suite.json").is_file()


@pytest.mark.asyncio
async def test_retry_respects_new_budget_refusal():
    budget = Mock()
    budget.reserve.side_effect = ["first", ValueError("budget exhausted")]
    provider = Mock()
    provider.chat = AsyncMock(return_value=response("length"))
    policy = Mock()
    policy.filter_and_validate.side_effect = lambda **kw: kw["messages"]
    with pytest.raises(ValueError, match="budget exhausted"):
        await CloudGateway(policy, budget).chat(
            provider=provider, model="example", messages=[ChatMessage("user", "task")],
            role="qa", content_classes=["spec"])
    assert provider.chat.await_count == budget.commit.call_count == 1
