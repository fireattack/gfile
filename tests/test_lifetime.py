import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from gfile import GFile, cmd
from gfile.gfile import FALLBACK_LIFETIMES, GF_METER_JS_URL, _parse_lifetimes_from_js


SAMPLE_GF_METER_JS = """
/* ファイルの保持期限 */
!function($){
$(function(){
  var gf_lifetime = {
    default_file_lifetime: window.default_file_lifetime ?? 5,
    // 新保持期限
    lists : [
       // 3,
       5,
       7,
       14,
       /* 21, */
       30,
       60,
       100,
       150,
    ],
  };
});
}(jQuery);
"""


def _read_all(streamer):
    chunks = []
    while True:
        buf = streamer.read(65536)
        if not buf:
            break
        chunks.append(buf)
    return b''.join(chunks)


class UploadLifetimeTest(unittest.TestCase):
    def test_parse_lifetimes_strips_js_comments(self):
        self.assertEqual(_parse_lifetimes_from_js(SAMPLE_GF_METER_JS), [5, 7, 14, 30, 60, 100, 150])

    def test_parse_lifetimes_returns_none_when_missing(self):
        self.assertIsNone(_parse_lifetimes_from_js('var other = [1, 2, 3];'))

    def test_get_supported_lifetimes_uses_homepage_script_url(self):
        gf = GFile('dummy.bin', timeout=10, mute=True)
        resp = MagicMock()
        resp.text = 'var gf_lifetime = { lists: [5, 30, 200] };'
        resp.raise_for_status.return_value = None
        gf.session.get = MagicMock(return_value=resp)

        homepage = '<script src="https://src.gigafile.nu/js/gf_meter.js?20261221"></script>'
        result = gf.get_supported_lifetimes(homepage_html=homepage)

        self.assertEqual(result, [5, 30, 200])
        gf.session.get.assert_called_once_with('https://src.gigafile.nu/js/gf_meter.js?20261221', timeout=5)

    def test_get_supported_lifetimes_falls_back_on_error(self):
        gf = GFile('dummy.bin', timeout=10, mute=True)
        gf.session.get = MagicMock(side_effect=ConnectionError('offline'))

        result = gf.get_supported_lifetimes()

        self.assertEqual(result, FALLBACK_LIFETIMES)
        self.assertEqual(gf.session.get_adapter(GF_METER_JS_URL).max_retries.total, 0)
        gf.session.get.assert_called_once_with(GF_METER_JS_URL, timeout=5)

    def test_default_lifetime_uses_discovered_max(self):
        gf = GFile('dummy.bin', mute=True)
        gf.get_supported_lifetimes = MagicMock(return_value=[5, 200, 30])
        self.assertEqual(gf._resolve_lifetime(), '200')

    def test_max_lifetime_uses_highest_supported_value(self):
        gf = GFile('dummy.bin', lifetime='max', mute=True)
        resp = MagicMock()
        resp.text = SAMPLE_GF_METER_JS
        resp.raise_for_status.return_value = None
        gf.session.get = MagicMock(return_value=resp)

        self.assertEqual(gf._resolve_lifetime(), '150')

    def test_explicit_int_lifetime_is_validated_and_sent_in_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            file_path = Path(directory) / 'video.mp4'
            file_path.write_bytes(b'hello')

            gf = GFile(str(file_path), lifetime=150, chunk_size=1024, mute=True)
            homepage = MagicMock()
            homepage.text = (
                '<script src="https://src.gigafile.nu/js/gf_meter.js?1"></script>'
                'var server = "38.gigafile.nu";'
            )
            meter_js = MagicMock()
            meter_js.text = SAMPLE_GF_METER_JS
            meter_js.raise_for_status.return_value = None
            gf.session.get = MagicMock(side_effect=[homepage, meter_js])

            captured_body = []

            def fake_post(url, data, headers):
                captured_body.append(_read_all(data))
                resp = MagicMock()
                resp.json.return_value = {'status': 0, 'url': 'https://38.gigafile.nu/0301-ok'}
                return resp

            gf.session.post = MagicMock(side_effect=fake_post)

            gf.upload()

            self.assertEqual(len(captured_body), 1)
            self.assertIn(b'name="lifetime"\r\n\r\n150\r\n', captured_body[0])

    def test_unsupported_or_invalid_lifetime_raises_value_error(self):
        gf_bad = GFile('dummy.bin', lifetime=999, mute=True)
        gf_bad.session.get = MagicMock(side_effect=ConnectionError('offline'))
        with self.assertRaises(ValueError):
            gf_bad._resolve_lifetime()

        gf_str = GFile('dummy.bin', lifetime='forever', mute=True)
        with self.assertRaises(ValueError):
            gf_str._resolve_lifetime()

        gf_neg = GFile('dummy.bin', lifetime=-5, mute=True)
        with self.assertRaises(ValueError):
            gf_neg._resolve_lifetime()

    def test_cli_parses_lifetime_flag(self):
        fake_instance = MagicMock()
        fake_instance.upload.return_value = fake_instance
        with patch.object(cmd, 'GFile', return_value=fake_instance) as mock_gfile:
            with patch.object(sys, 'argv', ['gfile', 'upload', 'sample.bin']):
                cmd.main()
            self.assertEqual(mock_gfile.call_args.kwargs['lifetime'], 'max')
            with patch.object(sys, 'argv', ['gfile', '-l', '30', 'upload', 'sample.bin']):
                cmd.main()
            self.assertEqual(mock_gfile.call_args.kwargs['lifetime'], '30')
