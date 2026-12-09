#!/usr/bin/env python3
"""Bridge MCP stdio to the configured HTTPS API Gateway endpoint with SigV4."""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

MAX_BODY = 32 * 1024
MAX_RESPONSE = 256 * 1024
ENDPOINT = re.compile(r"https://[a-z0-9]+\.execute-api\.([a-z0-9-]+)\.amazonaws\.com/v1/mcp\Z")


class NoRedirect(HTTPRedirectHandler):
    """Never forward signed headers or case content to a different URL."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class Bridge:
    """A stateless transport using the standard AWS credential chain."""

    def __init__(self, url: str, region: str, session: Any) -> None:
        parsed = ENDPOINT.fullmatch(url)
        if not parsed or parsed[1] != region:
            raise ValueError("Use the HTTPS execute-api /v1/mcp endpoint in AWS_REGION.")
        self.url = url
        self.region = region
        self.session = session
        self.opener = build_opener(NoRedirect())
        self.version: str | None = None

    def send(self, payload: bytes) -> bytes:
        """Sign the exact payload bytes using fresh frozen credentials."""
        if len(payload) > MAX_BODY:
            raise ValueError("Request exceeds the 32 KiB limit.")
        credentials = self.session.get_credentials()
        if credentials is None:
            raise ValueError("AWS credentials not available.")
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.version:
            headers["MCP-Protocol-Version"] = self.version
        request = AWSRequest(method="POST", url=self.url, data=payload, headers=headers)
        SigV4Auth(credentials.get_frozen_credentials(), "execute-api", self.region).add_auth(request)
        outgoing = Request(self.url, data=payload, headers=dict(request.headers), method="POST")
        with self.opener.open(outgoing, timeout=32) as response:
            body = response.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            raise ValueError("MCP response exceeds the size limit.")
        if body:
            parsed = json.loads(body)
            if not isinstance(parsed, dict) or parsed.get("jsonrpc") != "2.0":
                raise ValueError("Invalid MCP response.")
            result = parsed.get("result")
            if isinstance(result, dict) and isinstance(result.get("protocolVersion"), str):
                version = result["protocolVersion"]
                if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version):
                    self.version = version
            return json.dumps(parsed, separators=(",", ":")).encode("utf-8")
        return b""


def _error(id_: str | int | None, code: int, message: str) -> None:
    print(json.dumps({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}), flush=True)


def main() -> int:
    """Keep stdout reserved for newline-delimited JSON-RPC responses."""
    try:
        region = os.environ["AWS_REGION"]
        bridge = Bridge(os.environ["MCP_SERVER_URL"], region, boto3.session.Session(region_name=region))
    except Exception as exc:
        print(f"MCP bridge configuration failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    source = sys.stdin.buffer
    while line := source.readline(MAX_BODY + 2):
        if len(line.removesuffix(b"\n")) > MAX_BODY:
            while line and not line.endswith(b"\n"):
                line = source.readline(MAX_BODY + 2)
            _error(None, -32600, "Request exceeds the 32 KiB limit.")
            continue
        payload = line.rstrip(b"\r\n")
        try:
            request = json.loads(payload)
            if not isinstance(request, dict):
                raise ValueError("Request must be an object.")
        except (ValueError, RecursionError):
            _error(None, -32700, "Invalid MCP request JSON.")
            continue
        id_ = request.get("id")
        if type(id_) not in (str, int):
            id_ = None
        try:
            response = bridge.send(payload)
            if "id" in request:
                if response:
                    print(response.decode("utf-8"), flush=True)
                else:
                    _error(id_, -32000, "MCP server returned no response.")
        except HTTPError as exc:
            status = exc.code
            exc.close()
            if "id" in request:
                _error(id_, -32000, f"MCP endpoint rejected the request (HTTP {status}).")
        except (URLError, TimeoutError, ValueError):
            if "id" in request:
                _error(id_, -32000, "MCP transport could not complete the request.")
        except Exception as exc:
            print(f"MCP transport failed ({type(exc).__name__}).", file=sys.stderr)
            if "id" in request:
                _error(id_, -32000, "MCP transport could not complete the request.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
