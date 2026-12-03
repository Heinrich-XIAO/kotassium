import copy
import json
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playlist_sync import (
    digest, empty, from_links, ident, materialize, merge, op_add, op_drop,
    op_remove, op_save, parse, split, track_key, visible_tracks,
)

DESK = "https://open.spotify.com/playlist/PL1?si=desk"
PHONE = "https://open.spotify.com/playlist/PL1?si=phone"
PLAIN = "https://example.com/mix"
TITLES = ["A", "B", "C", "D", "E"]


def song(title, artist="x"):
    return {"t": title, "a": artist}


def titles(state, url):
    return sorted(t["t"] for t in visible_tracks(state, ident(url)))


def apply(state, delta):
    return merge(state, delta)


def random_replicas(rng, steps=40):
    urls = [DESK, PHONE, PLAIN]
    reps = [empty() for _ in range(3)]
    for _ in range(steps):
        r = rng.randrange(3)
        if rng.random() < 0.2:
            reps[r] = merge(reps[r], reps[rng.randrange(3)])
            continue
        s, url, now = reps[r], rng.choice(urls), rng.randint(1, 60) * 100
        kind = rng.randrange(4)
        if kind == 0:
            entry = {"name": "n", "tracks": [song(rng.choice(TITLES)) for _ in range(rng.randint(0, 4))]}
            delta = op_save(s, url, entry, now)
        elif kind == 1:
            delta = op_drop(s, url, now)
        elif kind == 2:
            delta = op_add(s, url, song(rng.choice(TITLES)), now)
            if delta is None:
                continue
        else:
            delta = op_remove(s, url, track_key(song(rng.choice(TITLES))), now)
        reps[r] = apply(s, delta)
    return reps


class LawsTest(unittest.TestCase):
    def test_merge_laws_and_split_roundtrip_on_random_states(self):
        rng = random.Random(7)
        saw_stray = False
        for _ in range(400):
            x, y, z = random_replicas(rng)
            self.assertEqual(merge(x, y), merge(y, x))
            self.assertEqual(merge(merge(x, y), z), merge(x, merge(y, z)))
            self.assertEqual(merge(x, x), x)
            self.assertEqual(merge(x, merge(x, y)), merge(x, y))
            for s in (x, y, z, merge(x, y)):
                self.assertEqual(from_links(*split(s)), s)
                self.assertEqual(parse(json.loads(json.dumps(s))), s)
                saw_stray = saw_stray or bool(split(s)[1]["strays"])
        self.assertTrue(saw_stray, "random runs never produced a stray playlist")

    def test_ops_do_not_mutate_inputs(self):
        s = merge(empty(), op_save(empty(), DESK, {"tracks": [song("A")]}, 1000))
        before = copy.deepcopy(s)
        merge(s, op_add(s, DESK, song("B"), 2000))
        op_save(s, DESK, {"tracks": [song("C")]}, 3000)
        materialize(s)
        split(s)
        self.assertEqual(s, before)


class ScenarioTest(unittest.TestCase):
    def base(self, *names):
        return merge(empty(), op_save(empty(), DESK, {"name": "Mix", "tracks": [song(n) for n in names]}, 1000))

    def test_concurrent_adds_on_both_devices_both_survive(self):
        s = self.base("C")
        desk = apply(s, op_add(s, DESK, song("A"), 2000))
        phone = apply(s, op_add(s, PHONE, song("B"), 2000))
        self.assertEqual(titles(merge(desk, phone), DESK), ["A", "B", "C"])

    def test_phone_removal_and_desktop_add_both_apply(self):
        s = self.base("A", "C")
        phone = apply(s, op_remove(s, PHONE, track_key(song("C")), 2000))
        desk = apply(s, op_add(s, DESK, song("D"), 2000))
        self.assertEqual(titles(merge(phone, desk), DESK), ["A", "D"])

    def test_delete_on_one_side_and_add_on_other_then_reimport_brings_it_back(self):
        s = self.base("A")
        desk = apply(s, op_drop(s, DESK, 3000))
        phone = apply(s, op_add(s, DESK, song("B"), 3000))
        merged = merge(desk, phone)
        self.assertEqual(materialize(merged), [])

        entry = {"name": "Mix", "tracks": [song("A")]}
        on_desk = apply(merged, op_save(merged, DESK, entry, 5000))
        self.assertEqual([r["url"] for r in materialize(on_desk)], [DESK])
        on_phone = apply(merged, op_save(merged, PHONE, entry, 5000))
        self.assertEqual([r["url"] for r in materialize(on_phone)], [PHONE])

    def test_reimport_via_other_si_link_keeps_manual_song_and_replaces_imports(self):
        s = self.base("T1", "T2")
        desk = apply(s, op_add(s, DESK, song("Manual"), 2000))
        phone = apply(s, op_save(s, PHONE, {"name": "Mix", "tracks": [song("T1"), song("T3")]}, 3000))
        self.assertEqual(titles(merge(desk, phone), DESK), ["Manual", "T1", "T3"])

    def test_same_playlist_imported_on_both_devices_is_one_entry(self):
        desk = merge(empty(), op_save(empty(), DESK, {"name": "Mix", "tracks": [song("T1")]}, 1000))
        phone = merge(empty(), op_save(empty(), PHONE, {"name": "Mix", "tracks": [song("T2")]}, 1100))
        rows = materialize(merge(desk, phone))
        self.assertEqual(len(rows), 1)
        self.assertEqual(titles(merge(desk, phone), DESK), ["T1", "T2"])

    def test_remove_then_readd_is_visible_again(self):
        s = self.base("A")
        s = apply(s, op_remove(s, DESK, track_key(song("A")), 2000))
        self.assertEqual(titles(s, DESK), [])
        s = apply(s, op_add(s, DESK, song("A"), 3000))
        self.assertEqual(titles(s, DESK), ["A"])

    def test_remove_wins_over_a_track_stamped_in_a_far_ahead_peers_future(self):
        peer = merge(empty(), op_save(empty(), DESK, {"tracks": [song("B")]}, 10 ** 9))
        local = merge(empty(), op_save(empty(), DESK, {"tracks": []}, 1000))
        local = merge(local, peer)
        self.assertEqual(titles(local, DESK), ["B"])
        local = apply(local, op_remove(local, DESK, track_key(song("B")), 1000))
        self.assertEqual(titles(local, DESK), [])


