import unittest
import vertiv_profile as p
class Fake:
    def __init__(self,active=False): self.active=active; self.calls=[]
    def read(self,start,count,func):
        self.calls.append((start,count,func))
        d={6:int(self.active),7:3,17:190,18:190,19:274,28:210,29:500,5001:4 if self.active else 0}
        return [d.get(i,0) for i in range(start,start+count)]
    def close(self): pass
class Test(unittest.TestCase):
    def test_poll(self):
        f=Fake(); r=p.poll(f)
        self.assertEqual(next(x['text'] for x in r['kpis'] if x['label']=='Lokal sıcaklık'),'19 °C')
        self.assertEqual(f.calls,[(6,24,4),(5000,16,4)])
        self.assertFalse(r['alarm_known']); self.assertFalse(r['alarms'])
    def test_active(self):
        r=p.poll(Fake(True)); self.assertEqual(len(r['alarms']),2); self.assertFalse(r['alarm_known'])
