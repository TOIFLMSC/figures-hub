"""Current release categories without relabeling individual offers."""
from collections import defaultdict
from datetime import datetime, timezone
import json
import re
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple

import albums
import edition_checks
import nsfw_policy
import nsfw_shadow
import photo_attribution
import review_media
import sale_policy
import storage as s
from domain import accepts, digest, norm

HISTORICAL_EVIDENCE = 'owner-legacy-family-evidence:'


def is_nsfw(q):
    """Keep category routing aligned with domain.score, including topic aliases."""
    return q.get('kind') == 'NSFW' or norm(q.get('query', '')) == 'nsfw'


def _source_inventory(c,families=None,*,reviews=None):
    import shared_gallery_resolution as shared
    sources=None
    if families is not None:
        # Include every offer on the current publications, even from other families.
        sources={r[0] for r in c.execute("""SELECT json_extract(l.value,'$.url')
            FROM family_members m JOIN listings l ON l.edition=m.edition
            WHERE m.family IN (SELECT value FROM json_each(?))""",(json.dumps(list(families)),))}
    if reviews is None:reviews=s.rows(c,nsfw_policy.REVIEW_KIND)
    _,related,_,by_source=shared.inventory(c,reviews=reviews,sources=sources)
    return related,by_source,nsfw_shadow.source_items(c,reviews=reviews)


