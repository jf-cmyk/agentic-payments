"""Blocksize market data tools for agent frameworks.

The core client has no dependencies. Framework tools live in submodules that import
their framework only when used: ``blocksize_agent_tools.langchain``,
``blocksize_agent_tools.llamaindex`` and ``blocksize_agent_tools.openai_agents``.
"""

from .client import BlocksizeHTTPClient, BlocksizePaymentRequired

__all__ = ["BlocksizeHTTPClient", "BlocksizePaymentRequired"]
__version__ = "0.1.0"
