"""Fresh local Appendix D run and adversarial report mutations."""

import json
import os
from copy import deepcopy
from pathlib import Path

import pytest

from core.common import digest
from pilot.shift_chain import run, verify


@pytest.fixture(scope="module")
def chain():
    result = run()
    target = Path(os.environ.get("SHIFT_REPORT", "artifacts/shift")) / "chain.json"
    target.parent.mkdir(exist_ok=True, parents=True)
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", "utf8")
    return result


def test_shift_chain_through_reassignment_and_anchor(chain):
    assert verify(json.loads(json.dumps(chain))) == chain["sha256"]
    trace = chain["trace"]
    assert trace["order_id"] == "O-2601" and trace["return_id"] == "R-01"
    assert trace["shipment"]["receipt_id"] != trace["return"]["receipt_id"]
    assert trace["shipment"]["assets"] == 7
    assert trace["return"]["assets"] > trace["shipment"]["assets"]
    assert len(set(trace["source_requests"])) == 2
    assert chain["steps"][4]["metrics"]["sandbox"][2]["input"]["packaging_g"] is None
    assert chain["steps"][5]["metrics"]["mapping_version"] == 2
    assert chain["steps"][6]["metrics"]["unchecked_tail"] == 0
    public = json.dumps(chain)
    assert not any(s in public for s in ("IN-9016", "OUT-0081", "Bearer ", "grant_id", "X-Lab-Key"))


def test_shift_chain_modified_text_rejected(chain):
    edited = deepcopy(chain)
    edited["steps"][0]["title"] += "!"
    with pytest.raises(ValueError, match="CHECKSUM"):
        verify(edited)


@pytest.mark.parametrize("kind", ["scope", "step", "weight", "exposure", "audit"])
def test_shift_chain_unsafe_recomputed_summary(chain, kind):
    edited = deepcopy(chain)
    edited.pop("sha256")
    if kind == "scope":
        edited["production_open"] = True
    elif kind == "step":
        edited["steps"].pop(1)
    elif kind == "weight":
        edited["steps"][3]["metrics"]["net_g"] += 1
    elif kind == "exposure":
        edited["steps"][5]["metrics"]["revoked_status"] = 200
    elif kind == "audit":
        edited["steps"][6]["metrics"]["unchecked_tail"] = 1
    edited["sha256"] = digest(edited)
    with pytest.raises(ValueError):
        verify(edited)
