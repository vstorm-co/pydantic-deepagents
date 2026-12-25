# Web search & MCP

A model's training data has a cutoff; the world doesn't. This page gives your agent the live web — and then connects it to whole catalogs of external tools through **MCP**.

Your agent can already search and fetch the web. You turned nothing on for that — it's a default. So let's start by *using* it, then wire up an external server.

```python
import asyncio

from pydantic_deep import create_deep_agent, DeepAgentDeps


async def main():
    agent = create_deep_agent(
        model="anthropic:claude-sonnet-4-6",
        instructions="You are a research assistant. Cite the pages you used.",
    )

    deps = DeepAgentDeps()

    result = await agent.run(
        "What changed in the latest Python release? "
        "Check the official docs and summarize the top three points.",
        deps=deps,
    )
    print(result.output)


asyncio.run(main())
```

## Run it

Save it to `main.py` and run:

<div class="termy">

```console
$ python main.py
```

</div>

The agent searches the web, opens the pages it finds, reads them, and answers with up-to-date information — none of which was in its training data. You didn't register a search tool or write an HTTP client. It was already there.

!!! example "Check it"
    Ask it something that *must* be recent — "What's today's top story on the Python
    blog?" Then flip `web_search=False` (next section) and ask again. Without the web,
    the model can only guess from its training cutoff. The difference is the point.

## Step by step

### The web is on by default

`create_deep_agent()` enables two web capabilities for you:

```python
agent = create_deep_agent()  # web_search=True, web_fetch=True
```

- **`web_search`** — search the web and get back a list of results.
- **`web_fetch`** — open a specific URL and read its content as text.

They're independent, so you can turn either one off:

```python hl_lines="2 3"
agent = create_deep_agent(
    web_search=True,    # find pages
    web_fetch=False,    # but don't open them
)
```

Set both to `False` for a fully offline agent — handy when you want deterministic
runs or you're working in a sandbox with no network.

