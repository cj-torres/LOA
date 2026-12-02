# LOA MCP

This package implements the STDIO server and terminal interface for the LOA desktop. MCP clients discover schemas through the server, call tools against named workspace locations and receive operation IDs for work that outlives a request. The file, service and desktop adapters use Linux interfaces. Model execution calls InferenceD directly. Document and collection tools use the Semantic Engine included by the full workspace installer.

Use the [workspace installation instructions](../README.md) to install as your desktop user. The installer prints the executable and arguments to register with your MCP client. For a smaller tool list, start the server using a profile from the [family operating guide](docs/family/guide.md).

| Resource | Contents |
| --- | --- |
| [Tool reference](docs/family/tools.md) | Tool names, argument examples and result handling |
| [Workspace security](docs/workspace-security.md) | Named locations, execution and recovery |
| [Web](docs/web/guide.md) and [Wine](docs/wine/guide.md) | HTTP approval, downloads, and managed Wine applications |
| [Semantic Engine](https://github.com/cj-torres/semantic-engine) | Storage registration, ingestion and ranked retrieval |
| [InferenceD](https://github.com/cj-torres/inferenced) | Model registration, local execution and client SDK |
| [Contributor guide](AGENTS.md) | Code, fixtures and release verification |
