"""CPU-only test of the live adapter boundary; never open any devices."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import numpy as np
import torch

from deployment_release import VIEWS
from workbench_official import OfficialPolicy


class WorkbenchTest(unittest.TestCase):
    def test_current_point_is_not_a_future_command(self):
        adapter = OfficialPolicy.__new__(OfficialPolicy)
        adapter.device = torch.device("cpu")
        values = torch.arange(16).reshape(1,16,1).expand(-1,-1,16)
        invoke = Mock(return_value={"action_pred": values, "action": values[:,1:9]})
        adapter.model = SimpleNamespace(kwargs={}, predict_action=invoke)
        rng = torch.Generator().manual_seed(724)
        rgb = np.zeros((2,4,54,96,3), np.uint8)
        for i in range(4):
            rgb[1,i,:,:,2] = i+1
        q = np.arange(32, dtype=np.float32).reshape(2,16)
        stamps = np.array([11,100000011], dtype=np.int64)
        out = adapter.predict(stamps,rgb,q,rng)
        np.testing.assert_array_equal(out[:,0], np.arange(2,10))
        self.assertIs(adapter.model.kwargs["generator"],rng)
        obs, = invoke.call_args.args
        np.testing.assert_array_equal(obs["qpos"][0],q)
        for i,view in enumerate(VIEWS):
            self.assertEqual(tuple(obs[view].shape), (1,2,3,54,96))
            self.assertAlmostEqual(obs[view][0,1,2,0,0].item(), (i+1)/255)
        with self.assertRaises(ValueError):
            adapter.predict(stamps[::-1],rgb,q,rng)
