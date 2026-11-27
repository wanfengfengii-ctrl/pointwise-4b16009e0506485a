from desk.fade_book import (
    bind_fade_book,
    read_fade_book,
    read_verified_beats,
    record_verified_beat,
)
from rehearsal.bindings import has_binding
from rehearsal.sessions import read_session
from service_support import (
    Problem,
    TransportError,
    database,
    fade_beats_field,
    text_field,
    valid_level,
)

PLAN_STATUSES = ('active', 'completed', 'manual_stop', 'seal_stop')


def _execution(plan, beat, verified):
    return {'session': plan.session, 'fixture': plan.fixture, 'fade': plan.fade,
            'beat': beat, 'delta': verified['delta'], 'seq': verified['seq'],
            'level': verified['level']}


def _verified_prefix(plan, verified):
    executed = []
    for item in plan.beats:
        found = verified.get(item['beat'])
        if found is None:
            break
        executed.append(_execution(plan, item['beat'], found))
    return executed


def _pending_plan(plan, executed):
    return {'session': plan.session, 'fixture': plan.fixture, 'fade': plan.fade,
            'status': 'pending', 'executed': executed}


def _cached_prefix(path, plan):
    with database(path) as db:
        verified = read_verified_beats(db, plan.session, plan.fade)
    return _verified_prefix(plan, verified)


def _valid_execution(plan, item, execution):
    if not isinstance(execution, dict):
        return False
    seq = execution.get('seq')
    return (execution.get('session') == plan.session
            and execution.get('fixture') == plan.fixture
            and execution.get('fade') == plan.fade
            and execution.get('beat') == item['beat']
            and execution.get('delta') == item['delta']
            and type(seq) is int and seq >= 1
            and valid_level(execution.get('level')))


def _valid_plan_reply(plan, reply):
    if not isinstance(reply, dict) or reply.get('status') not in PLAN_STATUSES:
        return False
    executed = reply.get('executed')
    if (reply.get('session') != plan.session or reply.get('fixture') != plan.fixture
            or reply.get('fade') != plan.fade or not isinstance(executed, list)
            or len(executed) > len(plan.beats)):
        return False
    return all(_valid_execution(plan, item, execution)
               for item, execution in zip(plan.beats, executed))


def _offer(lamp_call):
    try:
        return lamp_call()
    except TransportError:
        return None
    except Problem as exc:
        if exc.status >= 500:
            return None
        raise


def _confirm_plan(path, plan, reply):
    if not _valid_plan_reply(plan, reply):
        return None
    with database(path, write=True) as db:
        for execution in reply['executed']:
            record_verified_beat(db, plan.session, plan.fade, execution)
    return reply


def submit_fade(path, lamp, body):
    session = text_field(body, 'session')
    fixture = text_field(body, 'fixture')
    fade = text_field(body, 'fade')
    beats = fade_beats_field(body)
    with database(path, write=True) as db:
        if read_fade_book(db, session, fade) is None:
            current = read_session(db, session)
            if current is None:
                raise Problem(404, 'unknown_session')
            if current.state != 'open':
                raise Problem(409, 'session_not_open')
            if not has_binding(db, session, fixture):
                raise Problem(404, 'unknown_binding')
        plan = bind_fade_book(db, session, fixture, fade, beats)
    reply = _offer(lambda: lamp.register_fade(session, fixture, fade, beats))
    confirmed = _confirm_plan(path, plan, reply)
    if confirmed is None:
        return _pending_plan(plan, _cached_prefix(path, plan))
    return confirmed


def submit_fade_beat(path, lamp, body):
    session = text_field(body, 'session')
    fade = text_field(body, 'fade')
    beat = text_field(body, 'beat')
    with database(path) as db:
        plan = read_fade_book(db, session, fade)
        if plan is None:
            raise Problem(404, 'unknown_fade')
        item = next((entry for entry in plan.beats if entry['beat'] == beat), None)
        if item is None:
            raise Problem(404, 'unknown_beat')
        verified = read_verified_beats(db, session, fade).get(beat)
    if verified is not None:
        return _execution(plan, beat, verified)
    reply = _offer(lambda: lamp.trigger_fade_beat(session, fade, beat))
    if reply is not None and _valid_execution(plan, item, reply):
        with database(path, write=True) as db:
            record_verified_beat(db, session, fade, reply)
        return reply
    return {'status': 'pending', 'session': session, 'fade': fade, 'beat': beat}


def read_fade(path, lamp, query):
    session = text_field(query, 'session')
    fade = text_field(query, 'fade')
    with database(path) as db:
        plan = read_fade_book(db, session, fade)
    if plan is None:
        raise Problem(404, 'unknown_fade')
    try:
        reply = _offer(lambda: lamp.read_fade(session, fade))
    except Problem as exc:
        if exc.status != 404:
            raise
        reply = None
    confirmed = _confirm_plan(path, plan, reply)
    if confirmed is None:
        return _pending_plan(plan, _cached_prefix(path, plan))
    return confirmed
