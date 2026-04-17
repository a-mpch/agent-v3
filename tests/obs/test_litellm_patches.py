"""xAI (Grok) compatibility patches for LiteLLM-bound messages.

Grok's `v1/chat/completions` rejects assistant messages whose `content`
is empty/None — even when `tool_calls` is populated. OpenAI accepts
this shape (the SDK convention: `content` is optional in the presence
of tool calls). LiteLLM forwards the request verbatim, so the
mismatch surfaces as `BadRequestError: Invalid request content: Each
message must have at least one content element` mid-pipeline, usually
on the second turn of a tool-using stage (UBO, DIPRES cross-ref).

Observed in a live UBO-stage run on 2026-04-20: every job failed with
this error once the toolbox wiring fix was in place — real tool calls
were reaching xAI and the multi-turn history included empty-content
assistant messages.

The patch here wraps `litellm.acompletion` / `litellm.completion` so
any empty-content assistant message with tool_calls gets a single-space
placeholder; tool-result messages with empty content get `"(empty)"`.
Both replacements are semantically inert (the LLM ignores a lone
space; tool content is a status marker) but satisfy the validator.
"""

from __future__ import annotations

import pytest

from audit_agents.obs import litellm_patches


def test_patch_assistant_empty_content_with_tool_calls() -> None:
    msgs = [
        {"role": "system", "content": "You are a helper."},
        {"role": "user", "content": "Look up RUT 11111111-1"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "1", "type": "function", "function": {"name": "lookup"}}],
        },
        {"role": "tool", "tool_call_id": "1", "content": '{"status":"ok"}'},
    ]
    litellm_patches._patch_messages(msgs)
    assert msgs[2]["content"] == " ", (
        "assistant empty content with tool_calls should become a space"
    )


def test_patch_assistant_none_content_with_tool_calls() -> None:
    msgs = [
        {"role": "assistant", "content": None, "tool_calls": [{"id": "x"}]},
    ]
    litellm_patches._patch_messages(msgs)
    assert msgs[0]["content"] == " "


def test_patch_leaves_assistant_with_content_alone() -> None:
    msgs = [
        {"role": "assistant", "content": "Hello there.", "tool_calls": [{"id": "1"}]},
    ]
    litellm_patches._patch_messages(msgs)
    assert msgs[0]["content"] == "Hello there.", "non-empty content must not be mutated"


def test_patch_assistant_without_tool_calls_now_also_patched() -> None:
    # After a 2026-04-20 smoke showed xAI rejects ANY assistant
    # message with empty content (not just those with tool_calls), the patch
    # is strict: all empty assistant content gets the space placeholder.
    msgs = [
        {"role": "assistant", "content": ""},
    ]
    litellm_patches._patch_messages(msgs)
    assert msgs[0]["content"] == " "


def test_patch_tool_result_empty_content() -> None:
    msgs = [
        {"role": "tool", "tool_call_id": "1", "content": ""},
        {"role": "tool", "tool_call_id": "2", "content": None},
    ]
    litellm_patches._patch_messages(msgs)
    assert msgs[0]["content"] == "(empty)"
    assert msgs[1]["content"] == "(empty)"


def test_patch_tool_result_with_content_unchanged() -> None:
    msgs = [
        # "[]" — empty list JSON — is still valid non-empty content
        {"role": "tool", "tool_call_id": "1", "content": "[]"},
    ]
    litellm_patches._patch_messages(msgs)
    assert msgs[0]["content"] == "[]"


def test_patch_handles_non_dict_entries_gracefully() -> None:
    # Defensive: some SDKs pass Pydantic-ish objects; mutating is a no-op.
    class _Msg:
        def __init__(self) -> None:
            self.role = "assistant"
            self.content = ""

    msgs = [_Msg(), {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]}]
    litellm_patches._patch_messages(msgs)  # must not raise
    assert msgs[1]["content"] == " "


def test_install_is_idempotent() -> None:
    import litellm

    litellm_patches.install()
    first = litellm.acompletion
    litellm_patches.install()
    second = litellm.acompletion
    assert first is second, "install() must not re-wrap an already-patched acompletion"


@pytest.mark.asyncio
async def test_install_patches_acompletion_call_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """After install(), calls to litellm.acompletion arrive with patched messages."""
    import litellm

    # Reset state for this test
    monkeypatch.setattr(litellm_patches, "_INSTALLED", False, raising=False)

    captured: list[list[dict]] = []

    async def _fake_acompletion(*args, **kwargs):  # type: ignore[no-untyped-def]
        captured.append(kwargs["messages"])

        class _Resp:
            def __init__(self) -> None:
                self.choices: list[object] = []
                self.usage: dict[str, int] = {}

        return _Resp()

    monkeypatch.setattr(litellm, "acompletion", _fake_acompletion, raising=True)

    litellm_patches.install()

    bad_msgs = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "x"}]},
    ]
    await litellm.acompletion(model="xai/grok-4.20-reasoning", messages=bad_msgs)

    assert captured, "fake acompletion should have been called"
    assert captured[0][0]["content"] == " ", "messages must be patched before reaching acompletion"
