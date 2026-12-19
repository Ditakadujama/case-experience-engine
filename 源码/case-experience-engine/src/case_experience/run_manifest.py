"""Index actual per-run evidence; missing checkpoints stay explicitly missing."""
import hashlib
import csv
import io
from importlib.metadata import PackageNotFoundError, version
import json
from pathlib import Path
import subprocess
from .private_io import write_private_text


CHECKPOINTS = [
    ('01', '版本与启动', ['manifest.json'], ['01_model_manifest.json']),
    ('02', '患者与数据截止点', ['00_original_question.json', '00_question.json'], []),
    ('03', '源摘要与按日投影', ['raw_timelines.json'], ['03_source_snapshot.json', '03_projected_days.json', '03_excluded_spans.csv']),
    ('04', '事实抽取及索引', [], ['04_extract_input.json', '04_extract_output.json', '04_facts.jsonl', '04_vector_manifest.csv']),
    ('05', '多路召回', ['matcher_recall_request.json','matcher_recall.json'], ['05_vector_hits.csv', '05_bm25_hits.csv', '05_concept_hits.csv', '05_rrf.csv']),
    ('06', '病程对齐与Anchor', ['matcher_recall.json'], ['06_alignment.json', '06_anchor_candidates.csv', '06_rejections.json']),
    ('07', '问题相关重排', ['model_rerank_input.json', 'model_rerank_output.json', '03_reranked_cases.json'], []),
    ('08', '可比性检查', ['model_applicability_*.json', 'applicability_current_observations.json', '04_applicability.json'], []),
    ('09', 'Past/Future隔离', ['02_top20_cases.json', 'raw_timelines.json', 'future_selection_audit.json'], ['09_temporal_audit.csv']),
    ('10', '经验提炼', ['model_evidence_*.json', '05_case_evidence.json', 'future_selection_audit.json'], []),
    ('11', '治疗决策', ['06_decision_points.json', '07_decision_episodes.json', 'model_episodes_*.json'], []),
    ('12', '跨病例归纳', ['model_aggregate_*.json', '08_case_experience_bundle.json'], []),
    ('13', '五层知识协同', ['13_fixed_rag_query.json', '13_fixed_hits.json', '13_fixed_case_mix.json', '10_final_input.json'], ['13_five_layer_node_path_version.json']),
    ('14', '最终生成与Guard', ['model_reasoner_*.json', 'model_guard_*.json', '11_draft_answer.json', '12_guard.json', '13_final_answer.json'], []),
    ('15', '40例实验原件', [], ['15_cohort.csv', '15_gold_events.csv', '15_raw_predictions.jsonl', '15_scores.csv', '15_reproduce.py']),
    ('16', '全链路复现入口', ['00_original_question.json', 'answer_response.json'], []),
]


def write_private(path, value):
    write_private_text(path,json.dumps(value,ensure_ascii=False,indent=2)+'\n')


def collect_recall_artifacts(directory):
    """Export only actual matcher audit fields, never reconstruct old calls."""
    path=directory/'matcher_recall.json'
    if not path.is_file():return
    result=json.loads(path.read_text())
    audit=result.get('retrieval_audit')
    if not isinstance(audit,dict) or audit.get('status')!='COMPLETED':return
    def table(name,fields,rows):
        buffer=io.StringIO(newline='')
        writer=csv.DictWriter(buffer,fieldnames=fields)
        writer.writeheader();writer.writerows(rows)
        write_private_text(directory/name,buffer.getvalue())
    for channel,name in [('vector','05_vector_hits.csv'),('keyword','05_bm25_hits.csv'),('concept','05_concept_hits.csv')]:
        if channel in audit['channels']:
            table(name,['case_id','rank','raw_score'],audit['channels'][channel])
    table('05_rrf.csv',['case_id','rank','score'],audit['fusion'])
    if 'alignment_audit' not in result:return
    records=result['alignment_audit']
    write_private(directory/'06_alignment.json',records)
    selected={item['case_id'] for item in result['candidates']}
    anchors=[]
    for item in records:
        alignment=item['alignment'];window=alignment.get('candidate_window')
        if window:
            anchors.append({'case_id':item['case_id'],'window_start':window[0],'window_end':window[1],
                'score':alignment.get('score'),'coverage':alignment.get('coverage'),
                'selected':item['case_id'] in selected})
    table('06_anchor_candidates.csv',['case_id','window_start','window_end','score','coverage','selected'],anchors)
    write_private(directory/'06_rejections.json',{
        'candidate_decisions':[item for item in result['candidate_decisions'] if item['reason']!='returned'],
        'source_rejections':result.get('source_rejections',[])})


