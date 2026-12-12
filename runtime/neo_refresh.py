"""Idle, compatible stdio updates. The trust boundary is the local deployment.

Only source files in this installed runtime are eligible. The release pins
their combined digest in bridge-build.json. No RPC accepts code or a pathname.
Changes to the schema, launch plan, storage or transport require a host reload.
"""
import hashlib
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
from pathlib import Path

HOT = ('neo_protocol.py','neo_observation.py','neo_mcp_bridge.py')
FIXED = ('neo_refresh.py','neo_work_items.py','neo_work_authority.py','neo_tab_identity.py',
         'neo_task_state.py','neo_cleanup.py','neo_transport.py','neo_operation_boundary.py',
         'neo_endpoint_identity.py','official-tools.json','process_environment.py')
ABI = 1


def sources(root):
    result = {}
    for name in HOT + FIXED:
        path = root/name
        if name in ('neo_endpoint_identity.py','process_environment.py') and not path.exists():
            continue
        if path.is_symlink() or path.resolve(strict=True).parent != root:
            raise ValueError("Unexpected bridge source location")
        result[name] = path.read_bytes().replace(b'\r\n',b'\n')
    return result


def digest(files, names=HOT+FIXED):
    h=hashlib.sha256()
    for name in names:
        if name in files:
            h.update(name.encode('ascii')+b'\0'+hashlib.sha256(files[name]).digest())
    return h.hexdigest()


def manifest(root):
    return {'abi':ABI, 'build':digest(sources(Path(root).resolve()))}


class _VerifiedSource(SourceFileLoader):
    """Compile the checked bytes, never a stale .pyc or a second disk read."""
    def __init__(self, path, data):
        super().__init__(path.stem, str(path))
        self.data=data

    def get_code(self, fullname):
        return self.source_to_code(self.data, self.path)


def module(path,data):
    loader=_VerifiedSource(path,data)
    candidate=module_from_spec(spec_from_loader(path.stem,loader))
    loader.exec_module(candidate)
    return candidate


class Refresh:
    def __init__(self,root,plan_path,build):
        self.root=Path(root).resolve()
        self.plan_path=Path(plan_path)
        self.original_plan=self.plan_path.read_bytes()
        self.fixed=digest(sources(self.root),FIXED)
        self.build=build
        self.status='current'

    def consider(self,bridge,message,pending):
        params=message.get('params') or {}
        args=(params.get('arguments') or {}) if isinstance(params,dict) else {}
        if (message.get('method')!='tools/call' or not isinstance(params,dict) or not isinstance(args,dict)
            or not ((params.get('name')=='tabs' and args=={'action':'list'})
                    or (params.get('name')=='runtime_status' and not args)
                    or (params.get('name')=='workspace_cleanup' and args.get('action')=='begin'))):
            return False
        if (any(not task.done() for task in pending) or bridge.active_tools or bridge.tool_lock.locked()
                or bridge.lock.locked() or not bridge.initialize):
            return False
        record = (bridge.task_state.record or {}) if bridge.task_state else {}
        if (record.get('navigation_attempt') or any(item.get('pending') for item in
                (record.get('work_items') or {}).values())):
            self.status='pending_work'
            return False
        try:
            marker_path=self.root/'bridge-build.json'
            if not marker_path.is_file():
                self.status='manifest_unavailable'
                return False
            marker=json.loads(marker_path.read_bytes())
            if marker=={'abi':ABI,'build':self.build}:
                return False
            checked=sources(self.root)
            build=digest(checked)
            if (marker!={'abi':ABI,'build':build}
                    or digest(checked,FIXED)!=self.fixed or self.plan_path.read_bytes()!=self.original_plan):
                self.status='restart_required'
                return False
            # These modules have no import-time browser, transport or state work.
            # Keep their namespace private to this connection. Nothing is reloaded
            # in sys.modules and the previous implementation stays alive on failure.
            policy,observations,candidate=[module(self.root/name,checked[name]) for name in HOT]
            if candidate.LOADED_BUILD!=build or candidate.BRIDGE_ABI!=ABI:
                raise ValueError("Incompatible bridge")
            candidate.neo_protocol=policy
            candidate.neo_observation=observations
            candidate.Bridge.receipt_matches=staticmethod(policy.receipt_matches)
            if not policy.receipt_matches('test','test') or policy.receipt_matches('test',None):
                raise ValueError("Receipt self-test")
            if (self.plan_path.read_bytes()!=self.original_plan or manifest(self.root)!=marker or
                    json.loads(marker_path.read_bytes())!=marker):
                raise ValueError("Deployment changed during refresh")
            bridge.__class__=candidate.Bridge
        except Exception:
            self.status='verification_failed'
            return False
        self.build=build
        self.status='updated'
        bridge.endpoint_epoch+=1
        bridge.reset_requires_inventory=True
        bridge.inventory_receipt=bridge.work_item_inventory_session=None
        bridge.task_prepared=False
        return True
