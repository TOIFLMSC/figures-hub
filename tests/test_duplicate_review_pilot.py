from unittest import TestCase
from unittest.mock import patch
import json
import sqlite3

from domain import Item
from identity_merge import Edition
from duplicate_review_pilot import freeze_pilot, pilot_validation, propose, proposal_components, protected_model, proven_partition, require_frozen_pilot, validated_proposals


def group(key,url,variant='',trusted=True,evidence='',height=30):
    offer=Item(name='Hero от Studio',character='Hero',franchise='Story',maker='Studio',scale='1/6',height_cm=height,
               variant=variant,vendor='YUMEGRAM',shop_id=5,price=100,status='preorder',url=url,evidence=evidence).normalized()
    photos={'one':None,'two':None,'three':None}
    return Edition(key,key,key,0,[offer],photos,photos if trusted else {})


class PilotRulesTests(TestCase):
    def test_head_and_stocking_variants_require_identical_paid_sets(self):
        from duplicate_review_pilot import catalog_partition
        for left,right in (
                (['Версия с аниме-головой','Версия с реалистичной головой','Набор с двумя головами'],
                 ['Аниме-голова','Реалистичная голова','Комплект с аниме-головой и реалистичной головой']),
                (['Версия в черных чулках','Версия в белых чулках','Набор из двух версий'],
                 ['Чёрные чулки','Белые чулки','Набор из двух статуй в чёрных и белых чулках'])):
            base=dict(maker='Studio',character='Hero',franchise='Story',shop_id=5,currency='RUB',scale='1/6')
            site=[dict(base,key='s'+str(i),url=f'https://yumegram.ru/catalog/hero-12345-0{i}/',
                       variant=label,price=100 if i<3 else 190) for i,label in enumerate(left,1)]
            post=[dict(base,key='t'+str(i),url='https://t.me/shop/1',source_fingerprint='post',
                       evidence='Артикул 12345',variant=label,price=100 if i<3 else 190) for i,label in enumerate(right,1)]
            self.assertEqual(catalog_partition(site,post[::-1]),[['s1','t1'],['s2','t2'],['s3','t3']])
            self.assertFalse(catalog_partition(site,post[:2]+[dict(post[2],variant='Другой набор')]))
            self.assertFalse(catalog_partition(site,post[:2]+[dict(post[2],scale='1/4')]))

    def test_catalogue_collaboration_keeps_water_effect_swimsuit_and_set_distinct(self):
        from duplicate_review_pilot import catalog_partition
        base=dict(maker='Studio',character='Hero',franchise='Story',shop_id=5,currency='RUB',scale='')
        site=[dict(base,key=f's{i}',url=f'https://yumegram.ru/catalog/hero-12345-0{i}/',
                   variant=', Partner Studio Версия '+label,price=price)
              for i,(label,price) in enumerate([('A (с эффектом воды)',200),('B (в купальнике)',140),('C (комплект)',330)],1)]
        post=[dict(base,key=f't{i}',url='https://t.me/shop/1',source_fingerprint='post',maker='Studio, Partner Studio',
                   evidence='Артикул 12345',variant='Версия '+label,price=price)
              for i,(label,price) in enumerate([('A с эффектом воды',201),('B в купальнике',140),('C, комплект',329)],1)]
        self.assertEqual(catalog_partition(site,post[::-1]),[['s1','t1'],['s2','t2'],['s3','t3']])
        self.assertFalse(catalog_partition(site[:2],post[:2]))
        self.assertFalse(catalog_partition(site,post[:2]+[dict(post[2],maker='Studio')]))
        self.assertFalse(catalog_partition(site,post[:2]+[dict(post[2],variant='Версия C, комплект с бонусом')]))

    def test_repost_requires_a_complete_matching_paid_set(self):
        from duplicate_review_pilot import repost_partition
        base=dict(maker='Studio',character='Hero',franchise='Story',shop_id=5,currency='RUB',scale='1/6',
                  expected_by='2027-01-01',status='preorder',model_family='Forest Hero')
        first=[dict(base,key=f'a{i}',url='https://t.me/shop/1',source_fingerprint='one',
                    variant=label,price=price,deposit=price/2)
               for i,(label,price) in enumerate([('Версия A',200),('Версия B',140),('Обе версии (A+B)',330)])]
        second=[dict(d,key=f'b{i}',url='https://t.me/shop/2',source_fingerprint='two',model_family='Hero Forest Hero')
                for i,d in enumerate(first)]
        second[2]['variant']='Комплект версий A и B'
        self.assertEqual(repost_partition(first,second[::-1]),[['a0','b0'],['a1','b1'],['a2','b2']])
        self.assertEqual(repost_partition(first,[dict(d,source_fingerprint='one') for d in second]),
                         [['a0','b0'],['a1','b1'],['a2','b2']])
        self.assertFalse(repost_partition(first,second[:2]))
        for a,b in ((dict(jan='4006381333931'),dict(jan='5901234123457')),
                    (dict(evidence='Артикул 12345'),dict(evidence='Артикул 12346'))):
            self.assertFalse(repost_partition([dict(first[0],**a),*first[1:]],[dict(second[0],**b),*second[1:]]))
        for change in (dict(model_family='Another Hero'),dict(price=140),dict(deposit=20),dict(scale='1/4'),
                       dict(variant='Версия A с бонусом'),dict(url='https://t.me/other/2')):
            self.assertFalse(repost_partition(first,[dict(second[0],**change),*second[1:]]))

    def test_catalogue_partition_pairs_scales_and_preserves_distinct_versions(self):
        from duplicate_review_pilot import catalog_partition
        site=[];post=[]
        for i,(scale,version) in enumerate((('1/6','Обычная'),('1/6','Делюкс'),('1/4','Обычная'),('1/4','Делюкс')),1):
            label=version+' версия'
            height=30 if scale=='1/6' else 43
            base=dict(maker='Studio',character='Hero',franchise='Story',vendor='Shop',shop_id=5,price=100*i,
                      scale=scale,height_cm=height,variant=label,status='preorder',currency='RUB')
            site.append(dict(base,key='site'+str(i),url=f'https://yumegram.ru/catalog/model/hero-12345-0{i}/',
                             name=f'Hero от Studio {label} ({scale})',variant=f'{label} ({scale})'))
            post.append(dict(base,key='post'+str(i),url='https://t.me/shop/1',source_fingerprint='original',
                             name=f'Hero {scale} — {label}',evidence='Артикул 12345',model_family='Hero'))
        self.assertEqual(catalog_partition(site,post),[['post1','site1'],['post2','site2'],['post3','site3'],['post4','site4']])
        self.assertFalse(catalog_partition(site,post[:3]))
        self.assertFalse(catalog_partition(site,[*post[:3],dict(post[3],scale='1/6')]))
        self.assertFalse(catalog_partition(site,[*post[:3],dict(post[3],height_cm=30)]))
        self.assertFalse(catalog_partition(site,[*post[:3],dict(post[3],evidence='Артикул 12345-01')]))
        self.assertFalse(catalog_partition(site,[*post[:3],dict(post[3],variant='Делюкс версия в другом цвете')]))

    def test_shipping_routes_preserve_quotes_but_not_separate_editions(self):
        import notifications
        from domain import dispatch_label
        url='https://t.me/shop/123'
        a=group('a',url,'Поставка из Китая, возможна цензура')
        b=group('b',url,'Версия 18+',evidence='Поставка из Тайваня')
        for g in (a,b):g.offers[0]['source_fingerprint']='same-post'
        b.offers[0]['price']=150
        self.assertEqual(propose(a,b,{'a':a,'b':b})['rule'],'seller-dispatch')
        self.assertNotEqual(notifications.seller(a.offers[0]),notifications.seller(b.offers[0]))
        self.assertEqual(dispatch_label(a.offers[0]),'Китай · возможна цензура')
        b.offers[0]['evidence']='Поставка из Тайваня. Артикул 12345-02'
        a.offers[0]['evidence']='Артикул 12345-01'
        self.assertNotEqual(propose(a,b,{'a':a,'b':b})['rule'],'seller-dispatch')
        a.offers[0]['evidence']=''
        b.offers[0]['evidence']='Поставка из Тайваня'
        b.offers[0]['variant']='Deluxe версия 18+'
        self.assertNotEqual(propose(a,b,{'a':a,'b':b})['rule'],'seller-dispatch')
        b.offers[0]['variant']='Версия 18+'
        b.offers[0]['source_fingerprint']='changed'
        self.assertNotEqual(propose(a,b,{'a':a,'b':b})['rule'],'seller-dispatch')

    def test_shared_description_and_identical_lot_keep_two_shipping_quotes(self):
        import storage, notifications
        from domain import dispatch_label
        db=sqlite3.connect(':memory:')
        db.execute('CREATE TABLE listings(edition,value)')
        a=group('a','https://t.me/shop/123').offers[0]
        a.update(source_fingerprint='shared',evidence='Поставка из Китая')
        b=dict(a,evidence='Поставка из Тайваня',price=150)
        storage.retain_route_lot(db,b,{a['lot']:a})
        self.assertNotEqual(a['lot'],b['lot'])
        for offer in [a,b]:db.execute('INSERT INTO listings VALUES (?,?)',(offer['key'],json.dumps(offer)))
        updated=dict(a,evidence='Поставка из Тайваня',price=160)
        storage.retain_route_lot(db,updated,{})
        self.assertEqual(updated['lot'],b['lot'])
        edited=dict(a,evidence='Поставка из Тайваня',source_fingerprint='next',price=170)
        storage.retain_route_lot(db,edited,{})
        self.assertEqual(edited['lot'],b['lot'])
        shared='Из Китая возможна цензура, из Тайваня без изменений'
        self.assertEqual(dispatch_label(dict(variant='Поставка из Тайваня',evidence=shared)),'Тайвань')
        self.assertEqual(notifications.offer_option(dict(variant='Deluxe',evidence='Поставка из Китая')),'Deluxe · Китай')

    def test_transliterated_deluxe_suffix_is_an_explicit_option(self):
        import families
        standard=group('a','https://t.me/yumegram/10')
        deluxe=group('b','https://t.me/other_shop/10')
        deluxe.offers[0].update(shop_id=4,vendor='Other',name='Hero от Studio Делюкс версия')
        standard.photos=standard.trusted={str(i):None for i in range(7)}
        deluxe.photos=deluxe.trusted=dict(standard.trusted)
        self.assertEqual(families.option(deluxe.offers[0]),'named:deluxe')
        self.assertEqual(propose(standard,deluxe,{'a':standard,'b':deluxe})['decision'],'uncertain')

    def test_explicit_bundle_of_distinct_characters_in_same_offer(self):
        bundle=group('a','https://t.me/yumegram/10','Комплект из двух статуй',trusted=False,evidence='Артикул 10001')
        single=group('b','https://t.me/yumegram/10','Отдельная статуя',trusted=False,evidence='Артикул 10001')
        bundle.offers[0].update(character='Hero, Partner',price=180)
        answer=propose(bundle,single,{'a':bundle,'b':single})
        self.assertEqual((answer['decision'],answer['rule']),('variants','explicit-multi-character-bundle'))
        single.offers[0]['character']='Stranger'
        self.assertEqual(propose(bundle,single,{'a':bundle,'b':single})['decision'],'uncertain')

    def test_separate_characters_share_family_when_commercial_bundle_contains_both(self):
        url='https://t.me/yumegram/10'
        a=group('a',url,'Отдельная статуя',trusted=False,evidence='Артикул 10001')
        b=group('b',url,'Отдельная статуя',trusted=False,evidence='Артикул 10001')
        bundle=group('c',url,'Комплект из двух статуй',trusted=False,evidence='Артикул 10001')
        b.offers[0]['character']='Partner'
        bundle.offers[0].update(character='Hero, Partner',price=180)
        self.assertEqual(propose(a,b,{'a':a,'b':b,'c':bundle})['rule'],'explicit-bundle-siblings')
        self.assertEqual(propose(a,b,{'a':a,'b':b})['decision'],'uncertain')
        bundle.offers[0]['price']=100
        self.assertEqual(propose(a,b,{'a':a,'b':b,'c':bundle})['decision'],'uncertain')

    def test_bilingual_names_are_aliases_within_explicit_set(self):
        url='https://t.me/yumegram/10'
        a=group('a',url,'Отдельная статуя',trusted=False,evidence='Артикул 10001')
        b=group('b',url,'Отдельная статуя',trusted=False,evidence='Артикул 10001')
        bundle=group('c',url,'Комплект из двух статуй',trusted=False,evidence='Артикул 10001')
        a.offers[0]['character']='Hero / Герой'
        b.offers[0]['character']='Partner / Напарник'
        bundle.offers[0].update(character='Hero / Герой, Partner / Напарник',price=180)
        groups={'a':a,'b':b,'c':bundle}
        self.assertEqual(propose(a,b,groups)['rule'],'explicit-bundle-siblings')
        self.assertEqual(propose(a,bundle,groups)['rule'],'explicit-multi-character-bundle')
        bundle.offers[0]['character']='Hero / Герой'
        self.assertEqual(propose(a,b,groups)['decision'],'uncertain')
        bundle.offers[0]['character']='Hero / Герой, Hero / Герой'
        self.assertEqual(propose(a,b,groups)['decision'],'uncertain')

    def test_nearly_complete_cross_seller_gallery_needs_compatible_configuration(self):
        a=group('a','https://t.me/yumegram/10');b=group('b','https://t.me/other_shop/10')
        b.offers[0].update(shop_id=4,vendor='Other',name='Hero Studio figure')
        a.photos=a.trusted={str(i):None for i in range(7)};b.photos=b.trusted=dict(a.trusted)
        self.assertEqual(propose(a,b,{'a':a,'b':b})['rule'],'cross-seller-full-gallery')
        b.offers[0]['variant']='Версия B'
        self.assertEqual(propose(a,b,{'a':a,'b':b})['decision'],'uncertain')

    def validation_db(self):
        from duplicate_review_live import SCHEMA
        from duplicate_review_learning import setup
        c=self.enterContext(sqlite3.connect(':memory:'))
        c.execute(SCHEMA)
        setup(c)
        c.execute('CREATE TABLE duplicate_feedback(left_key,right_key,decision)')
        c.execute('CREATE TABLE family_members(edition,family,variant)')
        c.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT)')
        return c

    def test_validation_requires_current_owner_decision_and_excludes_derived(self):
        c=self.validation_db()
        proposals=[dict(case_id=cid,keys=[cid+'-a',cid+'-b'],algorithm=dict(rule='photos',decision='same')) for cid in ('confirmed','corrected','derived','pending','conflict')]
        for item,decision,status,derived,feedback in zip(proposals,('same','variants','same','same','same'),('applied','applied','applied','waiting','applied'),(False,False,True,False,False),('same','variants','same','same','uncertain')):
            cid=item['case_id'];keys=item['keys']
            c.execute('INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',(cid,json.dumps(keys),decision,'',status,'','now'))
            c.execute('INSERT INTO duplicate_feedback VALUES(?,?,?)',(*keys,feedback))
            c.executemany('INSERT INTO family_members VALUES(?,?,?)',[(key,cid,cid) for key in keys])
            if derived:c.execute('INSERT INTO duplicate_review_derived VALUES(?,?,?,?)',(cid,'proof','now','verified'))
        self.assertEqual(pilot_validation(c,proposals),{('photos','same'):dict(confirmed=1,corrected=1,pending=3)})
        c.execute("UPDATE family_members SET family='separate' WHERE edition='confirmed-a'")
        self.assertEqual(pilot_validation(c,proposals)[('photos','same')]['confirmed'],0)

    def test_scan_only_recommends_validated_rule_for_current_unanswered_pairs(self):
        c=self.validation_db()
        proposals=[dict(case_id='pilot',keys=['old-a','old-b'],algorithm=dict(rule='seller-cross-source-photos',decision='same'))]
        a=group('a','https://yumegram.ru/catalog/hero-10001/')
        b=group('b','https://t.me/yumegram/1')
        cases=[dict(id='new',keys=['a','b'])]
        groups={g.key:g for g in (a,b)}
        c.executemany('INSERT INTO family_members VALUES(?,?,?)',[(g.key,g.family,g.variant) for g in groups.values()])
        with patch('duplicate_review_queue.archived_cases',return_value=set()):
            self.assertEqual(validated_proposals(c,proposals,cases,groups),[])
            c.execute('INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',('pilot','["old-a","old-b"]','same','','applied','','now'))
            c.execute('INSERT INTO duplicate_feedback VALUES(?,?,?)',('old-a','old-b','same'))
            c.executemany('INSERT INTO family_members VALUES(?,?,?)',[(key,'old','old') for key in ('old-a','old-b')])
            self.assertEqual([r['case_id'] for r in validated_proposals(c,proposals,cases,groups)],['new'])
            c.execute('INSERT INTO duplicate_feedback VALUES(?,?,?)',('a','b','distinct'))
            self.assertEqual(validated_proposals(c,proposals,cases,groups),[])

    def test_complete_family_partition_requires_each_cross_pair_and_preserves_options(self):
        a,b,c,d=[group(k,'https://example.org/'+k) for k in 'abcd']
        a.family=b.family='left';c.family=d.family='right'
        relations={('a','c'):'same',('b','d'):'same',('a','d'):'variants',('b','c'):'variants'}
        self.assertEqual({frozenset(g) for g in proven_partition([a,b,c,d],relations)},{frozenset(('a','c')),frozenset(('b','d'))})
        self.assertIsNone(proven_partition([a,b,c,d],{k:v for k,v in relations.items() if k!=('a','d')}))
        self.assertIsNone(proven_partition([a,b,c,d],relations|{('a','d'):'same'}))

    def test_competing_proposals_form_one_component(self):
        groups={k:group(k,'https://example.org/'+k) for k in 'abc'}
        plan=[dict(keys=['a','b']),dict(keys=['b','c'])]
        self.assertEqual(list(proposal_components(plan,groups)),[({'a','b','c'},plan)])
        self.assertIsNone(proven_partition(list(groups.values()),{('a','b'):'same',('b','c'):'same',('a','c'):'distinct'}))

    def test_pilot_report_cannot_be_replaced_by_a_confirmed_subset(self):
        c=self.validation_db()
        proposals=[dict(case_id=cid,keys=[cid+'-a',cid+'-b'],algorithm=dict(rule='test',decision='same')) for cid in ('a','b')]
        freeze_pilot(c,'round',proposals)
        require_frozen_pilot(c,'round',proposals)
        with self.assertRaises(ValueError):freeze_pilot(c,'round',proposals[:1])
        with self.assertRaises(ValueError):require_frozen_pilot(c,'round',proposals[:1])

    def test_owner_separated_catalog_parent_and_ambiguous_offers_are_protected(self):
        c=self.validation_db()
        a=group('a','https://yumegram.ru/catalog/hero-10001-02/','Версия B')
        self.assertFalse(protected_model(c,a))
        c.execute('INSERT INTO metadata VALUES(?,?)',('owner-separated-catalog-parent:10001','true'))
        self.assertTrue(protected_model(c,a))
        c.execute('DELETE FROM metadata')
        a.offers[0]['identity_ambiguous']=True
        self.assertTrue(protected_model(c,a))
        a.offers[0]['identity_ambiguous']=False;a.offers[0]['source_superseded']=True
        self.assertTrue(protected_model(c,a))
    def test_cross_post_proposal_and_shared_album_abstention(self):
        site=group('a','https://yumegram.ru/catalog/hero-10001/')
        post=group('b','https://t.me/yumegram/1')
        self.assertEqual(propose(site,post,{'a':site,'b':post})['decision'],'same')
        post.trusted={}
        self.assertEqual(propose(site,post,{'a':site,'b':post})['decision'],'uncertain')

    def test_unique_parent_option_and_distinct_options(self):
        standard=group('a','https://yumegram.ru/catalog/hero-10001-01/','Обычная версия')
        deluxe=group('b','https://yumegram.ru/catalog/hero-10001-02/','DX Версия')
        post=group('c','https://t.me/yumegram/1','Стандартная версия',trusted=False,evidence='Артикул 10001')
        groups={g.key:g for g in (standard,deluxe,post)}
        self.assertEqual(propose(standard,post,groups)['decision'],'same')
        self.assertEqual(propose(deluxe,post,groups)['decision'],'variants')

    def test_conflicting_height_or_mixed_edition_abstains(self):
        site=group('a','https://yumegram.ru/catalog/hero-10001/')
        post=group('b','https://t.me/yumegram/1',height=31)
        groups={'a':site,'b':post}
        self.assertEqual(propose(site,post,groups)['decision'],'uncertain')
        site.offers.append(group('c','https://yumegram.ru/catalog/hero-10002/').offers[0])
        self.assertEqual(propose(site,post,groups)['rule'],'mixed-card')

    def test_exact_specification_and_one_attributed_photo(self):
        site=group('a','https://yumegram.ru/catalog/hero-10001/')
        post=group('b','https://t.me/yumegram/1')
        post.photos=post.trusted={'one':None}
        groups={'a':site,'b':post}
        self.assertEqual(propose(site,post,groups)['rule'],'one-photo-exact-specification')
        groups['c']=group('c','https://yumegram.ru/catalog/hero-10002/')
        self.assertEqual(propose(site,post,groups)['decision'],'uncertain')

    def test_small_height_discrepancy_needs_many_attributed_photos(self):
        site=group('a','https://yumegram.ru/catalog/hero-10001/')
        post=group('b','https://t.me/yumegram/1',height=31)
        for item in (site,post):item.photos=item.trusted={str(i):None for i in range(6)}
        self.assertEqual(propose(site,post,{'a':site,'b':post})['rule'],'height-tolerance-photos')
        post.offers[0]['height_cm']=32
        self.assertEqual(propose(site,post,{'a':site,'b':post})['decision'],'uncertain')

    def test_article_evidence_must_connect_opposite_cards(self):
        site=group('a','https://yumegram.ru/catalog/hero-10001/')
        site.offers.extend(group('x','https://t.me/yumegram/1',evidence='Артикул 10001').offers)
        post=group('b','https://t.me/yumegram/2',trusted=False)
        self.assertEqual(propose(site,post,{'a':site,'b':post})['decision'],'uncertain')
        post.offers[0]['evidence']='Артикул 99999'
        self.assertEqual(propose(site,post,{'a':site,'b':post})['rule'],'article-conflict')
        site=group('a','https://yumegram.ru/catalog/hero-10001-01/')
        post.offers[0]['evidence']='Артикул 10001-02'
        self.assertEqual(propose(site,post,{'a':site,'b':post})['rule'],'article-option-conflict')

    def test_multi_character_parent_is_reviewed(self):
        a=group('a','https://yumegram.ru/catalog/hero-10001-01/','Версия A')
        b=group('b','https://yumegram.ru/catalog/hero-10001-02/','Версия B')
        for g in (a,b):g.offers[0]['name']='Hero + Sidekick от Studio'
        self.assertEqual(propose(a,b,{'a':a,'b':b})['rule'],'multi-character-catalog')

    def test_explicit_bundle_and_solo_are_options_of_same_product(self):
        a=group('a','https://yumegram.ru/catalog/hero-10001-01/','Версия A')
        b=group('b','https://yumegram.ru/catalog/hero-10001-03/','Набор из двух версий')
        a.offers[0]['name']='Hero, Sidekick от Studio Версия A'
        b.offers[0]['name']='Hero, Sidekick от Studio Набор из двух версий'
        self.assertEqual(propose(a,b,{'a':a,'b':b})['rule'],'explicit-figure-bundle')

    def test_two_social_platforms_and_named_options_in_one_publication(self):
        a=group('a','https://vk.ru/wall-10_1')
        b=group('b','https://t.me/yumegram/1')
        self.assertEqual(propose(a,b,{'a':a,'b':b})['rule'],'seller-social-cross-source-photos')
        a.offers[0].update(url=b.offers[0]['url'],variant='Стандартная версия: голова')
        b.offers[0]['variant']='Расширенная версия: дополнительная голова'
        self.assertEqual(propose(a,b,{'a':a,'b':b})['rule'],'same-post-named-options')
