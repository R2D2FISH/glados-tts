"""Talk to tools/k210/k210d.py:  client.py exec file.py [timeout] | log | sram image.bin | send TEXT"""
import json
import os
import socket
import sys

from tools.k210.k210d import SOCK


def call(req):
    s = socket.socket(socket.AF_UNIX); s.connect(SOCK)
    s.sendall((json.dumps(req) + '\n').encode())
    return json.loads(s.makefile().readline())


if __name__ == '__main__':
    cmd = sys.argv[1]
    if cmd == 'exec':
        r = call({'cmd': 'exec', 'code': open(sys.argv[2]).read(), 'timeout': float(sys.argv[3]) if len(sys.argv) > 3 else 30})
    elif cmd == 'sram':
        r = call({'cmd': 'sram', 'path': os.path.abspath(sys.argv[2])})
    elif cmd == 'send':
        r = call({'cmd': 'send', 'data': sys.argv[2].encode().decode('unicode_escape')})
    else:
        r = call({'cmd': cmd})
    print(r.get('out', ''))
    for k in ('err', 'error', 'tail'):
        if r.get(k, '').strip() if isinstance(r.get(k), str) else r.get(k):
            print(f'{k.upper()}:', r[k])
