from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from contextlib import nullcontext
import json
import albums, families, identity_merge as im, storage as s, notifications
import edition_checks
from domain import Item, Settings,now


class IdentityTests(TestCase):
    def setUp(self):
        self.enterContext(patch('mlhub_link.gate',return_value=nullcontext()))
        self.path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite';s.setup(self.path)
        with s.db(self.path) as c:
            q=dict(Settings(query='Aragorn',kind='Персонаж',notify=True).model_dump(),revision='test')
            q['id']=s.save(c,'interests',q);self.q=q

    def item(self,name,url,**kw):
        return dict(dict(name=name,maker='Forest Studio',character='Aragorn',franchise='Lord of the Rings',vendor='Shop',url=url,price=20000,currency='RUB',scale='1/6',height_cm=30,status='stock',date=now()[:10]),**kw)

    def ingest(self,*items):
        with s.db(self.path) as c:return s.transfer(c,'interests',self.q,items)[0]

    def test_deferred_admission_leaves_identity_untouched(self):
        from mlhub_link import Deferred
        with patch('mlhub_link.gate',side_effect=Deferred),patch.object(im,'_admitted_sweep') as sweep:
            self.assertFalse(im.auto_sweep(self.path))
            sweep.assert_not_called()

    def test_photo_evidence_joins_new_duplicate_and_preserves_rows(self):
        a,b=self.ingest(self.item('Aragorn by Forest Studio','https://shop1.example/a'),self.item('Forest Studio Aragorn Figure','https://shop2.example/a'))
        from PIL import Image,ImageDraw
        from io import BytesIO
        files=[]
        for x in (5,40):
            image=Image.new('RGB',(64,64),'white');ImageDraw.Draw(image).rectangle((x,4,x+13,60),fill='black')
            out=BytesIO();image.save(out,'PNG');files.append(albums.cache(self.path.parent,out.getvalue()))
        with s.db(self.path) as c:
            c.execute('INSERT INTO duplicate_baseline VALUES(?)',(a['key'],))
            for d in (a,b):albums.attach(c,d['lot'],files)
            c.execute('UPDATE editions SET favorite=1 WHERE key=?',(a['key'],))
            families_before={families.membership(c,d['key'])['family'] for d in (a,b)}
            self.assertEqual(len(families_before),2)
        self.assertTrue(im.auto_sweep(self.path))
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],2)
            m=[families.membership(c,d['key']) for d in (a,b)]
            self.assertEqual(m[0]['family'],m[1]['family']);self.assertEqual(m[0]['variant'],m[1]['variant'])
            self.assertTrue(c.execute('SELECT favorite FROM editions WHERE key=?',(a['key'],)).fetchone()[0])
            families.assign(c,b);self.assertEqual(families.membership(c,b['key'])['family'],m[0]['family'])

    def test_explicit_configuration_is_not_a_duplicate(self):
        a,b=self.ingest(self.item('Aragorn Version with standard base','https://shop1.example/a'),self.item('Aragorn Version with deluxe base','https://shop2.example/a'))
        with s.db(self.path) as c:
            for d in (a,b):albums.attach(c,d['lot'],['a'*64+'.jpg','b'*64+'.jpg'])
        self.assertFalse(im.auto_sweep(self.path));groups,_=im.read_snapshot(self.path)
        self.assertIn('Комплектация различается или не указана',im.pair_evidence(groups[a['key']],groups[b['key']])['warnings'])

    def test_shared_jan_or_frames_cannot_override_a_different_release(self):
        first=self.item('Aragorn 1/6', 'https://shop1.example/a', jan='4006381333931',
                        model_family='Aragorn', variant='A', source_fingerprint='one')
        second=dict(first,url='https://shop2.example/b',source_fingerprint='two')
        for change in (dict(model_family='Aragorn 2'),dict(name='Aragorn 1/6 — extra head'),
                       dict(character='Aragorn, Partner'),dict(evidence='SKU 12345-02'),
                       dict(source_superseded=True),dict(source_fingerprint='one'),
                       dict(production='replica')):
            with self.subTest(change=change):
                a=im.Edition('a','one','first',0,[dict(first,production='official',evidence='SKU 12345-01')])
                b=im.Edition('b','two','second',0,[dict(second, production='official', evidence='SKU 12345-01') | change])
                self.assertFalse(im.pair_evidence(a,b)['strong'])

    def test_resolve_does_not_reuse_a_key_with_contradictory_release_evidence(self):
        fields = dict(jan='4006381333931', production='official')
        original = Item(**self.item('Aragorn', 'https://shop1.example/a', **fields)).normalized()
        replica = Item(**self.item('Aragorn', 'https://shop2.example/b',
                                   jan=fields['jan'], production='replica')).normalized()
        with s.db(self.path) as c:
            s.store_item(c, original)
            self.assertEqual(replica['key'], original['key'])
            self.assertNotEqual(edition_checks.resolve(c, dict(replica))['key'], original['key'])
            # Simulate a legacy key with both official and replica listings.
            s.store_item(c, replica)
            for name in ('Aragorn', 'Aragorn Figure'):
                third = Item(**self.item(name, 'https://shop3.example/c', **fields)).normalized()
                with self.subTest(name=name):
                    self.assertNotEqual(edition_checks.resolve(c, dict(third))['key'], original['key'])
                    s.remember(c, 'edition:' + third['key'], original['key'])
                    resolved = edition_checks.resolve(c, dict(third))
                    self.assertNotEqual(resolved['key'], original['key'])
                    self.assertTrue(resolved['identity_ambiguous'])
                    s.store_item(c, resolved)
                    repeated = edition_checks.resolve(c, dict(third))
                    self.assertEqual((repeated['key'], repeated['lot']), (resolved['key'], resolved['lot']))
            different = dict(original, franchise='Unrelated franchise', url='https://shop4.example/d')
            self.assertFalse(edition_checks.identity(original, different))
            a, b = [im.Edition(key, key, key, 0, [item])
                    for key, item in (('a', original), ('b', different))]
            self.assertFalse(im.pair_evidence(a, b)['strong'])

    def test_existing_family_cannot_borrow_proof_from_one_of_two_sources(self):
        first=self.item('Aragorn 1/6', 'https://shop1.example/a', jan='4006381333931')
        second=dict(first,url='https://shop2.example/b')
        stale=dict(first,url='https://shop3.example/c',source_superseded=True)
        a=im.Edition('a','one','first',0,[first,stale])
        b=im.Edition('b','two','second',0,[second])
        self.assertFalse(im.pair_evidence(a,b)['strong'])

    def test_sweep_rechecks_pending_owner_answer_before_merging(self):
        first, second = self.ingest(self.item('Aragorn', 'https://shop1.example/a', source_fingerprint='old'),
                                    self.item('Aragorn Figure', 'https://shop2.example/b'))
        import duplicate_review_live
        with s.db(self.path) as c:
            c.executescript(duplicate_review_live.SCHEMA)
            for d in (first, second):
                albums.attach(c, d['lot'], [n * 64 + '.jpg' for n in 'abc'])
            c.execute("INSERT INTO duplicate_review_answers VALUES(?,?,'distinct','','waiting','','')",
                      ('case', json.dumps([first['key'], second['key']])))
        with patch('albums.stored_fingerprint', side_effect=lambda folder, name: (100, name[:64])):
            self.assertFalse(im.auto_sweep(self.path))
            with s.db(self.path) as c:
                self.assertEqual(c.execute('SELECT count(DISTINCT family) FROM family_members').fetchone()[0], 2)
                c.execute('DELETE FROM duplicate_review_answers')
                from feed_queue import latest_key
                old = dict(url=first['url'], fingerprint='A', source_fingerprint='old')
                s.remember(c, 'feed-composition:old', old)
                s.remember(c, latest_key(old), 'B')
            self.assertFalse(im.auto_sweep(self.path))
            with s.db(self.path) as c:
                s.remember(c, 'feed-composition:updated', dict(old, fingerprint='B', source_fingerprint='next'))
            self.assertFalse(im.auto_sweep(self.path))
            with s.db(self.path) as c:
                s.remember(c, latest_key(old), 'A')
            self.assertTrue(im.auto_sweep(self.path))

    def test_sweep_respects_owner_protections_even_with_matching_categories(self):
        import nsfw_policy
        first, second = self.ingest(self.item('Aragorn', 'https://shop1.example/a'),
                                    self.item('Aragorn Figure', 'https://shop2.example/b'))
        with s.db(self.path) as c:
            for d in (first, second):
                albums.attach(c, d['lot'], [n * 64 + '.jpg' for n in 'abc'])
            families_before = [families.membership(c, d['key'])['family'] for d in (first, second)]
            listings = list(c.execute('SELECT * FROM listings ORDER BY lot'))
        protections = [
            {'nsfw:veto:' + nsfw_policy.identity(first): True},
            {'nsfw:conflict:' + nsfw_policy.identity(second): {'decision': 'excluded'}},
            {'shared-gallery-owner:' + im.digest(first['url']): {'grouping': 'distinct'}},
            {'family-category-owner:' + families_before[0]: {'category': 'adult'},
             'family-category-owner:' + families_before[1]: {'category': 'excluded'}},
            {'owner-variant-label:' + first['key']: 'Standard',
             'owner-variant-label:' + second['key']: 'Standard'},
        ]
        with patch('albums.stored_fingerprint', side_effect=lambda folder, name: (100, name[:64])):
            for decisions in protections:
                with self.subTest(decisions=decisions):
                    with s.db(self.path) as c:
                        for key, value in decisions.items():
                            s.remember(c, key, value)
                    self.assertFalse(im.auto_sweep(self.path))
                    with s.db(self.path) as c:
                        self.assertEqual(list(c.execute('SELECT * FROM listings ORDER BY lot')), listings)
                        self.assertEqual([families.membership(c, d['key'])['family'] for d in (first, second)],
                                         families_before)
                        c.executemany('DELETE FROM metadata WHERE key=?', [(key,) for key in decisions])
            self.assertTrue(im.auto_sweep(self.path))

    def test_mixed_album_cannot_supply_trusted_frames_from_a_stale_assignment(self):
        first, second = self.ingest(self.item('Aragorn', 'https://shop1.example/a'),
                                    self.item('Aragorn Figure', 'https://shop2.example/b'))
        files = [n * 64 + '.jpg' for n in 'abc']
        with s.db(self.path) as c:
            for d in (first, second):
                albums.attach(c, d['lot'], files)
            s.remember(c, 'feed-composition-mixed:' + im.digest(first['url'], first.get('source_fingerprint')), True)
            s.remember(c, 'photo-assignment:' + first['lot'], ['/api/media/' + name for name in files])
        with patch('albums.stored_fingerprint', side_effect=lambda folder, name: (100, name[:64])):
            groups, _ = im.read_snapshot(self.path)
            self.assertFalse(groups[first['key']].trusted)
            self.assertFalse(groups[first['key']].photos)
            self.assertFalse(im.auto_sweep(self.path))
            with s.db(self.path) as c:
                self.assertTrue(im.snapshot_unchanged(c, groups, list(groups.values())))
                c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-mixed:*'")
                self.assertFalse(im.snapshot_unchanged(c, groups, list(groups.values())))

    def test_catalog_siblings_preserve_three_variants(self):
        urls=['https://yumegram.ru/catalog/anime/title/aragorn/aragorn-ot-forest-studio-versiya-'+v+'-55555-0'+str(i+1)+'/' for i,v in enumerate(('a','b','c'))]
        rows=self.ingest(*(self.item('Aragorn от Forest Studio Версия «'+v+'»',url,variant='Версия «'+v+'»') for v,url in zip(('First','Second','Third'),urls)))
        with s.db(self.path) as c:
            members=[families.membership(c,d['key']) for d in rows]
            self.assertEqual(len({m['family'] for m in members}),1)
            self.assertEqual(len({m['variant'] for m in members}),3)

    def test_catalog_collaboration_not_a_variant(self):
        d=self.item('Aragorn от Forest Studio, Tree Studio','https://yumegram.ru/catalog/title/aragorn-55555/',variant=', Tree Studio')
        self.assertEqual(families.option(d),'');self.assertEqual(families.producer_identity(d),('forest','tree'))

    def test_reviewed_family_cover_and_variant_labels_survive_reimport(self):
        cover='c'*64+'.jpg';url='https://example.org/cover.jpg'
        sources=[self.item('Aragorn regular','https://shop1.example/a'),self.item('Aragorn set','https://shop1.example/b',gallery_urls=[url],gallery_cache={url:cover})]
        a,b=self.ingest(*sources)
        with s.db(self.path) as c:
            target=im.merge(c,{a['key'],b['key']},preserve_variants=True,owner_confirmed=True)
            families.set_presentation(c,target,'Aragorn — варианты и набор',cover,{a['key']:'Одна фигурка',b['key']:'Набор'})
        self.ingest(*sources)
        with s.db(self.path) as c:
            groups=[g for g in s.library(c) if g['key'] in (a['key'],b['key'])]
            self.assertEqual({g['family_cover'] for g in groups},{'/api/media/'+cover})
            self.assertEqual({g['family_name'] for g in groups},{'Aragorn — варианты и набор'})
            self.assertEqual({g['variant_label'] for g in groups},{'Одна фигурка','Набор'})

    def test_composite_family_cover_preserves_individual_albums_and_requires_current_assignments(self):
        import forum
        from PIL import Image
        from io import BytesIO
        a,b=self.ingest(self.item('Aragorn model A','https://shop1.example/a'),self.item('Aragorn model B','https://shop2.example/b'))
        photos=[]
        for color in ('red','blue'):
            stream=BytesIO();Image.new('RGB',(320,480),color).save(stream,'PNG')
            photos.append(albums.cache(self.path.parent,stream.getvalue()))
        with s.db(self.path) as c:
            target=im.merge(c,{a['key'],b['key']},preserve_variants=True,owner_confirmed=True)
            sources=[]
            for item,name in zip((a,b),photos):
                albums.attach(c,item['lot'],photos)
                s.remember(c,'photo-assignment:'+item['lot'],['/api/media/'+name])
                sources.append(dict(lot=item['lot'],file=name))
            cover=families.set_composite_presentation(c,target,'Aragorn pair',sources,{a['key']:'A',b['key']:'B'})
            self.assertNotIn(cover,photos)
            self.assertTrue(albums.usable(self.path.parent,cover))
            self.assertEqual([json.loads(r[0]) for r in c.execute('SELECT files FROM albums')],[photos,photos])
            self.assertEqual({g['family_cover_kind'] for g in s.library(c)},{'composite'})
            self.assertEqual({g['family_cover'] for g in s.library(c)},{'/api/media/'+cover})
            entries=[dict(m=families.membership(c,d['key'])) for d in (a,b)]
            self.assertEqual(forum._root_cover(c,self.path,target,entries),cover)
            self.assertIsNone(forum._root_cover(c,self.path,target,entries[:1]))
            s.remember(c,'photo-assignment:'+b['lot'],[])
            self.assertIsNone(forum._root_cover(c,self.path,target,entries))
            s.remember(c,'photo-assignment:'+b['lot'],['/api/media/'+photos[1]])
            families.move(c,b['key'],single_edition=True)
            self.assertTrue(all('family_cover' not in g for g in s.library(c)))

    def test_confirmed_partition_preserves_multiple_configurations(self):
        a,b,c,d=self.ingest(*(self.item('Aragorn model '+str(i),f'https://shop{i}.example/hero') for i in range(4)))
        with s.db(self.path) as db:
            for base,extra in ((a,b),(c,d)):
                db.execute('UPDATE family_members SET family=? WHERE edition=?',(base['key'],extra['key']))
            keys={v['key'] for v in (a,b,c,d)}
            im.merge(db,keys,preserve_variants=True,owner_confirmed=True,confirmed_variants=[[a['key'],c['key']],[b['key'],d['key']]])
            m=[families.membership(db,v['key']) for v in (a,b,c,d)]
            self.assertEqual(len({v['family'] for v in m}),1)
            self.assertEqual(m[0]['variant'],m[2]['variant'])
            self.assertEqual(m[1]['variant'],m[3]['variant'])
            self.assertNotEqual(m[0]['variant'],m[1]['variant'])

    def test_owner_catalog_cover_and_character_survive_reimport(self):
        shared,solo='https://images.example/shared.jpg','https://images.example/solo.jpg'
        shared_name,solo_name='a'*64+'.jpg','b'*64+'.jpg'
        source=self.item('Aragorn and other characters','https://yumegram.ru/catalog/hero-12345-01/',gallery_urls=[shared,solo],image=shared,variant='Aragorn',gallery_cache={shared:shared_name,solo:solo_name})
        row,=self.ingest(source)
        with s.db(self.path) as db:
            result=s.confirm_catalog_model(db,row['lot'],'Aragorn from Forest Studio','Aragorn',cover=solo,shared=[shared])
            self.assertEqual(result['gallery_urls'],[solo,shared])
        fresh,=self.ingest(source)
        self.assertEqual(fresh['gallery_urls'],[solo,shared])
        with s.db(self.path) as db:
            result=json.loads(db.execute('SELECT value FROM listings WHERE lot=?',(fresh['lot'],)).fetchone()[0])
            self.assertEqual(fresh['lot'],row['lot'])
            self.assertEqual(result['name'],'Aragorn from Forest Studio')
            self.assertEqual(result['variant'],'')
            self.assertEqual(result['image'],solo)
            self.assertEqual(result['gallery_urls'],[solo,shared])
            albums.attach(db,row['lot'],[shared_name,solo_name])
        from unittest.mock import patch
        import forum
        with patch.object(albums,'stored_fingerprint',return_value={'hash':'test'}):
            groups,_=im.read_snapshot(self.path)
            self.assertIn('file:'+solo_name,groups[row['key']].trusted)
            self.assertNotIn('file:'+shared_name,groups[row['key']].trusted)
        with patch.object(notifications,'_verify_source',return_value=[shared,solo]),patch.object(notifications.catalog_bridge,'delivery_photos',return_value=([b'solo',b'shared'],[solo_name,shared_name])) as delivery:
            self.assertEqual(notifications._media(self.path,result,{'url':'shop'}),[b'solo',b'shared'])
            self.assertEqual(delivery.call_args.args[1],[solo,shared])
        with s.db(self.path) as db:albums.attach(db,row['lot'],[shared_name,solo_name])
        with patch.object(albums,'cached',side_effect=lambda folder,name:name.encode()),patch.object(albums,'telegram_photo',side_effect=lambda raw:raw),patch.object(albums,'unique_photos',side_effect=lambda photos:photos):
            self.assertEqual(forum._cached_media(self.path,[{'d':result}]),[solo_name.encode(),shared_name.encode()])


    def test_old_review_families_are_not_merged_via_new_member(self):
        a,b,new=self.ingest(self.item('Aragorn Forest','https://shop1.example/a'),self.item('Aragorn Figure','https://shop2.example/a'),self.item('Aragorn Statue','https://shop3.example/a'))
        with s.db(self.path) as c:
            c.executemany('INSERT INTO duplicate_baseline VALUES(?)',[(a['key'],),(b['key'],)])
            old=families.membership(c,a['key'])
            c.execute('UPDATE family_members SET family=?,variant=? WHERE edition=?',(old['family'],old['variant'],new['key']))
            for d in (a,b,new):albums.attach(c,d['lot'],['a'*64+'.jpg','b'*64+'.jpg'])
        with __import__('unittest.mock',fromlist=['patch']).patch.object(im,'pair_evidence',return_value=dict(left=a['key'],right=b['key'],photos=2,trusted=2,same_url=False,jan=[],exact_name=False,warnings=[],strong=True)):
            self.assertFalse(im.auto_sweep(self.path))
        with s.db(self.path) as c:self.assertNotEqual(families.membership(c,a['key'])['family'],families.membership(c,b['key'])['family'])

    def test_remote_sizes_alone_and_color_variants_are_not_proof(self):
        urls=['https://images.example/front.jpg?width=100','https://images.example/front.jpg?width=200']
        a,b=self.ingest(self.item('Aragorn Black Armor','https://shop1.example/a',gallery_urls=urls),self.item('Aragorn White Armor','https://shop2.example/a',gallery_urls=urls))
        groups,_=im.read_snapshot(self.path);e=im.pair_evidence(groups[a['key']],groups[b['key']]);self.assertFalse(e['strong']);self.assertEqual(e['trusted'],0)
        self.assertIn('Комплектация различается или не указана',e['warnings'])

    def test_catalog_parent_does_not_cross_manufacturer(self):
        a,b=self.ingest(self.item('Aragorn Версия A','https://yumegram.ru/catalog/title/aragorn-a-55555-01/'),self.item('Aragorn Версия A','https://yumegram.ru/catalog/title/aragorn-a-55555-02/',maker='Other Studio'))
        with s.db(self.path) as c:self.assertNotEqual(families.membership(c,a['key'])['family'],families.membership(c,b['key'])['family'])

    def test_merge_rebases_delivered_variants_and_prefers_root(self):
        import forum
        a,b=self.ingest(self.item('Aragorn by Forest Studio','https://shop1.example/a',vendor='Shop1'),self.item('Forest Studio Aragorn Figure','https://shop2.example/a',vendor='Shop2'))
        with s.db(self.path) as c:
            for i,d in enumerate((a,b)):
                m=families.membership(c,d['key']);key=m['variant']+'|'+notifications.seller(d)
                c.execute("INSERT INTO forum_posts(route,family,state,root,ids,snapshot,updated) VALUES('r',?,'sent',?,?,?,?)",(m['family'],100+i,json.dumps([100+i]),json.dumps({key:d}),now()))
            target=im.merge(c,{a['key'],b['key']},a['key'])
            row=forum._post_index(c)[('r',target)];snap=json.loads(row['snapshot']);self.assertEqual(row['root'],100);self.assertEqual(len(snap),2)
            self.assertEqual({key.split('|')[0] for key in snap},{families.membership(c,a['key'])['variant']})
            self.assertEqual(c.execute('SELECT count(*) FROM forum_posts').fetchone()[0],2)
