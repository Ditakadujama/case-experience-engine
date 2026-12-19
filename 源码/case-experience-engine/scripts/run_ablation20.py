"""Paired live ablation run; raw checkpoints stay private, export is de-identified."""
import asyncio
import hashlib
import json
import os
import random
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from time import monotonic

import httpx
from case_experience.config import Settings
from case_experience.index import SliceIndex
from case_experience.models import AnswerRequest

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / 'artifacts' / 'ablation20_20261008_private'
SEED = 20261008
NAME = re.compile(r'(?:患者姓名|病人姓名|姓名|患者名|记录医师|主管医师|管床医师|主治医师|主任医师|住院医师|医师签名|医师|医生|签名|联系人|家属姓名)\s*[:：]\s*([\u4e00-\u9fff·]{2,5})(?=[\s,，。;；/]|$)')
IDENTITY = re.compile(r'((?:住院号|住院号码|住院编号|病案号|病历号|就诊号|门诊号|患者编号|患者ID|身份证号|身份证号码|联系电话|电话号码|联系地址|家庭住址|住址|床号|床位号|工作单位|姓名|记录医师|医师签名|签名)\s*[:：]\s*)[^\n，,；;。]{1,100}')
DATE = re.compile(r'(?<!\d)(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})日?(?!\d)')
DOCTOR = re.compile(r'([赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜谢邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗方俞任袁柳史唐费廉岑薛雷贺倪汤滕殷罗毕郝安常傅卞齐康伍余元顾孟平黄和穆萧尹姚邵汪毛禹狄米贝明臧计伏成戴宋茅庞熊纪舒屈项祝董梁杜阮蓝闵席季麻强贾路娄江童颜郭梅盛林刁钟徐邱骆高夏蔡田樊胡凌霍虞万支柯管卢莫房裘缪解应宗丁宣邓单杭洪包诸左石崔吉龚程邢裴陆荣翁荀甄曲封芮储靳段富巫乌焦巴牧侯车全秋仲伊宫宁仇甘厉戎祖武符刘景詹龙叶幸司韶黎白怀蒲从鄂索赖卓屠池乔阴胥能苍双闻莘党翟谭贡劳逄姬申扶堵冉宰郦雍却璩桑桂濮牛寿通边燕冀郏浦尚农温别庄晏柴瞿阎充慕连茹习艾鱼容向古戈廖庾终暨居衡步都耿满弘匡文寇广禄阙东殳沃利蔚越夔隆师巩厍聂晁勾敖融冷辛阚简饶曾关蒯相查后荆红游竺权逯盖益桓公][\u4e00-\u9fff]{0,2}?)(副主任医师|主任医师|主治医师|住院医师|医师|医生)')


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_suffix('.tmp')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    temp.replace(path)


