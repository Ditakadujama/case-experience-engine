"""Compact retrospective date index: store each source timeline once, retrieve using FTS5."""
import json
import os
import sqlite3
from collections import Counter
from datetime import datetime
from pathlib import Path
from .index import SliceIndex, tokens
from .temporal import make_past, comparison_time, BoundaryError


class SummaryIndex(SliceIndex):
    def __init__(self,path,source_signature=None):
        self.path=Path(path);self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        with self.connect() as c:
            c.execute('CREATE TABLE IF NOT EXISTS slices (case_id TEXT, anchor TEXT, patient_id TEXT, dataset TEXT, payload TEXT, PRIMARY KEY(case_id,anchor))')
            c.execute('CREATE TABLE IF NOT EXISTS timelines (case_id TEXT PRIMARY KEY, payload TEXT)')
            c.execute('CREATE VIRTUAL TABLE IF NOT EXISTS slice_fts USING fts5(case_id UNINDEXED,anchor UNINDEXED,patient_id UNINDEXED,dataset UNINDEXED,terms)')
            c.execute('CREATE INDEX IF NOT EXISTS slices_dataset_patient ON slices(dataset,patient_id)')
            c.execute('CREATE TABLE IF NOT EXISTS index_meta (key TEXT PRIMARY KEY,value TEXT)')
            if source_signature:
                existing=c.execute("SELECT value FROM index_meta WHERE key='source_signature'").fetchone()
                if existing and existing[0]!=source_signature:
                    raise BoundaryError('摘要索引来源与连接配置不同，请使用独立数据目录重新同步')
                c.execute("INSERT OR IGNORE INTO index_meta VALUES ('source_signature',?)",(source_signature,))
        os.chmod(self.path,0o600)

    def ingest(self,timeline):
        if timeline.provenance_kind!='retrospective_summary' or timeline.dataset!='clinical':
            raise BoundaryError('摘要索引只接受临床回顾性摘要')
        anchors=sorted({comparison_time(e) for e in timeline.events})
        if len(anchors)>500:raise BoundaryError('单病例超过500个日期')
        rows=[];fts=[]
        # Store dates and a whole-version digest, not a copy of all past events at every date.
        from .temporal import snapshot_hash
        version=snapshot_hash(timeline.events)
        ordered=sorted(timeline.events,key=lambda e:(comparison_time(e),e.event_id))
        past=[];offset=0
        for anchor in anchors:
            while offset<len(ordered) and comparison_time(ordered[offset])<=anchor:
                past.append(ordered[offset]);offset+=1
            recent=[e for e in past if e.kind=='observation'][-2:]+[e for e in past if e.kind=='treatment'][-2:]
            terms=' '.join(tokens(' '.join(e.text for e in recent)))
            rows.append((timeline.case_id,anchor.isoformat(),timeline.patient_id,timeline.dataset,json.dumps({'version':version})))
            fts.append((timeline.case_id,anchor.isoformat(),timeline.patient_id,timeline.dataset,terms))
        with self.connect() as c:
            c.execute('DELETE FROM slices WHERE case_id=?',(timeline.case_id,))
            c.execute('DELETE FROM slice_fts WHERE case_id=?',(timeline.case_id,))
            c.executemany('INSERT INTO slices VALUES (?,?,?,?,?)',rows)
            c.executemany('INSERT INTO slice_fts VALUES (?,?,?,?,?)',fts)
            c.execute('INSERT OR REPLACE INTO timelines VALUES (?,?)',(timeline.case_id,timeline.model_dump_json()))
        return len(rows)

    def search(self,query,exclude_patient,dataset,limit=20):
        # Prefer informative bi-grams and words. Bound expressions for long clinical inputs.
        terms=Counter(t for t in tokens(query) if len(t)>1)
        if not terms:terms=Counter(tokens(query))
        expression=' OR '.join('"'+term.replace('"','""')+'"' for term,_ in terms.most_common(160))
        if not expression:return []
        target=min(limit,20)
        if target<=0:return []
        chosen=[];seen=set();batch_size=256;offset=0
        with self.connect() as c:
            while len(chosen)<target:
                rows=c.execute('SELECT case_id,anchor,patient_id,bm25(slice_fts) AS score FROM slice_fts '
                    'WHERE slice_fts MATCH ? AND patient_id<>? AND dataset=? ORDER BY score,anchor,case_id LIMIT ? OFFSET ?',
                    (expression,exclude_patient,dataset,batch_size,offset)).fetchall()
                for case_id,anchor,patient,score in rows:
                    if patient in seen:continue
                    seen.add(patient)
                    row=c.execute('SELECT payload FROM timelines WHERE case_id=?',(case_id,)).fetchone()
                    from .models import Timeline
                    case=make_past(Timeline.model_validate_json(row[0]),datetime.fromisoformat(anchor),allow_retrospective=True)
                    case.similarity_score=-score;case.rank=len(chosen)+1;chosen.append(case)
                    if len(chosen)==target:break
                if len(rows)<batch_size:break
                offset+=batch_size
        return chosen


def create_index(settings):
    if settings.mode=='demo':return SliceIndex(settings.data_dir/'demo-index.sqlite3')
    if settings.source_kind=='icu_summary':
        import hashlib
        signature=hashlib.sha256(json.dumps([settings.source_db_host,settings.source_db_port,settings.source_db_name,settings.source_table]).encode()).hexdigest()
        return SummaryIndex(settings.data_dir/'icu-summary-index.sqlite3',signature)
    return SliceIndex(settings.data_dir/'clinical-index.sqlite3')
