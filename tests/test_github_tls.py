from __future__ import annotations

import importlib.util
import ipaddress
import json
import os
import ssl
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from localizer.adapters.publishers.github_release import (
    GitHubAPIError,
    UrllibGitHubReleaseClient,
    _github_tls_context,
)


@contextmanager
def serve(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@unittest.skipUnless(sys.platform == "win32", "Windows certificate chain integration")
@unittest.skipUnless(
    importlib.util.find_spec("truststore") and importlib.util.find_spec("cryptography"),
    "requires the Windows desktop build extras",
)
class GitHubWindowsTLS(unittest.TestCase):
    def test_explicit_ca_override_keeps_standard_python_handling(self):
        with patch.dict(os.environ, {"SSL_CERT_FILE": "configured-ca.pem"}):
            self.assertIsNone(_github_tls_context())
        with patch.dict(os.environ, {"SSL_CERT_FILE": "", "SSL_CERT_DIR": "configured-ca-dir"}):
            self.assertIsNone(_github_tls_context())

    def test_missing_intermediate_and_untrusted_root(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import AuthorityInformationAccessOID, ExtendedKeyUsageOID, NameOID

        now = datetime.now(timezone.utc)

        def issue(label, issuer, ca, extensions=()):
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, label)])
            authority, signer = (issuer[0].subject, issuer[1]) if issuer else (subject, key)
            cert = (
                x509.CertificateBuilder()
                .subject_name(subject)
                .issuer_name(authority)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(hours=1))
                .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
            )
            for extension in extensions:
                cert = cert.add_extension(extension, critical=False)
            return cert.sign(signer, hashes.SHA256()), key

        root_issuer = issue("Private desktop TLS test root", None, True)
        issuer = issue("Private desktop TLS test intermediate", root_issuer, True)
        root, _ = root_issuer
        intermediate, _ = issuer
        signing_requests = []

        class IssuerHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/issuer.crt":
                    self.send_error(404)
                    return
                signing_requests.append(True)
                self.send_response(200)
                self.send_header("Content-Type", "application/pkix-cert")
                self.end_headers()
                self.wfile.write(intermediate.public_bytes(serialization.Encoding.DER))

            def log_message(self, *_args):
                pass

        class GitHubHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                with_body = json.dumps({"id": 42}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(with_body)))
                self.end_headers()
                self.wfile.write(with_body)

            def log_message(self, *_args):
                pass

        with tempfile.TemporaryDirectory() as temporary, serve(
            ThreadingHTTPServer(("127.0.0.1", 0), IssuerHandler)
        ) as issuer_url:
            leaf, private_key = issue("127.0.0.1", issuer, False, (
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]),
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                x509.AuthorityInformationAccess([x509.AccessDescription(
                    AuthorityInformationAccessOID.CA_ISSUERS,
                    x509.UniformResourceIdentifier(issuer_url + "/issuer.crt"),
                )]),
            ))
            folder = Path(temporary)
            cert_file, key_file, root_file = (folder / name for name in ("leaf.pem", "key.pem", "root.pem"))
            cert_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
            key_file.write_bytes(private_key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            ))
            root_file.write_bytes(root.public_bytes(serialization.Encoding.PEM))
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_context.load_cert_chain(cert_file, key_file)
            server = ThreadingHTTPServer(("127.0.0.1", 0), GitHubHandler)
            server.socket = server_context.wrap_socket(server.socket, server_side=True)
            with serve(server) as address, patch.dict(os.environ, {
                "GITHUB_TLS_TEST_TOKEN": "fixture-token", "NO_PROXY": "127.0.0.1,localhost",
                "SSL_CERT_FILE": "", "SSL_CERT_DIR": "",
            }):
                api = address.replace("http://", "https://", 1)
                native = UrllibGitHubReleaseClient(token_env="GITHUB_TLS_TEST_TOKEN", api_url=api, timeout_seconds=10)
                self.assertIsNotNone(native.tls_context)
                self.assertTrue(native.tls_context.check_hostname)
                self.assertEqual(native.tls_context.verify_mode, ssl.CERT_REQUIRED)
                with patch.dict(os.environ, {"SSL_CERT_FILE": str(root_file)}):
                    direct = UrllibGitHubReleaseClient(token_env="GITHUB_TLS_TEST_TOKEN", api_url=api)
                    with self.assertRaisesRegex(GitHubAPIError, "certificate verification failed"):
                        direct.ensure_release("fake/repo", "test")
                with self.assertRaisesRegex(GitHubAPIError, "certificate verification failed"):
                    native.ensure_release("fake/repo", "test")
                native.tls_context.load_verify_locations(cafile=root_file)
                self.assertEqual(native.ensure_release("fake/repo", "test"), "42")
                self.assertTrue(signing_requests)
                native.api_url = api.replace("127.0.0.1", "localhost")
                with self.assertRaisesRegex(GitHubAPIError, "certificate verification failed"):
                    native.ensure_release("fake/repo", "test")
