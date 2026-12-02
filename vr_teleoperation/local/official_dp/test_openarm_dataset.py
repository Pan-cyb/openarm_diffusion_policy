import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import torch
from openarm_dataset import OpenArmDataset, VIEWS


class AdapterTest(unittest.TestCase):
    def test_timestamp_pairing_padding_and_train_only_scaling(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            va = [7,12,17,22]
            tr = [i for i in range(23) if i not in [*va, 1]]
            raw = json.dumps(dict(camera_order=list(VIEWS), hz=10,
                                  split=dict(train=tr,validation=va))).encode()
            (root/"manifest.json").write_bytes(raw)
            for ep in tr+va:
                row = np.repeat(np.arange(22,dtype="f4")[:,None],16,axis=1)
                if ep in va:
                    row += 1000
                rgb = np.zeros((22,4,54,96,3),np.uint8)
                for col in range(4):
                    rgb[:,col,:,:,0] = col+1
                np.savez(root/f"ep{ep}.npz", time_ns=np.arange(22)*100_000_000,
                         rgb=rgb,obs=row,action=row+2)
            with patch("openarm_dataset.MANIFEST_SHA",hashlib.sha256(raw).hexdigest()):
                ds = OpenArmDataset(root,16,2,1,7)
            sample = ds.get_validation_dataset()[2]
            np.testing.assert_array_equal(sample["obs"]["qpos"][:,0].numpy(), [1001,1002])
            np.testing.assert_array_equal(sample["action"][:,0].numpy(), np.arange(1003,1019))
            # Official output begins at To - 1; only To onward is strictly future.
            self.assertEqual(sample["action"][2,0], 1005)
            self.assertEqual(ds[0]["action"][1,0], 2)
            norm = ds.get_normalizer()
            self.assertTrue(torch.allclose(norm["action"].normalize(torch.full((16,),23.)),torch.ones(16)))
            self.assertGreater(norm["qpos"].normalize(sample["obs"]["qpos"]).max(), 2)
            for j,k in enumerate(VIEWS):
                self.assertEqual(tuple(sample["obs"][k].shape), (2,3,54,96))
                self.assertAlmostEqual(sample["obs"][k][1,0,0,0].item(),(j+1)/255)
