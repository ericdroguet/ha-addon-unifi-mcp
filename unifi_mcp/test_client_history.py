import unittest,tempfile,os
from client_history import normalize,interval,ClientHistory,LocalReader
A={'id':'ap1','name':'Enfants','macAddress':'00:11:22:33:44:55','state':'ONLINE','features':{'accessPoint':{}}}
C={'type':'WIRELESS','macAddress':'11:22:33:44:55:66','name':'Arlo','uplinkDeviceId':'ap1','connectedAt':'2026-12-01T00:00:00Z'}
SID='0123456789abcdef01234567'
def raw(**kw):
    s=dict(mac=C['macAddress'],ap_mac=A['macAddress'],is_wired=False,site_id=SID,radio='ng',channel=6,signal=-65,noise=-95,uptime=1000,tx_retries=100,wifi_tx_attempts=1000,tx_packets=900,tx_bytes=5000,rx_bytes=6000);s.update(kw);return s
def row(**kw):return normalize([raw(**kw)],[A],[C],SID)[0][0]
class Tests(unittest.TestCase):
    def test_normalize(self):
        r,n,s=normalize([raw()],[A],[C],SID);self.assertEqual((len(r),n,s),(1,1,0));self.assertEqual(r[0]['band'],2.4)
    def test_mismatch(self):
        self.assertEqual(normalize([raw(site_id='wrong'),raw(ap_mac='aa:bb:cc:dd:ee:ff')],[A],[C],SID)[0],[])
    def test_duplicates(self):self.assertEqual(len(normalize([raw(),raw()],[A],[C],SID)[0]),0)
    def test_missing_counter(self):self.assertIsNone(interval(row(tx_retries=None),row(uptime=1300),300))
    def test_delta(self):
        v=interval(row(),row(uptime=1300,tx_retries=150,wifi_tx_attempts=1200),300);self.assertEqual((v['retries'],v['attempts']),(50,200))
    def test_reset(self):self.assertIsNone(interval(row(),row(uptime=1300,tx_retries=1),300))
    def test_uptime(self):self.assertIsNone(interval(row(),row(uptime=10),300))
    def test_gap(self):self.assertIsNone(interval(row(),row(uptime=3000),2000))
    def test_channel(self):self.assertIsNone(interval(row(),row(uptime=1300,channel=11),300))
    def test_no_attempts(self):self.assertIsNone(interval(row(),row(uptime=1300,tx_retries=150,wifi_tx_attempts=None),300)['attempts'])
    def test_inconsistent_attempts(self):self.assertIsNone(interval(row(),row(uptime=1300,tx_retries=150,wifi_tx_attempts=1010),300)['attempts'])
    def test_unknown_band(self):self.assertIsNone(interval(row(radio='unknown'),row(radio='unknown',uptime=1300),300))
    def test_reassociation(self):
        a=row();b=row(uptime=1300);b['association']='new';self.assertIsNone(interval(a,b,300))
    def test_local_host_rejection(self):
        with self.assertRaises(ValueError):LocalReader('8.8.8.8','default','key')
    def test_storage_and_summary(self):
        with tempfile.TemporaryDirectory() as d:
            t=[10000];s=[raw()];h=ClientHistory(os.path.join(d,'clients.sqlite'),lambda:s,SID,clock=lambda:t[0]);
            for i in range(5):
                t[0]=10000+300*i;s[:]=[raw(uptime=1000+300*i,tx_retries=100+50*i,wifi_tx_attempts=1000+200*i)];self.assertIsNone(h.collect([A],[C])['error'])
            v=h.summary(1,2.4)['clients'][0];self.assertEqual(v['retries'],200);self.assertEqual(v['retry_proxy_pct'],25);self.assertEqual(v['observed_minutes'],20);self.assertTrue(v['review']);self.assertEqual(h.summary(1,5)['clients'],[])
    def test_failure_isolated(self):
        with tempfile.TemporaryDirectory() as d:
            def fail():raise RuntimeError('secret')
            h=ClientHistory(os.path.join(d,'x'),fail,SID);self.assertEqual(h.collect([A],[C])['error'],'RuntimeError');self.assertEqual(h.summary()['clients'],[])
if __name__=='__main__':unittest.main()
