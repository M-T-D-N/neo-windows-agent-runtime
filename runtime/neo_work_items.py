"""Independent operations on newly issued native tabs in the same real conversation."""
from copy import deepcopy
from pathlib import PureWindowsPath
import re
from urllib.parse import unquote, urlsplit

from neo_tab_identity import credential_bearing_url
from neo_operation_boundary import OperationBoundary
from neo_work_authority import resolve

TOOL_NAME = 'workspace_work_item'
NATIVE_TOOL = 'workspace_bound_page_v2'
PRIVATE_TOOLS = frozenset((NATIVE_TOOL, 'workspace_bound_page_v1'))
KEY = re.compile(r'[a-z0-9][a-z0-9._-]{0,95}\Z')
NOTE_ID = re.compile(r'(?:^|/)(n[0-9a-f]{8,})(?=/|$)')
IDENTITY = ('targetId', 'tabId', 'groupId', 'serverGeneration', 'session', 'owner', 'epoch')
TEXT = {'type': 'string', 'minLength': 1}
ACTIONS = ('open', 'status', 'navigate', 'fill', 'upload', 'submit', 'close')


class NativeRejected(ValueError):
    """The qualified native capability explicitly confirmed zero mutation."""


class NativePartial(ValueError):
    def __init__(self, evidence):
        super().__init__('Native action outcome uncertain; inspect the work item receipt before any recovery')
        self.evidence = evidence
TOOL = {'name': TOOL_NAME, 'description': (
    'For independently authorized new work in this same conversation. Use the application-issued <key>.<site>.<operation> as work_item_id. '
    'Open revalidates its issued tab, or creates a fresh background tab in the existing window. Other work retains its tabs. Site mutations require '
    'fresh inventory and a unique step_id. Use submit with the reserved application attempt ID for a final save or publish. '
    'After an unknown outcome inspect the actual receipt; never repeat it under a new ID. '
    'Use snapshot/read on the returned page and close only through this tool.'),
    'inputSchema': {'type': 'object', 'additionalProperties': False,
        'properties': {'action': {'type': 'string', 'enum': list(ACTIONS)}, 'task_id': TEXT,
            'work_item_id': TEXT, 'step_id': TEXT, 'inventory_receipt': TEXT,
            'origins': {'type':'array','items':TEXT,'minItems':1,'maxItems':8,'uniqueItems':True},
            'url': TEXT, 'selector': TEXT, 'value': {'type':'string'},
            'files': {'type':'array','items':TEXT,'minItems':1}},
        'required': ['action', 'task_id', 'work_item_id']}}


def native_available(catalog):
    for tool in catalog['catalog']['tools']:
        if tool.get('name') == NATIVE_TOOL:
            fields = tool.get('inputSchema', {}).get('properties', {})
            actions = fields.get('action', {}).get('enum', [])
            return {'submission','submitGuard'}.issubset(fields) and set(('open','bind','navigate','click','fill','upload','close')).issubset(actions)
    return False


def site_location(url):
    if not isinstance(url, str) or not url or len(url) > 4096 or any(
            ord(c) <= 32 or c == '\\' for c in url) or credential_bearing_url(url):
        raise ValueError('A credential-free HTTPS location is required')
    parts = urlsplit(url)
    if parts.scheme != 'https' or not parts.hostname or parts.username or parts.password:
        raise ValueError('A credential-free HTTPS location is required')
    # The browser canonicalizes default ports, escaped paths and dot segments.
    # Accept only unambiguous addresses for an independent writing scope.
    if parts.port == 0 or not parts.hostname.isascii() or '%' in parts.netloc:
        raise ValueError('Use a canonical HTTPS origin')
    path = unquote(parts.path or '/', errors='strict')
    if any(piece in ('.', '..') for piece in path.split('/')) or '\\' in path or '%' in path:
        raise ValueError('Use a canonical resource path')
    host = parts.hostname.lower()
    if ':' in host:
        host = '[' + host + ']'
    port = '' if parts.port in (None,443) else f':{parts.port}'
    return 'https://' + host + port, path.rstrip('/') or '/'


