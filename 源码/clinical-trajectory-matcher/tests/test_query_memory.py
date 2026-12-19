from types import SimpleNamespace
import pytest
from clinical_matcher import experience_recall as mod
from clinical_matcher.config import Settings, VALIDATION_VERSION
from clinical_matcher.models import ExtractedRecord


def row(patient='A', content='original'):
    return SimpleNamespace(patient_id=patient, content_hash=content, record_key='D')


def extraction(fact, status='ready'):
    return ExtractedRecord(record_key='D', facts=[fact], status=status,
                           configuration=Settings().fingerprint(), validation_version=VALIDATION_VERSION)


async def test_reuse_before_provider(make_fact):
    cache = mod.TransientExtracts()
    cache.save_extract(row(), extraction(make_fact(0)))
    result = await mod.Extractor(Settings(), object(), cache).extract(row())
    result.facts.clear()
    assert cache.get_extract(row(), Settings().fingerprint()).facts
    assert cache.hits == 2


@pytest.mark.parametrize('status',['partial','failed'])
def test_incomplete_not_reused(make_fact,status):
    cache = mod.TransientExtracts()
    cache.save_extract(row(),extraction(make_fact(0),status))
    assert not cache.entries


def test_scope_and_expiry(monkeypatch,make_fact):
    monkeypatch.setattr(mod,'monotonic',lambda:0)
    cache = mod.TransientExtracts(limit=1)
    ex = extraction(make_fact(0))
    cache.save_extract(row(),ex)
    assert cache.get_extract(row('B'),ex.configuration) is None
    assert cache.get_extract(row(content='new'),ex.configuration) is None
    assert cache.get_extract(row(),'other_model') is None
    cache.save_extract(row('B'),ex)
    assert cache.get_extract(row(),ex.configuration) is None
    monkeypatch.setattr(mod,'monotonic',lambda:601)
    assert cache.get_extract(row('B'),ex.configuration) is None
    assert not cache.entries
