"""Public remote MCP server for discovery, docs, and listing surfaces."""

from __future__ import annotations

import json
from urllib.parse import quote, urlencode
from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers, get_http_request
from pydantic import Field

from src.commercial_plans import recommend_account_plan, tracked_plan_contact_path
from src.mcp_server import (
    DISCOVERY_INSTRUMENT_DEFAULT_LIMIT,
    InstrumentPageLimit,
    InstrumentPageOffset,
    read_only_annotations,
    fetch as fetch_catalog,
    get_pricing_info as get_local_pricing_info,
    list_instruments as list_local_instruments,
    search as search_catalog,
    search_pairs as search_local_pairs,
)
from src.observability import attribution_from_params, fingerprint, record_usage_event
from src import agent_auth, free_tier
from src import pricing_catalog
from src import live_showcase
from src.public_metadata import (
    AGENT_MANUAL_URL,
    APP_VERSION,
    MCP_MANIFEST_URL,
    OPENAPI_URL,
    PRICING_GUIDE_URL,
    PRIVACY_POLICY_URL,
    PROMPT_EXAMPLES_URL,
    PUBLIC_BASE_URL,
    PUBLIC_DESCRIPTION,
    PUBLIC_DISPLAY_NAME,
    QUICKSTART_URL,
    REMOTE_MCP_URL,
    SUPPORT_URL,
    SWAGGER_URL,
    build_data_packages_json,
)

InstrumentSearchQuery = Annotated[
    str,
    Field(
        description=(
            "Symbol, ticker, asset, or pair to search for, such as BTC, BTC-USD, "
            "ETH, AAPL, EURUSD, or XAUUSD."
        ),
        min_length=1,
        max_length=80,
    ),
]
LiveMarketDataService = Annotated[
    Literal["vwap", "bidask", "state", "vwap30m", "vwap24h", "fx", "metal"],
    Field(
        description=(
            "Live HTTP data service to prepare: vwap for crypto VWAP, bidask for "
            "crypto pairs or catalog-confirmed equity symbols such as AAPLXUSD, state for AMM state price, "
            "vwap30m for latest completed 30-minute close, vwap24h for fixed "
            "24-hour VWAP from the stream cache, fx for currency pairs, or metal for metals."
        ),
    ),
]
LiveMarketDataSymbol = Annotated[
    str,
    Field(
        description=(
            "Exact pair or ticker to use in the paid HTTP URL, such as BTC-USD, "
            "AAPL, MSFT, NVDA, EURUSD, or XAUUSD. Use search_pairs first if unsure."
        ),
        min_length=2,
        max_length=80,
    ),
]
AssetClassFilter = Annotated[
    Literal["all", "crypto", "equity", "equities", "fx", "metal"],
    Field(
        description=(
            "Optional asset-class filter. Use all for the full catalog, crypto "
            "for digital assets, equity/equities for catalog-confirmed stock symbols such as AAPLXUSD, "
            "fx for currency pairs, or metal for metals."
        ),
    ),
]
InstrumentService = Annotated[
    Literal["vwap", "bidask", "fx", "metal"],
    Field(
        description=(
            "Blocksize service namespace to list: vwap for crypto VWAP pairs, "
            "bidask for shared bid/ask symbols including supported equities, fx for FX pairs, or metal for metals."
        ),
    ),
]
CatalogSearchQuery = Annotated[
    str,
    Field(
        description=(
            "Documentation or catalog search query, such as pricing, quickstart, "
            "credits, x402, Solana, Base, BTC, or VWAP."
        ),
        min_length=1,
        max_length=120,
    ),
]
CatalogFetchId = Annotated[
    str,
    Field(
        description=(
            "Result id returned by the search tool, for example doc:pricing, "
            "doc:quickstart, or instrument:crypto:BTCUSD."
        ),
        min_length=1,
        max_length=160,
    ),
]
PremiumWorkflowProduct = Annotated[
    Literal[
        "agent_market_brief",
        "pre_trade_sanity_check",
        "audit_grade_price_receipt",
        "multi_asset_macro_snapshot",
        "spend_controlled_market_monitor",
        "token_market_quality_indicator",
        "state_divergence_indicator",
        "solana_token_brief",
        "trader_alpha_pack",
    ],
    Field(description="Premium Blocksize workflow product to prepare."),
]
ExpectedMonthlyLiveCalls = Annotated[
    int,
    Field(description="Expected live-data calls per month.", ge=0, le=100_000_000),
]
TeamSeats = Annotated[
    int,
    Field(description="People or service identities sharing access.", ge=1, le=10_000),
]
RecurringDaysPerMonth = Annotated[
    int,
    Field(description="Days per month the workflow is expected to run.", ge=0, le=31),
]

