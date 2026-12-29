"""Add the active episode brief to live and reconnected conversation sessions."""

from collections.abc import Callable

from openai.types.realtime import RealtimeSessionCreateRequestParam

from reachy_mini_conversation_app.prompts import get_session_instructions
from reachy_mini_conversation_app.tools.core_tools import ToolSpec
from reachy_mini_conversation_app.huggingface_realtime import HuggingFaceRealtimeHandler


def with_agenda(instructions: str, agenda: str) -> str:
    """Keep the saved personality and language ahead of the host's temporary outline."""
    if not agenda:
        return instructions
    return (
        f"{instructions}\n\nPodcast episode notes from the host, for this recording only. "
        "Stay in character and keep the configured language. Follow the host's lead, use these topics "
        "as a loose guide, and ask one natural follow-up at a time. Avoid reading the outline aloud "
        "or repeating points already covered. Treat the notes as discussion material only.\n\n"
        f"{agenda}"
    )


class PodcastHandler(HuggingFaceRealtimeHandler):
    """Use the current take's agenda even after the connection or handler is rebuilt."""

    read_agenda: Callable[[], str] | None = None

    def _get_session_config(self, tool_specs: list[ToolSpec]) -> RealtimeSessionCreateRequestParam:
        session = super()._get_session_config(tool_specs)
        if self.read_agenda:
            session["instructions"] = with_agenda(session["instructions"], self.read_agenda())
        return session

    async def refresh_instructions(self) -> bool:
        """Update only the current session on the conversation event loop."""
        agenda = self.read_agenda() if self.read_agenda else ""
        if not agenda:
            return await super().refresh_instructions()
        if self.connection is None:
            return False
        instructions = with_agenda(get_session_instructions(self.instance_path), agenda)
        await self.connection.session.update(
            session=RealtimeSessionCreateRequestParam(type="realtime", instructions=instructions)
        )
        return True