class ParseTest(unittest.TestCase):
    def raw(self, **overrides):
        i = ident(DESK)
        pl = {"mt": 5000, "meta": {"url": DESK, "name": "Mix"}, "tracks": {}}
        pl.update(overrides)
        return {"lists": {i: pl}}

    def test_rejects_non_dict_and_non_dict_sections(self):
        for bad in (None, [], "x"):
            with self.assertRaises(ValueError):
                parse(bad)
        with self.assertRaises(ValueError):
            parse({"lists": []})
        with self.assertRaises(ValueError):
            parse({"gone": None})

    def test_drops_javascript_cover_and_keeps_safe_one(self):
        bad = parse(self.raw(meta={"url": DESK, "cover": "javascript:alert(1)"}))
        self.assertNotIn("cover", bad["lists"][ident(DESK)]["meta"])
        good = parse(self.raw(meta={"url": DESK, "cover": "/cover/x.jpg"}))
        self.assertEqual(good["lists"][ident(DESK)]["meta"]["cover"], "/cover/x.jpg")

    def test_bools_are_not_stamps(self):
        s = parse({"lists": {}, "dead": {"k": True}, "gone": {"k": {"B|x": True}}})
        self.assertEqual(s, empty())
        pl = parse(self.raw(mt=True))
        self.assertEqual(pl["lists"], {})

    def test_oversize_strings_are_dropped(self):
        s = parse(self.raw(meta={"url": DESK, "name": "x" * 2001}))
        self.assertNotIn("name", s["lists"][ident(DESK)]["meta"])

    def test_track_keys_are_recomputed_and_extra_fields_removed(self):
        tracks = {"bogus": {"t": "B", "a": "x", "at": 6000, "pos": 0, "evil": 1}}
        s = parse(self.raw(tracks=tracks))
        self.assertEqual(list(s["lists"][ident(DESK)]["tracks"]), ["B|x"])
        self.assertNotIn("evil", s["lists"][ident(DESK)]["tracks"]["B|x"])

    def test_non_finite_pos_drops_track(self):
        s = parse(self.raw(tracks={"k": {"t": "B", "at": 6000, "pos": float("nan")}}))
        self.assertEqual(s["lists"][ident(DESK)]["tracks"], {})

    def test_roundtrip_through_json_is_identity(self):
        s = merge(empty(), op_save(empty(), DESK, {"name": "Mix", "tracks": [song("A"), song("B")]}, 1000))
        s = apply(s, op_remove(s, DESK, track_key(song("A")), 2000))
        self.assertEqual(parse(json.loads(json.dumps(s))), s)
        self.assertEqual(digest(parse(json.loads(json.dumps(s)))), digest(s))


class LegacyTest(unittest.TestCase):
    def test_legacy_entry_keeps_track_order(self):
        legacy = [{"url": DESK, "name": "Old", "ts": 1700000000, "count": 3, "partial": True,
                   "tracks": [{"t": "One", "a": "x"}, {"t": "Two", "a": "x"}, {"t": "Three", "a": "x"}]}]
        rows = materialize(from_links(legacy, None))
        self.assertEqual(len(rows), 1)
        self.assertEqual([t["t"] for t in rows[0]["tracks"]], ["One", "Two", "Three"])
        self.assertIs(rows[0]["partial"], True)
        self.assertEqual(rows[0]["mt"], 1700000000000)
        self.assertEqual(rows[0]["ts"], 1700000000)

    def test_legacy_entry_without_ts_or_mt_stays_alive(self):
        legacy = [{"url": "u-focus", "name": "Focus", "tracks": [{"t": "A", "a": "B"}]}]
        rows = materialize(from_links(legacy, None))
        self.assertEqual([r["name"] for r in rows], ["Focus"])
        self.assertEqual([t["t"] for t in rows[0]["tracks"]], ["A"])

    def test_entries_without_url_are_skipped_and_duplicates_combine(self):
        legacy = [{"name": "no url"},
                  {"url": DESK, "name": "Mix", "ts": 1, "tracks": [{"t": "A", "a": "x"}]},
                  {"url": PHONE, "name": "Mix", "ts": 2, "tracks": [{"t": "B", "a": "x"}]}]
        rows = materialize(from_links(legacy, None))
        self.assertEqual(len(rows), 1)
        self.assertEqual(sorted(t["t"] for t in rows[0]["tracks"]), ["A", "B"])


class IdentTest(unittest.TestCase):
    def test_spotify_share_tokens_are_ignored(self):
        self.assertEqual(ident(DESK), ident(PHONE))
        self.assertEqual(ident("https://open.spotify.com/intl-de/album/AL9?si=1"), "spotify:album:AL9")
        self.assertEqual(ident("  https://example.com/mix "), "https://example.com/mix")


if __name__ == "__main__":
    unittest.main()
