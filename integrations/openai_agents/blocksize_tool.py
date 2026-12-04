"""OpenAI Agents SDK function tools for Blocksize production data.

Outside this repository: ``pip install "blocksize-agent-tools[openai-agents]"`` and import
``build_blocksize_tools`` from ``blocksize_agent_tools.openai_agents``.
"""

from __future__ import annotations

from integrations.python.blocksize_agent_tools.openai_agents import build_blocksize_tools


BLOCKSIZE_TOOLS = build_blocksize_tools()
blocksize_vwap, blocksize_bid_ask = BLOCKSIZE_TOOLS
