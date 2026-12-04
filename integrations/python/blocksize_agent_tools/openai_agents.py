"""OpenAI Agents SDK function tools for Blocksize production data."""

from __future__ import annotations

import os

from agents import function_tool

from .client import BlocksizeHTTPClient


def build_blocksize_tools(agent_id: str | None = None) -> list:
    """Return the Blocksize VWAP and bid/ask tools for an OpenAI Agents SDK agent."""
    client = BlocksizeHTTPClient(
        agent_id or os.environ.get("BLOCKSIZE_AGENT_ID", "openai-agents-blocksize")
    )

    @function_tool
    def blocksize_vwap(pair: str) -> dict:
        """Get a live Blocksize VWAP with its source timestamp and citation metadata.

        Args:
            pair: Instrument such as BTC-USD.
        """
        return client.get_vwap(pair)

    @function_tool
    def blocksize_bid_ask(pair: str) -> dict:
        """Get a live Blocksize bid/ask for a supported crypto or equity instrument.

        Args:
            pair: Instrument such as ETH-USD or AAPL.
        """
        return client.get_bid_ask(pair)

    return [blocksize_vwap, blocksize_bid_ask]
