import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from lamp.service import make_lamp_server
from rehearsal.application import make_console_server
from service_support import Problem, request_json
from tests.support import Gate, Relay


@contextmanager
def running(server):
    with server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            worker.join()


def run(console, lamp, incident):
    request_json(console, '/fixture', body={'fixture': 'F1', 'label': '前区灯'})
    for initial in (80, 30):
        request_json(console, '/draft', body={'scene': 'opening', 'levels': {'F1': initial}})
        edition = request_json(console, '/proof', body={'scene': 'opening'})
        if initial == 80:
            selected = edition['edition']
    opened = request_json(console, '/open', body={'session': 'R1', 'edition': selected})
    ref = {'session': 'R1', 'fixture': 'F1'}
    before = [opened['initial'][0]['level']]
    for base, route, action, delta in (
        (console, '/adjust', 'A', 30), (lamp, '/local', 'L', 10), (console, '/adjust', 'C', -10),
    ):
        receipt = request_json(base, route, body={**ref, 'action': action, 'delta': delta})
        before.append(receipt['level'])
    if before != [80, 100, 100, 90]:
        raise RuntimeError(f'unexpected setup levels: {before}')
    withdrawn = request_json(console, '/withdraw', body={**ref, 'action': 'W', 'target': 'A'})
    current = request_json(lamp, '/current', query=ref)
    if (withdrawn.get('status') != 'applied' or withdrawn.get('action') != 'W'
            or withdrawn.get('seq') != 5 or current.get('seq') != 5
            or current.get('action') != 'W' or type(withdrawn.get('level')) is not int
            or type(current.get('level')) is not int):
        raise RuntimeError(f'withdrawal did not confirm an emission: {withdrawn}, {current}')
    actual = [withdrawn['level'], current['level']]
    if actual != [80, 80]:
        print(f'WRONG_UNDO_LEVEL expected=[80, 80] actual={actual}', file=sys.stderr)
        return 1
    if incident:
        print(json.dumps({'before': before, 'withdrawal': withdrawn, 'current': current}))
        return 0
    original = request_json(console, '/receipt', query={'session': 'R1', 'action': 'W'})
    closed = request_json(console, '/close', body={'session': 'R1'})
    report = request_json(console, '/report', query={'report': closed['report']})
    levels = [row['level'] for row in report['timeline']]
    identities = [(row['source'], row['action']) for row in report['sources']]
    if (original != withdrawn or levels != [80, 100, 100, 90, 80]
            or identities != [('initial', 'F1'), ('desk', 'A'), ('local', 'L'),
                              ('desk', 'C'), ('desk', 'W')]):
        raise RuntimeError('handoff report differs from the actual rehearsal')
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def run_fade(console, lamp, relay):
    request_json(console, '/draft', body={'scene': 'fade-rehearsal', 'levels': {'F1': 30}})
    edition = request_json(console, '/proof', body={'scene': 'fade-rehearsal'})
    request_json(console, '/open', body={'session': 'R2', 'edition': edition['edition']})
    beats = [{'beat': name, 'delta': 20} for name in ('p1', 'p2', 'p3')]
    plan = request_json(console, '/fade',
                        body={'session': 'R2', 'fixture': 'F1', 'fade': 'P', 'beats': beats})
    if plan['status'] != 'active' or plan['executed'] != []:
        raise RuntimeError(f'fade registration not accepted: {plan}')
    lost = relay.arm(Gate('/fade/beat', matches={'beat': 'p1'}, drop_reply=True))
    pending = request_json(console, '/fade/beat',
                           body={'session': 'R2', 'fade': 'P', 'beat': 'p1'})
    if pending.get('status') != 'pending' or not lost.committed_reply.is_set():
        raise RuntimeError(f'first beat reply was not lost in transit: {pending}')
    verified = request_json(console, '/fade', query={'session': 'R2', 'fade': 'P'})
    first = verified['executed'][0] if len(verified['executed']) == 1 else None
    if (verified['status'] != 'active' or first is None
            or (first['beat'], first['seq'], first['level']) != ('p1', 2, 50)):
        raise RuntimeError(f'original-number verification failed: {verified}')
    reclaimed = request_json(console, '/fade/beat',
                             body={'session': 'R2', 'fade': 'P', 'beat': 'p1'})
    if reclaimed != first:
        raise RuntimeError(f'reclaim differed from the first execution: {reclaimed}')
    held = relay.arm(Gate('/fade/beat', matches={'beat': 'p2'}, hold=True))
    with ThreadPoolExecutor(max_workers=1) as workers:
        delivery = workers.submit(request_json, console, '/fade/beat',
                                  body={'session': 'R2', 'fade': 'P', 'beat': 'p2'})
        try:
            if not held.entered.wait(timeout=8):
                raise RuntimeError('second beat did not reach the relay')
            local = request_json(lamp, '/local', body={'session': 'R2', 'fixture': 'F1',
                                                       'action': 'L2', 'delta': -5})
        finally:
            held.release.set()
        try:
            late = delivery.result(timeout=10)
        except Problem as exc:
            late = {'http': exc.status, 'error': exc.code}
    if (local['seq'], local['level']) != (3, 45):
        raise RuntimeError(f'onsite takeover not applied first: {local}')
    if not isinstance(late, dict) or late.get('http') != 409:
        raise RuntimeError(f'in-flight beat was not refused after the takeover: {late}')
    plan = request_json(console, '/fade', query={'session': 'R2', 'fade': 'P'})
    current = request_json(lamp, '/current', query={'session': 'R2', 'fixture': 'F1'})
    if (plan['status'] != 'manual_stop' or plan['executed'] != [first]
            or (current['seq'], current['level']) != (3, 45)):
        raise RuntimeError(f'in-flight takeover mishandled: {plan}, {current}')
    closed = request_json(console, '/close', body={'session': 'R2'})
    report = request_json(console, '/report', query={'report': closed['report']})
    levels = [row['level'] for row in report['timeline']]
    if levels != [30, 50, 45]:
        raise RuntimeError(f'fade report mismatch: {levels}')
    print(json.dumps({'fade': {
        'registered': {'session': 'R2', 'fixture': 'F1', 'fade': 'P', 'beats': beats},
        'lost_reply': pending,
        'verified_by_number': verified,
        'reclaimed': reclaimed,
        'takeover': local,
        'late_beat_refused': late,
        'final_plan': plan,
        'report_levels': levels,
    }}, ensure_ascii=False, indent=2))
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--incident', action='store_true')
    args = parser.parse_args()
    with TemporaryDirectory() as folder:
        root = Path(folder)
        with running(make_lamp_server(root / 'lamp.sqlite')) as lamp:
            relay = Relay()
            relay.target = lamp
            try:
                with running(make_console_server(root / 'console.sqlite', relay.url)) as console:
                    code = run(console, lamp, args.incident)
                    if code != 0 or args.incident:
                        return code
                    return run_fade(console, lamp, relay)
            finally:
                relay.stop()


if __name__ == '__main__':
    raise SystemExit(main())