def validate(args):
    action = args.get('action')
    common = {'action', 'task_id', 'work_item_id'}
    fields = {'status': set(), 'open': {'origins'}, 'navigate': {'url'}, 'fill': {'selector','value'},
              'submit': {'selector'}, 'upload': {'selector','files'}, 'close': set()}
    required = common | fields.get(action, set())
    if action not in fields or set(args) - {'inventory_receipt'} != (
            required if action == 'status' else required | {'step_id'}):
        raise ValueError('Use the exact fields for the requested work item action')
    for key in ('work_item_id',) if action == 'status' else ('work_item_id','step_id'):
        if not isinstance(args[key], str) or not KEY.fullmatch(args[key]):
            raise ValueError('Use a stable lowercase package/site identifier and step identifier')
    if action == 'open':
        origins = args['origins']
        if not isinstance(origins, list) or not 1 <= len(origins) <= 8 or any(
                site_location(origin) != (origin, '/') for origin in origins) or len(set(origins)) != len(origins):
            raise ValueError('List one to eight distinct exact HTTPS origins')
    if action == 'navigate':
        site_location(args['url'])
    if 'selector' in args and (not isinstance(args['selector'], str) or not 1 <= len(args['selector']) <= 1024):
        raise ValueError('A specific native element selector is required')
    if action == 'fill' and not isinstance(args['value'], str):
        raise ValueError('Fill requires a string')
    if action == 'upload' and (not isinstance(args['files'], list) or not 1 <= len(args['files']) <= 32
            or not all(isinstance(f, str) and PureWindowsPath(f).is_absolute() for f in args['files'])):
        raise ValueError('Upload requires absolute paths to the approved files')


def protected_scope(record, info, item_id):
    own = record.get('work_items', {}).get(item_id, {}).get('binding') or {}
    old = [*record.get('pages', []), *record.get('prior_bindings', [])]
    old.extend(p for p in record.get('used_tabs', []) if not own or (
        p.get('targetId'),p.get('tabId')) != (own['targetId'],own['tabId']))
    for key, _ in record.get('retained', []):
        if not own or (key[0],key[1]) != (own['session'],own['targetId']):
            old.append({'targetId': key[1], 'url': key[2]})
    for key, item in record.get('work_items', {}).items():
        if key != item_id and item.get('binding') and item.get('state') != 'closed':
            old.append(item['binding'])
    others = [p for p in info['pages'] if p.get('targetId') != own.get('targetId')]
    return old, [*old, *others]


def check_resource(url, origins, protected):
    if url == 'about:blank':
        return
    location = site_location(url)
    if location[0] not in origins:
        raise ValueError('The target has left the authorized work item origins')
    for page in protected:
        address = page.get('url') or ''
        if not address.startswith('https:'):
            continue
        try:
            other = site_location(address)
        except ValueError:
            # An ambiguous URL on a permitted host cannot establish separation.
            if urlsplit(address).hostname == urlsplit(url).hostname:
                raise ValueError('Unverified protected resource on the requested origin')
            continue
        if other == location or same_note_document(location, other):
            raise ValueError('This resource is already recorded or open on another target')


def same_note_document(first, second):
    # The note editor and reader use different origins and paths for one note.
    origins = {'https://note.com', 'https://editor.note.com'}
    if first[0] not in origins or second[0] not in origins:
        return False
    return not set(NOTE_ID.findall(first[1])).isdisjoint(NOTE_ID.findall(second[1]))


def public_status(item_id, item):
    result = {'workItemId': item_id, 'state': item['state']}
    if 'binding' in item:
        result.update(page=item['binding']['page'], targetId=item['binding']['targetId'],
                      groupId=item['binding']['groupId'])
    if 'pending' in item:
        result['pending'] = item['pending']
    if 'submitted' in item:
        result['submittedAttempt'] = item['submitted']
    if 'recoveryEvidence' in item:
        result['recoveryEvidence'] = item['recoveryEvidence']
    return result


def pending_items(record):
    return [public_status(key,item) for key,item in record.get('work_items',{}).items()
            if item.get('state') not in ('closed','not_opened')]


