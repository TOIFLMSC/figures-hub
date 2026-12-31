"""Synthetic release files and owner answers. No model calls or hub access."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import category_contenders as pool
import category_race as race
import mlhub_release as rel
import storage


class Contenders(TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.data / 'nsfw-vision'
        storage.setup(self.data / 'personal.sqlite')
        self.records = []
        self.models = {}
        self.old = self.stage('old')
        rel.save(self.root / rel.ROSTER, dict(models=self.models[self.old]))
        self.a = self.stage('a')
        self.trial = race.begin(self.root)
        self.b = self.stage('b')
        self.c = self.stage('c')
        self.labels = {}
        self.rows = []
        self.reviews = {}
        self.epoch = datetime(2026, 12, 31, tzinfo=timezone.utc)
        self.enterContext(patch.object(storage, 'rows', side_effect=lambda c, kind: list(self.reviews.values())))
        rel.save(self.root / 'dataset.json', dict(rows=[]))
        self.enterContext(patch.object(race, 'votes', side_effect=self.votes))
        self.enterContext(patch('domain.now', side_effect=lambda: self.epoch.isoformat()))
        self.sync = self.enterContext(patch('category_sample.sync'))
        self.predict = self.enterContext(patch.object(race, 'forecast', side_effect=self.forecast))
        self.enterContext(patch('albums.cached', return_value=b'photo'))
        self.enterContext(patch('albums.stored_fingerprint', side_effect=lambda d, f: (1000 * int(f), 'aa')))

    def stage(self, name, **metrics):
        models = [name + str(i) for i in range(5)]
        for model in models:
            record = dict(model=model, file=model + '.npz', scope=race.visual.training_scope([]))
            (self.root / record['file']).parent.mkdir(parents=True, exist_ok=True)
            (self.root / record['file']).write_bytes(b'fake')
            self.records.append(record)
        rel.save(self.root / rel.MANIFEST, self.records)
        if name != 'old':
            metrics = dict(against=self.old, revision=race.stamp(self.root), **metrics)
        key = rel.remember(self.root, dict(models=models), metrics, baseline=name == 'old')
        self.models[key] = models
        return key

    def add_rows(self, count):
        for i in range(len(self.rows) + 1, len(self.rows) + count + 1):
            row = dict(id=i, origin='pending', key='secret-'+str(i), files=[str(i)], characters=[], families=[],
                       cycle='r', evidence='e', media='m', input='i', text_input='text')
            self.rows.append(row)
            self.reviews[i] = dict(id=i, key=row['key'], state='pending', item=dict(url='test/'+str(i)))

        rel.save(self.root / 'dataset.json', dict(rows=self.rows))

    def forecast(self, data, rows, models):
        return {row['id']: [0, *[row['id'] % 2 for _ in models[1:]]] for row in rows}

    def answer(self, count):
        self.epoch += timedelta(days=1)
        for row in self.rows[:count]:
            self.labels.setdefault(race.token(row), (row['id'] % 2, self.epoch.isoformat()))
            self.reviews[row['id']]['state'] = 'adult' if row['id'] % 2 else 'excluded'

    def votes(self, c, data, pair, selected, reviews, dates):
        labels = {}
        for k, entry in pair['entries'].items():
            if k in self.labels and entry['at'] < self.labels[k][1]:
                labels[k], dates[k] = self.labels[k]
        return labels

    def check(self):
        status = race.check(self.data)
        self.assertEqual(status, rel.read(self.root / race.STATUS))
        self.assertNotIn('secret-', str(status))
        return {r['challenger']: r for r in status['contenders']}

    def test_seven_answers_survive_restart_and_new_versions_share_one_forecast(self):
        self.add_rows(12)
        old = self.trial
        old['entries'] = {race.token(r): dict(row=r, scores=[0, r['id'] % 2],
                                               at=self.epoch.isoformat()) for r in self.rows[:7]}
        del old['started']
        rel.save(self.root / race.STATE, old)
        self.answer(7)
        reports = self.check()
        self.assertEqual(reports[self.a]['metrics']['samples'], 7)
        self.assertEqual(reports[self.b]['metrics']['samples'], 0)
        self.assertEqual(reports[self.c]['metrics']['samples'], 0)
        self.predict.assert_called_once()
        self.assertEqual(len(self.predict.call_args.args[2]), 4)
        self.assertEqual(len(self.sync.call_args.kwargs['preferred']), 5)
        self.answer(12)
        reports = self.check()
        self.predict.assert_called_once()
        self.assertEqual(rel.active(self.root), self.old)
        self.assertEqual(reports[self.a]['metrics']['samples'], 12)
        for report in reports.values():
            self.assertEqual(report['metrics']['common']['samples'], 5)
            self.assertEqual(report['metrics']['common']['adult'], 2)
            self.assertEqual(report['state'], 'collecting')
        m = reports[self.a]['metrics']
        self.assertEqual(m['answer_days'], {'2027-01-01': {'adult': 4, 'ordinary': 3},
                                             '2027-01-02': {'adult': 2, 'ordinary': 3}})
        self.assertEqual(m['first_answer'], self.labels[race.token(self.rows[0])][1])
        self.assertEqual(m['last_answer'], self.epoch.isoformat())
        self.assertEqual(rel.read(self.root / race.STATUS)['challenger'], self.a)

    def test_eligible_tracks_live_pending_groups_without_a_new_capture(self):
        self.add_rows(4)
        self.reviews[2]['item'] = self.reviews[1]['item']
        dataset = self.root / 'dataset.json'
        snapshot = dataset.read_bytes()
        for answered, eligible in ((0, 3), (1, 2), (3, 1), (4, 0)):
            if answered:
                self.answer(answered)
            for report in self.check().values():
                self.assertEqual(report['metrics']['eligible'], eligible)
                self.assertEqual(report['metrics']['pending'], 4)
            self.assertEqual(dataset.read_bytes(), snapshot)
        self.predict.assert_called_once()

    def test_bad_challenger_isolated_and_partial_batch_not_saved(self):
        self.add_rows(5)

        def incomplete(data, rows, models):
            result = self.forecast(data, rows, models)
            if self.models[self.b] in models:
                del result[rows[-1]['id']]
            return result

        self.predict.side_effect = incomplete
        reports = self.check()
        self.assertEqual(reports[self.b]['reason'], 'forecast_deferred')
        self.assertEqual(reports[self.b]['metrics']['predicted'], 0)
        self.assertEqual(reports[self.a]['metrics']['predicted'], 5)
        self.assertEqual(reports[self.c]['metrics']['predicted'], 5)
        self.answer(5)
        self.predict.side_effect = self.forecast
        reports = self.check()
        self.assertEqual(reports[self.b]['metrics']['samples'], 0)
        self.assertEqual(reports[self.a]['metrics']['samples'], 5)
        self.assertEqual(reports[self.c]['metrics']['samples'], 5)
        self.assertEqual(reports[self.a]['metrics']['common']['samples'], 0)

    def test_training_neighbour_excluded_only_for_affected_pair(self):
        self.add_rows(6)
        record = next(r for r in self.records if r['model'] == 'b0')
        record['scope']['key'] = [self.rows[0]['key']]
        rel.save(self.root / rel.MANIFEST, self.records)
        history = self.root / rel.HISTORY / (self.b + '.json')
        release = rel.read(history)
        release['checks'] = rel.heads(self.root, self.models[self.b])
        rel.save(history, release)
        self.reviews[2]['item'] = self.reviews[1]['item']
        self.check()
        self.answer(6)
        reports = self.check()
        self.assertEqual(reports[self.b]['metrics']['samples'], 4)
        self.assertEqual(reports[self.a]['metrics']['samples'], 5)
        self.assertEqual(reports[self.c]['metrics']['samples'], 5)
        self.assertEqual(reports[self.c]['metrics']['common']['samples'], 4)

    def test_ready_challenger_publishes_without_waiting_for_old_pair(self):
        self.add_rows(20)
        self.check()
        self.answer(20)
        state = rel.read(self.root / race.STATE)
        state['entries'].pop(race.token(self.rows[0]))
        rel.save(self.root / race.STATE, state)
        reports = self.check()
        winner = pool.members(state)[1]['candidate']
        self.assertEqual(rel.active(self.root), winner)
        self.assertEqual(reports[self.a]['state'], 'superseded')
        self.assertEqual(reports[winner]['state'], 'passed')
        self.assertEqual(reports[winner]['metrics']['common']['adult'], 9)
        self.assertEqual(rel.read(self.root / race.STATUS)['challenger'], winner)
        (self.root / race.STATUS).unlink()
        self.assertIsNone(race.check(self.data))
        self.assertEqual(rel.read(self.root / race.STATUS)['challenger'], winner)

    def _ready_competitors(self, count=20):
        self.add_rows(count)

        def score(data, rows, models):
            results = self.forecast(data, rows, models)
            for row in rows:
                if row['id'] == 2:
                    for i, model_ids in enumerate(models):
                        if model_ids in (self.models[self.a], self.models[self.b]):
                            results[row['id']][i] = 1
            return results

        self.predict.side_effect = score
        self.check()
        self.answer(count)

    def test_ready_competitors_use_common_examples(self):
        self._ready_competitors()
        self.check()
        self.assertEqual(rel.active(self.root), self.c)

    def test_deferred_challenger_does_not_change_finalist_ranking(self):
        self._ready_competitors()
        (self.root / 'b0.npz').write_bytes(b'damaged')
        reports = self.check()
        self.assertEqual(reports[self.b]['reason'], 'validation_deferred')
        self.assertEqual(reports[self.a]['metrics']['candidate'], .95)
        self.assertEqual(reports[self.c]['metrics']['candidate'], 1)
        self.assertEqual(reports[self.c]['metrics']['common']['samples'], 0)
        self.assertEqual(rel.active(self.root), self.c)

    def test_incomplete_challenger_does_not_change_finalist_ranking(self):
        self._ready_competitors()
        state = rel.read(self.root / race.STATE)
        other = next(pair for pair in state['others'] if pair['candidate'] == self.b)
        other['entries'].pop(race.token(self.rows[0]))
        rel.save(self.root / race.STATE, state)
        reports = self.check()
        self.assertEqual(reports[self.b]['metrics']['adult'], 9)
        self.assertEqual(reports[self.c]['metrics']['common']['samples'], 19)
        self.assertEqual(rel.active(self.root), self.c)

    def test_insufficient_overlap_between_finalists_uses_pinned_order(self):
        self._ready_competitors(21)
        state = rel.read(self.root / race.STATE)
        other = next(pair for pair in state['others'] if pair['candidate'] == self.c)
        state['entries'].pop(race.token(self.rows[0]))
        other['entries'].pop(race.token(self.rows[-1]))
        rel.save(self.root / race.STATE, state)
        (self.root / 'b0.npz').write_bytes(b'damaged')
        reports = self.check()
        for key in (self.a, self.c):
            self.assertEqual(reports[key]['metrics']['samples'], 20)
            self.assertEqual(reports[key]['state'], 'passed')
        self.assertEqual(rel.active(self.root), self.a)

    def test_manual_switch_during_prediction_blocks_every_commit(self):
        self.add_rows(20)

        def change(data, rows, models):
            rel.switch(self.root, self.b, self.old)
            return self.forecast(data, rows, models)

        self.predict.side_effect = change
        self.assertIsNone(race.check(self.data))
        self.assertEqual(rel.active(self.root), self.b)
        self.assertFalse((self.root / race.STATUS).exists())
        self.assertTrue(all(not p['entries'] for p in pool.members(rel.read(self.root / race.STATE))))

    def test_failed_roster_write_never_replays_an_old_verdict(self):
        self.add_rows(20)
        self.check()
        self.answer(20)
        save = rel.save

        def fail(path, value):
            if path == self.root / rel.ROSTER:
                raise OSError('interrupted')
            save(path, value)

        with patch.object(rel, 'save', side_effect=fail), self.assertRaises(OSError):
            race.check(self.data)
        self.assertEqual(rel.active(self.root), self.old)
        self.labels.pop(race.token(self.rows[0]))
        reports = self.check()
        self.assertEqual(reports[self.a]['metrics']['samples'], 19)
        self.assertEqual(rel.active(self.root), self.old)

    def test_changed_head_after_prediction_isolated(self):
        self.add_rows(3)

        def damage(data, rows, models):
            (self.root / 'b0.npz').write_bytes(b'changed')
            return self.forecast(data, rows, models)

        self.predict.side_effect = damage
        reports = self.check()
        self.assertEqual(reports[self.b]['reason'], 'validation_deferred')
        self.assertEqual(reports[self.b]['metrics']['predicted'], 0)
        self.assertEqual(reports[self.a]['metrics']['predicted'], 3)
        self.assertEqual(reports[self.c]['metrics']['predicted'], 3)
        self.answer(3)
        self.predict.side_effect = self.forecast
        reports = self.check()
        self.assertEqual(reports[self.b]['metrics']['samples'], 0)
        self.assertEqual(reports[self.c]['metrics']['samples'], 3)

    def test_rejected_slot_replaced_without_losing_siblings(self):
        self.add_rows(20)

        def score(data, rows, models):
            results = self.forecast(data, rows, models)
            for values in results.values():
                values[1] = 0
            return results

        self.predict.side_effect = score
        self.check()
        self.answer(20)
        state = rel.read(self.root / race.STATE)
        # The old candidate misses all adults, while the incumbent misses none.
        for entry in state['entries'].values():
            entry['scores'][0] = entry['row']['id'] % 2
        for pair in state['others']:
            pair['entries'].pop(race.token(self.rows[0]))
        rel.save(self.root / race.STATE, state)
        reports = self.check()
        self.assertEqual(reports[self.a]['state'], 'rejected')
        self.assertEqual(rel.active(self.root), self.old)
        new = self.stage('d')
        reports = self.check()
        self.assertEqual(set(reports), {self.b, self.c, new})
        self.assertEqual(reports[self.b]['metrics']['samples'], 19)
        self.assertEqual(reports[self.c]['metrics']['samples'], 19)
        self.assertEqual(reports[new]['metrics']['samples'], 0)

    def test_extra_releases_do_not_displace_pinned_candidates(self):
        first = race.begin(self.root)
        self.stage('d')
        self.stage('regressed', regression_failed=True)
        self.assertEqual(race.begin(self.root), first)
        self.assertEqual({p['candidate'] for p in pool.members(first)}, {self.a, self.b, self.c})

    def test_concurrent_answer_defers_publication_but_retains_forecasts(self):
        self.add_rows(3)

        def concurrent(data, rows, models):
            self.reviews[1] = dict(self.reviews[1], state='adult')
            return self.forecast(data, rows, models)

        self.predict.side_effect = concurrent
        self.assertIsNone(race.check(self.data))
        self.sync.assert_not_called()
        self.assertTrue(all(len(p['entries']) == 3 for p in pool.members(rel.read(self.root / race.STATE))))
        self.assertEqual(rel.active(self.root), self.old)

    def test_deferred_legacy_pair_keeps_its_confirmed_progress(self):
        self.add_rows(7)
        trial = self.trial
        trial.pop('started')
        trial['entries'] = {race.token(r): dict(row=r, scores=[0, r['id'] % 2],
                                              at=self.epoch.isoformat()) for r in self.rows}
        rel.save(self.root / race.STATE, trial)
        self.answer(7)
        previous = race.metrics([(r['id'] % 2, 0, r['id'] % 2) for r in self.rows])
        previous.update(predicted=7, pending=7, eligible=7, individual=7, families=0, members=0)
        status = dict(incumbent=self.old, challenger=self.a, state='collecting',
                      metrics=previous, updated=self.epoch.isoformat())
        rel.save(self.root / race.STATUS, status)
        (self.root / 'a0.npz').write_bytes(b'damaged')
        report = self.check()[self.a]
        self.assertEqual(report['reason'], 'validation_deferred')
        self.assertEqual(report['metrics']['samples'], 7)
        self.assertEqual(report['metrics']['adult'], 4)
        self.assertEqual(report['metrics']['ordinary'], 3)
        self.assertEqual(report['metrics']['common']['samples'], 0)
        self.assertEqual(rel.active(self.root), self.old)
        self.assertEqual(self.check()[self.a]['metrics']['samples'], 7)
        (self.root / 'a0.npz').write_bytes(b'fake')
        self.labels.pop(race.token(self.rows[0]))
        self.assertEqual(self.check()[self.a]['metrics']['samples'], 6)

    def test_unrelated_or_inconsistent_summary_cannot_seed_legacy_progress(self):
        previous = race.metrics([(0, 0, 0)] * 7)
        status = dict(incumbent=self.old, challenger=self.b, state='collecting',
                      metrics=previous, updated=self.epoch.isoformat())
        rel.save(self.root / race.STATUS, status)
        (self.root / 'a0.npz').write_bytes(b'damaged')
        self.assertEqual(self.check()[self.a]['metrics']['samples'], 0)
        status['challenger'] = self.a
        previous['ordinary'] = 9
        rel.save(self.root / race.STATUS, status)
        rel.save(self.root / race.STATE, self.trial)
        self.assertEqual(self.check()[self.a]['metrics']['samples'], 0)

    def test_malformed_releases_do_not_block_other_slots(self):
        for name, field, bad in [('bad-time', 'created', 'yesterday'), ('bad-metrics', 'metrics', None)]:
            key = self.stage(name)
            path = self.root / rel.HISTORY / (key + '.json')
            info = rel.read(path)
            info[field] = bad
            rel.save(path, info)
        trial = race.begin(self.root)
        self.assertEqual({p['candidate'] for p in pool.members(trial)}, {self.a, self.b, self.c})


class SharedQuestions(TestCase):
    def test_other_slots_fill_a_wave_and_keep_existing_reservations(self):
        import category_sample as sample
        from test_category_sample import CategorySample

        for pending_adults in (0, 1):
            with self.subTest(pending_adults=pending_adults):
                example = CategorySample()
                self.addCleanup(example.doCleanups)
                example.setUp()
                example.add(14)
                keys = list(example.groups)
                entries = example.trial['entries']
                for index, key in enumerate(keys):
                    entries[key]['scores'][0] = .9 if 10 <= index < 10 + pending_adults else .1
                first = pool.Run(example.trial, models=example.models, groups=example.groups,
                                 labels={key: 0 for key in keys[:10]})
                second = pool.Run(dict(example.trial, candidate=rel.version(['second'])),
                                  models=[example.models[0], ['second']], groups=example.groups)
                runs = [first, second]
                with storage.db(example.db) as c:
                    live = {row['id']: row for row in storage.rows(c, 'nsfw_reviews')}
                    for key in keys[:10]:
                        live[entries[key]['row']['id']]['state'] = 'excluded'
                    reports = [dict(state='collecting') for run in runs]
                    first.pair['last_metrics'] = dict(ordinary=10, adult=0)
                    second.pair['last_metrics'] = dict(ordinary=0, adult=0)
                    race._sample(c, example.data, runs, reports, {}, live)
                    before = storage.meta(c, sample.OPEN, {}).get('value', {}).get('items', {})
                    self.assertEqual(len(before), sample.MAX_OPEN)
                    self.assertEqual({item['token'] for item in before.values()}, set(keys[10:]))
                    self.assertEqual(sum(item['candidate'] == first.pair['candidate']
                                         for item in before.values()), pending_adults)
                    race._sample(c, example.data, runs, reports, {}, live)
                    self.assertEqual(storage.meta(c, sample.OPEN)['value']['items'], before)


    def test_related_hold_without_a_forecast_blocks_the_whole_group(self):
        import category_sample as sample
        import nightly_review as nightly
        from test_category_sample import CategorySample

        for source in ('reserved', 'manual', 'answered'):
            with self.subTest(source=source):
                example = CategorySample()
                self.addCleanup(example.doCleanups)
                example.setUp()
                example.add(2)
                k1, k2, k3 = example.groups
                example.groups[k2] = example.groups[k1]
                entries = example.trial['entries']
                rid = entries[k1]['row']['id']
                spec = next(s for s in example.manifest['cases'] if s['review_id'] == rid)
                first = pool.Run(example.trial, models=example.models, groups=example.groups)
                first.pair['last_metrics'] = dict(ordinary=0, adult=0)
                first.review_ids = {k: [entry['row']['id']] for k, entry in entries.items()}
                del entries[k1]
                selected = {}
                with storage.db(example.db) as c:
                    live = {row['id']: row for row in storage.rows(c, 'nsfw_reviews')}
                    if source == 'reserved':
                        selected[spec['id']] = dict(kind='nsfw', review_id=rid)
                    elif source == 'manual':
                        storage.remember(c, nightly.REGISTRY, dict(manual_queue={
                            spec['id']: dict(kind='nsfw', review_id=rid)}))
                    else:
                        live[rid]['state'] = 'excluded'
                    race._sample(c, example.data, [first], [dict(state='collecting')], selected, live)
                    items = storage.meta(c, sample.OPEN)['value']['items']
                    self.assertEqual({item['token'] for item in items.values()}, {k3})
