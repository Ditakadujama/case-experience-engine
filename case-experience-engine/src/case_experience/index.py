"""Small, separate time-slice index for the first 100 patients; no matcher DB access."""
import json
import math
import re
import sqlite3
import os
from collections import Counter
from pathlib import Path
from .models import Timeline, PastCase
from .temporal import make_past, known_at, BoundaryError


def tokens(text):
    terms = re.findall(r'[a-z0-9]+|[\u4e00-\u9fff]', text.lower())
    return terms + [a+b for a,b in zip(terms, terms[1:]) if len(a)==len(b)==1]


class SliceIndex:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as c:
            c.execute('CREATE TABLE IF NOT EXISTS slices (case_id TEXT, anchor TEXT, patient_id TEXT, dataset TEXT, payload TEXT, PRIMARY KEY(case_id,anchor))')
            c.execute('CREATE TABLE IF NOT EXISTS timelines (case_id TEXT PRIMARY KEY, payload TEXT)')
        os.chmod(self.path, 0o600)

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def ingest(self, timeline: Timeline):
        # Never select anchors using future outcome or treatment response.
        if timeline.provenance_kind != 'original_timestamped':
            raise BoundaryError('拒绝摘要索引；需要原始事件时间和可用时间')
        anchors = sorted({known_at(e) for e in timeline.events})
        if len(anchors) > 500:
            raise BoundaryError('单病例超过 500 个时点，请在上游提供经过审核的临床快照')
        slices = [make_past(timeline, a) for a in anchors]
        with self.connect() as c:
            c.execute('DELETE FROM slices WHERE case_id=?', (timeline.case_id,))
            c.executemany('INSERT INTO slices VALUES (?,?,?,?,?)',
                          [(s.case_id, s.anchor_time.isoformat(), s.patient_id, timeline.dataset, s.model_dump_json()) for s in slices])
            c.execute('INSERT OR REPLACE INTO timelines VALUES (?,?)', (timeline.case_id, timeline.model_dump_json()))
        return len(slices)

    def timeline(self, case_id):
        with self.connect() as c:
            row = c.execute('SELECT payload FROM timelines WHERE case_id=?', (case_id,)).fetchone()
        if not row:
            raise BoundaryError('本地不存在已导入时间线')
        return Timeline.model_validate_json(row[0])

    def stats(self):
        with self.connect() as c:
            return {row[0]: {'slices':row[1], 'patients':row[2]} for row in c.execute(
                'SELECT dataset,COUNT(*),COUNT(DISTINCT patient_id) FROM slices GROUP BY dataset')}

    def patients(self, dataset):
        with self.connect() as c:
            return [row[0] for row in c.execute(
                'SELECT DISTINCT patient_id FROM slices WHERE dataset=? ORDER BY patient_id', (dataset,))]

    def search(self, query, exclude_patient, dataset, limit=20):
        with self.connect() as c:
            rows = c.execute('SELECT payload FROM slices WHERE patient_id<>? AND dataset=?', (exclude_patient,dataset)).fetchall()
        cases = [PastCase.model_validate_json(r[0]) for r in rows]
        # Match the state at Anchor rather than accumulated descriptions of old phases.
        # All selection remains exclusively within each validated Past snapshot.
        docs = [Counter(tokens(' '.join(e.text for e in
            ([e for e in s.past_state if e.kind=='observation'][-2:]+
             [e for e in s.past_state if e.kind=='treatment'][-2:])))) for s in cases]
        if not docs:
            return []
        q = Counter(tokens(query))
        df = Counter(t for d in docs for t in d)
        avg = sum(sum(d.values()) for d in docs)/len(docs)
        ranked = []
        for case, doc in zip(cases,docs):
            score = sum(math.log(1+(len(docs)-df[t]+.5)/(df[t]+.5))*doc[t]*2.2 /
                        (doc[t]+1.2*(.25+.75*sum(doc.values())/max(avg,1))) for t in q if doc[t])
            if score > 0:
                case.similarity_score = score
                ranked.append(case)
        # One best anchor per patient, across encounters. Ties prefer earlier anchors.
        ranked.sort(key=lambda x:(-x.similarity_score,x.anchor_time,x.case_id))
        chosen=[]; seen=set()
        for case in ranked:
            if case.patient_id in seen:
                continue
            seen.add(case.patient_id);case.rank=len(chosen)+1;chosen.append(case)
            if len(chosen) == min(limit,20):
                break
        return chosen
