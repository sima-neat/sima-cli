import functools
import http.server
import threading
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch, MagicMock
import os

import pytest
from click.testing import CliRunner

from sima_cli.cli import main
from sima_cli.download import (
    download_file_from_url,
    download_folder_from_url,
)

class TestDownloader(unittest.TestCase):

    @patch("sima_cli.download.downloader.requests.Session")
    def test_download_file_success(self, mock_session_cls):
        # Simulate HEAD response
        mock_head_response = MagicMock()
        mock_head_response.headers = {'content-length': '9'}
        mock_head_response.raise_for_status = lambda: None

        # Simulate GET response
        mock_get_response = MagicMock()
        mock_get_response.iter_content = lambda chunk_size: [b"test data"]
        mock_get_response.headers = {'content-length': '9'}
        mock_get_response.status_code = 200
        mock_get_response.raise_for_status = lambda: None
        mock_get_response.__enter__.return_value = mock_get_response

        mock_session = mock_session_cls.return_value
        mock_session.head.return_value = mock_head_response
        mock_session.get.return_value = mock_get_response

        with TemporaryDirectory() as dest_folder:
            url = "https://127.0.0.1/sima/file.tar"
            downloaded_path = download_file_from_url(url, dest_folder)

            self.assertTrue(os.path.exists(downloaded_path))
            with open(downloaded_path, "rb") as f:
                self.assertEqual(f.read(), b"test data")

    def test_invalid_url_raises(self):
        with self.assertRaises(ValueError):
            download_file_from_url("https://example.com/", "somewhere")

    @patch("sima_cli.download.downloader.requests.Session")
    def test_skip_already_downloaded_file(self, mock_session_cls):
        with TemporaryDirectory() as dest_folder:
            test_file_path = os.path.join(dest_folder, "file.txt")

            # Create a complete file manually
            with open(test_file_path, "wb") as f:
                f.write(b"123456789")

            mock_head_response = MagicMock()
            mock_head_response.headers = {'content-length': '9'}
            mock_head_response.raise_for_status = lambda: None
            mock_session = mock_session_cls.return_value
            mock_session.head.return_value = mock_head_response

            url = "https://127.0.0.1/sima/file.txt"
            returned_path = download_file_from_url(url, dest_folder)

            self.assertEqual(returned_path, test_file_path)
            mock_session.get.assert_not_called()

    @patch("sima_cli.download.downloader.tls.request")
    def test_list_directory_files_parses_links(self, mock_get):
        from sima_cli.download.downloader import _list_directory_files

        # Simulated directory listing HTML
        mock_html = '''
            <a href="../">Parent</a>
            <a href="model1.onnx">model1.onnx</a>
            <a href="readme.txt">readme.txt</a>
            <a href="subfolder/">subfolder/</a>
        '''
        mock_get_response = MagicMock()
        mock_get_response.text = mock_html
        mock_get_response.headers = {"Content-Type": "text/html"}
        mock_get_response.raise_for_status = lambda: None
        mock_get_response.__enter__.return_value = mock_get_response
        mock_get.return_value = mock_get_response

        result = _list_directory_files("http://host/folder/")
        self.assertEqual(result, [
            "http://host/folder/model1.onnx",
            "http://host/folder/readme.txt"
        ])

    @patch("sima_cli.download.downloader.download_file_from_url")
    @patch("sima_cli.download.downloader._list_directory_files")
    def test_download_folder_from_url(self, mock_list_files, mock_download_file):
        mock_list_files.return_value = [
            "http://server/file1.txt",
            "http://server/file2.txt"
        ]
        mock_download_file.side_effect = (
            lambda url, dest, **_: os.path.join(dest, os.path.basename(url))
        )

        with TemporaryDirectory() as dest:
            downloaded = download_folder_from_url("http://server/", dest)

            self.assertEqual(len(downloaded), 2)
            self.assertIn(os.path.join(dest, "file1.txt"), downloaded)


class _FileHandler(http.server.SimpleHTTPRequestHandler):
    def send_head(self):
        if self.path.endswith("/broken.bin"):
            self.send_error(404)
            return None
        return super().send_head()

    def log_message(self, *args):
        pass


@pytest.fixture
def server(tmp_path):
    """Serve a folder the way `python3 -m http.server` does; broken.bin is listed but fails."""
    root = tmp_path / "srv"
    for name in ("models/a.bin", "models/b.bin", "my models/c.bin",
                 "partial/a.bin", "partial/broken.bin", "partial/z.bin"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(name)
    (root / "page.html").write_text("<html></html>")
    (root / "linked").mkdir()
    (root / "linked/a.bin").write_text("a")
    (root / "linked/index.html").write_text(
        '<a href="a.bin">a.bin</a> <a href="https://example.invalid/about">About</a>')
    (root / "colon").mkdir()
    (root / "colon/model:v2.onnx").write_text("m")
    (root / "colon/index.html").write_text(
        '<a href="model:v2.onnx">model:v2.onnx</a> <a href="mailto:support@example.invalid">Mail</a>')
    for name, href in (("anchor", "#top"), ("parent", ".."), ("self", ".")):
        (root / name).mkdir()
        (root / name / "a.bin").write_text("a")
        (root / name / "index.html").write_text(f'<a href="{href}">x</a> <a href="a.bin">a.bin</a>')
    httpd = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(_FileHandler, directory=str(root)))
    thread = threading.Thread(target=httpd.serve_forever)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    thread.join()
    httpd.server_close()


def _download(url, dest):
    result = CliRunner().invoke(main, ["download", url, "-d", str(dest)],
                                env={"SIMA_CLI_CHECK_FOR_UPDATE": "0"})
    return result, sorted(p.name for p in dest.iterdir()) if dest.exists() else []


def test_download_command_fails_when_url_is_missing(server, tmp_path):
    result, saved = _download(f"{server}/nosuch.bin", tmp_path / "out")
    assert result.exit_code == 1
    assert "Failed to download as folder" in result.output
    assert saved == []


def test_download_command_fails_when_a_folder_file_is_skipped(server, tmp_path):
    result, saved = _download(f"{server}/partial/", tmp_path / "out")
    assert result.exit_code == 1
    assert "1 of 3 files failed: broken.bin" in result.output
    assert "Folder download completed" not in result.output
    assert saved == ["a.bin", "z.bin"]


@pytest.mark.parametrize("path, files", [
    ("models", ["a.bin", "b.bin"]),
    ("models/", ["a.bin", "b.bin"]),
    ("my%20models", ["c.bin"]),
    ("my models", ["c.bin"]),
    ("linked/", ["a.bin"]),
    ("colon/", ["model:v2.onnx"]),
    ("anchor/", ["a.bin"]),
    ("parent/", ["a.bin"]),
    ("self/", ["a.bin"]),
])
def test_download_command_saves_folder_files(server, tmp_path, path, files):
    result, saved = _download(f"{server}/{path}", tmp_path / "out")
    assert result.exit_code == 0, result.output
    assert saved == files


@pytest.mark.parametrize("path", ["models/a.bin", "page.html"])
def test_download_command_saves_single_file(server, tmp_path, path):
    result, saved = _download(f"{server}/{path}", tmp_path / "out")
    assert result.exit_code == 0, result.output
    assert saved == [os.path.basename(path)]


if __name__ == "__main__":
    unittest.main()
