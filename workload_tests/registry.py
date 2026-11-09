# SPDX-License-Identifier: Apache-2.0
"""Private HTTPS registry serving a deterministic, two-layer OCI image."""
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import os
import ssl
import subprocess
import tarfile
import threading

from .checks import require
from .upstreams import HTTPHandler, HTTPServer, serve

MANIFEST = 'application/vnd.oci.image.manifest.v1+json'
CONFIG = 'application/vnd.oci.image.config.v1+json'
LAYER = 'application/vnd.oci.image.layer.v1.tar+gzip'


def descriptor(data, kind):
    return {'mediaType': kind, 'size': len(data), 'digest': 'sha256:' + hashlib.sha256(data).hexdigest()}


def oci_document(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':')).encode()


def image_blobs():
    layers = []
    diff_ids = []
    blobs = {}
    for name in ('base', 'application'):
        content = hashlib.shake_256(name.encode()).digest(128 * 1024)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w') as archive:
            entry = tarfile.TarInfo(f'{name}.bin')
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
        tar = buffer.getvalue()
        diff_ids.append(descriptor(tar, '')['digest'])
        layer = gzip.compress(tar, mtime=0)
        info = descriptor(layer, LAYER)
        blobs[info['digest']] = layer
        layers.append(info)

    arch = {'x86_64': 'amd64', 'aarch64': 'arm64'}[os.uname().machine]
    config = oci_document({'architecture': arch, 'os': 'linux',
                           'rootfs': {'type': 'layers', 'diff_ids': diff_ids}})
    config_info = descriptor(config, CONFIG)
    blobs[config_info['digest']] = config
    manifest = oci_document({'schemaVersion': 2, 'mediaType': MANIFEST,
                             'config': config_info, 'layers': layers})
    return manifest, blobs, [layer['digest'] for layer in layers]


class Registry:
    def __init__(self, token, directory):
        self.token = token
        self.directory = directory
        self.manifest, self.blobs, self.layers = image_blobs()
        self.lock = threading.Lock()
        self.requests = []

    @contextmanager
    def run(self):
        cert = self.directory / 'registry-ca.pem'
        key = self.directory / 'registry-key.pem'
        try:
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                            '-days', '1', '-subj', '/CN=workload-registry',
                            '-addext', 'subjectAltName=IP:127.0.0.1',
                            '-keyout', str(key), '-out', str(cert)],
                           check=True, capture_output=True, timeout=15)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
        finally:
            key.unlink(missing_ok=True)

        registry = self
        repo = f'/v2/{self.token}'

        class Handler(HTTPHandler):
            def do_GET(self):
                digest = None
                if self.path == '/v2/':
                    body, kind = b'{}', 'application/json'
                elif self.path == f'{repo}/manifests/latest':
                    body, kind = registry.manifest, MANIFEST
                elif self.path.startswith(f'{repo}/blobs/'):
                    digest = self.path.removeprefix(f'{repo}/blobs/')
                    body, kind = registry.blobs.get(digest), 'application/octet-stream'
                else:
                    body, kind = None, 'application/json'
                status = 200 if body is not None else 404
                headers = [('Docker-Distribution-API-Version', 'registry/2.0'),
                           ('Content-Type', kind)]
                if status == 200 and self.path != '/v2/':
                    headers += [('Docker-Content-Digest', digest or descriptor(body, kind)['digest'])]
                with registry.lock:
                    registry.requests.append({'method': self.command, 'path': self.path,
                                              'status': status, 'bytes': len(body or b'')})
                self.respond(status, body or b'', headers)

            do_HEAD = do_GET

        class TLSServer(HTTPServer):
            def get_request(self):
                connection, address = super().get_request()
                try:
                    connection.settimeout(5)
                    return context.wrap_socket(connection, server_side=True), address
                except OSError:
                    connection.close()
                    raise

        server = TLSServer(('127.0.0.1', 0), Handler)
        with serve(server):
            self.environment = {
                'WORKLOAD_UPSTREAM_PORT': server.server_port,
                'WORKLOAD_REGISTRY_CA': cert.read_text(),
                'WORKLOAD_REGISTRY_MANIFEST': descriptor(self.manifest, MANIFEST)['digest'],
                'WORKLOAD_REGISTRY_LAYERS': json.dumps(self.layers),
            }
            try:
                yield self
            finally:
                transcript = json.dumps(self.transcript(), indent=2) + '\n'
                (self.directory / 'registry-requests.json').write_text(transcript)

    def transcript(self):
        with self.lock:
            return list(self.requests)

    def check(self, port):
        del port
        repo = f'/v2/{self.token}'
        expected = {f'{repo}/manifests/latest', *(f'{repo}/blobs/{digest}' for digest in self.blobs)}
        requests = self.transcript()
        served = {request['path'] for request in requests
                  if request['method'] == 'GET' and request['status'] == 200}
        require(expected <= served, f'Missing registry GET requests: {sorted(expected - served)}')
        return {'manifest': self.environment['WORKLOAD_REGISTRY_MANIFEST'],
                'layers': self.layers, 'requests': requests}
