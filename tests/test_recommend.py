"""Tests for the Recommended feature's core (hifi_recommend.py).

Everything here is hermetic: an in-memory database, hand-made vectors, no
network and no embedding model. Covered:
  * the time decay (exact half-life, monotonic, frequency adds up);
  * what counts as a play;
  * the taste clusters (k follows the variety of the listening);
  * the ranking (relevance, diversity, per-artist cap, cluster quotas);
  * the exclusion of heard and dismissed albums;
  * the album key, the TF-IDF fallback and the WordPiece tokenizer.

Run with:  python3 tests/test_recommend.py
"""
import os
import re
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

import hifi_recommend as rec  # noqa: E402
from hifi_metadata import HttpError, OfflineError  # noqa: E402

DAY = 86400.0


def unit(v):
    return rec.l2_normalize(np.array(v, dtype=np.float32))


def blob(centre, n, spread=0.05, seed=0):
    rng = np.random.default_rng(seed)
    return rec.l2_normalize(np.array(centre, dtype=np.float32)
                            + rng.normal(0, spread, (n, len(centre))))


class DecayTestCase(unittest.TestCase):
    def test_half_life_is_exact(self):
        self.assertAlmostEqual(rec.decay_weight(0), 1.0)
        self.assertAlmostEqual(rec.decay_weight(rec.HALF_LIFE_DAYS), 0.5)
        self.assertAlmostEqual(rec.decay_weight(2 * rec.HALF_LIFE_DAYS), 0.25)
        self.assertAlmostEqual(rec.decay_weight(30, half_life=30), 0.5)

    def test_monotonic_and_positive(self):
        w = [rec.decay_weight(d) for d in (0, 1, 7, 30, 365, 3650)]
        self.assertEqual(w, sorted(w, reverse=True))
        self.assertTrue(all(x > 0 for x in w))

    def test_future_play_counts_as_today(self):
        self.assertEqual(rec.decay_weight(-5), 1.0)

    def test_frequency_and_recency_combine(self):
        now = 1_000 * DAY
        plays = ([{'ts': now, 'album_key': 'recent'}]
                 + [{'ts': now - 90 * DAY, 'album_key': 'old'}] * 3
                 + [{'ts': now - 900 * DAY, 'album_key': 'ancient'}] * 3)
        w = rec.play_weights(plays, now=now)
        self.assertAlmostEqual(w['recent'], 1.0)
        self.assertAlmostEqual(w['old'], 1.5)       # three half-weight plays
        self.assertLess(w['ancient'], 0.01)
        self.assertGreater(w['old'], w['recent'])


class PlayTrackerTestCase(unittest.TestCase):
    def feed(self, tr, samples):
        return [tr.feed(*s) for s in samples]

    def test_counts_once_after_thirty_seconds(self):
        tr = rec.PlayTracker()
        got = self.feed(tr, [('a', True, 300, t) for t in range(0, 121, 20)])
        self.assertEqual(got.count(True), 1)
        self.assertEqual(got.index(True), 2)        # 0 → 20 → 40 s heard

    def test_short_track_counts_at_half_length(self):
        tr = rec.PlayTracker()
        got = self.feed(tr, [('a', True, 40, t) for t in (0, 10, 20, 30)])
        self.assertEqual(got, [False, False, True, False])

    def test_skipped_track_is_not_a_play(self):
        tr = rec.PlayTracker()
        got = self.feed(tr, [('a', True, 300, 0), ('a', True, 300, 20),
                             ('b', True, 300, 25), ('b', True, 300, 45)])
        self.assertNotIn(True, got)

    def test_pause_and_stall_do_not_count(self):
        tr = rec.PlayTracker()
        got = self.feed(tr, [('a', True, 300, 0), ('a', False, 300, 20),
                             ('a', False, 300, 600), ('a', True, 300, 620),
                             ('a', True, 300, 5000)])     # collector stalled
        self.assertNotIn(True, got)
        # Only whole playing-to-playing intervals count: 0 → 20 ended paused.
        self.assertFalse(tr.feed('a', True, 300, 5020))   # 20 s heard
        self.assertTrue(tr.feed('a', True, 300, 5040))    # 40 s heard

    def test_same_track_again_after_another_counts_again(self):
        tr = rec.PlayTracker()
        seq = ([('a', True, 300, t) for t in (0, 20, 40)]
               + [('b', True, 300, t) for t in (60, 80, 100)]
               + [('a', True, 300, t) for t in (120, 140, 160)])
        self.assertEqual(self.feed(tr, seq).count(True), 3)


class KeyTestCase(unittest.TestCase):
    def test_editions_and_spelling_collapse(self):
        k = rec.album_key('Björk', 'Homogenic')
        self.assertEqual(k, rec.album_key('bjork', 'Homogenic (Deluxe Edition)'))
        self.assertEqual(k, rec.album_key('BJÖRK ', 'Homogenic [2015 Remaster]'))
        self.assertNotEqual(k, rec.album_key('Björk', 'Post'))

    def test_parenthesis_that_is_the_title_survives(self):
        self.assertNotEqual(rec.album_key('Sigur Rós', '( )'),
                            rec.album_key('Sigur Rós', 'Takk'))
        self.assertNotEqual(rec.album_key('X', 'Live (Paris)'),
                            rec.album_key('X', 'Live (Tokyo)'))


