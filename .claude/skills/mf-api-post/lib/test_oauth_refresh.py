"""oauth_refresh（トークン更新の共通部品、2026-11-02、効率化レビュー C）のテスト。"""
import contextlib
import unittest

import oauth_refresh


class Err(Exception):
    pass


def needs_refresh(expires_at):
    return expires_at == "old"


@contextlib.contextmanager
def no_lock(name):
    yield


class Store:
    """認証情報のファイルの代わり。refresh_calls に使った refresh_token を記録する。"""

    def __init__(self, creds, on_load=None):
        self.creds = dict(creds)
        self.loads = 0
        self.saved = []
        self.on_load = on_load

    def load(self, path):
        self.loads += 1
        if self.on_load:
            self.on_load(self)
        return dict(self.creds)

    def save(self, path, data):
        self.saved.append(dict(data))
        self.creds = dict(data)


def merge(c, resp):
    return dict(c, access_token=resp["access_token"], refresh_token=resp["refresh_token"], expires_at="new")


def run(store, refresh, stale=None):
    return oauth_refresh.refresh_if_needed(
        "p", load=store.load, save=store.save,
        is_fresh=oauth_refresh.make_is_fresh(needs_refresh, stale), refresh=refresh, merge=merge,
        lock_name="x", errors=(Err,), lock=no_lock)


class TestRefresh(unittest.TestCase):
    def test_期限が遠ければ更新しない(self):
        s = Store({"access_token": "a1", "refresh_token": "r1", "expires_at": "new"})
        self.assertEqual(run(s, lambda c: self.fail("更新しない")), "a1")
        self.assertEqual(s.saved, [])

    def test_期限が近ければ更新して保存する(self):
        s = Store({"access_token": "a1", "refresh_token": "r1", "expires_at": "old"})
        used = []
        tok = run(s, lambda c: used.append(c["refresh_token"]) or {"access_token": "a2", "refresh_token": "r2"})
        self.assertEqual((tok, used, s.creds["refresh_token"]), ("a2", ["r1"], "r2"))

    def test_ロックを待つ間に先客が更新していればそれを使う(self):
        s = Store({"access_token": "a1", "refresh_token": "r1", "expires_at": "old"})

        def other_process(st):
            if st.loads == 2:  # ロックを取った後の読み直し
                st.creds = {"access_token": "a9", "refresh_token": "r9", "expires_at": "new"}
        s.on_load = other_process
        self.assertEqual(run(s, lambda c: self.fail("更新しない")), "a9")

    def test_更新に失敗しても先客が更新していれば乗り換える(self):
        s = Store({"access_token": "a1", "refresh_token": "r1", "expires_at": "old"})

        def refresh(c):
            s.creds = {"access_token": "a9", "refresh_token": "r9", "expires_at": "new"}  # 先客が勝った
            raise Err("invalid_grant")
        self.assertEqual(run(s, refresh), "a9")

    def test_先客の結果も期限が近ければ新しいrefresh_tokenで1回だけやり直す(self):
        s = Store({"access_token": "a1", "refresh_token": "r1", "expires_at": "old"})
        used = []

        def refresh(c):
            used.append(c["refresh_token"])
            if c["refresh_token"] == "r1":
                s.creds = {"access_token": "a8", "refresh_token": "r8", "expires_at": "old"}
                raise Err("invalid_grant")
            return {"access_token": "a3", "refresh_token": "r3"}
        self.assertEqual(run(s, refresh), "a3")
        self.assertEqual(used, ["r1", "r8"])

    def test_誰も更新していなければ本当の失効として投げる(self):
        s = Store({"access_token": "a1", "refresh_token": "r1", "expires_at": "old"})

        def refresh(c):
            raise Err("expired")
        with self.assertRaises(Err):
            run(s, refresh)
        self.assertEqual(s.saved, [])

    def test_stale_tokenは期限が遠くても更新する(self):
        s = Store({"access_token": "a1", "refresh_token": "r1", "expires_at": "new"})
        tok = run(s, lambda c: {"access_token": "a2", "refresh_token": "r2"}, stale="a1")
        self.assertEqual(tok, "a2")

    def test_access_tokenが無ければ更新する(self):
        s = Store({"refresh_token": "r1", "expires_at": "new"})
        self.assertEqual(run(s, lambda c: {"access_token": "a2", "refresh_token": "r2"}), "a2")


if __name__ == "__main__":
    unittest.main()
