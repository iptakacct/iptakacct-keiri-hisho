import os
import socket
import urllib.request

import pytest


def _blocked(what):
    def f(*a, **k):
        raise RealNetworkInTest(f"テスト中に本物の通信が呼ばれました: {what}（偽の送信役を渡していないテストがあります）")
    return f


class RealNetworkInTest(AssertionError):
    pass


def pytest_configure(config):
    """収集（import・パラメータの生成）より前に、本物の送信と通信を止める（2026-11-12、試験データが本物のグループに出た事故の再発防止）。
    テストが自分で偽物に差し替えていれば、そちらが優先される。"""
    os.environ["AI_HISHO_NO_REAL_SEND"] = "1"
    urllib.request.urlopen = _blocked("urllib.request.urlopen")
    socket.socket.connect = _blocked("socket.connect")
    socket.create_connection = _blocked("socket.create_connection")
