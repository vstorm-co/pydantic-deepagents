"""Example demonstrating the MartLLM MCP server integration.

MartLLM (https://martllm.com/docs/mcp?ref=agent:pydantic-deep) gives an agent
picture, video, music and speech models behind one key. Its remote MCP server
at https://api.martllm.com/mcp exposes tools such as `list_models`,
`get_model`, `quote`, `generate_image`, `start_video`, `wait_job` and
`balance`, so this agent can make the picture instead of only describing it.

MartLLM ships as a built-in server (see `builtin_mcp_servers()`), disabled by
default. Making a picture spends from your MartLLM balance; the agent prices it
with `quote` first and sends that price as `max_cost`, so it is never billed
above it. Set your MartLLM API key in the environment before running:

    export MARTLLM_API_KEY="your-martllm-api-key"
"""

import asyncio
import os

from pydantic_deep import MCPRegistry, builtin_mcp_servers, create_deep_agent


async def main() -> None:
    """Use the MartLLM MCP server to price a picture, then make it."""
    if not os.environ.get("MARTLLM_API_KEY"):
        raise SystemExit("Set MARTLLM_API_KEY to your MartLLM API key first.")

    registry = MCPRegistry(builtin_mcp_servers())
    registry.set_enabled("martllm", True)

    agent = create_deep_agent(mcp_servers=registry.build_active())

    async with agent:  # connects the MCP server for the duration of the block
        result = await agent.run(
            "Use quote to price one 1K picture with the model "
            "black-forest-labs/flux-2-dev and the prompt 'a red bicycle on a "
            "beach at sunset'. Then make it with generate_image, sending "
            "quote's max_cost_usd as max_cost, and give me the picture's link "
            "and what it cost."
        )
        print(result.output)


if __name__ == "__main__":
    asyncio.run(main())
