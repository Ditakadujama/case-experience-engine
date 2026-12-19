import hashlib,json,sys
from pathlib import Path
root=Path(__file__).resolve().parents[1]
def check(path,expected):
    if hashlib.sha256(path.read_bytes()).hexdigest()!=expected:
        raise SystemExit(f'校验不符 {path}')
rows=(root/'SHA256SUMS').read_text().splitlines()
for line in rows:
    digest,name=line.split('  ',1)
    check(root/name,digest)
print('仓库文件通过',len(rows))
parts=json.loads((root/'verification.json').read_text())['controlled']
if len(sys.argv)==1:
    print('未提供受控附件，未校验附件')
elif len(sys.argv)!=3:
    raise SystemExit('请依次传入历史 ZIP 和最新回执 TGZ')
else:
    for source,entry in zip(sys.argv[1:],parts):
        check(Path(source),entry['sha256'])
    print('受控附件通过',len(parts))