public_mcp = FastMCP(
    PUBLIC_DISPLAY_NAME,
    version=APP_VERSION,
    instructions=(
        f"{PUBLIC_DESCRIPTION} This connector is read-only and free to inspect. "
        "It never starts blockchain payments, stores credentials, or fetches paid "
        "live prices directly; agents use the returned HTTPS URLs with the "
        "x402-protected HTTP API when they are ready to purchase live data. "
        "Live data is free only for signed-in users of the Blocksize connector; "
        "without sign-in it is paid per call. "
        "Use search_pairs (for example 'gold' or 'BTC') to find an instrument, "
        "then get_market_data_endpoint for its exact paid URL and price. For live "
        "prices inside Claude or Cursor without a wallet, use the signed-in Blocksize "
        "connector: https://mcp.blocksize.info/claude-connector"
    ),
)


def _record_public_mcp_usage(tool_name: str, **fields: object) -> None:
    """Record public MCP usage with the request's user agent, client and campaign labels.

    The transport request carries the listing's ``utm_source`` (clients keep the
    configured URL's query string on every call) and the proxy-normalized client
    address. Copying them onto the tool-call event lets the dashboard attribute
    tool usage to Smithery, Glama or the MCP Registry and count distinct clients.
    Outside an HTTP request (tests, stdio) only the user agent is recorded.
    """
    user_agent = get_http_headers().get("user-agent", "").strip()
    if user_agent:
        fields["user_agent"] = user_agent
    try:
        request = get_http_request()
    except Exception:  # noqa: BLE001 - no HTTP context means nothing to copy
        request = None
    if request is not None:
        client = getattr(request, "client", None)
        host = getattr(client, "host", None)
        if host and "ip_hash" not in fields:
            fields["ip_hash"] = fingerprint(str(host))
        referrer = request.headers.get("referer") or request.headers.get("referrer")
        if referrer and "referrer" not in fields:
            fields["referrer"] = referrer
        labels = attribution_from_params(request.query_params)
        if labels:
            existing = fields.get("metadata")
            fields["metadata"] = {**labels, **(existing if isinstance(existing, dict) else {})}
    record_usage_event(
        "mcp_tool_call",
        surface="public_mcp",
        tool_name=tool_name,
        **fields,
    )


def _free_tier_claim() -> dict[str, object] | None:
    """Return the concrete steps an agent follows to claim the free monthly credits."""
    if not free_tier.enabled():
        return None
    connector = f"{PUBLIC_BASE_URL}/anthropic/mcp/"
    steps = [
        f"Ask the user to add the authenticated connector {connector} and sign in with a verified email.",
        "Call the same live-data tools through that connector; eligible calls draw on the free monthly pool.",
    ]
    claim: dict[str, object] = {
        "positioning": free_tier.positioning(),
        "allowance_credits": free_tier.allowance_credits(),
        "requires": "a signed-in user with a verified email",
        "authenticated_connector": connector,
        "other_connectors": [f"{PUBLIC_BASE_URL}/cursor/mcp/", f"{PUBLIC_BASE_URL}/openai/mcp/"],
        "steps": steps,
    }
    if agent_auth.enabled():
        claim["agent_registration"] = {
            "endpoint": f"{connector.rstrip('/')}/agent/identity",
            "note": "An agent may register on the user's behalf; the user approves with an emailed code.",
        }
    return claim


def _next_step() -> dict[str, str] | None:
    """Short pointer to free live data, appended to the most-used discovery results."""
    step: dict[str, str] = {}
    if live_showcase.showcase_enabled():
        step["free_live_sample"] = "Call get_live_sample for one real, free price with provenance."
    claim = _free_tier_claim()
    if claim is not None:
        step["free_live_data"] = (
            f"{claim['positioning']}: ask the user to add the free signed-in connector "
            f"{PUBLIC_BASE_URL}/claude-connector (Claude) or {PUBLIC_BASE_URL}/cursor/mcp/ "
            "(Cursor) and sign in with a verified email."
        )
    return step or None


