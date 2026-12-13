import unittest
import vertiv_profile as p
class Fake:
    def read(self,start,count,func):
        if func==2:
            return [int(start+i==9) for i in range(count)]
        return [284 if start+i==52 else 0 for i in range(count)]
    def close(self): pass
class Test(unittest.TestCase):
    def test_poll(self):
        r=p.poll(Fake())
        self.assertEqual(next(x['text'] for x in r['kpis'] if x['label']=='Dönüş sıcaklığı'),'28.4 °C')
        self.assertIn('Fan arızası',[a['name'] for a in r['alarms']])
        self.assertFalse(r['alarm_known'])
