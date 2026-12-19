import hashlib
import json
import stat
import csv
import pytest

from case_experience.config import Settings
from case_experience.run_manifest import export_run_manifest


def test_manifest_preserves_missing_and_skipped_evidence_and_excludes_secrets(tmp_path):
    source = tmp_path / 'source'
    (source / 'src').mkdir(parents=True)
    (source / 'src' / 'module.py').write_text('VERSION = 1\n')
    (source / '.env').write_text('PASSWORD=private-secret\n')
    run = tmp_path / 'run'
    run.mkdir()
    (run / '04_applicability.json').write_text('{"skipped":true}')
    (run / '00_original_question.json').write_text('{"use_case":false}')
    manifest = export_run_manifest(run, Settings(mode='demo'), source)
    rows = {row['checkpoint']: row for row in manifest['checkpoints']}
    assert rows['08']['status'] == 'NOT_PROVIDED'
    assert rows['08']['skipped_files'] == ['04_applicability.json']
    assert rows['02']['status'] == 'PARTIAL'
    assert '00_question.json' in rows['02']['missing_runtime_patterns']
    assert 'matcher_recall_request.json' in rows['05']['missing_runtime_patterns']
    assert manifest['acceptance'] == 'NOT_ESTABLISHED'
    model = json.loads((run / '01_model_manifest.json').read_text())
    assert '.env' not in model['source']['files']
    assert 'private-secret' not in (run / '01_model_manifest.json').read_text()
    assert manifest['file_sha256']['00_original_question.json'] == hashlib.sha256(
        (run / '00_original_question.json').read_bytes()).hexdigest()
    for name in ('01_model_manifest.json', 'run_manifest.json'):
        assert stat.S_IMODE((run / name).stat().st_mode) == 0o600


def test_manifest_fingerprints_actual_source_even_without_git_metadata(tmp_path):
    source = tmp_path / 'source'
    (source / 'src').mkdir(parents=True)
    code = source / 'src' / 'module.py'
    code.write_text('VERSION = 1\n')
    run = tmp_path / 'run'
    run.mkdir()
    export_run_manifest(run, Settings(mode='demo'), source)
    first = json.loads((run / '01_model_manifest.json').read_text())
    code.write_text('VERSION = 2\n')
    export_run_manifest(run, Settings(mode='demo'), source)
    second = json.loads((run / '01_model_manifest.json').read_text())
    assert first['source']['git_commit'] is None
    assert first['source']['tree_sha256'] != second['source']['tree_sha256']
    assert second['model_weight_revision_verified'] is False


@pytest.mark.parametrize('has_audit',[False,True])
def test_recall_exports_keep_rejected_paths_and_raw_precision_without_filling_legacy_gaps(tmp_path,has_audit):
    source=tmp_path/'source';(source/'src').mkdir(parents=True)
    run=tmp_path/'run';run.mkdir()
    result={'candidates':[],'candidate_decisions':[{'case_id':'rejected','reason':'no_problem_or_trajectory_coverage'}]}
    if has_audit:
        result.update(retrieval_audit={'status':'COMPLETED',
            'channels':{key:[{'case_id':'rejected','rank':1,'raw_score':.123456789123}]
                        for key in ['vector','keyword','concept']},
            'fusion':[{'case_id':'rejected','rank':1,'score':3/61}]},
            alignment_audit=[{'case_id':'rejected','candidate_facts_sha256':'a'*64,
                'alignment':{'candidate_window':['2026-01-01','2026-01-02'],
                    'path':[{'candidate_fact':'F1','status':'conflict'}],'score':0,'coverage':0}}])
    (run/'matcher_recall.json').write_text(json.dumps(result))
    manifest=export_run_manifest(run,Settings(mode='demo'),source)
    steps={row['checkpoint']:row for row in manifest['checkpoints']}
    if not has_audit:
        assert not (run/'05_vector_hits.csv').exists()
        assert not (run/'06_alignment.json').exists()
        assert steps['05']['uncollected_required_artifacts']
        assert steps['06']['uncollected_required_artifacts']
        return
    with (run/'05_vector_hits.csv').open(newline='') as stream:
        assert float(next(csv.DictReader(stream))['raw_score'])==.123456789123
    with (run/'06_anchor_candidates.csv').open(newline='') as stream:
        assert next(csv.DictReader(stream))['selected']=='False'
    assert json.loads((run/'06_alignment.json').read_text())==result['alignment_audit']
    assert json.loads((run/'06_rejections.json').read_text())['candidate_decisions']==result['candidate_decisions']
    assert not steps['05']['uncollected_required_artifacts']
    assert not steps['06']['uncollected_required_artifacts']
    for name in ['05_vector_hits.csv','05_bm25_hits.csv','05_concept_hits.csv','05_rrf.csv',
                 '06_alignment.json','06_anchor_candidates.csv','06_rejections.json']:
        assert stat.S_IMODE((run/name).stat().st_mode)==0o600
        assert manifest['file_sha256'][name]==hashlib.sha256((run/name).read_bytes()).hexdigest()
    assert manifest['acceptance']=='NOT_ESTABLISHED'
