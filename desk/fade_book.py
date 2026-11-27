from dataclasses import dataclass
import json

from service_support import Problem, json_text


@dataclass(frozen=True)
class FadeBook:
    session: str
    fade: str
    fixture: str
    beats: list


def ensure_fade_book_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS fade_plans (
        session TEXT NOT NULL REFERENCES sessions(session),
        fade TEXT NOT NULL,
        fixture TEXT NOT NULL,
        beats_json TEXT NOT NULL,
        PRIMARY KEY (session, fade)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS fade_verified (
        session TEXT NOT NULL,
        fade TEXT NOT NULL,
        beat TEXT NOT NULL,
        delta INTEGER NOT NULL,
        seq INTEGER NOT NULL,
        level INTEGER NOT NULL,
        PRIMARY KEY (session, fade, beat),
        FOREIGN KEY (session, fade) REFERENCES fade_plans(session, fade)
    )''')


def read_fade_book(db, session, fade):
    row = db.execute('''SELECT fixture, beats_json FROM fade_plans
                        WHERE session = ? AND fade = ?''', (session, fade)).fetchone()
    if row is None:
        return None
    return FadeBook(session, fade, row['fixture'], json.loads(row['beats_json']))


def bind_fade_book(db, session, fixture, fade, beats):
    plan = read_fade_book(db, session, fade)
    if plan is not None:
        if plan.fixture != fixture or plan.beats != beats:
            raise Problem(409, 'request_conflict')
        return plan
    db.execute('INSERT INTO fade_plans VALUES (?, ?, ?, ?)',
               (session, fade, fixture, json_text(beats)))
    return FadeBook(session, fade, fixture, beats)


def record_verified_beat(db, session, fade, execution):
    db.execute('''INSERT INTO fade_verified VALUES (?, ?, ?, ?, ?, ?)
                  ON CONFLICT(session, fade, beat) DO NOTHING''',
               (session, fade, execution['beat'], execution['delta'],
                execution['seq'], execution['level']))


def read_verified_beats(db, session, fade):
    rows = db.execute('''SELECT beat, delta, seq, level FROM fade_verified
                         WHERE session = ? AND fade = ?''', (session, fade))
    return {row['beat']: {'beat': row['beat'], 'delta': row['delta'],
                          'seq': row['seq'], 'level': row['level']} for row in rows}
