"""Inventory provenance artifacts without returning names or clinical payloads."""
from collections import Counter
import json
import gzip
import os
from pathlib import Path
import re

out = {}
patterns = {
    'manifest':'manifest','snapshot':'snapshot','input':r'(?:^|[_-])input(?:[-_.]|$)',
    'journal':'journal','archive':'archive',
}
expected_keys = (
    'archive_date','source_info_ids','source_snapshots','source_rows','generation_input',
    'model_inputs','prompt','content_sha256','daily_set_sha256',
)
root = Path('/data')
bases = [root/'summary_runs',root/'summary_backups']
bases.extend(path for path in root.iterdir() if path.is_dir() and
             path.name.startswith(('.ce-source-upstream','.ce-today-build')))
for base in sorted(bases):
    counts = Counter()
    doc_keys = Counter()
    checked = 0
    line_keys = Counter()
    line_source_rows_types = Counter()
    code_markers = Counter()
    line_files = 0
    if base.is_dir():
        for folder, dirs, files in os.walk(base):
            if len(Path(folder).relative_to(base).parts) > 4:
                dirs[:] = []
                continue
            for name in files:
                path = Path(folder) / name
                counts[path.suffix or 'no_suffix'] += 1
                matches = {key for key, pattern in patterns.items() if re.search(pattern,name,re.I)}
                counts.update('name_'+key for key in matches)
                if path.suffix=='.py' and path.stat().st_size<500000:
                    source=path.read_text(errors='replace')
                    code_markers.update(marker for marker in ('source_info_ids','daily_job','icu_daily_archive','source_snapshots')
                                        if marker in source)
                if name.endswith(('.jsonl','.jsonl.gz')) and line_files<100:
                    line_files += 1
                    read = gzip.open if name.endswith('.gz') else open
                    try:
                        with read(path,'rt',encoding='utf-8') as stream:
                            for _ in range(3):
                                line=stream.readline(1000000)
                                if not line:break
                                value=json.loads(line)
                                if isinstance(value,dict):
                                    line_keys.update(key for key in expected_keys if key in value)
                                    if 'source_rows' in value:
                                        line_source_rows_types[type(value['source_rows']).__name__]+=1
                    except (OSError, ValueError):pass
                if path.suffix != '.json' or not matches & {'manifest','snapshot','input'}:
                    continue
                if checked >= 250 or path.stat().st_size >= 1000000:
                    continue
                checked += 1
                try:
                    value = json.loads(path.read_text())
                except (OSError, ValueError):
                    continue
                if isinstance(value, dict):
                    doc_keys.update(key for key in expected_keys if key in value)
    out[base.name] = {'exists':base.is_dir(),'file_counts':dict(counts),
                      'candidate_json_files_checked':checked,'expected_top_level_keys':dict(doc_keys),
                      'jsonl_files_sampled':line_files,'jsonl_expected_top_level_keys':dict(line_keys),
                      'jsonl_source_rows_types':dict(line_source_rows_types),'source_code_markers':dict(code_markers)}
print(json.dumps(out,indent=2))
