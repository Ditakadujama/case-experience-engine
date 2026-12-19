from dataclasses import replace
import pytest
from qdrant_client import models
from clinical_matcher.config import Settings
from clinical_matcher.vectors import QdrantIndex


def seed(index, count=25):
    docs=[{'case_id':f'case-{i}', 'fact_id':f'fact-{i}', 'concept':'症状', 'text':f'证据 {i}'} for i in range(count)]
    index.replace(docs, [[1., i/10.] for i in range(count)], 'current')
    index.replace([{'case_id':'obsolete', 'fact_id':'old', 'concept':'症状', 'text':'旧配置'}], [[1.,0.]], 'old')


def test_local_filter_preserves_rank_after_many_stale_hits():
    index=QdrantIndex(Settings())
    seed(index)
    active={f'fact-{i}' for i in (17,19,20,22)}
    expected=index.client.query_points(index.collection, query=[1.,0.], limit=3, query_filter=models.Filter(must=[
        models.FieldCondition(key='configuration',match=models.MatchValue(value='current')),
        models.FieldCondition(key='fact_id',match=models.MatchAny(any=sorted(active))),
    ])).points
    audit={}
    actual=index.search([1.,0.], 'current', 3, active, audit=audit)
    assert audit['scope']=='local_ranked_prefix'
    assert len(audit['excluded_points'])>0
    assert len({row['point_id'] for row in audit['excluded_points']})==len(audit['excluded_points'])
    assert all(row['fact_id'] not in active and row['reason']=='outside_active_fact_set' for row in audit['excluded_points'])
    assert [p.id for p in actual]==[p.id for p in expected]
    assert [p.score for p in actual]==pytest.approx([p.score for p in expected])
    assert len(index.search([1.,0.], 'current', 10, active))==4
    assert index.search([1.,0.], 'current', 3, set())==[]
    assert index.search([1.,0.], 'current', 0, active)==[]
    assert index.search([1.,0.], 'current', 3, {'missing'})==[]


def test_vector_dimension_mismatch_is_an_error():
    index=QdrantIndex(Settings())
    seed(index,1)
    with pytest.raises(ValueError,match='向量维度'):
        index.search([1.,0.,0.], 'current', 3, {'fact-0'})


def test_server_uses_remote_active_fact_filter():
    index=QdrantIndex(Settings())
    seed(index,3)
    # Exercise the server branch against the isolated client, without a network service.
    index.settings=replace(index.settings,qdrant_url='http://test.invalid')
    assert [p.payload['fact_id'] for p in index.search([1.,0.], 'current', 3, {'fact-2'})]==['fact-2']


def test_failed_vector_write_preserves_previous_points_and_retry_prunes(monkeypatch):
    index = QdrantIndex(Settings())
    seed(index, 2)
    replacement = [{'case_id':'case-0','fact_id':'new','concept':'症状','text':'新证据'}]

    def fail_upsert(*args, **kwargs):
        raise RuntimeError('injected write failure')

    with monkeypatch.context() as broken:
        broken.setattr(index.client, 'upsert', fail_upsert)
        with pytest.raises(RuntimeError, match='injected write failure'):
            index.replace(replacement, [[1.,0.]], 'current')
        assert {p.payload['fact_id'] for p in index.search([1.,0.], 'current', 10)} == {'fact-0','fact-1'}

    index.replace(replacement, [[1.,0.]], 'current')
    index.replace(replacement, [[1.,0.]], 'current')
    assert {p.payload['fact_id'] for p in index.search([1.,0.], 'current', 10)} == {'new','fact-1'}
    assert {p.payload['fact_id'] for p in index.search([1.,0.], 'old', 10)} == {'old'}
