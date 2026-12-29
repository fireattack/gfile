import concurrent.futures
import functools
import math
import re
import threading
import time
import uuid
from datetime import datetime
from os import rename
from pathlib import Path
from subprocess import run
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from requests_toolbelt import MultipartEncoder
from tqdm import tqdm
from urllib3.util.retry import Retry

PRIMARY_DOMAIN = 'gigafile.nu'
DEFAULT_LIFETIME = 'max'
FALLBACK_LIFETIMES = [5, 7, 14, 30, 60, 100, 150]
GF_METER_JS_URL = f'https://src.{PRIMARY_DOMAIN}/js/gf_meter.js'


def _parse_lifetimes_from_js(js_text):
    cleaned = re.sub(r'/\*.*?\*/', '', js_text, flags=re.DOTALL)
    cleaned = re.sub(r'//.*', '', cleaned)
    m = re.search(r'\blists\s*:\s*\[([^\]]+)\]', cleaned)
    if not m:
        return None
    values = sorted({int(x) for x in re.findall(r'\d+', m.group(1)) if int(x) > 0})
    return values or None


def bytes_to_size_str(bytes):
   if bytes == 0:
       return "0B"
   units = ("B", "KB", "MB", "GB", "TB", "PB", "EB", "ZB", "YB")
   i = int(math.floor(math.log(bytes, 1024)))
   p = math.pow(1024, i)
   return f"{bytes/p:.02f} {units[i]}"


def size_str_to_bytes(size_str):
    if isinstance(size_str, int):
        return size_str
    m = re.search(r'^(?P<num>\d+) ?((?P<unit>[KMGTPEZY]?)(iB|B)?)$', size_str, re.IGNORECASE)
    if not m:
        raise ValueError(f'Invalid size: {size_str!r}')
    units = ("B", "K", "M", "G", "T", "P", "E", "Z", "Y")
    unit = (m['unit'] or 'B').upper()
    return int(math.pow(1024, units.index(unit)) * int(m['num']))


