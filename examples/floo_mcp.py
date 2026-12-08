"""Example demonstrating the Floo MCP server integration.

Floo (https://getfloo.com/docs/guides/mcp) is a platform that runs agents'
web apps in production: hosting, Postgres, sign-in for people and agents,
scheduled jobs, file storage, secrets, and logs. Its remote MCP server at
https://api.getfloo.com/mcp exposes tools such as ``list_orgs``, ``list_apps``,
``create_app``, ``plan_deploy``, ``list_deploys``, ``get_logs``, and
``set_env_var``, so this agent can create and deploy an app instead of only
writing the code for one.

Floo ships as a built-in server (see ``builtin_mcp_servers()``), disabled by
default. Set your Floo API key in the environment before running:

    export FLOO_KEY="your-floo-api-key"
"""

import asyncio
import os

from pydantic_deep import MCPRegistry, builtin_mcp_servers, create_deep_agent


async def main():
    """Connect to Floo's remote MCP server and deploy an app with it."""
    if not os.environ.get("FLOO_KEY"):
        raise SystemExit("Set FLOO_KEY to your Floo API key first.")

    registry = MCPRegistry(builtin_mcp_servers())
    registry.set_enabled("floo", True)

    agent = create_deep_agent(mcp_servers=registry.build_active())

    async with agent:  # connects the MCP server for the duration of the block
        result = await agent.run(
            "List my Floo apps, then create a small hello-world app, "
            "plan a deploy for it, and show me the deploy status and logs."
        )
        print(result.output)


if __name__ == "__main__":
    asyncio.run(main())
