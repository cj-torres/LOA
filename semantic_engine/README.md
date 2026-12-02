# Semantic Engine

Semantic Engine is the local indexing and retrieval library shared by Ridulian and LOA Semantic. It owns database registration, schema setup, document extraction, embedding profiles, source checks and ranked search. InferenceD computes the embeddings. Each engine command runs as an ordinary user process and exits after printing JSON.

## Run the engine

In this workspace, use `./semantic-engine` or `./loa-semantic`. Both accept the same arguments and use the same registration. A standalone Python 3.12 environment can install the package with `python -m pip install ./semantic_engine` from the workspace root. Supply the InferenceD project's `inference-client` 0.4 wheel in that environment. The normal workspace installer also stages matching tokenizer files and optional OCR helpers. For an independent installation, `--tokenizer` can point at the selected model's verified tokenizer. Document formats that need external tools use the available Poppler, Tesseract or catdoc executables.

For the standalone source, installation options and release assets, see [Semantic Engine](https://github.com/cj-torres/semantic-engine).

### Build the Ridulian service package from source

Run these commands from the LOA checkout root on Debian-compatible amd64 Linux with Python 3.12, `dpkg-deb`, `curl` and GNU tar. Use a Python environment containing the InferenceD client SDK and Hugging Face Tokenizers. The 0.3.0 release used `inference-client==0.4.0` and `tokenizers==0.23.2`. InferenceD supplies the SDK wheel. When building against a sibling InferenceD source checkout, install its compatible SDK with `python -m pip install ../inferenced/packages/inference-client 'tokenizers==0.23.2'`.

The builder reads its native assets from the ignored `.runtime` directory. Fetch the two pinned inputs and verify them before packaging. [Qdrant release](https://github.com/qdrant/qdrant/releases/tag/v1.16.3) · [Harrier tokenizer and SHA-256](https://huggingface.co/microsoft/harrier-oss-v1-0.6b/blob/f9b9dc8d367d443f2479d27aa5d8d2850c0774ee/tokenizer.json)

```sh
set -e
mkdir -p .runtime/bin .runtime/models/harrier-0.6b
curl -fL -o .runtime/qdrant.tar.gz https://github.com/qdrant/qdrant/releases/download/v1.16.3/qdrant-x86_64-unknown-linux-gnu.tar.gz
echo '62e42e3e0fffd609365363be85b63ec27b215b8e7ac9929cf5736c49af0416ec  .runtime/qdrant.tar.gz' | sha256sum -c -
tar -xzf .runtime/qdrant.tar.gz -C .runtime/bin qdrant
curl -fL -o .runtime/models/harrier-0.6b/tokenizer.json https://huggingface.co/microsoft/harrier-oss-v1-0.6b/resolve/f9b9dc8d367d443f2479d27aa5d8d2850c0774ee/tokenizer.json
echo 'def76fb086971c7867b829c23a26261e38d9d74e02139253b38aeb9df8b4b50a  .runtime/models/harrier-0.6b/tokenizer.json' | sha256sum -c -
python semantic_engine/system/build_package.py --qdrant .runtime/bin/qdrant \
  --site-packages "$(python -c 'import sysconfig; print(sysconfig.get_path("platlib"))')"
dpkg-deb --info semantic_engine/dist/ridulian-index_0.3.0_amd64.deb
```

## Desktop storage

| Application | Default database location | Who can use it |
| --- | --- | --- |
| Sapho | `~/.local/share/semantic-engine/qdrant` or `$XDG_DATA_HOME/semantic-engine/qdrant` | The desktop account that created it |
| Ridulian in Files | `/var/lib/ridulian` | The service owns the database. Linux directory and file permissions govern individual search results. |

Sapho's Linux installer provisions personal storage. To select a private directory manually, use the command below. Omit `--data-dir` to accept the default. Setup generates credentials, starts the bundled Qdrant on loopback with TLS and creates its collections. Subsequent engine calls restart it on demand after logout or reboot. A standalone wheel also needs a Qdrant 1.16+ executable and OpenSSL. Repeating setup preserves the registered database. An existing SQLite or external registration stays selected until an explicit migration.

```sh
semantic-engine setup-personal --data-dir "$HOME/Documents/Sapho index"
```

Ridulian's Debian installer creates the service account, private key and protected data directory. The Debian configuration question `ridulian-index/data-directory` selects another system location at first install. For unattended installs, preseed an absolute path such as `/srv/ridulian` under an existing administrator-owned parent. Reserve the directory for this service. Data survives package removal and upgrades. Configure this path before indexing. Changing a populated database's location requires an offline move.

Ridulian opens at the user's home folder. **Index this folder** indexes supported files within its discovery limits. Select another directory to create its own index. A search checks the selected table and any accessible ancestor tables for files in the selected subtree. Moving or replacing a directory changes its table identity. Index the new location to make it searchable.

The service authenticates each client through its Unix socket. A worker running with that client's UID, GID and supplementary groups opens the source file and checks its current contents. Read and traversal permissions on the selected directory and the path beneath it apply alongside the file's own permissions and POSIX ACLs. Revocation takes effect on the next query. Previously delivered text may still be in an application or a user's clipboard.

```sh
/usr/lib/ridulian-index/semantic-engine directory-status --folder "$HOME/Documents"
/usr/lib/ridulian-index/semantic-engine directory-search --folder "$HOME/Documents" -- "spring planting"
```

## Register other storage

An existing registration at `~/.config/loa-workspace/semantic.ini` (or under `$XDG_CONFIG_HOME`) works with both launchers. Each command accepts an alternate registration file via `--config FILE` before the subcommand.

To register a private SQLite database for documents and named collections, run

```sh
semantic-engine register-db /absolute/path/to/semantic.sqlite3
semantic-engine status
```

To store document text and vectors in a local Qdrant 1.16 or newer instance, run

```sh
semantic-engine register-qdrant --url http://127.0.0.1:6333 --namespace research
semantic-engine status
```

Use a fresh engine namespace and supply `--api-key-file /absolute/private/path` when the server requires a key. The engine provisions its own Qdrant collections and excludes the configured key file from ingestion and search, including previously indexed copies of its current contents. Each document and its passage vectors share a single revision with a 16 MiB encoded size limit. A Qdrant-only registration needs no SQLite file. `status` identifies the active document backend and the separately registered named-collection backend.

Fresh Qdrant registrations serve both document search and named collections. Existing registrations that include a SQLite database retain that collection backend until you explicitly migrate. `register-db` can record a SQLite file alongside Qdrant. Its explicit `--use-for-documents` and `--use-for-collections` flags allow each workflow to select that file.

## Migrate Sapho and other named collections

Use the registration containing Sapho’s accepted thoughts. By default the engine reads `~/.config/loa-workspace/semantic.ini`. If you selected a custom registration in Sapho, put `--config /absolute/path/to/semantic.ini` before each command. The input is the engine's registered semantic SQLite index. Sapho reconciles locally accepted notes with the selected collection when it opens the library. Sapho's capture and review database (`pkas.db`) belongs to the application.

Close older Sapho and LOA clients before switching. To migrate existing SQLite named collections to the desktop user's private Qdrant, run the command below. The installer creates its own credentials. Supply `--data-dir PATH` here to choose storage on the first run.

```sh
semantic-engine setup-personal --migrate-collections
```

For a separately administered Qdrant, use a key with collection-management access to the selected namespace.

```sh
semantic-engine migrate-collections --url http://127.0.0.1:6333 --namespace desktop --api-key-file /path/to/authorized.key
semantic-engine status
semantic-engine show-collection pkas-accepted-v1
```

If Qdrant is already registered, `semantic-engine migrate-collections` reuses its namespace and credentials. The command copies **all named collections** in that registration, including empty ones. It verifies collection identities, revisions, model and tokenizer bindings, item IDs, text, tags, metadata, and vectors before switching. Existing vectors are transferred directly, so migration can run while InferenceD is offline. The receipt reports the verified collection and item counts. A conflicting destination leaves the source selected. Run against the same destination to resume an interrupted transfer.

After switching, start Sapho with the updated engine. Set `PKAS_SEMANTIC_ENGINE` to the absolute engine executable if you use the extracted bundle. The 0.2.0 registration records the retained SQLite path separately so older engines cannot continue writing named items to that file through the migrated registration. A collection migration preserves the SQLite source and the active document backend. To populate Ridulian’s system directory indexes from an earlier personal index, choose **Index this folder** on the original directories. To reopen a saved SQLite collection index, use `register-db --use-for-collections`. New Qdrant edits exist only on the Qdrant side.

## What the engine stores and queries

Qdrant registration creates a registry collection for the chosen namespace. The first ingestion under an embedding profile creates a separate collection for that profile. A document occupies one point containing its path, digest, tags, passage text and one vector per passage. Updating the point replaces its passages together. Vectors from different model profiles stay in separate collections.

For a folder search, the engine embeds the question through InferenceD and asks Qdrant for candidate documents filtered by the selected folder and tags. It then checks the current file, ranks individual passages and returns their text and source locators. Looking up an already indexed folder does not require walking the directory tree again.

For named collections, each reviewed thought has an item ID, text, tags, metadata and a vector in the collection’s bound model space. Qdrant filters tags and scores vectors. A versioned list of item IDs determines which notes belong to the visible collection. A write publishes its new list only after the note data is stored. The engine’s 16 MiB request limit applies to the list of IDs and point references. An abrupt process or connection failure while staging a write can leave unreachable points in Qdrant. They are excluded from client searches.

The migration follows Qdrant’s native vector-transfer approach. It also carries the application’s collection IDs, tokenizer bindings and revisions so Sapho can continue reconciling its accepted notes by ID. [Qdrant migration project](https://github.com/qdrant/migration)

## Index and search

```sh
semantic-engine ingest --folder /absolute/project --if-changed -- /absolute/project/notes.md
semantic-engine search --folder /absolute/project --limit 5 -- "Where did we decide the sampling interval?"
semantic-engine create-collection reviewed
semantic-engine add-item reviewed sample "Take a reference sample before calibration."
semantic-engine search --collection reviewed -- "How do I calibrate the instrument?"
```

Folder-scoped retrieval checks current source bytes before returning passages. The private document CLI uses this registration. Ridulian uses the system directory commands described above. LOA's MCP adapter passes the workspace authorization callbacks into the entry point for `loa_semantic_ingest_document` and `loa_semantic_search_passages`. Operators own database registration and backend selection.
