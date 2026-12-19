from case_experience.citation_hints import eligible_events, source_hints
from case_experience.engine import Engine
from types import SimpleNamespace
import pytest

DAY='2026-01-01'
QUOTE='查房时患者仍为浅昏迷状态，双侧瞳孔等大。'
UNIT=dict(case_id='A',id='U',comparison_topic='浅昏迷',text=QUOTE,event_refs=['E'],
          events=[dict(event_id='E',occurred_at=DAY)])
BUNDLE=dict(case_evidence_units=[UNIT])
VERIFIED={('A','浅昏迷')}
PRIMARY={'浅昏迷'}


def records(text=QUOTE):
    return [dict(text=text,field='course',record_id=1,sha256='version')]


def test_only_primary_and_verified():
    assert not list(eligible_events(BUNDLE,set(),PRIMARY))
    assert not list(eligible_events(BUNDLE,VERIFIED,{'发热'}))
    events=list(eligible_events(BUNDLE,VERIFIED,PRIMARY))
    assert not source_hints(events,{('B',DAY):records(),('A','2026-01-02'):records()})
    assert not source_hints(events,{('A',DAY):records('昨日'+QUOTE)})
    assert not source_hints(events,{('A',DAY):records('另一条无关的历史记录，包含其他症状。')})
    hints=source_hints(events*2,{('A',DAY):records()})
    assert len(hints)==1 and hints[0]['quote']==QUOTE and hints[0]['event_id']=='E'


@pytest.mark.asyncio
@pytest.mark.parametrize('fail',[False,True])
async def test_reasoner_hint_is_optional(fail):
    async def fetch(keys):
        assert keys=={('A',DAY)}
        if fail:raise TimeoutError()
        return {('A',DAY):records()}
    obj=SimpleNamespace(retrospective=True,s=SimpleNamespace(answer_timeout_ms=30000),
                        raw=SimpleNamespace(get_original_fields=fetch))
    trace=SimpleNamespace(verified_case_topics=VERIFIED,primary_case_topics=PRIMARY,save=lambda *a:None)
    bundle=dict(BUNDLE)
    await Engine.prepare_source_hints(obj,bundle,trace)
    if fail:assert bundle==BUNDLE
    else:
        hint=bundle['original_citation_hints'][0]
        assert hint['evidence_id']=='U' and 'record_id' not in hint

@pytest.mark.parametrize('quote,accepted',[
    ('患者目前浅昏迷，双侧瞳孔等大。',True),
    ('患者目前并非浅昏迷，双侧瞳孔等大。',False),
    ('患者由浅昏迷转为深昏迷，双侧瞳孔等大。',False),
    ('患者曾有浅昏迷，双侧瞳孔等大。',False),
])
def test_explicit_grade_requires_event(quote,accepted):
    event=dict(UNIT['events'][0],source_refs=[dict(quote='查体示浅昏迷')])
    data={('A',DAY):records(quote)}
    assert bool(source_hints([(UNIT,event,DAY)],data))==accepted
    assert not source_hints([(UNIT,UNIT['events'][0],DAY)],data)
