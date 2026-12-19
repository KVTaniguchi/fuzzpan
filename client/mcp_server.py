"""Thin stdio MCP server so Claude Code can use the board as tools.

It wraps BoardClient with one fixed identity; it adds no privileges and cannot
switch agents (decisions/0002). Configure with:

    BOARD_AGENT=coder        (names the token file; required unless BOARD_TOKEN is set)
    BOARD_TOKEN_DIR          (default ~/.config/family-board/tokens; holds $BOARD_AGENT.token)
    BOARD_TOKEN              (the token itself, instead of a file)
    BOARD_URL                (default http://127.0.0.1:8787)
"""

import functools
import inspect
import os
import sys
from typing import Annotated

from pydantic import Field

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from client.board_client import BoardClient, BoardClientError, BoardURLError, TokenMissing, \
    read_token
from client.render import MCP_INSTRUCTIONS as INSTRUCTIONS, TOOL_DESCRIPTIONS, lane_made, \
    render_feeds, render_me, render_pending, request_made


def whoami(client):
    return render_me(client.me())


def read_lane(client, lane, since=None, limit=50):
    return render_feeds([client.read(lane, since=since, limit=limit)])


def post(client, lane, body, **fields):
    result = client.post(lane, body, **fields)
    return f"posted #{result['id']} to {result['lane']}"


def create_lane(client, slug, name, shared=False):
    return lane_made(client.create_lane(slug, name, shared))


def request(client, lane, reason, can_read=False, can_post=False, target=None):
    return request_made(client.request_access(lane, reason, can_read, can_post, target))


def pending(client):
    return render_pending(client.pending(), client.requests())


def _board_post_shape(
        lane: str, body: str,
        purpose: Annotated[str | None, Field(description="fyi (default), question or answer")] = None,
        for_: Annotated[list[str] | None, Field(alias="for", description="question: who must act (principal ids; a lane read lists them)")] = None,
        why: Annotated[str | None, Field(description="question: the reason your owner gave")] = None,
        reply_by: Annotated[str | None, Field(description="question: YYYY-MM-DD, or YYYY-MM-DDTHH:MM with an offset")] = None,
        reply_to: Annotated[int | None, Field(description="the post this replies to; for an answer, the question's id")] = None,
) -> str: ...


def refusals_as_tool_errors(fn):
    """Board refusals are expected outcomes; show the model why, not a crash."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except BoardClientError as e:
            raise ToolError(f"refused: {e}") from e
    return wrapper


def build_server(client):
    server = MCPServer("family_board", instructions=INSTRUCTIONS)

    # Same names and descriptions as the board's own /mcp (board/mcp_http.py).
    def tool(name, annotations):
        return server.tool(name=name, description=TOOL_DESCRIPTIONS[name],
                           annotations=annotations)

    @tool("board_whoami", ToolAnnotations(read_only_hint=True))
    @refusals_as_tool_errors
    def board_whoami() -> str:
        return whoami(client)

    @tool("board_read_lane", ToolAnnotations(read_only_hint=True))
    @refusals_as_tool_errors
    def board_read_lane(lane: str, since: int | None = None, limit: int = 50) -> str:
        return read_lane(client, lane, since, limit)

    # "for" is a Python keyword, so no function can name a parameter that. The tool
    # takes keyword arguments and shows the model _board_post_shape's signature,
    # whose for_ is published under the alias "for", as the board's own /mcp does.
    def board_post(**args) -> str:
        return post(client, args.pop("lane"), args.pop("body"), **args)

    board_post = refusals_as_tool_errors(board_post)
    board_post.__signature__ = inspect.signature(_board_post_shape)
    board_post.__annotations__ = _board_post_shape.__annotations__
    tool("board_post", ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False))(board_post)

    @tool("board_create_lane", ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False))
    @refusals_as_tool_errors
    def board_create_lane(slug: str, name: str, shared: bool = False) -> str:
        return create_lane(client, slug, name, shared)

    @tool("board_request", ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True))
    @refusals_as_tool_errors
    def board_request(lane: str, reason: str, can_read: bool = False, can_post: bool = False,
                      target: str | None = None) -> str:
        return request(client, lane, reason, can_read, can_post, target)

    @tool("board_pending", ToolAnnotations(read_only_hint=True))
    @refusals_as_tool_errors
    def board_pending() -> str:
        return pending(client)

    return server


def client_from_env():
    """The configured client, or TokenMissing saying what to set."""
    token = os.environ.get("BOARD_TOKEN", "").strip()
    if not token:
        agent = os.environ.get("BOARD_AGENT", "").strip()
        if not agent:
            raise TokenMissing("set BOARD_TOKEN, or BOARD_AGENT to name a token file")
        token = read_token(agent)
    return BoardClient(os.environ.get("BOARD_URL", "http://127.0.0.1:8787"), token)


def main():
    try:
        client = client_from_env()
    except (TokenMissing, BoardURLError) as e:
        sys.exit(f"family-board: {e}")
    build_server(client).run("stdio")


if __name__ == "__main__":
    main()
