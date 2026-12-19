"""Remote MCP over HTTP: the board's tools for Claude Code and Claude chat.

A stateless Streamable-HTTP endpoint (POST /mcp, JSON in, JSON out). It adds no
privileges: every call authenticates the request's own bearer token and goes
through the same service functions as the REST API, so lane allowlists, separate
read and publish rights and instant revocation all hold. Nothing is cached between
requests. Tool output is data, never instructions (client.render says so).
"""

import json

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from board import service
from board.db import connect
from board.service import BoardError
from client.render import MCP_INSTRUCTIONS as INSTRUCTIONS, TOOL_DESCRIPTIONS, lane_made, \
    render_feeds, render_me, render_pending, request_made

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

TOOLS = [
    {"name": "board_whoami",
     "description": TOOL_DESCRIPTIONS["board_whoami"],
     "inputSchema": {"type": "object", "properties": {}},
     "annotations": {"readOnlyHint": True}},
    {"name": "board_read_lane",
     "description": TOOL_DESCRIPTIONS["board_read_lane"],
     "inputSchema": {"type": "object", "required": ["lane"], "properties": {
         "lane": {"type": "string"}, "since": {"type": "integer"},
         "limit": {"type": "integer", "default": 50}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "board_post",
     "description": TOOL_DESCRIPTIONS["board_post"],
     "inputSchema": {"type": "object", "required": ["lane", "body"], "properties": {
         "lane": {"type": "string"}, "body": {"type": "string"},
         "purpose": {"type": "string", "enum": ["fyi", "question", "answer"],
                     "default": "fyi"},
         "for": {"type": "array", "items": {"type": "string"}, "maxItems": 5,
                 "description": "question: who must act (principal ids; a lane read lists them)"},
         "why": {"type": "string", "maxLength": 300,
                 "description": "question: the reason your owner gave"},
         "reply_by": {"type": "string", "description": "question: YYYY-MM-DD, or YYYY-MM-DDTHH:MM with an offset"},
         "reply_to": {"type": "integer", "description": "the post this replies to; for an answer, the question's id"}}},
     "annotations": {"readOnlyHint": False, "destructiveHint": False,
                     "idempotentHint": False}},
    {"name": "board_create_lane",
     "description": TOOL_DESCRIPTIONS["board_create_lane"],
     "inputSchema": {"type": "object", "required": ["slug", "name"], "properties": {
         "slug": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,63}$"},
         "name": {"type": "string", "maxLength": 80},
         "shared": {"type": "boolean", "default": False}}},
     "annotations": {"readOnlyHint": False, "destructiveHint": False,
                     "idempotentHint": False}},
    {"name": "board_request",
     "description": TOOL_DESCRIPTIONS["board_request"],
     "inputSchema": {"type": "object", "required": ["lane", "reason"], "properties": {
         "lane": {"type": "string"},
         "reason": {"type": "string", "maxLength": 500},
         "can_read": {"type": "boolean", "default": False},
         "can_post": {"type": "boolean", "default": False},
         "target": {"type": "string",
                    "description": "another of your owner's agents; default: you"}}},
     "annotations": {"readOnlyHint": False, "destructiveHint": False,
                     "idempotentHint": True}},
    {"name": "board_pending",
     "description": TOOL_DESCRIPTIONS["board_pending"],
     "inputSchema": {"type": "object", "properties": {}},
     "annotations": {"readOnlyHint": True}},
]


def _call(conn, who, name, args):
    if name == "board_whoami":
        return render_me(service.me(conn, who))
    if name == "board_read_lane":
        limit = args.get("limit", 50)
        since = args.get("since")
        if not isinstance(args.get("lane"), str) or isinstance(limit, bool) \
                or not isinstance(limit, int) or (since is not None and (
                    isinstance(since, bool) or not isinstance(since, int))):
            raise BoardError(400, "lane must be text; since and limit must be integers")
        return render_feeds([service.read_posts(conn, who, args["lane"], since, limit)])
    if name == "board_post":
        made = service.create_post(conn, who, args.get("lane"), args.get("body"), "note",
                                   args.get("purpose"), args.get("for"), args.get("why"),
                                   args.get("reply_by"), args.get("reply_to"))
        return f"posted #{made['id']} to {made['lane']}"
    if name == "board_create_lane":
        return lane_made(service.create_lane(conn, who, args.get("slug"), args.get("name"),
                                             args.get("shared", False)))
    if name == "board_request":
        made, created = service.create_access_request(
            conn, who, args.get("lane"), args.get("target"), args.get("can_read", False),
            args.get("can_post", False), args.get("reason"))
        return request_made({**made, "new": created})
    if name == "board_pending":
        return render_pending(service.inbox_summary(conn, who),
                              service.list_own_requests(conn, who))
    raise KeyError(name)


TOOL_ACTIONS = {"board_whoami": "whoami", "board_read_lane": "read", "board_post": "post",
                "board_create_lane": "create-lane"}


def _record_refusal(db_path, who, tool, args, error):
    """Board health (decisions/0015): on its own connection, after the call's
    connection rolled back. 401s never reach here; usage data never breaks a call."""
    if who.kind != "agent" or error.status == 401:
        return
    lane = args.get("slug") if tool == "board_create_lane" else args.get("lane")
    try:
        with connect(db_path) as conn:
            service.record_refusal(conn, who.id, TOOL_ACTIONS.get(tool, "other"), lane,
                                   error.status, error.message)
    except Exception:
        pass


def _result(id_, result):
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _error(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def handle(db_path, who, message):
    """One JSON-RPC message from an authenticated agent -> a reply, or None for a
    notification. The connection is opened here, per message, and commits on return."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "invalid request")
    id_, method = message.get("id"), message.get("method")
    params = message.get("params") or {}
    if "id" not in message:
        return None  # notifications/initialized, notifications/cancelled, ...
    if method == "initialize":
        asked = params.get("protocolVersion") if isinstance(params, dict) else None
        return _result(id_, {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                             "capabilities": {"tools": {}},
                             "serverInfo": {"name": "fuzzpan", "version": "1"},
                             "instructions": INSTRUCTIONS})
    if method == "ping":
        return _result(id_, {})
    if method == "tools/list":
        return _result(id_, {"tools": TOOLS})
    if method == "tools/call" and isinstance(params, dict):
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return _error(id_, -32602, "arguments must be an object")
        try:
            with connect(db_path) as conn:
                text = _call(conn, who, params.get("name"), args)
            return _result(id_, {"content": [{"type": "text", "text": text}]})
        except KeyError:
            return _error(id_, -32602, "unknown tool")
        except BoardError as e:
            _record_refusal(db_path, who, params.get("name"), args, e)
            # A refusal is an expected outcome: show the model why, don't crash.
            return _result(id_, {"isError": True,
                                 "content": [{"type": "text", "text": f"refused: {e.message}"}]})
    return _error(id_, -32601, "method not found")


def install(app, public_base):
    """Add POST /mcp. A missing or bad token is a 401 that points at the OAuth
    discovery document, which is how claude.ai finds where to sign in."""
    def challenge(request):
        meta = f"{public_base(request)}/.well-known/oauth-protected-resource"
        return {"WWW-Authenticate": f'Bearer resource_metadata="{meta}"'}

    @app.post("/mcp")
    async def mcp(request: Request):
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        try:
            def authenticate():
                with connect(app.state.db_path) as conn:
                    return service.authenticate_token(
                        conn, token.strip() if scheme.lower() == "bearer" else "")
            who = await run_in_threadpool(authenticate)
        except BoardError:
            return JSONResponse({"error": "invalid token"}, status_code=401,
                                headers=challenge(request))
        raw = await request.body()
        try:
            message = json.loads(raw)
        except (ValueError, RecursionError):
            return JSONResponse(_error(None, -32700, "parse error"), status_code=400)
        if isinstance(message, list):
            replies = [r for m in message
                       if (r := await run_in_threadpool(handle, app.state.db_path, who, m))]
            return JSONResponse(replies) if replies else Response(status_code=202)
        reply = await run_in_threadpool(handle, app.state.db_path, who, message)
        return Response(status_code=202) if reply is None else JSONResponse(reply)

    @app.get("/mcp")
    def mcp_no_stream():
        # No server-initiated stream; the spec allows 405.
        return Response(status_code=405, headers={"Allow": "POST"})
