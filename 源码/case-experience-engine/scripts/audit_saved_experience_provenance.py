"""Bind saved live experience units back to the current summary snapshot."""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

from dotenv import dotenv_values
sys.path.insert(0,'/data/.ce-remediation-20261110/candidate-834d20ff478b/src')
from case_experience.config import Settings
from case_experience.summary_source import SummarySource

live=Path('/data/case-experience-engine')
os.chdir(live)
settings=Settings.load()
source=SummarySource(settings)
runs=live/settings.runs_dir
counts=Counter()
results=[]

async def main():
    cache={}
    for file in sorted(runs.glob('*/08_case_experience_bundle.json'),
                       key=lambda path:path.stat().st_mtime,reverse=True):
        try:
            data=json.loads(file.read_text())
            manifest=json.loads((file.parent/'manifest.json').read_text())
        except (ValueError,OSError):
            continue
        if manifest.get('configuration',{}).get('mode')!='live':
            continue
        for unit in data.get('case_evidence_units',[]):
            case=unit['case_id']
            if case not in cache:
                try:
                    cache[case]=(await source.get_with_snapshot(case))[0]
                except Exception:
                    cache[case]=None
            timeline=cache[case]
            checks=Counter()
            events={event.event_id:event for event in timeline.events} if timeline else {}
            source_map={ref.source_id:(ref,event) for event in events.values() for ref in event.source_refs}
            claimed=set(unit.get('source_refs',[]))
            saved_refs={ref['source_id']:ref for event in unit.get('events',[]) for ref in event.get('source_refs',[])}
            for identifier in claimed:
                stored=saved_refs.get(identifier)
                current=source_map.get(identifier)
                if stored is None:
                    checks['source_missing_from_unit']+=1
                elif current is None:
                    checks['source_not_in_current_snapshot']+=1
                else:
                    ref,event=current
                    if ref.record_id!=stored['record_id'] or ref.version!=stored['version']:
                        checks['source_version_changed']+=1
                    elif ref.quote!=stored['quote']:
                        checks['source_quote_changed']+=1
                    else:
                        checks['exact_summary_reference']+=1
            checks['event_refs_not_bound']=len(set(unit.get('event_refs',[]))-
                {event['event_id'] for event in unit.get('events',[])})
            counts['units_checked']+=1
            counts.update(checks)
            counts['units_without_original_record_chain']+=1
            results.append({'sample':len(results)+1,'category':unit.get('category'),
                'claim_sha256':hashlib.sha256(unit.get('text','').encode()).hexdigest(),
                'claimed_sources':len(claimed),'checks':dict(checks),
                'original_record_chain':'NOT_PROVEN',
                'semantic_support':'NOT_INDEPENDENTLY_REVIEWED'})
            if len(results)>=50:
                break
        if len(results)>=50:
            break
    return {'counts':dict(counts),'units':results,
        'scope':'exact summary source/version binding; original record and clinical semantic support separate'}

print(json.dumps(asyncio.run(main()),indent=2))
