import hashlib
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


MIB = 1024 * 1024


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(MIB), b''):
            digest.update(block)
    return digest.hexdigest()


class LiveTransferTest(unittest.TestCase):
    def run_gfile(self, *args, timeout=120):
        result = subprocess.run(
            [sys.executable, '-X', 'utf8', '-m', 'gfile', *args, '--hide-progress'],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            encoding='utf-8',
            timeout=timeout,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    @unittest.skipUnless(os.environ.get('GFILE_LIVE_TEST') == '1', 'Set GFILE_LIVE_TEST=1')
    def test_upload_download_round_trip(self):
        self.round_trip(10, 2)

    @unittest.skipUnless(os.environ.get('GFILE_LARGE_LIVE_TEST') == '1', 'Set GFILE_LARGE_LIVE_TEST=1')
    def test_large_round_trip(self):
        # 29 full chunks and a 7 MiB tail, across several rounds of workers.
        self.round_trip(297, 10, '--thread-num', '8', '--lifetime', '5', timeout=1800)

    def round_trip(self, size_mib, chunk_mib, *options, timeout=120):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'gfile-round-trip.bin'
            destination = Path(directory) / 'downloaded.bin'
            with source.open('wb') as f:
                for _ in range(size_mib):
                    f.write(os.urandom(MIB))
            expected = sha256(source)

            start = time.monotonic()
            output = self.run_gfile('upload', str(source), '--chunk-size', f'{chunk_mib}MiB',
                                    '--timeout', '60', *options, timeout=timeout)
            url = output.strip().splitlines()[-1]
            self.assertRegex(url, r'^https?://\d+\.gigafile\.(?:nu|jp)/[a-z0-9-]+$')
            uploaded = time.monotonic()
            print(f'{size_mib} MiB uploaded and verified in {uploaded - start:.1f}s', flush=True)

            output = self.run_gfile('download', url, '--output', str(destination), '--timeout', '60', timeout=timeout)
            elapsed = time.monotonic() - uploaded
            self.assertTrue(destination.is_file(), output)
            self.assertEqual(destination.stat().st_size, size_mib * MIB)
            self.assertEqual(sha256(destination), expected)
            print(f'Downloaded in {elapsed:.1f}s. SHA-256 matched {expected}', flush=True)
