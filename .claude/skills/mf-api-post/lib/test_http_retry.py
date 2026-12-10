"""http_retry（HTTPの再試行の共通部品、2026-11-02、効率化レビュー C）のテスト。"""
import io
import unittest
import urllib.error
import urllib.request
from unittest import mock

import http_retry


class Resp:
    def __init__(self, body=b"{}", status=200):
        self.body, self.status, self.headers = body, status, {"Content-Type": "application/json"}

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(b"err"))


def run(method, outcomes):
    calls = []

    def fake_open(req, timeout):
        calls.append(req.get_method())
        o = outcomes[len(calls) - 1]
        if isinstance(o, BaseException):
            raise o
        return o

    slept = []
    with mock.patch("urllib.request.urlopen", side_effect=fake_open):
        try:
            r = http_retry.open_with_retry(lambda: urllib.request.Request("https://x/", method=method),
                                           timeout=1, sleep=slept.append)
        except Exception as e:  # noqa: BLE001
            r = e
    return r, len(calls), slept


class TestRetry(unittest.TestCase):
    def test_読み取りは5xxと通信断をやり直す(self):
        r, n, slept = run("GET", [http_error(503), TimeoutError("t"), Resp(b"ok")])
        self.assertEqual((r[2], n), (b"ok", 3))
        self.assertEqual(len(slept), 2)

    def test_読み取りは429もやり直す(self):
        r, n, _ = run("GET", [http_error(429), Resp(b"ok")])
        self.assertEqual((r[2], n), (b"ok", 2))

    def test_読み取りでも400はやり直さない(self):
        r, n, _ = run("GET", [http_error(400)])
        self.assertIsInstance(r, urllib.error.HTTPError)
        self.assertEqual(n, 1)

    def test_書き込みは5xxと通信断をやり直さない(self):
        # 処理されたか分からないので、やり直すと二重の登録になりうる
        r, n, _ = run("POST", [http_error(500)])
        self.assertEqual((getattr(r, "code", None), n), (500, 1))
        r, n, _ = run("POST", [urllib.error.URLError("down")])
        self.assertIsInstance(r, urllib.error.URLError)
        self.assertEqual(n, 1)

    def test_書き込みも429はやり直す(self):
        r, n, _ = run("POST", [http_error(429), Resp(b"ok")])
        self.assertEqual((r[2], n), (b"ok", 2))

    def test_やり直しても駄目なら元の例外を投げる(self):
        r, n, slept = run("GET", [http_error(502)] * 4)
        self.assertEqual((getattr(r, "code", None), n, len(slept)), (502, 4, 3))


if __name__ == "__main__":
    unittest.main()
