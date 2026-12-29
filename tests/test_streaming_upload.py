import hashlib
import json
import os
import re
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from gfile import GFile
from gfile.gfile import _ChunkReader


class StreamingUploadTest(unittest.TestCase):
    def test_upload_file_buffer(self):
        for options, expected in [({}, 1024**2), ({'buffer_size': '64KiB'}, 65536),
                                  ({'chunk_copy_size': '32KiB'}, 32768)]:
            with self.subTest(options=options):
                gf = GFile(__file__, retries=0, **options)
                gf.token, gf.server, gf._resolved_lifetime = 'test', 'localhost', '5'
                gf.session.post = Mock(return_value=Mock(json=lambda: {'status': 0}))
                with patch.object(Path, 'open', autospec=True, side_effect=Path.open) as opened:
                    gf.upload_chunk(0, 1)
                opened.assert_called_once_with(Path(__file__), 'rb', buffering=expected)

    def test_chunk_boundaries_and_truncation(self):
        with tempfile.TemporaryFile() as source:
            source.write(b'0123456789')
            part = _ChunkReader(source, 3, 4)
            self.assertEqual(part.read(2), b'34')
            self.assertEqual(part.read(100), b'56')
            self.assertEqual(part.read(), b'')
            part = _ChunkReader(source, 9, 2)
            self.assertEqual(part.read(1), b'9')
            with self.assertRaises(EOFError):
                part.read(1)

    def test_retry_restarts_at_chunk_offset(self):
        gf = GFile(__file__, chunk_size=500, mute=True, retries=1)
        gf.token, gf.server, gf.current_chunk = 'test', 'localhost', 1
        gf._resolved_lifetime = '100'
        gf._failed_event.wait = Mock(return_value=False)
        attempts = []

        def post(url, data, headers):
            attempts.append(data.read(800 if not attempts else -1))
            if len(attempts) == 1:
                raise ConnectionError('interrupted')
            return Mock(json=lambda: {'status': 0})

        gf.session.post = post
        gf.upload_chunk(1, 3)
        expected = Path(__file__).read_bytes()[500:1000]
        self.assertIn(expected[:64], attempts[0])
        self.assertIn(expected, attempts[1])
        self.assertEqual(gf.current_chunk, 2)

    def test_aligned_body(self):
        # probe.bin, a 32-byte token and lifetime 100 add 656 multipart bytes.
        self.round_trip(524288 - 656, 4, tail=0)

    def test_multiple_worker_cycles(self):
        self.round_trip(1024 * 1024, 30, tail=123)

    def round_trip(self, size, chunks, tail):
        received = []
        started = threading.Event()

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.connection.settimeout(10)
                length = int(self.headers['Content-Length'])
                prefix = self.rfile.read(1024)
                number = int(re.search(br'name="chunk"\r\n\r\n(\d+)', prefix)[1])
                if number == 2:
                    started.set()
                body = prefix + self.rfile.read(length - len(prefix))
                if len(body) != length:
                    return
                payload = body.split(b'application/octet-stream\r\n\r\n', 1)[1].rsplit(b'\r\n--', 1)[0]
                received.append((number, length, hashlib.sha256(payload).digest()))
                result = {'status': 0}
                if number == chunks - 1:
                    result['url'] = 'ok'
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

        with tempfile.TemporaryDirectory() as directory, ThreadingHTTPServer(('127.0.0.1', 0), Receiver) as server:
            path = Path(directory) / 'probe.bin'
            expected = []
            with path.open('wb') as f:
                for i in range(chunks):
                    data = os.urandom(size - tail if i == chunks - 1 else size)
                    f.write(data)
                    expected.append(hashlib.sha256(data).digest())

            gf = GFile(path, chunk_size=size, thread_num=8, retries=0, mute=True, lifetime=100)
            gf.session.trust_env = False
            gf.session.get = Mock(return_value=Mock(text='var server = "localhost";'))
            gf.get_supported_lifetimes = Mock(return_value=[100])
            post = gf.session.post

            def delayed_post(url, data, headers):
                if data.chunk_no == 1:
                    self.assertTrue(started.wait(5), 'Later worker did not start streaming')
                    # Let the later worker reach the end of its body first.
                    time.sleep(0.15)
                return post(f'http://127.0.0.1:{server.server_port}/', data=data, headers=headers)

            gf.session.post = delayed_post
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                gf.upload()
            finally:
                server.shutdown()
                worker.join()

        self.assertFalse(gf.failed)
        self.assertTrue(started.is_set())
        self.assertEqual([n for n, _, _ in received], list(range(chunks)))
        self.assertEqual([digest for _, _, digest in received], expected)
        if not tail:
            self.assertEqual({length for _, length, _ in received}, {524288})
