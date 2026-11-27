import json
from concurrent.futures import ThreadPoolExecutor

from tests.support import Gate, RehearsalCase


class TestFadePlan(RehearsalCase):
    def test_ordered_beats_complete_plan(self):
        self.prepare(30)
        plan = self.register_fade()
        self.assertEqual(plan, {'session': 'R1', 'fixture': 'F1', 'fade': 'P',
                                'status': 'active', 'executed': []})
        self.reject(409, 'fade_in_progress', self.register_fade, 'Q')
        self.reject(409, 'beat_out_of_order', self.trigger_beat, 'p2')
        executed = []
        for beat, seq, level in (('p1', 2, 50), ('p2', 3, 70), ('p3', 4, 90)):
            run = self.trigger_beat(beat)
            self.assertEqual((run['session'], run['fixture'], run['fade'], run['beat']),
                             ('R1', 'F1', 'P', beat))
            self.assertEqual((run['seq'], run['level'], run['delta']), (seq, level, 20))
            executed.append(run)
        plan = self.fade_plan()
        self.assertEqual(plan['status'], 'completed')
        self.assertEqual(plan['executed'], executed)
        self.assertEqual(self.trigger_beat('p1'), executed[0])
        self.assertEqual(self.current()['seq'], 4)
        self.assertEqual(self.register_fade(), plan)
        self.reject(409, 'request_conflict', self.register_fade, 'P',
                    (('p1', 20), ('p2', 20)))
        self.reject(409, 'request_conflict', self.register_fade, 'P',
                    (('p2', 20), ('p1', 20), ('p3', 20)))
        self.reject(409, 'request_conflict', self.register_fade, 'P',
                    (('p1', 25), ('p2', 20), ('p3', 20)))
        self.reject(409, 'request_conflict', self.register_fade, 'P', fixture='F2')
        self.reject(409, 'request_conflict', self.register_fade, 'Q', (('q1', 5),))
        other = self.register_fade('Q')
        self.assertEqual(other['status'], 'active')

    def test_registration_field_validation(self):
        self.prepare(30)
        base = {'session': 'R1', 'fixture': 'F1', 'fade': 'P'}
        cases = [
            ({'beats': []}, 'invalid_beats'),
            ({'beats': 'p1'}, 'invalid_beats'),
            ({'beats': ['p1']}, 'invalid_beats'),
            ({'beats': [{'beat': 'p1', 'delta': 20}, {'beat': 'p1', 'delta': 5}]},
             'invalid_beats'),
            ({'beats': [{'beat': '', 'delta': 20}]}, 'invalid_beat'),
            ({'beats': [{'beat': '  ', 'delta': 20}]}, 'invalid_beat'),
            ({'beats': [{'beat': 'p1'}]}, 'invalid_delta'),
            ({'beats': [{'beat': 'p1', 'delta': True}]}, 'invalid_delta'),
            ({'beats': [{'beat': 'p1', 'delta': 1.5}]}, 'invalid_delta'),
            ({'fade': ''}, 'invalid_fade'),
            ({'fixture': ''}, 'invalid_fixture'),
        ]
        for extra, code in cases:
            with self.subTest(code=code):
                self.reject(400, code, self.post, '/fade', **{**base, **extra})
        self.reject(400, 'invalid_beats', self.post, '/fade', **base)
        self.reject(404, 'unknown_session', self.register_fade, 'P', session='RX')
        self.reject(404, 'unknown_binding', self.register_fade, 'P', fixture='F9')
        self.reject(404, 'unknown_fade', self.fade_plan, 'Z')
        self.reject(404, 'unknown_fade', self.trigger_beat, 'p1', fade='Z')
        self.register_fade()
        self.reject(404, 'unknown_beat', self.trigger_beat, 'p9')
        self.reject(400, 'invalid_beat', self.trigger_beat, '')

    def test_beat_retry_after_lost_reply(self):
        self.prepare(30)
        self.register_fade()
        gate = self.relay.arm(Gate('/fade/beat', matches={'beat': 'p1'}, drop_reply=True))
        pending = self.trigger_beat('p1')
        self.assertEqual(pending, {'status': 'pending', 'session': 'R1',
                                   'fade': 'P', 'beat': 'p1'})
        self.assertTrue(gate.committed_reply.is_set())
        run = self.trigger_beat('p1')
        self.assertEqual((run['seq'], run['level']), (2, 50))
        self.assertEqual(self.trigger_beat('p1'), run)
        self.assertEqual(self.current()['seq'], 2)
        plan = self.fade_plan()
        self.assertEqual((plan['status'], plan['executed']), ('active', [run]))

    def test_zero_delta_beat_is_recorded(self):
        self.prepare(30)
        self.register_fade('P', (('p1', 0), ('p2', 20)))
        run = self.trigger_beat('p1')
        self.assertEqual((run['seq'], run['level'], run['delta']), (2, 30, 0))
        self.assertEqual((self.current()['seq'], self.current()['level']), (2, 30))
        plan = self.fade_plan()
        self.assertEqual((plan['status'], plan['executed']), ('active', [run]))
        follow = self.trigger_beat('p2')
        self.assertEqual((follow['seq'], follow['level']), (3, 50))

    def test_query_recovers_lost_registration(self):
        self.prepare(30)
        gate = self.relay.arm(Gate('/fade', matches={'fade': 'P'}, drop_reply=True))
        pending = self.register_fade()
        self.assertEqual(pending, {'session': 'R1', 'fixture': 'F1', 'fade': 'P',
                                   'status': 'pending', 'executed': []})
        self.assertTrue(gate.committed_reply.is_set())
        plan = self.fade_plan()
        self.assertEqual((plan['status'], plan['executed']), ('active', []))
        run = self.trigger_beat('p1')
        self.assertEqual((run['seq'], run['level']), (2, 50))