!!! note "It uses the model's native web tools when it can"
    Under the hood these are Pydantic AI's built-in `WebSearch` and `WebFetch`
    capabilities. When the model has native web tools (Anthropic's web tools,
    OpenAI's `web_search_preview`), they're used directly. Otherwise pydantic-deep
    falls back to a local implementation. Either way, the same code works across
    providers.

### Tightening the leash

The defaults are the easy path. When you need more control — restrict to certain
domains, cap how many searches a run can make — disable the default and pass your
own capability:

```python
from pydantic_ai.capabilities import WebSearch, WebFetch

agent = create_deep_agent(
    web_search=False,   # turn off the default…
    web_fetch=False,
    capabilities=[      # …and bring your own, configured
        WebSearch(allowed_domains=["docs.python.org"], max_uses=5),
        WebFetch(allowed_domains=["docs.python.org", "peps.python.org"]),
    ],
)
```

Now the agent can only look at the Python docs, and only a handful of times. See
[Web Tools](../learn/web-and-mcp.md) for every option.

## Connecting external tools with MCP

The web is one source of tools. The [Model Context Protocol](https://modelcontextprotocol.io/)
is the universal one. An **MCP server** exposes a bundle of tools — query GitHub,
look up a library's docs, read any public repo — and your agent picks them up as
native tools, sitting right next to the filesystem and the web.

MCP is an optional extra:

```bash
pip install 'pydantic-deep[mcp]'
```

Describe a server, then hand it to `mcp_servers=`:

```python hl_lines="9 12"
import asyncio

from pydantic_deep import create_deep_agent, build_mcp_server, MCPServerConfig


async def main():
    deepwiki = build_mcp_server(
        MCPServerConfig(
            name="deepwiki",
            transport="http",
            url="https://mcp.deepwiki.com/mcp",
        )
    )

    agent = create_deep_agent(mcp_servers=[deepwiki])

    async with agent:  # connects the MCP server for the duration of the block
        result = await agent.run("What does the pydantic/pydantic repo do?")
        print(result.output)


asyncio.run(main())
```

The agent now answers using DeepWiki's tools — which can read any public repo —
without you knowing the tool names. It just uses them.

!!! warning "Open the agent before you run it"
    MCP servers are live connections. Wrap your runs in `async with agent:` so the
    servers connect for the block and disconnect cleanly when it ends. Forget it,
    and the tools won't be there.

### Built-in servers

You don't have to type out a config for the popular ones.
[`builtin_mcp_servers()`][pydantic_deep.mcp.builtin_mcp_servers] ships curated
definitions — `github` (needs a token), `context7` (library docs), `deepwiki`
(ask any public repo), `floo` (needs a token; build and run production web
apps — hosting, Postgres, auth, scheduled jobs and storage), `martllm` (needs a
token; make pictures, videos, music and speech), and the Figma
servers. They're all disabled until you opt in, which an
[`MCPRegistry`][pydantic_deep.mcp.MCPRegistry] makes easy:

```python
from pydantic_deep import create_deep_agent, MCPRegistry, builtin_mcp_servers

registry = MCPRegistry(builtin_mcp_servers())
registry.set_enabled("deepwiki", True)

agent = create_deep_agent(mcp_servers=registry.build_active())
```

The registry builds only the servers that are both enabled *and* authenticated, so
you can keep a whole shelf of servers defined and switch them on as needed.

### Deploy an app with Floo

One built-in server goes beyond reading data: [Floo](https://getfloo.com/docs/guides/mcp)
runs your agent's web apps in production — hosting, Postgres, auth, scheduled
jobs and storage, managed through MCP. Enable it like any other built-in
(it authenticates with a bearer token stored as `FLOO_KEY`):

```python
from pydantic_deep import create_deep_agent, MCPRegistry, builtin_mcp_servers

registry = MCPRegistry(builtin_mcp_servers())
registry.set_enabled("floo", True)

agent = create_deep_agent(mcp_servers=registry.build_active())
```

Then, inside `async with agent:`, ask the agent to create an app, plan a
deploy, and read its logs back — Floo's tools (`create_app`, `plan_deploy`,
`list_deploys`, `get_logs`, `set_env_var`, and more) appear as native tools.
A runnable version lives in `examples/floo_mcp.py`.

### Make pictures and videos with MartLLM

[MartLLM](https://martllm.com/docs/mcp?ref=agent:pydantic-deep) gives the agent
picture, video, music and speech models behind one key. Enable it like any
other built-in (it authenticates with a bearer token stored as
`MARTLLM_API_KEY`):

```python
from pydantic_deep import create_deep_agent, MCPRegistry, builtin_mcp_servers

registry = MCPRegistry(builtin_mcp_servers())
registry.set_enabled("martllm", True)

agent = create_deep_agent(mcp_servers=registry.build_active())
```

Its tools appear as native tools: `list_models` and `get_model` (models and
their prices), `quote` (prices a request without making anything),
`generate_image`, `edit_image`, `start_video`, `start_music`, `make_speech`,
`wait_job` and `balance`, among others. The tools that make something spend
from the MartLLM balance; send `quote`'s `max_cost_usd` as the request's
`max_cost` and a request priced above it is refused before anything is spent.
The server also lists tools that act outside MartLLM (`publish_to`,
`meta_ads_launch`, `vault_call`); give the agent only the tools you want it to
use. A runnable version lives in `examples/martllm_mcp.py`.

!!! tip "Auth without committing secrets"
    Servers that need a token take an [`MCPAuth`][pydantic_deep.mcp.MCPAuth] — e.g.
    `MCPAuth(secret_key="GITHUB_MCP_PAT", kind="bearer")`. The token is never stored
    in the config; it's resolved at build time from your environment (or the CLI's
    keystore). See [MCP Servers](../learn/web-and-mcp.md) for OAuth, stdio subprocesses,
    and importing servers from Claude Code.

### Hosted OAuth servers

Some hosted servers (Figma, Atlassian) authenticate with an interactive OAuth
flow instead of a token: set `MCPAuth(kind="oauth")` and the browser opens on
first connect. Servers that are strict about registration take two more fields —
explicit `scopes` and a fixed `callback_port` for a pre-registered redirect URI:

```python
from pydantic_deep import MCPAuth, MCPServerConfig, build_mcp_server

atlassian = MCPServerConfig(
    name="atlassian",
    transport="http",
    url="https://mcp.atlassian.com/v1/mcp/authv2",
    auth=MCPAuth(
        kind="oauth",
        scopes=["read:jira-work", "read:confluence-content.all"],
        callback_port=8123,
    ),
    init_timeout=180,  # leave time for the browser round-trip
)
server = build_mcp_server(atlassian)
```

Pass `oauth_token_storage=` (any `AsyncKeyValue`, e.g. a disk store) to make the
token survive restarts. Tokens are cached per scope set: change `scopes` and the
next connect re-authorizes instead of silently reusing a token minted under the
old permissions.

### Corporate proxies and custom CAs

Behind a TLS-inspecting proxy, both the MCP transport and the OAuth flow
(discovery, token exchange, refresh) must trust your network. Try the standard
environment variables first — the HTTP client honours them for every connection:

```bash
export HTTPS_PROXY="http://proxy.corp.example:8080"
export SSL_CERT_FILE="/etc/ssl/corp-bundle.pem"
```

(For `stdio` servers the subprocess doesn't inherit your environment — pass
what it needs, e.g. `NODE_EXTRA_CA_CERTS`, explicitly via `config.env`.)

When env vars can't express your setup — the CA lives in the OS trust store, the
proxy wants authentication, or you need mTLS — pass an
[`HttpClientFactory`][pydantic_deep.mcp.registry.HttpClientFactory]. One factory
applies to every HTTP-based server in a registry and reaches both the transport
and the OAuth flow:

```python
import httpx2
import ssl
import truststore

from pydantic_deep import MCPRegistry, MCPServerConfig


def corporate_client(config: MCPServerConfig) -> httpx2.AsyncClient:
    # Called once per connection — always return a fresh client.
    return httpx2.AsyncClient(
        proxy="http://proxy.corp.example:8080",
        verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
    )


registry = MCPRegistry(configs, http_client_factory=corporate_client)
```

The factory must return a **new client on every call**: each connection (and
each OAuth step) closes the client it used, so a shared instance would be dead
after the first request.

## Recap

You gave your agent the world:

- **Web search and fetch are on by default.** `web_search=True`, `web_fetch=True` — flip either to `False` for offline or read-only runs.
- For domain limits and usage caps, disable the default and pass your own `WebSearch` / `WebFetch` via `capabilities=`.
- **MCP servers** add whole catalogs of external tools. Install the `[mcp]` extra, describe a server with `MCPServerConfig`, and attach it via `mcp_servers=`.
- Always run MCP-backed agents inside `async with agent:` so connections open and close cleanly.
- `builtin_mcp_servers()` + `MCPRegistry` give you curated servers (GitHub, Context7, DeepWiki, Floo, Figma) you can enable one line at a time.

That's the tutorial. From here, the real depth opens up — the capability lifecycle, hooks, cost budgets, agent teams, and more.

- [On to the Advanced User Guide →](../advanced/index.md)
