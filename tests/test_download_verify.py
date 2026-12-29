import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from gfile import GFile


def _make_stream_response(headers, chunks=()):
    cm = MagicMock()
    resp = cm.__enter__.return_value
    resp.headers = headers
    resp.url = 'https://38.gigafile.nu/download.php?file=0301-test'
    resp.raise_for_status.return_value = None
    resp.iter_content.return_value = iter(chunks)
    return cm


def _make_download_page(name='video.mp4', size='5 B'):
    page = MagicMock()
    page.text = f'<span class="dl_size">{size}</span><span id="dl">{name}</span>'
    return page


class DownloadVerifyHardeningTest(unittest.TestCase):
    def test_get_download_page_handles_parse_returning_none(self):
        with tempfile.TemporaryDirectory() as directory:
            file_path = Path(directory) / 'video.mp4'
            file_path.write_bytes(b'video')

            gf = GFile(str(file_path), mute=True, verify=True)
            gf.data = {'url': 'https://38.gigafile.nu/0301-test', 'finished_at': 'now'}
            gf.parse_download_page = MagicMock(return_value=None)

            self.assertIsNone(gf.get_download_page())

    def test_get_download_page_rejects_html_error_response(self):
        with tempfile.TemporaryDirectory() as directory:
            file_path = Path(directory) / 'video.mp4'
            file_path.write_bytes(b'12345')

            gf = GFile(str(file_path), mute=True, verify=True)
            gf.data = {'url': 'https://38.gigafile.nu/0301-test', 'finished_at': 'now'}
            page = _make_download_page()
            html_err = _make_stream_response({
                'Content-Type': 'text/html; charset=UTF-8',
                'Content-Length': '5',
            })
            gf.session.get = MagicMock(side_effect=[page, html_err])

            self.assertIsNone(gf.get_download_page())

    def test_get_download_page_rejects_json_and_missing_disposition(self):
        with tempfile.TemporaryDirectory() as directory:
            file_path = Path(directory) / 'video.mp4'
            file_path.write_bytes(b'12345')

            for bad_headers in (
                {'Content-Type': 'application/json', 'Content-Disposition': 'attachment; filename="x.bin"', 'Content-Length': '5'},
                {'Content-Type': 'application/octet-stream', 'Content-Length': '5'},
            ):
                with self.subTest(headers=bad_headers):
                    gf = GFile(str(file_path), mute=True, verify=True)
                    gf.data = {'url': 'https://38.gigafile.nu/0301-test', 'finished_at': 'now'}
                    gf.session.get = MagicMock(side_effect=[_make_download_page(), _make_stream_response(bad_headers)])

                    self.assertIsNone(gf.get_download_page())

    def test_get_download_page_accepts_filename_star_disposition(self):
        with tempfile.TemporaryDirectory() as directory:
            file_path = Path(directory) / 'video.mp4'
            file_path.write_bytes(b'12345')

            url = 'https://38.gigafile.nu/0301-test'
            gf = GFile(str(file_path), mute=True, verify=True)
            gf.data = {'url': url, 'finished_at': 'now'}
            ok_resp = _make_stream_response({
                'Content-Type': 'application/octet-stream',
                'Content-Disposition': "attachment; filename*=UTF-8''video.mp4",
                'Content-Length': '5',
            })
            gf.session.get = MagicMock(side_effect=[_make_download_page(), ok_resp])

            self.assertEqual(gf.get_download_page(), url)

    def test_download_rejects_html_error_page_without_writing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            out_path = Path(directory) / 'video.mp4'
            gf = GFile('https://38.gigafile.nu/0301-test', progress=False)
            html_err = _make_stream_response(
                {'Content-Type': 'text/html; charset=utf-8', 'Content-Length': '20'},
                chunks=[b'<html>Expired</html>'],
            )
            gf.session.get = MagicMock(side_effect=[_make_download_page(), html_err])

            downloaded = gf.download(output=str(out_path))

            self.assertEqual(downloaded, [])
            self.assertFalse(out_path.exists())
            self.assertFalse(Path(str(out_path) + '.dl').exists())

    def test_download_rejects_aria2_html_error_page(self):
        with tempfile.TemporaryDirectory() as directory:
            out_path = Path(directory) / 'video.mp4'
            gf = GFile('https://38.gigafile.nu/0301-test', aria2='-x4 -s4')
            html_err = _make_stream_response({'Content-Type': 'text/html', 'Content-Length': '20'})
            gf.session.get = MagicMock(side_effect=[_make_download_page(), html_err])

            with patch('gfile.gfile.run') as mock_run:
                downloaded = gf.download(output=str(out_path))

            self.assertEqual(downloaded, [])
            mock_run.assert_not_called()

    @patch('gfile.gfile.run')
    def test_aria2_output_paths(self, run):
        with tempfile.TemporaryDirectory() as directory:
            for path in (Path('file.bin'), Path('sub dir/file.bin'), Path(directory) / 'file name.bin'):
                gf = GFile('https://38.gigafile.nu/0301-test', aria2='-x2')
                stream = _make_stream_response({'Content-Disposition': 'attachment; filename=test.bin'})
                gf.session.get = MagicMock(side_effect=[_make_download_page(), stream])
                self.assertEqual(gf.download(str(path)), [str(path)])
                args = run.call_args.args[0]
                self.assertEqual(args[args.index('-o') + 1], path.name)
                if path.parent == Path('.'):
                    self.assertNotIn('-d', args)
                else:
                    self.assertEqual(args[args.index('-d') + 1], str(path.parent))

    def test_invalid_filename_parameters(self):
        for value in ('filename=""', 'x-filename=test.bin'):
            response = MagicMock(headers={'Content-Disposition': 'attachment; ' + value})
            self.assertFalse(GFile._validate_download_response(response, 'test.bin'))

    def test_download_buffer_aliases(self):
        for options in ({'buffer_size': '64KiB'}, {'chunk_copy_size': '64KiB'}):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as directory:
                gf = GFile('https://38.gigafile.nu/0301-test', **options)
                stream = _make_stream_response({'Content-Disposition': 'attachment; filename=test.bin'}, [b'hello'])
                gf.session.get = MagicMock(side_effect=[_make_download_page(), stream])
                gf.download(str(Path(directory) / 'test.bin'))
                stream.__enter__.return_value.iter_content.assert_called_once_with(chunk_size=65536)
                self.assertEqual(gf.chunk_copy_size, gf.buffer_size)

    def test_download_handles_missing_content_length_without_key_error(self):
        with tempfile.TemporaryDirectory() as directory:
            out_path = Path(directory) / 'video.mp4'
            gf = GFile('https://38.gigafile.nu/0301-test', progress=False)
            ok_resp = _make_stream_response(
                {
                    'Content-Type': 'application/octet-stream',
                    'Content-Disposition': 'attachment; filename="video.mp4"',
                },
                chunks=[b'hel', b'lo'],
            )
            gf.session.get = MagicMock(side_effect=[_make_download_page(), ok_resp])

            downloaded = gf.download(output=str(out_path))

            self.assertEqual(downloaded, [str(out_path)])
            self.assertEqual(out_path.read_bytes(), b'hello')

    def test_download_does_not_report_corrupt_file_as_downloaded(self):
        with tempfile.TemporaryDirectory() as directory:
            out_path = Path(directory) / 'video.mp4'
            gf = GFile('https://38.gigafile.nu/0301-test', progress=False)
            short_resp = _make_stream_response(
                {
                    'Content-Type': 'application/octet-stream',
                    'Content-Disposition': 'attachment; filename="video.mp4"',
                    'Content-Length': '100',
                },
                chunks=[b'short'],
            )
            gf.session.get = MagicMock(side_effect=[_make_download_page(), short_resp])

            downloaded = gf.download(output=str(out_path))

            self.assertEqual(downloaded, [])
            self.assertFalse(out_path.exists())
            self.assertTrue(Path(str(out_path) + '.dl').exists())
