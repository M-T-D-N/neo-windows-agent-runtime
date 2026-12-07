"""Application-issued work grants and durable cross-client dispatch receipts."""
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re

from workspace_storage import atomic_write_json, ensure_no_reparse_components


@dataclass(frozen=True)
class Reservation:
    version: str
    attempt_id: str | None
    urls: list[str]
    account_hash: str
    submit_guard: dict | None = None


@dataclass(frozen=True)
class Grant:
    path: Path
    item_id: str
    kind: str
    site: str
    operation: str
    origins: list
    participant: dict | None = None

    def read_authorization(self):
        ensure_no_reparse_components(self.path)
        evidence = json.loads(self.path.read_text(encoding='utf-8'))
        if self.participant and self.participant not in evidence.get('participants', []):
            raise ValueError('The application did not authorize this task and client')
        return evidence

    @property
    def shared_path(self):
        return self.path.with_name('.neo-' + self.item_id + '.json')

    def read_shared(self):
        path = self.shared_path
        ensure_no_reparse_components(path)
        if not path.exists():
            return {}
        value = json.loads(path.read_text(encoding='utf-8'))
        if (not isinstance(value, dict) or value.get('schema_version') != 1
                or value.get('item') != self.item_id or not value.get('owner')
                or value.get('state') not in ('opening', 'active', 'released', 'pending', 'submitted')):
            raise ValueError('Invalid shared work receipt; preserve the current attempt')
        return value

    def record(self, owner, state, attempt=None):
        # The caller holds the owning application's cross-process byte-range lock.
        value = dict(schema_version=1, item=self.item_id, owner=owner, state=state)
        if attempt:
            value['attempt'] = attempt
        ensure_no_reparse_components(self.shared_path)
        atomic_write_json(self.shared_path, value, backup_count=0)

    def confirms_delivery(self, evidence, item, attempt_id):
        """Only the issuing application can confirm delivery after loss of a reply."""
        if (not item or not attempt_id or item.get('attemptId') != attempt_id
                or item.get('accountHash') != self.account_hash(evidence)):
            return False
        if self.kind == 'publishing_v1':
            site = evidence.get('sites', {}).get(self.site, {})
            receipt = site.get('last_observation') or {}
            # last_attempt is package-wide and can advance when another site
            # finishes. The app keeps the verified observation for each site.
            expected = 'draft_verified' if self.operation == 'draft' else 'published_verified'
            return (receipt.get('attempt_id') == attempt_id
                    and site.get('external') == receipt.get('status') == expected
                    and site.get('verified_version') == receipt.get('input_version') == item.get('version')
                    and receipt.get('account') == site.get('account') and receipt.get('reopened') is True
                    and receipt.get('account_checked') is True and bool(receipt.get('url'))
                    and bool(receipt.get('observation_ref')))
        receipt = evidence.get('receipt') or {}
        return (evidence.get('work_item_id') == receipt.get('work_item_id') == self.item_id
                and receipt.get('attempt_id') == attempt_id
                and receipt.get('outcome') == 'applied' and receipt.get('resource_id')
                and receipt.get('account') == evidence.get('account') and bool(evidence.get('account'))
                and receipt.get('input_version') == item.get('version') and bool(receipt.get('observation_ref')))

    def account_hash(self, evidence):
        source = evidence.get('sites', {}).get(self.site, {}) if self.kind == 'publishing_v1' else evidence
        account = source.get('account')
        if not isinstance(account, str) or not account.strip():
            raise ValueError('The issuing application must identify the destination account')
        return sha256(account.encode('utf-8')).hexdigest()

    def resource_urls(self, evidence):
        if self.kind == 'publishing_v1':
            return evidence.get('sites', {}).get(self.site, {}).get('work_item_urls', [])
        return evidence.get('urls', [])

    def submission_guard(self, evidence, version, attempt_id, selector):
        """Read the final control and DOM checks from the application's reservation."""
        source = evidence['sites'][self.site] if self.kind == 'publishing_v1' else evidence
        guard = source.get('submission_guard') or {}
        if (guard.get('attempt_id'), guard.get('operation'), guard.get('input_version')) != (
                attempt_id, self.operation, version):
            raise ValueError('The application must bind the submit control and input to this exact reservation')
        if (not isinstance(guard.get('url'),str) or selector != guard.get('selector')
                or not isinstance(guard.get('label'),str) or not 1 <= len(guard['label']) <= 256):
            raise ValueError('Use the exact submit control and action label registered by the application')
        account = guard.get('account')
        inputs = guard.get('inputs')
        if not isinstance(account,dict) or account.get('sha256') != self.account_hash(evidence):
            raise ValueError('The submit guard must identify the authorized account')
        if not isinstance(inputs,list) or not 1 <= len(inputs) <= 32:
            raise ValueError('The application must identify the approved submission inputs')
        selectors = set()
        for field in [account, *inputs]:
            if (not isinstance(field,dict) or set(field) != {'selector','source','sha256'}
                    or field['source'] not in ('text','value') or not isinstance(field['selector'],str)
                    or not 1 <= len(field['selector']) <= 1024
                    or not re.fullmatch('[0-9a-f]{64}',str(field['sha256'])) or field['selector'] in selectors):
                raise ValueError('Use distinct, exact account and input checks for the authorized form')
            selectors.add(field['selector'])
        return {k:guard[k] for k in ('url','selector','label','account','inputs')}

    def reservation(self, args, evidence):
        if evidence.get('schema_version') != 1:
            raise ValueError('Unsupported application work ledger')
        if self.kind == 'publishing_v1':
            package = Path(evidence.get('package', '')).resolve(strict=True)
            if sha256(str(package).encode()).hexdigest()[:20] != self.path.stem or evidence.get('package_id') != package.name:
                raise ValueError('Package identity does not match its work ledger')
            site = evidence.get('sites', {}).get(self.site, {})
            version = site.get('posting_version') or site.get('input_version')
            if (not version or site.get('local') != 'ready' or site.get('pending_attempt')
                    or not site.get('account') or site.get('public_url')
                    or (self.operation == 'draft' and site.get('draft_url'))):
                raise ValueError('No ready unresolved-free work for this site and operation')
        else:
            if (evidence.get('work_item_id') != self.item_id or evidence.get('state') != 'ready'
                    or not evidence.get('account') or not evidence.get('input_version')):
                raise ValueError('The application has not authorized this work item')
            version = evidence['input_version']
        allowed_urls = self.resource_urls(evidence)
        if (self.kind == 'intent_v1' or args['action'] != 'open' or allowed_urls) and (
                not isinstance(allowed_urls, list) or not 1 <= len(allowed_urls) <= 64
                or not all(isinstance(x, str) for x in allowed_urls)):
            raise ValueError('The application must register the exact authorized resource URLs')
        attempt = evidence.get('attempt') or {}
        if args['action'] != 'open' and (not isinstance(attempt, dict)
                or not re.fullmatch('[a-f0-9]{32}', str(attempt.get('id','')))
                or (attempt.get('site'),attempt.get('mode'),attempt.get('input_version'),attempt.get('result'))
                != (self.site,self.operation,version,'unknown') or not str(attempt.get('request_ref') or '').strip()):
            raise ValueError('Reserve the exact site, operation and input version in the owning application')
        guard = None
        if args['action'] == 'submit':
            if args['step_id'] != attempt['id']:
                raise ValueError('Submit requires the current application-issued attempt ID')
            guard = self.submission_guard(evidence, version, attempt['id'], args['selector'])
            if guard['url'] not in allowed_urls:
                raise ValueError('The submission must target the exact document authorized by the application')
        return Reservation(version, attempt.get('id'), allowed_urls, self.account_hash(evidence), guard)