def _with_next_step_json(payload: str) -> str:
    """Add next_step to a JSON object result; leave anything else untouched."""
    step = _next_step()
    if step is None:
        return payload
    try:
        data = json.loads(payload)
    except ValueError:
        return payload
    if not isinstance(data, dict):
        return payload
    data["next_step"] = step
    return json.dumps(data, indent=2)


@public_mcp.tool(
    name="get_live_sample",
    title="Live Price Sample",
    description=(
        "Explain how to get a live price sample (multi-venue VWAP, bid/ask spread, "
        "freshness and a recomputable provenance digest): free after signing in through "
        "the Blocksize connector, or paid per call without an account. Returns the "
        "sample itself only where this server has the open showcase enabled. Read-only."
    ),
    annotations=read_only_annotations("Live Price Sample"),
)
async def public_get_live_sample(symbol: str | None = None) -> str:
    """Serve the free live showcase on the public MCP surface."""
    _record_public_mcp_usage("get_live_sample", subject=(symbol or "").strip().upper() or None)
    try:
        request = get_http_request()
    except Exception:  # noqa: BLE001 - outside HTTP (stdio, tests) there is no request
        request = None
    step = _next_step() or {}
    step.pop("free_live_sample", None)  # the caller just used it
    try:
        sample = await live_showcase.fetch_showcase(symbol, request)
    except Exception as exc:  # noqa: BLE001 - HTTPException detail or upstream error
        detail = getattr(exc, "detail", None) or str(exc)
        return json.dumps(
            {"status": "unavailable", "error": detail, "next_step": step or None}, indent=2
        )
    sample["next_step"] = {**sample.get("next_step", {}), **step}
    return json.dumps(sample, indent=2, default=str)


@public_mcp.tool(
    name="search_pairs",
    title="Instrument Search",
    description=(
            "Discover supported crypto, equity, FX, and metal symbols before using "
            "the paid HTTP API. Returns up to 50 catalog matches with asset class, "
            "available services, and pricing tier; "
        "it is free, read-only, and never returns live prices or starts payment."
    ),
    annotations=read_only_annotations("Instrument Search"),
)
async def public_search_pairs(
    query: InstrumentSearchQuery,
    asset_class: AssetClassFilter = "all",
) -> str:
    """Search supported instruments on the public remote MCP surface."""
    _record_public_mcp_usage(
        "search_pairs",
        subject=query,
        asset_class=asset_class,
    )
    result = await search_local_pairs(query, asset_class)
    step = _next_step()
    if step is None:
        return result
    return result + "\n\nNext step: " + " ".join(step.values())


@public_mcp.tool(
    name="list_instruments",
    title="Instrument List",
    description=(
        "List the supported instruments for one Blocksize service. This is free, "
        "read-only catalog metadata; it does not fetch live prices, create accounts, "
        "or start x402 payment."
    ),
    annotations=read_only_annotations("Instrument List"),
)
async def public_list_instruments(
    service: InstrumentService = "vwap",
    limit: InstrumentPageLimit = DISCOVERY_INSTRUMENT_DEFAULT_LIMIT,
    offset: InstrumentPageOffset = 0,
) -> str:
    """List supported instruments on the public remote MCP surface."""
    _record_public_mcp_usage(
        "list_instruments",
        subject=service,
    )
    return await list_local_instruments(service, limit, offset)


@public_mcp.tool(
    name="get_pricing_info",
    title="Pricing Information",
    description=(
        "Inspect current direct x402 per-call prices, authenticated connector "
        "starter-credit costs, supported USDC settlement networks, and the account-plan "
        "contact path. This is free read-only metadata; it does not initiate payment."
    ),
    annotations=read_only_annotations("Pricing Information"),
)
async def public_get_pricing_info() -> str:
    """Return pricing guidance for public discovery clients."""
    _record_public_mcp_usage("get_pricing_info")
    pricing = await get_local_pricing_info()
    claim = _free_tier_claim()
    if claim is None:
        return pricing
    steps = "\n".join(f"{index}. {step}" for index, step in enumerate(claim["steps"], 1))
    return (
        f"{pricing}\n\n## Free monthly credits\n\n{claim['positioning']} "
        f"({claim['requires']}).\n\n{steps}"
    )


