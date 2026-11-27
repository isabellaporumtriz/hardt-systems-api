import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

path = Path(__file__).with_name('argos_domain_autopilot.py')
spec = importlib.util.spec_from_file_location('autopilot', path)
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)

CFG = {
    'capacity_per_root': 15,
    'approved_pool_roots': ['empresabra.com'],
    'registrar': {'auto_purchase_enabled': True, 'max_registration_usd': '15.00',
                  'max_renewal_usd': '15.00', 'max_new_domains_per_day': 1,
                  'max_total_purchases': 8,
                  'candidate_prefix': 'redeempresarialbr', 'candidate_start_number': 260001}
}


class FakeCF:
    def __init__(self, used=15, state='succeeded'):
        self.used = used
        self.state = state
        self.registrations = []
        self.checks = 0

    def zone(self, root):
        return {'name':root,'status':'active','id':'zone','account':{'id':'12345'}}

    def records(self, zone_id):
        return [{'type':'CNAME','name':f'empresa{i}.empresabra.com'} for i in range(self.used)] + [
            {'type':'TXT', 'name':'cf2024-1._domainkey.empresabra.com'},
            {'type':'MX','name':'mail.empresabra.com'},
            {'type':'A','name':'www.empresabra.com'}]

    def pages_custom_domains(self, account):
        return {'empresa1.empresabra.com'}

    def domain_check(self, account, domains):
        self.checks += 1
        return [{'name':domains[0], 'registrable':True,'tier':'standard',
                 'pricing':{'currency':'USD','registration_cost':'10.40','renewal_cost':'10.40'}}]

    def register(self, account, root):
        self.registrations.append(root)
        return {'state':self.state, 'domain_name':root}

    def registration_status(self, account, root):
        return {'state':self.state, 'domain_name':root}


class DomainTests(unittest.TestCase):
    def db(self):
        c = sqlite3.connect(':memory:')
        c.row_factory = sqlite3.Row
        a.init_ledger(c)
        self.addCleanup(c.close)
        return c

    def test_technical_hosts_do_not_consume_slots(self):
        self.assertFalse(a.company_hostname('cf2024-1._domainkey.empresabra.com','empresabra.com'))
        self.assertFalse(a.company_hostname('mail.empresabra.com','empresabra.com'))
        self.assertFalse(a.company_hostname('www.empresabra.com','empresabra.com'))
        self.assertTrue(a.company_hostname('delta.empresabra.com','empresabra.com'))

    @patch.object(a, 'canonical_history', return_value=([],[]))
    def test_use_spare_root_no_purchase(self, ignore):
        cf=FakeCF(used=14)
        out=a.run(CFG,cf,self.db(),allow_buy=True)
        self.assertEqual('USE_EXISTING_ROOT',out['action'])
        self.assertEqual(1,out['remaining'])
        self.assertEqual([],cf.registrations)

    @patch.object(a, 'canonical_history', return_value=([],[]))
    def test_all_full_purchase_once(self, ignore):
        db=self.db(); cf=FakeCF(used=15)
        out=a.run(CFG,cf,db,allow_buy=True)
        self.assertEqual('PURCHASE_SUCCEEDED',out['action'])
        self.assertEqual(1,len(cf.registrations))
        # Newly purchased zone not active yet; no duplicate registration.
        self.assertEqual(1,db.execute('SELECT COUNT(*) FROM purchase_orders').fetchone()[0])

    @patch.object(a, 'canonical_history', return_value=([],[]))
    def test_in_progress_never_repurchase(self, ignore):
        db=self.db(); cf=FakeCF(used=15,state='in_progress')
        out=a.run(CFG,cf,db,allow_buy=True)
        self.assertEqual('PURCHASE_IN_PROGRESS',out['action'])
        second=a.run(CFG,cf,db,allow_buy=True)
        self.assertEqual('STOP_PURCHASE_IN_PROGRESS',second['action'])
        self.assertEqual(1,len(cf.registrations))

    def test_price_cap(self):
        quote={'registrable':True,'tier':'standard','pricing':{'currency':'USD',
               'registration_cost':'16.01','renewal_cost':'11'}}
        self.assertFalse(a.check_price(quote,CFG['registrar']))
        quote['pricing']['registration_cost']='12'
        quote['pricing']['renewal_cost']='16'
        self.assertFalse(a.check_price(quote,CFG['registrar']))
        quote['pricing']['renewal_cost']='10'
        self.assertTrue(a.check_price(quote,CFG['registrar']))

    def test_full_of_history(self):
        with patch.object(a,'canonical_history',return_value=([f'x{i}.empresabra.com' for i in range(15)],[])):
            account, roots=a.inventory(CFG,FakeCF(used=0),self.db())
            self.assertGreaterEqual(roots[0]['used'], 15)


if __name__=='__main__':
    unittest.main(verbosity=2)
