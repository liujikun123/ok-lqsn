import json, os, sys, time, uuid
CLI = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.state', 'cli')
def send(cmd, args=None, timeout=15):
    rid = uuid.uuid4().hex
    os.makedirs(CLI, exist_ok=True)
    res = os.path.join(CLI, 'result.json'); req = os.path.join(CLI, 'command.json')
    if os.path.exists(res): os.remove(res)
    payload = {'cmd': cmd, 'id': rid, 'at': time.strftime('%Y-%m-%d %H:%M:%S')}
    if args is not None: payload['args'] = args
    tmp = req + '.tmp'
    open(tmp, 'w', encoding='utf-8').write(json.dumps(payload, ensure_ascii=False))
    os.replace(tmp, req)
    end = time.time() + timeout
    while time.time() < end:
        try:
            d = json.load(open(res, encoding='utf-8'))
            if d.get('id') == rid: return d
        except Exception: pass
        time.sleep(0.15)
    return {'ok': False, 'msg': 'timeout'}
if __name__ == '__main__':
    args = json.loads(sys.argv[1]) if len(sys.argv) > 1 else None
    print(send('diag', args))
