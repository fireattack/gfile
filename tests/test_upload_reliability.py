import io
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from gfile import GFile


def _make_json_response(payload):
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = payload
    return resp


def _consume_streamer(streamer):
    while True:
        chunk = streamer.read(65536)
        if not chunk:
            break


class UploadReliabilityTest(unittest.TestCase):
    def setUp(self):
        lifetimes = patch.object(GFile, 'get_supported_lifetimes', return_value=[5, 100, 150])
        lifetimes.start()
        self.addCleanup(lifetimes.stop)

    def test_upload_summary_starts_at_left_margin(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'sample.bin'
            path.write_bytes(b'ab')
            gf = GFile(path, chunk_size=1, thread_num=8, progress=True, verify=False)
            gf.session.get = MagicMock(return_value=MagicMock(text='var server = "38.gigafile.nu";'))
            gf.session.post = MagicMock(return_value=_make_json_response({'status': 0, 'url': 'ok'}))
            output = io.StringIO()
            with redirect_stderr(output), redirect_stdout(output):
                self.assertEqual(gf.upload().get_download_page(), 'ok')
            self.assertRegex(output.getvalue(), r'[\r\n]Finished at ')

    def test_only_chunk_posts_skip_adapter_retries(self):
        gf = GFile(__file__, retries=2, mute=True)
        gf.session.get = MagicMock(return_value=MagicMock(text='var server = "38.gigafile.nu";'))
        gf.session.post = MagicMock(return_value=_make_json_response({'status': 0, 'url': 'ok'}))
        gf.upload()
        adapter = gf.session.get_adapter
        self.assertEqual(adapter('https://38.gigafile.nu/upload_chunk.php').max_retries.total, 0)
        self.assertEqual(adapter('https://38.gigafile.nu/download.php').max_retries.total, 2)

    def test_upload_chunk_bounded_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            file_path = Path(directory) / 'sample.bin'
            file_path.write_bytes(b'x' * 1024)

            gf = GFile(str(file_path), chunk_size=1024, retries=2, mute=True)
            gf.token = 'tok'
            gf.server = '38.gigafile.nu'
            gf._failed_event.wait = MagicMock(return_value=False)

            post_calls = 0

            def failing_post(url, data, headers):
                nonlocal post_calls
                post_calls += 1
                raise ConnectionError('network down')

            gf.session.post = MagicMock(side_effect=failing_post)

            with self.assertRaises(ConnectionError):
                gf.upload_chunk(0, 1)

            self.assertEqual(post_calls, 3)  # 1 initial + 2 retries
            self.assertTrue(gf.failed)
            self.assertTrue(gf._failed_event.is_set())

    def test_upload_chunk_succeeds_after_transient_error(self):
        with tempfile.TemporaryDirectory() as directory:
            file_path = Path(directory) / 'sample.bin'
            file_path.write_bytes(b'x' * 1024)

            gf = GFile(str(file_path), chunk_size=1024, retries=2, mute=True)
            gf.token = 'tok'
            gf.server = '38.gigafile.nu'
            gf._failed_event.wait = MagicMock(return_value=False)

            attempts = 0

            def flaky_post(url, data, headers):
                nonlocal attempts
                attempts += 1
                _consume_streamer(data)
                if attempts == 1:
                    raise ConnectionError('transient')
                return _make_json_response({'status': 0, 'url': 'https://38.gigafile.nu/0301-ok'})

            gf.session.post = MagicMock(side_effect=flaky_post)

            gf.upload_chunk(0, 1)

            self.assertEqual(attempts, 2)
            self.assertFalse(gf.failed)
            self.assertEqual(gf.current_chunk, 1)
            self.assertEqual(gf.data['url'], 'https://38.gigafile.nu/0301-ok')

    def test_multichunk_failure_does_not_deadlock_waiting_threads(self):
        with tempfile.TemporaryDirectory() as directory:
            file_path = Path(directory) / 'multi.bin'
            file_path.write_bytes(b'a' * 300)

            gf = GFile(str(file_path), chunk_size=100, thread_num=3, retries=0, mute=True)
            homepage = MagicMock()
            homepage.text = 'var server = "38.gigafile.nu";'
            gf.session.get = MagicMock(return_value=homepage)

            chunk2_entered = threading.Event()

            def mock_post(url, data, headers):
                # Inspect the chunk number before reading the final byte.
                raw = data.read(max(1, data.len - 1))
                if b'name="chunk"\r\n\r\n0\r\n' in raw:
                    _consume_streamer(data)
                    return _make_json_response({'status': 0})
                if b'name="chunk"\r\n\r\n2\r\n' in raw:
                    chunk2_entered.set()
                    _consume_streamer(data)
                    return _make_json_response({'status': 0, 'url': 'https://38.gigafile.nu/0301-ok'})
                # Chunk 1 waits until chunk 2 has started streaming, then fails
                assert chunk2_entered.wait(timeout=2.0), 'chunk 2 did not start in time'
                time.sleep(0.05)  # allow chunk 2 to park on _chunk_cond
                raise RuntimeError('chunk 1 failed')

            gf.session.post = MagicMock(side_effect=mock_post)

            start = time.monotonic()
            result = gf.upload()
            elapsed = time.monotonic() - start

            self.assertIs(result, gf)
            self.assertTrue(chunk2_entered.is_set())
            self.assertTrue(gf.failed)
            self.assertIsNone(gf.data)
            self.assertIsNone(gf.get_download_page())
            self.assertLess(elapsed, 2.0, 'Upload deadlocked instead of aborting promptly')

    def test_multichunk_bad_status_aborts_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            file_path = Path(directory) / 'multi.bin'
            file_path.write_bytes(b'a' * 300)

            gf = GFile(str(file_path), chunk_size=100, thread_num=2, retries=0, mute=True)
            homepage = MagicMock()
            homepage.text = 'var server = "38.gigafile.nu";'
            gf.session.get = MagicMock(return_value=homepage)

            def mock_post(url, data, headers):
                first = data.read(4096)
                _consume_streamer(data)
                if b'name="chunk"\r\n\r\n0\r\n' in first:
                    return _make_json_response({'status': 0})
                if b'name="chunk"\r\n\r\n1\r\n' in first:
                    return _make_json_response({'status': 1, 'error': 'server rejected'})
                return _make_json_response({'status': 0, 'url': 'https://38.gigafile.nu/0301-ok'})

            gf.session.post = MagicMock(side_effect=mock_post)

            start = time.monotonic()
            gf.upload()
            elapsed = time.monotonic() - start

            self.assertTrue(gf.failed)
            self.assertLess(elapsed, 3.0)

    def test_missing_url_in_response_handled_without_type_error(self):
        with tempfile.TemporaryDirectory() as directory:
            file_path = Path(directory) / 'single.bin'
            file_path.write_bytes(b'hello')

            gf = GFile(str(file_path), chunk_size=100, retries=0, mute=True)
            homepage = MagicMock()
            homepage.text = 'var server = "38.gigafile.nu";'
            gf.session.get = MagicMock(return_value=homepage)

            def mock_post(url, data, headers):
                _consume_streamer(data)
                return _make_json_response({'status': 0})  # no 'url'

            gf.session.post = MagicMock(side_effect=mock_post)

            gf.upload()
            self.assertTrue(gf.failed)
            self.assertIsNone(gf.data)
            self.assertIsNone(gf.get_download_page())

    def test_zero_byte_file_guarded_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            file_path = Path(directory) / 'empty.bin'
            file_path.write_bytes(b'')

            gf = GFile(str(file_path), mute=True)
            gf.session.get = MagicMock()
            gf.session.post = MagicMock()

            result = gf.upload()

            self.assertIs(result, gf)
            self.assertTrue(gf.failed)
            self.assertIsNone(gf.data)
            self.assertIsNone(gf.get_download_page())
            gf.session.get.assert_not_called()
            gf.session.post.assert_not_called()
