"""Repeat independent setup and diagnostic reads against live local test hubs."""

import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from pilot import delivery, delivery_ops
from tools.delivery_trial import isolated
from tools.dr_soak import listening, port


def probe(out):
    rounds = []
    for _ in range(4):
        with TemporaryDirectory(prefix="wh-check-") as tmp:
            root = Path(tmp).resolve()
            old = os.environ.copy()
            try:
                os.environ.update(isolated(root))
                home = Path(delivery.deploy("hub", port=port())["hub"])
                with listening(home):
                    for i in range(5):
                        file = root / f"check{i}.zip"
                        state = delivery_ops.diagnose(hub=home, out=file)
                        checked = delivery_ops.verify(file, state["package_sha256"])
                        checks = {r["id"]: r["status"] for r in state["checks"]}
                        rounds.append(checks)
                        if (
                            not state["ok"]
                            or checked["kind"] != "diagnostics"
                            or checks["hub-runtime"] != "PASS"
                        ):
                            raise RuntimeError(checks)
            finally:
                os.environ.clear()
                os.environ.update(old)
    out.write_text(json.dumps(dict(simulated=True, hubs=4, checks=rounds), indent=2), "utf8")
    print("PASS simulated diagnostics", len(rounds))


if __name__ == "__main__":
    probe(Path(sys.argv[1]))
