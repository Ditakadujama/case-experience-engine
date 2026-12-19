import importlib.util
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('patient20_pilot', ROOT / 'scripts/run_patient20_pilot.py')
pilot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pilot)


def test_unknown_gold_does_not_reward_missing_data():
    gold = {'a': {'label': 'YES'}, 'b': {'label': 'UNKNOWN'}}
    score = pilot.score_patient(gold, {'a': 'UNKNOWN', 'b': 'UNKNOWN'})
    assert score == {'eligible': 1, 'correct': 0, 'abstentions': 1, 'accuracy': 0}
    assert pilot.score_patient(gold, None)['accuracy'] == 0
    assert pilot.score_patient({'a': {'label': 'UNKNOWN'}}, {'a': 'YES'})['accuracy'] is None


def test_all_test_patients_filtered_from_retrieval():
    class FakeIndex:
        def search(self, *args, **kwargs):
            return [SimpleNamespace(patient_id='one'), SimpleNamespace(patient_id='two'), SimpleNamespace(patient_id='other')]
    index = pilot.ExcludedIndex(FakeIndex(), ['one', 'two'])
    assert [x.patient_id for x in index.search('query', 'one', 'clinical', 20)] == ['other']


def test_context_keeps_latest_round_and_does_not_cut_documents():
    docs = [
        {'document_id': 'first', 'document_time': '2026-01-01', 'title': '首次病程记录', 'text': 'background'},
        {'document_id': 'old', 'document_time': '2026-01-02', 'title': '查房', 'text': 'x' * 5900},
        {'document_id': 'latest', 'document_time': '2026-01-03', 'title': '查房', 'text': 'current support'},
        {'document_id': 'future_hidden', 'document_time': '2026-01-03', 'title': '行政表格', 'text': 'y' * 6001},
    ]
    context, audit = pilot.select_context({'documents': docs})
    assert context['patient_summary'].endswith('background')
    assert 'current support' in context['recent_course']
    assert 'future_hidden' in audit['omitted_document_ids']
    assert all(len(context[k]) <= 6000 for k in ('patient_summary', 'recent_course'))
