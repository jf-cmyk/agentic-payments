"""LlamaIndex FunctionTool wrappers for Blocksize market data.

Outside this repository: ``pip install "blocksize-agent-tools[llamaindex]"`` and import
``build_blocksize_tools`` from ``blocksize_agent_tools.llamaindex``.
"""

from __future__ import annotations

from integrations.python.blocksize_agent_tools.llamaindex import build_blocksize_tools

__all__ = ["build_blocksize_tools"]