def guard_ordinary_write(record, name, args, inventory, *, native_script_guard=False):
    """Keep untracked browser writes off pages managed by the application ledger."""
    bindings = [item['binding'] for item in record.get('work_items', {}).values()
                if item.get('binding') and item.get('state') != 'closed']
    if not bindings:
        return
    targets = {b['targetId'] for b in bindings}
    tab_ids = {b['tabId'] for b in bindings}
    pages = {b['page'] for b in bindings}
    groups = {b['groupId'] for b in bindings}
    windows = set()
    for page in inventory.get('pages', []):
        if page.get('targetId') in targets or page.get('tabId') in tab_ids:
            pages.add(page.get('pageId'))
            windows.add(page.get('windowId'))
    pages.discard(None)
    if (args.get('page') in pages or args.get('pageId') in pages
            or (name == 'tab_groups' and (args.get('groupId') in groups or pages.intersection(args.get('pages') or [])))
            or (name == 'run' and not native_script_guard)
            or (name == 'windows' and args.get('action') == 'close'
                                 and (None in windows or not windows or args.get('windowId') in windows))):
        raise ValueError('This operation could change a managed work page; use workspace_work_item for it')


def checked_binding(value, session):
    b = value.get('binding')
    if (value.get('capability') != NATIVE_TOOL or not isinstance(b, dict)
            or not all(isinstance(b.get(k), str) and b[k] for k in
                       ('targetId','groupId','serverGeneration','owner','session','url'))
            or any(type(b.get(k)) is not int or b[k] < 0 for k in ('epoch','tabId','page'))
            or b['session'] != session):
        raise ValueError('The native server did not certify this physical target')
    return {k:b[k] for k in (*IDENTITY, 'page', 'url')}


async def execute(bridge, args):
    validate(args)
    state = bridge.task_state
    if not state or not state.task_id or args['task_id'] != state.task_id:
        raise ValueError('Bind this actual conversation before using an independent work item')
    action, item_id = args['action'], args['work_item_id']
    record = state.bind(state.task_id, refresh_scope=True)
    items = deepcopy(record.get('work_items', {}))
    item = items.get(item_id)
    if action == 'status' and item and item.get('state') != 'closed':
        return public_status(item_id, item)
    if not native_available(bridge.catalog):
        if action == 'status':
            return public_status(item_id, item or {'state':'absent'})
        raise ValueError('The configured server does not advertise the bound work item protocol; no dispatch')
    grant = resolve(bridge.work_item_authorities, state.task_id, state.root.name, item_id)
    owner = state.root.name + '/' + state.task_id
    lock = OperationBoundary(grant.path.with_name('.'+grant.path.stem+'.operation.lock'), exclusive=True, timeout=5)
    async with lock:
        evidence = grant.read_authorization()
        shared = grant.read_shared()
        if action == 'status':
            if item:
                return dict(public_status(item_id, item), sharedState=shared.get('state', 'absent'))
            return {'workItemId':item_id, 'state': shared.get('state', 'absent')}
        if shared and shared['owner'] != owner and shared['state'] != 'released':
            raise ValueError('This work item is already active, pending or submitted in another conversation; no dispatch')
        close_urls = None
        if action == 'close':
            # A native click acknowledgement proves dispatch. The service
            # receipt establishes that the submit tab is safe to release.
            if shared.get('state') in ('submitted', 'pending'):
                attempt = shared.get('attempt')
                if not grant.confirms_delivery(evidence, item, attempt):
                    raise ValueError('Submission outcome unknown; preserve the tab for verification')
                close_urls = grant.resource_urls(evidence)
            if shared.get('state') == 'pending':
                pending = item.get('pending')
                if pending and pending != {'action':'submit', 'stepId':attempt}:
                    raise ValueError('A separate pending operation still requires verification')
                item.pop('pending', None)
                item['submitted'] = attempt
                if attempt not in item['steps']:
                    item['steps'].append(attempt)
                state.store_work_items(items)
                grant.record(owner,'submitted',attempt)
                shared['state'] = 'submitted'
            reservation = None
        else:
            if action == 'open' and set(args['origins']) != set(grant.origins):
                raise ValueError('The origins must match the registered application')
            if shared.get('state') in ('submitted','pending') and not (action == 'open' and item):
                raise ValueError('Submission already recorded or outcome unknown; no replay')
            reservation = grant.reservation(args,evidence)
            if item and item.get('state') != 'not_opened' and (item.get('version') != reservation.version
                    or item.get('accountHash') != reservation.account_hash or
                    (action != 'open' and item.get('attemptId',reservation.attempt_id) != reservation.attempt_id)):
                raise ValueError('The input version or reserved attempt changed; preserve the work item')
            if shared.get('state') in ('active', 'opening') and not item:
                raise ValueError('Existing shared claim has no matching local binding; preserve it')
        return await execute_site(bridge,args,record,items,item,reservation,grant,owner,shared,close_urls)


