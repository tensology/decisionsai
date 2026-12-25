# Third-Party Licenses

This file documents third-party packages, CLI tools, and vendored skill/plugin packs used by DecisionsAI.
Generated from `requirements.txt`, `plugins/`, and installed package metadata.

## Summary of Copyleft / Review Items

Most dependencies are under permissive licenses (MIT, Apache-2.0, BSD, ISC, PSF, Unlicense).
The following packages carry copyleft licenses or missing metadata and should be reviewed before commercial distribution:

| Package | Version | License Metadata | Notes |
| --- | --- | --- | --- |
| `PySide6` (Qt for Python) | 6.12.1 | LGPL-3.0-only | Dynamically linked official Qt 6 bindings; permissible for commercial closed-source distribution under LGPL-3.0 terms. |
| `caldav` | 1.6.0 | GPL (dual GPLv3 / Apache-2.0 upstream) | Verify Apache-2.0 election in upstream license file. |
| `psycopg` | 3.3.7 | LGPL-3.0-only | Permissible for dynamic linking under LGPL-3.0 terms. |
| `pynput` | 1.8.1 | LGPLv3 | Permissible for dynamic linking under LGPL-3.0 terms. |
| `kokoro-onnx` | 0.5.0 | Metadata missing (MIT upstream) | Verify upstream MIT license text. |
| `vosk` | 0.3.44 | Metadata missing (Apache-2.0 upstream) | Verify upstream Apache-2.0 license text. |
| `kanade-tokenizer` | 0.1.0 | Metadata missing | Verify upstream license text before distribution. |

## Vendored CLI Tools and Plugin Packs (`plugins/`)

| Component | Location | License | Notes |
| --- | --- | --- | --- |
| `@open-pencil/cli` (0.17.0-beta.4) | `plugins/open-pencil-cli/` | MIT | Headless `.fig` / `.pen` design-file parser used behind Planning design inspection. |
| `ecc` | `plugins/ecc/` | MIT | See `plugins/ecc/LICENSE`. |
| `community-skills-pack` | `plugins/community-skills-pack/` | Upstream permissive (MIT / Apache-2.0 / CC0) | Individual `LICENSE.upstream` files retained per skill. |
| `competition-pack` (Ponytail / Fallow) | `plugins/competition-pack/` | Upstream open source | Vendored workflow/analysis skills. |
| `agent-reach-pack` | `plugins/agent-reach-pack/` | Upstream open source | Vendored research skill pack. |
| `visual-plan-pack` | `plugins/visual-plan-pack/` | Upstream open source | Vendored visual planning skill pack. |
| `yt-dlp-pack` | `plugins/yt-dlp-pack/` | Unlicense | Vendored yt-dlp skill pack. |

## Python Dependencies (`requirements.txt`)

