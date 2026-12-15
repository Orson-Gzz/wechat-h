from urllib.request import urlopen, Request
import json
from pathlib import Path
from PIL import Image
url='http://127.0.0.1:8765'
def get(path,body=None):
    with urlopen(Request(url+path,body,{"Content-Type":"application/json"})) as res:
        return res.read()
assert '演示模式' in get('/').decode()
for path in ('accounts','contacts','preview?username=wxid_friend0001'):
    info=json.loads(get('/api/'+path))
    print(path,str(info)[:160])
    assert info['ok']
formats=['html','csv','txt','pdf','png']
result=json.loads(get('/api/export',json.dumps(dict(formats=formats,username='wxid_friend0001')).encode()))
print(result)
assert not result['errors'] and result['count']==7
assert {Path(f['name']).suffix[1:] for f in result['files']}==set(formats)
for f in result['files']:
    p=Path(f['path'])
    b=get(f['url'])
    assert b and b==p.read_bytes()
    if p.suffix=='.png': Image.open(p).verify()
    elif p.suffix=='.pdf': assert b.startswith(b'%PDF') and b'%%EOF' in b
    else: assert '这是zstd压缩的消息' in b.decode()
print('PASS')
