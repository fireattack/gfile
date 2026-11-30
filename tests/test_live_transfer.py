import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(os.environ.get('GFILE_LIVE_TEST') == '1', 'Set GFILE_LIVE_TEST=1 to test against GigaFile')
class LiveTransferTest(unittest.TestCase):
    def run_gfile(self, *args):
        result = subprocess.run(
            [sys.executable, '-X', 'utf8', '-m', 'gfile', *args, '--hide-progress'],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            encoding='utf-8',
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_upload_download_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'gfile-round-trip.bin'
            destination = Path(directory) / 'downloaded.bin'
            payload = os.urandom(10 * 1024 * 1024)
            source.write_bytes(payload)

            upload_output = self.run_gfile('upload', str(source), '--chunk-size', '2MiB')
            url = upload_output.strip().split('\n')[-1]
            self.assertRegex(url, r'^https?://\d+\.gigafile\.(?:nu|jp)/[a-z0-9-]+$')

            download_output = self.run_gfile('download', url, '--output', str(destination))
            self.assertTrue(destination.is_file(), download_output)
            self.assertTrue(destination.read_bytes() == payload, 'Downloaded bytes differ from the original')