def resolve(authorities, task, client, item_id):
    match = re.fullmatch(r'([0-9a-f]{20})\.([a-z0-9_-]{1,32})\.([a-z0-9_-]{1,24})', item_id)
    if not match:
        raise ValueError('Use the application-issued <20-hex key>.<site>.<operation> identity')
    key, site, operation = match.groups()
    issuer = authorities.get(task)
    registered_application = issuer is None
    if registered_application:
        applications = [app for app in authorities.get('applications', [])
                        if app.get('kind') == 'intent_v1' and site in app.get('sites', {})
                        and client in app.get('clients', []) and operation in app.get('operations', [])]
        if len(applications) != 1:
            raise ValueError('The request must identify exactly one registered application')
        issuer = applications[0]
    clients = issuer.get('clients', [issuer.get('client')])
    kind = issuer.get('kind')
    if kind not in ('publishing_v1', 'intent_v1') or not isinstance(clients, list) or client not in clients:
        raise ValueError('No registered application authority for this task and client')
    origins = issuer.get('sites', {}).get(site)
    modes = ('draft', 'publish') if kind == 'publishing_v1' else issuer.get('operations', [])
    if not isinstance(origins, list) or not origins or operation not in modes:
        raise ValueError('Site or operation is outside this grant')
    name = key if kind == 'publishing_v1' else item_id
    path = Path(issuer['data_root']) / (name + '.json')
    ensure_no_reparse_components(path)
    if not path.is_absolute() or not path.is_file():
        raise ValueError('The configured application ledger must exist at its absolute location')
    # A logical operation must map to one journal directory even if its two
    # clients are registered separately. Identical filenames in another
    # application root would otherwise acquire independent dispatch locks.
    peers = [entry for name, entry in authorities.items() if name != 'applications']
    peers.extend(authorities.get('applications', []))
    for peer in peers:
        modes = ('draft', 'publish') if peer.get('kind') == 'publishing_v1' else peer.get('operations', [])
        if site not in peer.get('sites', {}) or operation not in modes:
            continue
        root = Path(peer['data_root'])
        ensure_no_reparse_components(root)
        if (peer.get('kind') != kind or not root.is_absolute()
                or not root.is_dir() or not root.samefile(path.parent)):
            raise ValueError('Conflicting application roots for the same site and operation')
    participant = {'client':client, 'task_id':task} if registered_application else None
    return Grant(path, item_id, kind, site, operation, origins, participant)