class ClusterTestCase(unittest.TestCase):
    def test_uniform_taste_is_one_cluster(self):
        X = blob([1, 0, 0, 0], 30)
        C, labels, cw = rec.taste_clusters(X, np.ones(30))
        self.assertEqual(C.shape[0], 1)
        self.assertAlmostEqual(float(cw.sum()), 1.0)

    def test_three_tastes_are_three_clusters(self):
        X = np.vstack([blob([1, 0, 0, 0], 12, seed=1),
                       blob([0, 1, 0, 0], 12, seed=2),
                       blob([0, 0, 1, 0], 12, seed=3)])
        C, labels, cw = rec.taste_clusters(X, np.ones(36))
        self.assertEqual(C.shape[0], 3)
        self.assertEqual(len({tuple(labels[i:i + 12]) for i in (0, 12, 24)}), 3)
        for i in (0, 12, 24):
            self.assertEqual(len(set(labels[i:i + 12])), 1)

    def test_k_is_bounded_by_the_amount_of_listening(self):
        X = np.vstack([blob(c, 2, seed=i) for i, c in enumerate(np.eye(6))])
        C, _, _ = rec.taste_clusters(X, np.ones(12))
        self.assertLessEqual(C.shape[0], 12 // rec.MIN_POINTS_PER_CLUSTER)
        many = np.vstack([blob(c, 8, seed=i) for i, c in enumerate(np.eye(8))])
        C, _, _ = rec.taste_clusters(many, np.ones(64))
        self.assertLessEqual(C.shape[0], rec.K_MAX)

    def test_cluster_weight_follows_play_weight(self):
        X = np.vstack([blob([1, 0, 0], 10, seed=1), blob([0, 1, 0], 10, seed=2)])
        w = np.array([9.0] * 10 + [1.0] * 10)
        C, labels, cw = rec.taste_clusters(X, w)
        self.assertEqual(C.shape[0], 2)
        self.assertAlmostEqual(float(cw[labels[0]]), 0.9, places=5)

    def test_deterministic(self):
        X = np.vstack([blob([1, 0, 0], 10, seed=1), blob([0, 1, 0], 10, seed=2)])
        a = rec.taste_clusters(X, np.ones(20))
        b = rec.taste_clusters(X, np.ones(20))
        self.assertTrue(np.array_equal(a[1], b[1]))


def cand(artist, album):
    return {'artist': artist, 'album': album}


class RankTestCase(unittest.TestCase):
    def test_closest_to_the_taste_comes_first(self):
        C = unit([1, 0, 0])[None, :]
        cands = [cand('Far', 'A'), cand('Near', 'B'), cand('Mid', 'C')]
        V = np.array([[0, 1, 0], [1, 0.05, 0], [1, 1, 0]], dtype=np.float32)
        got = rec.rank(V, cands, C, [1.0])
        self.assertEqual([i for i, _, _ in got], [1, 2, 0])
        self.assertGreater(got[0][1], got[1][1])

    def test_per_artist_cap(self):
        C = unit([1, 0])[None, :]
        cands = [cand('Same', f'Album {i}') for i in range(6)] + [cand('Other', 'X')]
        V = np.array([[1, 0.01 * i] for i in range(6)] + [[0.2, 1]], dtype=np.float32)
        got = rec.rank(V, cands, C, [1.0], max_per_artist=2)
        names = [cands[i]['artist'] for i, _, _ in got]
        self.assertEqual(names.count('Same'), 2)
        self.assertIn('Other', names)

    def test_source_cap_leaves_room_for_the_services(self):
        # The library sits closest to a taste read from the library itself.
        C = unit([1, 0])[None, :]
        cands = ([dict(cand(f'Own {i}', 'A'), source='library') for i in range(8)]
                 + [dict(cand(f'New {i}', 'B'), source='tidal') for i in range(8)])
        V = np.array([[1, 0.01 * i] for i in range(8)]
                     + [[1, 0.5 + 0.01 * i] for i in range(8)], dtype=np.float32)
        free = rec.rank(V, cands, C, [1.0], n=6)
        self.assertEqual({cands[i]['source'] for i, _, _ in free}, {'library'})
        caps = rec.source_caps(cands, n=6)
        self.assertEqual(caps, {'library': 1})
        got = [cands[i]['source'] for i, _, _ in rec.rank(V, cands, C, [1.0], n=6, source_caps=caps)]
        self.assertEqual(got.count('library'), 1)
        self.assertEqual(got.count('tidal'), 5)

    def test_source_cap_gives_way_when_the_others_run_dry(self):
        C = unit([1, 0])[None, :]
        cands = ([dict(cand(f'Own {i}', 'A'), source='library') for i in range(6)]
                 + [dict(cand('New', 'B'), source='qobuz')])
        V = np.array([[1, 0.01 * i] for i in range(7)], dtype=np.float32)
        got = rec.rank(V, cands, C, [1.0], n=6, source_caps=rec.source_caps(cands, n=6))
        self.assertEqual(len(got), 6)

    def test_source_caps(self):
        lib, q, t = ({'source': s} for s in ('library', 'qobuz', 'tidal'))
        self.assertEqual(rec.source_caps([lib, lib]), {})
        self.assertEqual(rec.source_caps([q, q]), {})
        self.assertEqual(rec.source_caps([lib, q, t], n=40), {'library': 8, 'qobuz': 16, 'tidal': 16})
        self.assertEqual(rec.source_caps([q, t], n=40), {'qobuz': 20, 'tidal': 20})

    def test_mmr_prefers_something_different(self):
        C = unit([1, 1, 0])[None, :]
        cands = [cand('A', '1'), cand('B', '2'), cand('C', '3')]
        V = np.array([[1, 0.9, 0], [1, 0.88, 0], [0.8, 1, 0.3]], dtype=np.float32)
        plain = rec.rank(V, cands, C, [1.0], n=2, lam=1.0)
        diverse = rec.rank(V, cands, C, [1.0], n=2, lam=0.3)
        self.assertEqual([i for i, _, _ in plain], [0, 1])
        self.assertEqual([i for i, _, _ in diverse], [0, 2])

    def test_every_taste_cluster_is_served(self):
        C = np.vstack([unit([1, 0]), unit([0, 1])])
        cands = ([cand(f'Rock {i}', 'r') for i in range(10)]
                 + [cand(f'Jazz {i}', 'j') for i in range(10)])
        V = np.vstack([blob([1, 0], 10, 0.02, 1), blob([0, 1], 10, 0.2, 2)])
        got = rec.rank(V, cands, C, [0.5, 0.5], n=8)
        per = [c for _, _, c in got]
        self.assertEqual(per.count(0), 4)
        self.assertEqual(per.count(1), 4)

    def test_quota_relaxes_when_a_cluster_runs_dry(self):
        C = np.vstack([unit([1, 0]), unit([0, 1])])
        cands = [cand(f'Rock {i}', 'r') for i in range(6)] + [cand('Jazz', 'j')]
        V = np.vstack([blob([1, 0], 6, 0.02, 1), unit([0, 1])[None, :]])
        got = rec.rank(V, cands, C, [0.5, 0.5], n=6)
        self.assertEqual(len(got), 6)

    def test_heard_and_dismissed_are_excluded(self):
        C = unit([1, 0])[None, :]
        cands = [cand('Heard', 'Old Friend (Deluxe Edition)'),
                 cand('Dismissed', 'No Thanks'), cand('New', 'Fresh')]
        V = np.array([[1, 0], [1, 0.01], [0.5, 1]], dtype=np.float32)
        db = rec.open_db(':memory:')
        rec.record_play(db, 'heard', 'Old Friend', 'Track 1')
        rec.dismiss(db, rec.album_key('Dismissed', 'No Thanks'))
        exclude = rec.heard_keys(db) | rec.dismissed_keys(db)
        got = rec.rank(V, cands, C, [1.0], exclude=exclude)
        self.assertEqual([cands[i]['artist'] for i, _, _ in got], ['New'])

    def test_same_album_from_two_sources_appears_once(self):
        C = unit([1, 0])[None, :]
        cands = [cand('Band', 'Record'), cand('band', 'Record [Remastered]'),
                 cand('Else', 'Thing')]
        V = np.array([[1, 0], [1, 0], [0.9, 0.3]], dtype=np.float32)
        got = rec.rank(V, cands, C, [1.0])
        self.assertEqual(sorted(i for i, _, _ in got), [0, 2])

    def test_nothing_in_nothing_out(self):
        self.assertEqual(rec.rank(np.zeros((0, 2)), [], unit([1, 0])[None, :], [1.0]), [])


class DatabaseTestCase(unittest.TestCase):
    def setUp(self):
        self.db = rec.open_db(':memory:')

    def row(self, artist, album, **kw):
        base = {'artist': artist, 'album': album, 'source': 'library',
                'play_kind': 'album_id', 'play_id': '1', 'score': 0.5, 'cluster': 0}
        base.update(kw)
        return base

    def test_list_is_replaced_and_ordered(self):
        rec.write_recommendations(self.db, [self.row('A', '1'), self.row('B', '2')])
        rec.write_recommendations(self.db, [self.row('C', '3', source='qobuz',
                                                     play_kind='url',
                                                     play_id='qobuz://album:9')])
        got = rec.read_recommendations(self.db)
        self.assertEqual([(r['artist'], r['play_kind'], r['play_id']) for r in got],
                         [('C', 'url', 'qobuz://album:9')])

    def test_dismiss_removes_now_and_is_remembered(self):
        rec.write_recommendations(self.db, [self.row('A', '1'), self.row('B', '2')])
        rec.dismiss(self.db, rec.album_key('A', '1'))
        self.assertEqual([r['artist'] for r in rec.read_recommendations(self.db)], ['B'])
        self.assertIn(rec.album_key('a', '1 (Deluxe Edition)'), rec.dismissed_keys(self.db))

    def test_block_artist_removes_now_and_is_remembered(self):
        rec.write_recommendations(self.db, [self.row('Opeth', 'Blackwater Park'),
                                            self.row('Opeth', 'Damnation'),
                                            self.row('Tool', 'Lateralus')])
        rec.block_artist(self.db, 'Opeth')
        # every album by the blocked artist is gone at once, others stay
        self.assertEqual([r['artist'] for r in rec.read_recommendations(self.db)], ['Tool'])
        # the artist is remembered by its normalized key, with its display name
        self.assertIn(rec.norm_text('Opeth'), rec.blocked_artist_keys(self.db))
        self.assertEqual([a['name'] for a in rec.blocked_artist_list(self.db)], ['Opeth'])

    def test_blocked_artist_matches_spelling_variants(self):
        rec.block_artist(self.db, 'Opeth')
        self.assertIn(rec.norm_text('OPETH'), rec.blocked_artist_keys(self.db))
        rec.write_recommendations(self.db, [self.row('opeth', 'Watershed')])
        # a later recommendation of the same artist (different casing) is pruned
        rec.block_artist(self.db, 'Opeth')
        self.assertEqual(rec.read_recommendations(self.db), [])

    def test_unblock_artist_forgets_it(self):
        rec.block_artist(self.db, 'Opeth')
        key = rec.norm_text('Opeth')
        rec.unblock_artist(self.db, key)
        self.assertNotIn(key, rec.blocked_artist_keys(self.db))
        self.assertEqual(rec.blocked_artist_list(self.db), [])

    def test_blank_artist_is_never_blocked(self):
        rec.block_artist(self.db, '   ')
        self.assertEqual(rec.blocked_artist_keys(self.db), set())

    def test_states(self):
        self.assertEqual(rec.history_state(self.db)['state'], 'few_plays')
        for i in range(rec.MIN_PLAYS):
            rec.record_play(self.db, 'A', 'B', f't{i}')
        st = rec.history_state(self.db)
        self.assertEqual((st['state'], st['plays'], st['needed']),
                         ('never_run', rec.MIN_PLAYS, rec.MIN_PLAYS))
        rec.write_recommendations(self.db, [self.row('C', '3')])
        self.assertEqual(rec.history_state(self.db)['state'], 'ok')


class VectorTestCase(unittest.TestCase):
    def test_tfidf_puts_like_with_like(self):
        X = rec.tfidf_vectors([
            'Pink Floyd; progressive rock, psychedelic rock; 1970s; England',
            'Genesis; progressive rock, art rock; 1970s; England',
            'Miles Davis; jazz, cool jazz, modal jazz; 1950s; United States',
            'John Coltrane; jazz, hard bop, modal jazz; 1960s; United States'])
        self.assertGreater(float(X[0] @ X[1]), float(X[0] @ X[2]))
        self.assertGreater(float(X[2] @ X[3]), float(X[1] @ X[3]))
        self.assertAlmostEqual(float(np.linalg.norm(X[0])), 1.0, places=5)

    def test_tfidf_survives_empty_input(self):
        X = rec.tfidf_vectors(['', ''])
        self.assertEqual(X.shape[0], 2)
        self.assertFalse(np.isnan(X).any())

    def test_wordpiece(self):
        vocab = ['[PAD]', '[UNK]', '[CLS]', '[SEP]', 'prog', '##ressive', 'rock',
                 ',', 'bjork', 'jazz']
        tok = rec.WordPiece(vocab)
        self.assertEqual(tok.encode('Progressive Rock, Björk'),
                         [2, 4, 5, 6, 7, 8, 3])
        self.assertEqual(tok.encode('zzz jazz'), [2, 1, 9, 3])
        self.assertEqual(len(tok.encode('rock ' * 500, max_len=16)), 16)
        ids, mask = tok.batch(['rock', 'progressive rock'])
        self.assertEqual(ids.shape, (2, 5))
        self.assertEqual(mask.tolist(), [[1, 1, 1, 0, 0], [1, 1, 1, 1, 1]])


class FakeEmbedder:
    """Stands in for the ONNX model: counts what it is asked to embed."""

    def __init__(self):
        self.seen = []

    def embed(self, texts):
        self.seen.extend(texts)
        return rec.l2_normalize(np.array(
            [[len(t), t.count('a') + 1, 1.0] for t in texts], dtype=np.float32))


class VectorsForTestCase(unittest.TestCase):
    def test_without_the_model_it_falls_back_to_tfidf(self):
        db = rec.open_db(':memory:')
        X, mode = rec.vectors_for(db, ['jazz trio', 'jazz quartet'], None)
        self.assertEqual(mode, 'tfidf')
        self.assertEqual(X.shape[0], 2)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM embeddings').fetchone()[0], 0)

    def test_model_missing_means_no_embedder(self):
        self.assertIsNone(rec.Embedder.load('/nonexistent/hifi-recommend'))

    def test_each_text_is_embedded_once_ever(self):
        db = rec.open_db(':memory:')
        emb = FakeEmbedder()
        X, mode = rec.vectors_for(db, ['alpha', 'banana', 'alpha'], emb)
        self.assertEqual(mode, 'model')
        self.assertEqual(sorted(emb.seen), ['alpha', 'banana'])
        self.assertTrue(np.allclose(X[0], X[2]))
        Y, _ = rec.vectors_for(db, ['banana', 'cherry', 'alpha'], emb)
        self.assertEqual(sorted(emb.seen), ['alpha', 'banana', 'cherry'])
        self.assertTrue(np.allclose(Y[0], X[1]))
        self.assertTrue(np.allclose(Y[2], X[0]))


class SettingsTestCase(unittest.TestCase):
    def test_defaults_are_complete(self):
        s = rec.clean_settings(None)
        self.assertTrue(s['enabled'])
        self.assertEqual(s['schedule'], {'mode': 'daily', 'days': [], 'time': '18:00'})
        self.assertEqual(s['sources'], list(rec.SOURCES))
        self.assertTrue(s['run_on_boot'])

    def test_run_on_boot_is_kept_and_toggled(self):
        self.assertFalse(rec.clean_settings({'run_on_boot': False})['run_on_boot'])
        self.assertFalse(rec.clean_settings({'run_on_boot': 0})['run_on_boot'])
        cur = rec.clean_settings({})
        self.assertFalse(rec.merge_settings(cur, {'run_on_boot': False})['run_on_boot'])
        # an unrelated change leaves it untouched
        self.assertTrue(rec.merge_settings(rec.clean_settings({'run_on_boot': True}),
                                           {'enabled': False})['run_on_boot'])

    def test_garbage_is_cleaned(self):
        s = rec.clean_settings({'enabled': 0, 'sources': ['tidal', 'napster'],
                                'schedule': {'mode': 'hourly', 'time': '25:99',
                                             'days': [1, 1, 9, 'x', True]},
                                'lastfm_key': ' ABCdef0123; rm '})
        self.assertFalse(s['enabled'])
        self.assertEqual(s['sources'], ['tidal'])
        self.assertEqual(s['schedule'], {'mode': 'daily', 'days': [1], 'time': '18:00'})
        self.assertEqual(s['lastfm_key'], 'ABCdef0123')

    def test_schedule_expression(self):
        mk = lambda **sch: {'schedule': sch}
        self.assertEqual(rec.schedule_oncalendar(mk(mode='daily', time='07:30')),
                         '*-*-* 07:30:00')
        self.assertEqual(rec.schedule_oncalendar(mk(mode='days', days=[5, 0], time='21:05')),
                         'Mon,Sat *-*-* 21:05:00')
        self.assertIsNone(rec.schedule_oncalendar(mk(mode='manual')))
        self.assertIsNone(rec.schedule_oncalendar(mk(mode='days', days=[])))
        self.assertIsNone(rec.schedule_oncalendar({'enabled': False}))

    def test_round_trip_on_disk(self):
        import stat
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'sub', 'recommend.json')
            self.assertEqual(rec.load_settings(path), rec.clean_settings({}))
            rec.save_settings({'enabled': False, 'lastfm_key': 'ab12'}, path)
            got = rec.load_settings(path)
            self.assertEqual((got['enabled'], got['lastfm_key']), (False, 'ab12'))
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)


