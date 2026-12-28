from pathlib import Path
import sys,os,tempfile,secrets,argparse
sys.path.insert(0,str(Path.cwd()))
import httpx
from pilot.__main__ import identity_mode
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from core.common import Problem
args=argparse.Namespace(identity_test=False,engineering=False,smoke=False)
password=secrets.token_urlsafe(26)
with tempfile.TemporaryDirectory() as scratch:
    root=Path(scratch)
    os.environ['LOCALAPPDATA']=str(root/'temporary-profile')
    for run in (1,2):
        with temporary() as pg,laboratory(pg, root/str(run),pilot=True) as env,identity_mode(env,args) as store,serve(env.app) as url,httpx.Client(base_url=url,trust_env=False,timeout=30,headers={'X-Workbench':'1'}) as h:
            assert store.path==root/'temporary-profile/ShipPilot/accounts.sqlite3'
            assert h.get('/identity/status').json()['setup']==(run==1)
            if run==1:
                try:
                    with identity_mode(env,args):
                        raise AssertionError('concurrent start')
                except RuntimeError as exc:
                    assert '已在运行' in str(exc)
                assert h.post('/identity/setup',json=dict(username='admin_one',password=password,display='测试管理员',code=store.bootstrap)).is_success
                old=next(iter(h.cookies.values()))
                assert h.post('/identity/role_save',json=dict(id='NIGHT_A',display='夜班',revision=0,permissions=['shipping','returns'],reason='跨进程测试')).is_success
                assert h.post('/identity/create',json=dict(username='night_01',password=secrets.token_urlsafe(22),display='临时班组',roles=['NIGHT_A'],expires_at=None,reason='入职')).is_success
            else:
                assert store.bootstrap is None
                try:
                    store.principal(old)
                    raise AssertionError('prior session accepted')
                except Problem as ex:
                    assert ex.code=='LOGIN_REQUIRED'
                assert h.post('/identity/login',json=dict(username='admin_one',password=password)).is_success
                rows=h.post('/identity/users',json={}).json()['items']
                member=next(u for u in rows if u['username']=='night_01')
                assert member['roles']==['NIGHT_A'] and set(member['permissions'])=={'shipping','returns'} and member['must_change']
                history=h.post('/identity/audit',json={}).json()['items']
                assert {r["action"] for r in history}>={'create','role_save','login','setup'}
                assert all(password not in str(r) for r in history)
print('PASS persistent accounts, restart invalidation, audit, role grants, single-instance lock')