| Package | Version | License |
| --- | --- | --- |
| `aiortc` | 1.14.0 | BSD-3-Clause |
| `anthropic` | 0.76.0 | MIT |
| `assemblyai` | 0.64.32 | MIT License |
| `beautifulsoup4` | 4.14.3 | MIT License |
| `browser-use` | 0.11.13 | MIT License |
| `caldav` | 1.6.0 | GPL |
| `colorama` | 0.4.6 | BSD License |
| `coqui-tts` | 0.27.5 | MPL-2.0 |
| `croniter` | 6.2.2 | MIT |
| `cryptography` | 46.0.7 | Apache-2.0 OR BSD-3-Clause |
| `ddgs` | 9.13.0 | MIT |
| `elevenlabs` | 2.65.0 | MIT |
| `fastapi` | 0.135.3 | MIT |
| `google-api-core` | 2.29.0 | Apache 2.0 |
| `googleapis-common-protos` | 1.74.0 | Apache 2.0 |
| `groq` | 1.0.0 | Apache-2.0 |
| `grpcio-status` | 1.71.2 | Apache License 2.0 |
| `headroom-ai` | 0.37.0 | Apache-2.0 |
| `httpx` | 0.28.1 | BSD-3-Clause |
| `hypothesis` | 6.151.12 | MPL-2.0 |
| `icalendar` | 7.3.0 | BSD-2-Clause |
| `kanade-tokenizer` | 0.1.0 | Unknown |
| `kokoro-onnx` | 0.5.0 | Unknown |
| `langchain` | 1.2.15 | MIT |
| `langchain_community` | 0.4.1 | MIT |
| `litellm` | 1.99.0 | MIT |
| `livekit` | 1.1.21 | Apache-2.0 |
| `llama-index` | 0.14.20 | MIT |
| `llama-index-embeddings-ollama` | 0.8.6 | MIT |
| `llama-index-embeddings-openai` | 0.6.0 | MIT |
| `llama-index-llms-ollama` | 0.9.1 | MIT |
| `llama-index-llms-openai` | 0.7.5 | MIT |
| `lxml` | 6.0.2 | BSD-3-Clause |
| `mcp` | 1.29.1 | MIT |
| `numpy` | 2.2.6 | BSD License |
| `ollama` | 0.6.1 | MIT |
| `onnx-asr` | 0.13.0 | MIT |
| `openai` | 2.54.0 | Apache-2.0 |
| `opencv-python` | 4.13.0.92 | Apache 2.0 |
| `openpyxl` | 3.1.5 | MIT |
| `pandas` | 3.0.2 | BSD License |
| `pathspec` | 1.1.1 | Mozilla Public License 2.0 (MPL 2.0) |
| `pdfplumber` | 0.11.9 | MIT License |
| `Pillow` | 11.3.0 | MIT-CMU |
| `pipecat-ai` | 0.0.100 | BSD-2-Clause |
| `playwright` | 1.58.0 | Apache-2.0 |
| `protobuf` | 5.29.6 | 3-Clause BSD License |
| `psutil` | 7.2.2 | BSD-3-Clause |
| `psycopg` | 3.3.7 | LGPL-3.0-only |
| `pyaudio` | 0.2.14 | MIT |
| `pyAudioDspTools` | 0.8.3 | MIT License |
| `pyautogui` | 0.9.54 | BSD |
| `pydantic` | 2.12.5 | MIT |
| `pydantic-core` | 2.41.5 | MIT |
| `pydub` | 0.25.1 | MIT |
| `PyMySQL` | 1.2.3 | MIT |
| `pynput` | 1.8.1 | LGPLv3 |
| `PyPDF2` | 3.0.1 | BSD License |
| `PySide6` | 6.12.1 | LGPL-3.0-only |
| `pytesseract` | 0.3.13 | Apache License 2.0 |
| `pytest` | 9.0.3 | MIT |
| `pytest-playwright` | 0.8.0 | Apache Software License |
| `python-docx` | 1.2.0 | MIT |
| `python-multipart` | 0.0.34 | Apache-2.0 |
| `rapidfuzz` | 3.x | MIT |
| `pywebrtc-audio` | 0.2.0 | Apache-2.0 |
| `pywhispercpp` | 0.1.dev1+gf7bf62118.d20261002 | MIT |
| `rarfile` | 4.2 | ISC |
| `regex` | 2026.4.4 | Apache-2.0 AND CNRI-Python |
| `reportlab` | 4.4.9 | BSD License |
| `resampy` | 0.4.3 | ISC |
| `scikit-learn` | 1.8.0 | BSD-3-Clause |
| `scipy` | 1.17.1 | BSD License |
| `sentence-transformers` | 5.3.0 | Apache 2.0 |
| `setuptools-rust` | 1.12.1 | MIT License |
| `sounddevice` | 0.5.5 | MIT |
| `soundfile` | 0.13.1 | BSD 3-Clause License |
| `sqlalchemy` | 2.0.49 | MIT |
| `supertonic` | 1.3.0 | MIT |
| `syntok` | 1.4.4 | MIT |
| `torch` | 2.5.1 | BSD-3-Clause |
| `torchaudio` | 2.5.1 | BSD License |
| `tqdm` | 4.67.3 | MPL-2.0 AND MIT |
| `transformers` | 4.57.6 | Apache 2.0 License |
| `tree_sitter` | 0.27.0 | MIT License |
| `tree_sitter_javascript` | 0.25.0 | MIT |
| `tree_sitter_typescript` | 0.23.2 | MIT |
| `uvicorn` | 0.44.0 | BSD-3-Clause |
| `vosk` | 0.3.44 | UNKNOWN |
| `yt-dlp` | 2026.10.26 | Unlicense |
| `zstandard` | 0.25.0 | BSD-3-Clause |
