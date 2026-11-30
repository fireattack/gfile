import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, call

from gfile import GFile


class DownloadDomainTest(unittest.TestCase):
    def test_upload_verifies_and_prints_returned_domain(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / 'video.mp4'
            file.write_bytes(b'video')
            for domain in ('gigafile.nu', 'gigafile.jp'):
                with self.subTest(domain=domain):
                    host = f'https://38.{domain}'
                    url = f'{host}/0301-test'
                    gfile = GFile(str(file), mute=True)
                    gfile.data = {'url': url, 'finished_at': 'now'}
                    page, download = MagicMock(), MagicMock()
                    page.text = '<span class="dl_size">5 B</span><span id="dl">video.mp4</span>'
                    download.__enter__.return_value.headers = {'Content-Length': '5'}
                    gfile.session.get = MagicMock(side_effect=[page, download])

                    with redirect_stdout(io.StringIO()) as stdout:
                        self.assertEqual(gfile.get_download_page(), url)

                    self.assertEqual(stdout.getvalue().splitlines()[-1], url)
                    self.assertEqual(gfile.session.get.call_args_list, [
                        call(url),
                        call(f'{host}/download.php?file=0301-test', stream=True),
                    ])

    def test_download_opens_the_domain_supplied_by_the_caller(self):
        url = 'https://38.gigafile.nu/0301-test'
        gfile = GFile(url)
        gfile.session.get = MagicMock()
        gfile.session.get.return_value.text = (
            '<span class="dl_size">5 B</span><span id="dl">video.mp4</span>'
        )

        self.assertEqual(gfile.file_or_url, url)
        self.assertEqual(gfile.parse_download_page(gfile.file_or_url), [
            ('video.mp4', '5 B', '0301-test'),
        ])
        gfile.session.get.assert_called_once_with(url)