class TestFadeTakeover(RehearsalCase):
    def test_local_first_aborts_in_flight_beat(self):
        self.prepare(30)
        self.register_fade()
        lost = self.relay.arm(Gate('/fade/beat', matches={'beat': 'p1'}, drop_reply=True))
        pending = self.trigger_beat('p1')
        self.assertEqual(pending['status'], 'pending')
        self.assertTrue(lost.committed_reply.is_set())
        held = self.relay.arm(Gate('/fade/beat', matches={'beat': 'p2'}, hold=True))
        with ThreadPoolExecutor(max_workers=1) as workers:
            delivery = workers.submit(self.trigger_beat, 'p2')
            try:
                self.assertTrue(held.entered.wait(timeout=8))
                local = self.adjust('L', -5, onsite=True)
                self.assertEqual((local['seq'], local['level']), (3, 45))
            finally:
                held.release.set()
            self.reject(409, 'fade_not_active', delivery.result, timeout=10)
        current = self.current()
        self.assertEqual((current['seq'], current['level']), (3, 45))
        plan = self.fade_plan()
        self.assertEqual(plan['status'], 'manual_stop')
        self.assertEqual(len(plan['executed']), 1)
        first = plan['executed'][0]
        self.assertEqual((first['beat'], first['seq'], first['level']), ('p1', 2, 50))
        self.restart()
        plan = self.fade_plan()
        self.assertEqual(plan['status'], 'manual_stop')
        self.assertEqual(plan['executed'], [first])
        self.assertEqual(self.trigger_beat('p1'), first)
        self.assertEqual(self.current()['seq'], 3)
        self.reject(409, 'fade_not_active', self.trigger_beat, 'p2')
        print(json.dumps({'fade_takeover': {
            'lost_reply': pending, 'verified_plan': plan, 'reclaimed': first,
            'local': local, 'current': current,
        }}, ensure_ascii=False))

    def test_beat_first_then_local_keeps_prefix(self):
        self.prepare(30)
        self.register_fade()
        first = self.trigger_beat('p1')
        second = self.trigger_beat('p2')
        self.assertEqual((second['seq'], second['level']), (3, 70))
        local = self.adjust('L', -5, onsite=True)
        self.assertEqual((local['seq'], local['level']), (4, 65))
        plan = self.fade_plan()
        self.assertEqual(plan['status'], 'manual_stop')
        self.assertEqual(plan['executed'], [first, second])
        self.reject(409, 'fade_not_active', self.trigger_beat, 'p3')
        self.assertEqual(self.trigger_beat('p2'), second)
        self.assertEqual(self.current()['seq'], 4)

    def test_zero_delta_local_takeover(self):
        self.prepare(30)
        self.register_fade()
        local = self.adjust('Z', 0, onsite=True)
        self.assertEqual((local['seq'], local['level']), (2, 30))
        plan = self.fade_plan()
        self.assertEqual((plan['status'], plan['executed']), ('manual_stop', []))
        self.reject(409, 'fade_not_active', self.trigger_beat, 'p1')

    def test_other_actions_do_not_abort(self):
        for fixture in ('F1', 'F2'):
            self.post('/fixture', fixture=fixture, label=fixture)
        edition = self.make_edition({'F1': 30, 'F2': 40})
        self.post('/open', session='R1', edition=edition['edition'])
        self.register_fade()
        self.adjust('L2', -5, fixture='F2', onsite=True)
        self.adjust('A', 5)
        self.assertEqual(self.fade_plan()['status'], 'active')
        run = self.trigger_beat('p1')
        self.assertEqual((run['seq'], run['level']), (5, 55))

    def test_reclaimed_local_does_not_abort(self):
        self.prepare(30)
        local = self.adjust('L', -5, onsite=True)
        self.register_fade()
        self.assertEqual(self.adjust('L', -5, onsite=True), local)
        self.assertEqual(self.fade_plan()['status'], 'active')
        run = self.trigger_beat('p1')
        self.assertEqual((run['seq'], run['level']), (3, 45))


