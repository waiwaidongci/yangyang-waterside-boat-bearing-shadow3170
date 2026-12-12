from copy import deepcopy
import time
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError
from tests.test_operator import OperatorSetup


class StudySetup(OperatorSetup):
    def setUp(self):
        self.start()
        self.prepare()
        self.feed()

    def stage_candidate(self, entries=None, name='candidate-edition'):
        stage = deepcopy(self.stage)
        stage['name'] = name
        if entries is None:
            stage['entries'][1]['label'] = 'revised outer band'
        else:
            stage['entries'] = entries
        return self.invoke('stage', stage)

    def open_study(self, study='study-1', edition=2, cells=None, **overrides):
        data = {'study': study, 'scope': self.request['scope'], 'edition': edition,
                'cells': cells if cells is not None else [{'shaft': 'stern', 'bucket': 6}],
                'sample_bp': 10000, 'min_per_cell': 1, 'budget': 4, 'at': 110}
        data.update(overrides)
        return self.invoke('open-study-order', data)

    def query(self, receipt, at, rpm=1550, shaft='stern', wanted=('axial', 'lateral'), floor=25):
        return self.invoke('decide', {'scope': self.request['scope'], 'at': at, 'receipt': receipt,
                                      'shaft': shaft, 'wanted': list(wanted), 'rpm': rpm, 'floor': floor})

    def progress(self, study='study-1'):
        return self.invoke('read-study-order', {'study': study})

    def mirror(self, receipt='mirror-1', at=112, edition=2):
        return self.invoke('mirror-search-query', {'scope': self.request['scope'], 'at': at,
                                                   'receipt': receipt, 'shaft': 'stern',
                                                   'wanted': ['axial', 'lateral'], 'rpm': 1550,
                                                   'floor': 25, 'edition': edition})

    def issue(self, study='study-1', epoch=1, at=113):
        return self.invoke('issue-promotion-receipt', {'study': study, 'epoch': epoch, 'at': at})

    def activate(self, study='study-1', epoch=1, at=114, handling='snapshot'):
        return self.invoke('activate-promotion', {'study': study, 'epoch': epoch, 'at': at,
                                                  'handling': handling})


class OpenStudyTests(StudySetup, unittest.TestCase):
    def test_open_fixes_conditions_and_reports_zero_progress(self):
        self.stage_candidate()
        opened = self.open_study()
        self.assertEqual(opened['status'], 'open')
        self.assertEqual(opened['total_adopted'], 0)
        self.assertEqual(opened['cells'][0]['shortfall'], 1)
        again = self.open_study()
        self.assertEqual(again['study'], opened['study'])
        with self.assertRaises(ServiceError) as raised:
            self.open_study(min_per_cell=2)
        self.assertEqual(raised.exception.code, 'study_conditions_fixed')
        with self.assertRaises(ServiceError) as raised:
            self.open_study(budget=8)
        self.assertEqual(raised.exception.code, 'study_conditions_fixed')

    def test_budget_must_hold_every_cell_minimum(self):
        self.stage_candidate()
        cells = [{'shaft': 'stern', 'bucket': 5}, {'shaft': 'stern', 'bucket': 6}]
        with self.assertRaises(ServiceError) as raised:
            self.open_study(cells=cells, min_per_cell=2, budget=3)
        self.assertEqual(raised.exception.status, 422)
        opened = self.open_study(cells=cells, min_per_cell=2, budget=4)
        self.assertEqual(opened['budget'], 4)

    def test_cell_count_and_uniqueness_are_bounded(self):
        self.stage_candidate()
        too_many = [{'shaft': 'stern', 'bucket': bucket} for bucket in range(13)]
        with self.assertRaises(ServiceError) as raised:
            self.open_study(cells=too_many, budget=20)
        self.assertEqual(raised.exception.status, 422)
        with self.assertRaises(ServiceError) as raised:
            self.open_study(cells=[{'shaft': 'stern', 'bucket': 6}, {'shaft': 'stern', 'bucket': 6}])
        self.assertEqual(raised.exception.status, 422)

    def test_study_requires_a_staged_candidate_ahead_of_active(self):
        with self.assertRaises(ServiceError) as raised:
            self.open_study(edition=99)
        self.assertEqual(raised.exception.code, 'unknown_edition')
        self.stage_candidate()
        with self.assertRaises(ServiceError) as raised:
            self.open_study(edition=1)
        self.assertEqual(raised.exception.code, 'not_a_candidate')

    def test_unknown_study_is_reported(self):
        with self.assertRaises(ServiceError) as raised:
            self.progress('missing-study')
        self.assertEqual(raised.exception.code, 'unknown_study')


