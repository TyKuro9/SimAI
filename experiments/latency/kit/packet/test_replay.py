"""Negative checks on an actual seven-step replay, independent of ns-3."""
from validate import *
import unittest

class DenseTrace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d=case(256,"Mix","Dense","E1",17)
        cls.actions=read(d/"actions.csv")
        cls.steps=[{k:int(v) for k,v in x.items()} for x in read(d/"steps.csv")]

    def test_clock(self):
        observed=check_steps(256,"Mix","E1",17,self.actions,self.steps)
        self.assertEqual(observed,(self.steps[-1]["end_ns"]-self.steps[1]["end_ns"])/1e6)

    def test_late_input(self):
        actions=[x.copy() for x in self.actions]
        r=next(r for r in actions if int(r["arrival"])>0)
        r["arrival"]=str(int(r["start"])+1)
        with self.assertRaisesRegex(ValueError,"readiness"):
            check_steps(256,"Mix","E1",17,actions,self.steps)

    def test_gradient_bytes(self):
        steps=[x.copy() for x in self.steps]
        steps[2]["dp_bytes"]-=2
        with self.assertRaisesRegex(ValueError,"traffic totals"):
            check_steps(256,"Mix","E1",17,self.actions,steps)

    def test_misattributed_wait(self):
        steps=[x.copy() for x in self.steps]
        steps[4]["pp_ns"]+=500
        steps[4]["compute_ns"]-=500
        with self.assertRaisesRegex(ValueError,"attribution"):
            check_steps(256,"Mix","E1",17,self.actions,steps)
