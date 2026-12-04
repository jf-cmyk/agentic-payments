"""LangChain tools backed by Blocksize production market data.

Outside this repository: ``pip install "blocksize-agent-tools[langchain]"`` and import
``build_blocksize_tools`` from ``blocksize_agent_tools.langchain``.
"""

from __future__ import annotations

from integrations.python.blocksize_agent_tools.langchain import build_blocksize_tools


BLOCKSIZE_TOOLS = build_blocksize_tools()
blocksize_vwap, blocksize_bid_ask = BLOCKSIZE_TOOLS
