"""Bounded stdio input adapter for the official MCP SDK."""
import sys
import anyio

class BoundedInput:
    def __aiter__(self): return self
    async def __anext__(self):
        line=await anyio.to_thread.run_sync(lambda:sys.stdin.buffer.readline(131073),abandon_on_cancel=True)
        if not line: raise StopAsyncIteration
        if len(line)>131072 or not line.endswith(b'\n'):
            # Close this connection rather than buffering or parsing unbounded input.
            raise ValueError('MCP input frame exceeds 128 KiB')
        return line.decode('utf-8')
