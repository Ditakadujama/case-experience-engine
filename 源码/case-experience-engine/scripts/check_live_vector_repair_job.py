"""Read a production vector repair job without returning patient data."""
import argparse
import json
import re

from direct_server_check import execute

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('job_id')
    args = parser.parse_args()
    if not re.fullmatch('[a-f0-9]{32}', args.job_id):
        parser.error('invalid job identifier')
    remote = '''
import json
from urllib.request import ProxyHandler, build_opener
opener = build_opener(ProxyHandler({}))
with opener.open('http://127.0.0.1:8765/api/jobs/' + JOB, timeout=8) as response:
    job = json.load(response)
keys = ('records','facts','vectors','vectors_only','records_with_saved_facts')
print(json.dumps({'job_id':JOB, 'status':job['status'],
    'result':{key:job['payload'][key] for key in keys if key in job.get('payload',{})}}))
'''
    print(execute(f'JOB = {args.job_id!r}\n' + remote), end='')