class TestFadeRegistrationLoss(RehearsalCase):
    def test_registration_dropped_before_forward(self):
        self.prepare(30)
        gate = self.relay.arm(Gate('/fade', matches={'fade': 'P'}, drop_before=True))
        pending = self.register_fade()
        self.assertEqual((pending['status'], pending['executed']), ('pending', []))
        self.assertTrue(gate.entered.is_set())
        queried = self.fade_plan()
        self.assertEqual((queried['status'], queried['executed']), ('pending', []))
        local = self.adjust('Z', 0, onsite=True)
        self.assertEqual((local['seq'], local['level']), (2, 30))
        plan = self.register_fade()
        self.assertEqual((plan['status'], plan['executed']), ('active', []))
        run = self.trigger_beat('p1')
        self.assertEqual((run['seq'], run['level']), (3, 50))

    def test_accepted_registration_lost_reply_then_takeover(self):
        self.prepare(30)
        gate = self.relay.arm(Gate('/fade', matches={'fade': 'P'}, drop_reply=True))
        pending = self.register_fade()
        self.assertEqual((pending['status'], pending['executed']), ('pending', []))
        self.assertTrue(gate.committed_reply.is_set())
        local = self.adjust('L', -5, onsite=True)
        self.assertEqual((local['seq'], local['level']), (2, 25))
        plan = self.register_fade()
        self.assertEqual((plan['status'], plan['executed']), ('manual_stop', []))
        self.assertEqual(self.fade_plan(), plan)
        self.reject(409, 'fade_not_active', self.trigger_beat, 'p1')


class TestFadeSealAndReview(RehearsalCase):
    def test_seal_stops_in_flight_beat(self):
        self.prepare(30)
        self.register_fade()
        first = self.trigger_beat('p1')
        self.assertEqual((first['seq'], first['level']), (2, 50))
        held = self.relay.arm(Gate('/fade/beat', matches={'beat': 'p2'}, hold=True))
        with ThreadPoolExecutor(max_workers=1) as workers:
            delivery = workers.submit(self.trigger_beat, 'p2')
            try:
                self.assertTrue(held.entered.wait(timeout=8))
                closed = self.post('/close', session='R1')
            finally:
                held.release.set()
            self.reject(409, 'fade_not_active', delivery.result, timeout=10)
        plan = self.fade_plan()
        self.assertEqual(plan['status'], 'seal_stop')
        self.assertEqual(plan['executed'], [first])
        self.assertEqual(self.trigger_beat('p1'), first)
        report = self.get('/report', report=closed['report'])
        self.assertEqual([(row['seq'], row['action'], row['kind'], row['level'])
                          for row in report['timeline']],
                         [(1, 'F1', 'initial', 30), (2, '["P","p1"]', 'fade', 50)])
        self.assertEqual(self.register_fade(), plan)
        self.reject(409, 'session_not_open', self.register_fade, 'Q')

    def test_withdrawal_recompute_includes_fade_delta(self):
        self.prepare(80)
        self.register_fade('P', (('p1', 10),))
        a = self.adjust('A', 30)
        beat = self.trigger_beat('p1')
        c = self.adjust('C', -10)
        self.assertEqual([row['level'] for row in (a, beat, c)], [100, 100, 90])
        self.assertEqual([row['seq'] for row in (a, beat, c)], [2, 3, 4])
        withdrawn = self.withdraw()
        self.assertEqual((withdrawn['seq'], withdrawn['level']), (5, 80))
        self.assertEqual(self.current()['level'], 80)
        self.assertEqual(self.trigger_beat('p1'), beat)
        self.assertEqual(beat['level'], 100)
        self.reject(404, 'unknown_target', self.withdraw, 'W2', 'p1')
        self.reject(404, 'unknown_target', self.withdraw, 'W3', '["P","p1"]')
        closed = self.post('/close', session='R1')
        report = self.get('/report', report=closed['report'])
        self.assertEqual([row['level'] for row in report['timeline']],
                         [80, 100, 100, 90, 80])
        fade_rows = [row for row in report['timeline'] if row['kind'] == 'fade']
        self.assertEqual([(row['seq'], row['level'], row['action']) for row in fade_rows],
                         [(3, 100, '["P","p1"]')])
        self.assertEqual([(row['seq'], row['action'], row['source'], row['kind'])
                          for row in report['sources']],
                         [(1, 'F1', 'initial', 'initial'), (2, 'A', 'desk', 'adjust'),
                          (3, '["P","p1"]', 'desk', 'fade'), (4, 'C', 'desk', 'adjust'),
                          (5, 'W', 'desk', 'withdraw')])


class TestFadePendingQuery(RehearsalCase):
    def test_pending_query_keeps_verified_prefix(self):
        self.prepare(30)
        self.register_fade()
        first = self.trigger_beat('p1')
        self.lamp.stop()
        try:
            plan = self.fade_plan()
            self.assertEqual(plan['status'], 'pending')
            self.assertEqual(plan['executed'], [first])
            pending = self.trigger_beat('p2')
            self.assertEqual(pending, {'status': 'pending', 'session': 'R1',
                                       'fade': 'P', 'beat': 'p2'})
            self.assertEqual(self.trigger_beat('p1'), first)
        finally:
            self.lamp.start()
            self.relay.target = self.lamp.url
        plan = self.fade_plan()
        self.assertEqual((plan['status'], plan['executed']), ('active', [first]))
        run = self.trigger_beat('p2')
        self.assertEqual((run['seq'], run['level']), (3, 70))
