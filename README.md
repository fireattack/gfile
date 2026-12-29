[![PyPI Version](https://img.shields.io/pypi/v/gigafile.svg)](https://pypi.python.org/pypi/gigafile)

# gfile

A python CLI/module to download and upload from [gigafile](https://gigafile.nu/). Download links on `gigafile.nu` and `gigafile.jp` are both supported.

Note: PyPI package name is `gigafile` since `gfile` wasn't available. Both CLI and module names are still `gfile`.

A major update from [the original](https://github.com/Sraq-Zit/gfile). Highlights:

* Upload chunks in parallel and finish them in order.
* Recover masked download filenames.
* Some refactoring and QoL changes.

## Install
    $ pip install -U gigafile
or

    $ pip install -U git+https://github.com/fireattack/gfile.git

## Usage
### CLI
```bash
$ gfile upload path/to/file

$ gfile upload path/to/file --lifetime 30 --chunk-size 10MiB --thread-num 4

$ gfile download https://66.gigafile.nu/0320-b36ec21d4a56b143537e12df7388a5367

$ gfile -h
usage: Gfile [-h] [--version] [-p] [-o OUTPUT] [--aria2 [ARIA2]] [-n THREAD_NUM] [-s CHUNK_SIZE] [-m BUFFER_SIZE] [-t TIMEOUT]
             [-l LIFETIME] [-k KEY]
             [--mute] [--verify | --no-verify]
             {download,upload} file_or_url

positional arguments:
  {download,upload}     upload or download
  file_or_url           filename to upload or url to download

options:
  -h, --help            show this help message and exit
  --version             show version and exit
  -p, --hide-progress   hide progress bar
  -o OUTPUT, --output OUTPUT
                        output filename for download (default: use original name)
  --aria2 [ARIA2]       download with aria2. You can also specify optional arguments (default: "-x10 -s10", make sure to quote). `-o` is already
                        automatically included.
  -n THREAD_NUM, --thread-num THREAD_NUM
                        number of threads used for upload [default: 8]
  -s CHUNK_SIZE, --chunk-size CHUNK_SIZE
                        upload chunk size [default: 100MB]
  -m BUFFER_SIZE, --buffer-size BUFFER_SIZE, --copy-size BUFFER_SIZE
                        buffer size per upload worker and for direct downloads [default: 1MiB]
  -t TIMEOUT, --timeout TIMEOUT
                        specifies timeout time (in seconds) [default: 10]
  -l LIFETIME, --lifetime LIFETIME
                        retention in days or "max" for the longest supported lifetime [default: max]
  -k KEY, --key KEY, --password KEY
                        specifies the key/password for the file
  --mute                mute initial message and warnings (only the final result and errors will be shown)
  --verify              enable verification (default)
  --no-verify           disable verification
```

### Transfer options

* Uploads default to the longest retention period listed by GigaFile. Use `--lifetime 100` for the previous default. If the site list is unavailable, gfile falls back to 5, 7, 14, 30, 60, 100 and 150 days.
* `--chunk-size` sets the size of each upload request's file data. Workers read directly from disk and hold back the last byte of each request until the preceding chunk succeeds. Increasing the chunk size no longer allocates an entire chunk per worker.
* `--buffer-size` sets the file read buffer per upload worker and the block size for direct downloads. At the default of 1 MiB, eight active upload workers use up to 8 MiB for file buffers, plus other process memory. The old `--copy-size` and `-m` flags still work. aria2 manages its own buffers.
* Upload verification checks the remote file size by default. Use `--no-verify` to skip that check.

The CLI exits with code `0` on success, `1` on transfer or verification failure (including partial downloads), and `2` for invalid arguments.

### Module
#### Import
```py
from gfile import GFile
```
#### Download
```py
filenames = GFile('https://XX.gigafile.nu/YYY', buffer_size='1MiB').download()
```

#### Upload
```py
url = GFile('path/to/file', progress=True, lifetime='max').upload().get_download_page()
```

The Python API defaults to four workers and 10 MiB upload chunks. The CLI defaults to eight workers and 100 MiB chunks. Both default to a 1 MiB buffer for uploads and direct downloads. The old `chunk_copy_size` keyword still works. If both names are supplied, `buffer_size` takes precedence.

## Testing

Run `python -m pytest -q` for offline tests, including a local HTTP receiver that checks chunk order.

The live tests upload random data to GigaFile, download it again and compare SHA-256 hashes. Enable each test separately. The larger test is intended for release checks and transfers about 594 MiB in total.

```powershell
# 10 MiB, five chunks
$env:GFILE_LIVE_TEST = '1'
python -m pytest -qs tests/test_live_transfer.py -k upload_download
Remove-Item Env:GFILE_LIVE_TEST

# 297 MiB, 30 chunks, eight workers, five-day retention
$env:GFILE_LARGE_LIVE_TEST = '1'
python -m pytest -qs tests/test_live_transfer.py -k large
Remove-Item Env:GFILE_LARGE_LIVE_TEST
```
