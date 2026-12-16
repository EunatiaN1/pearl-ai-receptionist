"""Pearl's brain: Gemini (Interactions API) + tool loop, with per-conversation memory."""
import logging
import os

from google import genai

from . import prompt, store, tools

log = logging.getLogger("pearl.agent")

MODEL = os.getenv("PEARL_MODEL", "gemini-4-hydrogen")
_client = None


def client():
    global _client
    if _client is None:
        _client = genai.Client()  # reads GEMINI_API_KEY
    return _client


def _text(interaction) -> str:
    return (getattr(interaction, "output_text", None) or "").strip()


def reply(business: dict, session_key: str, user_text: str, channel: str = "chat",
          caller: str | None = None) -> dict:
    """Process one customer turn. Returns {'text': ..., 'transfer_to': optional number}."""
    ctx = {"channel": channel, "caller": caller}
    system = prompt.build_system_instruction(business, channel)
    raw_user = user_text
    if caller:
        user_text = f"[caller id: {caller}] {user_text}"

    store.log_turn(business["id"], session_key, channel, caller, "user", raw_user)

    kwargs = dict(model=MODEL, system_instruction=system, tools=tools.DECLARATIONS)
    prev = store.get_session(business["id"], session_key)
    tool_names: list[str] = []

    try:
        try:
            interaction = client().interactions.create(input=user_text, previous_interaction_id=prev, **kwargs)
        except Exception as first_err:
            if prev:
                log.warning("Retrying fresh session for %s after error: %s", session_key, first_err)
                store.clear_session(business["id"], session_key)
                interaction = client().interactions.create(input=user_text, **kwargs)
            else:
                raise

        for _ in range(8):  # tool-call loop
            calls = [s for s in (interaction.steps or []) if s.type == "function_call"]
            if not calls:
                break
            results = []
            for c in calls:
                tool_names.append(c.name)
                results.append({
                    "type": "function_result",
                    "call_id": c.id,
                    "name": c.name,
                    "result": tools.execute(business, c.name, dict(c.arguments or {}), ctx),
                })
            interaction = client().interactions.create(input=results, previous_interaction_id=interaction.id, **kwargs)

        store.save_session(business["id"], session_key, interaction.id)
        text = _text(interaction) or "I'm sorry, I didn't quite catch that. Could you say it again?"
    except Exception as e:
        log.exception("Pearl agent error for %s/%s: %s", business["id"], session_key, e)
        text = ("I'm sorry, I'm having a brief technical issue right now. "
                "Please try again in a moment, or leave your details and a team member will get back to you.")

    store.log_turn(business["id"], session_key, channel, caller, "assistant", text, tool_calls=tool_names or None)
    return {"text": text, "transfer_to": ctx.get("transfer_to"), "tools_used": tool_names}