@public_mcp.tool(
    name="get_product_catalog",
    title="Product Catalog",
    description=(
        "Inspect Blocksize raw data, supported equity ticker bid/ask, and premium "
        "agent-native workflow products, including starter-credit positioning, credit costs, suggested paid "
        "prices, endpoint templates, and upgrade path. This is free and read-only."
    ),
    annotations=read_only_annotations("Product Catalog"),
)
async def public_get_product_catalog() -> str:
    """Return product catalog guidance for agents and listing surfaces."""
    _record_public_mcp_usage("get_product_catalog")
    return json.dumps(build_data_packages_json(), indent=2)


@public_mcp.tool(
    name="recommend_account_plan",
    title="Account Plan Recommender",
    description=(
        "Recommend a sales-assisted Blocksize account plan from expected live-call "
        "volume, team size, recurring use, and SLA needs. This is free and does not "
        "collect contact details, create an entitlement, or start a purchase."
    ),
    annotations=read_only_annotations("Account Plan Recommender"),
)
async def public_recommend_account_plan(
    expected_monthly_live_calls: ExpectedMonthlyLiveCalls,
    team_seats: TeamSeats = 1,
    recurring_days_per_month: RecurringDaysPerMonth = 0,
    needs_sla: bool = False,
) -> str:
    """Return a deterministic, non-activating commercial recommendation."""

    recommendation = recommend_account_plan(
        expected_monthly_live_calls=expected_monthly_live_calls,
        team_seats=team_seats,
        recurring_days_per_month=recurring_days_per_month,
        needs_sla=needs_sla,
    )
    plan_id = str(recommendation["recommended_plan"]["id"])
    _record_public_mcp_usage(
        "recommend_account_plan",
        subject=plan_id,
        expected_monthly_live_calls_bucket=(
            "100k_plus"
            if expected_monthly_live_calls > 100_000
            else "10k_to_100k"
            if expected_monthly_live_calls > 10_000
            else "under_10k"
        ),
    )
    return json.dumps(
        {
            "status": "ok",
            **recommendation,
            "conversion": {
                **recommendation["ctas"],
                "catalog_url": f"{PUBLIC_BASE_URL}/v1/account-plans",
                "recommendation_url": f"{PUBLIC_BASE_URL}/v1/account-plans/recommend",
                "contact_path": tracked_plan_contact_path(
                    plan_id,
                    source="public-mcp-plan-recommender",
                ),
                "purchase_mode": "sales_assisted",
                "self_serve_purchase_available": False,
            },
        },
        indent=2,
    )


