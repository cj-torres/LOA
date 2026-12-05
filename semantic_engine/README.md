# Semantic Engine

Semantic Engine is the local indexing and retrieval library shared by Ridulian and LOA Semantic. It owns database registration, schema setup, document extraction, embedding profiles, source checks and ranked search. InferenceD computes the embeddings. Each engine command runs as an ordinary user process and exits after printing JSON.

## Run the engine

In this workspace, use `./semantic-engine` or `./loa-semantic`. Both accept the same arguments and use the same registration. A standalone Python 3.12 environment can install the package with `python -m pip install ./semantic_engine` from the workspace root. Supply the InferenceD project's `inference-client` 0.4 wheel in that environment. The workspace installer also stages tokenizer files and OCR helpers when they are available in the checkout. For an independent installation, `--tokenizer` can point at the selected model's verified tokenizer. Document formats that need external tools use the available Poppler, Tesseract or catdoc executables.

This directory contains Semantic Engine 0.3.1. With the published InferenceD 0.4.2rc6 catalog, install BGE Small using `hf-infget install bge-small` and select the registered name `bge-small-en-v1.5` when configuring a fresh index. The engine verifies the matching tokenizer from the Hugging Face cache, or from a path supplied through `--tokenizer`. [Semantic Engine 0.3.1](https://github.com/cj-torres/semantic-engine/tree/v0.3.1)

## Personal storage

The workspace installer puts the CLI and LOA on the same registration. By default it is `~/.config/loa-workspace/semantic.ini` or the equivalent path under `$XDG_CONFIG_HOME`. When LOA uses a custom workspace configuration, pass `--config PATH` for the `semantic.ini` next to that workspace file. These examples use the default installation prefix.

```sh
engine="$HOME/.local/share/loa-workspace/current/semantic/semantic-engine"
"$engine" setup-personal --model bge-small-en-v1.5
"$engine" status
```

Personal storage defaults to `$XDG_DATA_HOME/semantic-engine/qdrant`, usually `~/.local/share/semantic-engine/qdrant`. The engine starts a private Qdrant instance on demand. Use a Qdrant 1.16 or later executable and OpenSSL. The root installer can stage Qdrant with `--qdrant-binary PATH`. See the upstream guide for using a custom data directory, switching backends, or migrating named collections from SQLite. [Storage and migration](https://github.com/cj-torres/semantic-engine/blob/v0.3.1/OPERATIONS.md#desktop-storage)

## Shared directory service

Install the `ridulian-index` Debian package separately for shared directory search. It uses its own Qdrant and checks each request against the desktop user's current file access. LOA can search an authorized folder with `loa_semantic_search_passages` and `source: "directory"`. [Directory service packages](https://github.com/cj-torres/semantic-engine/releases/tag/v0.3.1) · [Ridulian setup](https://github.com/cj-torres/ridulian#install-on-linux-mint-cinnamon)

## Index and search

After setting up a backend and embedding model, use the same `engine` path to index a document and try a named collection.

```sh
"$engine" ingest --folder /absolute/project --if-changed -- /absolute/project/notes.md
"$engine" search --folder /absolute/project --limit 5 -- "Where did we decide the sampling interval?"
"$engine" create-collection reviewed
"$engine" add-item reviewed sample "Take a reference sample before calibration."
"$engine" search --collection reviewed -- "How do I calibrate the instrument?"
```