def _current(c,family,inventory=None,*,promotional=None):
    import shared_gallery_resolution as shared
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    if promotional is None:promotional=albums.promotional_frames(folder)
    related,by_source,source_items=inventory if inventory is not None else _source_inventory(c)
    source_conflicts={};age_conflicts={}
    reprint=s.meta(c,'reviewed-reprint:'+family,{})
    rows=[]
    listings=c.execute('''SELECT l.value,l.edition,m.variant,a.files FROM family_members m
                            JOIN listings l ON l.edition=m.edition LEFT JOIN albums a ON a.lot=l.lot
                            WHERE m.family=? ORDER BY l.lot''',(family,)).fetchall()
    attributed=photo_attribution.scoped(c,(json.loads(row['value']) for row in listings))
    for row in listings:
        item=json.loads(row['value'])
        if item.get('source_superseded') or not sale_policy.supported(item):continue
        url=item['url']
        if url not in source_conflicts:
            offers=by_source[url]
            owner=s.meta(c,'shared-gallery-owner:'+digest(url),{})
            scope,target=shared.source_scope(c,url,offers,related[url],owner)
            if scope=='single-requires-attribution' and len(offers)==1:
                # A joint shot can occur in a single-product post. Only the owner's
                # current individual frames may resolve the missing attribution.
                import photo_clarification
                import sfw_media
                lot=item['lot']
                if (item.get('source_fingerprint') and not photo_clarification.blocked_category(c,{'item':item})
                        and (lot in attributed or s.meta(c,'photo-assignment:'+lot))):
                    if lot not in attributed:
                        attributed[lot]=sfw_media.names(c,[item],folder=folder,excluded=promotional)[lot]
                    if attributed[lot]:
                        scope,target='individual',family
            keys={nsfw_policy.identity(entry['item']) for entry in offers if not entry['item'].get('source_superseded')}
            extra=[candidate for candidate in source_items[url] if nsfw_policy.identity(candidate) not in keys]
            matched=(extra and reprint and sorted(entry['item']['lot'] for entry in offers)==reprint['lots']
                     and sorted(digest(s.dump(d)) for d in extra)==reprint['inputs']
                     and not any(s.meta(c,prefix+nsfw_policy.identity(d)) for d in extra
                                 for prefix in ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:')))
            source_conflicts[url]=(scope not in ('family-gallery','individual') or target!=family
                                   or bool(extra and not matched))
            age_conflicts[url]=sorted(digest(nsfw_policy.identity(candidate),candidate.get('nsfw_reason',''))
                                      for candidate in source_items[url] if nsfw_policy.explicit_age_conflict(candidate))
        key=nsfw_policy.identity(item)
        files=sorted(set([*json.loads(row['files'] or '[]'),*(item.get('gallery_cache') or {}).values(),
                          *review_media.cached_files(c,item)])-promotional)
        if item['lot'] in attributed:
            files=sorted(set(attributed[item['lot']])-promotional)
        veto=s.meta(c,'nsfw:veto:'+key)
        conflict=s.meta(c,'nsfw:conflict:'+key)
        blocked=bool(source_conflicts[url] or veto or conflict or item['lot'] in attributed and not files)
        protected=blocked or bool(age_conflicts[url]) or nsfw_policy.explicit_age_conflict(item)
        proof=dict(lot=item['lot'],edition=row['edition'],variant=row['variant'],url=item['url'],
                   source=nsfw_policy.model_signature(c,item),files=files,scope=item.get('photo_scope',''),
                   text=digest(nsfw_shadow.classifier_text([item])),
                   category=item.get('nsfw_status',''),protected=protected,
                   assignment=s.meta(c,'photo-assignment:'+item['lot'],[]))
        if age_conflicts[url] and not nsfw_policy.explicit_age_conflict(item):
            proof['source_age_conflict']=digest(*age_conflicts[url])
        if blocked:proof['blocked']=True
        if (veto and not source_conflicts[url] and not conflict
                and item.get('nsfw_status')=='excluded' and nsfw_policy.explicit_age_conflict(item)):
            proof['ordinary_veto']=digest(veto)
        rows.append((item,proof))
    return rows


def snapshot(c,family):
    """Capture the current commercial family before the owner evaluates its gallery."""
    rows=_current(c,family)
    return [proof for _,proof in rows]


def _evidence(rows):
    proofs=[proof for _,proof in rows]
    signatures=sorted(row['source'] for row in proofs)
    files=sorted({name for row in proofs for name in row['files']})
    text=nsfw_shadow.classifier_text([item for item,_ in rows])
    return dict(source_urls=sorted({row['url'] for row in proofs}),variants=len({row['variant'] for row in proofs}),
                evidence=digest(*signatures),media=digest(*files),input=digest(*signatures,*files),
                text_input='text:'+sha256(text.encode('utf-8')).hexdigest())


def catalog_evidence(c,family):
    """Canonical proof for a materialized family, computed after validating the original review."""
    return _evidence(_current(c,family))


def approved_adult(c,item):
    if not nsfw_policy.confirmed(item):return False
    feedback=s.meta(c,'nsfw:feedback:'+nsfw_policy.identity(item),{})
    if feedback:return feedback.get('decision')=='adult' and not feedback.get('sale_unverified')
    return (item.get('nsfw_reason')==nsfw_policy.SOURCE_RULE_REASON and nsfw_policy.source_default(item)
            and s.meta(c,nsfw_policy.SOURCE_RULE_KEY,{}).get('approved') is True)


def explicit_seller_version(rows):
    """A paid 18+ version must agree across independent listings of the same seller."""
    verified={}
    for item,proof in rows:
        if not re.fullmatch(r'версия\s+18\+',item.get('variant','').strip(),re.I):continue
        if not item.get('shop_id') or not item.get('price') or not item.get('currency'):continue
        article=nsfw_policy.article_number(item).partition('-')[0]
        if not article:continue
        key=(proof['variant'],item['shop_id'],article,item['price'],item['currency'])
        verified.setdefault(key,[]).append(item)
    return {d['lot'] for offers in verified.values() if len({i['url'] for i in offers})>=2
            for d in offers if nsfw_policy.confirmed(d) and not nsfw_policy.explicit_age_conflict(d)}


def _matching_files(c,owner,rows):
    proofs=[proof for _,proof in rows];files={name for row in proofs for name in row['files']}
    if not proofs or not files:return set()
    if owner.get('ordinary_only') and (owner.get('category')!='excluded' or owner.get('source')!='pending-family-review'):
        return set()
    if owner.get('ordinary_only') and any(s.meta(c,'shared-gallery-owner:'+digest(url),{}).get('category')=='adult'
                                          for url in {row['url'] for row in proofs}):return set()
    if any(row.get('blocked') and not (owner.get('ordinary_only') and row.get('ordinary_veto')) for row in proofs):
        return set()
    if any(row['protected'] for row in proofs):
        # An explicit ordinary decision may close a protected gallery. It can
        # never make that gallery eligible for the adult category or training.
        if not (owner.get('ordinary_only') and any(nsfw_policy.explicit_age_conflict(item) or proof.get('source_age_conflict')
                                                  for item,proof in rows)
                and all(not nsfw_policy.confirmed(item) for item,_ in rows)):
            return set()
    if owner.get('review_invalidated'):return set()
    if owner.get('source')=='verified-model-link':
        anchors=set(owner.get('anchor_lots',[]))
        if not anchors or not anchors<={r['lot'] for r in proofs}:return set()
        if not all(approved_adult(c,item) for item,proof in rows if proof['lot'] in anchors):return set()
    elif owner.get('source')=='verified-seller-version':
        if owner.get('category')!='adult' or not owner.get('anchor_lots') or set(owner['anchor_lots'])!=explicit_seller_version(rows):return set()
    elif owner.get('source') not in ('family-review','pending-family-review','pending-family-batch'):return set()
    if any(owner.get(key)!=value for key,value in _evidence(rows).items()):return set()
    return files


def _matches_evidence(c,owner,rows):
    files=_matching_files(c,owner,rows)
    if not files:return False
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    return all(albums.usable(folder,name) for name in files)


def attach_confirmed_snapshot(c,family,reviewed,*,inventory=None):
    """Attach library provenance to a previously recorded, verified owner decision."""
    key='family-category-owner:'+family
    owner=s.meta(c,key,{})
    if owner.get('category') not in ('adult','excluded') or not owner.get('source') or not owner.get('input'):
        raise ValueError('Семейная категория ещё не подтверждена владельцем.')
    rows=_current(c,family,inventory);current=[proof for _,proof in rows]
    if current!=reviewed or not _matches_evidence(c,owner,rows):
        raise ValueError('Состав или условия сверки семейства изменились.')
    s.remember(c,key,dict(owner,catalog_snapshot=current))


def review_still_covered(c,previous,candidate):
    """A rescraped offer stays resolved only while the complete reviewed family is unchanged."""
    family=previous.get('family_category')
    if previous.get('state')!='family-resolved' or not family:return False
    owner=s.meta(c,'family-category-owner:'+family,{});reviewed=owner.get('catalog_snapshot')
    if nsfw_policy.explicit_age_conflict(candidate) and not (owner.get('ordinary_only') and owner.get('category')=='excluded'):return False
    if owner.get('category') not in ('adult','excluded') or not reviewed:return False
    signature=nsfw_policy.model_signature(c,candidate)
    if not any(row['url']==candidate['url'] and row['source']==signature for row in reviewed):return False
    candidate_text=nsfw_shadow.classifier_text([candidate])
    from domain import dispatch_origin
    gallery_fields=('image','gallery_urls','gallery_cache','photo_scope','source_photo_count')
    if not any(item['url']==candidate['url'] and norm(item.get('vendor',''))==norm(candidate.get('vendor',''))
               and dispatch_origin(item)==dispatch_origin(candidate)
               and nsfw_policy.model_signature(c,item)==signature and nsfw_shadow.classifier_text([item])==candidate_text
               and nsfw_policy.explicit_age_conflict(item)==nsfw_policy.explicit_age_conflict(candidate)
               and (candidate.get('nsfw_status')!='excluded' or item.get('nsfw_status')=='excluded')
               and all(item.get(field)==candidate.get(field) for field in gallery_fields)
               for item in previous.get('items',[previous['item']])):return False
    current=_current(c,family)
    return [proof for _,proof in current]==reviewed and _matches_evidence(c,owner,current)


def invalidate_review(c,family):
    key='family-category-owner:'+family;owner=s.meta(c,key,{})
    if owner and not owner.get('review_invalidated'):
        s.remember(c,key,dict(owner,review_invalidated=True))


def confirmed_owner(c,family,inventory=None):
    owner=s.meta(c,'family-category-owner:'+family,{});reviewed=owner.get('catalog_snapshot')
    if owner.get('category') not in ('adult','excluded') or not reviewed:return {}
    current=_current(c,family,inventory)
    return owner if [proof for _,proof in current]==reviewed and _matches_evidence(c,owner,current) else {}


def extend_covered_catalog(c,family,owner):
    """Keep the reviewed category only if every additional site photo was already seen."""
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    current=_current(c,family)
    seen={row['lot']:row for row in owner['catalog_snapshot']}
    latest={proof['lot']:proof for _,proof in current}
    if not seen or any(latest.get(lot)!=old for lot,old in seen.items()):
        raise ValueError('Изменилось подтверждённое предложение.')
    original={name for row in seen.values() for name in row['files']}
    previous={name:albums.stored_fingerprint(folder,name) for name in original}
    for item,proof in current:
        if proof['lot'] in seen:continue
        if (not edition_checks.seller_catalog_sku(item) or proof['protected'] or not proof['files']
                or proof['category'] or item.get('nsfw') or proof['variant'] not in {row['variant'] for row in seen.values()}):
            raise ValueError('Новое предложение требует отдельной проверки.')
        for name in proof['files']:
            if name in previous:continue
            fp=albums.stored_fingerprint(folder,name)
            if not fp or not any(albums.same_fingerprint(fp,old) for old in previous.values()):
                raise ValueError('В каталоге есть новый кадр.')
    updated=dict(owner,**_evidence(current))
    s.remember(c,'family-category-owner:'+family,updated)
    attach_confirmed_snapshot(c,family,list(latest.values()))


def _current_decisions(c, owners, promotional):
    """Revalidate complete gallery decisions and scoped answers against live originals."""
    if not owners:
        return {}, {}
    reviews = s.rows(c, nsfw_policy.REVIEW_KIND)
    inventory = _source_inventory(c, owners, reviews=reviews)
    exclusions = defaultdict(list)
    for row in reviews:
        if row.get('state') == 'excluded' and row.get('key'):
            exclusions[row['key']].append(_review_time(row.get('updated')))
    folder = Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    if promotional is None:
        promotional = albums.promotional_frames(folder)
    snapshots = {}
    candidates = {}
    originals = set()
    for family, owner in owners.items():
        current = _current(c, family, inventory, promotional=promotional)
        # A later exclusion may survive even when the feedback index is absent.
        # Only a dated, subsequent owner decision can supersede an older one.
        answered = _review_time(owner.get('at'))
        if owner.get('category') == 'adult' and any(
                not answered or not excluded_at or excluded_at >= answered
                for item, _ in current for excluded_at in exclusions.get(nsfw_policy.identity(item), ())):
            snapshots[family] = []
            continue
        snapshots[family] = [proof for _, proof in current]
        if not owner:
            originals.update(name for proof in snapshots[family] for name in proof['files'])
            continue
        if owner.get('category') not in ('adult', 'excluded') or not current:
            continue
        if _legacy_category(owner):
            # A historic review had no way to record a later assignment.
            if not owner.get('at') or any(proof['assignment'] for proof in snapshots[family]):
                continue
        elif snapshots[family] != owner.get('catalog_snapshot'):
            continue
        files = _matching_files(c, owner, current)
        if files:
            candidates[family] = files
            originals.update(files)
    usable = albums.usable_files(folder, originals)
    for family, proofs in snapshots.items():
        if not owners[family] and any(name not in usable for proof in proofs for name in proof['files']):
            snapshots[family] = []
    return {f: owners[f]['category'] for f, files in candidates.items() if files <= usable}, snapshots


def _scoped_answer(feedback, variant, snapshot):
    if feedback.get('scope') == 'variant':
        snapshot = [proof for proof in snapshot if proof['variant'] == variant]
    elif feedback.get('scope') != 'family':
        return False
    return bool(snapshot and feedback.get('catalog_snapshot') == snapshot
                and not any(proof['protected'] for proof in snapshot))


def _offer_status(c, item, feedback, model, meta):
    """Use the persisted decision, never the raw NSFW flag or a detached model score."""
    status = item.get('nsfw_status')
    if status not in ('adult', 'excluded') or bool(item.get('nsfw')) != (status == 'adult'):
        return 'review'
    if feedback:
        return status if feedback.get('decision') == status else 'review'
    reason = item.get('nsfw_reason')
    if reason == nsfw_policy.SOURCE_RULE_REASON:
        approved = meta.get(nsfw_policy.SOURCE_RULE_KEY, {}).get('approved') is True
        return status if approved and nsfw_policy.source_default(item) else 'review'
    if model or reason == nsfw_policy.MODEL_RULE_REASON:
        if (model.get('decision') != status or not model.get('batch')
                or not nsfw_policy.model_matches(c, item, model, media_index=meta.get('_model_media'))):
            return 'review'
    if status == 'adult' and (not reason or reason == nsfw_policy.OWNER_CATEGORY_REASON
                              or reason.strip().casefold() in ('результат модели', 'прогноз модели')):
        return 'review'
    return status


def _review_time(value):
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value)
    except ValueError:
        return None
    return date if date.tzinfo else None


def _same_review_media(c, item, candidate):
    fields = ('source_photo_count', 'gallery_urls', 'gallery_cache', 'photo_scope', 'evidence', 'source_fingerprint')
    return (all(candidate.get(field) == item.get(field) for field in fields)
            and nsfw_shadow.classifier_text([candidate]) == nsfw_shadow.classifier_text([item])
            and nsfw_policy.model_signature(c, candidate) == nsfw_policy.model_signature(c, item))


def _prior_review_matches(c, item, answered):
    """A sibling already answered separately may be absent from the pending IDs."""
    identity = nsfw_policy.identity(item)
    feedback = s.meta(c, 'nsfw:feedback:' + identity, {})
    if feedback.get('decision') != 'adult' or feedback.get('scope') or feedback.get('sale_unverified'):
        return False
    confirmed = _review_time(feedback.get('at'))
    if not confirmed or confirmed > answered:
        return False
    for row in c.execute("""SELECT value FROM records WHERE kind=? AND json_extract(value,'$.key')=?""",
                         (nsfw_policy.REVIEW_KIND, identity)):
        previous = json.loads(row['value'])
        updated = _review_time(previous.get('updated'))
        if previous.get('state') not in ('adult', 'excluded') or not updated or updated > confirmed:
            continue
        primary = previous['item']
        if (primary['url'] != item['url'] or nsfw_policy.identity(primary) != identity
                or not _same_review_media(c, item, primary)):
            continue
        candidates = previous.get('items', [primary])
        if candidates and all(candidate['url'] == item['url'] and nsfw_policy.identity(candidate) == identity
                              and _same_review_media(c, item, candidate) for candidate in candidates):
            return True
    return False


def _application_reviews_match(c, family, original, owner_at, applied_at, items):
    # The owner may answer before the application starts. Each resolved row
    # is saved between that answer and the final application record.
    answered = _review_time(owner_at)
    applied = _review_time(applied_at)
    if not answered or not applied or not answered <= applied <= datetime.now(timezone.utc):
        return False
    ids = original['review_ids']
    if (not isinstance(ids, list) or any(type(number) is not int or number < 1 for number in ids)
            or len(set(ids)) != len(ids)):
        return False
    offers = {(item['url'], nsfw_policy.identity(item)): item for item in items}
    if len(offers) != len(items):
        return False
    covered = set()
    for number in ids:
        try:
            review = s.get(c, nsfw_policy.REVIEW_KIND, number)
        except LookupError:
            return False
        updated = _review_time(review.get('updated'))
        if (review.get('state') != 'family-resolved' or review.get('family_category') != family
                or review.get('key') not in original['member_keys']
                or not updated or not answered <= updated <= applied):
            return False
        # The original source count includes promotional frames. Compare it
        # with the resolved review, not with the filtered catalogue gallery.
        primary = review['item']
        primary_key = primary['url'], nsfw_policy.identity(primary)
        if (primary_key not in offers or primary_key[1] != review['key']
                or not _same_review_media(c, offers[primary_key], primary)):
            return False
        candidates = review.get('items', [primary])
        if not candidates:
            return False
        for candidate in candidates:
            key = candidate['url'], nsfw_policy.identity(candidate)
            item = offers.get(key)
            if not item or key in covered or not _same_review_media(c, item, candidate):
                return False
            covered.add(key)
    return all(_prior_review_matches(c, offers[key], answered) for key in offers.keys() - covered)


def _manual_release_matches(c, family, owner, offers, snapshot):
    """Require the original manual answer as well as the validated live catalogue."""
    if owner.get('source') != 'pending-family-review' or not owner.get('at'):
        return False
    original = owner.get('original_review')
    if not isinstance(original, dict) or owner.get('supplemental_reviews'):
        return False
    keys = sorted({nsfw_policy.identity(item) for item, _ in offers})
    lots = sorted(item['lot'] for item, _ in offers)
    if (original.get('member_keys') != keys or not original.get('review_ids')
            or lots != sorted(row['lot'] for row in snapshot)
            or any(not row['files'] for row in snapshot)):
        return False
    files = sorted({name for row in snapshot for name in row['files']})
    if (original.get('files') != files or any(original.get(field) != owner[field]
            for field in ('source_urls', 'variants', 'input', 'evidence', 'media'))):
        return False
    # The review uses publication order. The catalogue hashes the same offers by lot.
    # _current_decisions already verified the catalogue hash and per-offer snapshot.
    text = original.get('text')
    if not isinstance(text, str) or original.get('text_input') != 'text:' + sha256(text.encode('utf-8')).hexdigest():
        return False
    items = sorted((item for item, _ in offers), key=lambda item: item['lot'])
    if (text != nsfw_shadow.classifier_text(items)
            and (len(items) != 2 or text != nsfw_shadow.classifier_text(items[::-1]))):
        return False
    case_id = 'PF-' + digest(*owner['source_urls'], *keys)
    if original.get('id') != case_id:
        return False
    applied = s.meta(c, 'pending-family-application:' + case_id, {})
    if not isinstance(applied, dict):
        return False
    expected = dict(id=case_id, family=family, input=original['input'], decision='adult',
                    source=owner['source'], lots=lots, reviews=original['review_ids'], at=applied.get('at'))
    return applied == expected and _application_reviews_match(c, family, original, owner['at'], applied['at'], items)


def _release_status(c, offers, meta, owner, snapshot, *, legacy=None, family=None):
    """A verified positive is sufficient. Ordinary requires coverage of every offer."""
    adult = owner == 'adult'
    ordinary = True
    negative = owner == 'excluded'
    ordinary_release = negative
    for item, variant in offers:
        key = nsfw_policy.identity(item)
        feedback = meta.get('nsfw:feedback:' + key, {})
        model = meta.get('nsfw:model-feedback:' + key, {})
        source = meta.get('shared-gallery-owner:' + digest(item['url']), {})
        if source.get('grouping') == 'distinct':
            return 'review'
        if source.get('category') == 'excluded':
            negative = True
        if source.get('category') == 'adult' and owner != 'adult' and not nsfw_policy.confirmed(item):
            return 'review'
        if (item.get('identity_ambiguous') or meta.get('edition:ambiguous:' + item['key'])
                or feedback.get('sale_unverified') or meta.get('nsfw:conflict:' + key)):
            return 'review'
        if owner != 'excluded' and meta.get('nsfw:veto:' + key):
            return 'review'
        # An explicit ordinary answer on a single independently attributed offer
        # may close the age question for ordinary interests only.
        if (owner != 'excluded' and nsfw_policy.explicit_age_conflict(item)
                and not (len(offers) == 1 and feedback.get('decision') == 'excluded'
                         and not item.get('photo_scope') and not source)):
            return 'review'
        if feedback.get('scope') and not _scoped_answer(feedback, variant, snapshot):
            return 'review'
        status = _offer_status(c, item, feedback, model, meta)
        if feedback.get('scope') and item.get('nsfw_status') in ('', 'review') and not item.get('nsfw'):
            status = feedback.get('decision')
        # Old unscoped feedback can agree with the release, but cannot establish it.
        if (status == 'review' and owner == 'adult' and family and item.get('nsfw_status') == 'review'
                and item.get('nsfw') is False and not model and feedback.get('decision') == 'adult'
                and feedback.keys() == {'decision', 'reason', 'at'}
                and isinstance(feedback.get('reason'), str) and feedback['reason'].strip()
                and _review_time(feedback.get('at'))
                and not nsfw_policy.explicit_age_conflict(dict(nsfw_reason=feedback['reason']))
                and _manual_release_matches(c, family, meta['family-category-owner:' + family], offers, snapshot)):
            status = owner
        if feedback and (status == 'review' or status != feedback.get('decision')):
            return 'review'
        if legacy and (status != legacy or not (feedback or model
                       or item.get('nsfw_reason') == nsfw_policy.SOURCE_RULE_REASON)):
            return 'review'
        if status == 'excluded' and feedback and feedback.get('scope') != 'variant':
            negative = True
            ordinary_release |= feedback.get('scope') == 'family'
        adult |= status == 'adult'
        ordinary &= status == 'excluded'
    if adult:
        return 'review' if negative else 'adult'
    return 'excluded' if ordinary or ordinary_release else 'review'


def _legacy_category(owner):
    """Only old family reviews without a snapshot can defer to independent offer decisions."""
    if (owner.get('source') == 'family-review' and 'catalog_snapshot' not in owner
            and not owner.get('review_invalidated') and not owner.get('ordinary_only')
            and owner.get('category') in ('adult', 'excluded')):
        return owner['category']
    return None


def _eligible_source(c, item, meta):
    url = item['url']
    owner = meta.get('shared-gallery-owner:' + digest(url), {})
    if (item.get('source_superseded') or not sale_policy.supported(item)
            or owner.get('outside_interest')):
        return False
    rule = meta.get('sources:collection')
    if rule:
        import collection_sources
        source = item.get('source') or item.get('source_url') or url.rpartition('/')[0]
        # A source that remains configured with a different shop or wall is a
        # contradiction, not a historical source that left collection scope.
        if source in rule['sources'] and not collection_sources.allows(rule, item):
            return False
    if sale_policy.yumegram_site(url) and meta.get('sources:yumegram-website-disabled'):
        return False
    fingerprint = item.get('source_fingerprint')
    if fingerprint and meta.get('bookari-live-photo:' + digest(url, fingerprint)):
        return False
    return not meta.get('bulk-source:' + digest(url)) or not sale_policy.bulk_excluded_item(c, item)


def _metadata(c):
    return {row['key']: json.loads(row['value']) for row in c.execute("""
        SELECT key,value FROM metadata WHERE key GLOB 'family-category-owner:*'
        OR (key GLOB 'owner-legacy-family-evidence:*' AND json_valid(value))
        OR key GLOB 'nsfw:feedback:*' OR key GLOB 'nsfw:model-feedback:*'
        OR key GLOB 'nsfw:conflict:*' OR key GLOB 'nsfw:veto:*'
        OR key GLOB 'edition:ambiguous:*' OR key GLOB 'bulk-source:*'
        OR key GLOB 'bookari-live-photo:*' OR key GLOB 'shared-gallery-owner:*'
        OR key GLOB 'sources:*' OR key=?""", (nsfw_policy.SOURCE_RULE_KEY,))}


class _Categories(NamedTuple):
    statuses: dict
    active: dict
    items: dict
    reviewed: dict
    historical: dict


def _projection(c, family_ids, promotional, *, meta=None, historical_interests=()):
    """Read one membership snapshot. A partial request still checks all its siblings."""
    import collection_sources
    import families
    query = """SELECT m.family,m.variant,l.value,a.files,p.value AS assignment FROM family_members m
               JOIN listings l ON l.edition=m.edition LEFT JOIN albums a ON a.lot=l.lot
               LEFT JOIN metadata p ON p.key='photo-assignment:'||l.lot"""
    args = ()
    if family_ids is not None:
        query += " WHERE m.family IN (SELECT value FROM json_each(?))"
        args = (json.dumps(sorted(family_ids)),)
    groups = defaultdict(list)
    items = {}
    if meta is None:
        meta = _metadata(c)
    rule = meta.get(collection_sources.KEY)
    owners = {}
    legacy = {}
    statuses = {}
    active = {}
    available = set()
    reviewed = {}
    historical = {}
    media = []
    for row in c.execute(query, args):
        item = json.loads(row['value'])
        lot = item['lot']
        family = row['family']
        if not _eligible_source(c, item, meta):
            statuses[lot] = 'review'
            active[lot] = 'review'
            continue
        if collection_sources.allows(rule, item):
            available.add(lot)
        groups[family].append((item, row['variant']))
        items[lot] = item
        owner = meta.get('family-category-owner:' + family)
        key = nsfw_policy.identity(item)
        feedback = meta.get('nsfw:feedback:' + key, {})
        if meta.get('nsfw:model-feedback:' + key):
            media.append((item, json.loads(row['files'] or '[]'), json.loads(row['assignment'] or '[]')))
        if owner and (prior := _legacy_category(owner)) and not any(
                field in owner for field in ('input', 'evidence', 'media', 'source_urls', 'variants', 'text_input')):
            legacy[family] = prior
        if (owner and family not in legacy) or feedback.get('scope'):
            owners[family] = owner or {}
    # An explicit separation cannot be undone by a stale family alias.
    separated = {row[0] for row in c.execute("""SELECT a.family FROM duplicate_feedback d
        JOIN family_members a ON d.left_key=a.edition
        JOIN family_members b ON d.right_key=b.edition AND b.family=a.family
        WHERE d.decision='distinct'""")}
    if media:
        if promotional is None:
            promotional = albums.promotional_frames(Path(c.execute('PRAGMA database_list').fetchone()[2]).parent)
        meta = dict(meta, _model_media=nsfw_policy.model_media_index(c, media, promotional=promotional))
    valid, snapshots = _current_decisions(c, owners, promotional)
    for family, offers in groups.items():
        if (family in separated or (owners.get(family) and family not in valid)
                or (family not in valid and families.has_sku_conflict(offers))):
            status = 'review'
        else:
            status = _release_status(c, offers, meta, valid.get(family), snapshots.get(family, []),
                                     legacy=legacy.get(family), family=family)
        # The collection allowlist governs new activity. Historical decisions
        # remain readable, but cannot authorize additional offers or deliveries.
        current = [(d, v) for d, v in offers if d['lot'] in available]
        if (historical_interests and status == 'review' and family not in separated
                and len(current) == len(offers) and HISTORICAL_EVIDENCE + family in meta
                and not families.has_sku_conflict(offers)):
            import legacy_family_evidence
            historical.update(legacy_family_evidence.matches(
                c, family, offers, snapshots.get(family, []), meta, historical_interests))
        if len(current) == len(offers):
            current_status = status
        elif status == 'adult' and current and family not in valid:
            current_status = _release_status(c, current, meta, None, snapshots.get(family, []),
                                             legacy=legacy.get(family))
            if current_status != status:
                current_status = 'review'
        else:
            current_status = 'review'
        if family in valid and status == 'adult':
            reviewed.update({item['lot']: owners[family].get('at', '') for item, _ in offers})
        for item, _ in offers:
            statuses[item['lot']] = status
            active[item['lot']] = current_status if item['lot'] in available else 'review'
    return _Categories(statuses, active, items, reviewed, historical)


def project(c, *, family_ids=None, promotional=None, active_only=False, history=None):
    """Effective category by lot. Recompute after changes, never write these labels back."""
    result = _projection(c, family_ids, promotional)
    if history is not None:
        history.update(result.statuses)
    return result.active if active_only else result.statuses


def _standalone_status(c, item, meta):
    """A search hit has no release membership. It cannot inherit another offer's label."""
    key = nsfw_policy.identity(item)
    feedback = meta.get('nsfw:feedback:' + key, {})
    if (feedback.get('scope') or item.get('photo_scope') == 'shared'
            or meta.get('shared-gallery-owner:' + digest(item['url']))):
        return 'review'
    if not feedback and item.get('nsfw_reason') not in (nsfw_policy.SOURCE_RULE_REASON,
                                                          nsfw_policy.MODEL_RULE_REASON):
        return 'review'
    return _release_status(c, [(item, None)], meta, None, [])


def _search_projection(c, items, statuses):
    """Check even unsaved hits. Only an exact current listing can use a release category."""
    import collection_sources
    import families
    if not items:
        return {}, {}
    meta = _metadata(c)
    rule = meta.get(collection_sources.KEY)
    lots = {d['lot'] for d in items}
    editions = {d['key'] for d in items}
    sources = {d['url'] for d in items}
    stored = {}
    occupied_editions = set()
    occupied_sources = set()
    family_ids = set()
    for row in c.execute("""SELECT l.lot,l.edition,l.value,m.family FROM listings l
            LEFT JOIN family_members m ON l.edition=m.edition
            WHERE l.lot IN (SELECT value FROM json_each(?))
               OR l.edition IN (SELECT value FROM json_each(?))
               OR json_extract(l.value,'$.url') IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(lots)), json.dumps(list(editions)), json.dumps(list(sources)))):
        saved = json.loads(row['value'])
        occupied_editions.add(row['edition'])
        occupied_sources.add(saved['url'])
        if row['lot'] in lots:
            stored[row['lot']] = saved
            if row['family'] and (statuses is None or row['lot'] not in statuses):
                family_ids.add(row['family'])
    current = {lot: statuses[lot] for lot in lots if statuses is not None and lot in statuses}
    if family_ids:
        projection = _projection(c, family_ids, None, meta=meta)
        missing = projection.active if statuses is not None else projection.statuses
        for lot, status in missing.items():
            current.setdefault(lot, status)
    # The same publication or model in a search is a reason to check its
    # composition, never a substitute for verified membership.
    by_source = defaultdict(set)
    by_model = defaultdict(set)
    signatures = {}
    for item in items:
        lot = item['lot']
        by_source[item['url']].add(lot)
        signature = families.descriptor(item)[0]
        signatures[lot] = signature
        if signature:
            by_model[signature].add(lot)
    result = {}
    detached_models = [(item, [], []) for item in items if item['lot'] not in stored
                       and meta.get('nsfw:model-feedback:' + nsfw_policy.identity(item))]
    if detached_models:
        meta['_model_media'] = nsfw_policy.model_media_index(c, detached_models)
    for item in items:
        lot = item['lot']
        status = 'review'
        saved = stored.get(lot)
        if _eligible_source(c, item, meta):
            if saved is not None:
                if (_eligible_source(c, saved, meta) and saved['key'] == item['key'] and saved['url'] == item['url']
                        and saved.get('source_fingerprint') == item.get('source_fingerprint')
                        and nsfw_policy.identity(saved) == nsfw_policy.identity(item)):
                    status = current.get(lot, 'review')
            elif (collection_sources.allows(rule, item)
                  and item['key'] not in occupied_editions and item['url'] not in occupied_sources
                  and len(by_source[item['url']]) == 1 and len(by_model[signatures[lot]]) <= 1):
                status = _standalone_status(c, item, meta)
        if lot in result and result[lot] != status:
            status = 'review'
        result[lot] = status
    return result, stored


def search_statuses(c, items, *, statuses=None):
    """Return effective categories, including review for unverified search results."""
    return _search_projection(c, list(items), statuses)[0]


def filter_results(c, query, items, *, statuses=None, out=None):
    """Filter a saved category search without changing the original commercial records."""
    items = list(items)
    projected, stored = _search_projection(c, items, statuses)
    if out is not None:
        out.update(projected)

    def eligible(item):
        current = edition_checks.annotate(dict(item))
        return accepts_projected(query, current, projected) and s.within(query, current)

    return [item for item in items if eligible(item)
            and (item['lot'] not in stored or eligible(stored[item['lot']]))]


def accepts_projected(q, item, statuses):
    """Apply release safety first, then the original per-offer filters."""
    status = statuses.get(item.get('lot'), 'review')
    if q.get('sfw_only') and status != 'excluded':
        return False
    if is_nsfw(q) and status != 'adult':
        return False
    return accepts(q, item)


def matches(c, interests, *, statuses=None, display_statuses=None, family_ids=None, promotional=None, delivery=None):
    """Computed category links, independent of the individual match index."""
    categories = [q for q in interests if is_nsfw(q) and not q.get('paused') and not q.get('sfw_only')]
    if not categories and statuses is None and display_statuses is None:
        return {}
    projection = _projection(c, family_ids, promotional, historical_interests=categories)
    projected = projection.statuses
    if statuses is not None:
        statuses.update(projected)
    if display_statuses is not None:
        display_statuses.update(projected)
        display_statuses.update(dict.fromkeys(projection.historical, 'adult'))
    result = dict(projection.historical)
    for lot, item in projection.items.items():
        if projected[lot] != 'adult':
            continue
        item = edition_checks.annotate(item)
        qualifying = {q['id']: 100 for q in categories if accepts_projected(q, item, projected) and s.within(q, item)}
        if qualifying and projection.active[lot] == 'adult':
            if delivery is not None:
                delivery[lot] = qualifying
            result[lot] = qualifying
        elif qualifying and lot in projection.reviewed:
            # A historical gallery may support an existing interest, but its
            # old decision is not evidence for a subsequently created interest.
            at = projection.reviewed[lot]
            historical = {q['id']: qualifying[q['id']] for q in categories if q['id'] in qualifying
                          and (not q.get('created') or q['created'] <= at)}
            if historical:
                result[lot] = historical
    return result
