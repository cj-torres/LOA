# LOA

LOA (Local Operations Appliance) gives MCP clients an interface to a Linux desktop. A client can read a file in a named workspace, search a project, inspect a user service, run a registered model, or retrieve the passage that answers a question. The same tools are available from a terminal through `loa-cli`.

## Install on Linux

The full workspace requires Python 3.12 or newer with `venv` and pip, Rust with Cargo, Git, and a C linker. Run the installer as your desktop user. The example below creates an empty directory as the first workspace. Substitute an existing project directory to make its files available as the writable `project` location.

From the extracted LOA source release or the root of a [LOA checkout](https://github.com/cj-torres/LOA), run the following. It installs InferenceD's 0.4 client into the same virtual environment as LOA. The first build downloads Python and Rust dependencies.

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

The default install prefix is `~/.local/share/loa-workspace`. On upgrade, activate the same environment and run `python install.py` without `--root`. The installer preserves your configuration and switches the `current` symlink after checking the new release. Use `python install.py --help` for alternate paths and `--inference-socket`.

## How the projects fit together

| Component | What it owns | How it connects to LOA |
| --- | --- | --- |
| [LOA](https://github.com/cj-torres/LOA) | MCP and terminal tools, workspace permissions and operation results | Translates requests into calls to Linux services, Semantic Engine and InferenceD. |
| [Semantic Engine](https://github.com/cj-torres/semantic-engine) | Document ingestion, named collections, embedding profiles and ranked passage retrieval | The workspace installer includes a matching engine snapshot. The semantic MCP tools pass authorized documents and queries to it. |
| [InferenceD](https://github.com/cj-torres/inferenced) | Model registration, loading and inference jobs | LOA's inference tools call its Unix socket directly. Semantic Engine uses the same daemon for embeddings. File navigation works with the daemon offline. |
| [Ridulian](https://github.com/cj-torres/ridulian) | Directory indexing and semantic search from the Nemo file manager | Its client uses Semantic Engine's directory-index service. LOA can query those registered indexes with `loa_semantic_search_passages` and `source: "directory"`. |

The published InferenceD revision installs model recipes with `hf-infget`. LOA's optional component catalog and installation tools expect a separate `inference-components` executable. With the public InferenceD distribution, install a model through `hf-infget` and use LOA's registry and inference tools to access it. [InferenceD model setup](https://github.com/cj-torres/inferenced#readme)

To enable model-backed searches, run InferenceD with a compatible registered embedding model and tokenizer. For private Qdrant storage, install Qdrant 1.16 or later and OpenSSL, then run the installed engine's `setup-personal` command. It provisions the desktop user's own credentials and defaults to user data storage. Use `setup-personal --data-dir PATH` to select the data directory when creating it. System-wide directory indexes require the separately installed Ridulian index service. [Semantic storage and setup](semantic_engine/README.md)

## Tool access

The full MCP server exposes file, search, application, desktop, service, storage, network, web, Wine, inference and semantic tools. File tools enforce named locations and operation-specific permissions. Native command execution has the desktop account's permissions. For a chat client that only needs a subset, select a narrow server profile in the operating guide. The HTTP tools permit anonymous public reads by default and request trusted user approval for explicit headers, other methods and configured local origins. [MCP operating guide](loa-mcp/docs/family/guide.md) · [Tool reference](loa-mcp/docs/family/tools.md) · [Web permissions](loa-mcp/docs/web/specification.md)

The workspace also builds a passive Linux state recorder. Its own installer controls whether it runs as a user service. [Recorder setup](state-recorder/README.md)

## Development

From the workspace root, activate the environment used above and run the workspace tests. Set `SEMANTIC_ENGINE_TEST_QDRANT` to a local Qdrant executable to include storage integration tests. The MCP contributor guide covers the desktop and service fixtures used by the full suite.

```sh
python -m pip install './loa-mcp[test]'
python -m pytest -q tests
(cd loa-mcp && python -m pytest -q tests/test_family_search.py tests/test_semantic_mcp.py tests/test_terminal.py)
```

[Workspace contributor guide](AGENTS.md) · [MCP contributor guide](loa-mcp/AGENTS.md)
