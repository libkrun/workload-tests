# SPDX-License-Identifier: Apache-2.0
"""Host fixtures for workloads that initiate connections from the guest."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
import socket
from socketserver import BaseRequestHandler, StreamRequestHandler, ThreadingTCPServer, ThreadingUDPServer
import struct
import threading

from .checks import require
from .protocols import dns_query, exact


class HTTPServer(ThreadingHTTPServer):
    request_queue_size = 64


class HTTPHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except ConnectionResetError:
            pass

    def respond(self, status, body=b'', headers=()):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)


@contextmanager
def serve(server):
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class ReverseProxy:
    def __init__(self, token):
        token_bytes = token.encode()
        self.bodies = {
            '/index.html': token_bytes,
            '/bulk.bin': (token_bytes * (1048576 // len(token_bytes) + 1))[:1048576],
            '/hold': token_bytes + b':held',
            '/independent': token_bytes + b':independent',
        }
        self.token = token
        self.lock = threading.Lock()
        self.active = {}
        self.connections = 0
        self.counts = {}
        self.holding = threading.Event()
        self.release = threading.Event()

    @contextmanager
    def run(self):
        proxy = self

        class Handler(HTTPHandler):
            def setup(self):
                super().setup()
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.closed = threading.Event()
                with proxy.lock:
                    proxy.connections += 1
                    self.number = proxy.connections
                    proxy.active[self.number] = (self.connection, self.closed)

            def finish(self):
                try:
                    super().finish()
                finally:
                    with proxy.lock:
                        del proxy.active[self.number]
                    self.closed.set()

            def do_GET(self):
                path = self.path.partition('?')[0]
                if self.headers.get('X-Workload-Token') != proxy.token or path not in proxy.bodies:
                    self.respond(404)
                    return
                with proxy.lock:
                    counts = proxy.counts.setdefault(self.path, Counter())
                    counts['requests'] += 1
                if path == '/hold':
                    proxy.holding.set()
                    if not proxy.release.wait(8):
                        self.respond(504)
                        return
                body = proxy.bodies[path]
                try:
                    self.respond(200, body, [('X-Upstream-Connection', str(self.number))])
                except (BrokenPipeError, ConnectionResetError):
                    with proxy.lock:
                        counts['abandoned'] += 1
                    self.close_connection = True
                    return
                except OSError:
                    with proxy.lock:
                        counts['write_errors'] += 1
                    self.close_connection = True
                    return
                with proxy.lock:
                    counts['responses'] += 1
                    counts['bytes'] += len(body)

        with serve(HTTPServer(('127.0.0.1', 0), Handler)) as server:
            self.environment = {'WORKLOAD_UPSTREAM_PORT': server.server_port}
            yield self

    def counters(self, path):
        with self.lock:
            counts = self.counts.get(path, Counter())
            return {key: counts[key] for key in ('requests', 'responses', 'bytes', 'abandoned', 'write_errors')}

    def request(self, port, path):
        client = http.client.HTTPConnection('127.0.0.1', port, timeout=4)
        try:
            client.request('GET', path)
            response = client.getresponse()
            require(response.status == 200, f'{path}: HTTP {response.status}')
            require(response.read() == self.bodies[path], f'{path}: upstream payload mismatch')
            connection = response.getheader('X-Upstream-Connection')
            require(connection is not None, f'{path}: missing upstream connection ID')
            return int(connection)
        finally:
            client.close()

    def check(self, port):
        first = self.request(port, '/index.html')
        require(self.request(port, '/index.html') == first, 'nginx did not reuse an upstream connection')
        with self.lock:
            upstream, closed = self.active[first]
            upstream.shutdown(socket.SHUT_WR)
        require(closed.wait(4), 'nginx did not retire the idle upstream connection after FIN')
        replacement = self.request(port, '/index.html')
        require(replacement != first, 'nginx reused the closed upstream connection')
        with ThreadPoolExecutor(max_workers=1) as pool:
            held = pool.submit(self.request, port, '/hold')
            try:
                require(self.holding.wait(4), 'held request did not reach upstream')
                independent = self.request(port, '/independent')
                require(not held.done(), 'held request finished before release')
            finally:
                self.release.set()
            held_connection = held.result()
        require(independent != held_connection, 'requests unexpectedly shared a held HTTP/1.1 connection')
        return {'reused_upstream': first, 'replacement_upstream': replacement,
                'held_upstream': held_connection, 'independent_upstream': independent,
                'upstream': {path: self.counters(path) for path in self.bodies}}


class DNSForwarder:
    def __init__(self, token):
        self.suffix = '.' + token + '.test'
        self.queries = Counter()
        self.lock = threading.Lock()

    def reply(self, data, transport):
        if len(data) < 17 or data[4:6] != b'\0\1':
            return None
        end = 12
        labels = []
        while end < len(data) and data[end]:
            size = data[end]
            if size > 63 or end + size >= len(data):
                return None
            labels.append(data[end + 1:end + 1 + size].decode('ascii', errors='replace'))
            end += 1 + size
        name = '.'.join(labels).lower()
        if data[end + 1:end + 5] != b'\0\1\0\1' or not name.endswith(self.suffix):
            return None
        with self.lock:
            self.queries[name, transport] += 1
        large = name.startswith('truncated.')
        truncated = large and transport == 'udp'
        addresses = [] if truncated else range(1, 161) if large else [42]
        flags = 0x8380 if truncated else 0x8180
        head = struct.pack('!HHHHH', flags, 1, len(addresses), 0, 0)
        records = b''.join(b'\xc0\x0c' + struct.pack('!HHIH', 1, 1, 0, 4)
                           + IPv4Address(f'192.0.2.{index}').packed for index in addresses)
        return data[:2] + head + data[12:end + 5] + records

    @contextmanager
    def run(self):
        forwarder = self

        class UDP(BaseRequestHandler):
            def handle(self):
                data, sock = self.request
                response = forwarder.reply(data, 'udp')
                if response is not None:
                    sock.sendto(response, self.client_address)

        class TCP(StreamRequestHandler):
            def handle(self):
                self.connection.settimeout(4)
                size, = struct.unpack('!H', exact(self.rfile, 2))
                response = forwarder.reply(exact(self.rfile, size), 'tcp')
                if response is not None:
                    self.wfile.write(struct.pack('!H', len(response)) + response)

        class TCPServer(ThreadingTCPServer):
            daemon_threads = True

        with TCPServer(('127.0.0.1', 0), TCP) as tcp:
            with ThreadingUDPServer(tcp.server_address, UDP) as udp:
                with serve(tcp), serve(udp):
                    self.environment = {'WORKLOAD_UPSTREAM_PORT': tcp.server_address[1]}
                    yield self

    def check(self, port):
        def query(index):
            name = f'unique-{index}{self.suffix}'
            host = '::1' if index % 2 else '127.0.0.1'
            tcp = index % 4 >= 2
            require(dns_query(host, port, name, tcp=tcp) == (False, {'192.0.2.42'}),
                    f'Incorrect reply to {name}')
            return name, 'tcp' if tcp else 'udp'

        with ThreadPoolExecutor(max_workers=8) as pool:
            expected = list(pool.map(query, range(24)))
        for index, host in enumerate(('127.0.0.1', '::1')):
            name = f'truncated.{index}{self.suffix}'
            require(dns_query(host, port, name, edns=False) == (True, set()),
                    f'Expected a truncated UDP answer for {name}')
            addresses = {f'192.0.2.{index}' for index in range(1, 161)}
            require(dns_query(host, port, name, tcp=True) == (False, addresses),
                    f'Incomplete DNS answer after TCP retry for {name}')
            expected.extend([(name, 'udp'), (name, 'tcp')])
        with self.lock:
            missing = set(expected) - self.queries.keys()
            require(not missing, f'Missing DNS requests at upstream: {sorted(missing)}')
            return {'concurrent_queries': 24, 'udp_to_tcp_retries': 2,
                    'upstream': [{'name': name, 'transport': transport, 'requests': count}
                                 for (name, transport), count in sorted(self.queries.items())]}
