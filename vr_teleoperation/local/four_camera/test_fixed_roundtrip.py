"""Exercise the production writer, saved JPEG/Parquet and DP preparation without devices."""
from collections import deque
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np
import pyarrow as pa
import yaml
import launch
from four_camera import fixed_start
import recorder_adapter as recorder
from dora_openarm_kinematics.ik import build_qpos_output
import dora_openarm_dataset_recorder.main as upstream

sys.path.insert(0,str(launch.LOCAL/"dp_pilot"))
from prepare_collection import prepare, verify_fixed_arrays


class RoundtripTest(unittest.TestCase):
    def test_two_saved_starts_keep_actual_feedback_and_grid_timestamps(self):
        cams = launch.NAMES
        jpeg = cv2.imencode(".jpeg",np.full((720,1280,3),120,np.uint8))[1].ravel()
        output, events = [], deque()
        def event(name, value, **meta):
            events.append(dict(type="INPUT",id=name,value=value,metadata=meta))
        for eid in range(2):
            ns = 1_800_000_000_000_000_000 + eid*2_000_000_000
            event("command",pa.array(["start"]),episode_number=eid,episode_start_timestamp_ns=ns)
            for i in range(40):
                t = ns+i*33_000_000
                for k,v in enumerate(cams):
                    event("camera_"+v,pa.array(jpeg),timestamp=t+k,encoding="jpeg",capture_episode_id=eid)
                for k,s in enumerate(("left","right")):
                    q = np.array(fixed_start.positions()[s+"_arm"])
                    event(f"arm_{s}_action",build_qpos_output(q),timestamp=t+4+k)
                    q[0] += (.004 if eid else -.004) + (.04 if i>10 else 0.)
                    event(f"arm_{s}_observation",build_qpos_output(q),observation_timestamp=t+6+k)
            for s in ("left","right"):
                event(f"arm_{s}_action",build_qpos_output(np.zeros(8)),timestamp=t+1000)
            event("command",pa.array(["success"]),episode_number=eid,episode_end_timestamp_ns=t+10,
                  require_complete_arms=True,camera_expected_counts=json.dumps(dict.fromkeys(cams,40)))
        event("command",pa.array(["quit"]))
        class Raw:
            def next(self,timeout): return events.popleft() if events else {"type":"STOP"}
            def send_output(self,*args): output.append(args)
            def dataflow_descriptor(self): return {"nodes":[]}
            def node_config(self): return {"inputs":{}}
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); base=root/"synthetic"; data=root/"prepared";data.mkdir()
            env=dict(DIRECTORY=tmp,NAME=base.name,CAPTURE_FIXED_TASK_START="1",CAPTURE_DATA_SYNC="files")
            with patch.dict(os.environ,env), patch.object(recorder,"CAMERAS",cams), \
                    patch.object(upstream.dora,"Node",Raw),patch.object(sys,"argv",["recorder"]):
                recorder.main()
            self.assertEqual([v[0].as_py() for name,v,_ in output if name=="recording_status"],
                             ["started","sealed:success","ended:success"]*2)
            self.assertEqual([v[0].as_py() for name,v,_ in output if name=="fixed_start_status"],
                             ["fixed_checking","fixed_ready"]*2)
            self.assertTrue(all(e["success"] for e in yaml.safe_load((base/"metadata.yaml").read_text())["episodes"]))
            for eid in range(2):
                import pyarrow.parquet as pq
                cutoff = next(m["episode_end_timestamp_ns"] for n,v,m in output if n=="recording_status"
                              and v[0].as_py()=="sealed:success" and m["episode_number"]==eid)
                for s in ("left","right"):
                    rows = pq.read_table(base/f"episodes/{eid}/action/arms/{s}/state.parquet")
                    self.assertEqual(len(rows), 40)
                    self.assertLessEqual(max(rows["timestamp"].cast("int64").to_pylist()), cutoff)
                prepare(base,data,eid)
                proof=json.loads((base/"fixed_start"/f"episode_{eid}.json").read_text())
                verify_fixed_arrays(data/f"ep{eid}.npz", proof)
                with np.load(data/f"ep{eid}.npz") as ds:
                    np.testing.assert_allclose(ds["obs"][:2,0]-ds["action"][:2,0],
                                               .004 if eid else -.004,atol=1e-6)