def requests_retry_session(
    retries=5,
    backoff_factor=0.2,
    status_forcelist=None, # (500, 502, 504)
    session=None,
):
    session = session or requests.Session()
    retry = Retry(
        total=retries,
        backoff_factor=backoff_factor,
        status_forcelist=status_forcelist,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    return session


class _ChunkReader:
    """Expose just one file range. MultipartEncoder expects len to decrease as it reads."""

    def __init__(self, source, start, length):
        self.source = source
        self.source.seek(start)
        self.len = length

    def read(self, size=-1):
        if size == 0 or not self.len:
            return b''
        data = self.source.read(self.len if size < 0 else min(size, self.len))
        if not data:
            raise EOFError('File ended during upload')
        self.len -= len(data)
        return data


class _OrderedEncoder(MultipartEncoder):
    def __init__(self, fields, upload, chunk_no, bar):
        super().__init__(fields)
        self.remaining = self.len
        self.upload = upload
        self.chunk_no = chunk_no
        self.bar = bar
        if bar is not None:
            bar.reset(total=self.len)

    def read(self, size=-1):
        if not self.remaining or size == 0:
            return b''

        # The server can finish at Content-Length, before requests asks for EOF.
        # Hold back one byte even when the body exactly fills a read buffer.
        upload = self.upload
        if self.remaining == 1 or size < 0:
            with upload._chunk_cond:
                upload._chunk_cond.wait_for(lambda: upload.failed or self.chunk_no == upload.current_chunk)
        else:
            size = min(size, self.remaining - 1)
        if upload.failed:
            raise RuntimeError('Upload aborted')

        data = super().read(size)
        self.remaining -= len(data)
        if self.bar is not None:
            self.bar.update(len(data))
        return data


class GFile:
    def __init__(self, file_or_url, progress=False, thread_num=4, chunk_size=1024*1024*10, chunk_copy_size=1024*1024, timeout=10,
                 aria2=False, key=None, mute=False, verify=True, retries=5, lifetime=None, buffer_size=None, **kwargs) -> None:
        self.file_or_url = file_or_url
        self.chunk_size = size_str_to_bytes(chunk_size)
        self.buffer_size = size_str_to_bytes(chunk_copy_size if buffer_size is None else buffer_size)
        if min(self.chunk_size, self.buffer_size, thread_num) <= 0:
            raise ValueError('Chunk size, buffer size and thread count must be positive.')
        self.thread_num = thread_num
        self.progress = progress
        self.data = None
        self.pbar = None
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self.session = requests_retry_session(retries=self.retries)
        self._no_retry = HTTPAdapter()
        self.session.request = functools.partial(self.session.request, timeout=self.timeout)
        self.cookies = None
        self.current_chunk = 0
        self._chunk_cond = threading.Condition()
        self._failed_event = threading.Event()
        self.aria2 = aria2
        self.mute = mute
        self.verify = verify
        self.key = key
        self.lifetime = DEFAULT_LIFETIME if lifetime is None else str(lifetime).strip().lower()
        if self.lifetime != 'max' and (not self.lifetime.isdecimal() or int(self.lifetime) <= 0):
            raise ValueError(f'Invalid lifetime: {lifetime!r}. Expected a positive number of days or "max".')
        self._resolved_lifetime = None
        self._upload_size = None


    @property
    def chunk_copy_size(self):
        return self.buffer_size

    @chunk_copy_size.setter
    def chunk_copy_size(self, value):
        self.buffer_size = size_str_to_bytes(value)


    def get_supported_lifetimes(self, homepage_html=None):
        js_url = GF_METER_JS_URL
        if homepage_html:
            m = re.search(r'src=["\']([^"\']*gf_meter\.js[^"\']*)["\']', homepage_html)
            if m:
                js_url = urljoin(f'https://{PRIMARY_DOMAIN}/', m.group(1))
        try:
            self.session.mount(js_url, self._no_retry)
            resp = self.session.get(js_url, timeout=min(self.timeout or 5, 5))
            resp.raise_for_status()
            lifetimes = _parse_lifetimes_from_js(resp.text)
            if lifetimes:
                return lifetimes
        except Exception as ex:
            if not self.mute:
                print(f'Warning: Failed to fetch supported lifetimes from {js_url}: {ex}')
        return list(FALLBACK_LIFETIMES)


    def _resolve_lifetime(self, homepage_html=None):
        supported = self.get_supported_lifetimes(homepage_html)
        if self.lifetime == 'max':
            return str(max(supported))
        days = int(self.lifetime)
        if days not in supported:
            raise ValueError(f'Unsupported lifetime: {days}. Supported values: {supported}')
        return str(days)


    @property
    def failed(self):
        return self._failed_event.is_set()


    def _abort_upload(self):
        self._failed_event.set()
        with self._chunk_cond:
            self._chunk_cond.notify_all()


    def upload_chunk(self, chunk_no, chunks):
        if self.failed:
            return
        bar = self.pbar[chunk_no % self.thread_num] if self.pbar else None
        if bar is not None:
            bar.desc = f'chunk {chunk_no + 1}/{chunks}'

        path = Path(self.file_or_url)
        start = chunk_no * self.chunk_size
        size = self._upload_size if self._upload_size is not None else path.stat().st_size
        length = min(self.chunk_size, size - start)
        if length <= 0:
            raise EOFError('File ended before the start of the chunk')
        fields = {
            "id": self.token,
            "name": path.name,
            "chunk": str(chunk_no),
            "chunks": str(chunks),
            "lifetime": self._resolved_lifetime or self._resolve_lifetime(),
        }

        for attempt in range(self.retries + 1):
            if self.failed:
                return
            try:
                with path.open('rb', buffering=self.buffer_size) as source:
                    fields["file"] = ("blob", _ChunkReader(source, start, length), "application/octet-stream")
                    body = _OrderedEncoder(fields, self, chunk_no, bar)
                    resp = self.session.post(f"https://{self.server}/upload_chunk.php", data=body,
                                             headers={"Content-Type": body.content_type})
                resp.raise_for_status()
                resp_data = resp.json()
                break
            except (requests.RequestException, ConnectionError, ValueError) as ex:
                if self.failed:
                    return
                if attempt == self.retries:
                    self._abort_upload()
                    raise
                if not self.mute:
                    print(ex)
                    print(f'Retrying chunk {chunk_no + 1}/{chunks} ({attempt + 1}/{self.retries})...')
                if self._failed_event.wait(min(0.5 * 2**attempt, 30)):
                    return

        if resp_data.get('status') != 0:
            self._abort_upload()
            raise RuntimeError(f'Chunk {chunk_no + 1}/{chunks} rejected: {resp_data}')
        with self._chunk_cond:
            if 'url' in resp_data:
                self.data = resp_data
            self.current_chunk += 1
            self._chunk_cond.notify_all()


    def upload(self):
        self.token = uuid.uuid1().hex
        self.pbar = None
        self.data = None
        self.current_chunk = 0
        self._failed_event.clear()
        self._upload_size = size = Path(self.file_or_url).stat().st_size
        if size == 0:
            self._abort_upload()
            print(f'ERROR: Cannot upload empty (0-byte) file: {self.file_or_url}')
            return self
        chunks = math.ceil(size / self.chunk_size)
        if not self.mute:
            print(f'Filesize {bytes_to_size_str(size)}, chunk size: {bytes_to_size_str(self.chunk_size)}, total chunks: {chunks}')

        homepage = self.session.get(f'https://{PRIMARY_DOMAIN}/')
        homepage.raise_for_status()
        server = re.search(r'var server = "(.+?)"', homepage.text)
        if not server:
            raise RuntimeError('No upload server found')
        self.server = server[1]
        self._resolved_lifetime = self._resolve_lifetime(homepage.text)
        # Only upload_chunk can rewind the body safely for a retry.
        self.session.mount(f'https://{self.server}/upload_chunk.php', self._no_retry)

        if self.progress:
            self.pbar = []
            for i in range(min(chunks, self.thread_num)):
                self.pbar.append(tqdm(total=size, unit="B", unit_scale=True, leave=False, unit_divisor=1024, ncols=100, position=i))

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=self.thread_num)
        futures = []
        try:
            # Upload the first chunk to set cookies before starting workers.
            self.upload_chunk(0, chunks)
            for i in range(1, chunks):
                futures.append(pool.submit(self.upload_chunk, i, chunks))
            for future in concurrent.futures.as_completed(futures):
                future.result()
        except (Exception, KeyboardInterrupt) as ex:
            # Wake waiting workers before shutdown waits for them.
            self._abort_upload()
            for future in futures:
                future.cancel()
            print('Upload cancelled.' if isinstance(ex, KeyboardInterrupt) else f'ERROR: Upload failed: {ex}')
            return self
        finally:
            pool.shutdown()
            if self.failed:
                self.data = None
            if self.pbar:
                # Only the top bar resets the cursor to column zero on close.
                for bar in reversed(self.pbar):
                    bar.close()

        if not self.data or 'url' not in self.data:
            print('ERROR: Something went wrong and upload failed. Returned data:', self.data)
            self._abort_upload()
            return self
        self.data['finished_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        return self # for chain


    @staticmethod
    def _parse_content_length(headers):
        lower = {k.lower(): v for k, v in headers.items()}
        raw = lower.get('content-length')
        if raw is None:
            return None
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return value if value >= 0 else None


    @staticmethod
    def _validate_download_response(response, name):
        response.raise_for_status()
        lower = {k.lower(): v for k, v in response.headers.items()}
        content_type = (lower.get('content-type') or '').split(';', 1)[0].strip().lower()
        if content_type.startswith('text/') or content_type == 'application/json':
            print(f'ERROR: Unexpected Content-Type {content_type!r} for {name}.')
            return False
        content_disposition = lower.get('content-disposition') or ''
        if not re.search(r'(?:^|;)\s*filename\*?\s*=\s*(?:"[^"]+"|[^"\s;]+)', content_disposition, re.IGNORECASE):
            print(f'ERROR: Missing filename in Content-Disposition for {name}.')
            return False
        return True


    def get_download_page(self):
        if not self.data or 'url' not in self.data:
            return
        uploaded_url = self.data['url']

        f = Path(self.file_or_url)
        f_size = f.stat().st_size
        if self.verify:
            if not self.mute:
                print(f"Check if the file {f.name} is uploaded successfully...")
            files_info = self.parse_download_page(uploaded_url)
            if not files_info:
                print(f"ERROR: Could not parse download page {uploaded_url} for verification.")
                return
            file_id = files_info[0][2]
            download_url = uploaded_url.rsplit('/', 1)[0] + '/download.php?file=' + file_id
            with self.session.get(download_url, stream=True) as r:
                if not self._validate_download_response(r, f.name):
                    return
                uploaded_size = self._parse_content_length(r.headers)
            if not uploaded_size or uploaded_size != f_size:
                print(f"ERROR: File size of {f.name} at {uploaded_url} mismatches: expected {f_size}, got {uploaded_size}.")
                print('This means the upload is corrupted. Please try again.')
                return
            if not self.mute:
                print(f"Uploaded file {f.name} is verified successfully.")

        print(f"Finished at {self.data['finished_at']}, filename: {f.name}, size: {bytes_to_size_str(f_size)}")
        print(uploaded_url)
        return uploaded_url


    def _fetch_real_filename(self, page_url, file_id, fallback_name):
        """Fetch the real filename when it's masked in the HTML."""
        try:
            timestamp = int(time.time() * 1000) # not really required, but just to be safe
            server_id, domain = urlsplit(page_url).hostname.split('.', 1)
            api_url = f'https://{server_id}x.{domain}/get_uploaded_file_name_jx.php?file={file_id}&_={timestamp}'
            r = self.session.get(api_url)
            r.raise_for_status()
            data = r.json()
            if 'filename' in data and data['filename']:
                return data['filename']
        except Exception as ex:
            if not self.mute:
                print(f'Warning: Failed to fetch real filename for {file_id}. Using fallback name. Error: {ex}')
        return fallback_name


    def parse_download_page(self, url):
        m = re.search(r'^https?://\d+\.gigafile\.(?:jp|nu)/([a-z0-9-]+)$', url)
        if not m:
            print(f'ERROR: Invalid URL: {url}. It should be a valid gigafile URL.')
            return
        file_id = m[1]
        r = self.session.get(url) # setup cookie
        files_info = []
        try:
            soup = BeautifulSoup(r.text, 'html.parser')
            if soup.select_one('#contents_matomete'):
                print('Matomete page (multiple files). Files will be downloaded one by one.')
                for ele in soup.select('.matomete_file'):
                    web_name = ele.select_one('.matomete_file_info > span:nth-child(2)').text.strip()
                    file_id = re.search(r'download\(\d+, *\'(.+?)\'', ele.select_one('.download_panel_btn_dl')['onclick'])[1]
                    size_str = re.search(r'（(.+?)）', ele.select_one('.matomete_file_info > span:nth-child(3)').text.strip())[1]
                    if '*' in web_name:
                        web_name = self._fetch_real_filename(r.url, file_id, web_name)
                    files_info.append((web_name, size_str, file_id))
            else:
                size_str = soup.select_one('.dl_size').text.strip()
                web_name = soup.select_one('#dl').text.strip()
                if '*' in web_name:
                    web_name = self._fetch_real_filename(r.url, file_id, web_name)
                files_info.append((web_name, size_str, file_id))
        except Exception as ex:
            print(f'ERROR: Failed to parse the page {url}.')
            print(ex)
            print('Please report it back to the developer.')
            return
        if len(files_info) > 1:
            print(f'Found {len(files_info)} files in the page.')
        return files_info


    def download(self, output=None):
        self._failed_event.clear()
        downloaded = []
        files_info = self.parse_download_page(self.file_or_url)
        if not files_info:
            self._failed_event.set()
            return downloaded
        for idx, (web_name, size_str, file_id) in enumerate(files_info, 1):
            print(f'Name: {web_name}, size: {size_str}, id: {file_id}')
            # only sanitize web filename. User provided output string(s) are on their own.
            if not output:
                filename = re.sub(r'[\\/:*?"<>|]', '_', web_name)
            else:
                if len(files_info) > 1:
                    # if there are more than one files, append idx to the filename
                    filename = output + f'_{idx}'
                else:
                    filename = output

            download_url = self.file_or_url.rsplit('/', 1)[0] + '/download.php?file=' + file_id
            if self.key:
                download_url += f'&dlkey={self.key}'
            if self.aria2:
                # resolve the redirect manually so aria2 get the correct cookies
                with self.session.get(download_url, stream=True) as response:
                    if not self._validate_download_response(response, web_name):
                        continue
                    aria2_url = response.url
                cookie_str = "; ".join([f"{cookie.name}={cookie.value}" for cookie in self.session.cookies])
                path = Path(filename)
                cmd = ['aria2c', aria2_url, '--header', f'Cookie: {cookie_str}', '-o', path.name]
                if path.parent != Path('.'):
                    cmd.extend(['-d', str(path.parent)])
                cmd.extend(self.aria2.split())
                run(cmd, check=True)
                downloaded.append(filename)
                continue

            temp = filename + '.dl'
            with self.session.get(download_url, stream=True) as r:
                if not self._validate_download_response(r, web_name):
                    continue
                filesize = self._parse_content_length(r.headers)
                desc = filename if len(filename) <= 20 else filename[:11] + '..' + filename[-7:]
                with open(temp, 'wb') as f, tqdm(total=filesize, unit='B', unit_scale=True,
                                                unit_divisor=1024, desc=desc, disable=not self.progress) as bar:
                    for chunk in r.iter_content(chunk_size=self.buffer_size):
                        f.write(chunk)
                        bar.update(len(chunk))

            actual = Path(temp).stat().st_size
            if filesize is None:
                print(f'No valid Content-Length. Downloaded {actual} bytes without a size check.')
            elif filesize != actual:
                print(f'ERROR: Expected {filesize} bytes, got {actual}. Incomplete download saved to {temp}.')
                continue
            else:
                print(f'Filesize check: expected: {filesize}; actual: {actual} Succeeded.')
            rename(temp, filename)
            downloaded.append(filename)
        if len(downloaded) != len(files_info):
            self._failed_event.set()
        return downloaded
