import json
import os
import platform
from pathlib import Path
from .core import COMMANDS as C, Denied, run_fixed

class Diagnostics:
    def __init__(self, policy): self.policy = policy
    def run(self, name, *args):
        return run_fixed([C[name], *args], self.policy.limits["timeout_seconds"], self.policy.limits["output_bytes"]//2)
    def proc(self, path):
        try: return Path('/proc/'+path).read_text()[:8192]
        except OSError: return "unavailable"
    def memory(self):
        fields = {}
        for line in self.proc("meminfo").splitlines():
            if ':' in line:
                key,value = line.split(':',1)
                if key in {"MemTotal","MemAvailable","SwapTotal","SwapFree","Cached","Buffers"}: fields[key]=value.strip()
        return fields
    def check_unit(self, unit):
        if unit not in self.policy.data["service_read"]: raise Denied("UNIT_DENIED")
    def status(self, unit):
        self.check_unit(unit)
        data = self.run("systemctl", "--no-pager", "show", unit, "--property=Id,LoadState,ActiveState,SubState,UnitFileState,CanReload,NeedDaemonReload,ExecMainStatus,MainPID")
        props = dict(line.split('=',1) for line in data["stdout"].splitlines() if '=' in line)
        if props.get('Id') and props['Id'] != unit: raise Denied("UNIT_ALIAS_DENIED", "Ask the operator to allow the canonical unit name.")
        return {"unit": unit, "properties": props, **{k:v for k,v in data.items() if k != 'stdout'}}
    def call(self, name, a):
        if name == "system_summary":
            return {"kernel": platform.release(), "architecture": platform.machine(), "distribution": platform.freedesktop_os_release().get("PRETTY_NAME"), "uptime_seconds": float(self.proc("uptime").split()[0]), "load": os.getloadavg(), "memory": self.memory(), "storage": self.run("df", "-P", "-l", "-T")}
        if name == "cpu_status": return {"load": os.getloadavg(), "cpu_count": os.cpu_count(), "counters": self.proc("stat"), "pressure": self.proc("pressure/cpu"), "top_processes": self.run("ps", "-eo", "pid,ppid,uid,comm,pcpu,pmem", "--sort=-pcpu")}
        if name == "memory_status": return {"memory": self.memory(), "pressure": self.proc("pressure/memory"), "top_processes": self.run("ps", "-eo", "pid,uid,comm,rss,pmem", "--sort=-rss")}
        if name == "storage_status": return {"usage": self.run("df", "-P", "-l", "-T"), "inodes": self.run("df", "-P", "-l", "-i"), "mounts": self.proc("mounts")}
        if name == "process_list":
            result = self.run("ps", "-eo", "pid=,ppid=,uid=,comm=,pcpu=,pmem=,rss=", "--sort=-pcpu")
            rows=[]
            for line in result.pop("stdout").splitlines():
                parts=line.split()
                if len(parts)!=7: continue
                row=dict(zip(["pid","ppid","uid","name","cpu_percent","memory_percent","rss_kib"], parts))
                if 'name' in a and a['name'].casefold() not in row['name'].casefold(): continue
                if 'uid' in a and int(row['uid']) != a['uid']: continue
                rows.append(row)
            result['truncated'] |= len(rows)>a.get('limit',100)
            return {"processes":rows[:a.get('limit',100)],**result}
        if name == "service_status": return self.status(a['unit'])
        if name == "service_list":
            result=self.run('systemctl','list-units','--all','--no-pager','--no-legend','--plain','--type=service')
            lines=result.pop('stdout').splitlines()
            if a.get('state'): lines=[x for x in lines if a['state'] in x.split()[1:4]]
            return {"units":lines[:a.get('limit',100)], **result, "truncated":result['truncated'] or len(lines)>a.get('limit',100)}
        if name == 'journal_query':
            self.check_unit(a['unit'])
            return self.run('journalctl','--no-pager','--output=json','--unit='+a['unit'],'--since=-'+str(a.get('minutes',15))+'min','--until=now','--lines='+str(a.get('limit',100)), '--priority='+a.get('severity','warning'))
        if name == 'network_summary': return {"interfaces":self.run('ip','-j','address','show'),"routes":self.run('ip','-j','route','show'),"dns":self.run('resolvectl','dns'),"listening":self.run('ss','-H','-lntu')}
        if name == 'package_inventory':
            selected=[]; matched=0; scanned=0; record={}; exhausted=True
            offset=a.get('offset',0); limit=a.get('limit',100)
            with open('/var/lib/dpkg/status','r',encoding='utf-8',errors='replace') as stream:
                while True:
                    line=stream.readline(65537);scanned+=len(line)
                    if len(line)>65536 or scanned>33554432: raise Denied('PACKAGE_INVENTORY_LIMIT')
                    if not line or line=='\n':
                        if record.get('Status')=='install ok installed' and (not a.get('name') or a['name'].casefold() in record.get('Package','').casefold()):
                            if matched>=offset:
                                if len(selected)>=limit:exhausted=False;break
                                selected.append({'name':record.get('Package'),'version':record.get('Version'),'architecture':record.get('Architecture'),'source_package':record.get('Source',record.get('Package'))})
                            matched+=1
                        record={}
                        if not line:break
                    elif not line.startswith((' ','\t')) and ':' in line:
                        key,value=line.split(':',1)
                        if key in ('Status','Package','Version','Architecture','Source'):record[key]=value.strip()[:512]
            return {'packages':selected,'next_offset':None if exhausted else offset+len(selected),'truncated':not exhausted,'repository_origin':'not established by installed dpkg metadata'}
        if name == 'hardware_inventory': return {"cpu":self.run('lscpu','-J'),"disks":self.run('lsblk','--json','--output','NAME,TYPE,SIZE,FSTYPE,RO,ROTA,MOUNTPOINTS'),"pci":self.run('lspci'),"usb":self.run('lsusb')}
        if name == 'disk_health':
            if a['device'] not in self.policy.data['disk_devices']: raise Denied('DEVICE_DENIED')
            return self.run('smartctl','--health','--json',a['device'])
        raise Denied('UNKNOWN_TOOL')
