from dataclasses import dataclass
import json

from lamp.action_history import record_intent
from lamp.emissions import append_emission, read_current
from lamp.levels import advance_level
from service_support import Problem, database, fade_beats_field, json_text, text_field


@dataclass(frozen=True)
class FadePlan:
    session: str
    fade: str
    fixture: str
    beats: list
    status: str


def ensure_fade_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS fade_plans (
        session TEXT NOT NULL,
        fade TEXT NOT NULL,
        fixture TEXT NOT NULL,
        beats_json TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('active', 'completed', 'manual_stop', 'seal_stop')),
        PRIMARY KEY (session, fade),
        FOREIGN KEY (session, fixture) REFERENCES lamp_bindings(session, fixture)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS fade_beat_runs (
        session TEXT NOT NULL,
        fade TEXT NOT NULL,
        beat TEXT NOT NULL,
        seq INTEGER NOT NULL,
        PRIMARY KEY (session, fade, beat),
        UNIQUE (session, seq),
        FOREIGN KEY (session, fade) REFERENCES fade_plans(session, fade),
        FOREIGN KEY (session, seq) REFERENCES emissions(session, seq)
    )''')


def _read_plan(db, session, fade):
    row = db.execute('''SELECT fixture, beats_json, status FROM fade_plans
                        WHERE session = ? AND fade = ?''', (session, fade)).fetchone()
    if row is None:
        return None
    return FadePlan(session, fade, row['fixture'], json.loads(row['beats_json']), row['status'])


def _beat_runs(db, session, fade):
    rows = db.execute('''SELECT r.beat, e.seq, e.level, i.delta
                         FROM fade_beat_runs AS r
                         JOIN emissions AS e ON e.session = r.session AND e.seq = r.seq
                         JOIN action_intents AS i ON i.session = r.session AND i.seq = r.seq
                         WHERE r.session = ? AND r.fade = ?''', (session, fade))
    return {row['beat']: (row['seq'], row['level'], int(row['delta'])) for row in rows}


def _execution(plan, beat, seq, level, delta):
    return {'session': plan.session, 'fixture': plan.fixture, 'fade': plan.fade,
            'beat': beat, 'delta': delta, 'seq': seq, 'level': level}


def _plan_state(db, plan):
    runs = _beat_runs(db, plan.session, plan.fade)
    executed = []
    for item in plan.beats:
        run = runs.get(item['beat'])
        if run is None:
            break
        seq, level, delta = run
        executed.append(_execution(plan, item['beat'], seq, level, delta))
    return {'session': plan.session, 'fixture': plan.fixture, 'fade': plan.fade,
            'status': plan.status, 'executed': executed}


def register_fade(path, body):
    session = text_field(body, 'session')
    fixture = text_field(body, 'fixture')
    fade = text_field(body, 'fade')
    beats = fade_beats_field(body)
    with database(path, write=True) as db:
        plan = _read_plan(db, session, fade)
        if plan is not None:
            if plan.fixture != fixture or plan.beats != beats:
                raise Problem(409, 'request_conflict')
            return _plan_state(db, plan)
        state = db.execute('SELECT cutoff FROM lamp_sessions WHERE session = ?',
                           (session,)).fetchone()
        if state is None:
            raise Problem(404, 'unknown_session')
        if state['cutoff'] is not None:
            raise Problem(409, 'session_closed')
        binding = db.execute('''SELECT 1 FROM lamp_bindings
                                WHERE session = ? AND fixture = ?''',
                             (session, fixture)).fetchone()
        if binding is None:
            raise Problem(404, 'unknown_binding')
        busy = db.execute('''SELECT 1 FROM fade_plans
                             WHERE session = ? AND fixture = ? AND status = 'active' ''',
                          (session, fixture)).fetchone()
        if busy is not None:
            raise Problem(409, 'fade_in_progress')
        db.execute('INSERT INTO fade_plans VALUES (?, ?, ?, ?, ?)',
                   (session, fade, fixture, json_text(beats), 'active'))
        plan = FadePlan(session, fade, fixture, beats, 'active')
        return _plan_state(db, plan)


def trigger_beat(path, body):
    session = text_field(body, 'session')
    fade = text_field(body, 'fade')
    beat = text_field(body, 'beat')
    with database(path, write=True) as db:
        plan = _read_plan(db, session, fade)
        if plan is None:
            raise Problem(404, 'unknown_fade')
        table = {item['beat']: item['delta'] for item in plan.beats}
        if beat not in table:
            raise Problem(404, 'unknown_beat')
        runs = _beat_runs(db, session, fade)
        if beat in runs:
            seq, level, delta = runs[beat]
            return _execution(plan, beat, seq, level, delta)
        if plan.status != 'active':
            raise Problem(409, 'fade_not_active')
        next_beat = next(item['beat'] for item in plan.beats if item['beat'] not in runs)
        if beat != next_beat:
            raise Problem(409, 'beat_out_of_order')
        current = read_current(db, session, plan.fixture)
        delta = table[beat]
        level = advance_level(current.level, delta)
        action = json_text([fade, beat])
        emitted = append_emission(db, session, plan.fixture, 'desk', 'fade', action, level)
        record_intent(db, emitted, delta)
        db.execute('INSERT INTO fade_beat_runs VALUES (?, ?, ?, ?)',
                   (session, fade, beat, emitted.seq))
        if len(runs) + 1 == len(plan.beats):
            db.execute('''UPDATE fade_plans SET status = 'completed'
                          WHERE session = ? AND fade = ?''', (session, fade))
        return _execution(plan, beat, emitted.seq, level, delta)


def read_fade(path, session, fade):
    with database(path) as db:
        plan = _read_plan(db, session, fade)
        if plan is None:
            raise Problem(404, 'unknown_fade')
        return _plan_state(db, plan)


def abort_fixture_fades(db, session, fixture):
    db.execute('''UPDATE fade_plans SET status = 'manual_stop'
                  WHERE session = ? AND fixture = ? AND status = 'active' ''',
               (session, fixture))


def seal_session_fades(db, session):
    db.execute('''UPDATE fade_plans SET status = 'seal_stop'
                  WHERE session = ? AND status = 'active' ''', (session,))
