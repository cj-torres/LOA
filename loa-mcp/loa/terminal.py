"""Human terminal client for the local LOA MCP server."""

import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import termios

from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ElicitRequestFormParams, ElicitResult

from .family.app import Family, tool_server
from .family.common import Failure


_WEB_APPROVAL = {
    "type": "object",
    "properties": {
        "approve": {
            "type": "boolean",
            "title": "Send this exact request once",
            "default": False,
        },
    },
    "required": ["approve"],
}


def _approval_callback(stack):
    try:
        reader = stack.enter_context(open("/dev/tty", "rb", buffering=0))
        if os.tcgetpgrp(reader.fileno()) != os.getpgrp():
            return None
        writer = stack.enter_context(open("/dev/tty", "w", encoding="utf-8"))
    except OSError:
        return None

    async def approve(_context, params):
        if (
            not isinstance(params, ElicitRequestFormParams)
            or params.requestedSchema != _WEB_APPROVAL
            or not params.message.startswith("LOA website request permission.")
        ):
            return ElicitResult(action="cancel")
        descriptor = reader.fileno()
        loop = asyncio.get_running_loop()
        response = loop.create_future()

        def read_response():
            loop.remove_reader(descriptor)
            try:
                response.set_result(os.read(descriptor, 4096))
            except OSError:
                response.set_result(b"")

        try:
            termios.tcflush(descriptor, termios.TCIFLUSH)
            writer.write(params.message + '\n\nType "Send once" to approve. Press Enter to decline: ')
            writer.flush()
            loop.add_reader(descriptor, read_response)
            async with asyncio.timeout(55):
                decision = await response
        except (OSError, termios.error, TimeoutError):
            return ElicitResult(action="cancel")
        finally:
            loop.remove_reader(descriptor)
        if decision in (b"Send once\n", b"Send once\r\n"):
            return ElicitResult(action="accept", content={"approve": True})
        return ElicitResult(action="decline")

    return approve


def _read_arguments(args):
    if args.args_file == "-":
        raw = sys.stdin.read()
    elif args.args_file is not None:
        raw = Path(args.args_file).expanduser().read_text(encoding="utf-8")
    else:
        raw = args.arguments if args.arguments is not None else "{}"

    def invalid_constant(value):
        raise ValueError(f"Invalid JSON number: {value}")

    arguments = json.loads(raw, parse_constant=invalid_constant)
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be a JSON object.")
    return arguments


def _print_json(value):
    print(json.dumps(value, ensure_ascii=True, indent=2))


async def _dispatch(args, arguments, approval):
    app = Family(args.config.expanduser())
    try:
        server = tool_server(app, compatibility=True, system_proxy=True)
        async with create_connected_server_and_client_session(server, elicitation_callback=approval) as session:
            tools = {}
            cursor = None
            while True:
                page = await session.list_tools(cursor=cursor)
                tools.update((tool.name, tool) for tool in page.tools)
                cursor = page.nextCursor
                if cursor is None:
                    break
            if args.tool_action == "list":
                for name in sorted(tools):
                    if name.startswith(args.prefix):
                        print(name)
                return 0
            if args.tool not in tools:
                print(f"Unknown tool: {args.tool!r}. Use 'loa tools list' to discover tools.", file=sys.stderr)
                return 1
            if args.tool_action == "help":
                contract = app.catalog.get(args.tool)
                if contract is None:
                    contract = tools[args.tool].model_dump(mode="json", by_alias=True, exclude_none=True)
                _print_json(contract)
                return 0
            reply = await session.call_tool(args.tool, arguments)
            if (
                reply.structuredContent is not None
                and len(reply.content) == 1
                and reply.content[0].type == "text"
            ):
                _print_json(reply.structuredContent)
            else:
                _print_json(reply.model_dump(mode="json", by_alias=True, exclude_none=True))
            return int(reply.isError)
    finally:
        app.close()


def run(args):
    try:
        calling = args.tool_action == "call"
        arguments = _read_arguments(args) if calling else None
        with ExitStack() as stack:
            approval = _approval_callback(stack) if calling else None
            return asyncio.run(_dispatch(args, arguments, approval))
    except (OSError, ValueError, Failure, McpError, ExceptionGroup) as error:
        print(f"loa: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
