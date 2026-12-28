"""Run from the package root in a clean environment. No production profile is used."""
import argparse
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0,str(Path.cwd()))

from lab.server import serve
from phase3.runtime import running
from pilot.__main__ import workspace
from pilot.persist_check import crosscheck
from tests.identity_floor import get,SHIP
from tests.storage_service import users,order,capture,action
from contextlib import ExitStack
from tests.identity_gateway import new_client,login
from tests.identity_floor import INITIAL,NEW
from tests.storage_service import STATE
from tests.switch_flow import act,NEXT,STATE as SWITCH
from pilot.switch_runtime import defaults

args=argparse.Namespace(storage_test=False,identity_test=False,engineering=False,smoke=False,open=True)
for name in list(os.environ):
    if name.startswith(("P2_REDIS_","CELERY_")):
        os.environ.pop(name)
with tempfile.TemporaryDirectory(prefix="clean-profile-") as profile:
    folder=Path(profile)
    os.environ["LOCALAPPDATA"]=str(folder/"local")
    os.environ["SHIP_BACKUP_DIR"]=str(folder/"independent")
    os.environ["SHIP_WITNESS_DIR"]=str(folder/"separate-witness")
    for i in (1,2):
        with workspace(args) as (env,accounts):
            assert accounts.path==folder/"local/ShipPilot/accounts.sqlite3"
            assert accounts.requires_setup()==(i==1)
            assert env.repo.witness.parent==folder/"separate-witness"
            assert env.repo.base.parent==folder/"independent"
            with ExitStack() as stack:
                if i==1:
                    a,b,h,s=stack.enter_context(users(env))
                else:
                    url=stack.enter_context(serve(env.app))
                    a=stack.enter_context(new_client(url))
                    s=stack.enter_context(new_client(url))
                    login(a,"rootadmin",INITIAL)
                    login(s,"sender1",NEW)
                    s.headers["X-Station"]=SHIP
                stack.enter_context(running(env))
                if i==1:
                    order(h)
                    record=capture(s,a)
                    assert action(a,"backup")["healthy"]
                    generation=env.repo.data["active"]
                    sw=get(a,SWITCH)
                    assert sw["active"]==defaults()
                    a.timeout=b.timeout=120
                    req=act(a,sw,"plan",target=NEXT,fault="none")
                    applied=act(b,req,"apply",id=req["pending"]["id"])
                    assert applied["active"]==NEXT and applied["last"]["differences"]==0
                    assert get(s,"/lab/archive?station="+SHIP)["summary"]["verified"]==1
                else:
                    assert env.repo.data["active"]==generation
                    assert get(a,STATE)["healthy"]
                    assert get(a,SWITCH)["active"]==NEXT
                    assert get(s,"/lab/archive?station="+SHIP)["summary"]["verified"]==1
                    from pilot.continuity import load as baseline
                    assert any(len(baseline(env.repo,pt)["receipts"])==1 for pt in env.repo.data["backups"])
                    assert get(s,"/lab/archive?station="+SHIP)["rows"][0]["receipt"]==record["receipt"]
                    with env.freeze:
                        check=crosscheck(env)
                    assert check["orders"]==check["cases"]==check["receipts"]==check["edge"]["verified"]==1
                assert env.stamp_errors==env.shadow_errors==env.assist.failures==0
    print("PASS persistent workspace restart with one signed receipt, case and order, checked separate signed witness and v2 selection")
