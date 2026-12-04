# blocksize-agent-tools

Blocksize live market data (VWAP and bid/ask for crypto and equities) as read-only tools for Python agent frameworks. Calls go to [https://mcp.blocksize.info](https://mcp.blocksize.info): a stable agent ID gets the standard starter allowance, after that each call is paid per request through x402. Responses keep Blocksize timestamps and citation metadata.

## Install

```bash
pip install blocksize-agent-tools                    # core client only, no dependencies
pip install "blocksize-agent-tools[langchain]"
pip install "blocksize-agent-tools[llamaindex]"
pip install "blocksize-agent-tools[openai-agents]"
```

Set a stable agent ID (at least 8 characters) with `BLOCKSIZE_AGENT_ID`, or pass `agent_id=` to any builder.

## Core client

```python
from blocksize_agent_tools import BlocksizeHTTPClient, BlocksizePaymentRequired

client = BlocksizeHTTPClient("my-research-agent-01")
try:
    print(client.get_vwap("BTC-USD"))
except BlocksizePaymentRequired as exc:
    print("x402 challenge:", exc.payment_required)
```

## LangChain

```python
from langchain.agents import create_agent
from blocksize_agent_tools.langchain import build_blocksize_tools

agent = create_agent("openai:gpt-5", tools=build_blocksize_tools("my-research-agent-01"))
```

## LlamaIndex

```python
from llama_index.core.agent.workflow import FunctionAgent
from blocksize_agent_tools.llamaindex import build_blocksize_tools

agent = FunctionAgent(tools=build_blocksize_tools("my-research-agent-01"), llm=llm)
```

## OpenAI Agents SDK

```python
from agents import Agent
from blocksize_agent_tools.openai_agents import build_blocksize_tools

agent = Agent(name="Markets", tools=build_blocksize_tools("my-research-agent-01"))
```

Docs and pricing: [https://mcp.blocksize.info](https://mcp.blocksize.info)
