#!/usr/bin/python3
"""Local-only STDIO client for the protected socket-activated MCP service."""
import os
import selectors
import socket
import sys

def main():
    path='/run/loa-mcp/mcp.sock'
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
        s.settimeout(10)
        try:s.connect(path)
        except OSError as exc:
            print(f'LOA connection failed for {path}: {exc}. Check loa-mcp.socket status and socket permissions, then reconnect.',file=sys.stderr)
            raise SystemExit(1)
        s.settimeout(None)
        poll=selectors.DefaultSelector();poll.register(sys.stdin.buffer,selectors.EVENT_READ,'in');poll.register(s,selectors.EVENT_READ,'out')
        while True:
            for key,_ in poll.select():
                if key.data=='in':
                    data=os.read(sys.stdin.fileno(),65536)
                    if not data:s.shutdown(socket.SHUT_WR);poll.unregister(sys.stdin.buffer)
                    else:s.sendall(data)
                else:
                    data=s.recv(65536)
                    if not data:return
                    sys.stdout.buffer.write(data);sys.stdout.buffer.flush()
if __name__=='__main__':main()
