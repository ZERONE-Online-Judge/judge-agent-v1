import importlib.util,json,tempfile,unittest
from pathlib import Path
spec=importlib.util.spec_from_file_location('hook',str(Path(__file__).with_name('pve_hook.py')))
h=importlib.util.module_from_spec(spec);spec.loader.exec_module(h)
class Tests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
  self.write('etc/hostname','pve01')
  self.write('proc/cpuinfo','model name : AMD EPYC 7452 32-Core Processor\n')
  self.write('sys/devices/system/cpu/online','0-127')
  self.conf={'hostname':'pve01','cpu_model_contains':'AMD EPYC 7452','online_cpus':'0-127','frequency_khz':2000000,'vm_first_cores':{str(k):v for k,v in h.FIRST_CORE.items()}}
  self.write('etc/zoj-judge-frequency.json',json.dumps(self.conf))
  for c in range(128):
   a=c%64;pair=f'{a},{a+64}'
   for name,value in [('thread_siblings_list',pair),('physical_package_id',str(a//32)),('core_id',str(a%32))]:self.write(f'sys/devices/system/cpu/cpu{c}/topology/{name}',value)
   for name,value in [('related_cpus',str(c)),('freqdomain_cpus',pair),('scaling_driver','acpi-cpufreq'),('scaling_min_freq','2000000'),('scaling_max_freq','2000000'),('boost','0'),('scaling_available_frequencies','2350000 2000000 1500000')]:self.write(f'sys/devices/system/cpu/cpu{c}/cpufreq/{name}',value)
  for vm,a in h.FIRST_CORE.items():self.vm(vm,a)
  self.vm(131,h.FIRST_CORE[h.TEMPLATE_ALIAS],template=True)
  self.write('etc/pve/qemu-server/101.conf','name: main\ncores: 4\naffinity: 0,1,64,65\n')
  self.calls=[];self.affinity={tid:{5,6,69,70} for tid in range(400,407)}
 def tearDown(self):self.temp.cleanup()
 def write(self,rel,body):
  p=self.root/rel;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(body)
 def vm(self,vm,a,template=False):self.write(f'etc/pve/qemu-server/{vm}.conf',f'name: agent-{vm}\ncores: 4\nsockets: 1\naffinity: {a},{a+1},{a+64},{a+65}\n'+('template: 1\n' if template else ''))
 def setaff(self,tid,cpus):self.calls.append((tid,cpus));self.affinity[tid]=set(cpus)
 def guard(self):return h.Guard(self.root,get_affinity=lambda tid:self.affinity[tid],set_affinity=self.setaff)
 def running(self):
  self.write('run/qemu-server/111.pid','400')
  p=self.root/'proc/400';p.mkdir(parents=True,exist_ok=True);(p/'cmdline').write_bytes(b'/usr/bin/kvm\0-id\0111\0'.replace(b'\t1',b'\0' + b'111'))
  (p/'cmdline').write_bytes(b'/usr/bin/kvm\0-id\0' + b'111\0')
  for tid in self.affinity:(p/f'task/{tid}').mkdir(parents=True,exist_ok=True)
 def test_valid_preflight(self):
  g=self.guard();g.run(111,'preflight');self.assertEqual(g.maps[111],{0:70,1:6,2:5,3:69});self.assertEqual(len(g.all_judge_cpus),48);self.assertEqual(self.calls,[])
 def test_balanced_numa_mapping_preserves_two_cores_and_smt_per_vm(self):
  g=self.guard();g.validate(132)
  self.assertEqual(g.maps[132],{0:104,1:40,2:39,3:103})
  self.assertEqual(g.maps[133],{0:106,1:42,2:41,3:105})
  self.assertEqual(g.maps[134],{0:108,1:44,2:43,3:107})
  self.assertEqual([sum(first//32==node for first in h.FIRST_CORE.values()) for node in (0,1)],[6,6])
  self.assertFalse({7,8,12,13,17,18,71,72,76,77,81,82}&g.all_judge_cpus)
 def test_services_must_release_new_judge_smt_threads(self):
  self.write('etc/pve/qemu-server/140.conf','cores: 4\naffinity: 43,107\n')
  with self.assertRaisesRegex(ValueError,'overlaps'):self.guard().run(132,'preflight')
 def test_prestart_frequency(self):self.guard().run(111,'pre-start');self.assertEqual(self.calls,[])
 def test_boost_rejected(self):
  self.write('sys/devices/system/cpu/cpu69/cpufreq/boost','1')
  with self.assertRaisesRegex(RuntimeError,'boost off'):self.guard().run(111,'pre-start')
 def test_wrong_frequency_rejected(self):
  self.write('sys/devices/system/cpu/cpu5/cpufreq/scaling_min_freq','1500000')
  with self.assertRaisesRegex(RuntimeError,'not fixed'):self.guard().run(111,'pre-start')
 def test_smt_topology_rejected(self):
  self.write('sys/devices/system/cpu/cpu5/topology/thread_siblings_list','5,45')
  with self.assertRaisesRegex(ValueError,'Asymmetric'):self.guard().run(111,'preflight')
 def test_foreign_overlap_rejected(self):
  self.write('etc/pve/qemu-server/140.conf','cores: 4\naffinity: 5,6\n')
  with self.assertRaisesRegex(ValueError,'overlaps'):self.guard().run(111,'preflight')
 def test_new_unrestricted_vm_rejected(self):
  self.write('etc/pve/qemu-server/140.conf','cores: 4\n')
  with self.assertRaisesRegex(ValueError,'unrestricted'):self.guard().run(111,'preflight')
 def test_approved_vm_affinity_changed_rejected(self):
  self.write('etc/pve/qemu-server/137.conf','cores: 4\naffinity: 0,1,64,65\n')
  with self.assertRaisesRegex(ValueError,'VM 137'):self.guard().run(111,'preflight')
 def test_template_preflight_only(self):
  self.guard().run(131,'preflight')
  with self.assertRaisesRegex(ValueError,'inactive template'):self.guard().run(131,'pre-start')
 def test_snapshot_sections_ignored(self):
  p=self.root/'etc/pve/qemu-server/111.conf';p.write_text(p.read_text()+'[snapshot]\naffinity: 0-127\ncores: 80\n');self.guard().run(111,'preflight')
 def test_pin_then_verify(self):
  self.running();g=self.guard();g.qmp_cpus=lambda vm,pid:{0:401,1:402,2:403,3:404};g.run(111,'post-start');self.assertEqual(self.affinity[401],{70});self.assertEqual(self.affinity[402],{6});self.assertEqual(self.affinity[403],{5});self.assertEqual(self.affinity[404],{69});self.assertEqual(len(self.calls),4)
  self.guard().validate(111)
 def test_emulator_escape_rejected_without_pin(self):
  self.running();self.affinity[400]={0,5,6,69,70};g=self.guard();g.qmp_cpus=lambda vm,pid:{0:401,1:402,2:403,3:404}
  with self.assertRaisesRegex(RuntimeError,'can leave'):g.run(111,'post-start')
  self.assertEqual(self.calls,[])
 def test_partial_pin_rollback(self):
  self.running();g=self.guard();g.qmp_cpus=lambda vm,pid:{0:401,1:402,2:403,3:404};count=[0]
  def failing(tid,cpus):
   count[0]+=1
   if count[0]==3:raise OSError('synthetic')
   self.setaff(tid,cpus)
  g.set_affinity=failing
  with self.assertRaisesRegex(OSError,'synthetic'):g.run(111,'post-start')
  self.assertTrue(all(self.affinity[t]=={5,6,69,70} for t in [401,402,403,404]))
 def test_config_change_aborts(self):
  g=self.guard();g.validate(111);self.write('etc/zoj-judge-frequency.json',json.dumps({**self.conf,'frequency_khz':2350000}))
  with self.assertRaisesRegex(RuntimeError,'changed'):g.assert_config_unchanged()
 def test_stop_phase_without_frequency_config(self):
  self.assertEqual(h.main(['111','pre-stop']),0);self.assertEqual(h.main(['111','post-stop']),0)
if __name__=='__main__':unittest.main()
