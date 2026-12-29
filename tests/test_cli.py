import io
import unittest
from unittest.mock import Mock, patch

from gfile import GFile, cmd


class CliTest(unittest.TestCase):
    def run_cli(self, *args):
        with patch('sys.argv', ['gfile', *args]), patch('sys.stderr', new_callable=io.StringIO) as err:
            with patch('sys.stdout', new_callable=io.StringIO) as out:
                try:
                    cmd.main()
                except SystemExit as exc:
                    return exc.code, err.getvalue() + out.getvalue()
                return 0, err.getvalue() + out.getvalue()

    def test_invalid_input(self):
        for option, value in [('-l', 'forever'), ('--lifetime', '0'), ('-m', 'bad'), ('-n', '0')]:
            code, output = self.run_cli('upload', __file__, option, value)
            self.assertEqual(code, 2)
            self.assertIn('error:', output)

    @patch.object(cmd, 'GFile')
    def test_buffer_flags(self, gfile):
        for flag in ('-m', '--buffer-size', '--copy-size'):
            self.run_cli('download', 'url', flag, '32K')
            self.assertEqual(gfile.call_args.kwargs['buffer_size'], '32K')

    def test_muted_errors(self):
        code, output = self.run_cli('upload', 'does-not-exist.bin', '--mute')
        self.assertEqual(code, 1)
        self.assertIn('ERROR', output)
        self.assertEqual(self.run_cli('download', 'invalid', '--mute')[0], 1)

    @patch.object(GFile, 'get_download_page', return_value=None)
    @patch.object(GFile, 'upload', autospec=True, side_effect=lambda gf: gf)
    def test_failed_verification(self, upload, verify):
        self.assertEqual(self.run_cli('upload', __file__)[0], 1)

    @patch.object(cmd, 'GFile')
    def test_partial_download(self, gfile):
        gfile.return_value = Mock(download=Mock(return_value=['ok.bin']), failed=True)
        self.assertEqual(self.run_cli('download', 'url')[0], 1)
