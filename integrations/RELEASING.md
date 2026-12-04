# Releasing blocksize-agent-tools

Two packages, both named `blocksize-agent-tools` and both at version 0.1.0:

| Registry | Source | Import |
| --- | --- | --- |
| PyPI | `integrations/python/` | `blocksize_agent_tools` |
| npm | `integrations/typescript/` | `blocksize-agent-tools` |

Run everything from the repository root on an up-to-date `main`. You need a PyPI account with an API token (twine asks for it, user name `__token__`) and an npm account (`npm login`). A new version on either registry can never be re-uploaded with the same number, so bump the version before a second release: `version` in `integrations/python/pyproject.toml` and `__version__` in `integrations/python/blocksize_agent_tools/__init__.py`, or `npm version <x.y.z> --no-git-tag-version` in `integrations/typescript/`.

## PyPI

```bash
rm -rf integrations/python/dist
.venv/bin/python -m build integrations/python
uvx twine check integrations/python/dist/*
uvx twine upload integrations/python/dist/*
```

Verify:

```bash
python3 -m venv /tmp/bat-check
/tmp/bat-check/bin/pip install "blocksize-agent-tools[langchain]"
/tmp/bat-check/bin/python -c "import blocksize_agent_tools, blocksize_agent_tools.langchain; print(blocksize_agent_tools.__version__)"
```

The page is https://pypi.org/project/blocksize-agent-tools/.

## npm

```bash
cd integrations/typescript
npm ci
npm pack --dry-run
npm publish
cd ../..
```

`npm pack` and `npm publish` rebuild `dist/` through the `prepack` script. Check that the dry run lists only `README.md`, `package.json` and `dist/` files.

Verify:

```bash
npm view blocksize-agent-tools version
mkdir /tmp/bat-npm-check && cd /tmp/bat-npm-check && npm init -y && npm install blocksize-agent-tools ai zod
node --input-type=module -e "import('blocksize-agent-tools/vercel-ai-sdk').then(m => console.log(Object.keys(m.createBlocksizeTools('my-agent-id-01'))))"
```

The page is https://www.npmjs.com/package/blocksize-agent-tools.
