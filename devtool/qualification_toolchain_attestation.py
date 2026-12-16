"""Optional signature verification against an explicitly pinned graph review.

The caller's exact review pin is the trust anchor; no authority database,
network trust discovery or external provenance claim is implied.
"""
import hashlib
from . import qualification_effective_inputs as e

SCHEMA = 'devtool.native-toolchain-attestation.v1'

def model(review):
    att = review.get('attestation')
    if att is None:
        e.need('attestation' not in review, 'TOOLCHAIN_ATTESTATION_SCHEMA')
        return None
    e.need(type(att) is dict and set(att) == {'authority', 'public_key', 'signature', 'compiler', 'source_sha256', 'recipe_sha256'},
           'TOOLCHAIN_ATTESTATION_SCHEMA')
    for field, length in [('public_key',64), ('signature',128), ('source_sha256',64), ('recipe_sha256',64)]:
        raw = att[field]
        e.need(type(raw) is str and len(raw) == length and all(c in '0123456789abcdef' for c in raw), 'TOOLCHAIN_ATTESTATION_ENCODING')
    e.need(type(att['authority']) is str and e.ID.fullmatch(att['authority']) and
           type(att['compiler']) is str and att['compiler'] in review['toolchain'] and
           review['toolchain'][att['compiler']]['mode'] == '100755', 'TOOLCHAIN_ATTESTATION_COMPILER')
    return att


def statement(review, repository_id):
    att = model(review)
    e.need(att is not None, 'TOOLCHAIN_ATTESTATION_REQUIRED')
    return {'schema': SCHEMA, 'repository_id': repository_id,
            'execution': {k:v for k,v in review.items() if k != 'attestation'},
            'claims': {k:v for k,v in att.items() if k != 'signature'}}


def verify(review, repository_id):
    att = model(review)
    if att is None:
        return None
    e.need(type(repository_id) is int and repository_id > 0, 'TOOLCHAIN_ATTESTATION_REPOSITORY')
    key = bytes.fromhex(att['public_key'])
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.exceptions import InvalidSignature
    except ImportError as exc:
        raise e.InputRefusal('TOOLCHAIN_SIGNATURE_BACKEND_UNAVAILABLE') from exc
    payload = e.canonical(statement(review, repository_id))
    try:
        Ed25519PublicKey.from_public_bytes(key).verify(bytes.fromhex(att['signature']), payload)
    except (InvalidSignature, ValueError) as exc:
        raise e.InputRefusal('TOOLCHAIN_SIGNATURE_INVALID') from exc
    return {'repository_id': repository_id, 'authority':att['authority'],
            'key_sha256':hashlib.sha256(key).hexdigest(), 'statement_sha256':hashlib.sha256(payload).hexdigest(),
            'signature_sha256':hashlib.sha256(bytes.fromhex(att['signature'])).hexdigest(),
            'compiler_sha256':review['toolchain'][att['compiler']]['sha256']}


def require_effective(review, effective):
    proof = effective.get('toolchain_trust')
    e.need('toolchain_authority' not in effective, 'TOOLCHAIN_LEGACY_AUTHORITY_UNSUPPORTED')
    if model(review) is None:
        e.need(proof is None, 'TOOLCHAIN_ATTESTATION_EVIDENCE_CHANGED')
    else:
        e.need(type(proof) is dict and verify(review, proof.get('repository_id')) == proof,
               'TOOLCHAIN_ATTESTATION_EVIDENCE_CHANGED')