@public_mcp.tool(
    name="get_workflow_endpoint",
    title="Premium Workflow Endpoint Builder",
    description=(
        "Build the exact paid HTTP endpoint, method, starter-credit cost, and "
        "example body for a premium Blocksize workflow. This is free and "
        "read-only; it does not fetch live data, charge credits, or start x402."
    ),
    annotations=read_only_annotations("Premium Workflow Endpoint Builder"),
)
async def public_get_workflow_endpoint(product: PremiumWorkflowProduct) -> str:
    """Return the paid HTTP endpoint and example body for a premium workflow."""
    _record_public_mcp_usage(
        "get_workflow_endpoint",
        subject=product,
    )
    catalog: dict[str, dict[str, object]] = {
        "agent_market_brief": {
            "path": "/v1/briefs/market",
            "credit_cost": pricing_catalog.product_credits("market_brief"),
            "paid_price_usdc": str(pricing_catalog.product_usdc("market_brief")),
            "example_body": {"symbols": ["BTCUSD", "ETHUSD"], "intent": "portfolio_update"},
        },
        "pre_trade_sanity_check": {
            "path": "/v1/checks/pre-trade",
            "credit_cost": pricing_catalog.product_credits("pre_trade_check"),
            "paid_price_usdc": str(pricing_catalog.product_usdc("pre_trade_check")),
            "example_body": {
                "symbol": "BTCUSD",
                "side": "buy",
                "notional_usd": 2500,
                "reference_price": 67250.12,
                "max_spread_bps": 25,
            },
        },
        "audit_grade_price_receipt": {
            "path": "/v1/receipts/price",
            "credit_cost": pricing_catalog.product_credits("audit_receipt"),
            "paid_price_usdc": str(pricing_catalog.product_usdc("audit_receipt")),
            "example_body": {
                "service": "vwap",
                "symbol": "BTCUSD",
                "purpose": "treasury_rebalance_reference",
            },
        },
        "multi_asset_macro_snapshot": {
            "path": "/v1/snapshots/macro",
            "credit_cost": pricing_catalog.product_credits("macro_snapshot"),
            "paid_price_usdc": str(pricing_catalog.product_usdc("macro_snapshot")),
            "example_body": {"universe": ["BTCUSD", "ETHUSD", "EURUSD", "XAUUSD"]},
        },
        "spend_controlled_market_monitor": {
            "path": "/v1/monitors/evaluate",
            "credit_cost": pricing_catalog.product_credits("monitor_evaluate"),
            "paid_price_usdc": str(pricing_catalog.product_usdc("monitor_evaluate")),
            "example_body": {
                "symbols": ["BTCUSD", "ETHUSD"],
                "rules": [{"metric": "spread_bps", "operator": ">", "value": 50}],
                "max_credits": 500,
            },
        },
        "token_market_quality_indicator": {
            "path": "/v1/indicators/token-quality",
            "credit_cost": pricing_catalog.product_credits("token_quality_indicator"),
            "paid_price_usdc": str(pricing_catalog.product_usdc("token_quality_indicator")),
            "example_body": {
                "symbol": "SOLUSD",
                "include_state_coverage": True,
                "include_state_price": False,
                "include_windows": False,
                "max_spread_bps": 50,
                "max_state_divergence_bps": 75,
            },
        },
        "state_divergence_indicator": {
            "path": "/v1/indicators/state-divergence",
            "credit_cost": pricing_catalog.product_credits("state_divergence_indicator"),
            "paid_price_usdc": str(pricing_catalog.product_usdc("state_divergence_indicator")),
            "example_body": {
                "symbol": "MSOLUSD",
                "max_divergence_bps": 75,
            },
        },
        "solana_token_brief": {
            "path": "/v1/signals/solana-token-brief",
            "credit_cost": pricing_catalog.product_credits("solana_token_brief"),
            "paid_price_usdc": str(pricing_catalog.product_usdc("solana_token_brief")),
            "example_body": {
                "symbols": ["SOLUSD", "JUPUSD", "PYTHUSD", "MSOLUSD"],
                "include_state_coverage": True,
                "include_state_price": False,
                "include_windows": False,
            },
        },
        "trader_alpha_pack": {
            "path": "/v1/signals/trader-alpha-pack",
            "credit_cost": pricing_catalog.product_credits("trader_alpha_pack"),
            "paid_price_usdc": str(pricing_catalog.product_usdc("trader_alpha_pack")),
            "example_body": {
                "watchlist": ["BTCUSD", "ETHUSD", "SOLUSD"],
                "include_state_coverage": True,
                "include_state_price": False,
                "include_windows": False,
            },
        },
    }
    item = catalog[product]
    attribution = urlencode(
        {
            "selection_source": "public_mcp_resolver",
            "utm_source": "public_mcp",
            "utm_medium": "agent_discovery",
            "utm_campaign": "workflow_handoff",
        }
    )
    return json.dumps(
        {
            "status": "ok",
            "product": product,
            "request": {
                "method": "POST",
                "url": f"{PUBLIC_BASE_URL}{item['path']}?{attribution}",
                "example_body": item["example_body"],
            },
            "readiness_check": {
                "method": "POST",
                "url": f"{PUBLIC_BASE_URL}/v1/capabilities/check",
                "example_body": {
                    "product": product,
                    **(
                        {"symbols": item["example_body"].get("symbols")}
                        if isinstance(item["example_body"], dict)
                        and item["example_body"].get("symbols")
                        else {"symbol": item["example_body"].get("symbol", "SOLUSD")}
                        if isinstance(item["example_body"], dict)
                        else {"symbol": "SOLUSD"}
                    ),
                    "optional_feeds": {
                        "state_coverage": False,
                        "state_price": False,
                        "vwap_windows": False,
                    },
                },
                "cost": "free",
                "purpose": "Verify required and optional feed coverage before spending credits on the paid workflow.",
            },
            "pricing": {
                "starter_credit_cost": item["credit_cost"],
                "paid_price_usdc": item["paid_price_usdc"],
                "starter_positioning": free_tier.positioning(),
                "upgrade_path": "x402 payment or an authenticated account plan",
            },
            **(
                {
                    "free_preview": {
                        "url": f"{PUBLIC_BASE_URL}/v1/previews/macro",
                        "data_class": "synthetic_example",
                        "live_market_data": False,
                        "purpose": "Inspect the response shape before starting x402 payment.",
                    }
                }
                if product == "multi_asset_macro_snapshot"
                else {}
            ),
            **(
                {
                    "repeat_recipe": {
                        "method": "POST",
                        "url": f"{PUBLIC_BASE_URL}/v1/monitors/recipe",
                        "cost": "free",
                        "execution_owner": "caller",
                        "server_side_scheduler_enabled": False,
                        "purpose": "Create a bounded cadence, run count, maximum spend, and attributed live-request handoff.",
                    }
                }
                if product == "spend_controlled_market_monitor"
                else {}
            ),
            "behavior": {
                "returns_live_data": False,
                "starts_payment": False,
                "side_effects": "none",
                "next_step": (
                    "Call the returned HTTP endpoint to receive a direct x402 payment "
                    "challenge. Starter credits are available only through an "
                    "authenticated connector, not caller-selected HTTP identity headers."
                ),
            },
            "repeat_usage": {
                "preflight_each_run": True,
                "preflight_url": f"{PUBLIC_BASE_URL}/v1/capabilities/check",
                "reuse_exact_request_only_after_approval": True,
                "spend_control": "Set an explicit per-call or workflow budget before recurring execution.",
                "measurement": "The attributed URL preserves discovery-to-purchase and repeat-usage measurement.",
            },
            "links": {
                "openapi": OPENAPI_URL,
                "swagger": SWAGGER_URL,
                "quickstart": QUICKSTART_URL,
            },
        },
        indent=2,
    )


