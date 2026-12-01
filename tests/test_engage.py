import unittest
from datetime import datetime, timezone

from nara import engage

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)
CFG = {"account": "nara.mixmatch", "autoreply_days": 7, "autoreply_max_per_run": 2,
       "autoreply_max_comment_age_hours": 72, "timezone_offset_hours": 8, "timezone_label": "WITA",
       "engage_per_day": 15, "engage_max_post_age_hours": 72, "engage_keywords": ["ootd"]}
POST = {"id": "p1", "status": "posted", "threads_id": "ROOT", "reply_id": "LINKREPLY",
        "posted_at": "2026-12-01T00:37:14+00:00", "text": "pilih 1, 2, atau 3?",
        "reply_text": "📌Tops: https://shopee.co.id/ecinos.id\n\nLink toko biasa, bukan afiliasi",
        "products": [{"item": "Cargo", "url": "https://shopee.co.id/product/1/2"}]}


def c(cid, user, text, parent="ROOT", mine=False, ts="2026-12-01T05:00:00+0000"):
    return {"id": cid, "username": user, "text": text, "replied_to": {"id": parent},
            "is_reply_owned_by_me": mine, "timestamp": ts}


class FakeThreads:
    def __init__(self, convo):
        self.convo, self.sent = convo, []

    def conversation(self, mid):
        return self.convo

    def post(self, text, reply_to_id=None):
        self.sent.append((text, reply_to_id))
        return f"R{len(self.sent)}"


class AutoReplyTest(unittest.TestCase):
    def run_it(self, convo, answer, state=None, dry=False):
        th = FakeThreads(convo)
        state = state or {"handled": {}, "engage_seen": {}}
        notes = engage.run_autoreply(th, lambda prompt: answer, [dict(POST)], CFG, state,
                                     now=NOW, dry_run=dry, log=lambda m: None, pause=0)
        return th, state, notes

    def test_replies_to_new_comment_once(self):
        convo = [c("A", "budi", "aku pilih 2!")]
        th, state, _ = self.run_it(convo, {"action": "reply", "text": "2 emang paling santai ya"})
        self.assertEqual(th.sent, [("2 emang paling santai ya", "A")])
        th2, _, _ = self.run_it(convo, {"action": "reply", "text": "x"}, state=state)
        self.assertEqual(th2.sent, [])

    def test_skips_own_answered_others_and_old(self):
        convo = [c("A", "budi", "keren"), c("B", "nara.mixmatch", "makasih", parent="A", mine=True),
                 c("C", "sari", "setuju budi", parent="A"),
                 c("D", "lama", "halo", ts="2026-11-20T00:00:00+0000"),
                 c("E", "nara.mixmatch", "self", mine=True)]
        th, _, _ = self.run_it(convo, {"action": "reply", "text": "hai"})
        self.assertEqual(th.sent, [])

    def test_reply_to_naras_reply_and_link_reply(self):
        convo = [c("B", "nara.mixmatch", "makasih", mine=True), c("F", "sari", "linknya mana?", parent="LINKREPLY"),
                 c("G", "budi", "beneran?", parent="B")]
        th, _, _ = self.run_it(convo, {"action": "reply", "text": "iyaa"})
        self.assertEqual(sorted(r for _, r in th.sent), ["F", "G"])

    def test_unknown_url_rejected_and_label_added(self):
        th, state, _ = self.run_it([c("A", "x", "link?")], {"action": "reply", "text": "ini https://evil.com/a"})
        self.assertEqual(th.sent, [])
        self.assertEqual(state["handled"]["A"]["action"], "skip")
        th, _, _ = self.run_it([c("A", "x", "link?")],
                               {"action": "reply", "text": "ini kak https://shopee.co.id/product/1/2"})
        self.assertIn("bukan afiliasi", th.sent[0][0])

    def test_skip_and_dry_run(self):
        th, state, _ = self.run_it([c("A", "x", "follow aku")], {"action": "skip", "alasan": "spam"})
        self.assertEqual((th.sent, state["handled"]["A"]["action"]), ([], "skip"))
        th, state, notes = self.run_it([c("A", "x", "bagus")], {"action": "reply", "text": "makasih!"}, dry=True)
        self.assertEqual((th.sent, state["handled"]), ([], {}))
        self.assertTrue(notes[0].startswith("[uji]"))

    def test_run_limit(self):
        convo = [c(i, "u" + i, "hai") for i in "ABC"]
        th, _, notes = self.run_it(convo, {"action": "reply", "text": "halo"})
        self.assertEqual(len(th.sent), 2)

    def test_affiliate_links_labelled(self):
        post = dict(POST, products=[{"item": "Cargo", "url": "https://shopee.co.id/product/1/2",
                                     "affiliate_url": "https://s.shopee.co.id/abc"}])
        links = engage._allowed_links(post)
        self.assertEqual(links[0]["url"], "https://s.shopee.co.id/abc")
        text, problem = engage.check_reply("ini kak https://s.shopee.co.id/abc", links)
        self.assertIsNone(problem)
        self.assertTrue(text.endswith("(link afiliasi)"))
        self.assertIsNotNone(engage.check_reply("https://shopee.co.id/product/1/2", links)[1])

    def test_no_links_for_affiliate_posts(self):
        post = dict(POST, reply_text="link di sini (link afiliasi)")
        self.assertEqual(engage._allowed_links(post), [])


class EngageTest(unittest.TestCase):
    def test_render_and_filter(self):
        class T:
            def keyword_search(self, q, search_type, limit):
                return [{"id": "1", "username": "nara.mixmatch", "text": "own", "timestamp": "2026-12-01T00:00:00+0000"},
                        {"id": "2", "username": "ana", "text": "ootd kantor hari ini", "permalink": "https://t/2",
                         "timestamp": "2026-11-30T20:00:00+0000"},
                        {"id": "3", "username": "old", "text": "ootd", "timestamp": "2026-11-01T00:00:00+0000"}]

        class GH:
            def replace_engage_issue(self, title, body):
                self.title, self.body = title, body
                return 9

        gh, state = GH(), {"handled": {}, "engage_seen": {}}
        gen = lambda p: {"saran": [{"no": 1, "cocok": 5, "komentar": "blazer krem sama celana itu pas banget"}]}
        n = engage.run_engage(T(), gen, gh, CFG, state, now=NOW, log=lambda m: None)
        self.assertEqual(n, 9)
        self.assertIn("@ana", gh.body)
        self.assertIn("https://t/2", gh.body)
        self.assertIn("2", state["engage_seen"])
        self.assertEqual(gh.title, "Engagement harian Sel 1 Des")


if __name__ == "__main__":
    unittest.main()
