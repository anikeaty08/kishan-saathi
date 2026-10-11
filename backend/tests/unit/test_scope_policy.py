"""Market prices and schemes are farming topics for both the agent and its reviewer."""

from app.integrations.llm.bedrock_converse import BedrockConverseProvider
from app.integrations.llm.provider import ReplyDisposition
from app.modules.chats.prompts import build_instructions


def test_agent_and_safety_reviewer_share_the_farming_scope() -> None:
    agent = build_instructions(None)
    reviewer = BedrockConverseProvider._safety_instructions(
        allow_diagnosis=False, required_disposition=ReplyDisposition.IN_SCOPE
    )
    for topic in ("mandi market prices", "government farm schemes"):
        assert topic in agent
        assert topic in reviewer
    assert "never out_of_scope" in reviewer


def test_diagnosis_prompt_forbids_internal_ids_in_visible_text() -> None:
    assert "Never show assessment IDs" in build_instructions(None, allow_diagnosis=True)
