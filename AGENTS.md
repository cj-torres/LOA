# Working on LOA

## Source and installation

Make source changes in this project directory and run the relevant checks here. Install verified releases to a separate installation directory. Treat installed releases as deployment outputs and make fixes in the project source before reinstalling.

Use the ordinary-user `install.py` at the project root to release both components. Its default prefix is `~/.local/share/loa-workspace`, which holds versioned releases and a stable `current` symlink. Follow the [MCP contributor instructions](loa-mcp/AGENTS.md) for testing and installed verification.

## Directory guides

Before editing, read `README_FIRST.md` at the project root and in each affected directory and its ancestors. If a guide is missing, orient from the existing documentation and code.

After editing, create or refresh the guides for the root, affected paths, and every new project directory. Explain what each directory owns and how it fits into the project. Keep these guides and any edits to them out of commits.