async def live_binding(bridge, session, b, info, old):
    aliases = [p for p in info['pages'] if p.get('targetId') == b['targetId'] or p.get('tabId') == b['tabId']]
    if not aliases or any(p.get('targetId') != b['targetId'] or p.get('tabId') != b['tabId']
            or p.get('groupId') != b['groupId'] or p.get('ownership') != 'mine' for p in aliases):
        raise ValueError('Work item physical identity or ownership changed')
    if any(p.get('targetId') == b['targetId'] or p.get('tabId') == b['tabId'] for p in old):
        raise ValueError('Work item overlaps a protected previous binding')
    urls = {p.get('url') for p in aliases}
    if len(urls) != 1 or not all(isinstance(url,str) for url in urls):
        raise ValueError('Work item aliases disagree on their current resource')
    current = urls.pop()
    expected = {k:b[k] for k in ('targetId', 'tabId', 'groupId')}
    observed = checked_binding(await bridge.work_item_rpc(
        {'action':'bind','page':b['page'],'expected':dict(expected,url=current)},session),session)
    if any(b[k] != observed[k] for k in IDENTITY):
        raise ValueError('The work item binding expired; preserve both work items')
    return observed


async def execute_site(bridge, args, record, items, item, reservation, grant, owner, shared, close_urls):
    state = bridge.task_state
    action, item_id = args['action'], args['work_item_id']
    if (not bridge.tool_session or bridge.work_item_inventory_session != bridge.tool_session
            or bridge.reset_pending or bridge.reset_requires_inventory):
        raise ValueError('Select fresh current inventory before opening a work item')
    if (bridge.endpoint_epoch or record.get('retirement_id') or record.get('browser_reset_id')) and (
            not bridge.inventory_receipt or args.get('inventory_receipt') != bridge.inventory_receipt):
        raise ValueError('Echo the latest inventory receipt from this connection')
    if action == 'open' and item is not None:
        if set(item['origins']) != set(args['origins']):
            raise ValueError('The existing item has a different authorized origin set')
        released = item['state'] == 'closed' and shared.get('state') == 'released' and not item.get('submitted')
        if item['state'] != 'not_opened' and not released:
            if item['state'] == 'active' and 'pending' not in item:
                session = bridge.tool_session
                info = await bridge.inventory()
                if session != bridge.tool_session:
                    raise ValueError('Session changed; refresh inventory')
                old, _ = protected_scope(record, info, item_id)
                await live_binding(bridge, session, item['binding'], info, old)
            return public_status(item_id, item)
    if action != 'open' and (not item or item.get('state') != 'active' or 'pending' in item):
        raise ValueError('The item is absent, closed, or has an unresolved operation; inspect its status')
    step = args['step_id']
    if item and step in item['steps']:
        raise ValueError('This step was already recorded; inspect its result instead of replaying it')
    if item and item.get('submitted') and action != 'close':
        raise ValueError('The final submission was dispatched; verify the application receipt before further work')
    session = bridge.tool_session
    info = await bridge.inventory()
    if session != bridge.tool_session:
        raise ValueError('The native session changed during inventory. Issue a fresh request')
    old, protected = protected_scope(record, info, item_id)
    if action == 'open':
        # Any concurrent or unknown existing work stays in its original group.
        # The server repeats placement checks under its group lock at creation.
        group_ids = {p['groupId'] for p in protected if p.get('groupId')}
        group_ids.update(g.get('id') or g.get('groupId') for g in info['groups'])
        if not all(isinstance(g,str) and g for g in group_ids):
            raise ValueError('The live group inventory lacks exact identifiers')
        target_ids = {p['targetId'] for p in protected if p.get('targetId')}
        target_ids.update(info['targets'])
        native_args = {'action':'open', 'protectedGroupIds':sorted(group_ids),
                       'protectedTargetIds':sorted(target_ids)}
        if item is None or item['state'] in ('not_opened','closed'):
            steps = list(item.get('steps', [])) if item else []
            closed = list(item.get('closedBindings', [])) if item else []
            if item and item.get('state') == 'closed' and item.get('binding'):
                closed.append(item['binding'])
            item = items[item_id] = {'state':'opening','origins':args['origins'], 'steps':steps,'closedBindings':closed,
                                     'version':reservation.version, 'accountHash':reservation.account_hash}
        item['state'] = 'opening'
    else:
        b = item['binding']
        observed = await live_binding(bridge, session, b, info, old)
        current_url = observed['url']
        check_resource(current_url, item['origins'], protected)
        if close_urls is not None and (not isinstance(close_urls, list) or current_url not in close_urls):
            raise ValueError('The submitted tab has left the registered document URLs; preserve the page')
        if action == 'navigate':
            check_resource(args['url'], item['origins'], protected)
        elif action != 'close' and current_url == 'about:blank':
            raise ValueError('Select and verify an approved site before writing')
        if reservation:
            urls = reservation.urls
            if any(site_location(url)[0] not in item['origins'] for url in urls):
                raise ValueError('Application resource URL outside authorized origins')
            if (args['url'] if action == 'navigate' else current_url) not in urls:
                raise ValueError('This URL is not the exact resource registered by the application')
            if any(p.get('url') in urls for p in protected):
                raise ValueError('The application resource is protected on another target')
        native_args = {'action':'click' if action == 'submit' else action, 'binding':observed}
        if action == 'submit':
            if current_url != reservation.submit_guard['url']:
                raise ValueError('The issued tab is displaying a different document than the reserved submission')
            native_args['submission'] = True
            native_args['submitGuard'] = reservation.submit_guard
        for key in ('url','selector','value','files'):
            if key in args:
                native_args[key] = args[key]
    item['pending'] = {'action':action, 'stepId':step}
    if reservation and action != 'open':
        item['attemptId'] = reservation.attempt_id
    bridge.cleanup_empty_session = bridge.cleanup_closed_session = None
    state.mark_execution(bridge.execution_id)
    state.store_work_items(items)
    # From this point a dropped response, cancellation or invalid native proof
    # leaves a durable uncertain step. Neither the bridge nor reconnect retries.
    if action in ('open', 'submit'):
        grant.record(owner, 'opening' if action == 'open' else 'pending', step if action == 'submit' else None)
    try:
        outcome = await bridge.work_item_rpc(native_args, session)
    except NativeRejected:
        if action in ('open', 'submit'):
            grant.record(owner, 'released' if action == 'open' else 'active')
        if action == 'open':
            item['state'] = 'not_opened'
        del item['pending']
        item['steps'].append(step)
        state.store_work_items(items)
        raise
    except NativePartial as error:
        item['recoveryEvidence'] = error.evidence
        state.store_work_items(items)
        raise
    if action == 'open':
        binding = checked_binding(outcome, session)
        reused_group = binding['groupId'] in native_args['protectedGroupIds']
        if (outcome.get('issuedFreshBlank') is not True or binding['url'] != 'about:blank'
                or binding['tabId'] in {p.get('tabId') for p in protected}
                or binding['targetId'] in native_args['protectedTargetIds']
                or (reused_group and outcome.get('reusedOwnerGroup') is not True)):
            raise ValueError('Native create failed to certify the issued physical tab and its placement')
        item.update(state='active', binding=binding)
    else:
        if outcome.get('capability') != NATIVE_TOOL or outcome.get('applied') is not True:
            raise ValueError('Native outcome unverified; preserve the pending step')
        if action == 'close':
            final = await bridge.inventory()
            if session != bridge.tool_session or b['targetId'] in final['targets'] or any(
                    p.get('tabId') == b['tabId'] for p in final['pages']):
                raise ValueError('Physical closure was not verified; preserve the pending step')
            item['state'] = 'closed'
        if action == 'submit':
            item['submitted'] = step
    item['steps'].append(step)
    del item['pending']
    state.store_work_items(items)
    if action == 'open':
        grant.record(owner, 'active')
    elif action == 'submit':
        grant.record(owner, 'submitted', step)
    elif action == 'close' and shared.get('state') != 'submitted':
        grant.record(owner, 'released')
    return public_status(item_id, item)