class AdoptionTests(StudySetup, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.stage_candidate()

    def test_same_frame_counts_once_and_new_reading_adds_another(self):
        self.open_study()
        self.query('q-1', 111)
        self.assertEqual(self.progress()['total_adopted'], 1)
        self.query('q-2', 112)  # 同一有效帧，另一个回执号
        progress = self.progress()
        self.assertEqual(progress['total_adopted'], 1)
        self.assertEqual(progress['total_traffic'], 2)
        frame = {**self.frames[1], 'sequence': 2, 'at': 113}
        self.invoke('observe', frame)
        self.query('q-3', 114)  # 采集器送来新的有效读数
        self.assertEqual(self.progress()['total_adopted'], 2)

    def test_reused_receipt_adds_no_observation(self):
        self.open_study()
        self.query('q-1', 111)
        replay = self.query('q-1', 111)
        self.assertTrue(replay['reused'])
        progress = self.progress()
        self.assertEqual(progress['total_adopted'], 1)
        self.assertEqual(progress['total_traffic'], 1)

    def test_queries_outside_circled_cells_consume_no_quota(self):
        self.open_study()
        self.query('q-1', 111, rpm=400)  # 转速桶 1 不在圈定格内
        progress = self.progress()
        self.assertEqual(progress['total_adopted'], 0)
        self.assertEqual(progress['total_traffic'], 0)

    def test_stale_and_bad_readings_never_enter_the_study(self):
        self.open_study()
        self.query('q-stale', 191)  # 查询当时读数已过期
        self.assertEqual(self.progress()['total_adopted'], 0)
        self.assertEqual(self.progress()['total_traffic'], 1)
        self.invoke('observe', {**self.frames[1], 'sequence': 2, 'schema': 77, 'at': 192})
        self.query('q-bad', 193)  # 坏帧
        progress = self.progress()
        self.assertEqual(progress['total_adopted'], 0)
        self.assertEqual(progress['total_traffic'], 2)

    def test_missing_candidate_source_consumes_no_quota(self):
        entries = [
            {'key': 'inner-band', 'label': 'inner', 'shaft': 'stern',
             'rpm_low': 1100, 'rpm_high': 1800, 'orders': ['axial']},
            {'key': 'fresh-source', 'label': 'unbound', 'shaft': 'stern',
             'rpm_low': 1400, 'rpm_high': 2400, 'orders': ['axial', 'lateral']},
        ]
        self.stage_candidate(entries=entries, name='missing-source-edition')
        self.open_study(edition=3)
        self.query('q-1', 111)
        progress = self.progress()
        self.assertEqual(progress['total_adopted'], 0)
        self.assertEqual(progress['total_traffic'], 1)

    def test_budget_caps_total_adoptions(self):
        self.open_study(budget=2, at=101)
        self.query('q-1', 101)
        self.invoke('observe', {**self.frames[1], 'sequence': 2, 'at': 102})
        self.query('q-2', 103)
        self.invoke('observe', {**self.frames[1], 'sequence': 3, 'at': 104})
        self.query('q-3', 105)
        progress = self.progress()
        self.assertEqual(progress['total_adopted'], 2)
        self.assertEqual(progress['remaining_budget'], 0)
        self.assertEqual(progress['total_traffic'], 3)

    def test_sampling_ratio_controls_admission(self):
        self.open_study(sample_bp=1)
        for number in range(1, 6):
            self.query(f'q-{number}', 110 + number)
        progress = self.progress()
        self.assertEqual(progress['total_adopted'], 0)
        self.assertEqual(progress['total_traffic'], 5)

    def test_progress_reports_traffic_deviation_per_cell(self):
        cells = [{'shaft': 'stern', 'bucket': 5}, {'shaft': 'stern', 'bucket': 6}]
        self.open_study(cells=cells, min_per_cell=1, budget=6)
        self.query('q-1', 111, rpm=1550)  # 桶 6
        self.query('q-2', 112, rpm=1300)  # 桶 5
        self.query('q-3', 113, rpm=1300)  # 桶 5，同一有效帧去重
        progress = self.progress()
        by_bucket = {cell['bucket']: cell for cell in progress['cells']}
        self.assertEqual(by_bucket[6]['adopted'], 1)
        self.assertEqual(by_bucket[5]['adopted'], 1)
        self.assertEqual(by_bucket[5]['traffic'], 2)
        self.assertEqual(by_bucket[5]['expected'], 1.333)
        self.assertEqual(by_bucket[5]['deviation'], -0.333)

    def test_study_state_survives_restart_without_double_counting(self):
        self.open_study()
        self.query('q-1', 111)
        self.app = Application(self.database, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        progress = self.progress()
        self.assertEqual(progress['total_adopted'], 1)
        self.assertTrue(self.query('q-1', 111)['reused'])
        self.query('q-2', 112)
        self.assertEqual(self.progress()['total_adopted'], 1)


class AcceptanceTests(StudySetup, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.stage_candidate()

    def test_short_cells_block_the_receipt(self):
        self.open_study()
        with self.assertRaises(ServiceError) as raised:
            self.issue()
        self.assertEqual(raised.exception.code, 'incomplete_study')

    def test_regressing_observation_blocks_the_receipt(self):
        entries = [
            {'key': 'inner-band', 'label': 'inner', 'shaft': 'stern',
             'rpm_low': 1100, 'rpm_high': 1800, 'orders': ['axial']},
            {'key': 'outer-band', 'label': 'outer', 'shaft': 'stern',
             'rpm_low': 1400, 'rpm_high': 2400, 'orders': ['axial']},
        ]
        self.stage_candidate(entries=entries, name='regressing-edition')
        self.open_study(edition=3)
        self.query('q-1', 111)
        self.assertEqual(self.progress()['total_adopted'], 1)
        self.mirror(edition=3)
        with self.assertRaises(ServiceError) as raised:
            self.issue()
        self.assertEqual(raised.exception.code, 'incomplete_study')

    def test_shadow_comparison_alone_cannot_replace_the_study(self):
        self.open_study()
        self.mirror()
        with self.assertRaises(ServiceError) as raised:
            self.issue()
        self.assertEqual(raised.exception.code, 'incomplete_study')

    def test_study_alone_cannot_replace_the_shadow_comparison(self):
        self.open_study()
        self.query('q-1', 111)
        with self.assertRaises(ServiceError) as raised:
            self.issue()
        self.assertEqual(raised.exception.code, 'insufficient_shadow_evidence')

    def test_receipt_records_study_cells_and_total(self):
        self.open_study()
        self.query('q-1', 111)
        self.mirror()
        receipt = self.issue()
        self.assertEqual(receipt['study'], 'study-1')
        self.assertEqual(receipt['cells'], {'stern:6': 1})
        self.assertEqual(receipt['total'], 1)
        self.assertEqual(receipt['status'], 'issued')
        self.assertEqual(receipt['target_epoch'], 2)
        self.assertEqual(self.issue()['status'], 'issued')

    def test_plain_publish_is_blocked_while_study_is_pending(self):
        self.open_study()
        with self.assertRaises(ServiceError) as raised:
            self.invoke('publish', {'edition': 2, 'epoch': 1, 'at': 112})
        self.assertEqual(raised.exception.code, 'study_acceptance_required')
        self.query('q-1', 111)
        self.mirror()
        self.issue()
        with self.assertRaises(ServiceError) as raised:
            self.invoke('publish', {'edition': 2, 'epoch': 1, 'at': 114})
        self.assertEqual(raised.exception.code, 'study_acceptance_required')


class ActivationTests(StudySetup, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.stage_candidate()
        self.open_study()
        self.query('q-1', 111)
        self.mirror()
        self.issue()

    def test_activation_requires_an_issued_receipt(self):
        self.stage_candidate(name='second-candidate')
        self.open_study(study='study-2', edition=3)
        with self.assertRaises(ServiceError) as raised:
            self.activate(study='study-2')
        self.assertEqual(raised.exception.code, 'receipt_not_issued')

    def test_snapshot_activates_despite_late_old_reports(self):
        self.invoke('observe', {**self.frames[1], 'sequence': 2, 'at': 112})  # 迟到的旧报告
        result = self.activate()
        self.assertTrue(result['activated'])
        self.assertEqual((result['edition'], result['epoch']), (2, 2))
        receipt = self.invoke('read-promotion-receipt', {'study': 'study-1'})
        self.assertEqual(receipt['status'], 'activated')
        self.assertEqual(receipt['activated_epoch'], 2)
        self.assertEqual(receipt['cells'], {'stern:6': 1})
        progress = self.progress()
        self.assertEqual(progress['status'], 'activated')
        self.assertEqual(progress['handling'], 'snapshot')

    def test_reverify_voids_receipt_when_report_supersedes_a_reading(self):
        self.invoke('observe', {**self.frames[1], 'sequence': 2, 'at': 112})  # 旧报告取代原读数
        result = self.activate(handling='reverify')
        self.assertFalse(result['activated'])
        self.assertTrue(result['void'])
        self.assertEqual(result['reason']['type'], 'short')
        active = self.invoke('active-edition', {})
        self.assertEqual((active['edition'], active['epoch']), (1, 1))
        receipt = self.invoke('read-promotion-receipt', {'study': 'study-1'})
        self.assertEqual(receipt['status'], 'void')
        with self.assertRaises(ServiceError) as raised:
            self.issue()
        self.assertEqual(raised.exception.code, 'study_void')

    def test_reverify_activates_when_evidence_still_supports_the_receipt(self):
        result = self.activate(handling='reverify')
        self.assertTrue(result['activated'])
        self.assertEqual(result['epoch'], 2)

    def test_reverify_voids_receipt_when_report_causes_regression(self):
        entries = [
            {'key': 'inner-band', 'label': 'inner', 'shaft': 'stern',
             'rpm_low': 1100, 'rpm_high': 1800, 'orders': ['axial']},
            {'key': 'outer-v2', 'label': 'outer revised', 'shaft': 'stern',
             'rpm_low': 1400, 'rpm_high': 2400, 'orders': ['axial', 'lateral']},
        ]
        self.stage_candidate(entries=entries, name='weaker-candidate')
        self.invoke('bind', {'scope': self.request['scope'], 'key': 'outer-v2',
                             'expected_generation': 0, 'at': 95})
        self.invoke('observe', {'scope': self.request['scope'], 'key': 'outer-v2', 'generation': 1,
                                'sequence': 1, 'schema': 2, 'at': 100,
                                'payload': {'total_energy': 220,
                                            'bands': {'axial': 110, 'lateral': 90},
                                            'noise_floor': 20}})
        self.open_study(study='study-2', edition=3)
        self.query('q-2', 112)
        self.mirror(receipt='mirror-2', at=112, edition=3)
        self.issue(study='study-2')
        degraded = {'total_energy': 220, 'bands': {'axial': 110, 'lateral': 90}, 'noise_floor': 50}
        self.invoke('observe', {'scope': self.request['scope'], 'key': 'outer-v2', 'generation': 1,
                                'sequence': 2, 'schema': 2, 'at': 113, 'payload': degraded})
        result = self.activate(study='study-2', handling='reverify')
        self.assertTrue(result['void'])
        self.assertEqual(result['reason']['type'], 'regressed')

    def test_handling_choice_is_fixed_for_retries(self):
        self.activate(handling='snapshot')
        with self.assertRaises(ServiceError) as raised:
            self.activate(handling='reverify')
        self.assertEqual(raised.exception.code, 'handling_mismatch')
        retry = self.activate(handling='snapshot')
        self.assertTrue(retry['activated'])
        self.assertEqual(retry['epoch'], 2)

    def test_late_reports_after_activation_only_feed_the_next_study(self):
        self.activate(handling='snapshot')
        self.invoke('observe', {**self.frames[1], 'sequence': 2, 'at': 115})  # 生效后收到的旧报告
        receipt = self.invoke('read-promotion-receipt', {'study': 'study-1'})
        self.assertEqual(receipt['cells'], {'stern:6': 1})
        self.assertEqual(receipt['total'], 1)
        self.assertEqual(self.progress()['total_adopted'], 1)
        active = self.invoke('active-edition', {})
        self.assertEqual((active['edition'], active['epoch']), (2, 2))
        self.stage_candidate(name='third-edition')
        self.open_study(study='study-2', edition=3, at=116)
        self.query('q-2', 117)
        progress = self.progress('study-2')
        self.assertEqual(progress['total_adopted'], 1)  # 旧报告进入下一次换版的研究进度


class StudyPerformanceTests(OperatorSetup, unittest.TestCase):
    def test_shift_readback_latency(self):
        self.start()
        entries = [{'key': f'{shaft}-band', 'label': f'{shaft} output', 'shaft': shaft,
                    'rpm_low': 1000, 'rpm_high': 1999, 'orders': ['axial']}
                   for shaft in ('stern', 'bow', 'fin')]
        self.invoke('stage', {'name': 'perf-base', 'baseline': 'stern-band', 'ttl': 9000,
                              'scope_floor': 1, 'entries': entries})
        self.invoke('publish', {'edition': 1, 'epoch': 0, 'at': 10})
        for shaft in ('stern', 'bow', 'fin'):
            self.invoke('bind', {'scope': 'dock', 'key': f'{shaft}-band',
                                 'expected_generation': 0, 'at': 20})
        candidate = {'name': 'perf-candidate', 'baseline': 'stern-band', 'ttl': 9000,
                     'scope_floor': 1, 'entries': [dict(entry, label=f"{entry['label']} v2")
                                                   for entry in entries]}
        self.invoke('stage', candidate)
        cells = [{'shaft': shaft, 'bucket': bucket}
                 for shaft in ('stern', 'bow', 'fin') for bucket in (4, 5, 6, 7)]
        self.assertEqual(len(cells), 12)
        self.invoke('open-study-order', {'study': 'perf-study', 'scope': 'dock', 'edition': 2,
                                         'cells': cells, 'sample_bp': 10000, 'min_per_cell': 1,
                                         'budget': 200, 'at': 25})
        payload = {'total_energy': 75, 'bands': {'axial': 60, 'lateral': 15}}
        shafts = ('stern', 'bow', 'fin')
        for number in range(1, 201):
            at = 30 + number
            if number % 25 == 1:
                sequence = number // 25 + 1
                for shaft in shafts:
                    self.invoke('observe', {'scope': 'dock', 'key': f'{shaft}-band', 'generation': 1,
                                            'sequence': sequence, 'schema': 1, 'at': at,
                                            'payload': payload})
            self.invoke('decide', {'scope': 'dock', 'at': at, 'receipt': f'pq-{number}',
                                   'shaft': shafts[number % 3], 'wanted': ['axial'],
                                   'rpm': 1000 + (number % 8) * 125, 'floor': 25})
        progress = self.invoke('read-study-order', {'study': 'perf-study'})
        self.assertEqual(progress['total_traffic'], 200)
        self.assertEqual(len(progress['cells']), 12)
        self.assertGreater(progress['total_adopted'], 0)
        samples = []
        for _ in range(20):
            started = time.perf_counter()
            self.invoke('read-study-order', {'study': 'perf-study'})
            samples.append(time.perf_counter() - started)
        within = sum(1 for elapsed in samples if elapsed < 0.075)
        self.assertGreaterEqual(within, 19, f'readback latencies: {samples}')


if __name__ == '__main__':
    unittest.main()
