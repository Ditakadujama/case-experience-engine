"""Replay captured real Guard decisions through the answer correction/output gate."""
import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0,'/data/.ce-remediation-20261110/candidate-834d20ff478b/src')
from case_experience.config import Settings
from case_experience.demo import sample_request
from case_experience.engine import Engine
from case_experience.models import AnswerRequest,Guard

root=Path('/data/.ce-remediation-20261111/guard-challenge')
decisions=[json.loads(line) for line in (root/'run.log').read_text().splitlines()]
decisions=[row for row in decisions if 'flags' in row]
assert len(decisions)==40

class CapturedModel:
    def __init__(self,row):
        self.row=row
        self.calls={'guard':0,'reasoner':0}

    async def call(self,stage,payload,schema,trace,reasoner=False):
        self.calls[stage]+=1
        if stage=='guard':
            return Guard.model_validate(self.row['flags'])
        # Deliberately leave rejected content uncorrected to verify that the
        # second rejection cannot be relabeled READY.
        return schema(answer='合成输出门禁检查。')

async def main():
    output=[]
    for row in decisions:
        settings=Settings(mode='demo',runs_dir=root/'output-gate-traces')
        models=CapturedModel(row)
        engine=Engine(settings,None,None,models)
        req=AnswerRequest(**sample_request().model_dump(),use_case=False)
        result=await engine.answer(req)
        rejected=bool(row['expected_error'])
        expected='UNVERIFIED' if rejected else 'READY'
        path=settings.runs_dir/result['trace_id']
        assert result['status']==expected
        assert models.calls==({'guard':2,'reasoner':2} if rejected else {'guard':1,'reasoner':1})
        if rejected:
            assert result['answer'] is None
            assert (path/'11_draft_answer.json').is_file()
            assert (path/'11_corrected_draft_answer.json').is_file()
            assert (path/'12_guard_after_correction.json').is_file()
        output.append({'sample':row['sample'],'planted_error':rejected,'status':result['status'],
            'reasoner_calls':models.calls['reasoner'],'guard_calls':models.calls['guard']})
    return {'status':'PASSED','cases':len(output),
        'errors_not_ready':sum(row['planted_error'] and row['status']!='READY' for row in output),
        'correct_controls_ready':sum(not row['planted_error'] and row['status']=='READY' for row in output),
        'scope':'answer control-flow replay of captured Guard decisions, no new semantic model call'}
print(json.dumps(asyncio.run(main())))