@public_mcp.tool(
    name="get_market_data_endpoint",
    title="Live Data Endpoint Builder",
    description=(
        "Build the exact x402-protected HTTP URL for one live market-data request. "
        "Returns method, URL, service notes, pricing docs, and next steps; it is "
        "read-only and does not fetch prices, charge a wallet, or submit payment."
    ),
    annotations=read_only_annotations("Live Data Endpoint Builder"),
)
async def public_get_market_data_endpoint(
    service: LiveMarketDataService,
    symbol: LiveMarketDataSymbol,
) -> str:
    """Return the paid HTTP endpoint an agent should call for live data."""
    _record_public_mcp_usage(
        "get_market_data_endpoint",
        subject=symbol.strip().upper(),
        asset_class=service,
    )
    clean_symbol = symbol.strip().upper()
    encoded_symbol = quote(clean_symbol, safe="-_")
    path = {
        "vwap": f"/v1/vwap/{encoded_symbol}",
        "bidask": f"/v1/bidask/{encoded_symbol}",
        "state": f"/v1/state/{encoded_symbol}",
        "vwap30m": f"/v1/vwap30m/{encoded_symbol}",
        "vwap24h": f"/v1/vwap24h/{encoded_symbol}",
        "fx": f"/v1/fx/{encoded_symbol}",
        "metal": f"/v1/metal/{encoded_symbol}",
    }[service]
    notes = {
        "vwap": "Crypto VWAP endpoint. Use search_pairs/list_instruments to confirm pair support.",
        "bidask": "Shared bid/ask endpoint for crypto pairs and supported equity tickers.",
        "state": "Pool-derived AMM state price endpoint. Use state-covered symbols such as MSOLUSD, JUPSOLUSD, or WSTETHUSD.",
        "vwap30m": "Latest completed 30-minute close endpoint backed by Blocksize closingprice_list; include_trades=true adds closingprice_trades evidence.",
        "vwap24h": "24-hour fixed VWAP endpoint backed by the Blocksize fixedvwap_subscribe websocket cache.",
        "fx": "FX spot endpoint for supported currency pairs.",
        "metal": "Metals endpoint for supported precious/base metal tickers.",
    }
    attribution = urlencode(
        {
            "selection_source": "public_mcp_resolver",
            "utm_source": "public_mcp",
            "utm_medium": "agent_discovery",
            "utm_campaign": "resolver_handoff",
        }
    )
    return json.dumps(
        {
            "status": "ok",
            "request": {
                "method": "GET",
                "url": f"{PUBLIC_BASE_URL}{path}?{attribution}",
                "service": service,
                "symbol": clean_symbol,
            },
            "behavior": {
                "returns_live_data": False,
                "starts_payment": False,
                "side_effects": "none",
                "next_step": (
                    "Call the returned URL directly. Without payment it returns an HTTP 402 "
                    "x402 challenge; after valid USDC settlement it returns JSON market data."
                ),
            },
            "x402_handoff": {
                "protocol": "x402",
                "version": 2,
                "challenge_header": "PAYMENT-REQUIRED",
                "payment_header": "PAYMENT-SIGNATURE",
                "request_binding": "Sign and retry the exact method, public URL, and request body.",
                "safe_recovery": "Fetch a fresh challenge after any rejection; never edit or reuse a bound signature.",
            },
            "free_live_showcase": live_showcase.showcase_handoff(),
            "free_tier_claim": _free_tier_claim(),
            "links": {
                "pricing": PRICING_GUIDE_URL,
                "openapi": OPENAPI_URL,
                "swagger": SWAGGER_URL,
                "quickstart": QUICKSTART_URL,
                "account_plans": f"{PUBLIC_BASE_URL}/v1/account-plans",
                "account_plan_recommendation": f"{PUBLIC_BASE_URL}/v1/account-plans/recommend",
            },
            "notes": notes[service],
        },
        indent=2,
    )


