"""Selecting a verbatim original sentence when character overlap cannot bind one.

A summary-derived observation is usually a paraphrase, so the overlap search in
`bind_literal_original` may never reach its threshold even though the same case and day
contain the sentence the observation came from.  The model may pick a candidate, but the
pick is accepted only when it is copied verbatim from that case's and day's record.
"""
import pytest

from case_experience.config import Settings
from case_experience.demo import DemoModels, sample_request
from case_experience.engine import Engine
from case_experience.index import SliceIndex
from case_experience.models import LiteralSentence


@pytest.fixture
def settings(tmp_path):
    return Settings(mode='demo', data_dir=tmp_path / 'data', runs_dir=tmp_path / 'runs', timeout_ms=10000)


class Picking(DemoModels):
    def __init__(self, unit_id, sentence):
        self.unit_id = unit_id
        self.sentence = sentence
        self.calls = []

    async def call(self, stage, payload, schema, trace, reasoner=False, compact_json=False):
        if stage == 'literal_sentence':
            self.calls.append(payload)
            return LiteralSentence(unit_id=self.unit_id, sentence=self.sentence, reason='test')
        return await super().call(stage, payload, schema, trace, reasoner)


def build_engine(settings, models):
    index = SliceIndex(settings.data_dir / 'demo-index.sqlite3')
    return Engine(settings, index, None, models)


def bind(engine, unit, raw_text):
    async def originals(keys):
        return {('SYN', '2026-01-02'): [{'text': raw_text, 'record_id': 7, 'field': 'examine',
                                         'sha256': 'proof'}]}
    engine.raw = type('Raw', (), {'get_original_fields': staticmethod(originals)})()
    trace = engine.trace(sample_request())
    return engine, trace


@pytest.mark.asyncio
async def test_model_selected_sentence_is_accepted_only_verbatim(settings):
    raw_text = '右肺上叶见斑片状高密度影，边界不清。'
    unit = {'id': 'E1', 'case_id': 'SYN', 'text': '影像提示局灶性病变，报告已复核。',
            'events': [{'event_id': 'event-1', 'occurred_at': '2026-01-02T10:00:00+08:00'}]}
    models = Picking('E1', raw_text)
    engine = build_engine(settings, models)
    engine, trace = bind(engine, unit, raw_text)
    bundle = await engine.bind_literal_original({'case_evidence_units': [unit]}, trace)
    bound = bundle['case_evidence_units'][0]
    assert bound['text'] == raw_text
    assert bound['events'][0]['source_refs'][0]['quote'] == raw_text
    assert bound['events'][0]['source_refs'][0]['record_id'] == '7'
    assert models.calls and models.calls[0]['UNITS'][0]['unit_id'] == 'E1'
    assert (trace.path / 'literal_sentence_selection.json').is_file()


@pytest.mark.asyncio
async def test_invented_sentence_is_refused(settings):
    raw_text = '右肺上叶见斑片状高密度影，边界不清。'
    unit = {'id': 'E1', 'case_id': 'SYN', 'text': '影像提示局灶性病变，报告已复核。',
            'events': [{'event_id': 'event-1', 'occurred_at': '2026-01-02T10:00:00+08:00'}]}
    models = Picking('E1', '右肺上叶见斑片状高密度影')  # same idea, not the verbatim sentence
    engine = build_engine(settings, models)
    engine, trace = bind(engine, unit, raw_text)
    assert await engine.bind_literal_original({'case_evidence_units': [unit]}, trace) is None
    assert (trace.path / 'literal_sentence_selection_rejected.json').is_file()


@pytest.mark.asyncio
async def test_empty_selection_keeps_the_ordinary_answer(settings):
    raw_text = '右肺上叶见斑片状高密度影，边界不清。'
    unit = {'id': 'E1', 'case_id': 'SYN', 'text': '影像提示局灶性病变，报告已复核。',
            'events': [{'event_id': 'event-1', 'occurred_at': '2026-01-02T10:00:00+08:00'}]}
    engine = build_engine(settings, Picking('E1', ''))
    engine, trace = bind(engine, unit, raw_text)
    assert await engine.bind_literal_original({'case_evidence_units': [unit]}, trace) is None


@pytest.mark.asyncio
async def test_selection_does_not_cross_case_or_day(settings):
    raw_text = '右肺上叶见斑片状高密度影，边界不清。'
    unit = {'id': 'E1', 'case_id': 'SYN', 'text': '影像提示局灶性病变，报告已复核。',
            'events': [{'event_id': 'event-1', 'occurred_at': '2026-01-02T10:00:00+08:00'}]}
    engine = build_engine(settings, Picking('OTHER', raw_text))
    engine, trace = bind(engine, unit, raw_text)
    assert await engine.bind_literal_original({'case_evidence_units': [unit]}, trace) is None