class StatusTestCase(unittest.TestCase):
    def status(self, mode='play', **track):
        base = {'artist': 'Pink Floyd', 'album': 'Animals', 'title': 'Dogs',
                'duration': '1024.5', 'url': 'file:///music/dogs.flac', 'id': 7}
        base.update(track)
        return {'mode': mode, 'playlist_cur_index': '2', 'playlist_loop': [base]}

    def test_album_track(self):
        p = rec.play_from_status(self.status())
        self.assertEqual((p['artist'], p['album'], p['title'], p['source']),
                         ('Pink Floyd', 'Animals', 'Dogs', 'library'))
        self.assertTrue(p['playing'])
        self.assertEqual(p['duration'], 1024.5)
        self.assertFalse(rec.play_from_status(self.status(mode='pause'))['playing'])

    def test_sources(self):
        for url, want in (('qobuz://123.flac', 'qobuz'), ('tidal://9.flc', 'tidal'),
                          ('spotify://track:abc', 'spotty'), ('deezer://1.mp3', 'deezer'),
                          ('cdplay://3', 'cd'), ('', '')):
            self.assertEqual(rec.source_of_url(url), want)

    def test_radio_and_stopped_are_not_plays(self):
        self.assertIsNone(rec.play_from_status(self.status(album='', url='http://radio/x')))
        self.assertIsNone(rec.play_from_status(self.status(mode='stop')))
        self.assertIsNone(rec.play_from_status({'mode': 'play', 'playlist_loop': []}))
        self.assertIsNone(rec.play_from_status(None))

    def test_same_file_at_another_queue_position_is_another_listen(self):
        a = rec.play_from_status(self.status())
        b = rec.play_from_status(dict(self.status(), playlist_cur_index='5'))
        self.assertNotEqual(a['track'], b['track'])