@public_mcp.tool(
    name="search",
    title="Catalog Search",
    description=(
        "Search Blocksize documentation and catalog metadata by keyword. This "
        "free read-only search returns document and instrument ids for fetch; it "
        "does not return live prices or start payment."
    ),
    annotations=read_only_annotations("Catalog Search"),
)
async def public_search(query: CatalogSearchQuery) -> str:
    """Search docs and catalog entries in a document-oriented shape."""
    _record_public_mcp_usage(
        "search",
        subject=query,
    )
    return _with_next_step_json(await search_catalog(query))


@public_mcp.tool(
    name="fetch",
    title="Catalog Fetch",
    description=(
        "Fetch one document or instrument guide returned by search. This is "
        "free, read-only content retrieval with no account, credential, payment, "
        "or live-price side effects."
    ),
    annotations=read_only_annotations("Catalog Fetch"),
)
async def public_fetch(id: CatalogFetchId) -> str:
    """Fetch one documentation or instrument payload."""
    _record_public_mcp_usage(
        "fetch",
        subject=id,
    )
    return _with_next_step_json(await fetch_catalog(id))


@public_mcp.resource("blocksize://public-info")
async def public_info() -> str:
    """Provide remote-discovery server metadata to MCP clients."""
    return json.dumps(
        {
            "name": PUBLIC_DISPLAY_NAME,
            "version": APP_VERSION,
            "purpose": PUBLIC_DESCRIPTION,
            "links": {
                "homepage": PUBLIC_BASE_URL,
                "remote_mcp": REMOTE_MCP_URL,
                "manifest": MCP_MANIFEST_URL,
                "openapi": OPENAPI_URL,
                "quickstart": QUICKSTART_URL,
                "prompt_examples": PROMPT_EXAMPLES_URL,
                "privacy_policy": PRIVACY_POLICY_URL,
                "support": SUPPORT_URL,
                "agent_manual": AGENT_MANUAL_URL,
            },
            "free_live_showcase": live_showcase.showcase_handoff(),
            "paid_data_access": {
                "mode": "direct-http",
                "openapi": OPENAPI_URL,
                "starter_allowance": "Start with authenticated connector credits, then upgrade through x402 payment or an authenticated account plan.",
                "free_tier_claim": _free_tier_claim(),
                "notes": (
                    "Live paid market data is exposed through the x402-protected HTTP "
                    "API and advanced local MCP setup, not this public remote server."
                ),
            },
        },
        indent=2,
    )
