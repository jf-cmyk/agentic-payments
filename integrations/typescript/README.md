# blocksize-agent-tools

Blocksize live market data (VWAP and bid/ask for crypto and equities) as read-only tools for TypeScript agent frameworks. Calls go to [https://mcp.blocksize.info](https://mcp.blocksize.info): a stable agent ID gets the standard starter allowance, after that each call is paid per request through x402. Responses keep Blocksize timestamps and citation metadata.

## Install

```bash
npm install blocksize-agent-tools
# plus the framework you use, for example:
npm install ai zod
```

Frameworks are optional peer dependencies: `ai` and `zod` for `/vercel-ai-sdk`, `@goat-sdk/core` and `zod` for `/goat`, `solana-agent-kit`, `ai` and `zod` for `/solana-agent-kit`. Node 18 or later. Use a stable agent ID of at least 8 characters.

## Core client

```ts
import { getBlocksizeVwap, BlocksizePaymentRequired } from "blocksize-agent-tools";

try {
  console.log(await getBlocksizeVwap("BTC-USD", "my-research-agent-01"));
} catch (error) {
  if (error instanceof BlocksizePaymentRequired) console.log("x402 challenge:", error.paymentRequired);
}
```

## Vercel AI SDK

```ts
import { generateText } from "ai";
import { createBlocksizeTools } from "blocksize-agent-tools/vercel-ai-sdk";

const result = await generateText({ model, tools: createBlocksizeTools("my-research-agent-01"), prompt: "BTC-USD VWAP?" });
```

## GOAT

```ts
import { getOnChainTools } from "@goat-sdk/adapter-vercel-ai";
import { blocksize } from "blocksize-agent-tools/goat";

const tools = await getOnChainTools({ wallet, plugins: [blocksize("my-research-agent-01")] });
```

## Solana Agent Kit

```ts
import { createSolanaAgentToolsWithBlocksize } from "blocksize-agent-tools/solana-agent-kit";

const tools = createSolanaAgentToolsWithBlocksize(solanaAgent, "my-research-agent-01");
```

Docs and pricing: [https://mcp.blocksize.info](https://mcp.blocksize.info)
