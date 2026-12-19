from dataclasses import replace
from datetime import datetime
import pytest
from clinical_matcher.config import Settings
from clinical_matcher.ingest import MySQLSource


class Connection:
    def __init__(self,rows):self.rows=rows;self.commands=[];self.closed=False;self.rolled_back=False;self.current=[]
    def cursor(self):return self
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def execute(self,sql,args=()):
        self.commands.append((sql,args))
        assert sql.startswith(('SELECT ','START TRANSACTION READ ONLY'))
        if 'information_schema.columns' in sql:self.current=[{'COLUMN_NAME':k,'DATA_TYPE':'text'} for k in self.rows[0]]
        elif sql.startswith('SELECT patient_id'):self.current=[{'patient_id':'test'}]
        elif sql.startswith('SELECT *'):self.current=self.rows
        elif sql.startswith('SELECT COUNT(*)'):self.current=[{'records':len(self.rows),'patients':1,'first_date':datetime(2026,1,1),'last_date':datetime(2026,1,1)}]
    def fetchall(self):return self.current
    def fetchone(self):return self.current[0]
    def rollback(self):self.rolled_back=True
    def close(self):self.closed=True


def test_source_contract_is_read_only_and_preserves_dates(monkeypatch):
    raw={'id':1,'patient_id':'test','archive_date':datetime(2026,1,1),'progress_record':'左下肢无力。','episode':'icu-1'}
    source=MySQLSource(replace(Settings(),encounter_column='episode'));connections=[]
    def connect():
        c=Connection([raw]);connections.append(c);return c
    monkeypatch.setattr(source,'connect',connect)
    assert source.profile()['available']
    rows=source.read(1,10)
    assert str(rows[0].archive_date)=='2026-01-01' and rows[0].encounter_id=='icu-1'
    assert all(c.closed and c.rolled_back and c.commands[0][0]=='START TRANSACTION READ ONLY' for c in connections)


def test_source_row_limit_does_not_import_partial_admission(monkeypatch):
    source=MySQLSource(Settings());c=Connection([
        {'id':1,'patient_id':'test','archive_date':'2026-01-01','progress_record':'记录一'},
        {'id':2,'patient_id':'test','archive_date':'2026-01-02','progress_record':'记录二'},
    ])
    monkeypatch.setattr(source,'connect',lambda:c)
    with pytest.raises(ValueError,match='未导入不完整病程'):source.read(1,1)
    assert c.closed and c.rolled_back


def test_mysql_summary_accepts_imported_status_and_has_a_distinct_dataset(monkeypatch):
    raw={'id':1,'patient_id':'test','summary_through_date':'2026-01-01','generation_status':'imported',
         'post_transfer_condition':'2026-01-01：呼吸困难。','transfer_before_or_reason':'','transfer_exam_results':''}
    source=MySQLSource(replace(Settings(),source_db_name='chat_history02',source_table='icu_disease_summary'));c=Connection([raw])
    monkeypatch.setattr(source,'connect',lambda:c)
    rows,report=source.read(1,10,0,True)
    assert len(rows)==1 and rows[0].source=='mysql:chat_history02.icu_disease_summary:summary'
    assert rows[0].input_kind=='summary' and report['accepted_snapshots']==1 and not report['skipped']
