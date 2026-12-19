from datetime import date, datetime, timedelta
import pytest
from clinical_matcher.models import Fact, Evidence, digest


@pytest.fixture(autouse=True)
def isolated_mysql(monkeypatch):
    """A reused pytest temp path must never reuse a previous run's MySQL data."""
    from dataclasses import replace
    from uuid import uuid4, uuid5
    from clinical_matcher.store import Store
    namespace=uuid4();created={};original=Store._create_database
    def create(store):
        name='clinical_matcher_test_'+uuid5(namespace,store.settings.state_db_name).hex[:20]
        store.settings=replace(store.settings,state_db_name=name)
        original(store);created[name]=store
    monkeypatch.setattr(Store,'_create_database',create)
    yield
    for name,store in created.items():
        assert name.startswith('clinical_matcher_test_')
        connection=store._open()
        try:
            with connection.cursor() as cursor:cursor.execute(f'DROP DATABASE `{name}`')
        finally:connection.close()


def fact(day=0, concept='下肢无力', site='下肢', laterality='left', state='stable',
         polarity='present', critical=False, quote=None, role='current', **extra):
    dt=date(2026,1,1)+timedelta(days=day)
    quote=quote or f'{dt} {laterality} {concept} {state} {polarity}'
    key=digest([str(dt),quote,concept,site,laterality,state,polarity,extra])[:24]
    return Fact(id=key,record_key=key,archive_date=dt,concept=concept,raw_concept=concept,
        kind=extra.pop('kind','symptom'),site=site,raw_site=site,laterality=laterality,state=state,
        polarity=polarity,critical=critical,role=role,event_time=datetime.combine(dt,datetime.min.time()),
        evidence=Evidence(record_key=key,field='progress_record',quote=quote,start=0,end=len(quote),content_hash=key),**extra)


@pytest.fixture
def make_fact():
    return fact


@pytest.fixture(autouse=True)
def isolated_qdrant(tmp_path, monkeypatch):
    """Tests must not lock or query the user's live embedded vector database."""
    from dataclasses import replace
    from clinical_matcher.vectors import QdrantIndex, _clients
    original=QdrantIndex.__init__
    path=tmp_path/'qdrant'
    def initialize(self,settings):original(self,replace(settings,qdrant_url='',qdrant_path=path))
    monkeypatch.setattr(QdrantIndex,'__init__',initialize)
    yield
    client=_clients.pop(('embedded',str(path)),None)
    if client:client.close()
