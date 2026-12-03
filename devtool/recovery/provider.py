"""Recovery-scoped GitHub REST transport reusing Devtool's credential resolver.

Remote repository *lifecycle* grants are separate from Devtool's delivery/App
capabilities. This transport never claims a credential is permitted to delete a
repository merely because it can read repository metadata. Only the recovery
engine's approved, durable mutation state authorizes write attempts.
"""
from __future__ import annotations
import json
import os
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

_API = 'https://api.github.com'
_MAX_BODY = 8*1024*1024
_MAX_PAYLOAD = 2*1024*1024
_PATH = re.compile(r'[A-Za-z0-9_.~%/-]{1,512}\Z')
_ALLOWED_ROOTS = frozenset({'repos','user','orgs','installation','app'})
_VERSION = '2022-11-28'

class RecoveryTransportError(RuntimeError):
    """Fail-closed, redacted HTTP transport failure."""

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _endpoint(value: str) -> str:
    """Accept only relative documented API paths, never a URL or another host."""
    if not isinstance(value,str) or len(value)>750 or '\\' in value or any(ord(c)<32 for c in value):
        raise RecoveryTransportError('RECOVERY_API_ENDPOINT_INVALID')
    if value.startswith(('http:','https:','//','/')):
        raise RecoveryTransportError('RECOVERY_API_ABSOLUTE_URL_REFUSED')
    p=urlsplit('/'+value)
    if p.scheme or p.netloc or p.fragment or not p.path.startswith('/'):
        raise RecoveryTransportError('RECOVERY_API_ORIGIN_REFUSED')
    parts=p.path[1:].split('/')
    if parts[0] not in _ALLOWED_ROOTS or any(x in ('','.','..') for x in parts):
        raise RecoveryTransportError('RECOVERY_API_RESOURCE_REFUSED')
    if not _PATH.fullmatch(p.path[1:]):
        raise RecoveryTransportError('RECOVERY_API_PATH_REFUSED')
    if '%' in p.path:
        # GitHub uses percent escapes for branch names and release tag paths.
        from urllib.parse import unquote
        decoded=unquote(p.path)
        if ('//' in decoded or '/./' in decoded or '/../' in decoded or '\\' in decoded):
            raise RecoveryTransportError('RECOVERY_API_ENCODED_TRAVERSAL_REFUSED')
    if p.query and (len(p.query)>250 or not re.fullmatch(r'[A-Za-z0-9_.~%=&+,-]*',p.query)):
        raise RecoveryTransportError('RECOVERY_API_QUERY_REFUSED')
    return p.path + ('?'+p.query if p.query else '')


def _repo_for_endpoint(path: str) -> str:
    """Bind repository operations to an explicit GitHub owner/repository slug."""
    parts = path.split('?', 1)[0].lstrip('/').split('/')
    if len(parts) >= 3 and parts[0] == 'repos' and all(
        re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', component) for component in parts[1:3]
    ):
        return parts[1] + '/' + parts[2]
    return ''


# Do not echo arbitrary endpoints, branch names, query values, validation messages,
# request/response bodies or headers. GitHub can reflect sensitive input in errors.
_VALIDATION_FIELDS = frozenset({'required_status_checks', 'contexts', 'checks', 'app_id',
    'context', 'strict', 'required_pull_request_reviews', 'restrictions', 'enforce_admins',
    'base', 'head', 'name', 'new_name', 'default_branch', 'ref', 'sha', 'enabled',
    'allowed_actions', 'sha_pinning_required', 'required_approving_review_count',
    'users', 'teams', 'apps', 'bypass_pull_request_allowances', 'required_signatures',
    'required_conversation_resolution', 'required_linear_history', 'allow_force_pushes',
    'allow_deletions', 'block_creations', 'lock_branch', 'allow_fork_syncing',
    'dismiss_stale_reviews', 'require_code_owner_reviews', 'require_last_push_approval'})
_VALIDATION_CODES = frozenset({'missing', 'missing_field', 'invalid', 'already_exists',
    'unprocessable', 'custom', 'not_found', 'required', 'too_large'})


def _resource(path: str) -> str:
    parts = path.split('?', 1)[0].strip('/').split('/')
    if len(parts) >= 3 and parts[0] == 'repos':
        tail = parts[3:]
        if tail[:1] == ['branches']:
            if len(tail)==4 and tail[2:]==['protection','required_signatures']:
                return 'repository/branches/<branch>/protection/required_signatures'
            return 'repository/branches/<branch>/' + (tail[2] if len(tail) == 3 and tail[2] in ('protection','rename') else 'metadata')
        if tail[:1] == ['actions']:
            return 'repository/actions/' + (tail[1] if len(tail)>1 and tail[1] in ('permissions','runs','workflows','artifacts','secrets','variables') else 'resource')
        if tail[:1] == ['git']:
            return 'repository/git/refs'
        return 'repository/' + (tail[0] if tail and tail[0] in ('pulls','issues','rulesets','keys','environments','contents','releases') else 'metadata')
    return parts[0] if parts[0] in _ALLOWED_ROOTS else 'resource'


