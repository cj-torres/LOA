# LOA

LOA (Local Operations Appliance) gives MCP clients access to a Linux desktop. Clients can work with files in configured locations, inspect services, run registered models, and search documents by meaning. Use `loa-cli` to call the same tools from a terminal.

## Install on Linux

The full workspace requires Python 3.12 or newer with `venv` and pip, Rust with Cargo, Git, and a C linker. Run the installer as your desktop user. The example below creates an empty directory as the first workspace. Substitute an existing project directory to make its files available as the writable `project` location.

Run these commands from the root of the LOA checkout or extracted source release. The first build downloads Python and Rust dependencies.

```sh
python3 -m venv "$HOME/.local/share/loa-venv"
. "$HOME/.local/share/loa-venv/bin/activate"
python -m pip install 'inference-client @ git+https://github.com/cj-torres/inferenced.git@674575226104185f53ca8f9e31e6e844fc70f8e8#subdirectory=packages/inference-client' ./loa-mcp ./semantic_engine
mkdir -p "$HOME/LOA-workspace"
python install.py --root "project=$HOME/LOA-workspace"
```

Copy the printed `command` and `args` into your MCP client's STDIO server configuration and reconnect. To verify the installation from a terminal, list the file tools and ask LOA to list the workspace directory.

```sh
loa="$HOME/.local/share/loa-workspace/current/loa-cli"
"$loa" tools list loa_files_
"$loa" tools call loa_files_list '{"location":"project","path":"."}'
```

The default install prefix is `~/.local/share/loa-workspace`. On upgrade, activate the same environment and run `python install.py` without `--root`. The installer preserves your configuration and switches the `current` symlink after checking the new release. Use `python install.py --help` for alternate paths and `--inference-socket`. If you pass a custom `--config FILE` to the installer, pass the same path after `loa-cli tools --config`.

## How the projects fit together

| Component | What it owns | How it connects to LOA |
| --- | --- | --- |
| [LOA](https://github.com/cj-torres/LOA) | MCP and terminal tools, workspace permissions and operation results | Translates requests into calls to Linux services, Semantic Engine and InferenceD. |
| [Semantic Engine](https://github.com/cj-torres/semantic-engine) | Document ingestion, named collections, embedding profiles and ranked passage retrieval | The workspace installer includes Semantic Engine 0.3.1. The semantic MCP tools pass authorized documents and queries to it. |
| [InferenceD](https://github.com/cj-torres/inferenced) | Model registration, loading and inference jobs | LOA's inference tools call its Unix socket directly. Semantic Engine uses the same daemon for embeddings. File navigation works with the daemon offline. |
| [Ridulian](https://github.com/cj-torres/ridulian) | Directory indexing and semantic search from the Nemo file manager | Its client uses Semantic Engine's directory-index service. LOA can query those registered indexes with `loa_semantic_search_passages` and `source: "directory"`. |

LOA's optional component catalog and installation tools look for the `inference-components` executable. The public InferenceD release supplies `hf-infget` for installing models. LOA's registry and inference tools can then use those models.

### Enable semantic search

Start InferenceD and register the CPU BGE-small model. For a source build, run `hf-infget install bge-small --wheelhouse PATH` with the path to the recipe wheels. Semantic Engine verifies the tokenizer in the Hugging Face cache used by the downloader. For a custom cache, set `HF_HUB_CACHE` in the MCP server environment or pass `--tokenizer /absolute/path/to/tokenizer.json` when setting up storage. [InferenceD model setup](https://github.com/cj-torres/inferenced/blob/main/docs/catalog.md#use-the-shortcuts)

With Qdrant 1.16 or later and OpenSSL installed, initialize personal storage for the desktop account. Add `--data-dir PATH` to select its location on first use.

```sh
engine="$HOME/.local/share/loa-workspace/current/semantic/semantic-engine"
"$engine" setup-personal --model bge-small-en-v1.5
```

Use `loa_semantic_ingest_document` on a file in the authorized workspace, then call `loa_semantic_search_passages` with the location and your query. Shared folder indexes use the separate Ridulian index service. [Semantic storage and setup](semantic_engine/README.md) · [First indexed file](https://github.com/cj-torres/semantic-engine/blob/v0.3.1/README.md#search-your-first-file)

### Updating Semantic Engine

The full workspace runs its bundled engine. Install a newer LOA release to update that copy. For an MCP deployment that follows Semantic Engine independently, install LOA's MCP server by itself in a separate prefix. Its semantic adapter will load the engine installed in the selected virtual environment. With the dependencies above installed and the environment active, run this command from the LOA checkout.

```sh
python loa-mcp/deploy/install_workspace.py --prefix "$HOME/.local/share/loa-mcp"
```

That command reuses your existing LOA workspace configuration. On a fresh installation, also supply `--root "project=$HOME/LOA-workspace"` for an existing directory. Register the new STDIO command it prints. For later updates, activate that environment, install the downloaded wheel with `python -m pip install --upgrade /path/to/semantic_engine-VERSION-py3-none-any.whl`, and reconnect your MCP client. [Semantic Engine releases](https://github.com/cj-torres/semantic-engine/releases)

## Tool access

File tools use named locations and check permissions for each operation. Start with `loa_core_capabilities` to see available modules and `loa_core_help` for an individual tool. Native command execution has the desktop account's permissions. For a chat client that only needs a subset, select a narrow server profile in the operating guide. The HTTP tools permit anonymous public reads by default and request trusted user approval for explicit headers, other methods and configured local origins. [MCP operating guide](loa-mcp/docs/family/guide.md) · [Tool reference](loa-mcp/docs/family/tools.md) · [Web permissions](loa-mcp/docs/web/specification.md)

The workspace also builds a passive Linux state recorder. Its installer adds a settings window to the applications menu where you can choose a recording file or folder, storage limit and sampling interval. [Recorder setup](state-recorder/README.md)

## Development

From the workspace root, activate the environment used above and run the workspace tests. Set `SEMANTIC_ENGINE_TEST_QDRANT` to a local Qdrant executable to include storage integration tests. The MCP contributor guide covers the desktop and service fixtures used by the full suite.

```sh
python -m pip install './loa-mcp[test]'
python -m pytest -q tests
(cd loa-mcp && python -m pytest -q tests/test_family_search.py tests/test_semantic_mcp.py tests/test_terminal.py)
```

For the live model tests, set `INFERENCE_SOCKET` to a disposable InferenceD service. Without that setting, the tests use the desktop user’s default socket. The legacy Qdrant test reads its binary and embedding assets from `LOA_TEST_VENDOR`.

[Workspace contributor guide](AGENTS.md) · [MCP contributor guide](loa-mcp/AGENTS.md)
