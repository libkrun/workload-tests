# SPDX-License-Identifier: Apache-2.0
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import http.client
import socket

from .protocols import dns_query, redis_reply, redis_request


def require(value, message):
    if not value:
        raise AssertionError(message)


def http_check(host, port, token, repeated=1, path="/index.html"):
    with closing(http.client.HTTPConnection(host, port, timeout=3)) as client:
        initial = None
        for _ in range(repeated):
            client.request("GET", path)
            reply = client.getresponse()
            require(reply.status == 200, f"HTTP status {reply.status}")
            require(reply.read() == token.encode(), "Incorrect HTTP response body")
            require(not reply.will_close, "HTTP keepalive was not preserved")
            if initial is None:
                initial = client.sock
            require(client.sock is initial, "HTTP connection was replaced")


def nginx(port, token):
    http_check("127.0.0.1", port, token, repeated=8)
    http_check("::1", port, token, repeated=8)
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(lambda i: http_check("::1" if i % 2 else "127.0.0.1", port, token), range(64)))
    return {"persistent_requests": 16, "concurrent_requests": 64}


def redis_client(host, port, token, index):
    with socket.create_connection((host, port), timeout=3) as client:
        with client.makefile("rb") as stream:
            key = f"{token}:{index}"
            value = token.encode() + b"\x00\xff\r\n" + str(index).encode()
            client.sendall(redis_request("PING") + redis_request("SET", key, value)
                           + redis_request("GET", key) + redis_request("DEL", key))
            require(redis_reply(stream) == b"PONG", "Redis PING failed")
            require(redis_reply(stream) == b"OK", "Redis SET failed")
            require(redis_reply(stream) == value, "Redis GET returned incorrect data")
            require(redis_reply(stream) == 1, "Redis DEL failed")


def redis(port, token):
    redis_client("127.0.0.1", port, token, 0)
    redis_client("::1", port, token, 1)
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(lambda i: redis_client("::1" if i % 2 else "127.0.0.1", port, token, i), range(2, 66)))
    return {"clients": 66, "commands_per_persistent_connection": 4}


def dnsmasq(port, token):
    del token
    targets = [("127.0.0.1", False), ("127.0.0.1", True),
               ("127.0.0.2", False), ("::1", False), ("::1", True)]
    for host, tcp in targets:
        truncated, addresses = dns_query(host, port, tcp=tcp)
        require(not truncated and addresses == {"192.0.2.42"}, "Incorrect DNS answer")
    expected = {f"192.0.2.{i}" for i in range(1, 161)}
    for host in ("127.0.0.1", "::1"):
        for tcp in (False, True):
            truncated, addresses = dns_query(host, port, "many.test", tcp=tcp)
            require(not truncated and addresses == expected, "Large DNS answer missing addresses")
        truncated, _ = dns_query(host, port, "many.test", edns=False)
        require(truncated, "DNS response without EDNS did not signal truncation")
        require(dns_query(host, port, "many.test", tcp=True)[1] == expected,
                "DNS TCP retry failed")
    with ThreadPoolExecutor(max_workers=16) as pool:
        replies = list(pool.map(lambda i: dns_query(
            targets[i % len(targets)][0], port, tcp=targets[i % len(targets)][1]), range(48)))
    require(all(not tc and answers == {"192.0.2.42"} for tc, answers in replies),
            "Concurrent DNS response mismatch")
    return {"concurrent_queries": 48, "large_answer_records": 160,
            "transports": ["udp", "tcp"], "wildcard_destinations": ["127.0.0.1", "127.0.0.2", "::1"]}


CHECKS = {"nginx": nginx, "redis": redis, "dnsmasq": dnsmasq}