def _validation_diagnostic(body: Any) -> tuple[str, list[str]]:
    """Bounded traversal of known provider error containers, never free text."""
    if not isinstance(body,dict):return 'unavailable',[]
    if 'errors' not in body and 'details' not in body:return 'absent',[]
    pending=[(body.get(k),0) for k in ('errors','details') if k in body]
    details=set(); count=0; saw_structure=False
    while pending and count<64:
        row,depth=pending.pop(0);count+=1
        if depth>3:continue
        if isinstance(row,list):
            pending.extend((x,depth+1) for x in row[:16])
        elif isinstance(row,dict):
            saw_structure=True
            field,code=row.get('field'),row.get('code')
            if isinstance(field,str) and field in _VALIDATION_FIELDS:
                details.add(field+':'+(code if isinstance(code,str) and code in _VALIDATION_CODES else 'rejected'))
            # Only documented error-shaped containers and exact known field
            # names are traversed; no arbitrary message keys are surfaced.
            for k in ('errors','details'):
                if k in row:pending.append((row[k],depth+1))
            for k in sorted(_VALIDATION_FIELDS.intersection(row)):
                value=row[k]
                if isinstance(value,dict):
                    code=value.get('code')
                    if isinstance(code,str) and code in _VALIDATION_CODES:
                        details.add(k+':'+code)
                    pending.append((value,depth+1))
    return ('structured' if details else 'structured-unclassified' if saw_structure else 'unstructured'),sorted(details)


def _request_shape(payload: Any) -> str:
    """Only known schema keys and JSON types; never values, counts or arbitrary keys."""
    if not isinstance(payload,dict):return 'non-object' if payload is not None else 'none'
    def kind(value):
        if value is None:return 'null'
        if type(value) is bool:return 'boolean'
        if type(value) is int:return 'integer'
        if isinstance(value,list):return 'array'
        if isinstance(value,dict):return 'object'
        if isinstance(value,str):return 'string'
        return 'other'
    fields=[]
    for key in sorted(_VALIDATION_FIELDS.intersection(payload)):
        value=payload[key];fields.append(key+':'+kind(value))
        if isinstance(value,dict):
            for subkey in sorted(_VALIDATION_FIELDS.intersection(value)):
                fields.append(key+'.'+subkey+':'+kind(value[subkey]))
    return ','.join(fields[:32]) or 'object-no-known-fields'


def _http_diagnostic(exc: HTTPError, method: str, path: str, payload: Any=None) -> str:
    status = int(exc.code)
    headers=exc.headers or {}
    category = {401:'UNAUTHORIZED',403:'FORBIDDEN_OR_UNVERIFIED',404:'NOT_FOUND_OR_INACCESSIBLE'}.get(status,'HTTP_ERROR')
    result = f'RECOVERY_GITHUB_{category}_{status} method={method} resource={_resource(path)}'
    request_id = headers.get('X-GitHub-Request-Id','')
    if isinstance(request_id,str) and re.fullmatch(r'[0-9A-Fa-f:]{4,100}', request_id):
        result += ' request_id=' + request_id
    if status == 422:
        # The provider may omit the rejected field entirely. Report that
        # honestly and include a bounded type-only projection of known keys.
        shape='unavailable';details=[]
        try:
            raw = exc.read(16385)
            if len(raw)<=16384:
                shape,details=_validation_diagnostic(json.loads(raw))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        result += ' validation_shape='+shape
        if details:result += ' validation=' + ','.join(details[:16])
        if payload is not None:result += ' request_shape='+_request_shape(payload)
        result += ' remediation=review-supported-fields-and-live-resource-before-retry'
    elif status in (401,403):
        rate_limited=status==403 and (headers.get('X-RateLimit-Remaining')=='0' or
                                      bool(re.fullmatch(r'[0-9]{1,8}',str(headers.get('Retry-After','')))))
        if rate_limited:result += ' cause=provider-rate-limit remediation=rate-limited-read-again-after-provider-window'
        else:result += ' remediation=verify-scoped-credential-and-admin-permission'
    elif status == 429:
        result += ' remediation=rate-limited-read-again-after-provider-window'
    if method != 'GET' and (status >= 500 or status in (408,429) or 300 <= status < 400):
        result += ' mutation_outcome=uncertain-reconcile-before-retry'
    return result


