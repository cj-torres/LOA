# Verify the wine tools

With the [workspace development environment](../../../README.md) active, run
the following from the `loa-mcp` directory.

```sh
python -m pytest -q tests/test_wine.py
```

The tests use temporary state. The [operating guide](guide.md) describes the
backend requirements for the corresponding live tools.
