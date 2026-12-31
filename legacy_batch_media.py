"""Read-only verification of model approvals predating per-offer media signatures."""
from collections import defaultdict
import json

from domain import digest
import nsfw_policy
import storage


def _answered(c, proposal, *, automatic):
    case = proposal['case_id']
    decision = proposal.get('decision')
    if not decision:
        return False
    if proposal.get('kind') == 'family':
        source = proposal.get('row') or {}
        answer = storage.meta(c, 'pending-family-application:' + case, {})
        return (not automatic and source.get('id') == case and answer.get('id') == case
                and answer.get('source') == 'pending-family-review' and source.get('input')
                and answer.get('input') == source['input'] and answer.get('decision') == decision)
    if proposal.get('kind') not in ('nsfw', 'identity'):
        return False
    answer = c.execute("""SELECT a.status,a.decision,a.keys_json,d.kind,d.case_id AS derived
                          FROM duplicate_review_answers a LEFT JOIN duplicate_review_derived d
                          ON a.case_id=d.case_id WHERE a.case_id=?""", (case,)).fetchone()
    if (not answer or answer['status'] != 'applied' or answer['decision'] != decision
            or sorted(json.loads(answer['keys_json'])) != sorted(proposal.get('keys', []))):
        return False
    return answer['kind'] == 'batch-validated' if automatic else answer['derived'] is None


def _approved(c, batch_id, cache):
    from duplicate_review_pilot import pilot_signature

    plan_id = batch_id.rpartition('-')[0]
    if not plan_id:
        return {}
    if plan_id not in cache:
        record = storage.meta(c, 'review-batch-plan:' + plan_id, {})
        plan = record.get('plan') or {}
        groups = plan.get('groups', [])
        if (record.get('authorized') is not True or plan.get('id') != plan_id
                or record.get('signature') != pilot_signature(plan)
                or len({g.get('id') for g in groups}) != len(groups)):
            groups = []
        cache[plan_id] = {g['id']: g for g in groups if g.get('id')}
    group = cache[plan_id].get(batch_id)
    if not group:
        return {}
    result = storage.meta(c, 'review-batch-result:' + batch_id, {})
    approval = storage.meta(c, 'nsfw:model-batch-approved:' + batch_id, {})
    sample = group.get('sample') or []
    if (not sample or len(set(sample)) != len(sample) or not approval.get('approved_at')
            or sorted(approval.get('sample', [])) != sorted(sample)
            or result.get('state') != 'applied' or result.get('answered') != len(sample)
            or any(result.get(field) != [] for field in ('wrong', 'waiting', 'stale'))):
        return {}
    # A rechecked case may differ from the original frozen plan. Never import
    # the obsolete record for that case, even if the quoted price is unchanged.
    recheck = storage.meta(c, 'review-batch-revalidation:' + batch_id, {})
    if recheck and (recheck.get('original') != pilot_signature(group) or not recheck.get('cases')):
        return {}
    proposals = group.get('proposals', [])
    ids = {p.get('case_id') for p in proposals}
    if None in ids or len(ids) != len(proposals) or not set(sample) <= ids:
        return {}
    if any(not _answered(c, p, automatic=False) for p in proposals if p['case_id'] in sample):
        return {}
    eligible = [p for p in proposals if p.get('kind') == 'nsfw' and p['case_id'] not in sample
                and p['case_id'] not in recheck.get('cases', [])]
    by_identity = {p.get('key'): p for p in eligible}
    if len(by_identity) != len(eligible):
        return {}
    return {k: p for k, p in by_identity.items() if _answered(c, p, automatic=True)}


def _sources(c):
    sources = defaultdict(set)
    for row in storage.rows(c, 'nsfw_reviews'):
        for offer in [*row.get('items', [row['item']]), *row.get('non_sale_items', [])]:
            sources[offer.get('url')].add(row.get('key'))
    for raw, in c.execute('SELECT value FROM listings'):
        item = json.loads(raw)
        if not item.get('source_superseded'):
            sources[item['url']].add(nsfw_policy.identity(item))
    return sources


def matches(c, item, model, signature, *, index=None):
    """Reproduce the signed gallery digest only for a single unambiguous source.

    Older reviews marked cached source images as shared even when a post
    contained only one product. Check current ownership independently. A
    changed assignment, unknown sibling or missing original requires review.
    """
    if model.get('signatures') != [signature] or not model.get('batch'):
        return False
    identity = nsfw_policy.identity(item)
    url = item['url']
    key = url, identity
    if index is None:
        index = nsfw_policy._model_media(c, item, return_index=True)
    if (not index.get(key) or not index.files.get(key) or index.assignments.get(key)
            or item.get('photo_scope') or item.get('identity_ambiguous')
            or storage.meta(c, 'shared-gallery-owner:' + digest(url))):
        return False
    cache = index.legacy
    if 'review_tables' not in cache:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        cache['review_tables'] = ({'duplicate_review_answers', 'duplicate_review_derived'} <= tables
                                  and any(r[1] == 'kind' for r in c.execute('PRAGMA table_info(duplicate_review_derived)')))
    if not cache['review_tables']:
        return False
    batch = model['batch']
    groups = cache.setdefault('batches', {})
    if batch not in groups:
        groups[batch] = _approved(c, batch, cache.setdefault('plans', {}))
    proof = groups[batch].get(identity)
    if (not proof or proof.get('decision') != model.get('decision')
            or proof.get('source_signatures') != [signature] or not proof.get('review_id')):
        return False
    try:
        review = storage.get(c, 'nsfw_reviews', proof['review_id'])
    except LookupError:
        return False
    from duplicate_review_queue import nsfw_evidence
    if (not review or review.get('key') != identity or review.get('decision_origin') != 'model-rule'
            or review.get('state') != model['decision'] or proof.get('evidence') != nsfw_evidence(review)):
        return False
    offers = review.get('items', [review['item']])
    if not offers or any(d.get('url') != url or d.get('photo_scope') or nsfw_policy.explicit_age_conflict(d)
                         or nsfw_policy.identity(d) != identity
                         or nsfw_policy.model_signature(c, d) != signature for d in offers):
        return False
    if 'sources' not in cache:
        cache['sources'] = _sources(c)
    if cache['sources'].get(url) != {identity}:
        return False
    paths = ['media/' + name for name in index.files[key]]
    return proof.get('media') in (digest('True', *paths), digest('False', *paths))