def _call(path: str, *, method: str, token: str | None, payload: Any,
          missing_ok: bool, opener: Any) -> Any:
    body=None if payload is None else json.dumps(payload, separators=(',',':')).encode('utf-8')
    if body is not None and len(body)>_MAX_PAYLOAD:
        raise RecoveryTransportError('RECOVERY_API_PAYLOAD_OVERSIZE')
    headers={'Accept':'application/vnd.github+json',
             'X-GitHub-Api-Version':_VERSION,'User-Agent':'devtool-recovery-native/2'}
    if token:headers['Authorization']='Bearer '+token
    if body is not None:headers['Content-Type']='application/json'
    req=Request(_API+path, data=body, headers=headers,method=method)
    try:
        with opener.open(req, timeout=30) as response:
            status=response.status
            if status not in ((200,201,202,204) if method!='GET' else (200,)):
                raise RecoveryTransportError('RECOVERY_GITHUB_HTTP_STATUS_UNEXPECTED')
            data=response.read(_MAX_BODY+1)
    except HTTPError as exc:
        if exc.code==404 and missing_ok and method=='GET':return None
        raise RecoveryTransportError(_http_diagnostic(exc, method, path, payload)) from None
    except (URLError,TimeoutError,OSError):
        raise RecoveryTransportError('RECOVERY_GITHUB_UNAVAILABLE_OUTCOME_UNCERTAIN method='+method+' resource='+_resource(path)) from None
    if len(data)>_MAX_BODY:raise RecoveryTransportError('RECOVERY_GITHUB_BODY_OVERSIZE')
    if not data:return {}
    try:return json.loads(data)
    except (UnicodeError,ValueError):
        raise RecoveryTransportError('RECOVERY_GITHUB_INVALID_JSON') from None


def request_json(endpoint: str, *, method: str='GET', payload: Any=None,
                 missing_ok: bool=False, opener: Any=None) -> Any:
    path=_endpoint(endpoint)
    if method not in ('GET','POST','PUT','PATCH','DELETE'):
        raise RecoveryTransportError('RECOVERY_API_METHOD_REFUSED')
    if method=='GET' and payload is not None:
        raise RecoveryTransportError('RECOVERY_API_GET_PAYLOAD_REFUSED')
    if method!='GET' and missing_ok:
        raise RecoveryTransportError('RECOVERY_API_WRITE_MISSING_OK_REFUSED')
    repo=_repo_for_endpoint(path)
    http=opener if opener is not None else build_opener(_NoRedirect())
    if method=='GET':
        # Resolve from Devtool's read provider, bound to the exact target repo.
        from ..github_actions import resolve_token, GitHubActionsError
        try:
            token, _identity=resolve_token('auto', repository=repo,
                                           capability='repository_read')
        except GitHubActionsError:
            raise RecoveryTransportError('RECOVERY_READ_CREDENTIAL_REFUSED') from None
    else:
        # An ordinary delivery/App read credential must never implicitly gain
        # repository administration authority. This explicit source is separate
        # from GH_TOKEN and is never recorded or sent in command arguments.
        if not repo:
            raise RecoveryTransportError('RECOVERY_WRITE_REPOSITORY_SCOPE_REQUIRED')
        token=os.environ.get('DEVTOOL_RECOVERY_ADMIN_TOKEN','').strip()
        if not token or any(ord(c)<=32 or ord(c)==127 for c in token):
            raise RecoveryTransportError('RECOVERY_ADMIN_CREDENTIAL_REQUIRED')
        # Re-query effective repository administrator access with this SAME
        # credential before EACH write. No mutation is attempted if the proof
        # fails, is incomplete, or targets a different repo.
        proof=_call('/repos/'+repo, method='GET',token=token,payload=None,
                    missing_ok=False,opener=http)
        if not isinstance(proof,dict) or not isinstance(proof.get('permissions'),dict) or proof['permissions'].get('admin') is not True:
            raise RecoveryTransportError('RECOVERY_ADMIN_PERMISSION_UNVERIFIED')
    attempts=3 if method=='GET' and re.fullmatch(r'/repos/[^/]+/[^/]+/actions/runs/\d+/attempts/\d+/jobs(?:\?.*)?',path) else 1
    for n in range(attempts):
        try:
            return _call(path,method=method,token=token,payload=payload,
                         missing_ok=missing_ok,opener=http)
        except RecoveryTransportError as exc:
            if n+1>=attempts or not re.match(r'RECOVERY_GITHUB_(?:UNAVAILABLE_OUTCOME_UNCERTAIN|HTTP_ERROR_50[234])\b',str(exc)):
                raise
            time.sleep(2**n)