def read(path):
    return json.loads(path.read_text())


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def scrub(text, patient_ids, names=(), origin=None):
    for pid in sorted(set(patient_ids), key=len, reverse=True):
        text = text.replace(pid, '[病例编号已隐去]')
    text = IDENTITY.sub(r'\1[已隐去]', text)
    for name in sorted(set(names), key=len, reverse=True):
        text = text.replace(name, '[姓名已隐去]')
    text = re.sub(r'(?<!\d)1[3-9]\d{9}(?!\d)', '[电话已隐去]', text)
    text = re.sub(r'(?<!\d)\d{17}[\dXx](?!\d)', '[证件号已隐去]', text)
    text = re.sub(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', '[邮箱已隐去]', text)
    if origin:
        def doctor(m):
            # Avoid interpreting the 任 in generic 主任医师 as a surname.
            if m[1] in ('任', '管') and m.start() and text[m.start()-1] == '主':
                return m[0]
            return '[医师姓名已隐去]' + m[2]
        text = DOCTOR.sub(doctor, text)
        def relative(m):
            try:
                d = datetime(*map(int, m.groups())).date()
                days = (d - origin.date()).days
                return f'D{days:+d}'
            except ValueError:
                return '[日期已隐去]'
        text = DATE.sub(relative, text)
        text = re.sub(r'RAW_\d+_\d+_\d+(?:_tx_\d+)?(?:_source)?', '[原始记录引用]', text)
    return text


FOCI = [
    ('呼吸支持', ('机械通气', '呼吸机', '气管插管', '氧合', '低氧', '呼吸衰竭')),
    ('循环状态', ('休克', '升压', '去甲肾上腺素', '低血压', '血管活性')),
    ('感染相关病情', ('脓毒', '感染', '发热', '抗感染', '抗生素')),
    ('肾功能与容量状态', ('CRRT', '肾功能', '肾衰', '少尿', '透析')),
    ('神经系统状态', ('昏迷', '意识', '脑出血', '脑梗', '镇静')),
]


def question(context):
    focus = next((label for label, terms in FOCI if any(t in context for t in terms)), '当前主要病情')
    return (f'站在当前比较时点，围绕{focus}，未来24至72小时有哪些需要关注的病程变化和风险？'
            '请结合已提供的病程说明判断依据、应优先观察的变化及仍缺少的信息。'
            '区分已记录事实与待验证判断，不把未记录内容当作正常，不给出无依据的发生概率。')


async def prepare(client, settings):
    manifest_path = PRIVATE / 'manifest.json'
    if manifest_path.exists():
        return read(manifest_path)
    index = SliceIndex(settings.data_dir / 'clinical-index.sqlite3')
    with index.connect() as db:
        ids = [r[0] for r in db.execute("SELECT DISTINCT patient_id FROM slices WHERE dataset='clinical' ORDER BY patient_id")]
        selected = random.Random(SEED).sample(ids, 20)
        entries = []
        names = set()
        for pid in ids:
            cid = db.execute('SELECT case_id FROM slices WHERE patient_id=? ORDER BY case_id LIMIT 1', (pid,)).fetchone()[0]
            timeline = index.timeline(cid)
            for event in timeline.events:
                names.update(NAME.findall(event.text))
        for n, pid in enumerate(selected, 1):
            sid = f'P{n:03}'
            cid = db.execute('SELECT case_id FROM slices WHERE patient_id=? ORDER BY case_id LIMIT 1', (pid,)).fetchone()[0]
            timeline = index.timeline(cid)
            stamps = sorted({e.available_at for e in timeline.events if e.kind == 'observation'})
            if len(stamps) < 2:
                raise RuntimeError('Selected patient has no historical anchor; do not substitute silently')
            anchor = stamps[(len(stamps) - 1) // 2]
            assert anchor < stamps[-1]
            response = await client.get(f'/case-experience/v1/context/{pid}', params={'anchor_time': anchor.isoformat()})
            response.raise_for_status()
            req = response.json()
            assert req['query_patient_id'] == pid and datetime.fromisoformat(req['query_anchor_time']) == anchor
            # Only anchor-bounded current context is read to formulate the question.
            current = req['current_patient_key_context']
            names.update(NAME.findall(current['patient_summary']))
            for key, value in current.items():
                current[key] = scrub(value, ids, names) if isinstance(value, str) else [scrub(v, ids, names) for v in value]
            req.update(doctor_question=question(current['patient_summary']), fixed_knowledge=[], timeout_ms=settings.timeout_ms, plan_token=None)
            req.pop('request_id', None)
            AnswerRequest.model_validate({**req, 'use_case': False})
            entry = {'study_id': sid, 'origin': stamps[0].isoformat(), 'anchor_offset_hours': (anchor - stamps[0]).total_seconds() / 3600,
                     'input': req, 'input_hash': digest(req), 'execution_order': ['direct', 'enhanced'] if n % 2 else ['enhanced', 'direct']}
            entries.append(entry)
            print(f'PREPARED {sid}', flush=True)
    manifest = {'seed': SEED, 'pool_size': len(ids), 'configuration': settings.public(),
                'answer_timeout_ms': settings.answer_timeout_ms, 'temperature': 0, 'groups': ['direct', 'enhanced'],
                'fixed_knowledge': [], 'patient_ids': ids, 'names': sorted(names), 'patients': entries,
                'created_at': datetime.now().astimezone().isoformat(), 'max_parallel_patients': 2}
    save(manifest_path, manifest)
    return manifest


async def run():
    os.umask(0o077)
    settings = Settings.load()
    assert settings.mode == 'live'
    PRIVATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    async with httpx.AsyncClient(base_url='http://127.0.0.1:8776',
                                timeout=httpx.Timeout(900, connect=15), trust_env=False) as client:
        manifest = await prepare(client, settings)
        if '--prepare-only' in sys.argv:
            return
        limiter = asyncio.Semaphore(2)

        async def patient(entry):
            async with limiter:
                sid = entry['study_id']
                for group in entry['execution_order']:
                    target = PRIVATE / f'{sid}_{group}.json'
                    if target.exists():
                        continue
                    payload = {**entry['input'], 'request_id': f'ABL20_20261008_{sid}_{group}', 'use_case': group == 'enhanced'}
                    common = {k: v for k, v in payload.items() if k not in ('request_id', 'use_case')}
                    assert digest(common) == entry['input_hash']
                    print(f'START {sid} {group}', flush=True)
                    started = monotonic()
                    try:
                        r = await client.post('/case-experience/v1/answer', json=payload)
                        r.raise_for_status()
                        result = r.json()
                    except Exception as exc:
                        result = {'status': 'REQUEST_FAILED', 'answer': None, 'experience': {}, 'error_type': type(exc).__name__}
                    elapsed = round(monotonic() - started, 3)
                    row = {'study_id': sid, 'group': group, 'input_hash': entry['input_hash'], 'elapsed_seconds': elapsed, 'result': result}
                    save(target, row)
                    e = result.get('experience', {})
                    print(f'DONE {sid} {group} answer={result.get("status")} experience={e.get("status")} seconds={elapsed}', flush=True)
                    export(manifest)

        await asyncio.gather(*(patient(p) for p in manifest['patients']))
        export(manifest)
        print('ALL_40_RUNS_COMPLETED', flush=True)


def export(manifest=None):
    manifest = manifest or read(PRIVATE / 'manifest.json')
    patients = []
    ids = manifest['patient_ids']
    names = manifest['names']
    for entry in manifest['patients']:
        sid = entry['study_id']
        origin = datetime.fromisoformat(entry['origin'])
        clean = lambda x: scrub(x, ids, names, origin)
        current = entry['input']['current_patient_key_context']
        patient = {'study_id': sid, 'anchor_offset_hours': entry['anchor_offset_hours'],
                   'question': clean(entry['input']['doctor_question']),
                   'context': clean('\n'.join([current['patient_summary'], current['recent_course'], *current['current_key_issues'], *current['current_treatments'], *current['organ_support']])),
                   'execution_order': entry['execution_order']}
        for group in ('direct', 'enhanced'):
            path = PRIVATE / f'{sid}_{group}.json'
            if not path.exists():
                patient[group] = {'status': 'PENDING'}
                continue
            record = read(path)
            result = record['result']
            exp = result.get('experience', {})
            bundle = exp.get('case_experience_bundle') or {}
            diagnostics = exp.get('diagnostics') or {}
            guards = []
            trace_dir = ROOT / 'runs' / result.get('trace_id', 'NONE')
            for filename in ('12_guard.json', '12_guard_after_correction.json', 'failure.json', 'answer_failure.json'):
                if (trace_dir / filename).exists():
                    guards.append({'stage': filename.removesuffix('.json'), 'result': read(trace_dir / filename)})
            failure_reason = ''
            if result.get('status') != 'READY':
                failure_reason = {'TIMEOUT': '最终回答或证据检查超过运行预算', 'UNVERIFIED': '一次纠错后仍未通过证据检查',
                                  'REQUEST_FAILED': '接口请求失败：' + result.get('error_type', '未记录')}.get(result.get('status'), '最终回答生成或校验失败')
                model_records = [read(p) for p in trace_dir.glob('model_reasoner_*.json') if not p.name.endswith('_failure.json') and not p.name.endswith('_http_error.json')]
                if any(x.get('raw_response', {}).get('choices', [{}])[0].get('finish_reason') == 'length' for x in model_records):
                    failure_reason = '模型输出达到本组统一的长度上限，未发布不完整答案'
            patient[group] = {'status': result.get('status'), 'answer': clean(result.get('answer') or ''),
                              'failure_reason': failure_reason,
                              'experience_status': exp.get('status', 'UNAVAILABLE'), 'experience_reason': clean(exp.get('reason', '')),
                              'case_used': bool(exp.get('status') == 'READY' and exp.get('case_useful')),
                              'corrected': result.get('corrected', False), 'elapsed_seconds': record['elapsed_seconds'],
                              'recalled_count': diagnostics.get('recalled_count'), 'candidate_count': diagnostics.get('candidate_count'),
                              'comparable_count': diagnostics.get('comparable_count'), 'evidence_count': len(bundle.get('case_evidence_units', [])),
                              'guard': clean(json.dumps(guards, ensure_ascii=False)),
                              'input_hash_matches': record['input_hash'] == entry['input_hash']}
        patients.append(patient)
    data = {'seed': SEED, 'pool_size': manifest['pool_size'], 'configuration': manifest['configuration'],
            'answer_timeout_ms': manifest['answer_timeout_ms'], 'patients': patients,
            'completed': sum(p[g]['status'] != 'PENDING' for p in patients for g in ('direct', 'enhanced'))}
    text = json.dumps(data, ensure_ascii=False)
    assert not any(pid in text for pid in ids)
    assert not any(name in text for name in names)
    save(PRIVATE / 'deidentified_results.json', data)
    print(f'PROGRESS {data["completed"]}/40', flush=True)


if __name__ == '__main__':
    if '--export-only' in sys.argv:
        export()
    else:
        asyncio.run(run())
