"""A local allowlist for new offers. Saved listings and shop settings keep their provenance."""
import re

import storage as s


KEY='sources:collection'


def policy(c):
    return s.meta(c,KEY)


def shops(c, rows=None):
    rows=s.rows(c,'shops') if rows is None else rows
    rule=policy(c)
    if rule is None:return rows
    enabled=rule['sources']
    result=[]
    for shop in rows:
        sources=[src for src in shop['sources'] if enabled.get(src['url'])==shop['id']
                 and src['role'] not in ('Правила','Отзывы')]
        if sources:result.append(dict(shop,sources=sources))
    return result


def allows(rule, item):
    """Check the publication itself, not a seller name supplied by an extractor."""
    if rule is None:return True
    url=item.get('url','')
    source=item.get('source') or item.get('source_url')
    if not source:source=url.rpartition('/')[0]
    shop=rule['sources'].get(source)
    if not shop or item.get('shop_id') not in (None,shop):return False
    if source.startswith('https://t.me/'):
        return bool(re.fullmatch(re.escape(source)+r'/[1-9][0-9]*',url))
    owner=rule['walls'].get(source)
    return bool(owner and re.fullmatch(r'https://vk\.ru/wall'+re.escape(str(owner))+r'_[1-9][0-9]*',url))
