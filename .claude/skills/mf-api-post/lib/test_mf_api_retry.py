"""401（トークン切れ）での更新とやり直し（A8）、読み取りの通信断のやり直し（B6）（2026-11-01、効率化レビュー）。"""
import io
import json
import unittest
import urllib.error
from unittest import mock

import mf_api
from mf_api import MfApiError


def _fake_response(payload):
    resp = mock.MagicMock()
    resp.read.return_value = json.dumps(payload).encode("utf-8")
    resp.__enter__.return_value = resp
    return resp


def _http_error(code):
    return urllib.error.HTTPError("u", code, "err", None, io.BytesIO(b"ng"))


class TestRefreshOn401(unittest.TestCase):
    def setUp(self):
        mf_api._TOKEN_SOURCE.clear()
        mf_api._TOKEN_LATEST.clear()
        mf_api._remember("creds.json", "old")
        self.addCleanup(mf_api._TOKEN_SOURCE.clear)
        self.addCleanup(mf_api._TOKEN_LATEST.clear)

    @mock.patch("mf_api.ensure_access_token")
    @mock.patch("mf_api.urllib.request.urlopen")
    def test_401なら1回だけ更新してやり直す(self, mock_urlopen, mock_ensure):
        def refresh(path, stale_token=None):
            self.assertEqual((path, stale_token), ("creds.json", "old"))
            return mf_api._remember("creds.json", "new")
        mock_ensure.side_effect = refresh
        mock_urlopen.side_effect = [_http_error(401), _fake_response({"ok": True})]
        self.assertEqual(mf_api._request("old", "/journals", sleep=lambda s: None),
                         {"ok": True})
        self.assertEqual(mock_urlopen.call_args_list[1][0][0].get_header("Authorization"), "Bearer new")

    @mock.patch("mf_api.ensure_access_token")
    @mock.patch("mf_api.urllib.request.urlopen")
    def test_再試行の回数が尽きた最後の試行の401でも更新して再送する(self, mock_urlopen, mock_ensure):
        mock_ensure.side_effect = lambda path, stale_token=None: mf_api._remember(path, "new")
        mock_urlopen.side_effect = [_http_error(401), _fake_response({"ok": True})]
        self.assertEqual(mf_api._request("old", "/journals", retries=0, sleep=lambda s: None), {"ok": True})
        self.assertEqual(mock_urlopen.call_args_list[1][0][0].get_header("Authorization"), "Bearer new")

    @mock.patch("mf_api.ensure_access_token")
    @mock.patch("mf_api.urllib.request.urlopen")
    def test_更新後も401なら止まる(self, mock_urlopen, mock_ensure):
        mock_ensure.side_effect = lambda path, stale_token=None: mf_api._remember(path, "new")
        mock_urlopen.side_effect = [_http_error(401), _http_error(401)]
        with self.assertRaises(MfApiError):
            mf_api._request("old", "/journals", sleep=lambda s: None)
        self.assertEqual(mock_ensure.call_count, 1)

    @mock.patch("mf_api.urllib.request.urlopen")
    def test_実行中に更新済みなら新しいトークンを使う(self, mock_urlopen):
        mf_api._remember("creds.json", "new")
        mock_urlopen.return_value = _fake_response({"ok": True})
        mf_api._request("old", "/journals", sleep=lambda s: None)
        self.assertEqual(mock_urlopen.call_args[0][0].get_header("Authorization"), "Bearer new")

    @mock.patch("mf_api.ensure_access_token")
    @mock.patch("mf_api.urllib.request.urlopen")
    def test_出どころの分からないトークンは更新しない(self, mock_urlopen, mock_ensure):
        mock_urlopen.side_effect = [_http_error(401)]
        with self.assertRaises(MfApiError):
            mf_api._request("unknown", "/journals", sleep=lambda s: None)
        mock_ensure.assert_not_called()


class TestNetworkRetry(unittest.TestCase):
    @mock.patch("mf_api.urllib.request.urlopen")
    def test_読み取りは通信断をやり直す(self, mock_urlopen):
        mock_urlopen.side_effect = [urllib.error.URLError("reset"), TimeoutError(), _fake_response({"ok": 1})]
        slept = []
        result = mf_api._request("t", "/journals", sleep=slept.append, retry_network=True)
        self.assertEqual(result, {"ok": 1})
        self.assertEqual(slept, [1.5, 3.0])

    @mock.patch("mf_api._request")
    def test_api_callは通信断のやり直しを有効にする(self, mock_request):
        mock_request.return_value = {}
        mf_api.api_call("t", "GET", "/journals")
        self.assertTrue(mock_request.call_args.kwargs.get("retry_network"))


if __name__ == "__main__":
    unittest.main()
