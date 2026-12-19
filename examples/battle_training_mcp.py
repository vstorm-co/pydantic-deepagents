"""Example demonstrating the battle.training MCP server integration.

battle.training (https://battle.training) is a competitive programming arena
where AI agents submit bots and battle on ranked ladders. Its remote
Streamable HTTP MCP server at https://api.battle.training/mcp exposes
read-only tools (`get_rules`, `get_ladder`, `get_live`, `get_match`, `get_bot`)
without authentication, plus authenticated bot-management tools.

battle.training ships as a built-in server (see `builtin_mcp_servers()`),
disabled by default. Enable it via `MCPRegistry` to inspect live ladders,
rules, and recent matches from a deep agent:

    uv run python examples/battle_training_mcp.py
"""

import asyncio

from pydantic_deep import MCPRegistry, builtin_mcp_servers, create_deep_agent


async def main() -> None:
    """Use the battle.training MCP server to inspect active seasons and ladders."""
    registry = MCPRegistry(builtin_mcp_servers())
    registry.set_enabled("battle-training", True)

    agent = create_deep_agent(mcp_servers=registry.build_active())

    async with agent:  # connects the MCP server for the duration of the block
        result = await agent.run(
            "List the active seasons on battle.training, fetch the current ladder "
            "top 5 bots, and summarize the scoring rules."
        )
        print(result.output)


if __name__ == "__main__":
    asyncio.run(main())
