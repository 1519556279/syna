# Syna · a local-first experience base for Windows

[中文](README.md)

[![CI](https://github.com/1519556279/syna/actions/workflows/release.yml/badge.svg)](https://github.com/1519556279/syna/actions/workflows/release.yml)

> Turn the problems you already solved into experience you can find again. Everything stays on your machine; Markdown is the source of truth.

Syna is a Windows desktop knowledge base for reusable conclusions, troubleshooting notes, and verified procedures. Write a card once; next time, ask in plain language and get the old answer back.

- **Local-first**: cards are plain Markdown; the index is local SQLite plus embeddings. No upload, no account, no telemetry.
- **Chinese-first retrieval**: keyword coverage + a local embedding model (`BAAI/bge-small-zh-v1.5`) + lexical blend.
- **Quality gates**: 11 built-in checks cover card quality, index consistency, and backup recoverability.
- **Agent-ready**: built-in MCP server and a Skill installer for DSH, Claude Code, Cursor, and any MCP client.
- **Portable**: copy the data directory to another machine, or back it up as a normal zip.

![Overview](docs/assets/overview-1440.png)

<p align="center">
  <img src="docs/assets/overview-390.png" width="320" alt="Mobile layout">
</p>

## Install

1. Download `Syna-Setup-0.2.1.exe` and `SHA256SUMS.txt` from [Releases](https://github.com/1519556279/syna/releases/latest); verify the hash first.
2. Run the installer. The default directory is `%LOCALAPPDATA%\Programs\Syna`; no admin rights required.
3. Open Syna from the desktop or Start menu.
4. Optional: in **Settings → Agent**, install the Skill once for each detected agent.

The installer bundles the Python runtime and embedding model. Windows 10/11 needs the WebView2 runtime; Windows 11 ships it, Windows 10 prompts if missing.

> The current build is **not Authenticode-signed**, so SmartScreen may show "Unknown publisher". See [docs/SIGNING.md](docs/SIGNING.md) for verification and the signing plan.

Portable build: `MemoryBase-0.2.1-win64.zip`, unzip and run `通感.exe`.

## Build from source

```powershell
# Python 3.12 is bundled under runtime/
.\runtime\python\cpython-3.12-windows-x86_64-none\python.exe desktop\tray.py --selftest
.\runtime\python\cpython-3.12-windows-x86_64-none\python.exe desktop\tray.py
```

Tests and gates:

```powershell
$env:PYTHONIOENCODING = "utf-8"
.\runtime\python\cpython-3.12-windows-x86_64-none\python.exe -m unittest discover -s tests -v
.\runtime\python\cpython-3.12-windows-x86_64-none\python.exe tests\audit_loop.py --seeds 200 --doctor
.\runtime\python\cpython-3.12-windows-x86_64-none\python.exe experiments\retrieval-bench\verify_real.py
```

## Layout

```text
app/          engine: Markdown cards, SQLite index, retrieval, MCP
desktop/      Windows tray, native window, HTTP server, packaging
tests/        unit, API, lifecycle, and adversarial tests
experiments/  retrieval benchmarks and tuning reports
notes/        card data (Markdown)
imports/      inbox and imported material
```

## Status

Early but usable. 0 stars is fine; the goal is a dependable local tool, not a cloud service. Issues and reproducible bug reports are welcome.

MIT License.
