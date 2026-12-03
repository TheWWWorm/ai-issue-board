"""Stdio MCP client for a shared board with a second address for the same host."""
import argparse
import http.client
import json
import os
import sys
from contextlib import closing
from urllib.parse import urlsplit

from .client import access_token
from .mcp import error, result


def endpoint(value):
    try:
        url = urlsplit(value)
        url.port
        if (url.scheme in ("http", "https") and url.hostname and url.path == "/mcp"
                and url.username is None and not url.fragment):
            return url
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected an http(s) URL ending in /mcp, optionally with ?worker=HANDLE")


def relay(message, addresses, headers):
    body = json.dumps(message).encode("utf-8")
    attempted = []
    for address in addresses:
        host = f"{address.scheme}://{address.netloc}"
        attempted.append(host)
        connection_type = (http.client.HTTPSConnection if address.scheme == "https"
                           else http.client.HTTPConnection)
        with closing(connection_type(address.hostname, address.port, timeout=5)) as connection:
            try:
                connection.connect()
            except OSError:
                continue
            try:
                connection.sock.settimeout(65)  # MCP wait tools can wait up to 55 seconds.
                path = address.path + ("?" + address.query if address.query else "")
                connection.request("POST", path, body=body, headers=headers)
                with connection.getresponse() as response:
                    if response.status == 200:
                        reply = json.load(response)
                        if (isinstance(reply, dict) and reply.get("jsonrpc") == "2.0"
                                and reply.get("id") == message.get("id")
                                and ("result" in reply or "error" in reply)):
                            return reply
                    detail = f"HTTP {response.status}" if response.status != 200 else "invalid MCP response"
            except (OSError, http.client.HTTPException, ValueError):
                detail = "connection lost or invalid response"
            return failed(message, f"MCP request to {host} failed ({detail}). "
                          "For writes, check the board before retrying.")
    return failed(message, f"Cannot reach AI Issue Board at {', '.join(attempted)}. "
                  "Keep a local record of pending updates until the host is reachable.")


def failed(message, detail):
    if message.get("method") == "tools/call":
        return result(message["id"], {"isError": True, "content": [{"type": "text", "text": detail}]})
    return error(message["id"], -32000, detail)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", type=endpoint)
    parser.add_argument("--backup", type=endpoint, help="alternate MCP URL of the same workspace")
    args = parser.parse_args()
    if args.backup and (args.url.scheme, args.url.query) != (args.backup.scheme, args.backup.query):
        parser.error("--backup must use the same scheme and query as the primary URL")
    addresses = [args.url, args.backup] if args.backup else [args.url]
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    token = access_token(os.environ.get("BOARD_TOKEN"))
    if token:
        headers["Authorization"] = "Bearer " + token
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line)
        except ValueError:
            reply = error(None, -32700, "Parse error")
        else:
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                reply = error(None, -32600, "Invalid request")
            elif "id" not in message:
                continue  # The host has no session state and ignores notifications.
            else:
                reply = relay(message, addresses, headers)
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
