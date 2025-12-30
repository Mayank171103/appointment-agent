import os
import sys
import asyncio
from dotenv import load_dotenv

load_dotenv()

from agents import Agent, Runner, ModelSettings
from agents.mcp import MCPServerStdio

HERE = os.path.dirname(os.path.abspath(__file__))
MCP_SCRIPT = os.path.join(HERE, "mcp_calendar_server.py")

def make_agent() -> Agent:
    # Unbuffered stdio + UTF-8 ensures logs don’t get stuck on Windows
    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")

    calendar_server = MCPServerStdio(
        params={
            "command": sys.executable,
            "args": ["-u", MCP_SCRIPT],  # -u = unbuffered
            "cwd": HERE,                 # make relative paths (google/...) reliable
            "env": env,                  # pass .env + current env to child
        },
        cache_tools_list=True,
        # ↓↓↓ This fixes: Timed out while waiting for response to ClientRequest (5s default)
        client_session_timeout_seconds=60.0,
        # Some resilience if the child is a little slow to come up
        max_retry_attempts=1,
        retry_backoff_seconds_base=1.5,
    )

    instructions = (
        "You are an appointment booking assistant. "
        "Always use the available tools to check availability and create calendar events. "
        "If the user didn't specify an exact time, find the next available 30-minute slot "
        "within working hours and book it. Confirm success with the event link. "
        "If a conflict occurs, pick the next free slot and book it."
    )

    return Agent(
        name="Appointment Booker",
        instructions=instructions,
        mcp_servers=[calendar_server],
        model_settings=ModelSettings(temperature=0.1),
    )

def run_agent_once(user_text: str) -> str:
    # Ensure each request thread has its own asyncio loop
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)

        agent = make_agent()

        # Explicitly connect MCP servers before running the agent
        for srv in getattr(agent, "mcp_servers", []):
            connect_sync = getattr(srv, "connect_sync", None)
            if callable(connect_sync):
                connect_sync()
            else:
                connect_coro = getattr(srv, "connect", None)
                if connect_coro:
                    loop.run_until_complete(connect_coro())

        result = Runner.run_sync(agent, input=user_text)
        return result.final_output or "(No output)"
    finally:
        try:
            loop.run_until_complete(asyncio.sleep(0))
        except Exception:
            pass
        loop.close()
        asyncio.set_event_loop(None)

