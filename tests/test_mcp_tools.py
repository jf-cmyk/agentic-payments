"""
Tests for the MCP server tool definitions.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from src import public_mcp_server
from src.config import settings
from src.mcp_server import (
    get_vwap, get_bid_ask,
    get_fx_rate, get_metal_price,
    search_pairs, list_instruments, get_pricing_info, search, fetch, server_info,
)
from src.public_mcp_server import (
    public_get_market_data_endpoint,
    public_get_workflow_endpoint,
    public_mcp,
)
from src.blocksize_client import BlocksizeAPIError
from src.models import (
    VWAPData, BidAskData, FXData,
    MetalData, PairInfo,
)
from datetime import datetime, timezone


# ---------------------------------------------------------------------------
# Crypto Tools
# ---------------------------------------------------------------------------

class TestGetVWAPTool:
    @pytest.mark.asyncio
    async def test_get_vwap_success(self):
        mock_data = VWAPData(pair="btc-usd", vwap=95432.50, timestamp=datetime(2026, 4, 19, 12, 0, tzinfo=timezone.utc), currency="USD")
        with patch("src.mcp_server._get_client", new_callable=AsyncMock) as mock_client:
            mock_client.return_value.get_vwap_latest = AsyncMock(return_value=mock_data)
            result = await get_vwap("btc-usd")
        assert "VWAP [btc-usd]" in result
        assert "95432.5" in result

    @pytest.mark.asyncio
    async def test_get_vwap_api_error(self):
        with patch("src.mcp_server._get_client", new_callable=AsyncMock) as mock_client:
            mock_client.return_value.get_vwap_latest = AsyncMock(side_effect=BlocksizeAPIError(-1, "Not found"))
            result = await get_vwap("nonexistent")
        parsed = json.loads(result)
        assert parsed["status"] == "error"


class TestGetBidAskTool:
    @pytest.mark.asyncio
    async def test_get_bid_ask_success(self):
        mock_data = BidAskData(pair="eth-usd", bid=3200.0, ask=3201.5, spread=1.5, spread_pct=0.047, timestamp=datetime(2026, 4, 19, 12, 0, tzinfo=timezone.utc))
        with patch("src.mcp_server._get_client", new_callable=AsyncMock) as mock_client:
            mock_client.return_value.get_bidask_snapshot = AsyncMock(return_value=mock_data)
            result = await get_bid_ask("eth-usd")
        assert "BID/ASK [eth-usd]" in result
        assert "3200" in result


# ---------------------------------------------------------------------------
# TradFi Tools
# ---------------------------------------------------------------------------

class TestFXTool:
    @pytest.mark.asyncio
    async def test_get_fx_rate_success(self):
        mock_data = FXData(pair="eurusd", base_currency="EUR", quote_currency="USD", bid=1.085, ask=1.0855, mid=1.08525, timestamp=datetime(2026, 4, 19, 12, 0, tzinfo=timezone.utc))
        with patch("src.mcp_server._get_client", new_callable=AsyncMock) as mock_client:
            mock_client.return_value.get_fx_rate = AsyncMock(return_value=mock_data)
            result = await get_fx_rate("eurusd")
        assert "FX [EURUSD]" in result


class TestMetalTool:
    @pytest.mark.asyncio
    async def test_get_metal_price_success(self):
        mock_data = MetalData(ticker="xauusd", name="Gold", price=2350.50, currency="USD", timestamp=datetime(2026, 4, 19, 12, 0, tzinfo=timezone.utc))
        with patch("src.mcp_server._get_client", new_callable=AsyncMock) as mock_client:
            mock_client.return_value.get_metal_price = AsyncMock(return_value=mock_data)
            result = await get_metal_price("xauusd")
        assert "METAL [Gold]" in result
        assert "2350.5" in result


# ---------------------------------------------------------------------------
# Discovery Tools (FREE)
# ---------------------------------------------------------------------------

class TestSearchPairsTool:
    @pytest.mark.asyncio
    async def test_search_pairs_with_results(self):
        mock_pairs = [
            PairInfo(pair="btc-usd", base_currency="BTC", quote_currency="USD", asset_class="crypto", services=["vwap"], tier="core"),
            PairInfo(pair="btc-eur", base_currency="BTC", quote_currency="EUR", asset_class="crypto", services=["vwap", "bidask"], tier="core"),
        ]
        with patch("src.mcp_server._get_client", new_callable=AsyncMock) as mock_client:
            mock_client.return_value.search_pairs_page = AsyncMock(
                return_value=(mock_pairs, len(mock_pairs))
            )
            result = await search_pairs("btc")
        assert "2 instruments" in result
        assert "btc-usd" in result

    @pytest.mark.asyncio
    async def test_search_pairs_no_results(self):
        with patch("src.mcp_server._get_client", new_callable=AsyncMock) as mock_client:
            mock_client.return_value.search_pairs_page = AsyncMock(return_value=([], 0))
            result = await search_pairs("zzzzz")
        assert "No instruments found" in result
        details = json.loads(result.split("<details>\n", 1)[1].split("\n</details>", 1)[0])
        assert details["total_matches"] == 0
        assert details["returned_matches"] == 0
        assert details["has_more"] is False
        assert details["meta"]["freshness_status"] == "upstream_timestamp_unavailable"
        assert len(details["meta"]["snapshot_sha256"]) == 64

    @pytest.mark.asyncio
    async def test_search_pairs_reports_total_and_continuation(self):
        mock_pairs = [
            PairInfo(pair="btc-usd", asset_class="crypto", services=["vwap"]),
        ]
        with patch("src.mcp_server._get_client", new_callable=AsyncMock) as mock_client:
            mock_client.return_value.search_pairs_page = AsyncMock(
                return_value=(mock_pairs, 73)
            )
            result = await search_pairs("btc", limit=1, offset=20)
        details = json.loads(result.split("<details>\n", 1)[1].split("\n</details>", 1)[0])
        assert details["total_matches"] == 73
        assert details["returned_matches"] == 1
        assert details["offset"] == 20
        assert details["next_offset"] == 21
        assert details["has_more"] is True


class TestListInstrumentsTool:
    @pytest.mark.asyncio
    async def test_catalog_is_paginated_with_stable_snapshot_metadata(self):
        instruments = [f"PAIR-{index:04d}" for index in reversed(range(605))]
        with patch("src.mcp_server._get_client", new_callable=AsyncMock) as mock_client:
            mock_client.return_value.list_vwap_instruments = AsyncMock(
                return_value=instruments
            )
            first = await list_instruments("vwap", limit=100, offset=0)
            second = await list_instruments("vwap", limit=100, offset=100)

        first_payload = json.loads(
            first.split("<details>\n", 1)[1].split("\n</details>", 1)[0]
        )
        second_payload = json.loads(
            second.split("<details>\n", 1)[1].split("\n</details>", 1)[0]
        )
        assert first_payload["total_instruments"] == 605
        assert first_payload["returned_instruments"] == 100
        assert first_payload["offset"] == 0
        assert first_payload["limit"] == 100
        assert first_payload["has_more"] is True
        assert first_payload["next_offset"] == 100
        assert first_payload["instruments"] == sorted(instruments)[:100]
        assert second_payload["instruments"] == sorted(instruments)[100:200]
        assert (
            first_payload["meta"]["snapshot_sha256"]
            == second_payload["meta"]["snapshot_sha256"]
        )
        assert first_payload["meta"]["source_observed_at"] is None
        assert (
            first_payload["meta"]["freshness_status"]
            == "upstream_timestamp_unavailable"
        )
        assert first_payload["meta"]["snapshot_scope"] == "full_upstream_catalog"

    @pytest.mark.asyncio
    async def test_public_mcp_schema_exposes_page_bounds(self):
        tools = {tool.name: tool for tool in await public_mcp.list_tools()}
        schema = tools["list_instruments"].parameters

        assert schema["additionalProperties"] is False
        assert schema["properties"]["limit"]["default"] == 100
        assert schema["properties"]["limit"]["minimum"] == 1
        assert schema["properties"]["limit"]["maximum"] == 500
        assert schema["properties"]["offset"]["default"] == 0
        assert schema["properties"]["offset"]["minimum"] == 0


class TestGetPricingInfoTool:
    @pytest.mark.asyncio
    async def test_pricing_info_returns_all_tiers(self):
        result = await get_pricing_info()
        assert "1 credit = $0.001 USDC" in result
        assert "Core crypto: 2 credits ($0.002)" in result
        assert "Extended crypto: 4 credits ($0.004)" in result
        assert "FX and metals: 5 credits ($0.005)" in result
        assert "Tokenized equities: 8 credits ($0.008)" in result
        assert "Trader alpha pack: 2,500 credits ($2.50)" in result
        assert "rates" not in result.lower()
        assert "Analytics" not in result
        assert "FREE" in result
        assert "Solana" in result
        normalized = result.lower().replace("-", " ")
        assert "signed x402" in normalized
        assert "direct public http" in normalized
        assert "authenticated connector users only" in normalized
        assert "contact blocksize sales" in normalized
        assert "authenticated account plan" in normalized

    @pytest.mark.asyncio
    async def test_server_info_exposes_the_same_access_boundaries(self):
        payload = json.loads(await server_info())
        serialized = json.dumps(payload).lower().replace("-", " ").replace("_", " ")

        assert payload["payment"]["protocol"] == "signed x402"
        assert payload["payment"]["scope"] == "direct public HTTP"
        assert "authenticated connector starter credits" in serialized
        assert "users only" in serialized
        assert "contact blocksize sales" in serialized
        assert "authenticated account plan" in serialized


class TestOpenAIStyleDiscoveryTools:
    @pytest.mark.asyncio
    async def test_search_returns_results_payload(self):
        mock_pairs = [
            PairInfo(
                pair="btc-usd",
                base_currency="BTC",
                quote_currency="USD",
                asset_class="crypto",
                services=["vwap", "bidask"],
                tier="core",
            )
        ]
        with patch("src.mcp_server._get_client", new_callable=AsyncMock) as mock_client:
            mock_client.return_value.search_pairs = AsyncMock(return_value=mock_pairs)
            result = await search("btc")

        parsed = json.loads(result)
        assert "results" in parsed
        assert any(item["id"].startswith("instrument:") for item in parsed["results"])
        assert any(item["id"] == "doc:pricing" or item["id"] == "doc:quickstart" for item in parsed["results"])

    @pytest.mark.asyncio
    async def test_fetch_returns_static_doc(self):
        result = await fetch("doc:quickstart")
        parsed = json.loads(result)
        assert parsed["id"] == "doc:quickstart"
        assert "remote mcp" in parsed["text"].lower()

    @pytest.mark.asyncio
    async def test_fetch_returns_instrument_doc(self):
        mock_pairs = [
            PairInfo(
                pair="btc-usd",
                base_currency="BTC",
                quote_currency="USD",
                asset_class="crypto",
                services=["vwap", "bidask"],
                tier="core",
            )
        ]
        with patch("src.mcp_server._get_client", new_callable=AsyncMock) as mock_client:
            mock_client.return_value.search_pairs = AsyncMock(return_value=mock_pairs)
            result = await fetch("instrument:crypto:btc-usd")

        parsed = json.loads(result)
        assert parsed["id"] == "instrument:crypto:btc-usd"
        assert "paid http api" in parsed["text"].lower()


class TestPublicRemoteDiscoveryTools:
    def test_usage_telemetry_carries_only_the_request_user_agent(self):
        with (
            patch.object(
                public_mcp_server,
                "get_http_headers",
                return_value={
                    "user-agent": "blocksize-hosted-smoke/1.0",
                    "authorization": "Bearer must-not-be-recorded",
                },
            ),
            patch.object(public_mcp_server, "record_usage_event") as record,
        ):
            public_mcp_server._record_public_mcp_usage("search", subject="pricing")

        record.assert_called_once_with(
            "mcp_tool_call",
            surface="public_mcp",
            tool_name="search",
            subject="pricing",
            user_agent="blocksize-hosted-smoke/1.0",
        )

    def test_usage_telemetry_copies_client_and_listing_label_from_the_transport_request(self):
        class _Client:
            host = "203.0.113.9"

        class _Request:
            client = _Client()
            headers = {"referer": "https://smithery.ai/servers/blocksize/agentic-payments"}
            query_params = {"utm_source": "smithery", "utm_medium": "<script>"}

        with (
            patch.object(public_mcp_server, "get_http_headers", return_value={"user-agent": "node"}),
            patch.object(public_mcp_server, "get_http_request", return_value=_Request()),
            patch.object(public_mcp_server, "record_usage_event") as record,
        ):
            public_mcp_server._record_public_mcp_usage("search_pairs", subject="BTC-USD")

        kwargs = record.call_args.kwargs
        assert kwargs["user_agent"] == "node"
        assert kwargs["ip_hash"] and kwargs["ip_hash"] != "203.0.113.9"
        assert kwargs["referrer"].startswith("https://smithery.ai/")
        assert kwargs["metadata"] == {"utm_source": "smithery"}

    @pytest.mark.asyncio
    async def test_public_tools_signpost_the_free_tier_claim(self, monkeypatch):
        monkeypatch.setattr(public_mcp_server.free_tier, "enabled", lambda: True)
        monkeypatch.setenv("AGENT_AUTH_ENABLED", "false")
        endpoint = json.loads(await public_get_market_data_endpoint("vwap", "BTC-USD"))
        pricing = await public_mcp_server.public_get_pricing_info()
        info = json.loads(await public_mcp_server.public_info())

        assert "## Free monthly credits" in pricing
        assert "https://mcp.blocksize.info/anthropic/mcp/" in pricing
        for claim in (endpoint["free_tier_claim"], info["paid_data_access"]["free_tier_claim"]):
            assert claim["authenticated_connector"] == "https://mcp.blocksize.info/anthropic/mcp/"
            assert claim["allowance_credits"] > 0
            assert "agent_registration" not in claim

        monkeypatch.setenv("AGENT_AUTH_ENABLED", "true")
        claim = public_mcp_server._free_tier_claim()
        assert claim["agent_registration"]["endpoint"].endswith("/anthropic/mcp/agent/identity")

        monkeypatch.setattr(public_mcp_server.free_tier, "enabled", lambda: False)
        assert public_mcp_server._free_tier_claim() is None

    @pytest.mark.asyncio
    async def test_market_data_endpoint_builder_returns_x402_url(self, monkeypatch):
        assert json.loads(await public_get_market_data_endpoint("bidask", "AAPL"))[
            "free_live_showcase"
        ] is None, "no anonymous free live data by default"
        monkeypatch.setattr(settings.server, "showcase_live_enabled", True)
        result = await public_get_market_data_endpoint("bidask", "AAPL")
        parsed = json.loads(result)

        assert parsed["status"] == "ok"
        assert parsed["request"]["method"] == "GET"
        assert parsed["request"]["url"].startswith(
            "https://mcp.blocksize.info/v1/bidask/AAPL?"
        )
        assert "selection_source=public_mcp_resolver" in parsed["request"]["url"]
        assert "utm_campaign=resolver_handoff" in parsed["request"]["url"]
        assert parsed["behavior"]["returns_live_data"] is False
        assert parsed["behavior"]["starts_payment"] is False
        showcase = parsed["free_live_showcase"]
        assert showcase["url"] == (
            "https://mcp.blocksize.info/v1/samples/live-showcase?symbol=BTCUSD"
        )
        assert showcase["symbols"] == ["BTCUSD"]
        assert showcase["returns_live_data"] is True
        assert showcase["starts_payment"] is False
        assert "provenance digest" in showcase["purpose"]

    @pytest.mark.asyncio
    async def test_workflow_builder_preserves_revenue_attribution_and_spend_controls(self):
        result = await public_get_workflow_endpoint("pre_trade_sanity_check")
        parsed = json.loads(result)

        assert parsed["request"]["method"] == "POST"
        assert "selection_source=public_mcp_resolver" in parsed["request"]["url"]
        assert "utm_campaign=workflow_handoff" in parsed["request"]["url"]
        assert parsed["repeat_usage"]["preflight_each_run"] is True
        assert parsed["repeat_usage"]["reuse_exact_request_only_after_approval"] is True
