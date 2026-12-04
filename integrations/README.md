# Blocksize agent framework integrations

These examples expose Blocksize production market data as read-only tools for six prioritized agent frameworks. Every example uses a stable caller-supplied agent identity, preserves Blocksize timestamps and citation metadata, and surfaces an HTTP `402` as an explicit payment-required condition.

| Framework | Example | Runtime |
| --- | --- | --- |
| LangChain | [langchain/blocksize_tool.py](langchain/blocksize_tool.py) | Python |
| LlamaIndex | [llamaindex/blocksize_tool.py](llamaindex/blocksize_tool.py) | Python |
| OpenAI Agents SDK | [openai_agents/blocksize_tool.py](openai_agents/blocksize_tool.py) | Python |
| Vercel AI SDK | [vercel-ai-sdk/blocksize-tool.ts](vercel-ai-sdk/blocksize-tool.ts) | TypeScript |
| GOAT | [goat/blocksize.plugin.ts](goat/blocksize.plugin.ts) | TypeScript |
| Solana Agent Kit | [solana-agent-kit/blocksize-tools.ts](solana-agent-kit/blocksize-tools.ts) | TypeScript |

The shared clients live in `python/blocksize_agent_tools/client.py` and `typescript/blocksize.ts`. Start with a stable `BLOCKSIZE_AGENT_ID`; eligible new identities receive the standard starter allowance. When it is unavailable or exhausted, the same request returns an x402 challenge.

Python versions validated for these examples on 2026-07-23 are recorded in `python/requirements.txt`. TypeScript versions are pinned in `typescript/package.json`; Zod 3.25.76 is the compatible intersection for the current AI SDK, GOAT, and Solana Agent Kit packages.

The same code ships as two installable packages named `blocksize-agent-tools`: the Python package in `python/` (core client plus `[langchain]`, `[llamaindex]` and `[openai-agents]` extras) and the npm package in `typescript/` (core client plus `/vercel-ai-sdk`, `/goat` and `/solana-agent-kit` subpaths). The Python example files above are thin wrappers around that package. See [RELEASING.md](RELEASING.md) for the publish commands.