class ScreenSettingsTestCase(unittest.TestCase):
    def test_dropin(self):
        self.assertIsNone(rec.schedule_dropin({'enabled': False}))
        self.assertIsNone(rec.schedule_dropin({'schedule': {'mode': 'manual'}}))
        text = rec.schedule_dropin({'schedule': {'mode': 'days', 'days': [0, 5], 'time': '21:05'}})
        self.assertIn('[Timer]\nOnCalendar=\nOnCalendar=Mon,Sat *-*-* 21:05:00\n', text)

    def test_key_never_shown(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            pub = rec.public_settings({'lastfm_key': 'abcdef0123'}, d)
            self.assertNotIn('lastfm_key', pub)
            self.assertNotIn('abcdef0123', repr(pub))
            self.assertEqual(pub['lastfm'], 'own')
            self.assertEqual(rec.public_settings({}, d)['lastfm'], 'none')
            with open(os.path.join(d, rec.LASTFM_KEY_FILE), 'w') as f:
                f.write('00ff')
            self.assertEqual(rec.public_settings({}, d)['lastfm'], 'project')

    def test_merge_keeps_what_was_not_sent(self):
        cur = {'enabled': True, 'lastfm_key': 'abc123', 'sources': ['library', 'tidal'],
               'schedule': {'mode': 'daily', 'time': '07:30'}}
        got = rec.merge_settings(cur, {'enabled': False})
        self.assertEqual((got['enabled'], got['lastfm_key'], got['sources'], got['schedule']['time']),
                         (False, 'abc123', ['library', 'tidal'], '07:30'))
        self.assertEqual(rec.merge_settings(cur, {'lastfm_key': ''})['lastfm_key'], '')
        self.assertEqual(rec.merge_settings(cur, {'lastfm_key': None})['lastfm_key'], 'abc123')
        self.assertEqual(rec.merge_settings(cur, 'junk'), rec.clean_settings(cur))


class FakeHttp:
    """hifi_metadata.HttpClient's get_json, answered from canned replies."""

    def __init__(self, known=(), offline=False, http_fail=(), bytag=()):
        self.known = {rec.norm_text(k): v for k, v in dict(known).items()}
        # genre/tag -> [artist names] that Last.fm's tag.gettopartists returns
        self.bytag = {rec.norm_text(k): list(v) for k, v in dict(bytag).items()}
        self.offline = offline
        # Artist names whose MusicBrainz lookup raises a transient HttpError,
        # like the real client does on a 503 whose retries are exhausted.
        self.http_fail = {rec.norm_text(n) for n in http_fail}
        self.urls = []

    def get_json(self, url, group='mb', **kw):
        import urllib.parse
        self.urls.append(url)
        if self.offline:
            raise OfflineError('no route')
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        if group == 'mb':
            name = q['query'][0][len('artist:"'):-1]
            if rec.norm_text(name) in self.http_fail:
                raise HttpError(503)
            k = self.known.get(rec.norm_text(name))
            if not k:
                return {'artists': []}
            return {'artists': [{'id': '00000000-0000-0000-0000-%012d' % k['n'],
                                 'name': name, 'country': k.get('country', ''),
                                 'type': 'Group', 'life-span': {'begin': k.get('begin', '')},
                                 'tags': [{'name': t, 'count': 5} for t in k.get('mbtags', [])]}]}
        if group == 'wikidata':
            n = int(q['query'][0].split('wdt:P434 "')[1][24:36])
            k = next(v for v in self.known.values() if v['n'] == n)
            return {'results': {'bindings': [{
                'genres': {'value': '|'.join(k.get('genres', []))},
                'infl': {'value': '|'.join(k.get('influences', []))},
                'd': {'value': k.get('about', '')}}]}}
        if group == 'lastfm':
            if q['method'][0] == 'tag.gettopartists':
                return {'topartists': {'artist': [{'name': n}
                                                  for n in self.bytag.get(rec.norm_text(q['tag'][0]), [])]}}
            k = self.known.get(rec.norm_text(q['artist'][0])) or {}
            if q['method'][0] == 'artist.gettoptags':
                return {'toptags': {'tag': [{'name': t, 'count': 50} for t in k.get('lfm', [])]}}
            return {'similarartists': {'artist': [{'name': s} for s in k.get('similar', [])]}}
        if group == 'deezer':
            # Free similar-artists source. `dz` in KNOWN lists Deezer "related"
            # names; an artist without it is simply unknown to Deezer.
            if '/search/artist' in url:
                name = q['q'][0]
                k = self.known.get(rec.norm_text(name))
                if not k or 'dz' not in k:
                    return {'data': []}
                return {'data': [{'id': k['n'] * 1000, 'name': name}]}
            m = re.search(r'/artist/(\d+)/related', url)
            aid = int(m.group(1)) if m else 0
            k = next((v for v in self.known.values() if v['n'] * 1000 == aid), {})
            return {'data': [{'name': s} for s in k.get('dz', [])]}
        if group == 'listenbrainz':
            # Open MBID-keyed similar-artists dataset. `lb` in KNOWN lists the
            # names (ranked); an artist without it is absent from the dataset.
            # The real endpoint returns a flat list sorted by score.
            n = int(q['artist_mbids'][0][-12:])
            k = next((v for v in self.known.values() if v['n'] == n), {})
            return [{'name': s, 'score': 9000 - i}
                    for i, s in enumerate(k.get('lb', []))]
        raise AssertionError(group)


KNOWN = {
    'Pink Floyd': {'n': 1, 'country': 'GB', 'begin': '1965', 'mbtags': ['progressive rock'],
                   'genres': ['psychedelic rock', 'art rock'], 'about': 'English rock band',
                   'lfm': ['seen live', 'classic rock'], 'similar': ['Camel', 'Genesis']},
    'Genesis': {'n': 2, 'country': 'GB', 'begin': '1967', 'mbtags': ['progressive rock'],
                'genres': ['art rock'], 'about': 'English rock band'},
    'Camel': {'n': 3, 'country': 'GB', 'begin': '1971', 'mbtags': ['progressive rock'],
              'genres': ['art rock']},
    'Miles Davis': {'n': 4, 'country': 'US', 'mbtags': ['jazz', 'cool jazz'],
                    'genres': ['modal jazz'], 'about': 'American jazz trumpeter'},
    'John Coltrane': {'n': 5, 'country': 'US', 'mbtags': ['jazz', 'hard bop'],
                      'genres': ['modal jazz'], 'about': 'American jazz saxophonist'},
}


class ProfileTestCase(unittest.TestCase):
    def test_sources_are_merged(self):
        p, found = rec.fetch_profile('Pink Floyd', FakeHttp(KNOWN), key='abc')
        self.assertTrue(found)
        self.assertEqual(p['country'], 'GB')
        self.assertEqual(p['decade'], '1960s')
        self.assertEqual(p['genres'], ['psychedelic rock', 'art rock'])
        self.assertEqual(p['tags'], ['progressive rock', 'classic rock'])   # no "seen live"
        self.assertEqual(p['related'][:2], ['Camel', 'Genesis'])
        self.assertEqual(p['about'], 'English rock band')

    def test_deezer_fills_related_without_lastfm(self):
        # The open fallback: no Last.fm key, Wikidata gives no influences, yet
        # Deezer supplies the similar artists the station needs to cross over.
        known = dict(KNOWN)
        known['The Strokes'] = {'n': 9, 'country': 'US', 'begin': '1998',
                                'genres': ['indie rock'],
                                'dz': ['Arctic Monkeys', 'Interpol', 'The Strokes', 'Franz Ferdinand']}
        p, found = rec.fetch_profile('The Strokes', FakeHttp(known))   # no key
        self.assertTrue(found)
        self.assertEqual(p['related'], ['Arctic Monkeys', 'Interpol', 'Franz Ferdinand'])  # self dropped

    def test_deezer_only_fills_the_gap(self):
        # When other sources already named related artists, Deezer only tops up
        # to MAX_RELATED and never duplicates a name already present.
        known = dict(KNOWN)
        known['Pink Floyd'] = dict(KNOWN['Pink Floyd'],
                                   dz=['Genesis', 'Yes', 'King Crimson'])   # Genesis overlaps
        p, _ = rec.fetch_profile('Pink Floyd', FakeHttp(known), key='abc')
        self.assertEqual(p['related'], ['Camel', 'Genesis', 'Yes', 'King Crimson'])

    def test_mb_failure_still_reaches_deezer_fallback(self):
        # MusicBrainz rate-limits hard (503/429). Such a transient failure must
        # NOT abort the profile: the Deezer related fallback still runs, so a
        # seed whose MB lookup is throttled still crosses over to similar
        # artists instead of collapsing to the seed alone.
        known = dict(KNOWN)
        known['Whitesnake'] = {'n': 11, 'country': 'GB',
                               'dz': ['Deep Purple', 'Rainbow', 'Dio']}
        http = FakeHttp(known, http_fail=['Whitesnake'])
        p, found = rec.fetch_profile('Whitesnake', http)   # MB raises HttpError(503)
        self.assertTrue(found)                             # found via Deezer, not MB
        self.assertEqual(p['related'], ['Deep Purple', 'Rainbow', 'Dio'])

    def test_listenbrainz_fills_related_when_deezer_is_empty(self):
        # A seed Deezer does not know (obscure outside the mainstream) still
        # crosses over: it has an MBID, so ListenBrainz's open dataset supplies
        # the similar artists. Without it the station would collapse to the seed.
        known = dict(KNOWN)
        known['Area'] = {'n': 20, 'country': 'IT', 'begin': '1972',
                         'lb': ['Banco', 'PFM', 'Osanna', 'Le Orme']}   # no 'dz'
        p, found = rec.fetch_profile('Area', FakeHttp(known))
        self.assertTrue(found)
        self.assertEqual(p['related'], ['Banco', 'PFM', 'Osanna', 'Le Orme'])

    def test_deezer_primary_listenbrainz_supplements(self):
        # Deezer stays primary; ListenBrainz tops up the remaining slots with
        # new names (deduped against Deezer's), never past MAX_RELATED.
        known = dict(KNOWN)
        known['Rush'] = {'n': 21, 'country': 'CA', 'begin': '1968',
                         'dz': ['Yes', 'Genesis'],
                         'lb': ['Genesis', 'Dream Theater', 'Kansas', 'Styx',
                                'Boston', 'Triumph', 'Saga', 'Journey', 'Toto']}
        p, _ = rec.fetch_profile('Rush', FakeHttp(known))
        self.assertEqual(p['related'],
                         ['Yes', 'Genesis', 'Dream Theater', 'Kansas', 'Styx',
                          'Boston', 'Triumph', 'Saga'])   # 'Genesis' from LB deduped
        self.assertEqual(len(p['related']), rec.MAX_RELATED)

    def test_listenbrainz_skipped_without_mbid(self):
        # No MBID (e.g. MusicBrainz throttled) -> ListenBrainz cannot be keyed
        # and is not consulted at all; Deezer remains the only fallback.
        known = dict(KNOWN)
        known['Vanadium'] = {'n': 22, 'country': 'IT',
                             'lb': ['Strana Officina', 'Death SS'],
                             'dz': ['Krokus']}
        http = FakeHttp(known, http_fail=['Vanadium'])     # MB 503 -> no mbid
        p, found = rec.fetch_profile('Vanadium', http)
        self.assertTrue(found)
        self.assertEqual(p['related'], ['Krokus'])         # LB not used
        self.assertFalse(any('listenbrainz' in u for u in http.urls))

    def test_no_key_no_lastfm(self):
        http = FakeHttp(KNOWN)
        p, _ = rec.fetch_profile('Pink Floyd', http)
        self.assertFalse(any('audioscrobbler' in u for u in http.urls))
        self.assertEqual(p['tags'], ['progressive rock'])

    def test_noncommercial_switch_removes_those_sources(self):
        old = rec.NONCOMMERCIAL_SOURCES
        rec.NONCOMMERCIAL_SOURCES = False
        try:
            self.assertEqual(rec.lastfm_key({'lastfm_key': 'abc'}), '')
            p, found = rec.fetch_profile('Pink Floyd', FakeHttp(KNOWN))
            self.assertEqual(p['tags'], [])
            self.assertEqual(p['genres'], ['psychedelic rock', 'art rock'])   # CC0 stays
            self.assertTrue(found)
        finally:
            rec.NONCOMMERCIAL_SOURCES = old

    def test_key_order_user_then_project_then_none(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(rec.lastfm_key({}, d), '')
            with open(os.path.join(d, rec.LASTFM_KEY_FILE), 'w') as f:
                f.write('00ff00ff\n')
            self.assertEqual(rec.lastfm_key({}, d), '00ff00ff')
            self.assertEqual(rec.lastfm_key({'lastfm_key': 'aa11'}, d), 'aa11')

    def test_enrich_caches_limits_and_remembers_unknowns(self):
        db = rec.open_db(':memory:')
        http = FakeHttp(KNOWN)
        have, n = rec.enrich(db, ['Pink Floyd', 'Nobody Band', 'Genesis'], http, limit=2, now=1000)
        self.assertEqual((sorted(have), n), (['pink floyd'], 2))
        calls = len(http.urls)
        have, n = rec.enrich(db, ['Pink Floyd', 'Nobody Band', 'Genesis'], http, now=2000)
        self.assertEqual((sorted(have), n), (['genesis', 'pink floyd'], 1))
        self.assertEqual(len(http.urls), calls + 4)      # only Genesis: MB + Wikidata + Deezer + ListenBrainz
        late = 2000 + (rec.PROFILE_RETRY_DAYS + 1) * DAY
        _, n = rec.enrich(db, ['Nobody Band'], http, now=late)
        self.assertEqual(n, 1)                           # unknown: asked again later

    def test_load_profiles_refetches_incomplete_and_future_rows(self):
        # A cached profile is kept for the full TTL only when it is complete
        # (found AND has a related graph). A found-but-related-empty row
        # (cached before the Deezer fallback existed, or while every source was
        # dry) is retried on the short RETRY cycle so it can pick up a related
        # graph; a row with a future fetched_at (a wrong clock when written) is
        # nonsensical and must be refetched too.
        import json
        db = rec.open_db(':memory:')

        def put(name, related, found, age_days, now):
            data = json.dumps({'genres': [], 'tags': [], 'related': related,
                               'country': '', 'decade': '', 'about': ''})
            db.execute('INSERT OR REPLACE INTO artist_info '
                       '(name_key, name, data, found, fetched_at) VALUES (?,?,?,?,?)',
                       (rec.norm_text(name), name, data if found else '{}',
                        found, now - age_days * DAY))

        now = 1_000_000.0
        put('Complete', ['A', 'B'], 1, 10, now)                    # has related, fresh
        put('Empty Fresh', [], 1, rec.PROFILE_RETRY_DAYS - 1, now)  # empty, within retry
        put('Empty Old', [], 1, rec.PROFILE_RETRY_DAYS + 1, now)    # empty, past retry
        put('Future', ['A'], 1, -5, now)                           # fetched in the future
        names = ['Complete', 'Empty Fresh', 'Empty Old', 'Future', 'Unknown']
        have, stale = rec.load_profiles(db, names, now=now)
        self.assertEqual(sorted(have), ['complete', 'empty fresh', 'empty old', 'future'])
        self.assertEqual(stale, {'empty old', 'future', 'unknown'})

    def test_offline_stops_at_once_and_keeps_the_key_out_of_the_log(self):
        db = rec.open_db(':memory:')
        http = FakeHttp(KNOWN, offline=True)

        class Log:
            lines = []

            def info(self, fmt, *a):
                self.lines.append(fmt % a)
        have, n = rec.enrich(db, ['Pink Floyd', 'Genesis'], http, key='SECRETKEY', log=Log())
        self.assertEqual((have, n, len(http.urls)), ({}, 0, 1))
        self.assertNotIn('SECRETKEY', ' '.join(Log.lines))
        self.assertEqual(db.execute('SELECT COUNT(*) FROM artist_info').fetchone()[0], 0)

    def test_enrich_survives_throttled_musicbrainz(self):
        # A MusicBrainz 503 is swallowed inside fetch_profile now, so a throttled
        # artist is NOT skipped: the Deezer fallback still gives it a related
        # graph, it is enriched and cached, and the run keeps going.
        db = rec.open_db(':memory:')
        known = dict(KNOWN)
        known['Genesis'] = dict(KNOWN['Genesis'], dz=['Yes', 'Camel', 'Marillion'])
        http = FakeHttp(known, http_fail=['Genesis'])
        lines = []

        class Log:
            def info(self, fmt, *a):
                lines.append(fmt % a)
        have, n = rec.enrich(db, ['Pink Floyd', 'Genesis', 'Camel'], http, log=Log())
        self.assertEqual((sorted(have), n), (['camel', 'genesis', 'pink floyd'], 3))
        self.assertEqual(have['genesis']['related'], ['Yes', 'Camel', 'Marillion'])
        self.assertEqual(db.execute('SELECT COUNT(*) FROM artist_info').fetchone()[0], 3)
        self.assertEqual(lines, [])                       # throttling is not a stop

    def test_enrich_does_not_bail_out_on_a_throttle_storm(self):
        # Even if MusicBrainz 503s for every artist, the run no longer gives up:
        # each profile falls back to its other sources, so the station is built
        # from whatever is reachable instead of collapsing. Only a dead network
        # stops a run (see test_offline_stops_at_once_and_keeps_the_key_out...).
        db = rec.open_db(':memory:')
        names = ['Fail%d' % i for i in range(rec.MAX_NEW_PROFILES + 2)]
        http = FakeHttp(KNOWN, http_fail=names)
        lines = []

        class Log:
            def info(self, fmt, *a):
                lines.append(fmt % a)
        _, n = rec.enrich(db, names, http, log=Log())
        self.assertEqual(lines, [])                       # a 503 storm is never a stop
        self.assertEqual(n, rec.MAX_NEW_PROFILES)         # spends the budget, no early bail

    def test_describe(self):
        p, _ = rec.fetch_profile('Pink Floyd', FakeHttp(KNOWN), key='k')
        text = rec.describe('Pink Floyd', p, genres=['Rock'], year=1977)
        self.assertEqual(text, 'Pink Floyd; rock, psychedelic rock, art rock, progressive rock, '
                               'classic rock; 1960s; GB; related: Camel, Genesis; English rock band')
        self.assertEqual(rec.describe('Unknown', None, ['Folk'], 1999), 'Unknown; folk; 1990s')
        self.assertEqual(rec.describe('Unknown'), 'Unknown')


class FakeLyrion:
    """rpc(player, command) over a tiny library and two streaming plugins."""

    def __init__(self, albums, signed_in=('qobuz', 'tidal')):
        self.albums = albums             # (id, artist, album, genre)
        self.signed_in = signed_in
        self.qobuz_recent = ['halo']
        self.calls = []
        # service -> {'albums': [(album, artist)], 'artists': [name],
        #             'history': [(title, artist)]}: what the account marked
        self.account = {}
        self.strings = {'ALBUMS': 'Album', 'ARTISTS': 'Artisti',
                        'PLUGIN_QOBUZ_USER_FAVORITES': 'I miei preferiti',
                        'PLUGIN_QOBUZ_RELEASES': 'Uscite',
                        'PLUGIN_DEEZER_COLLECTION': 'La mia raccolta',
                        'PLUGIN_DEEZER_HISTORY': 'Cronologia di ascolto'}
        self.catalog = {
            'Camel': ['Mirage', 'Moonmadness'],
            'Pink Floyd': ['Animals', 'Meddle'],
            'Genesis': ['Foxtrot'],
        }

    def __call__(self, player, cmd):
        self.calls.append((player, list(cmd)))
        if cmd[0] == 'players':
            return {'players_loop': [{'playerid': 'aa:bb', 'ip': '127.0.0.1:4321'}]}
        if cmd[0] == 'genres':
            names = sorted({a[3] for a in self.albums})
            return {'genres_loop': [{'id': i, 'genre': g} for i, g in enumerate(names)]}
        if cmd[0] == 'albums':
            names = sorted({a[3] for a in self.albums})
            rows = self.albums
            for c in cmd:
                if str(c).startswith('genre_id:'):
                    rows = [a for a in rows if a[3] == names[int(str(c)[9:])]]
            return {'albums_loop': [{'id': a[0], 'artist': a[1], 'album': a[2], 'year': 1975,
                                     'artwork_track_id': 'art%s' % a[0]} for a in rows]}
        if cmd[0] == 'pref':
            if len(cmd) >= 3 and cmd[1] == 'plugin.qobuz:qobuz_recent_search' and cmd[2] != '?':
                self.qobuz_recent = list(cmd[2])     # set the whole array back
                return {}
            return {'_p2': list(self.qobuz_recent)}
        if cmd[0] == 'getstring':
            # a token Lyrion does not know comes back as it went in
            return {t: self.strings.get(t, t) for t in cmd[1].split(',')}
        if cmd[:2] == ['qobuz', 'recentsearches']:
            del self.qobuz_recent[int(cmd[2].split(':')[1])]
            return {}
        if cmd[0] in ('qobuz', 'tidal', 'spotty', 'deezer') and cmd[1] == 'items':
            return self.plugin(cmd[0], {str(c).split(':', 1)[0]: str(c).split(':', 1)[1]
                                        for c in cmd[4:]})
        raise AssertionError(cmd)

    def plugin(self, service, a):
        if service not in self.signed_in:
            return {'loop_loop': [{'id': '0', 'name': 'Please sign in', 'type': 'textarea'}]}
        item, term = a.get('item_id'), a.get('search')
        mine = self.account.get(service, {})
        albums = {'item_loop': [{'text': '%s\n%s' % row} for row in mine.get('albums', [])]}
        artists = {'item_loop': [{'text': n} for n in mine.get('artists', [])]
                   or [{'text': 'Nothing here yet', 'type': 'text'}]}
        if service == 'deezer':
            if item is None:
                return {'loop_loop': [{'id': '0', 'name': 'Home', 'type': 'link'},
                                      {'id': '3', 'name': 'La mia raccolta', 'type': 'outline'},
                                      {'id': '8', 'name': 'Cronologia di ascolto', 'type': 'link'}]}
            if item == '3':
                return {'loop_loop': [{'id': '3.0', 'name': 'Playlist', 'type': 'link'},
                                      {'id': '3.1', 'name': 'Album', 'type': 'link'},
                                      {'id': '3.3', 'name': 'Artisti', 'type': 'link'}]}
            if item == '8':
                return {'item_loop': [{'text': '%s\n%s' % row} for row in mine.get('history', [])]}
            return {'3.1': albums, '3.3': artists}[item]
        if service == 'qobuz':
            if item is None:
                return {'loop_loop': [{'id': '0', 'name': 'Cerca', 'type': 'link'},
                                      {'id': '5', 'name': 'I miei preferiti', 'type': 'link'}]}
            if item == '5':
                return {'loop_loop': [{'id': '5.0', 'name': 'Artisti'}, {'id': '5.1', 'name': 'Uscite'},
                                      {'id': '5.2', 'name': 'Brani'}]}
            if item in ('5.0', '5.1'):
                return artists if item == '5.0' else albums
            if item == '0':
                return {'loop_loop': [{'id': '0.0', 'name': 'New search', 'type': 'search'}]}
            if item == '0.0':
                self.qobuz_recent.append(term)
                self.term = term
                return {'loop_loop': [{'id': 'q.albums', 'name': 'Uscite',
                                       'image': 'html/images/albums.png'}]}
            return {'item_loop': [
                {'text': '%s\n%s (1974)' % (t, self.term), 'presetParams': None,
                 'icon': '/imageproxy/https%%3A%%2F%%2Fstatic.qobuz.com%%2Fcovers%%2Fab%%2Fq%dx_600.jpg/image.jpg' % i}
                for i, t in enumerate(self.catalog.get(self.term, []))]
                + [{'text': 'Tribute\nSomebody Else', 'icon': '/x/zz9_600.jpg'}]}
        if item is None:
            return {'loop_loop': [{'id': '5', 'name': 'Album', 'type': 'link'},
                                  {'id': '6', 'name': 'Artisti', 'type': 'link'},
                                  {'id': '7', 'name': 'Cerca', 'type': 'search'}]}
        if item in ('5', '6'):
            return albums if item == '5' else artists
        if item == '7':
            self.term = term
            return {'loop_loop': [{'id': 't.all', 'name': 'Tutto'}, {'id': 't.pl', 'name': 'Playlist'},
                                  {'id': 't.ar', 'name': 'Artisti'}, {'id': 't.al', 'name': 'Raccolte'}]}
        assert item == 't.al', item
        return {'item_loop': [
            {'text': '%s [E]\n%s' % (t, self.term),
             'presetParams': {'favorites_url': 'tidal://album:%d' % (100 + i), 'icon': 'http://img/%d.jpg' % i}}
            for i, t in enumerate(self.catalog.get(self.term, []))]}


class GenreSeedTestCase(unittest.TestCase):
    def test_dominant_genres_bring_fresh_artists(self):
        http = FakeHttp(KNOWN, bytag={'art rock': ['Marillion', 'Yes', 'Camel'],
                                      'progressive rock': ['Rush', 'Yes']})
        got = rec.genre_seeds(
            ['pink floyd'], {'pink floyd': {'genres': ['art rock'], 'tags': ['progressive rock']}},
            {'pink floyd': 1.0}, http, 'abc', taken={'camel'}, want=3)
        self.assertNotIn('Camel', got)                 # already owned/seeded: skipped
        self.assertTrue(set(got) <= {'Marillion', 'Yes', 'Rush'})
        self.assertIn('Marillion', got)                # round-robin takes one per tag first
        self.assertLessEqual(len(got), 3)

    def test_no_key_means_no_genre_seeds(self):
        http = FakeHttp(KNOWN, bytag={'art rock': ['Yes']})
        got = rec.genre_seeds(['pink floyd'], {'pink floyd': {'genres': ['art rock']}},
                              {'pink floyd': 1.0}, http, '', taken=set(), want=3)
        self.assertEqual(got, [])

    def test_transient_tag_error_yields_nothing(self):
        class Boom(FakeHttp):
            def get_json(self, url, group='mb', **kw):
                if group == 'lastfm':
                    raise HttpError(503)
                return super().get_json(url, group, **kw)
        got = rec.genre_seeds(['pink floyd'], {'pink floyd': {'genres': ['art rock']}},
                              {'pink floyd': 1.0}, Boom(KNOWN), 'abc', taken=set(), want=3)
        self.assertEqual(got, [])

    def test_offline_tag_lookup_yields_nothing(self):
        # Best-effort: a dead network must not abort the run here.
        got = rec.genre_seeds(['pink floyd'], {'pink floyd': {'genres': ['art rock']}},
                              {'pink floyd': 1.0}, FakeHttp(KNOWN, offline=True),
                              'abc', taken=set(), want=3)
        self.assertEqual(got, [])


class ServiceSearchTestCase(unittest.TestCase):
    def test_tidal_gives_the_favourite_url(self):
        ly = FakeLyrion([])
        got = rec.ServiceSearch(ly, 'aa:bb', 'tidal').albums('Camel')
        self.assertEqual([(a['album'], a['play_id'], a['cover']) for a in got],
                         [('Mirage', 'tidal://album:100', 'http://img/0.jpg'),
                          ('Moonmadness', 'tidal://album:101', 'http://img/1.jpg')])

    def test_qobuz_url_from_cover_and_other_artists_dropped(self):
        ly = FakeLyrion([])
        got = rec.ServiceSearch(ly, 'aa:bb', 'qobuz').albums('Camel')
        self.assertEqual([(a['artist'], a['album'], a['play_id']) for a in got],
                         [('Camel', 'Mirage', 'qobuz://album:q0x.qbz'),
                          ('Camel', 'Moonmadness', 'qobuz://album:q1x.qbz')])

    def test_qobuz_history_restored_after_searches(self):
        ly = FakeLyrion([])
        s = rec.ServiceSearch(ly, 'aa:bb', 'qobuz')
        self.assertTrue(s.albums('Camel'))               # searches, candidates come back
        self.assertIn('Camel', ly.qobuz_recent)          # our term lands in the list
        s.restore()
        self.assertEqual(ly.qobuz_recent, ['halo'])      # put back exactly as found

    def test_qobuz_full_history_is_not_a_wall(self):
        # A real Qobuz user is always at the 30-search cap; the old guard made
        # every search return [] there, killing streaming discovery. Now we
        # search regardless and restore the list whole.
        ly = FakeLyrion([])
        ly.qobuz_recent = ['t%d' % i for i in range(30)]
        snap = list(ly.qobuz_recent)
        s = rec.ServiceSearch(ly, 'aa:bb', 'qobuz')
        self.assertTrue(s.albums('Camel'))               # NOT blocked by the cap
        s.restore()
        self.assertEqual(ly.qobuz_recent, snap)          # restored identically

    def test_not_signed_in_is_not_usable(self):
        s = rec.ServiceSearch(FakeLyrion([], signed_in=()), 'aa:bb', 'deezer')
        self.assertEqual(s.albums('Camel'), [])
        self.assertFalse(s.usable)

    def test_unstreamable_and_urlless_rows_are_dropped(self):
        f = rec._album_from_item
        self.assertIsNone(f('tidal', {'text': '* Gone\nBand', 'presetParams': {'favorites_url': 'tidal://album:1'}}))
        self.assertIsNone(f('spotty', {'text': 'Album\nBand'}))
        self.assertIsNone(f('tidal', {'text': 'No artist line', 'presetParams': {'favorites_url': 'x'}}))


LIBRARY = [(1, 'Pink Floyd', 'Animals', 'Rock'), (2, 'Pink Floyd', 'Meddle', 'Rock'),
           (3, 'Genesis', 'Foxtrot', 'Rock'), (4, 'Genesis', 'Selling England by the Pound', 'Rock'),
           (5, 'Miles Davis', 'Kind of Blue', 'Jazz'), (6, 'John Coltrane', 'Blue Train', 'Jazz'),
           (7, 'John Coltrane', 'Giant Steps', 'Jazz')]


class AccountTasteTestCase(unittest.TestCase):
    def setUp(self):
        self.lms = FakeLyrion([], signed_in=('qobuz', 'tidal', 'deezer'))
        self.lms.account = {
            'qobuz': {'albums': [('Mirage', 'Camel (1974)'), ('Rain Dances [E]', 'Camel')],
                      'artists': ['Caravan']},
            'tidal': {'albums': [('Foxtrot', 'Genesis')], 'artists': []},
            'deezer': {'albums': [('Animals', 'Pink Floyd')], 'artists': ['Gong'],
                       'history': [('Echoes', 'Pink Floyd'), ('Dogs', 'Pink Floyd'), ('', '')]},
        }

    def test_menu_strings_come_from_lyrion_with_an_english_net(self):
        del self.lms.strings['PLUGIN_DEEZER_HISTORY']      # plugin not installed
        got = rec.menu_strings(self.lms)
        self.assertEqual(got['ARTISTS'], 'artisti')
        self.assertEqual(got['PLUGIN_DEEZER_HISTORY'], 'listening history')
        self.assertEqual(rec.menu_strings(lambda p, c: None)['ALBUMS'], 'albums')

    def test_favourites_under_their_own_menu(self):
        got = rec.service_taste(self.lms, 'aa:bb', 'qobuz', rec.menu_strings(self.lms))
        self.assertEqual(got['albums'], [{'album': 'Mirage', 'artist': 'Camel'},
                                         {'album': 'Rain Dances', 'artist': 'Camel'}])
        self.assertEqual((got['artists'], got['history']), (['Caravan'], []))

    def test_favourites_on_the_first_page_and_an_empty_list(self):
        got = rec.service_taste(self.lms, 'aa:bb', 'tidal', rec.menu_strings(self.lms))
        self.assertEqual(got['albums'], [{'album': 'Foxtrot', 'artist': 'Genesis'}])
        self.assertEqual(got['artists'], [])       # the "nothing here" row is no artist

    def test_deezer_collection_and_listening_history(self):
        got = rec.service_taste(self.lms, 'aa:bb', 'deezer', rec.menu_strings(self.lms))
        self.assertEqual(got['albums'], [{'album': 'Animals', 'artist': 'Pink Floyd'}])
        self.assertEqual(got['artists'], ['Gong'])
        self.assertEqual(got['history'], ['Pink Floyd', 'Pink Floyd'])

    def test_signed_out_or_unknown_gives_nothing(self):
        strings = rec.menu_strings(self.lms)
        empty = {'albums': [], 'artists': [], 'history': []}
        self.assertEqual(rec.service_taste(self.lms, 'aa:bb', 'spotty', strings), empty)
        self.assertEqual(rec.service_taste(self.lms, 'aa:bb', 'library', strings), empty)

    def test_all_accounts_together_and_a_broken_plugin(self):
        def rpc(player, cmd):
            if cmd[0] == 'tidal':
                raise OSError('gone')
            return self.lms(player, cmd)
        got = rec.account_taste(rpc)
        self.assertEqual(sorted(a['album'] for a in got['albums']),
                         ['Animals', 'Mirage', 'Rain Dances'])
        self.assertEqual(got['artists'], ['Caravan', 'Gong'])
        # no player to browse with: nothing, and nothing asked of the plugins
        self.assertEqual(rec.account_taste(lambda p, c: {})['albums'], [])

    def test_taste_weights(self):
        w = rec.taste_weights(['Gong', 'gong', 'Various Artists'],
                              ['Pink Floyd'] * (rec.SERVICE_PLAYS_CAP + 5) + ['Gong'])
        self.assertEqual(set(w), {'gong', 'pink floyd'})
        self.assertAlmostEqual(w['gong'], rec.FAVORITE_ARTIST_WEIGHT + rec.SERVICE_PLAY_WEIGHT)
        self.assertAlmostEqual(w['pink floyd'], rec.SERVICE_PLAYS_CAP * rec.SERVICE_PLAY_WEIGHT)


class RunTestCase(unittest.TestCase):
    def setUp(self):
        self.db = rec.open_db(':memory:')
        self.now = 1_000 * DAY

    def listen(self, artist, album, n, days_ago=1):
        for i in range(n):
            rec.record_play(self.db, artist, album, 't%d' % i, 'library', self.now - days_ago * DAY)

    def test_thin_history_changes_nothing(self):
        rec.write_recommendations(self.db, [{'album': 'Old', 'artist': 'List', 'source': 'library',
                                             'play_kind': 'album_id', 'play_id': '9',
                                             'score': 1, 'cluster': 0}])
        self.listen('Pink Floyd', 'Animals', 3)
        got = rec.run(self.db, FakeLyrion(LIBRARY), now=self.now)
        self.assertEqual(got['outcome'], 'few_plays')
        self.assertEqual(len(rec.read_recommendations(self.db)), 1)

    def test_library_alone_is_a_profile(self):
        # No play counted yet: a rock shelf at home, and a streaming service
        # that has more by the same names.
        shelf = [(i, 'Pink Floyd' if i % 2 else 'Genesis', 'Album %d' % i, 'Rock')
                 for i in range(1, rec.MIN_LIBRARY_ALBUMS + 1)]
        self.assertEqual(rec.history_state(self.db, library=len(shelf))['state'], 'never_run')
        got = rec.run(self.db, FakeLyrion(shelf), http=None,
                      settings={'sources': ['qobuz']}, now=self.now)
        self.assertEqual((got['outcome'], got['plays'], got['library']), ('ok', 0, len(shelf)))
        rows = rec.read_recommendations(self.db)
        self.assertTrue(rows)
        self.assertEqual({r['source'] for r in rows}, {'qobuz'})
        self.assertLessEqual({r['artist'] for r in rows}, {'Pink Floyd', 'Genesis'})

    def test_favourites_alone_are_a_profile(self):
        # Nothing at home and nothing heard here: only an account's favourites.
        lms = FakeLyrion([])
        lms.account = {'qobuz': {
            'albums': [('Mirage', 'Camel')] + [('Live %d' % i, 'Camel') for i in range(6)],
            'artists': ['Pink Floyd', 'Genesis', 'Caravan']}}
        got = rec.run(self.db, lms, http=None, settings={'sources': ['qobuz']}, now=self.now)
        self.assertEqual((got['outcome'], got['library'], got['favorites']), ('ok', 0, 10))
        rows = rec.read_recommendations(self.db)
        self.assertTrue(rows)
        # the favourite album itself is not news
        self.assertNotIn(('Camel', 'Mirage'), {(r['artist'], r['album']) for r in rows})
        self.assertIn(('Camel', 'Moonmadness'), {(r['artist'], r['album']) for r in rows})
        self.assertEqual(rec.history_state(self.db)['state'], 'ok')

    def test_a_few_favourites_are_not_enough(self):
        lms = FakeLyrion([])
        lms.account = {'qobuz': {'albums': [('Mirage', 'Camel')], 'artists': ['Genesis']}}
        got = rec.run(self.db, lms, settings={'sources': ['qobuz']}, now=self.now)
        self.assertEqual((got['outcome'], got['favorites']), ('few_plays', 2))

    def test_the_screen_knows_the_favourites_of_the_last_run(self):
        # Ten favourites, a run that found no album to offer: the reason
        # shown must not be "keep listening".
        self.assertEqual(rec.history_state(self.db)['state'], 'few_plays')
        for n, state in ((2, 'few_plays'), (rec.MIN_LIBRARY_ALBUMS, 'empty')):
            rec.finish_run(self.db, rec.start_run(self.db),
                           {'outcome': 'no_candidates', 'favorites': n, 'service_plays': 0})
            st = rec.history_state(self.db)
            self.assertEqual((st['state'], st['favorites'], st['needed_albums']),
                             (state, n, rec.MIN_LIBRARY_ALBUMS))

    def test_owned_and_favourite_is_one_album(self):
        shelf = [(i, 'Camel', 'Album %d' % i, 'Rock') for i in range(1, rec.MIN_LIBRARY_ALBUMS + 1)]
        lms = FakeLyrion(shelf)
        lms.account = {'tidal': {'albums': [('Album 1', 'Camel'), ('Foxtrot', 'Genesis')]}}
        got = rec.run(self.db, lms, http=None, settings={'sources': ['library']}, now=self.now)
        self.assertEqual(got['favorites'], 1)

    def test_library_weights(self):
        albums = [{'artist': 'Genesis'}] * 9 + [{'artist': 'Camel'}] + [{'artist': 'Various Artists'}] * 5
        w = rec.library_weights(albums)
        self.assertEqual(w, {'genesis': rec.LIBRARY_ALBUMS_CAP * rec.LIBRARY_ALBUM_WEIGHT,
                             'camel': rec.LIBRARY_ALBUM_WEIGHT})
        # a shelf never outweighs a handful of recent plays
        self.assertLess(max(w.values()), 2 * rec.decay_weight(0))

    def test_disabled(self):
        self.listen('Pink Floyd', 'Animals', 30)
        got = rec.run(self.db, FakeLyrion(LIBRARY), settings={'enabled': False}, now=self.now)
        self.assertEqual(got['outcome'], 'disabled')

    def test_offline_library_only_run(self):
        self.listen('Pink Floyd', 'Animals', 30)
        got = rec.run(self.db, FakeLyrion(LIBRARY), http=None,
                      settings={'sources': ['library']}, now=self.now)
        self.assertEqual((got['outcome'], got['mode'], got['fetched']), ('ok', 'tfidf', 0))
        rows = rec.read_recommendations(self.db)
        albums = [r['album'] for r in rows]
        self.assertNotIn('Animals', albums)                       # heard
        self.assertEqual(rows[0]['album'], 'Meddle')              # same artist, same genre
        self.assertEqual((rows[0]['source'], rows[0]['play_kind'], rows[0]['play_id'],
                          rows[0]['cover']), ('library', 'album_id', '2', 'art2'))
        # The jazz on the shelf is taste too (library_weights), but thirty
        # plays of rock say far more: every rock album scores above it. The
        # order of the list is MMR's, which mixes for variety.
        rock = [r['score'] for r in rows if r['album'] in ('Foxtrot', 'Selling England by the Pound')]
        jazz = [r['score'] for r in rows if r['album'] in ('Kind of Blue', 'Blue Train', 'Giant Steps')]
        self.assertTrue(rock and (not jazz or min(rock) > max(jazz)))

    def test_dismissed_album_stays_out_of_later_runs(self):
        self.listen('Pink Floyd', 'Animals', 30)
        rec.run(self.db, FakeLyrion(LIBRARY), settings={'sources': ['library']}, now=self.now)
        rec.dismiss(self.db, rec.album_key('Pink Floyd', 'Meddle'))
        rec.run(self.db, FakeLyrion(LIBRARY), settings={'sources': ['library']}, now=self.now + DAY)
        self.assertNotIn('Meddle', [r['album'] for r in rec.read_recommendations(self.db)])

    def test_streaming_brings_related_artists_and_stays_tidy(self):
        self.listen('Pink Floyd', 'Animals', 30)
        ly = FakeLyrion(LIBRARY, signed_in=('qobuz', 'tidal'))
        got = rec.run(self.db, ly, http=FakeHttp(KNOWN), now=self.now,
                      settings={'lastfm_key': 'abc', 'sources': list(rec.SOURCES)})
        self.assertEqual(got['outcome'], 'ok')
        rows = rec.read_recommendations(self.db)
        camel = [r for r in rows if r['artist'] == 'Camel']
        self.assertTrue(camel)
        self.assertTrue(all(r['play_kind'] == 'url' and r['source'] in ('qobuz', 'tidal')
                            for r in camel))
        self.assertLessEqual(len(camel), rec.MAX_PER_ARTIST)
        keys = [r['album_key'] for r in rows]
        self.assertEqual(len(keys), len(set(keys)))               # one Meddle, not three
        self.assertNotIn(rec.album_key('Pink Floyd', 'Animals'), keys)
        self.assertEqual(ly.qobuz_recent, ['halo'])
        self.assertLessEqual(got['searches'], 2 * rec.MAX_SEARCHES_PER_SERVICE)

    def test_genre_seeds_search_beyond_similar_artists(self):
        # Marillion is in nobody's "similar" list, but shares Pink Floyd's
        # genre, so the genre seeds must still send it to streaming search.
        self.listen('Pink Floyd', 'Animals', 30)
        ly = FakeLyrion(LIBRARY, signed_in=('qobuz',))
        ly.catalog['Marillion'] = ['Misplaced Childhood']
        http = FakeHttp(KNOWN, bytag={'art rock': ['Marillion']})
        got = rec.run(self.db, ly, http=http, now=self.now,
                      settings={'lastfm_key': 'abc', 'sources': ['qobuz']})
        self.assertEqual(got['outcome'], 'ok')
        searched = any('search:Marillion' in [str(x) for x in c[1]] for c in ly.calls)
        self.assertTrue(searched)                      # reached streaming via genre
        self.assertEqual(ly.qobuz_recent, ['halo'])    # history still restored

    def test_run_bookkeeping(self):
        rid = rec.start_run(self.db, now=time_now())
        self.assertTrue(rec.history_state(self.db)['running'])
        rec.finish_run(self.db, rid, {'outcome': 'ok', 'mode': 'tfidf', 'items': 3})
        st = rec.history_state(self.db)
        self.assertFalse(st['running'])
        self.assertEqual(st['last_run']['outcome'], 'ok')

    def test_a_killed_run_does_not_look_running_forever(self):
        rec.start_run(self.db, now=time_now() - rec.RUN_TIMEOUT - 60)
        self.assertFalse(rec.history_state(self.db)['running'])


def time_now():
    import time
    return time.time()


class StationFake:
    """rpc(player, command) for build_station: one streaming service that can
    be drilled album -> tracks, plus a tiny local library. `signed_in` off
    makes the service show no search entry (not logged in)."""

    def __init__(self, signed_in=True, catalog=None, library=None):
        self.signed_in = signed_in
        # artist -> [album titles] the service offers
        self.catalog = catalog or {'Test Artist': ['Alpha', 'Beta', 'Gamma']}
        # artist -> [album titles] the local library holds
        self.library = library or {}

    def __call__(self, player, cmd):
        cmd = list(cmd)
        if cmd[0] == 'players':
            return {'players_loop': [{'playerid': 'p1', 'ip': '127.0.0.1:9000'}]}
        if cmd[0] == 'artists':
            name = _arg(cmd, 'search')
            return {'artists_loop': ([{'id': 'ar1', 'artist': name}]
                                     if name in self.library else [])}
        if cmd[0] == 'albums':
            aid = _arg(cmd, 'artist_id')
            if aid == 'ar1':
                name = next(iter(self.library), '')
                return {'albums_loop': [{'id': 'la%d' % i, 'artist': name, 'album': al}
                                        for i, al in enumerate(self.library.get(name, []))]}
            return {'albums_loop': []}
        if cmd[0] == 'titles':
            alid = _arg(cmd, 'album_id')
            return {'titles_loop': [{'id': '%s_t%d' % (alid, j), 'title': 'Lib %s %d' % (alid, j)}
                                    for j in range(2)]}
        if cmd[0] == 'tidal' and cmd[1] == 'items':
            return self._tidal({str(c).split(':', 1)[0]: str(c).split(':', 1)[1]
                                for c in cmd[4:] if ':' in str(c)},
                               'menu:1' in [str(c) for c in cmd])
        raise AssertionError(cmd)

    def _tidal(self, a, menu):
        item, term = a.get('item_id'), a.get('search')
        if item is None and term is None:                       # service root
            root = [{'id': '7', 'name': 'Search', 'type': 'search'}] if self.signed_in else []
            return {'loop_loop': root}
        if item == '7':                                         # a search ran
            self.term = term
            return {'loop_loop': [{'id': 'cat.al', 'name': 'Albums'}]}
        if item == 'cat.al':                                    # album list for the term
            return {'item_loop': [
                {'text': '%s\n%s' % (al, self.term),
                 'presetParams': {'favorites_url': 'tidal://album:%s' % al},
                 'params': {'item_id': 'alb.%s' % al}}
                for al in self.catalog.get(self.term, [])]}
        if str(item).startswith('alb.'):                        # drill album -> tracks
            al = str(item)[4:]
            return {'item_loop': [
                {'text': '%s %d\n%s' % (al, k, self.term),
                 'presetParams': {'favorites_url': 'tidal://track:%s.%d' % (al, k)}}
                for k in range(3)]}
        return {'item_loop': []}


def _arg(cmd, name):
    for c in cmd:
        if str(c).startswith(name + ':'):
            return str(c).split(':', 1)[1]
    return None


class StationTestCase(unittest.TestCase):
    SETTINGS = {'sources': ['library', 'tidal']}

    def test_streaming_fills_and_is_weighted_over_library(self):
        db = rec.open_db(':memory:')
        ly = StationFake(signed_in=True, library={'Test Artist': ['Owned']})
        items = rec.build_station(db, ly, http=None, settings=self.SETTINGS,
                                  seed={'type': 'artist', 'artist': 'Test Artist'}, limit=4)
        # Three albums * two tracks each = six streaming tracks available; the
        # list is capped at four and the library is never touched.
        self.assertEqual(len(items), 4)
        self.assertTrue(all(it['kind'] == 'url' for it in items))
        self.assertTrue(all(it['url'].startswith('tidal://track:') for it in items))

    def test_library_fills_only_the_shortfall(self):
        db = rec.open_db(':memory:')
        # Not signed in: no streaming track at all -> the library stands in.
        ly = StationFake(signed_in=False, library={'Test Artist': ['Owned A', 'Owned B']})
        items = rec.build_station(db, ly, http=None, settings=self.SETTINGS,
                                  seed={'type': 'artist', 'artist': 'Test Artist'}, limit=40)
        self.assertTrue(items)
        self.assertTrue(all(it['kind'] == 'track_id' for it in items))
        self.assertEqual(len(items), 4)                    # 2 albums * 2 tracks

    def test_no_artist_is_empty(self):
        db = rec.open_db(':memory:')
        self.assertEqual(rec.build_station(db, StationFake(), http=None,
                                           settings=self.SETTINGS, seed={'type': 'track'}), [])

    def test_blocked_seed_artist_yields_no_streaming(self):
        db = rec.open_db(':memory:')
        rec.block_artist(db, 'Test Artist')
        ly = StationFake(signed_in=True)
        items = rec.build_station(db, ly, http=None, settings=self.SETTINGS,
                                  seed={'type': 'artist', 'artist': 'Test Artist'}, limit=40)
        self.assertEqual(items, [])                        # the only seed is blocked

    def _station(self, ly, **kw):
        db = rec.open_db(':memory:')
        return rec.build_station(db, ly, http=None, settings=self.SETTINGS,
                                 seed={'type': 'artist', 'artist': 'Test Artist'},
                                 limit=40, **kw)

    def test_exclude_ids_are_not_reoffered(self):
        # Endless-radio refill: urls already enqueued must not come back.
        ly = StationFake(signed_in=True)
        first = self._station(ly)
        urls = [it['url'] for it in first]
        self.assertGreaterEqual(len(urls), 4)
        drop = set(urls[:3])
        again = self._station(ly, exclude_ids=drop)
        self.assertFalse(any(it['url'] in drop for it in again))
        self.assertEqual(len(again), len(urls) - 3)

    def test_exclude_tracks_by_title_artist_key(self):
        ly = StationFake(signed_in=True)
        first = self._station(ly)
        it0 = first[0]
        key = rec.norm_text(it0['title']) + '|' + rec.norm_text(it0['artist'])
        again = self._station(ly, exclude_tracks={key})
        self.assertFalse(any(rec.norm_text(x['title']) + '|' + rec.norm_text(x['artist']) == key
                             for x in again))

    def test_exhausted_pool_returns_empty(self):
        # When everything on offer is already queued the refill is empty: the
        # worker reads that as the stop signal for the endless loop.
        ly = StationFake(signed_in=True)
        first = self._station(ly)
        drop = set(it['url'] for it in first)
        self.assertEqual(self._station(ly, exclude_ids=drop), [])


if __name__ == '__main__':
    unittest.main()
