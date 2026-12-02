# Verify the family tools

With the [workspace development environment](../../../README.md) active, run
the following from the `loa-mcp` directory.

```sh
python -m pytest -q tests/test_family.py tests/test_family_search.py tests/test_semantic_mcp.py tests/test_terminal.py
```

The tests use temporary state. The [operating guide](guide.md) describes the
backend requirements for the corresponding live tools.
