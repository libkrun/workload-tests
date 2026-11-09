# SPDX-License-Identifier: Apache-2.0
import ipaddress
import secrets
import socket
import struct


def exact(stream, size):
    data = bytearray()
    while len(data) < size:
        part = stream.read(size - len(data))
        if not part:
            raise EOFError(f"Expected {size} bytes, received {len(data)}")
        data.extend(part)
    return bytes(data)


def redis_request(*args):
    parts = [str(a).encode() if not isinstance(a, bytes) else a for a in args]
    return b"*%d\r\n" % len(parts) + b"".join(
        b"$%d\r\n" % len(a) + a + b"\r\n" for a in parts
    )


def redis_reply(stream):
    line = stream.readline(65537)
    if not line.endswith(b"\r\n") or len(line) > 65536:
        raise ValueError("Invalid RESP line")
    kind, value = line[:1], line[1:-2]
    if kind == b"-":
        raise ValueError(f"Redis error: {value!r}")
    if kind == b"+":
        return value
    if kind == b":":
        return int(value)
    if kind == b"$":
        size = int(value)
        if size == -1:
            return None
        if not 0 <= size <= 1048576:
            raise ValueError("Invalid RESP bulk size")
        data = exact(stream, size + 2)
        if data[-2:] != b"\r\n":
            raise ValueError("Invalid RESP bulk terminator")
        return data[:-2]
    raise ValueError(f"Unsupported RESP type {kind!r}")


def dns_question(name, edns=True):
    identifier = secrets.randbits(16)
    labels = name.rstrip(".").encode("ascii").split(b".")
    if any(not 0 < len(label) <= 63 for label in labels):
        raise ValueError("Invalid DNS name")
    question = b"".join(bytes([len(label)]) + label for label in labels) + b"\0"
    header = struct.pack("!6H", identifier, 0x0100, 1, 0, 0, int(edns))
    opt = b"\0" + struct.pack("!HHIH", 41, 4096, 0, 0) if edns else b""
    return identifier, header + question + struct.pack("!HH", 1, 1) + opt


def skip_name(data, offset):
    for _ in range(128):
        if offset >= len(data):
            raise ValueError("Truncated DNS name")
        size = data[offset]
        if size & 0xC0 == 0xC0:
            if offset + 1 >= len(data):
                raise ValueError("Truncated DNS compression pointer")
            pointer = ((size & 0x3F) << 8) | data[offset + 1]
            if pointer >= len(data):
                raise ValueError("Invalid DNS compression pointer")
            return offset + 2
        if size & 0xC0:
            raise ValueError("Invalid DNS label")
        offset += size + 1
        if offset > len(data):
            raise ValueError("Truncated DNS label")
        if size == 0:
            return offset
    raise ValueError("DNS name too long")


def dns_answers(data, identifier):
    if len(data) < 12:
        raise ValueError("Truncated DNS header")
    got, flags, questions, answers, _, _ = struct.unpack_from("!6H", data)
    if got != identifier or not flags & 0x8000 or flags & 0xF or questions != 1:
        raise ValueError("Unexpected DNS reply ID, flags, or question count")
    if flags & 0x0200:
        return True, set()
    offset = skip_name(data, 12) + 4
    addresses = set()
    for _ in range(answers):
        offset = skip_name(data, offset)
        if offset + 10 > len(data):
            raise ValueError("Truncated DNS record")
        kind, cls, _, size = struct.unpack_from("!HHIH", data, offset)
        offset += 10
        if offset + size > len(data):
            raise ValueError("Truncated DNS record data")
        if kind == 1 and cls == 1 and size == 4:
            addresses.add(str(ipaddress.IPv4Address(data[offset:offset + 4])))
        offset += size
    return False, addresses


def dns_query(host, port, name="service.workload.test", tcp=False, edns=True):
    identifier, data = dns_question(name, edns)
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    kind = socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM
    with socket.socket(family, kind) as client:
        client.settimeout(3)
        client.connect((host, port))
        if tcp:
            client.sendall(struct.pack("!H", len(data)) + data)
            with client.makefile("rb") as stream:
                size, = struct.unpack("!H", exact(stream, 2))
                response = exact(stream, size)
        else:
            client.send(data)
            response = client.recv(65536)
    return dns_answers(response, identifier)
