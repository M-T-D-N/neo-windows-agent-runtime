"""Connection-local Neo protocol helpers. No persistent credentials or page data."""
from __future__ import annotations

from bisect import bisect_left, insort
from collections import Counter, deque
import hashlib
import re
import unicodedata

VERSION = "0.1.22"
STATUS = "runtime_status"
STATUS_SCHEMA = {
    "name":STATUS,
    "description":"Read this individual bridge's code identity and recent transport outcomes locally. Does not start Neo, prove browser readiness, or replay work.",
    "inputSchema":{"type":"object","properties":{},"additionalProperties":False},
    "annotations":{"readOnlyHint":True}
}
_UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}')


def receipt_matches(expected, supplied):
    """Only the exact current capability or the historical sentence terminator."""
    return bool(isinstance(expected, str) and expected and isinstance(supplied, str)
                and (supplied == expected or (supplied == expected + '.' and _UUID.fullmatch(expected))))


def session_label(raw):
    """The pinned Rust normalizer only preserves three ASCII words, 32 bytes."""
    if not isinstance(raw,str) or not 1 <= len(raw) <= 64:
        raise ValueError("name must be a string with 1 to 64 characters")
    text = unicodedata.normalize('NFC', raw)
    if any(unicodedata.category(ch) in ('Cc','Cf','Cs') for ch in text) or not any(ch.isalnum() for ch in text):
        raise ValueError("name must contain a usable session name")
    if text.isascii():
        return raw
    # This is a display label only, never an owner ID or a resource locator.
    return 'task-' + hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]


def classify(result):
    """A transport result is not evidence of business success or safe cleanup."""
    if not isinstance(result,dict):
        return 'unverified'
    data = result.get('structuredContent')
    data = data if isinstance(data,dict) else {}
    if result.get('isError'):
        contents = result.get('content') or []
        first = contents[0] if isinstance(contents,list) and contents else {}
        text = str(first.get('text',''))[:160] if isinstance(first,dict) else ''
        if 'inventory receipt from this connection' in str(data.get('diagnostic','')):
            return 'receipt_required'
        if text.startswith('OUTCOME_UNKNOWN') or data.get('workItemStatusRequired'):
            return 'unknown'
        if text.startswith('NEO_INVENTORY_RECEIPT_REQUIRED'):
            return 'receipt_required'
        if text.startswith('NEO_RECONNECT_INITIALIZED'):
            return 'not_executed'
        return 'failed'
    if data.get('cleanupVerified') is False or data.get('cleanupStatus')=='unverified':
        return 'unverified'
    if data.get('decision')=='block' or data.get('systemMessage'):
        reason = str(data.get('reason') or data.get('systemMessage',''))
        if 'requires inventory_receipt' in reason:
            return 'receipt_required'
        if reason.startswith(('ReadTimeout:', 'TimeoutError:')):
            return 'timeout'
        if any(data.get(k) for k in ('pendingPageIds','pendingUsedTargetIds','pendingReconciliationGroups',
                                     'reviewPageIds','pendingWorkItems')):
            return 'protected'
        return 'blocked'
    if data.get('cleanupStatus') == 'deferred' or data.get('deferredUsedPages'):
        return 'deferred'
    if data.get('requestedActionExecuted') is False:
        return 'not_executed'
    if data.get('ok') is False:
        return 'failed'
    if data.get('matched') is False or (isinstance(data.get('value'),dict) and data['value'].get('matched') is False):
        return 'condition_unmet'
    return 'answered'


class Metrics:
    """Exact rolling distribution for a bounded number of requests per connection."""
    def __init__(self, limit=1024):
        self.window = deque(maxlen=limit)
        self.times = []
        self.counts = Counter()

    def observe(self, status, elapsed):
        if len(self.window)==self.window.maxlen:
            old, value = self.window.popleft()
            self.times.pop(bisect_left(self.times,value))
            self.counts[old]-=1
            if not self.counts[old]:
                del self.counts[old]
        value = max(0, round(elapsed*1000))
        self.window.append((status,value))
        insort(self.times,value)
        self.counts[status]+=1

    def report(self):
        n=len(self.times)
        return {'observations':n, 'outcomes':dict(self.counts), 'limit':self.window.maxlen,
                'p50Ms':self.times[(n-1)//2] if n else None,
                'p95Ms':self.times[(19*n-1)//20] if n else None}