def export_run_manifest(directory, settings, source_root=None):
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError('运行追踪目录不存在')
    collect_recall_artifacts(directory)
    root = Path(source_root) if source_root else Path(__file__).resolve().parents[2]
    files = {}
    for folder in ('src', 'scripts', 'tests'):
        for path in sorted((root / folder).rglob('*')):
            if path.is_file() and '__pycache__' not in path.parts:
                files[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    for filename in ('pyproject.toml', 'requirements.lock', 'run_pipeline.py', 'start.sh'):
        path = root / filename
        if path.is_file():
            files[filename] = hashlib.sha256(path.read_bytes()).hexdigest()
    try:
        commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root,
            text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
        dirty = bool(subprocess.check_output(['git', 'status', '--porcelain'], cwd=root,
            text=True, stderr=subprocess.DEVNULL, timeout=5))
    except (subprocess.SubprocessError, OSError):
        commit, dirty = None, None
    dependencies = {}
    for package in ('pydantic', 'httpx', 'fastapi', 'PyMySQL', 'pytest', 'pytest-asyncio'):
        try:
            dependencies[package] = version(package)
        except PackageNotFoundError:
            dependencies[package] = None
    models = {'configuration': settings.public(), 'dependencies': dependencies,
        'model_weight_revision_verified': False,
        'limitation': '配置中的模型名和revision不是服务端权重指纹，不冒充权重版本已核验。',
        'source': {'git_commit': commit, 'worktree_dirty': dirty, 'files': files,
            'tree_sha256': hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()}}
    write_private(directory / '01_model_manifest.json', models)
    rows = []
    for number, title, patterns, external in CHECKPOINTS:
        present = sorted({path for pattern in patterns for path in directory.glob(pattern)
            if path.is_file() and not path.name.endswith(('_failure.json', '_http_error.json'))})
        active = []
        skipped = []
        for path in present:
            value = json.loads(path.read_text())
            (skipped if isinstance(value, dict) and value.get('skipped') is True else active).append(path.name)
        missing = [pattern for pattern in patterns if not any(path.name in active for path in directory.glob(pattern))]
        external_missing = [name for name in external if not (directory / name).is_file()]
        rows.append({'checkpoint': number, 'title': title, 'actual_files': active,
            'skipped_files': skipped, 'missing_runtime_patterns': missing,
            'uncollected_required_artifacts': external_missing,
            'status': 'EVIDENCE_PRESENT_REVIEW_REQUIRED' if active and not missing and not external_missing
                else 'PARTIAL' if active else 'NOT_PROVIDED'})
    hashes = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.iterdir()) if path.is_file() and path.suffix in {'.json','.csv','.jsonl'} and path.name != 'run_manifest.json'}
    manifest = {'trace_id': directory.name, 'checkpoints': rows, 'file_sha256': hashes,
        'acceptance': 'NOT_ESTABLISHED',
        'limitations': ['文件存在仅证明留档，不能证明临床语义或任务书验收通过。',
            '当前摘要源缺少已核验的encounter_id/icu_stay_id映射。',
            '循迹提取、索引及多路召回原件须在循迹环境另行收集，不能由本目录重造。',
            '40例实验为独立冻结运行包，不由单次问答结果替代。']}
    write_private(directory / 'run_manifest.json', manifest)
    return manifest
